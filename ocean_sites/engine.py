from portal_core.engine import NetcdfPortalEngine
from ocean_sites.models import DataMode, DataType, FormatVersion, VarType
from ocean_sites.utils.netcdf_parser import OceanSitesNetcdfParser
from ocean_sites.utils.variable_types import (
    VAR_TYPE_COLORS,
    collect_instrument_variable_names,
    infer_special_variable_type,
)
from dash import dcc

class Engine(NetcdfPortalEngine):

    name = "ocean_sites"
    parser_class = OceanSitesNetcdfParser

    # First-class OceanSITES global attributes stored in portal_global_attrs JSONB.
    global_attr_fields = (
        "site_code",
        "platform_code",
        "data_mode",
        "data_type",
        "format_version",
        "update_interval",
    )

    variable_role_colors = VAR_TYPE_COLORS

    global_attr_enum_fields = {
        "data_mode": DataMode,
        "data_type": DataType,
        "format_version": FormatVersion,
    }
    variable_enum_fields = {
        "var_type": VarType,
    }

    def infer_variable_type(self, name: str):
        return infer_special_variable_type(name)

    def collect_special_variables(self, variables: list[dict]) -> dict[str, str]:
        return {
            name: "instrument"
            for name in collect_instrument_variable_names(variables)
        }

    def metadata_tabs(self):
        return [
            {"id": "about_this_file", "label": "Global Attributes", "icon": "🗃️"},
            {"id": "data_variables", "label": "Variables", "icon": "🏷️"},
        ]

    def metadata_tabs(self):
        return [
            {"id": "about_this_file", "label": "Global Attributes", "icon":"🗃️"},
            {"id": "data_variables", "label": "Variables", "icon": "🏷️"}
        ]

    def app_stores(self):
        return [
            dcc.Store(id='parsed-data-store'), # can be used to store any parsed data 
            dcc.Store(id='metadata-load-signal-store'), # Used to load and render metatadata from db upon metadata modal opening,=.
            dcc.Store(id='edited-parsed-data-store'), # used to store edited metadata (from the og parsed data). 
            dcc.Store(id='original-parsed-data-store'), # used to pull in the original metadata to make comparisons to updated metadata
            dcc.Store(id='metadata-diff-store'), # For storing the difference between the uploaded metadata and what's been edited
            dcc.Store(id='metadata-problems-store', data=[]), # Used to store validation problems in the metadata
            dcc.Store(id='metadata-validation-mode', data={}),
            dcc.Store(id='ocean-sites-download-nc-store'),
            dcc.Download(id='ocean-sites-nc-download'),
            dcc.Store(id='ocean-sites-pending-export-store'),
            dcc.Interval(
                id='ocean-sites-export-poll-interval',
                interval=1500,
                n_intervals=0,
                disabled=True,
            ),
        ]
        
    def apply_carryover_edits(
        self, submission_id: str, matched_edits: dict
    ) -> tuple[dict, dict, list[dict]] | None:
        from sqlalchemy.orm import Session
        from portal_core.constants import postgres_engine
        from portal_core.utils import get_data_files, app_logger as log
        from portal_core.utils.carryover import apply_matching_edits
        from ocean_sites.utils import (
            load_ocean_sites_metadata,
            load_original_ocean_sites_metadata,
            save_all_ocean_sites_metadata,
            validate_metadata,
        )
        from ocean_sites.callbacks.save_callbacks import (
            _check_submission_ownership,
            _persist_and_refresh_validation_counts,
        )
        from ocean_sites.tasks import export_submission_bundle_task

        _check_submission_ownership(submission_id, require_editable=False)

        df_data = get_data_files(submission_id, "data")
        filename = df_data.iloc[-1]["filename"] if not df_data.empty else None

        with Session(postgres_engine) as session:
            current = load_ocean_sites_metadata(session, submission_id)
            og = load_original_ocean_sites_metadata(session, submission_id)
            if not current or not og:
                return None

            merged = apply_matching_edits(current, matched_edits)
            save_all_ocean_sites_metadata(
                session=session,
                submission_id=submission_id,
                netcdf_metadata_dict=merged,
                is_new_upload=False,
            )

        merged["_submission_id"] = submission_id
        merged["_filename"] = filename
        og["_submission_id"] = submission_id
        og["_filename"] = filename

        problems = validate_metadata(merged, og, filename=filename)
        grid_rows = _persist_and_refresh_validation_counts(submission_id, problems)

        try:
            export_submission_bundle_task.delay(submission_id=str(submission_id))
        except Exception:
            log.exception(
                "Failed to enqueue export_submission_bundle_task after carryover for submission_id=%s",
                submission_id,
            )

        load_signal = {**merged, "_original_dict": og}
        return merged, load_signal, grid_rows

    def prepare_archive_delivery(
        self,
        session,
        submission,
        archive_key: str,
        archive_config: dict,
    ) -> list[dict[str, str]]:
        from ocean_sites.utils.submission_export import build_ocean_sites_archive_mappings

        return build_ocean_sites_archive_mappings(
            session=session,
            submission=submission,
            archive_key=archive_key,
            archive_config=archive_config,
        )