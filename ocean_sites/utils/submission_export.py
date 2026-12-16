from __future__ import annotations

from dataclasses import dataclass
import hashlib
import logging
from pathlib import Path
from typing import Any, Callable

from sqlalchemy import select
from sqlalchemy.orm import Session

from ocean_sites.utils.ndbc_manifest import (
    resolve_contributor,
    write_ndbc_manifest,
)

logger = logging.getLogger(__name__)

from ocean_sites.utils.netcdf_parser import OceanSitesNetcdfParser
from ocean_sites.utils.netcdf_patcher import NetcdfMetadataPatcher
from portal_core.constants import UPLOAD_DIRECTORY
from portal_core.models import File, Submission
from portal_core.models.metadata import FileCategory

NETCDF_MIME = "application/x-netcdf"


@dataclass
class GeneratedFileResult:
    submission_id: str
    source_file_id: int
    generated_file_id: int
    source_path: Path
    output_path: Path
    relative_filename: str
    sha256_path: Path
    sha256: str


@dataclass
class SubmissionExportBundle:
    generated: GeneratedFileResult
    manifest_path: Path | None = None


def compute_sha256(file_path: str | Path) -> str:
    digest = hashlib.sha256()
    with open(file_path, "rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def write_sha256_sidecar(file_path: str | Path) -> tuple[Path, str]:
    target = Path(file_path)
    sha_hex = compute_sha256(target)
    sha_path = target.parent / f"{target.name}.sha256"
    sha_path.write_text(f"{sha_hex}  {target.name}\n", encoding="utf-8")
    return sha_path, sha_hex


def generate_derived_file(
    session: Session,
    submission_id: str,
    patch_fn: Callable[[Path, Path], None],
    *,
    source_file_id: int | None = None,
    output_filename: str | None = None,
    mime: str | None = None,
    subdir: str = "generated",
) -> GeneratedFileResult:
    """
    Generic derived-file generator (ready for portal-core extraction):
    creates a patched copy of a FileCategory.DATA file, writes a .sha256
    sidecar, and upserts a 1-to-1 FileCategory.GENERATED row linked via
    source_file_id.
    """
    submission = session.get(Submission, submission_id)
    if submission is None:
        raise ValueError(f"Submission {submission_id} not found")

    query = select(File).where(
        File.submission_id == submission_id,
        File.category == FileCategory.DATA.value,
        File.scan_status == "clean",
    )
    if source_file_id is not None:
        query = query.where(File.id == source_file_id)
    else:
        query = query.order_by(File.id.asc())

    source_file = session.execute(query).scalars().first()
    if source_file is None:
        raise FileNotFoundError(
            f"No source data file found for submission {submission_id}"
        )

    submission_dir = Path(UPLOAD_DIRECTORY) / str(submission_id)
    source_path = submission_dir / source_file.filename
    if not source_path.is_file():
        raise FileNotFoundError(f"Source file missing on disk: {source_path}")

    canonical_name = Path(output_filename or Path(source_file.filename).name).name
    rel_path = Path(subdir) / canonical_name if subdir else Path(canonical_name)
    output_path = submission_dir / rel_path

    if output_path.resolve() == source_path.resolve():
        raise ValueError(
            f"Refusing to overwrite original uploaded file in place: {source_path}"
        )

    output_path.parent.mkdir(parents=True, exist_ok=True)
    patch_fn(source_path, output_path)
    sha_path, sha_hex = write_sha256_sidecar(output_path)

    generated_record = session.execute(
        select(File).where(File.source_file_id == source_file.id)
    ).scalars().first()

    resolved_mime = mime or source_file.mime or "application/octet-stream"
    rel_filename_str = rel_path.as_posix()

    gen_size_bytes = output_path.stat().st_size if output_path.exists() else None
    if generated_record is None:
        generated_record = File(
            submission_id=submission_id,
            filename=rel_filename_str,
            category=FileCategory.GENERATED.value,
            mime=resolved_mime,
            source_file_id=source_file.id,
            scan_status="clean",
            scan_engine="internal_generated",
            scan_detail="Generated from verified clean source NetCDF",
            size_bytes=gen_size_bytes,
        )
        session.add(generated_record)
    else:
        old_path = submission_dir / generated_record.filename
        if old_path != output_path and old_path.exists():
            old_path.unlink(missing_ok=True)
            old_sha = old_path.parent / f"{old_path.name}.sha256"
            old_sha.unlink(missing_ok=True)
        generated_record.filename = rel_filename_str
        generated_record.category = FileCategory.GENERATED.value
        generated_record.mime = resolved_mime
        generated_record.scan_status = "clean"
        generated_record.scan_engine = "internal_generated"
        generated_record.scan_detail = "Generated from verified clean source NetCDF"
        generated_record.size_bytes = gen_size_bytes
        session.add(generated_record)

    session.flush()

    return GeneratedFileResult(
        submission_id=submission_id,
        source_file_id=source_file.id,
        generated_file_id=generated_record.id,
        source_path=source_path,
        output_path=output_path,
        relative_filename=rel_filename_str,
        sha256_path=sha_path,
        sha256=sha_hex,
    )
    
def export_ocean_sites_submission(
    session: Session,
    submission_id: str,
    edited_metadata_dict: dict[str, Any],
    original_metadata_dict: dict[str, Any] | None = None,
    source_file_id: int | None = None,
) -> SubmissionExportBundle:
    """
    OceanSITES domain export wrapper: patches NetCDF attributes onto a copy of
    the source file regardless of filename or validation state, re-parses to
    verify readability, persists FileCategory.GENERATED + .sha256, and writes
    NDBC manifest.json.
    """
    submission = session.get(Submission, submission_id)
    if submission is None:
        raise ValueError(f"Submission {submission_id} not found")

    src_query = select(File).where(
        File.submission_id == submission_id,
        File.category == FileCategory.DATA.value,
        File.scan_status == "clean",
    )
    if source_file_id is not None:
        src_query = src_query.where(File.id == source_file_id)
    else:
        src_query = src_query.order_by(File.id.asc())

    source_file = session.execute(src_query).scalars().first()
    if source_file is None:
        raise FileNotFoundError(
            f"No source data .nc file found for submission {submission_id}"
        )

    global_attrs = edited_metadata_dict.get("global_attributes") or {}
    out_filename = Path(source_file.filename).name

    def _patch_and_verify(src: Path, dst: Path) -> None:
        NetcdfMetadataPatcher().patch(
            source_path=src,
            metadata_dict=edited_metadata_dict,
            output_path=dst,
            original_metadata_dict=original_metadata_dict,
        )
        OceanSitesNetcdfParser(str(dst))

    generated = generate_derived_file(
        session=session,
        submission_id=submission_id,
        patch_fn=_patch_and_verify,
        source_file_id=source_file.id,
        output_filename=out_filename,
        mime=source_file.mime or NETCDF_MIME,
    )

    clean_site_code = (global_attrs.get("site_code") or "").strip()
    manifest_path: Path | None = None
    if clean_site_code:
        contributor = resolve_contributor(submission.dashboard_user)
        manifest_path = write_ndbc_manifest(
            nc_filename=generated.output_path.name,
            site_code=clean_site_code,
            contributor=contributor,
            output_dir=generated.output_path.parent,
        )
    else:
        stale_manifest = generated.output_path.parent / "manifest.json"
        stale_manifest.unlink(missing_ok=True)
        logger.info(
            "Skipping NDBC manifest.json for submission_id=%s (global_attributes.site_code is blank)",
            submission_id,
        )

    return SubmissionExportBundle(
        generated=generated,
        manifest_path=manifest_path,
    )

def build_ocean_sites_archive_mappings(
    session: Session,
    submission: Submission,
    archive_key: str,
    archive_config: dict[str, Any] | None = None,
) -> list[dict[str, str]]:
    """
    Build verified clean (local_path -> remote_path + expected_sha256) file
    mappings for outbound archive delivery. Fails closed unless EVERY file on
    the submission has scan_status == 'clean'.
    """
    from ocean_sites.utils import (
        load_ocean_sites_metadata,
        load_original_ocean_sites_metadata,
    )

    sub_id = str(submission.id)
    cfg = archive_config or {}
    packaging = str(cfg.get("packaging") or "ndbc_gdac").strip().lower()

    all_sub_files = session.execute(
        select(File).where(File.submission_id == sub_id).order_by(File.id.asc())
    ).scalars().all()
    if not all_sub_files:
        raise ValueError("At least one clean data file is required before archive delivery.")

    unclean_files = [
        f"{f.filename} ({f.scan_status})"
        for f in all_sub_files
        if str(f.scan_status or "").strip().lower() != "clean"
    ]
    if unclean_files:
        bad_list = ", ".join(unclean_files)
        raise ValueError(
            f"All submission files must pass scanning with status 'clean' before delivery (not clean: {bad_list})."
        )

    edited_meta = load_ocean_sites_metadata(session, sub_id)
    original_meta = load_original_ocean_sites_metadata(session, sub_id)
    if not edited_meta:
        raise ValueError(
            "Parsed NetCDF metadata is not available yet. Wait for file parsing to finish before submitting."
        )

    global_attrs = edited_meta.get("global_attributes") or {}
    site_code = str(global_attrs.get("site_code") or "").strip()
    if packaging == "ndbc_gdac" and not site_code:
        raise ValueError(
            "Global attribute 'site_code' is required to generate manifest.json for NDBC / GDAC delivery."
        )

    bundle = export_ocean_sites_submission(
        session=session,
        submission_id=sub_id,
        edited_metadata_dict=edited_meta,
        original_metadata_dict=original_meta,
    )

    user_email = (
        submission.dashboard_user.email
        if getattr(submission, "dashboard_user", None) and submission.dashboard_user.email
        else "unknown_user"
    )
    safe_user = user_email.replace("@", "_at_")
    safe_site = "".join(
        ch if (ch.isalnum() or ch in ("-", "_")) else "_"
        for ch in (site_code or "unknown_site")
    )

    transport_cfg = cfg.get("transport") or {}
    remote_dir_tmpl = str(transport_cfg.get("remote_dir") or "{submission_id}")
    remote_dir = remote_dir_tmpl.format(
        submission_id=sub_id,
        site_code=safe_site,
        dashboard_user=safe_user,
        archive_key=archive_key,
    ).strip("/")

    def _dest(rel_name: str) -> str:
        return f"{remote_dir}/{rel_name}" if remote_dir else rel_name

    mappings: list[dict[str, str]] = [
        {
            "local_path": str(bundle.generated.output_path),
            "remote_path": _dest(bundle.generated.output_path.name),
            "expected_sha256": bundle.generated.sha256,
        },
        {
            "local_path": str(bundle.generated.sha256_path),
            "remote_path": _dest(bundle.generated.sha256_path.name),
            "expected_sha256": compute_sha256(bundle.generated.sha256_path),
        },
    ]

    if packaging == "ndbc_gdac":
        if bundle.manifest_path is None or not bundle.manifest_path.is_file():
            raise ValueError("Failed to generate NDBC manifest.json for this submission.")
        mappings.append(
            {
                "local_path": str(bundle.manifest_path),
                "remote_path": _dest(bundle.manifest_path.name),
                "expected_sha256": compute_sha256(bundle.manifest_path),
            }
        )

    supp_files = [
        f for f in all_sub_files if f.category == FileCategory.SUPPLEMENTAL.value
    ]
    submission_dir = Path(UPLOAD_DIRECTORY) / sub_id
    for supp in supp_files:
        supp_path = submission_dir / supp.filename
        if supp_path.is_file():
            mappings.append(
                {
                    "local_path": str(supp_path),
                    "remote_path": _dest(f"supplemental/{Path(supp.filename).name}"),
                    "expected_sha256": compute_sha256(supp_path),
                }
            )

    return mappings