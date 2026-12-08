from __future__ import annotations

import json
from pathlib import Path
from typing import Any


def resolve_contributor(user: Any) -> dict[str, str]:
    """Extract NDBC manifest contributor fields from the registered DashboardUser."""
    if user is None:
        raise ValueError("Submission has no associated DashboardUser")

    name = (user.display_name or user.email or "").strip()
    email = (user.email or "").strip()
    institution = (getattr(user, "institution", None) or "").strip()

    if not institution:
        people = getattr(user, "people", None) or []
        if people:
            org = getattr(people[0], "organization", None)
            if isinstance(org, list):
                org = org[0] if org else None
            institution = (getattr(org, "name", None) or "").strip()

    return {
        "name": name,
        "email": email,
        "institution": institution,
    }


def build_ndbc_manifest(
    nc_filename: str,
    site_code: str,
    contributor: dict[str, str],
) -> dict[str, Any]:
    clean_site = (site_code or "").strip()
    if not clean_site:
        raise ValueError("global_attributes.site_code is required for NDBC manifest.json")

    return {
        "file": {
            "name": Path(nc_filename).name,
            "site_code": clean_site,
            "format": "netCDF4",
        },
        "contributor": {
            "name": contributor.get("name", ""),
            "email": contributor.get("email", ""),
            "institution": contributor.get("institution", ""),
        },
        "GDAClocation": {
            "path": f"OceanSITES/DATA/{clean_site}/",
        },
    }


def write_ndbc_manifest(
    nc_filename: str,
    site_code: str,
    contributor: dict[str, str],
    output_dir: str | Path,
) -> Path:
    target_dir = Path(output_dir)
    target_dir.mkdir(parents=True, exist_ok=True)

    manifest = build_ndbc_manifest(
        nc_filename=nc_filename,
        site_code=site_code,
        contributor=contributor,
    )
    manifest_path = target_dir / "manifest.json"
    manifest_path.write_text(json.dumps(manifest, indent=4) + "\n", encoding="utf-8")
    return manifest_path