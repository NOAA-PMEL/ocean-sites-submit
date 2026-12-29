from portal_core.engine import NetcdfPortalEngine
from ocean_sites.models import DataMode, DataType, FormatVersion, VarType
from ocean_sites.utils.netcdf_parser import OceanSitesNetcdfParser
from ocean_sites.utils.variable_types import (
    OCEAN_SITES_EXTRA_VARIABLE_ROLES,
    VAR_TYPE_COLORS,
    collect_instrument_variable_names,
    infer_special_variable_type,
)
from dash import dcc

OCEAN_SITES_GLOBAL_ATTRIBUTE_FIELDS = (
    {"field": "site_code", "label": "Site code", "placeholder": "e.g. PAPA", "row": 1},
    {"field": "platform_code", "label": "Platform code", "placeholder": "e.g. PAPA", "row": 1},
    {
        "field": "data_mode",
        "label": "Data mode",
        "kind": "dropdown",
        "options": [{"label": m.label, "value": m.value} for m in DataMode],
        "row": 2,
    },
    {
        "field": "data_type",
        "label": "Data type",
        "kind": "dropdown",
        "options": [{"label": t.value, "value": t.value} for t in DataType],
        "row": 2,
    },
    {
        "field": "format_version",
        "label": "Format version",
        "kind": "dropdown",
        "options": [{"label": v.value, "value": v.value} for v in FormatVersion],
        "row": 2,
    },
    {
        "field": "update_interval",
        "label": "Update interval",
        "placeholder": "ISO 8601 duration or 'void'",
        "row": 3,
    },
    {
        "field": "date_created",
        "label": "Date created",
        "placeholder": "e.g. 2016-10-11T19:19:21Z",
        "monospace": True,
        "row": 3,
    },
)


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

    global_attribute_section_title = "Identification"
    global_attribute_fields = OCEAN_SITES_GLOBAL_ATTRIBUTE_FIELDS

    variable_role_colors = VAR_TYPE_COLORS
    extra_variable_roles = OCEAN_SITES_EXTRA_VARIABLE_ROLES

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

    def app_stores(self):
        return [
            *self.netcdf_app_stores(),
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

    def validate_metadata(
        self,
        current: dict,
        original: dict | None = None,
        *,
        global_extra_keys: list[str] | None = None,
        filename: str | None = None,
    ) -> list[dict]:
        from ocean_sites.utils import validate_metadata
        return validate_metadata(
            current,
            original,
            global_extra_keys=global_extra_keys,
            filename=filename,
        )

    def enqueue_post_save_export(self, submission_id: str) -> None:
        from ocean_sites.tasks import export_submission_bundle_task
        export_submission_bundle_task.delay(submission_id=str(submission_id))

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