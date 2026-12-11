from __future__ import annotations

import logging
import os
from typing import Any

from sqlalchemy.orm import Session

from ocean_sites.utils import (
    load_ocean_sites_metadata,
    load_original_ocean_sites_metadata,
)
from ocean_sites.utils.submission_export import export_ocean_sites_submission
from portal_core.app_factory import celery_app
from portal_core.constants import postgres_engine

logger = logging.getLogger(__name__)

if os.environ.get("DASH_ENTERPRISE_ENV") == "WORKSPACE":
    celery_app.conf.task_default_queue = "ocean_sites_workspace"


@celery_app.task(
    name="ocean_sites.export_submission_bundle",
    bind=True,
    max_retries=2,
    default_retry_delay=5,
)
def export_submission_bundle_task(
    self,
    submission_id: str,
    source_file_id: int | None = None,
) -> dict[str, Any]:
    """
    Loads the saved + original OceanSITES metadata from Postgres, writes the
    metadata-patched .nc copy in generated/, generates the .sha256 sidecar and
    NDBC manifest.json, and upserts the FileCategory.GENERATED database row.
    """
    with Session(postgres_engine) as session:
        edited_metadata = load_ocean_sites_metadata(
            session=session,
            submission_id=submission_id,
        )
        original_metadata = load_original_ocean_sites_metadata(
            session=session,
            submission_id=submission_id,
        )

        bundle = export_ocean_sites_submission(
            session=session,
            submission_id=submission_id,
            edited_metadata_dict=edited_metadata,
            original_metadata_dict=original_metadata,
            source_file_id=source_file_id,
        )
        session.commit()

        result = {
            "submission_id": str(submission_id),
            "source_file_id": bundle.generated.source_file_id,
            "generated_file_id": bundle.generated.generated_file_id,
            "generated_filename": bundle.generated.relative_filename,
            "sha256": bundle.generated.sha256,
            "manifest_path": str(bundle.manifest_path) if bundle.manifest_path else None,
        }
        logger.info("Exported OceanSITES submission bundle: %s", result)
        return result