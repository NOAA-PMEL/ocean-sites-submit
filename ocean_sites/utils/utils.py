from typing import Optional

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
from ocean_sites.utils.variable_types import infer_special_variable_type
from portal_core.utils.metadata_diff import (
    UNIVERSAL_GLOBAL_ATTR_FIELDS,
    build_metadata_diff as _base_build_metadata_diff,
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
    
    _normalize_snapshot_vars(og_dict)
    if isinstance(og_dict.get("_initial_netcdf_metadata"), dict):
        _normalize_snapshot_vars(og_dict["_initial_netcdf_metadata"])
    return og_dict

def build_global_attributes_dict(
    site_code, platform_code, data_mode, data_type, format_version,
    update_interval, date_created, lat_min, lat_max, lon_min, lon_max,
    vertical_min, vertical_max, time_start, time_end, 
    extra_attr_key_ids, extra_attr_key_values, extra_attr_value_ids, extra_attr_value_values,
    extra_attrs_store=None,
):
    """
    Used in the save metadata and when changed the edited-parsed_store so
    the metadata diffs can be updated live.
    """
    removed_uids = {e['uid'] for e in (extra_attrs_store or []) if e.get('removed')}

    extra_keys_map = {k['index']: v for k, v in zip(extra_attr_key_ids, extra_attr_key_values)}
    extra_values_map = {k['index']: v for k, v in zip(extra_attr_value_ids, extra_attr_value_values)}
    live_extra_global_attrs = {}
    for uid, k in extra_keys_map.items():
        if uid in removed_uids:
            continue # soft-removed, exclude from  saved/current state
        v = extra_values_map.get(uid)
        if k and k.strip():
            live_extra_global_attrs[k.strip()] = v

    return {
        "site_code": site_code, "platform_code": platform_code, "data_mode": data_mode,
        "data_type": data_type, "format_version": format_version, "update_interval": update_interval,
        "date_created": date_created, "geospatial_lat_min": lat_min, "geospatial_lat_max": lat_max,
        "geospatial_lon_min": lon_min, "geospatial_lon_max": lon_max,
        "geospatial_vertical_min": vertical_min, "geospatial_vertical_max": vertical_max,
        "time_coverage_start": time_start, "time_coverage_end": time_end, 
        "extra_global_attrs": live_extra_global_attrs
    }

def build_variables_list(
    vars_store, standard_name_ids, standard_name_values, long_name_ids, long_name_values, units_ids, units_values, 
    fill_value_ids, fill_value_values, coordinate_ids, coordinate_values, 
    axis_ids, axis_values, flag_values_ids, flag_values_values,
    flag_meanings_ids, flag_meanings_values, 
    var_extra_attr_key_ids, var_extra_attr_key_values,
    var_extra_attr_value_ids, var_extra_attr_value_values,
    var_extra_stores=None
):
    """
    Used in the save metadata and when changed the edited-parsed_store so
    the metadata diffs can be updated live.
    """
    def _by_uids(ids, values):
        return {id_['index']: val for id_, val in zip(ids, values)}

    standard_name_map = _by_uids(standard_name_ids, standard_name_values)
    long_name_map = _by_uids(long_name_ids, long_name_values)
    units_map = _by_uids(units_ids, units_values)
    fill_values_map = _by_uids(fill_value_ids, fill_value_values)
    coordinate_map = _by_uids(coordinate_ids, coordinate_values)
    axis_map = _by_uids(axis_ids, axis_values)
    flag_values_map = _by_uids(flag_values_ids, flag_values_values)
    flag_meanings_map = _by_uids(flag_meanings_ids, flag_meanings_values)

    # Build per-variable store lookup and removed uids (skip unhydrated None stores)
    store_by_uid = {}
    removed_by_var = {}
    for entry in (var_extra_stores or []):
        var_uid = entry['id']['index']
        raw_data = entry.get('data')
        if raw_data is None:
            continue
        store_by_uid[var_uid] = raw_data
        removed_by_var[var_uid] = {e['uid'] for e in raw_data if e.get('removed')}

    mounted_extra_var_uids = {
        k_id['index'] for k_id in (var_extra_attr_key_ids or [])
    }

    extra_var_attrs_map = {}
    for k_id, k_val, v_val in zip(var_extra_attr_key_ids or [], var_extra_attr_key_values or [], var_extra_attr_value_values or []):
        var_uid = k_id['index']
        attr_uid = k_id['attr_uid']
        if attr_uid in removed_by_var.get(var_uid, set()):
            continue
        key_text = (k_val or '').strip()
        if not key_text:
            continue
        extra_var_attrs_map.setdefault(var_uid, {})[key_text] = v_val

    # uids with at least one mounted fixed-field input = expanded cards
    mounted = set()
    for ids in (standard_name_ids, long_name_ids, units_ids, fill_value_ids, coordinate_ids,
                axis_ids, flag_values_ids, flag_meanings_ids):
        mounted.update(id_['index'] for id_ in (ids or []))

    variables = []
    for var in (vars_store or []):
        uid = var.get('uid')
        var_type = var.get('var_type')
        attrs = var.get('attributes') or {}

        def live_or_stored(live_map, field):
            # membership test (not .get default) so a deliberately cleared
            # input stays empty rather than resurrecting the stored value
            return live_map[uid] if uid in live_map else attrs.get(field)

        if uid in mounted and uid in mounted_extra_var_uids:
            extra = extra_var_attrs_map.get(uid, {})
        elif uid in store_by_uid:
            # Derive extras from its store (respects removed flags)
            store_entries = store_by_uid[uid]
            extra = {
                (e.get('key') or '').strip(): e.get('value')
                for e in store_entries
                if not e.get('removed') and (e.get('key') or '').strip()
            }
        else:
            # Store not mounted/hydrated yet: preserve stored extra_attrs
            extra = dict(attrs.get('extra_attrs') or {})

        variable_dict = {
            "name": var.get('name'), "var_type": var_type, "dtype": var.get('dtype'),
            "dimensions": var.get('dimensions') or [],
            "extra_attrs": extra,
            "observed_values": var.get('observed_values'),
        }
        if var_type == 'data':
            variable_dict.update({
                "standard_name": live_or_stored(standard_name_map, 'standard_name'),
                "long_name": live_or_stored(long_name_map, 'long_name'),
                "units": live_or_stored(units_map, 'units'),
                "_FillValue": live_or_stored(fill_values_map, '_FillValue'),
                "coordinates": live_or_stored(coordinate_map, 'coordinates'),
            })
        elif var_type == "coordinate":
            variable_dict.update({
                "standard_name": live_or_stored(standard_name_map, 'standard_name'),
                "long_name": live_or_stored(long_name_map, 'long_name'),
                "units": live_or_stored(units_map, 'units'),
                "axis": live_or_stored(axis_map, 'axis'),
            })
        elif var_type == "qc":
            variable_dict.update({
                "long_name": live_or_stored(long_name_map, 'long_name'),
                "_FillValue": live_or_stored(fill_values_map, "_FillValue"),
                "flag_values": live_or_stored(flag_values_map, 'flag_values'),
                "flag_meanings": live_or_stored(flag_meanings_map, 'flag_meanings'),
            })
        elif var_type == "dm":
            variable_dict.update({
                "long_name": live_or_stored(long_name_map, 'long_name'),
                "flag_values": live_or_stored(flag_values_map, 'flag_values'),
                "flag_meanings": live_or_stored(flag_meanings_map, 'flag_meanings'),
            })
        elif var_type == "uncertainty":
            variable_dict.update({
                "long_name": live_or_stored(long_name_map, 'long_name'),
                "units": live_or_stored(units_map, 'units'),
                "_FillValue": live_or_stored(fill_values_map, '_FillValue'),
            })
        elif var_type == "instrument":
            variable_dict.update({
                "long_name": live_or_stored(long_name_map, 'long_name'),
            })
        variables.append(variable_dict)

    return variables

def _visible_problems(problems, mode, submission_id):
    """
    Used in variables callbacks for errors. Same quiet/loud
    rule as the About dataset tab
    """
    loud = bool(submission_id) and (mode or {}).get('loud_for') == submission_id
    if loud:
        return problems or []
    return [p for p in (problems or []) if p['kind'] != 'missing']
