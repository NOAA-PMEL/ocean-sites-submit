from typing import Optional

from portal_core.callbacks.netcdf_save_callbacks import (
    _visible_problems,
    build_global_attributes_dict_from_fields,
    build_variables_list as _base_build_variables_list,
)
from portal_core.utils.metadata_diff import (
    UNIVERSAL_GLOBAL_ATTR_FIELDS,
    build_metadata_diff as _base_build_metadata_diff,
)
from portal_core.utils.netcdf_parser import (
    _format_value_for_ui,
    _sanitize_for_json,
    load_netcdf_metadata,
    load_original_netcdf_metadata,
    save_netcdf_metadata,
)
from ocean_sites.models import (
    GLOBAL_ATTR_ENUM_FIELDS,
    OCEAN_SITES_GLOBAL_ATTR_FIELDS,
    VARIABLE_ENUM_FIELDS,
)
from ocean_sites.utils.variable_types import (
    OCEAN_SITES_EXTRA_VARIABLE_ROLES,
    infer_special_variable_type,
)


def build_metadata_diff(original: dict, current: dict, issues: list = None) -> dict:
    return _base_build_metadata_diff(
        original,
        current,
        issues=issues,
        fixed_global_fields=OCEAN_SITES_GLOBAL_ATTR_FIELDS + UNIVERSAL_GLOBAL_ATTR_FIELDS,
        global_enum_fields=GLOBAL_ATTR_ENUM_FIELDS,
        variable_enum_fields=VARIABLE_ENUM_FIELDS,
    )


def save_all_ocean_sites_metadata(
    session,
    submission_id: str,
    netcdf_metadata_dict: dict,
    is_new_upload: bool = False,
    filename: Optional[str] = None,
    prior_filename: Optional[str] = None,
    refresh_baseline: bool = False,
) -> list:
    return save_netcdf_metadata(
        session=session,
        submission_id=submission_id,
        netcdf_metadata_dict=netcdf_metadata_dict,
        is_new_upload=is_new_upload,
        filename=filename,
        prior_filename=prior_filename,
        refresh_baseline=refresh_baseline,
        portal_global_attr_fields=OCEAN_SITES_GLOBAL_ATTR_FIELDS,
        global_enum_fields=GLOBAL_ATTR_ENUM_FIELDS,
        variable_enum_fields=VARIABLE_ENUM_FIELDS,
    )


def load_ocean_sites_metadata(session, submission_id: str) -> Optional[dict]:
    return load_netcdf_metadata(
        session=session,
        submission_id=submission_id,
        portal_global_attr_fields=OCEAN_SITES_GLOBAL_ATTR_FIELDS,
        infer_variable_type=infer_special_variable_type,
    )


def load_original_ocean_sites_metadata(session, submission_id: str) -> Optional[dict]:
    return load_original_netcdf_metadata(
        session=session,
        submission_id=submission_id,
        infer_variable_type=infer_special_variable_type,
    )


def build_global_attributes_dict(
    site_code,
    platform_code,
    data_mode,
    data_type,
    format_version,
    update_interval,
    date_created,
    lat_min,
    lat_max,
    lon_min,
    lon_max,
    vertical_min,
    vertical_max,
    time_start,
    time_end,
    extra_attr_key_ids,
    extra_attr_key_values,
    extra_attr_value_ids,
    extra_attr_value_values,
    extra_attrs_store=None,
):
    pairs = [
        ("site_code", site_code),
        ("platform_code", platform_code),
        ("data_mode", data_mode),
        ("data_type", data_type),
        ("format_version", format_version),
        ("update_interval", update_interval),
        ("date_created", date_created),
        ("geospatial_lat_min", lat_min),
        ("geospatial_lat_max", lat_max),
        ("geospatial_lon_min", lon_min),
        ("geospatial_lon_max", lon_max),
        ("geospatial_vertical_min", vertical_min),
        ("geospatial_vertical_max", vertical_max),
        ("time_coverage_start", time_start),
        ("time_coverage_end", time_end),
    ]
    return build_global_attributes_dict_from_fields(
        global_field_ids=[{"field": k} for k, _ in pairs],
        global_field_values=[v for _, v in pairs],
        extra_attr_key_ids=extra_attr_key_ids,
        extra_attr_key_values=extra_attr_key_values,
        extra_attr_value_ids=extra_attr_value_ids,
        extra_attr_value_values=extra_attr_value_values,
        extra_attrs_store=extra_attrs_store,
    )

def build_variables_list(*args, **kwargs):
    kwargs.setdefault("variable_roles", OCEAN_SITES_EXTRA_VARIABLE_ROLES)
    return _base_build_variables_list(*args, **kwargs)