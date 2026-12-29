"""
Validation for Ocean Sites netCDF metadata. 

Takes the same dict shape produced by
build_global_attributes_dict() + build_variables_list() -- which is also
the shape the netCDF parser emits and the shape load_ocean_sites_metadata()
reconstructs -- and returns a flat list of problem dicts.

SeaVoX vocabularies are configured by attribute and collection code, fetched
on demand, and cached per collection in process.

    problems = validate_metadata(edited_dict, original_dict)

Each problem is a plain dict (JSON-safe, so it round-trips through dcc.Store):

    {
        'scope':           'global' | 'variable',
        'var_name':         None | 'TEMP',
        'field':            'data_mode',
        'severity':         'error' | 'warning',
        'message':          'Data Mode is required',
        'invalid_value':    'Realtime' | None,
        'valid_options':    ['R', 'P', 'D', 'M'] | None,
        'field_part':      'key' | 'value' | None,
        'link_text':        str | None,
        'link_url':         str | None,
        'also_fields':      ['geospatial_lat_min'] # highlight, but don't repeat the message (for when error is related to two related fields.)   
    }
"""
from __future__ import annotations

import json
import os
import re
import math
import numpy as np
from datetime import datetime, timezone, timedelta
from dataclasses import dataclass, asdict
from typing import Any, Optional
from urllib.parse import quote
from difflib import get_close_matches
from collections import Counter
import xml.etree.ElementTree as ET
try:
    from cf_units import Unit
except ImportError:
    Unit = None
from pydantic import ValidationError
from ocean_sites.models import (
    NetcdfGlobalAttributes,
    NetcdfVariable,
    NetcdfGlobalAttributesSchema,
    NetcdfDataVariableSchema,
    NetcdfCoordinateVariableSchema,
    NetcdfQCVariableSchema,
    NetcdfDMVariableSchema,
    NetcdfUncertaintyVariableSchema,
    NetcdfInstrumentVariableSchema,
)
from ocean_sites.models import GLOBAL_ATTR_ENUM_FIELDS
from portal_core.utils.metadata_diff import _coerce_enum
from ocean_sites.utils.variable_types import collect_instrument_variable_names
from portal_core.utils.vocabularies import get_file_mtime_ns, resolve_vocabulary_path


# --------------------------------------------------------------
# Contants
# --------------------------------------------------------------
ERROR = "error"
WARNING = "warning"

GLOBAL = "global"
VARIABLE = "variable"

_SCHEMA_BY_VAR_TYPE = {
    "data": NetcdfDataVariableSchema,
    "coordinate": NetcdfCoordinateVariableSchema,
    "qc": NetcdfQCVariableSchema,
    "dm": NetcdfDMVariableSchema,
    "uncertainty": NetcdfUncertaintyVariableSchema,
    "instrument": NetcdfInstrumentVariableSchema,
}

_NC_EXT_RE = re.compile(r"\.nc4?$", re.IGNORECASE)

_ISO8601_UTC_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(\.\d+)?Z$")
_ISO8601_DURATION_RE = re.compile(
    r"^P(?!T?$)(\d+Y)?(\d+M)?(\d+D)?(T(?!$)(\d+H)?(\d+M)?(\d+(?:\.\d+)?S)?)?$"
)
_OCEANSITES_TIME_UNITS_RE = re.compile(
    r"^(?P<unit>[A-Za-z_]+)\s+since\s+(?P<epoch>\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?Z)$"
)
_EXTRA_ISO_UTC_FIELDS = {"date_created", "date_modified", "date_issued", "date_update", "platform_deployment_date", "platform_recovery_date","time_coverage_start","time_coverage_end"}
_EXTRA_ISO_DURATION_FIELDS = {"time_coverage_duration", "time_coverage_resolution"}
_VARIABLE_ISO_UTC_FIELDS = {"sensor_data_start_date", "sensor_data_end_date"}

_DEP_SINGLE_COMPACT_RE = re.compile(
    r"^(?P<year>(?:19|20)\d{2})(?:(?P<month>0[1-9]|1[0-2])(?P<day>0[1-9]|[12]\d|3[01])?)?$"
)
_DEP_RANGE_RE = re.compile(
    r"^(?P<start>(?:19|20)\d{2}(?:(?:0[1-9]|1[0-2])(?:0[1-9]|[12]\d|3[01])?)?)"
    r"-(?P<end>(?:19|20)\d{2}(?:(?:0[1-9]|1[0-2])(?:0[1-9]|[12]\d|3[01])?)?)"
    r"(?P<suffix>(?:[A-Za-z][A-Za-z0-9_-]*|[-_][A-Za-z0-9_-]+))?$"
)
_DEP_ISO_YMD_RE = re.compile(
    r"^(?P<year>(?:19|20)\d{2})-(?P<month>0[1-9]|1[0-2])-(?P<day>0[1-9]|[12]\d|3[01])"
    r"(?P<suffix>(?:[A-Za-z][A-Za-z0-9_-]*|[-_][A-Za-z0-9_-]+))?$"
)
_DEP_COMPACT_DATE_SUFFIX_RE = re.compile(
    r"^(?P<date>(?:19|20)\d{2}(?:(?:0[1-9]|1[0-2])(?:0[1-9]|[12]\d|3[01])?)?)"
    r"(?P<suffix>(?:[A-Za-z][A-Za-z0-9_-]*|[-_][A-Za-z0-9_-]+))?$"
)
_LEADING_ISO_DATE_RE = re.compile(
    r"^(?P<year>\d{4})-(?P<month>0[1-9]|1[0-2])-(?P<day>0[1-9]|[12]\d|3[01])"
)

_FIXED_TIME_UNITS = {
    "s", "sec", "secs", "second", "seconds",
    "min", "mins", "minute", "minutes",
    "h", "hr", "hrs", "hour", "hours",
    "d", "day", "days",
}

_OCEANSITES_PARAMETER_MAP = {
    "AIRT": "air_temperature",
    "CAPH": "air_pressure",
    "CDIR": "direction_of_sea_water_velocity",
    "CNDC": "sea_water_electrical_conductivity",
    "CSPD": "sea_water_speed",
    "DEPTH": "depth",
    "DEWT": "dew_point_temperature",
    "DOX2": "moles_of_oxygen_per_unit_mass_in_sea_water",
    "DOXY": "mass_concentration_of_oxygen_in_sea_water",
    "DOXY_TEMP": "temperature_of_sensor_for_oxygen_in_sea_water",
    "DYNHT": "dynamic_height",
    "FLU2": "fluorescence",
    "HCSP": "sea_water_speed",
    "HEAT": "heat_content",
    "ISO17": "isotherm_depth",
    "LW": "surface_downwelling_longwave_flux_in_air",
    "OPBS": "optical_backscattering_coefficient",
    "PCO2": "surface_partial_pressure_of_carbon_dioxide_in_air",
    "PRES": "sea_water_pressure",
    "PSAL": "sea_water_practical_salinity",
    "RAIN": "rainfall_rate",
    "RAIT": "thickness_of_rainfall_amount",
    "RELH": "relative_humidity",
    "SDFA": "surface_downwelling_shortwave_flux_in_air",
    "SRAD": "isotropic_shortwave_radiance_in_air",
    "SW": "surface_downwelling_shortwave_flux_in_air",
    "TEMP": "sea_water_temperature",
    "UCUR": "eastward_sea_water_velocity",
    "UWND": "eastward_wind",
    "VAVH": "sea_surface_wave_significant_height",
    "VAVT": "sea_surface_wave_zero_upcrossing_period",
    "VCUR": "northward_sea_water_velocity",
    "VDEN": "sea_surface_wave_variance_spectral_density",
    "VDIR": "sea_surface_wave_from_direction",
    "VWND": "northward_wind",
    "WDIR": "wind_to_direction",
    "WSPD": "wind_speed"
}

_OCEANSITES_REVERSE_MAP = {}
for param, cf_name in _OCEANSITES_PARAMETER_MAP.items():
    _OCEANSITES_REVERSE_MAP.setdefault(cf_name, []).append(param)

# Entries map field, collection, display name, optional nested dict, and advice.
_SEAVOX_ATTRIBUTE_VOCABULARIES = {
    GLOBAL: (
        (
            "source",
            "L06",
            "SeaVoX Platform Categories",
            "extra_global_attrs",
            None,
        ),
        (
            "area",
            "C19",
            "SeaVoX salt and fresh water body gazetteer",
            "extra_global_attrs",
            "Consider renaming the 'area' attribute to 'sea_area' to match "
            "the OceanSITES v1.4 manual.",
        ),
        (
            "sea_area",
            "C19",
            "SeaVoX salt and fresh water body gazetteer",
            "extra_global_attrs",
            None,
        ),
    ),
    VARIABLE: (),
}

_SEAVOX_L22_ATTR_RE = re.compile(r"(?:^|_)seavox_l22_code$", re.IGNORECASE)
_SENSOR_ATTR_RE = re.compile(r"^sensor_")
_L22_ID_RE = re.compile(r"^[A-Z0-9]+$")

_QC_FLAG_VALUES = ("0", "1", "2", "3", "4", "7", "8", "9")
_QC_FLAG_MEANINGS = (
    "unknown",
    "good_data",
    "probably_good_data",
    "potentially_correctable_bad_data",
    "bad_data",
    "nominal_value",
    "interpolated_value",
    "missing_value",
)
_LEGACY_QC_INDICATOR_MAP = {
    str(code): meaning.replace("_", " ")
    for code, meaning in zip(_QC_FLAG_VALUES, _QC_FLAG_MEANINGS)
}
_VALID_QC_DTYPES = {"int8", "byte", "i1", "|i1"}

_QC_INDICATOR_VALUES = (
    "unknown",
    "good data",
    "probably good data",
    "potentially correctable bad data",
    "bad data",
    "nominal value",
    "interpolated value",
    "missing value",
)

_LEGACY_QC_PROCEDURE_MAP = {
    "1": "Ranges applied, bad data flagged",
    "2": "Data interpolated",
    "5": "Data manually reviewed",
    "6": "Data verified against model or other contextual information",
    "7": "Other QC process applied",
}

_RETIRED_QC_PROCEDURE_INFO = {
    "0": (
        "No QC performed",
        "Consider setting QC_indicator to 'unknown' (code 0).",
    ),
    "3": (
        "Sensor malfunctioning (data possibly useful)",
        "Consider setting QC_indicator to 'potentially correctable bad data' (code 3) "
        "(or 'bad data' if unrecoverable) and note details in 'comment'.",
    ),
    "4": (
        "Data missing",
        "Consider setting QC_indicator to 'missing value' (code 9).",
    ),
}

_RETIRED_QC_PROCEDURE_TARGET_QC = {
    "0": ("unknown",),
    "no qc performed": ("unknown",),
    "3": ("potentially correctable bad data", "bad data"),
    "sensor malfunctioning (data possibly useful)": ("potentially correctable bad data", "bad data"),
    "4": ("missing value",),
    "data missing": ("missing value",),
}

_GLOBAL_VOCAB_RULES = (
    ("QC_indicator", ("unknown", "excellent", "probably good", "mixed"), True),
    (
        "keywords_vocabulary",
        (
            "GCMD Science Keywords",
            "SeaDataNet Parameter Discovery Vocabulary",
            "AGU Index Terms",
        ),
        False,
    ),
    ("creator_type", ("person", "group", "institution", "position"), False),
    ("geospatial_vertical_positive", ("up", "down"), False),
)

_GLOBAL_VOCAB_MAP = {
    field: (valid_options, case_insensitive)
    for field, valid_options, case_insensitive in _GLOBAL_VOCAB_RULES
}

_CF_CONVENTION_RE = re.compile(r"\bCF-\d+(?:\.\d+)*\b")
_OCEANSITES_CONVENTION_RE = re.compile(r"\bOceanSITES\b")
_OTHER_QC_PROCESS_PREFIX_RE = re.compile(
    r"^other qc process applied\s*[:;\-(,]\s*\S+",
    re.IGNORECASE,
)

_PROCESSING_LEVEL_VALUES = (
    "Raw instrument data",
    "Instrument data that has been converted to geophysical values",
    "Post-recovery calibrations have been applied",
    "Data has been scaled using contextual information",
    "Known bad data has been replaced with null values",
    "Known bad data has been replaced with values based on surrounding data",
    "Ranges applied, bad data flagged",
    "Data interpolated",
    "Data manually reviewed",
    "Data verified against model or other contextual information",
    "Other QC process applied",
)

_DM_FLAG_VALUES = ("R", "P", "D", "M")
_DM_FLAG_MEANINGS = ("real-time", "provisional", "delayed-mode", "mixed")

_FLAG_SPECS = {
    "qc": ("QC", dict(zip(_QC_FLAG_VALUES, _QC_FLAG_MEANINGS)), _QC_FLAG_VALUES),
    "dm": ("DM", dict(zip(_DM_FLAG_VALUES, _DM_FLAG_MEANINGS)), _DM_FLAG_VALUES[:3]),
}

_HORIZONTAL_COORDINATE_REFERENCE_FRAME = "urn:ogc:def:crs:EPSG::4326"
_VERTICAL_COORDINATE_REFERENCE_FRAMES = {
    "down": "urn:ogc:def:crs:EPSG::5831",
    "up": "urn:ogc:def:crs:EPSG::5829",
}
_VERTICAL_REFERENCES = (
    "sea_level",
    "mean_sea_level",
    "mean_lower_low_water",
    "wgs84_geoid",
)

_COORDINATE_VALID_RANGES = {
    "Y": {"valid_min": -90.0, "valid_max": 90.0},
    "X": {"valid_min": -180.0, "valid_max": 180.0},
}

_SPATIAL_AXIS_MIN_FIELDS = {
    "X": "geospatial_lon_min",
    "Y": "geospatial_lat_min",
    "Z": "geospatial_vertical_min",
}

_AXIS_ORDER = {"T": 0, "Z": 1, "Y": 2, "X": 3}

_FILL_VALUE_ALIAS_RE = re.compile(r"^_*fill[\s_-]*value_*$", re.IGNORECASE)
_FILL_ATTR_RE = re.compile(r"^_*(?:fill|missing)[\s_-]*value_*$", re.IGNORECASE)

_CF_ATTR_NAME_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_]*$")

_SENSOR_MOUNT_VALUES = (
    "mounted_on_fixed_structure",
    "mounted_on_surface_buoy",
    "mounted_on_mooring_line",
    "mounted_on_bottom_lander",
    "mounted_on_moored_profiler",
    "mounted_on_glider",
    "mounted_on_shipborne_fixed",
    "mounted_on_shipborne_profiler",
    "mounted_on_seafloor_structure",
    "mounted_on_benthic_node",
    "mounted_on_benthic_crawler",
    "mounted_on_surface_buoy_tether",
    "mounted_on_seafloor_structure_riser",
    "mounted_on_fixed_subsurface_vertical_profiler",
)

_SENSOR_ORIENTATION_VALUES = ("downward", "upward", "horizontal")

_UNITS_METADATA_TEMPERATURE_VALUES = (
    "temperature: on_scale",
    "temperature: difference",
    "temperature: unknown",
)

_CF_CELL_METHODS = frozenset({
    "point",
    "sum",
    "mean",
    "maximum",
    "minimum",
    "mid_range",
    "standard_deviation",
    "variance",
    "mode",
    "median",
})

# Matches `<dim_or_coord>: <method>` while ignoring parenthesized `(<qualifier>: ...)` clauses
_CELL_METHOD_ENTRY_RE = re.compile(
    r"(?:^|(?<=\s|\)))([A-Za-z0-9_]+(?:\s*:\s*[A-Za-z0-9_]+)*)\s*:\s*([A-Za-z_]+)"
)

# Same list save_all_ocean_sites_metadata() casts before insertion. Kept in sync so the validator sees the same types the DB will.
VARIABLE_STRING_FIELDS = (
    "_FillValue", "flag_values", "flag_meanings", "axis", "standard_name", "units"
)

def _labels_for(model) -> dict:
    """"Pull the human labels off the SQL Alchemy column info dicts"""
    return {
        c.name: (c.info or {}).get("label", c.name)
        for c in model.__table__.columns
    }

_OCEAN_SITES_GLOBAL_LABELS = {
    "site_code": "Site Code",
    "platform_code": "Platform Code",
    "data_mode": "Data Mode",
    "data_type": "Data Type",
    "format_version": "Format Version",
    "update_interval": "Update Interval",
}
_GLOBAL_LABELS = {**_labels_for(NetcdfGlobalAttributes), **_OCEAN_SITES_GLOBAL_LABELS}
_VARIABLE_LABELS = _labels_for(NetcdfVariable)
_GLOBAL_FIELDS = set(_GLOBAL_LABELS)
_VARIABLE_FIELDS = set(_VARIABLE_LABELS)

_NON_ATTR_GLOBAL_FIELDS = {"extra_global_attrs", "file_id", "nc_file_id"}
_TOP_LEVEL_GLOBAL_ATTRS = (
    set(NetcdfGlobalAttributesSchema.model_fields) - _NON_ATTR_GLOBAL_FIELDS
)

_NON_ATTR_VAR_FIELDS = {
    "name", "var_type", "dtype", "dimensions", "extra_attrs", "observed_values", "_FillValue",
}
_TOP_LEVEL_VARIABLE_ATTRS_BY_TYPE = {
    vt: {
        (field_info.alias or name)
        for name, field_info in schema.model_fields.items()
    } - _NON_ATTR_VAR_FIELDS
    for vt, schema in _SCHEMA_BY_VAR_TYPE.items()
}

_CANONICAL_ATTRS_BY_SCOPE = {
    GLOBAL: (
        # Conventions
        "Conventions",
        # QC & DM
        "QC_indicator",
        "data_mode",
        # Datetimes
        "date_created",
        "date_modified",
        "date_issued",
        "time_coverage_start",
        "time_coverage_end",
        "platform_deployment_date",
        "platform_recovery_date",
        # Cruise & Ship ICES / ExpoCode
        "platform_deployment_ship_ICES_code",
        "platform_recovery_ship_ICES_code",
        "platform_deployment_cruise_ExpoCode",
        "platform_recovery_cruise_ExpoCode",
    ),
    VARIABLE: (
        # QC & DM
        "QC_indicator",
        "DM_indicator",
        # Units
        "units",
    ),
}

_BOUND_PAIRS = (
    ("geospatial_lat_min", "geospatial_lat_max", "numeric", ERROR),
    ("geospatial_lon_min", "geospatial_lon_max", "numeric", ERROR),
    ("geospatial_vertical_min", "geospatial_vertical_max", "numeric", ERROR),
    ("time_coverage_start", "time_coverage_end", "datetime", ERROR),
    ("platform_deployment_date", "platform_recovery_date", "datetime", WARNING),
)

_ICES_CODE_RE = re.compile(r"^[A-Z0-9]{4}$")
_EXPOCODE_RE = re.compile(r"^(?P<ices>[A-Z0-9]{4})(?P<year>\d{4})(?P<month>\d{2})(?P<day>\d{2})$")

_CRUISE_SHIP_PAIRS = (
    ("platform_deployment_ship_ICES_code", "platform_deployment_cruise_ExpoCode"),
    ("platform_recovery_ship_ICES_code", "platform_recovery_cruise_ExpoCode"),
)

# Splits snake_case, SCREAMING_SNAKE, camelCase, PascalCase, and ACRONYMWords
_ATTR_TOKEN_RE = re.compile(r"[A-Z]+(?=[A-Z][a-z]|[^A-Za-z]|$)|[A-Z]?[a-z]+|\d+")

_ATTR_TOKEN_SYNONYMS = {
    # QC & DM
    "qc": ("quality", "control"),
    "dm": ("data", "mode"),
    # Conventions & Units
    "convention": ("conventions",),
    "unit": ("units",),
    # Datetimes
    "create": ("created",),
    "creation": ("created",),
    "update": ("modified",),
    "updated": ("modified",),
    "modify": ("modified",),
    "modification": ("modified",),
    "issue": ("issued",),
}

def _singleton_spatial_bounds(current: dict) -> set:
    dimension_sizes = {
        dimension.get("name"): dimension.get("size")
        for dimension in current.get("dimensions") or []
        if isinstance(dimension, dict) and dimension.get("name") is not None
    }
    dimensions_by_axis = {axis: set() for axis in _SPATIAL_AXIS_MIN_FIELDS}
    for variable in current.get("variables") or []:
        if not isinstance(variable, dict):
            continue
        axis = variable.get("axis")
        if not isinstance(axis, str):
            continue
        axis = axis.strip().upper()
        if axis not in dimensions_by_axis:
            continue

        dimensions = variable.get("dimensions")
        if isinstance(dimensions, str):
            dimensions = dimensions.split()
        if isinstance(dimensions, (list, tuple)):
            dimensions_by_axis[axis].update(
                name for name in dimensions if isinstance(name, str)
            )

    return {
        _SPATIAL_AXIS_MIN_FIELDS[axis]
        for axis, dimension_names in dimensions_by_axis.items()
        if dimension_names and all(
            isinstance(dimension_sizes.get(name), int)
            and not isinstance(dimension_sizes.get(name), bool)
            and 0 <= dimension_sizes[name] <= 1
            for name in dimension_names
        )
    }

def _cross_field_problems(
    g: dict, allow_equal_bounds: Optional[set] = None
) -> list:
    """
    Here rather than in the pydantic shcema because a mode_validator(mode='after')
    only runs once every field has validated -- one bad data_mode and the bounds would 
    never get checked
    """
    out = []
    allow_equal_bounds = allow_equal_bounds or set()
    extra = g.get("extra_global_attrs") or {}

    def _get_bound(field: str) -> tuple[Any, bool]:
        if field in g and g.get(field) is not None:
            return g.get(field), False
        if isinstance(extra, dict) and field in extra:
            return extra.get(field), True
        return None, False

    for lo, hi, kind, severity in _BOUND_PAIRS:
        a, a_is_extra = _get_bound(lo)
        b, b_is_extra = _get_bound(hi)
        is_extra = a_is_extra or b_is_extra

        if a is None or b is None or isinstance(a, bool) or isinstance(b, bool):
            continue

        if kind == "datetime":
            dt_a = _parse_iso8601_utc(a)
            dt_b = _parse_iso8601_utc(b)
            if dt_a is None or dt_b is None:
                continue
            invalid_bounds = dt_a > dt_b
            msg = (
                f"{hi} must be on or after {lo} (OceanSITES §2.2)."
                if is_extra
                else "End date must be on or after the start date"
            )
        else:
            try:
                a_num, b_num = float(a), float(b)
            except (TypeError, ValueError):
                continue
            invalid_bounds = a_num > b_num
            msg = "Maximum must be greater than or equal to the minimum"

        if not invalid_bounds:
            continue
        out.append(Problem(
            scope=GLOBAL,
            field=hi,
            severity=severity,
            message=msg,
            also_fields=(lo,),
            field_part="value" if is_extra else None,
        ))

    end_val, end_is_extra = _get_bound("time_coverage_end")
    dt_end = _parse_iso8601_utc(end_val)
    if dt_end is not None and dt_end > datetime.now(timezone.utc):
        out.append(Problem(
            scope=GLOBAL,
            field="time_coverage_end",
            severity=WARNING,
            message=(
                f"time_coverage_end ({end_val}) is in the future relative to the current UTC time."
            ),
            invalid_value=str(end_val),
            field_part="value" if end_is_extra else None,
        ))
    return out

def _geospatial_observed_bounds_problems(g: dict, variables: Any) -> list[Problem]:
    """Compare reported geospatial_*_min/max against parsed coordinate array min/max."""
    if not isinstance(variables, list):
        return []

    extra_globals = g.get("extra_global_attrs") or {}

    def _get_bound(field: str) -> tuple[Optional[float], Any, bool]:
        raw = None
        is_extra = False
        if field in g and g.get(field) is not None:
            raw = g.get(field)
        elif isinstance(extra_globals, dict) and field in extra_globals:
            raw = extra_globals.get(field)
            is_extra = True
        if raw is None or isinstance(raw, bool):
            return None, None, is_extra
        try:
            num = float(raw)
        except (TypeError, ValueError):
            return None, raw, is_extra
        return (num if math.isfinite(num) else None), raw, is_extra

    axis_observed: dict[str, dict] = {}
    for var in variables:
        if not isinstance(var, dict):
            continue
        obs = var.get("observed_values")
        if not isinstance(obs, dict) or "min" not in obs or "max" not in obs:
            continue
        try:
            obs_min = float(obs["min"])
            obs_max = float(obs["max"])
        except (TypeError, ValueError):
            continue
        if not (math.isfinite(obs_min) and math.isfinite(obs_max)):
            continue

        extra_attrs = var.get("extra_attrs") if isinstance(var.get("extra_attrs"), dict) else {}
        axis = (var.get("axis") or extra_attrs.get("axis") or "").strip().upper()
        name = str(var.get("name") or "").strip().upper()
        std_name = str(var.get("standard_name") or extra_attrs.get("standard_name") or "").strip().lower()
        units = str(var.get("units") or extra_attrs.get("units") or "").strip().lower()

        if axis not in ("Y", "X", "Z"):
            if name in ("LATITUDE", "LAT") or std_name == "latitude":
                axis = "Y"
            elif name in ("LONGITUDE", "LON") or std_name == "longitude":
                axis = "X"
            elif name in ("DEPTH", "PRES", "PRESSURE", "HEIGHT", "ALTITUDE") or std_name in (
                "depth", "sea_water_pressure", "height", "altitude"
            ):
                axis = "Z"

        if axis in ("Y", "X", "Z"):
            if axis not in axis_observed:
                axis_observed[axis] = {
                    "min": obs_min,
                    "max": obs_max,
                    "units": units,
                    "var_names": [var.get("name")],
                }
            else:
                entry = axis_observed[axis]
                entry["min"] = min(entry["min"], obs_min)
                entry["max"] = max(entry["max"], obs_max)
                if not entry["units"] and units:
                    entry["units"] = units
                entry["var_names"].append(var.get("name"))

    specs = (
        ("Y", "geospatial_lat_min", "geospatial_lat_max", "latitude", "°", 5.0),
        ("X", "geospatial_lon_min", "geospatial_lon_max", "longitude", "°", 5.0),
        ("Z", "geospatial_vertical_min", "geospatial_vertical_max", "vertical coordinate", " m", None),
    )

    out: list[Problem] = []

    for axis, min_field, max_field, label, default_unit_str, default_pad in specs:
        obs = axis_observed.get(axis)
        if not obs:
            continue

        obs_min, obs_max = obs["min"], obs["max"]
        if axis == "Z":
            tol = 1.0
            u = obs["units"]
            if u in ("dbar", "decibar", "decibars"):
                max_pad, unit_str = 500.0, " dbar"
            elif u in ("bar", "bars"):
                max_pad, unit_str = 50.0, " bar"
            elif u in ("pa", "pascal", "pascals"):
                max_pad, unit_str = 5_000_000.0, " Pa"
            else:
                max_pad, unit_str = 500.0, default_unit_str
        else:
            tol = 0.01
            max_pad, unit_str = default_pad, default_unit_str

        rep_min, raw_min, min_extra = _get_bound(min_field)
        rep_max, raw_max, max_extra = _get_bound(max_field)
        if rep_min is not None and rep_max is not None and rep_max < rep_min:
            continue

        if rep_min is not None:
            if obs_min < rep_min - tol:
                out.append(Problem(
                    scope=GLOBAL,
                    field=min_field,
                    severity=WARNING,
                    message=(
                        f"The lowest observed {label} is {obs_min:g}, "
                        f"which is less than {raw_min}."
                    ),
                    invalid_value=raw_min,
                    field_part="value" if min_extra else None,
                ))
            elif (obs_min - rep_min) > max_pad:
                out.append(Problem(
                    scope=GLOBAL,
                    field=min_field,
                    severity=WARNING,
                    message=(
                        f"The lowest observed {label} is {obs_min:g}, which is more than "
                        f"{max_pad:g}{unit_str} above {raw_min}."
                    ),
                    invalid_value=raw_min,
                    field_part="value" if min_extra else None,
                ))

        if rep_max is not None:
            if obs_max > rep_max + tol:
                out.append(Problem(
                    scope=GLOBAL,
                    field=max_field,
                    severity=WARNING,
                    message=(
                        f"The highest observed {label} is {obs_max:g}, "
                        f"which is greater than {raw_max}."
                    ),
                    invalid_value=raw_max,
                    field_part="value" if max_extra else None,
                ))
            elif (rep_max - obs_max) > max_pad:
                out.append(Problem(
                    scope=GLOBAL,
                    field=max_field,
                    severity=WARNING,
                    message=(
                        f"The highest observed {label} is {obs_max:g}, which is more than "
                        f"{max_pad:g}{unit_str} below {raw_max}."
                    ),
                    invalid_value=raw_max,
                    field_part="value" if max_extra else None,
                ))

    return out
        
def _parse_iso8601_utc(val: Any) -> Optional[datetime]:
    """Return a timezone-aware UTC datetime if val matches strict YYYY-MM-DDThh:mm:ssZ, else None."""
    if isinstance(val, bytes):
        val = val.decode(errors="replace")
    if not isinstance(val, str):
        return None
    s = val.strip()
    if not _ISO8601_UTC_RE.match(s):
        return None
    try:
        return datetime.fromisoformat(s.replace("Z", "+00:00"))
    except ValueError:
        return None

def _extra_datetime_problems(g: dict) -> list:
    out = []
    extra = g.get("extra_global_attrs") or {}

    for key, raw_val in extra.items():
        if isinstance(raw_val, bytes):
            raw_val = raw_val.decode(errors="replace")
        if raw_val is None or (isinstance(raw_val, str) and not raw_val.strip()):
            continue

        val = raw_val.strip() if isinstance(raw_val, str) else raw_val
        canonical = _resolve_canonical_attr(key, GLOBAL) or key

        if canonical in _EXTRA_ISO_UTC_FIELDS:
            if _parse_iso8601_utc(val) is None:
                out.append(Problem(
                    scope=GLOBAL,
                    field=key,
                    severity=WARNING,
                    message=(
                        f"'{val}' is not a valid ISO 8601 UTC datetime. "
                        "Expected format: YYYY-MM-DDThh:mm:ssZ"
                    ),
                    invalid_value=val if isinstance(val, (str, int, float, bool)) else None,
                    field_part="value",
                ))
        elif canonical in _EXTRA_ISO_DURATION_FIELDS:
            if not (isinstance(val, str) and _ISO8601_DURATION_RE.match(val)):
                out.append(Problem(
                    scope=GLOBAL,
                    field=key,
                    message=(
                        f"'{val}' is not a valid {key}. "
                        "Use ISO 8601 duration format (e.g. P1Y, P6M, PT12H, P1DT6H)."
                    ),
                    invalid_value=val if isinstance(val, (str, int, float, bool)) else None,
                    field_part="value",
                ))

    return out
# --------------------------------------------------------------
# Problem
# --------------------------------------------------------------
@dataclass(frozen=True) # frozen=True makes it immutable.
class Problem:
    scope: str
    field: str
    message: str
    severity: str = ERROR
    kind: str = "invalid"
    var_name: Optional[str] = None
    invalid_value: Any = None
    valid_options: Optional[list] = None
    also_fields: tuple = ()
    link_text: Optional[str] = None
    link_url: Optional[str] = None
    field_part: Optional[str] = None

    @property
    def key(self):
        """Identity for de-duplication: one problem per input part per record."""
        return (self.scope, self.var_name, self.field, self.field_part)

# --------------------------------------------------------------
# Normalisation
# --------------------------------------------------------------
def _blank_to_none(value):
    """
    An empty text input arrives as '' and pydantic happily accepts '' for a 
    required str, so blanks have to become None before validating or nothing
    is ever reported or missing.
    """
    if isinstance(value, str) and not value.strip():
        return None
    if isinstance(value, float) and math.isnan(value):
        return None
    return value

def _clean(d: dict) -> dict:
    """Blank-strip, then stringify the columns the DB stores as text."""
    return {k: _blank_to_none(v) for k, v in (d or {}).items()}

def _clean_variable(var: dict) -> dict:
    """Blank-strip, then stringify the columsn the DB stores as text."""
    cleaned = _clean(var)
    dimensions = cleaned.get("dimensions")
    if isinstance(dimensions, (list, tuple)):
        cleaned["dimensions"] = " ".join(str(dimension) for dimension in dimensions)
    for name in VARIABLE_STRING_FIELDS:
        value = cleaned.get(name)
        if value is not None and not isinstance(value, str):
            cleaned[name] = str(value)
    return cleaned

# --------------------------------------------------------------
# Turning pydantic errors into Problems
# --------------------------------------------------------------
def _humanize(err: dict, labels: dict) -> str:
    """
    Pydantic's default messages are accurate but not addressed to anyone.
    Rewrite the two or three that come up constantly; pass the rest through.
    """
    loc = err.get("loc") or ()
    name = loc[0] if loc else None
    label = labels.get(name, name)
    etype = err.get("type", "")
    msg = err.get("msg", "")

    # A required field we handed None -- i.e. the user left it empty
    if etype == "missing" or err.get("input",  "__sentinel__") is None:
        return f"{label} is required."

    if etype == "enum":
        # Inputs should be 'R', 'P', 'D' or 'M'
        options = msg.split("should be", 1)[-1].strip()
        return f"{label} must be {options}."

    if etype.startswith("float") or etype.startswith("int"):
        return f"{label} must be a number"

    # Custom validators (ISO 8601, update_interval) already writes good prose
    return msg.removeprefix("Value error, ")

def _fields_named_in(message: str, known: set) -> list:
    """
    Model-level validators (check_spatial_bounds, for example) have no field location, so
    attribute them by which known field names appear in the message. Works for any future
    cross-field check as long as its message names the fields.
    """
    hits = [f for f in known if f in message]
    # Longest first, so 'geospatial_lat_min' wins over a hypothetical 'lat'
    return sorted(hits, key=lambda f: (-len(f), message.index(f)))

def _problems_from_error(err: dict, scope: str, labels: dict, known: set, var_name: str = None) -> list:
    loc = err.get("loc") or ()
    message = _humanize(err, labels)
    is_missing = err.get("type") == "missing" or err.get("input", "__s__") is None

    if loc: 
        return [Problem(
            scope=scope,
            var_name=var_name,
            field=str(loc[0]),
            message=message,
            kind="missing" if is_missing else "invalid",
            invalid_value=err.get("input")
        )]

    # No location: a model_validator. Attribute it to the fileds it names
    named = _fields_named_in(err.get("msg", ""), known)
    if not named:
        return [Problem(scope=scope, var_name=var_name, field="_record", message=message)]

    # Point at the last field mentioned - in "min must be less than max" that
    # is the max, which is usually the one the reader should look at.
    primary = named[-1] if len(named) > 1 else named[0]
    others = tuple(f for f in named if f != primary)
    return [Problem(
        scope=scope,
        var_name=var_name,
        field=primary,
        message=message,
        also_fields=others
    )]

# --------------------------------------------------------------
# Enum values lost at parse time
# --------------------------------------------------------------
def _enum_loss_problems(current_globals: dict, original_globals: dict) -> list:
    """
    _strip_invalid_enum_fields() drops an unparseable enum and saves NULL, so
    the user sees an empty dropdown with no explanation. The original value 
    survives in og_netcdf_metadata, so reover it and say waht was lost.

    Only fires when the field is *still* empty. Once the user picks a valid
    value there is nothing to warn about -- the diff already tells the story.
    """
    problems = []
    for name, enum_cls in GLOBAL_ATTR_ENUM_FIELDS.items():
        if current_globals.get(name) is not None:
            continue

        raw = _blank_to_none((original_globals or {}).get(name))
        if raw is None:
            continue
        if _coerce_enum(raw, enum_cls) is not None:
            continue # was valid' the user cleared it themselves

        options = [str(e.value) for e in enum_cls]
        label = _GLOBAL_LABELS.get(name, name)
        problems.append(Problem(
            scope=GLOBAL,
            field=name,
            message=(
                f"Your file said {raw!r}, which isn't a valid {label}. "
                f"Choose one of {', '.join(options)}."
            ),
            invalid_value=raw,
            valid_options=options
        ))
    return problems

# --------------------------------------------------------------
# Catch if you created an attribute that already exists
# --------------------------------------------------------------
def _duplicate_extra_key_problems(
    raw_keys: list[str],
    scope: str,
    var_name: Optional[str] = None,
) -> list[Problem]:
    """Flag exact duplicate keys in extra-attribute UI rows before dict() collapses them."""
    cleaned = [k.strip() for k in (raw_keys or []) if isinstance(k, str) and k.strip()]
    return [
        Problem(
            scope=scope,
            var_name=var_name,
            field=key,
            field_part="key",
            severity=ERROR,
            message=(
                f"Duplicate attribute '{key}' appears {count} times. "
                "NetCDF files cannot have duplicate attribute names; remove or rename one row."
            ),
            invalid_value=key,
        )
        for key, count in Counter(cleaned).items()
        if count > 1
    ]

# --------------------------------------------------------------
# Entry point
# --------------------------------------------------------------
def validate_metadata(current: dict, original: dict = None,
    global_extra_keys: Optional[list[str]] = None,
    filename: Optional[str] = None,
    ) -> list:
    """
    Validate a full metadata dict. 'original' is og_netcdf_metadata and is
    optional -- pass it to get the better "your file said X" messages on
    enum fields that were dropped at parse time.

    Returns a list of plain dicts, ordered globals-first then variables in 
    store order.
    """
    problems: list = []
    seen: set = set()
    seen_missing_keys: set = set()
    seen_global_pairs: set[frozenset[str]] = set()

    def add(p: Problem):
        if p.scope == GLOBAL and p.also_fields and "filename" not in p.also_fields and p.field != "filename":
            pair = frozenset((p.field, *p.also_fields))
            if pair in seen_global_pairs:
                return
            seen_global_pairs.add(pair)

        if p.scope == GLOBAL and p.kind == "missing" and p.key in seen_missing_keys:
            return

        dedup_key = (p.key, p.message)
        if dedup_key in seen:
            return
        seen.add(dedup_key)
        seen_missing_keys.add(p.key)
        problems.append(p)

    current = current or {}
    globals_clean = _clean(current.get("global_attributes") or {})
    original_globals = (original or {}).get("global_attributes") or {}
    allow_equal_bounds = _singleton_spatial_bounds(current)

    # Enum-loss first, so its message besats the generic "is reqwuired"
    for p in _enum_loss_problems(globals_clean, original_globals):
        add(p)

    #Next check that the file name matches OceanSITES specifications
    resolved_filename = (
        filename
        or current.get("_filename")
        or current.get("filename")
        or current.get("file_name")
        or (original or {}).get("_filename")
        or (original or {}).get("filename")
        or (original or {}).get("file_name")
    )
    for p in _filename_problems(globals_clean, resolved_filename):
        add(p)

    # Cross-field next-- these run whether or not the field checks pass
    for p in _cross_field_problems(globals_clean, allow_equal_bounds):
        add(p)

    # Compare reported geospatial min/max against observed coordinate array bounds
    for p in _geospatial_observed_bounds_problems(globals_clean, current.get("variables")):
        add(p)

    #Check whether datetime fields are in ISO 8601 format
    for p in _extra_datetime_problems(globals_clean):
        add(p)

    try:
        NetcdfGlobalAttributesSchema.model_validate(
            globals_clean,
            context={"allow_equal_bounds": allow_equal_bounds},
        )
    except ValidationError as exc:
        for err in exc.errors():
            for p in _problems_from_error(err, GLOBAL, _GLOBAL_LABELS, _GLOBAL_FIELDS):
                add(p)

    for p in _thredds_site_code_problems(globals_clean):
        add(p)
    for p in _processing_level_problems(
        globals_clean.get("extra_global_attrs"), GLOBAL
    ):
        add(p)
    for p in _qc_procedure_problems(
        globals_clean.get("extra_global_attrs"), GLOBAL
    ):
        add(p)
    for p in _seavox_vocabulary_problems(globals_clean, GLOBAL):
        add(p)
    for p in _global_vocabulary_problems(globals_clean):
        add(p)
    for p in _ices_and_expocode_problems(globals_clean):
        add(p)
    for p in _duplicate_extra_key_problems(global_extra_keys, GLOBAL):
        add(p)
    for p in _attribute_name_problems(
        globals_clean.get("extra_global_attrs"), GLOBAL
    ):
        add(p)

    raw_variables = current.get("variables") or []
    instrument_var_names = collect_instrument_variable_names(raw_variables)
    variables = []
    for var in raw_variables:
        if isinstance(var, dict) and var.get("name") in instrument_var_names and var.get("var_type") == "data":
            variables.append({**var, "var_type": "instrument"})
        else:
            variables.append(var)
    for var in variables:
        for p in _validate_variable(var):
            add(p)
    for p in _fill_value_data_mismatch_problems(
        variables,
        (original or {}).get("variables"),
    ):
        add(p)
    for p in _flag_data_values_problems(variables):
        add(p)
    for p in _qc_indicator_vs_array_problems(variables):
        add(p)
    for p in _ancillary_variable_problems(variables):
        add(p)
    for p in _ancillary_reference_problems(variables):
        add(p)
    for p in _missing_ancillary_reference_problems(variables):
        add(p)
    for p in _qc_coverage_problems(variables):
        add(p)
    for p in _instrument_reference_problems(variables):
        add(p)
    for p in _coordinate_attribute_problems(variables):
        add(p)
    for p in _dimension_order_problems(variables):
        add(p)
    for p in _cell_methods_problems(variables):
        add(p)
    for p in _data_mode_problems(globals_clean, variables):
        add(p)

    return [asdict(p) for p in problems]

def _validate_variable(var: dict) -> list:
    name = var.get("name") or "(unamed)"
    var_type = var.get("var_type")
    schema = _SCHEMA_BY_VAR_TYPE.get(var_type)

    if schema is None:
        return [Problem(
            scope=VARIABLE,
            var_name=name,
            field='var_type',
            message=(
                f"{var_type!r} isn't a variable type this portal understands. "
                f"Expected one of {', '.join(_SCHEMA_BY_VAR_TYPE)}"
            ),
            invalid_value=var_type,
            valid_options=list(_SCHEMA_BY_VAR_TYPE)
        )]

    cleaned_var = _clean_variable(var)
    problems = []
    try:
        schema.model_validate(cleaned_var)
    except ValidationError as exc:
        problems.extend(
            p
            for err in exc.errors()
            for p in _problems_from_error(
                err, VARIABLE, _VARIABLE_LABELS, _VARIABLE_FIELDS, var_name=name
            )
        )
        
    problems.extend(_seavox_vocabulary_problems(cleaned_var, VARIABLE, name))
    problems.extend(_qc_indicator_problems(name, cleaned_var))
    problems.extend(_dm_indicator_problems(name, cleaned_var))
    problems.extend(_data_variable_name_problems(name, cleaned_var))
    problems.extend(_numeric_attr_problems(cleaned_var))
    problems.extend(_processing_level_problems(cleaned_var.get("extra_attrs"), VARIABLE, name))
    problems.extend(_qc_procedure_problems(cleaned_var.get("extra_attrs"), VARIABLE, name))
    problems.extend(_attribute_name_problems(cleaned_var.get("extra_attrs"), VARIABLE, name, var_type=var_type))
    problems.extend(_temperature_units_metadata_problems(name, cleaned_var))

    if var_type == "coordinate":
        problems.extend(_coordinate_axis_problems(name, cleaned_var))

        #check to make sure coordinates DO NOT have fill values
        extra_attrs = cleaned_var.get("extra_attrs") or {}
        fill_keys = [k for k in extra_attrs if _FILL_ATTR_RE.match(k)]
        if not fill_keys and _blank_to_none(cleaned_var.get("_FillValue")) is not None:
            fill_keys = ["_FillValue"]

        problems.extend(
            Problem(
                scope=VARIABLE,
                var_name=name,
                field=key,
                field_part="key",
                message=f"Coordinate variables must not have a {key} attribute.",
            )
            for key in fill_keys
        )
        
    if var_type != "coordinate":
        problems.extend(_sensor_attribute_problems(name, cleaned_var))
        
    if var_type in _FLAG_SPECS:
        vals = tuple(t for v in (cleaned_var.get("flag_values") or "").split(",") for t in v.split())
        means = tuple((cleaned_var.get("flag_meanings") or "").split())

        if vals and means:
            label, expected, required = _FLAG_SPECS[var_type]
            counts = Counter(vals)  # preserves insertion order and gives O(1) lookups

            extra = [v for v in counts if v not in expected]
            dups = [v for v, c in counts.items() if c > 1]
            missing = [v for v in required if v not in counts]
            len_mismatch = len(vals) != len(means)

            parts = []
            if extra:
                extra_str = ", ".join(f'"{v}"' for v in extra)
                parts.append(f"Unexpected {label} flag_values: {extra_str}.")
            if dups:
                dups_str = ", ".join(f'"{v}"' for v in dups)
                parts.append(f"Duplicate {label} flag_values: {dups_str}.")
            if missing:
                missing_str = ", ".join(f'"{v}" ("{expected[v]}")' for v in missing)
                parts.append(f"Missing required {label} flag(s): {missing_str}.")
            if len_mismatch:
                parts.append(
                    f"{label} flag_values ({len(vals)}) and flag_meanings ({len(means)}) must have the same count."
                )
            elif bad := [
                f'"{v}" should map to "{expected[v]}" not "{m}"'
                for v, m in zip(vals, means)
                if v in expected and expected[v] != m
            ]:
                parts.append(f"{', '.join(bad)}.")

            if parts:
                vals_ok = not (extra or dups or missing or len_mismatch)
                order_only = vals_ok and set(means) == {expected[v] for v in vals}
                problems.append(Problem(
                    scope=VARIABLE,
                    var_name=name,
                    field="flag_meanings" if vals_ok else "flag_values",
                    severity=WARNING,
                    message=" ".join(parts),
                    valid_options=[" ".join(expected[v] for v in vals)] if vals_ok else None,
                    also_fields=("flag_values",) if order_only else (() if vals_ok else ("flag_meanings",)),
                ))
            
    if var_type == "qc":
        raw_dtype = _blank_to_none(cleaned_var.get("dtype"))
        if raw_dtype is not None and str(raw_dtype).strip().lower() not in _VALID_QC_DTYPES:
            problems.append(Problem(
                scope=VARIABLE,
                var_name=name,
                field="dtype",
                severity=WARNING,  # switch to "warning" if non-blocking
                message=(
                    f"QC variable '{name}' has data type '{raw_dtype}', "
                    "but OceanSITES requires 'byte' (int8)."
                ),
            ))

    if var_type == "dm":
        dtype = str(cleaned_var.get("dtype") or "").lower()
        if dtype not in {"|s1", "s1", "char"}:
            problems.append(Problem(
                scope=VARIABLE,
                var_name=name,
                field="dtype",
                message="DM variables must use the NetCDF Char datatype.",
            ))
        long_name = cleaned_var.get("long_name")
        if not isinstance(long_name, str) or not long_name.strip():
            problems.append(Problem(
                scope=VARIABLE,
                var_name=name,
                severity=WARNING,
                field="long_name",
                message='DM variables require a long_name attribute.',
            ))

    if var_type == "uncertainty":
        dtype = str(cleaned_var.get("dtype") or "").lower()
        if dtype not in {"float32", "f4"}:
            problems.append(Problem(
                scope=VARIABLE,
                var_name=name,
                field="dtype",
                message="Uncertainty variables must use the NetCDF Float datatype.",
            ))
        long_name = cleaned_var.get("long_name")
        if not isinstance(long_name, str) or not long_name.strip():
            problems.append(Problem(
                scope=VARIABLE,
                var_name=name,
                field="long_name",
                message="Uncertainty variables require a long_name attribute.",
            ))

    return problems

def _coordinate_axis_problems(name: str, var: dict) -> list[Problem]:
    axis = str(var.get("axis") or "").strip().upper()
    is_time_coord = (
        axis == "T"
        or str(name).strip().upper() == "TIME"
        or str(var.get("standard_name") or "").strip().lower() == "time"
    )
    if axis not in _COORDINATE_VALID_RANGES and axis != "Z" and not is_time_coord:
        return []

    extra_attrs = var.get("extra_attrs")
    attrs = extra_attrs if isinstance(extra_attrs, dict) else {}

    def attr_value(field):
        value = attrs.get(field)
        if isinstance(value, bytes):
            value = value.decode(errors="replace")
        return value.strip() if isinstance(value, str) else None

    def attr_is_present(field):
        value = attrs.get(field)
        if isinstance(value, bytes):
            value = value.decode(errors="replace")
        return value is not None and (not isinstance(value, str) or bool(value.strip()))

    def attr_number(field):
        value = attrs.get(field)
        if isinstance(value, bytes):
            value = value.decode(errors="replace")
        if isinstance(value, bool):
            return None
        try:
            number = float(value)
        except (TypeError, ValueError, OverflowError):
            return None
        return number if math.isfinite(number) else None

    problems = []

    if axis in ("Y", "X"):
        vmin = attr_number("valid_min") if attr_is_present("valid_min") else None
        vmax = attr_number("valid_max") if attr_is_present("valid_max") else None

        min_limit = -90.0 if axis == "Y" else -180.0
        max_limit = 90.0 if axis == "Y" else 180.0
        globe_min = min_limit
        globe_max = max_limit

        if vmin is not None and vmin < min_limit:
            problems.append(Problem(
                scope=VARIABLE,
                var_name=name,
                field="valid_min",
                severity=ERROR,
                message=f"{axis} coordinate valid_min={vmin:g} is outside geospatial bounds (>= {min_limit:g}).",
            ))
        if vmax is not None and vmax > max_limit:
            problems.append(Problem(
                scope=VARIABLE,
                var_name=name,
                field="valid_max",
                severity=ERROR,
                message=f"{axis} coordinate valid_max={vmax:g} exceeds geospatial bounds (<= {max_limit:g}).",
            ))
        if axis == "X" and vmin is not None and vmax is not None and (vmax - vmin) > 360.0:
            problems.append(Problem(
                scope=VARIABLE,
                var_name=name,
                field="valid_max",
                severity=ERROR,
                message=f"X coordinate range ({vmin:g} to {vmax:g}) cannot exceed 360 degrees.",
            ))

        obs = var.get("observed_values") if isinstance(var.get("observed_values"), dict) else {}
        try:
            obs_min = float(obs["min"]) if "min" in obs else None
            obs_max = float(obs["max"]) if "max" in obs else None
        except (TypeError, ValueError):
            obs_min = obs_max = None
        if obs_min is not None and not math.isfinite(obs_min):
            obs_min = None
        if obs_max is not None and not math.isfinite(obs_max):
            obs_max = None

        if vmin is not None and vmax is not None and vmin == vmax:
            matches_obs = (
                obs_min is not None
                and obs_max is not None
                and abs(obs_min - vmin) <= 0.01
                and abs(obs_max - vmax) <= 0.01
            )
            if not matches_obs:
                problems.append(Problem(
                    scope=VARIABLE,
                    var_name=name,
                    field="valid_max",
                    severity=WARNING,
                    message=(
                        f"{axis} coordinate 'valid_min' and 'valid_max' are both set to {vmin:g}, "
                        f"which collapses the valid range to a single point."
                    ),
                ))

        if vmin is None or vmax is None or vmin <= vmax:
            tol = 0.01
            max_pad = 30.0
            if vmin is not None and obs_min is not None:
                if obs_min < vmin - tol:
                    problems.append(Problem(
                        scope=VARIABLE,
                        var_name=name,
                        field="valid_min",
                        severity=WARNING,
                        message=(
                            f"The lowest observed value for {name} is {obs_min:g}, "
                            f"which is less than valid_min ({vmin:g})."
                        ),
                    ))
                elif vmin != globe_min and (obs_min - vmin) > max_pad:
                    problems.append(Problem(
                        scope=VARIABLE,
                        var_name=name,
                        field="valid_min",
                        severity=WARNING,
                        message=(
                            f"The lowest observed value for {name} is {obs_min:g}, which is more than "
                            f"{max_pad:g}° above valid_min ({vmin:g})."
                        ),
                    ))
            if vmax is not None and obs_max is not None:
                if obs_max > vmax + tol:
                    problems.append(Problem(
                        scope=VARIABLE,
                        var_name=name,
                        field="valid_max",
                        severity=WARNING,
                        message=(
                            f"The highest observed value for {name} is {obs_max:g}, "
                            f"which is greater than valid_max ({vmax:g})."
                        ),
                    ))
                elif vmax != globe_max and (vmax - obs_max) > max_pad:
                    problems.append(Problem(
                        scope=VARIABLE,
                        var_name=name,
                        field="valid_max",
                        severity=WARNING,
                        message=(
                            f"The highest observed value for {name} is {obs_max:g}, which is more than "
                            f"{max_pad:g}° below valid_max ({vmax:g})."
                        ),
                    ))

    if axis == "Z" or is_time_coord:
        vmin_present = attr_is_present("valid_min")
        vmax_present = attr_is_present("valid_max")
        vmin = attr_number("valid_min") if vmin_present else None
        vmax = attr_number("valid_max") if vmax_present else None
        coord_label = "T" if is_time_coord else "Z"
        for field, present, num in (("valid_min", vmin_present, vmin), ("valid_max", vmax_present, vmax)):
            if present and num is None:
                problems.append(Problem(
                    scope=VARIABLE,
                    var_name=name,
                    field=field,
                    severity=WARNING,
                    message=f"{coord_label} coordinate '{field}' should be a finite number.",
                ))
        if vmin is not None and vmax is not None and vmin > vmax:
            problems.append(Problem(
                scope=VARIABLE,
                var_name=name,
                field="valid_max",
                severity=WARNING,
                message=f"{coord_label} coordinate 'valid_max' ({vmax}) must be >= 'valid_min' ({vmin}).",
                also_fields=("valid_min",),
            ))
        if axis == "Z" and not is_time_coord:
            pos_val = (attr_value("positive") or "").lower()
            #max_limit = 50000.0 if pos_val == "up" else 12000.0
            #min_limit = -500.0 if pos_val == "up" else -50.0
            max_limit = 50000.0 if pos_val == "up" else 12000.0
            min_limit = -12000.0 if pos_val == "up" else -50000.0
            if vmin is not None and vmin < min_limit:
                problems.append(Problem(
                    scope=VARIABLE,
                    var_name=name,
                    field="valid_min",
                    severity=WARNING,
                    message=f"Z coordinate valid_min={vmin} is outside typical bounds (>= {min_limit} m).",
                ))
            if vmax is not None and vmax > max_limit:
                problems.append(Problem(
                    scope=VARIABLE,
                    var_name=name,
                    field="valid_max",
                    severity=WARNING,
                    message=f"Z coordinate valid_max={vmax} exceeds typical physical bounds (<= {max_limit} m).",
                ))

    if is_time_coord:
        raw_units = var.get("units")
        if isinstance(raw_units, bytes):
            raw_units = raw_units.decode(errors="replace")
        units = raw_units.strip() if isinstance(raw_units, str) else ""

        if units:
            udunits_valid = True
            try:
                Unit(units)
            except ValueError:
                udunits_valid = False

            match = _OCEANSITES_TIME_UNITS_RE.match(units)
            if not udunits_valid:
                problems.append(Problem(
                    scope=VARIABLE,
                    var_name=name,
                    field="units",
                    severity=ERROR,
                    message=(
                        f"'{units}' is not a valid UDUNITS-2 time unit. "
                        "OceanSITES §2.3 requires '<time_unit> since YYYY-MM-DDThh:mm:ssZ' "
                        "(e.g. 'days since 1950-01-01T00:00:00Z')."
                    ),
                    invalid_value=units,
                ))
            elif not match:
                problems.append(Problem(
                    scope=VARIABLE,
                    var_name=name,
                    field="units",
                    severity=ERROR,
                    message=(
                        f"TIME units '{units}' must use strict OceanSITES UTC epoch format "
                        "'<time_unit> since YYYY-MM-DDThh:mm:ssZ' with explicit 'T' and trailing 'Z' "
                        "(e.g. 'days since 1950-01-01T00:00:00Z'; OceanSITES §2, §2.3)."
                    ),
                    invalid_value=units,
                ))
            else:
                unit_part = match.group("unit")
                epoch_part = match.group("epoch")
                try:
                    unit_is_time = Unit(unit_part).is_convertible(Unit("seconds"))
                except ValueError:
                    unit_is_time = False

                if not unit_is_time:
                    problems.append(Problem(
                        scope=VARIABLE,
                        var_name=name,
                        field="units",
                        severity=ERROR,
                        message=(
                            f"'{unit_part}' in TIME units '{units}' is not a valid time unit "
                            "(expected 'days', 'hours', 'minutes', or 'seconds')."
                        ),
                        invalid_value=units,
                    ))
                elif unit_part.lower() not in _FIXED_TIME_UNITS:  # <-- NEW
                    problems.append(Problem(
                        scope=VARIABLE,
                        var_name=name,
                        field="units",
                        severity=ERROR,
                        message=(
                            f"Time unit '{unit_part}' should not be used in TIME:units (CF §4.4) "
                            "because months and years have variable calendar lengths. "
                            "Use a fixed unit such as 'days' (OceanSITES standard: 'days since 1950-01-01T00:00:00Z')."
                        ),
                        invalid_value=units,
                    ))
                elif _parse_iso8601_utc(epoch_part) is None:
                    problems.append(Problem(
                        scope=VARIABLE,
                        var_name=name,
                        field="units",
                        severity=ERROR,
                        message=(
                            f"Epoch '{epoch_part}' in TIME units '{units}' is not a valid "
                            "calendar date/time (OceanSITES §2.3)."
                        ),
                        invalid_value=units,
                    ))
                elif unit_part.lower() not in {"d", "day", "days"}:  # <-- NEW
                    problems.append(Problem(
                        scope=VARIABLE,
                        var_name=name,
                        field="units",
                        severity=WARNING,
                        message=(
                            f"OceanSITES §2.3 recommends 'days since 1950-01-01T00:00:00Z' "
                            f"for TIME:units rather than '{unit_part}'."
                        ),
                        invalid_value=units,
                    ))
        return problems

    def _matches_crs_urn(raw_frame: Optional[str], canonical_urn: str) -> bool:
        if not raw_frame:
            return False
        cleaned = raw_frame.strip()
        if cleaned == canonical_urn:
            return True
        epsg_code = canonical_urn.rsplit("::", 1)[-1]
        return re.search(rf"(?:^|[:/]){re.escape(epsg_code)}$", cleaned) is not None

    if axis in {"X", "Y"}:
        if attr_is_present("coordinate_reference_frame") and not _matches_crs_urn(
            attr_value("coordinate_reference_frame"),
            _HORIZONTAL_COORDINATE_REFERENCE_FRAME,
        ):
            problems.append(Problem(
                scope=VARIABLE,
                var_name=name,
                field="coordinate_reference_frame",
                severity=WARNING,
                message=(
                    f"{axis} coordinate variables should use "
                    f"coordinate_reference_frame={_HORIZONTAL_COORDINATE_REFERENCE_FRAME!r} (or EPSG::4326)."
                ),
                valid_options=[_HORIZONTAL_COORDINATE_REFERENCE_FRAME, "EPSG::4326"],
            ))
        if attr_is_present("reference") and attr_value("reference") != "WGS84":
            problems.append(Problem(
                scope=VARIABLE,
                var_name=name,
                field="reference",
                severity=WARNING,
                message=f"{axis} coordinate variables should use reference='WGS84'.",
                valid_options=["WGS84"],
            ))
        return problems

    positive_present = attr_is_present("positive")
    positive = attr_value("positive")
    if positive_present and positive not in _VERTICAL_COORDINATE_REFERENCE_FRAMES:
        problems.append(Problem(
            scope=VARIABLE,
            var_name=name,
            field="positive",
            severity=WARNING,
            message="Z coordinate variables should use positive='up' or 'down'.",
            valid_options=["up", "down"],
        ))

    frame_present = attr_is_present("coordinate_reference_frame")
    frame = attr_value("coordinate_reference_frame")
    if frame_present:
        expected_frame = _VERTICAL_COORDINATE_REFERENCE_FRAMES.get(positive)
        valid_frames = list(_VERTICAL_COORDINATE_REFERENCE_FRAMES.values())
        if expected_frame is not None:
            is_valid = _matches_crs_urn(frame, expected_frame)
            short_epsg = f"EPSG::{expected_frame.rsplit('::', 1)[-1]}"
            message = (
                f"Z coordinates with positive={positive!r} should use "
                f"coordinate_reference_frame={expected_frame!r} (or {short_epsg})."
            )
            options = [expected_frame, short_epsg]
        else:
            is_valid = any(_matches_crs_urn(frame, candidate) for candidate in valid_frames)
            message = "Z coordinate variables should use a valid coordinate_reference_frame (EPSG::5829 or EPSG::5831)."
            options = [*valid_frames, "EPSG::5829", "EPSG::5831"]

        if not is_valid:
            problems.append(Problem(
                scope=VARIABLE,
                var_name=name,
                field="coordinate_reference_frame",
                severity=WARNING,
                message=message,
                valid_options=options,
            ))

    reference = attr_value("reference")
    if attr_is_present("reference") and reference not in _VERTICAL_REFERENCES:
        problems.append(Problem(
            scope=VARIABLE,
            var_name=name,
            field="reference",
            severity=WARNING,
            message=(
                "Z coordinate variables should use reference from: "
                f"{', '.join(_VERTICAL_REFERENCES)}."
            ),
            valid_options=list(_VERTICAL_REFERENCES),
        ))

    return problems

def _coordinate_attribute_problems(variables: list) -> list[Problem]:
    """Validates OceanSITES coordinate requirements and cross-references."""
    problems = []
    core_axes = {"T", "Z", "Y", "X"}
    
    # 1. Pre-compute axes ONCE for the entire file. 
    # Creates a fast lookup: {"TIME": "T", "LATITUDE": "Y", "TEMP": ""}
    var_to_axis = {}
    for v in variables:
        if v.get("name"):
            # Try top-level first, fallback to nested 'attributes' if your parser groups them
            axis_val = v.get("axis") or v.get("attributes", {}).get("axis", "")
            var_to_axis[v["name"]] = str(axis_val).strip().upper()

    for var in variables:
        name = var.get("name", "(unnamed)")
        
        if var.get("var_type") != "data":
            continue
            
        dims = var.get("dimensions") or []
        # CRITICAL FIX: If dimensions is a single string, split it into a list!
        if isinstance(dims, str):
            dims = dims.strip().split()
            
        coords_str = var.get("coordinates")
        
        # 2. Instant Axis Check
        found_axes = {var_to_axis.get(d) for d in dims} & core_axes
        
        if not core_axes.issubset(found_axes) and not coords_str:
            problems.append(Problem(
                scope=VARIABLE,
                var_name=name,
                field="coordinates",
                severity=ERROR,
                message="Data variables must be mapped to all 4 spatiotemporal axes (T, Z, Y, X). Provide a 'coordinates' attribute."
            ))
            continue
            
        # 3. String Parsing & Checks
        if isinstance(coords_str, str):
            c_list = coords_str.strip().split()
            
            # Existence check: if it's not a key in var_to_axis, it doesn't exist in the file!
            missing = [c for c in c_list if c not in var_to_axis]
            if missing:
                problems.append(Problem(
                    scope=VARIABLE,
                    var_name=name,
                    field="coordinates",
                    severity=ERROR,
                    message=f"Coordinate variable(s) not found in file: {', '.join(missing)}"
                ))
                
            # 4. Order Check (T, Z, Y, X) using the pre-computed map
            axis_map = {var_to_axis.get(c): c for c in c_list}
            
            if core_axes.issubset(axis_map.keys()):
                expected_str = f"{axis_map['T']} {axis_map['Z']} {axis_map['Y']} {axis_map['X']}"
                core_names = {axis_map['T'], axis_map['Z'], axis_map['Y'], axis_map['X']}
                actual_core = " ".join(c for c in c_list if c in core_names)
                
                if actual_core != expected_str:
                    problems.append(Problem(
                        scope=VARIABLE,
                        var_name=name,
                        field="coordinates",
                        severity=WARNING, 
                        message=f"OceanSITES prefers the coordinates order (T, Z, Y, X). Expected '{expected_str}'.",
                        valid_options=[expected_str] 
                    ))

    return problems

def _dimension_order_problems(variables: list[dict]) -> list[Problem]:
    """
    CF §2.4 / OceanSITES:
    1. Every dimension referenced by a variable (excluding trailing string-length
       and bounds vertex dimensions) must exist as a variable in the file.
    2. Arbitrary dimensions belong to the left of spatiotemporal dimensions, and
       spatiotemporal dimensions must appear in (T, Z, Y, X) order based on each
       coordinate variable's `axis` attribute.
    """
    problems: list[Problem] = []

    var_to_axis: dict[str, str] = {}
    var_to_dims: dict[str, list[str]] = {}
    for v in variables:
        v_name = v.get("name")
        if not v_name:
            continue
        axis_val = (
            v.get("axis")
            or (v.get("extra_attrs") or {}).get("axis")
            or (v.get("attributes") or {}).get("axis")
            or ""
        )
        var_to_axis[v_name] = str(axis_val).strip().upper()

        v_raw_dims = v.get("dimensions") or []
        var_to_dims[v_name] = (
            v_raw_dims.strip().split() if isinstance(v_raw_dims, str) else list(v_raw_dims)
        )

    bounds_vars = {
        str(
            v.get("bounds")
            or (v.get("extra_attrs") or {}).get("bounds")
            or (v.get("attributes") or {}).get("bounds")
            or ""
        ).strip()
        for v in variables
    } - {""}

    for var in variables:
        name = var.get("name") or "(unnamed)"
        dims = var_to_dims.get(name) or []

        dtype = str(var.get("dtype") or "").lower()
        # <PARAM>_DM char arrays are 1-char per cell (e.g. char TEMP_DM(TIME, DEPTH))
        # and do not have a trailing string-length dimension[cite: 21]
        is_string_char_var = (
            var.get("var_type") != "dm"
            and (dtype in {"|s1", "s1", "char"} or dtype.startswith(("|s", "s", "<u", ">u")))
        )
        has_trailing_dim = is_string_char_var or name in bounds_vars
        trailing_dim = (
            [dims[-1]]
            if dims
            and has_trailing_dim
            and (len(dims) > 1 or is_string_char_var)
            and var_to_axis.get(dims[-1]) not in _AXIS_ORDER
            else []
        )
        check_dims = dims[:-1] if trailing_dim else dims

        coords_raw = (
            var.get("coordinates")
            or (var.get("extra_attrs") or {}).get("coordinates")
            or (var.get("attributes") or {}).get("coordinates")
            or ""
        )
        coord_names = (
            coords_raw.strip().split()
            if isinstance(coords_raw, str)
            else list(coords_raw or [])
        )
        aux_coord_dims = {
            d
            for c_name in coord_names
            for d in var_to_dims.get(c_name, ())
        }

        # 1. Hard ERROR when a referenced dimension is neither a variable nor mapped by `coordinates`
        for dim in check_dims:
            if not isinstance(dim, str) or not dim:
                continue
            if dim in var_to_dims or dim in aux_coord_dims:
                continue

            problems.append(Problem(
                scope=VARIABLE,
                var_name=name,
                field="dimensions",
                severity=ERROR,
                message=(
                    f"Dimension '{dim}' referenced by '{name}' does not exist as a "
                    "variable in the file."
                ),
                invalid_value=dim,
            ))

        # 2. Spatiotemporal (T, Z, Y, X) dimension ordering check
        other_dims = [d for d in check_dims if var_to_axis.get(d) not in _AXIS_ORDER]
        st_dims = sorted(
            (d for d in check_dims if var_to_axis.get(d) in _AXIS_ORDER),
            key=lambda d: _AXIS_ORDER[var_to_axis[d]],
        )

        if not st_dims:
            continue

        expected_dims = other_dims + st_dims + trailing_dim

        if dims != expected_dims:
            expected_str = " ".join(expected_dims)
            problems.append(Problem(
                scope=VARIABLE,
                var_name=name,
                field="dimensions",
                severity=WARNING,
                message=(
                    f"Spatiotemporal dimensions should be in (T, Z, Y, X) "
                    f"order with any other dimensions to their left. Expected '({expected_str})'."
                ),
                valid_options=[expected_str],
            ))

    return problems

def _global_vocabulary_problems(g: dict) -> list[Problem]:
    """Validate OceanSITES §2.2 controlled-vocabulary global attributes and Conventions."""
    if not isinstance(g, dict):
        return []

    extra = g.get("extra_global_attrs")
    extra = extra if isinstance(extra, dict) else {}

    candidates = [
        (k, _resolve_canonical_attr(k, GLOBAL) or k, v, True)
        for k, v in extra.items()
    ]
    seen_canon = {canon for _, canon, _, _ in candidates}
    for k, v in g.items():
        if k == "extra_global_attrs":
            continue
        canon = _resolve_canonical_attr(k, GLOBAL) or k
        if (canon in _GLOBAL_VOCAB_MAP or canon == "Conventions") and canon not in seen_canon:
            candidates.append((k, canon, v, False))

    problems: list[Problem] = []
    for field, canonical, raw_val, is_extra in candidates:
        val = raw_val.decode(errors="replace") if isinstance(raw_val, bytes) else raw_val
        is_blank = val is None or (isinstance(val, str) and not val.strip())
        if is_blank and not (canonical == "Conventions" and (is_extra or raw_val is not None)):
            continue
        val = val.strip() if isinstance(val, str) else val

        if canonical in _GLOBAL_VOCAB_MAP:
            if canonical == "processing_level":
                continue
            valid_options, case_insensitive = _GLOBAL_VOCAB_MAP[canonical]
            is_match = isinstance(val, str) and (
                val.casefold() in {opt.casefold() for opt in valid_options}
                if case_insensitive
                else val in valid_options
            )
            if not is_match:
                problems.append(Problem(
                    scope=GLOBAL,
                    field=field,
                    severity=WARNING,
                    message=(
                        f"{canonical} should be one of: "
                        f"{', '.join(repr(opt) for opt in valid_options)} (OceanSITES §2.2)."
                    ),
                    invalid_value=val if isinstance(val, (str, int, float, bool)) else None,
                    valid_options=list(valid_options),
                    field_part="value" if is_extra else None,
                ))
        elif canonical == "Conventions":
            conv = val if isinstance(val, str) else ""
            raw_fmt = g.get("format_version")
            if raw_fmt is None or (isinstance(raw_fmt, str) and not raw_fmt.strip()):
                raw_fmt = next(
                    (
                        v for k, v in extra.items()
                        if (_resolve_canonical_attr(k, GLOBAL) or k) == "format_version"
                    ),
                    None,
                )
            if isinstance(raw_fmt, bytes):
                raw_fmt = raw_fmt.decode(errors="replace")
            fmt_str = str(raw_fmt).strip() if raw_fmt is not None else ""
            fmt_str = re.sub(r"^OceanSITES[-_\s]*", "", fmt_str, flags=re.IGNORECASE)
            os_version = fmt_str if re.fullmatch(r"\d+(?:\.\d+)+", fmt_str) else "1.4"

            missing = [
                label for regex, label in (
                    (_CF_CONVENTION_RE, "'CF-' (e.g. 'CF-1.6')"),
                    (_OCEANSITES_CONVENTION_RE, f"'OceanSITES' (e.g. 'OceanSITES-{os_version}')"),
                )
                if not regex.search(conv)
            ]
            extra_word = "also " if len(missing) == 1 else ""
            if missing:
                problems.append(Problem(
                    scope=GLOBAL,
                    field=field,
                    severity=WARNING,
                    message=(
                        f"Conventions {extra_word}should include {' and '.join(missing)}."
                    ),
                    invalid_value=conv or (val if isinstance(val, (int, float, bool)) else None),
                    field_part="value" if is_extra else None,
                ))

    return problems

def _thredds_site_code_problems(global_attrs: dict) -> list[Problem]:
    if not isinstance(global_attrs, dict) or "site_code" not in global_attrs:
        return []

    site_code = global_attrs["site_code"]
    if isinstance(site_code, bytes):
        site_code = site_code.decode(errors="replace")
    if isinstance(site_code, str):
        site_code = site_code.strip()

    # If it's empty, let Pydantic handle the "required field" error
    if not site_code:
        return []

    thredds_sites = _get_thredds_site_codes()
    link_text = "NDBC GDAC catalog"
    
    # Only throw the warning if we successfully loaded the catalog
    if thredds_sites and site_code.upper() not in thredds_sites:
        return [Problem(
            scope=GLOBAL,
            var_name=None,
            field="site_code",
            severity=WARNING,
            message=(
                f"'{site_code}' does not exist in the {link_text} (yet). "
                "If this is not a brand new deployment, please check for typos."
            ),
            link_text=link_text,
            link_url="https://dods.ndbc.noaa.gov/thredds/catalog/data/oceansites/DATA/catalog.html"
        )]
        
    return []

def _parse_compact_date(raw: str) -> Optional[tuple[int, ...]]:
    """Parse 'YYYY', 'YYYYMM', or 'YYYYMMDD' into (Y,), (Y, M), or (Y, M, D)."""
    m = _DEP_SINGLE_COMPACT_RE.match(raw)
    if not m:
        return None
    y = int(m["year"])
    if m["month"] is None:
        return (y,)
    mo = int(m["month"])
    if m["day"] is None:
        return (y, mo)
    d = int(m["day"])
    try:
        datetime(y, mo, d)
    except ValueError:
        return None
    return (y, mo, d)


def _parse_dep_token(token: str) -> Optional[tuple]:
    """
    Parse a filename DeploymentCode into either:
      - ('range', start_parts, end_parts, suffix)  e.g. '200010-201007', '2000-2010'
      - ('single', parts, sep, suffix)             e.g. '2024', '2024KEO', '200508', '202306-D1'
      - None for non-date codes                    e.g. 'DEP01', 'M12', '01'
    """
    if m_range := _DEP_RANGE_RE.match(token):
        start_parts = _parse_compact_date(m_range["start"])
        end_parts = _parse_compact_date(m_range["end"])
        if start_parts and end_parts:
            suffix = (m_range["suffix"] or "").replace("_", "-")
            return ("range", start_parts, end_parts, suffix)

    if m_iso := _DEP_ISO_YMD_RE.match(token):
        y, mo, d = int(m_iso["year"]), int(m_iso["month"]), int(m_iso["day"])
        try:
            datetime(y, mo, d)
        except ValueError:
            return None
        suffix = (m_iso["suffix"] or "").replace("_", "-")
        return ("single", (y, mo, d), "-", suffix)

    if m_single := _DEP_COMPACT_DATE_SUFFIX_RE.match(token):
        parts = _parse_compact_date(m_single["date"])
        if parts:
            suffix = (m_single["suffix"] or "").replace("_", "-")
            return ("single", parts, "", suffix)

    return None


def _fmt_date_parts(parts: tuple[int, ...], sep: str = "-") -> str:
    return sep.join(f"{v:04d}" if i == 0 else f"{v:02d}" for i, v in enumerate(parts))


def _parse_any_date(raw: str) -> Optional[datetime]:
    if not raw:
        return None
    dt = _parse_iso8601_utc(raw)
    if dt is not None:
        return dt
    if m := _LEADING_ISO_DATE_RE.match(raw):
        try:
            return datetime(int(m["year"]), int(m["month"]), int(m["day"]))
        except ValueError:
            return None
    return None


def _dt_matches_parts(dt: Optional[datetime], parts: tuple[int, ...]) -> bool:
    return dt is not None and (dt.year, dt.month, dt.day)[: len(parts)] == parts
    
def _filename_problems(global_attrs: dict, raw_filename: Any) -> list[Problem]:
    """OceanSITES §4.1.1 deployment filename check: OS_[PlatformCode]_[DeploymentCode]_[DataMode](_[PARTX]).nc."""
    fname = os.path.basename(
        (raw_filename.decode(errors="replace") if isinstance(raw_filename, bytes) else str(raw_filename or "")).strip()
    )
    if not fname:
        return []

    g = global_attrs or {}
    extra = g.get("extra_global_attrs") if isinstance(g.get("extra_global_attrs"), dict) else {}
    problems: list[Problem] = []

    def get_str(key: str) -> tuple[str, bool]:
        if g.get(key) is not None:
            v = g[key]
            return (v.decode(errors="replace") if isinstance(v, bytes) else str(v)).strip(), False
        if key in extra and extra[key] is not None:
            v = extra[key]
            return (v.decode(errors="replace") if isinstance(v, bytes) else str(v)).strip(), True
        return "", False

    platform_code, _ = get_str("platform_code")
    data_mode, _ = get_str("data_mode")
    dep_code, dep_is_extra = get_str("deployment_code")
    time_start, _ = get_str("time_coverage_start")
    time_end, _ = get_str("time_coverage_end")
    deploy_date, _ = get_str("platform_deployment_date")
    recover_date, _ = get_str("platform_recovery_date")

    # 1. Underscores inside code attributes break '_' filename delimiters -> ERROR
    for key, val, is_extra in (("platform_code", platform_code, False), ("deployment_code", dep_code, dep_is_extra)):
        if "_" in val:
            fixed = val.replace("_", "-")
            problems.append(Problem(
                scope=GLOBAL,
                field=key,
                severity=ERROR,
                message=(
                    f"{key} '{val}' contains '_', which OceanSITES reserves as the filename "
                    f"delimiter, so {key} should use '-' instead (e.g. '{fixed}'; OceanSITES §4.1.1)."
                ),
                invalid_value=val,
                valid_options=[fixed],
                field_part="value" if is_extra else None,
            ))

    # 2. '.nc' extension and 'OS_' prefix -> ERROR
    if not fname.endswith(".nc"):
        problems.append(Problem(
            scope=GLOBAL,
            field="filename",
            severity=ERROR,
            message=f"Filename '{fname}' does not end with lowercase '.nc', so the extension should be '.nc' (OceanSITES §4.1.1).",
            invalid_value=fname,
        ))

    stem = _NC_EXT_RE.sub("", fname)
    if not stem.startswith("OS_"):
        problems.append(Problem(
            scope=GLOBAL,
            field="filename",
            severity=ERROR,
            message=(
                f"Filename '{fname}' does not start with 'OS_', so it should follow "
                "'OS_[PlatformCode]_[DeploymentCode]_[DataMode](_[PARTX]).nc' (OceanSITES §4.1.1)."
            ),
            invalid_value=fname,
        ))
        return problems

    rem = stem[3:]
    tokens = (
        ["OS", platform_code, *rem[len(platform_code) + 1:].split("_")]
        if platform_code and "_" in platform_code and rem.startswith(f"{platform_code}_")
        else stem.split("_")
    )

    if any(not t for t in tokens):
        problems.append(Problem(
            scope=GLOBAL,
            field="filename",
            severity=ERROR,
            message=f"Filename '{fname}' contains empty '_'-delimited field(s), so extra underscores should be removed (OceanSITES §4.1.1).",
            invalid_value=fname,
        ))
        return problems

    if len(tokens) >= 2 and platform_code and tokens[1] != platform_code:
        problems.append(Problem(
            scope=GLOBAL,
            field="filename",
            severity=ERROR,
            message=(
                f"Filename PlatformCode is '{tokens[1]}' in '{fname}', so global platform_code "
                f"should be '{tokens[1]}' instead of '{platform_code}' (or rename the file; OceanSITES §4.1.1)."
            ),
            invalid_value=tokens[1],
            also_fields=("platform_code",),
        ))

    if len(tokens) < 4:
        problems.append(Problem(
            scope=GLOBAL,
            field="filename",
            severity=ERROR,
            message=(
                f"Filename '{fname}' has only {len(tokens)} '_'-delimited fields, so it should follow "
                "'OS_[PlatformCode]_[DeploymentCode]_[DataMode](_[PARTX]).nc' (OceanSITES §4.1.1)."
            ),
            invalid_value=fname,
        ))
        return problems

    # 3. Extra '_' inside DeploymentCode (ERROR) or PARTX (WARNING)
    dep_token: Optional[str] = tokens[2]
    file_dm: Optional[str] = tokens[3]
    if len(tokens) > 5:
        dm_hits = [i for i in range(2, len(tokens)) if tokens[i] in _DM_FLAG_VALUES]
        if len(dm_hits) == 1:
            dm_idx = dm_hits[0]
            dep_token = "_".join(tokens[2:dm_idx])
            file_dm = tokens[dm_idx]
            if dm_idx > 3:
                fixed_dep = dep_token.replace("_", "-")
                problems.append(Problem(
                    scope=GLOBAL,
                    field="filename",
                    severity=ERROR,
                    message=(
                        f"Filename DeploymentCode '{dep_token}' has extra '_' delimiters, so it should "
                        f"use '-' instead (e.g. '{fixed_dep}'; OceanSITES §4.1.1)."
                    ),
                    invalid_value=dep_token,
                ))
            elif dm_idx == 3:
                bad_part = "_".join(tokens[4:])
                fixed_part = bad_part.replace("_", "-")
                problems.append(Problem(
                    scope=GLOBAL,
                    field="filename",
                    severity=WARNING,
                    message=(
                        f"Filename PARTX '{bad_part}' contains '_', so it should use '-' instead "
                        f"(e.g. '{fixed_part}'; OceanSITES §4.1.1)."
                    ),
                    invalid_value=bad_part,
                ))
        else:
            dep_token = None
            file_dm = None
            problems.append(Problem(
                scope=GLOBAL,
                field="filename",
                severity=ERROR,
                message=(
                    f"Filename '{fname}' has {len(tokens)} '_'-delimited fields and an ambiguous DataMode, "
                    "so it should follow 'OS_[PlatformCode]_[DeploymentCode]_[DataMode](_[PARTX]).nc' "
                    "without '_' inside codes (OceanSITES §4.1.1)."
                ),
                invalid_value=fname,
            ))

    parsed_dep = _parse_dep_token(dep_token) if dep_token else None
    
    # 4a. DeploymentCode vs. global deployment_code -> WARNING
    if dep_token and dep_code:
        also_dep = ("deployment_code",) if not dep_is_extra and "deployment_code" in _GLOBAL_FIELDS else ()
        dep_items = [tok for tok in re.split(r"[\s,]+", dep_code) if tok]

        if len(dep_items) == 1:
            if dep_token != dep_items[0]:
                problems.append(Problem(
                    scope=GLOBAL,
                    field="filename",
                    severity=WARNING,
                    message=(
                        f"Filename DeploymentCode is '{dep_token}' in '{fname}', so deployment_code "
                        f"should be '{dep_token}' instead of '{dep_code}' (or rename the file; OceanSITES §4.1.1)."
                    ),
                    invalid_value=dep_token,
                    also_fields=also_dep,
                ))
        elif len(dep_items) > 1:
            span_code = f"{dep_items[0]}-{dep_items[-1]}"
            if dep_token != span_code:
                if parsed_dep and parsed_dep[0] == "range":
                    _, start_parts, end_parts, _ = parsed_dep
                    first_p = _parse_dep_token(dep_items[0])
                    last_p = _parse_dep_token(dep_items[-1])
                    first_parts = first_p[1] if first_p and first_p[0] == "single" else None
                    last_parts = last_p[1] if last_p and last_p[0] == "single" else None

                    first_bad = (
                        first_parts is not None
                        and first_parts[: min(len(first_parts), len(start_parts))]
                        != start_parts[: min(len(first_parts), len(start_parts))]
                    )
                    last_bad = (
                        last_parts is not None
                        and last_parts[: min(len(last_parts), len(end_parts))]
                        != end_parts[: min(len(last_parts), len(end_parts))]
                    )
                    if first_bad or last_bad:
                        problems.append(Problem(
                            scope=GLOBAL,
                            field="filename",
                            severity=WARNING,
                            message=(
                                f"Filename DeploymentCode '{dep_token}' spans {_fmt_date_parts(start_parts)} to "
                                f"{_fmt_date_parts(end_parts)}, while deployment_code spans '{dep_items[0]}' to "
                                f"'{dep_items[-1]}', so both should cover the same deployment range (OceanSITES §4.1.1)."
                            ),
                            invalid_value=dep_token,
                            also_fields=also_dep,
                        ))
                else:
                    problems.append(Problem(
                        scope=GLOBAL,
                        field="filename",
                        severity=WARNING,
                        message=(
                            f"deployment_code lists {len(dep_items)} deployments ('{dep_items[0]}' ... '{dep_items[-1]}'), "
                            f"so filename DeploymentCode should use a range (e.g. '{span_code}') instead of '{dep_token}' "
                            "(OceanSITES §4.1.1)."
                        ),
                        invalid_value=dep_token,
                        also_fields=also_dep,
                    ))

    # 4b. DeploymentCode date / date-range alignment -> WARNING
    if parsed_dep:
        start_dt = _parse_any_date(time_start)
        deploy_dt = _parse_any_date(deploy_date)
        end_dt = _parse_any_date(time_end)
        recover_dt = _parse_any_date(recover_date)

        if parsed_dep[0] == "single":
            _, parts, sep, suffix = parsed_dep
            if (start_dt or deploy_dt) and not (
                _dt_matches_parts(start_dt, parts) or _dt_matches_parts(deploy_dt, parts)
            ):
                ref_dt, ref_field, ref_raw = (
                    (start_dt, "time_coverage_start", time_start)
                    if start_dt is not None
                    else (deploy_dt, "platform_deployment_date", deploy_date)
                )
                dep_iso = _fmt_date_parts(parts)
                expected_tok = _fmt_date_parts((ref_dt.year, ref_dt.month, ref_dt.day)[: len(parts)], sep) + suffix
                verb = "be on" if len(parts) == 3 else "fall in"
                problems.append(Problem(
                    scope=GLOBAL,
                    field="filename",
                    severity=WARNING,
                    message=(
                        f"Filename DeploymentCode '{dep_token}' indicates {dep_iso}, while {ref_field} is "
                        f"'{ref_raw}', so {ref_field} should {verb} {dep_iso} or the filename should use "
                        f"'{expected_tok}' (OceanSITES §4.1.1)."
                    ),
                    invalid_value=dep_token,
                    also_fields=("time_coverage_start",) if ref_field == "time_coverage_start" else (),
                ))

        elif parsed_dep[0] == "range":
            _, start_parts, end_parts, suffix = parsed_dep
            common = min(len(start_parts), len(end_parts))
            if start_parts[:common] > end_parts[:common]:
                problems.append(Problem(
                    scope=GLOBAL,
                    field="filename",
                    severity=WARNING,
                    message=(
                        f"Filename DeploymentCode '{dep_token}' has start {_fmt_date_parts(start_parts)} "
                        f"after end {_fmt_date_parts(end_parts)}, so the filename date range should be "
                        "chronological (OceanSITES §4.1.1)."
                    ),
                    invalid_value=dep_token,
                ))
            else:
                if (start_dt or deploy_dt) and not (
                    _dt_matches_parts(start_dt, start_parts) or _dt_matches_parts(deploy_dt, start_parts)
                ):
                    ref_dt, ref_field, ref_raw = (
                        (start_dt, "time_coverage_start", time_start)
                        if start_dt is not None
                        else (deploy_dt, "platform_deployment_date", deploy_date)
                    )
                    start_iso = _fmt_date_parts(start_parts)
                    exp_start = _fmt_date_parts((ref_dt.year, ref_dt.month, ref_dt.day)[: len(start_parts)], "")
                    exp_range = f"{exp_start}-{_fmt_date_parts(end_parts, '')}{suffix}"
                    verb = "be on" if len(start_parts) == 3 else "fall in"
                    problems.append(Problem(
                        scope=GLOBAL,
                        field="filename",
                        severity=WARNING,
                        message=(
                            f"Filename DeploymentCode '{dep_token}' starts at {start_iso}, while {ref_field} is "
                            f"'{ref_raw}', so {ref_field} should {verb} {start_iso} or the filename should use "
                            f"'{exp_range}' (OceanSITES §4.1.1)."
                        ),
                        invalid_value=dep_token,
                        also_fields=("time_coverage_start",) if ref_field == "time_coverage_start" else (),
                    ))

                if (end_dt or recover_dt) and not (
                    _dt_matches_parts(end_dt, end_parts) or _dt_matches_parts(recover_dt, end_parts)
                ):
                    ref_dt, ref_field, ref_raw = (
                        (end_dt, "time_coverage_end", time_end)
                        if end_dt is not None
                        else (recover_dt, "platform_recovery_date", recover_date)
                    )
                    end_iso = _fmt_date_parts(end_parts)
                    exp_end = _fmt_date_parts((ref_dt.year, ref_dt.month, ref_dt.day)[: len(end_parts)], "")
                    exp_range = f"{_fmt_date_parts(start_parts, '')}-{exp_end}{suffix}"
                    verb = "be on" if len(end_parts) == 3 else "fall in"
                    problems.append(Problem(
                        scope=GLOBAL,
                        field="filename",
                        severity=WARNING,
                        message=(
                            f"Filename DeploymentCode '{dep_token}' ends at {end_iso}, while {ref_field} is "
                            f"'{ref_raw}', so {ref_field} should {verb} {end_iso} or the filename should use "
                            f"'{exp_range}' (OceanSITES §4.1.1)."
                        ),
                        invalid_value=dep_token,
                        also_fields=("time_coverage_end",) if ref_field == "time_coverage_end" else (),
                    ))

    # 4c. DataMode check -> ERROR
    if file_dm is not None:
        if file_dm not in _DM_FLAG_VALUES:
            modes_str = ", ".join(_DM_FLAG_VALUES)
            prod_note = " (product files like LTS/GRD/DPR are not deployment files)" if file_dm in {"LTS", "GRD", "DPR"} else ""
            problems.append(Problem(
                scope=GLOBAL,
                field="filename",
                severity=ERROR,
                message=(
                    f"Filename DataMode '{file_dm}' in '{fname}' is invalid{prod_note}, "
                    f"so it should be one of {modes_str} (OceanSITES §4.1.1)."
                ),
                invalid_value=file_dm,
            ))
        elif data_mode in _DM_FLAG_VALUES and file_dm != data_mode:
            problems.append(Problem(
                scope=GLOBAL,
                field="filename",
                severity=ERROR,
                message=(
                    f"Filename DataMode is '{file_dm}' in '{fname}', so global data_mode "
                    f"should be '{file_dm}' instead of '{data_mode}' (or rename the file; OceanSITES §4.1.1)."
                ),
                invalid_value=file_dm,
                also_fields=("data_mode",),
            ))

    return problems
    
def _qc_indicator_problems(name: str, var: dict) -> list[Problem]:
    extra_attrs = var.get("extra_attrs")
    if not isinstance(extra_attrs, dict):
        return []

    problems = []
    for field, raw_val in extra_attrs.items():
        if _resolve_canonical_attr(field, VARIABLE) != "QC_indicator":
            continue
        value = raw_val.decode(errors="replace") if isinstance(raw_val, bytes) else raw_val
        if isinstance(value, str):
            value = value.strip()
        if value is None or value == "":
            continue
        if isinstance(value, str) and value.casefold() in {v.casefold() for v in _QC_INDICATOR_VALUES}:
            continue

        val_str = str(value).strip()
        mapped = _LEGACY_QC_INDICATOR_MAP.get(val_str)
        if mapped:
            code_prefix = f"Legacy code {val_str} translates to '{mapped}'.\n\n"
            ordered_options = [mapped] + [v for v in _QC_INDICATOR_VALUES if v != mapped]
        elif val_str == "5":
            code_prefix = (
                "Legacy v1.2 code 5 ('Value changed') was retired in OceanSITES v1.3.\n\n"
            )
            ordered_options = list(_QC_INDICATOR_VALUES)
        else:
            code_prefix = ""
            ordered_options = list(_QC_INDICATOR_VALUES)

        problems.append(Problem(
            scope=VARIABLE,
            var_name=name,
            field=field,
            severity=WARNING,
            message=(
                f"{code_prefix}"
                f"QC_indicator should be one of: {', '.join(_QC_INDICATOR_VALUES)}."
            ),
            invalid_value=value if isinstance(value, (str, int, float, bool)) else None,
            valid_options=ordered_options,
            field_part="value",
        ))
    return problems

def _dm_indicator_problems(name: str, var: dict) -> list[Problem]:
    extra_attrs = var.get("extra_attrs")
    if not isinstance(extra_attrs, dict):
        return []

    problems = []
    for field, raw_val in extra_attrs.items():
        if _resolve_canonical_attr(field, VARIABLE) != "DM_indicator":
            continue
        value = raw_val.decode(errors="replace") if isinstance(raw_val, bytes) else raw_val
        if isinstance(value, str):
            value = value.strip()
        if value is None or value == "":
            continue
        if isinstance(value, str) and value in _DM_FLAG_VALUES:
            continue

        problems.append(Problem(
            scope=VARIABLE,
            var_name=name,
            field=field,
            severity=WARNING,
            message=f"DM_indicator should be one of: {', '.join(_DM_FLAG_VALUES)}.",
            invalid_value=value if isinstance(value, (str, int, float, bool)) else None,
            valid_options=list(_DM_FLAG_VALUES),
            field_part="value",
        ))
    return problems

def _data_mode_problems(global_attrs: dict, variables: list[dict]) -> list[Problem]:
    """OceanSITES Ref Table 4 cross-checks for data_mode, :DM_indicator, and *_DM arrays."""
    problems: list[Problem] = []
    sample_modes = set(_DM_FLAG_VALUES[:3])  # {'R', 'P', 'D'}
    gdm = str((global_attrs or {}).get("data_mode") or "").strip()

    def _join_modes(modes: set[str]) -> str:
        items = [f"'{m}'" for m in sorted(modes)]
        if len(items) == 1:
            return f"only {items[0]} data mode"
        if len(items) == 2:
            return f"both {items[0]} and {items[1]} data modes"
        return f"{', '.join(items[:-1])}, and {items[-1]} data modes"

    dm_vars = {
        name: v for v in (variables or [])
        if isinstance(v, dict) and (name := (v.get("name") or "").strip())
        and (v.get("var_type") == "dm" or (name.upper().endswith("_DM") and len(name) > 3))
    }
    dm_names_cf = {k.casefold() for k in dm_vars}

    agg_modes: set[str] = set()
    has_m_indicator = False
    unobserved_dm = False

    # 1. Per-variable :DM_indicator checks + collect indicator modes
    indicators: dict[str, tuple[str, str, str]] = {}
    for var in variables or []:
        if not isinstance(var, dict) or not (name := (var.get("name") or "").strip()):
            continue
        extra = var.get("extra_attrs")
        if not isinstance(extra, dict):
            continue
        for key, raw in extra.items():
            if _resolve_canonical_attr(key, VARIABLE) != "DM_indicator":
                continue
            val = (raw.decode(errors="replace") if isinstance(raw, bytes) else str(raw or "")).strip()
            if val not in _DM_FLAG_VALUES:
                continue
            indicators[name.casefold()] = (name, key, val)
            if val in sample_modes:
                agg_modes.add(val)
            elif val == "M":
                has_m_indicator = True
                if f"{name}_dm".casefold() not in dm_names_cf:
                    problems.append(Problem(
                        scope=VARIABLE,
                        var_name=name,
                        field=key,
                        severity=WARNING,
                        message=(
                            f"'{name}:{key}' is 'M', so a '{name}_DM' variable is required "
                            "to record per-sample data modes (OceanSITES Ref Table 4)."
                        ),
                        invalid_value=val,
                        field_part="value",
                    ))

    # 2. Per-variable *_DM sample checks + collect sample modes
    for dm_name, dm_var in dm_vars.items():
        raw_obs = dm_var.get("observed_values")
        obs = raw_obs if isinstance(raw_obs, (list, tuple, set)) else ([raw_obs] if raw_obs is not None else [])
        decoded = [x.decode(errors="replace").replace("\x00", "") if isinstance(x, bytes) else x for x in obs]
        fill = _parse_flag_values(dm_var.get("_FillValue") or (dm_var.get("extra_attrs") or {}).get("_FillValue"))
        samples = _parse_flag_values(decoded) - fill
        if not samples:
            unobserved_dm = True
            continue

        if bad := sorted(samples - sample_modes):
            bad_quoted = ", ".join(f"'{b}'" for b in bad)
            m_note = " ('M' is only valid in data_mode or :DM_indicator)" if any(s.upper() == "M" for s in bad) else ""
            problems.append(Problem(
                scope=VARIABLE,
                var_name=dm_name,
                field="observed_values",
                severity=ERROR,
                message=(
                    f"'{dm_name}' contains invalid per-sample data mode(s) {bad_quoted}{m_note}, "
                    "so sample values should use only 'R', 'P', or 'D' (OceanSITES Ref Table 4)."
                ),
                invalid_value=", ".join(bad),
                valid_options=list(_DM_FLAG_VALUES[:3]),
            ))

        valid = samples & sample_modes
        agg_modes.update(valid)

        parent_cf = dm_name[:-3].casefold() if dm_name.upper().endswith("_DM") else ""
        p_name, p_key, p_ind = indicators.get(parent_cf, ("", "DM_indicator", ""))
        if p_ind in sample_modes and (valid - {p_ind}):
            expected_ind = "M" if len(valid) > 1 else next(iter(valid))
            problems.append(Problem(
                scope=VARIABLE,
                var_name=p_name,
                field=p_key,
                severity=WARNING,
                message=(
                    f"'{dm_name}' uses {_join_modes(valid)}, so '{p_name}:{p_key}' should be "
                    f"'{expected_ind}' instead of '{p_ind}' (OceanSITES Ref Table 4)."
                ),
                invalid_value=p_ind,
                valid_options=[expected_ind],
                field_part="value",
            ))
        elif p_ind == "M" and len(valid) == 1:
            only_mode = next(iter(valid))
            problems.append(Problem(
                scope=VARIABLE,
                var_name=p_name,
                field=p_key,
                severity=WARNING,
                message=(
                    f"'{dm_name}' contains only '{only_mode}' sample values (not mixed), "
                    f"so '{p_name}:{p_key}' should be '{only_mode}' instead of 'M' (OceanSITES Ref Table 4)."
                ),
                invalid_value=p_ind,
                valid_options=[only_mode],
                field_part="value",
            ))

    # 3. Aggregate check for global data_mode across all variables
    if gdm in sample_modes and ((agg_modes - {gdm}) or has_m_indicator):
        expected = "M" if (len(agg_modes) > 1 or has_m_indicator) else next(iter(agg_modes))
        obs_phrase = (
            f"use {_join_modes(agg_modes)}"
            if agg_modes and not (len(agg_modes) == 1 and has_m_indicator)
            else "include mixed ('M') data modes"
        )
        problems.append(Problem(
            scope=GLOBAL,
            field="data_mode",
            severity=WARNING,
            message=(
                f"Variables in this file {obs_phrase}, so global data_mode should be "
                f"'{expected}' instead of '{gdm}' (OceanSITES Ref Table 4)."
            ),
            invalid_value=gdm,
            valid_options=[expected],
        ))
    elif gdm == "M" and not unobserved_dm and not has_m_indicator and len(agg_modes) < 2:
        if len(agg_modes) == 1:
            only = next(iter(agg_modes))
            problems.append(Problem(
                scope=GLOBAL,
                field="data_mode",
                severity=WARNING,
                message=(
                    f"Variables in this file use only '{only}' data mode, so global data_mode "
                    f"should be '{only}' instead of 'M' (OceanSITES Ref Table 4)."
                ),
                invalid_value=gdm,
                valid_options=[only],
            ))
        elif not dm_vars:
            problems.append(Problem(
                scope=GLOBAL,
                field="data_mode",
                severity=WARNING,
                message=(
                    "No '<PARAM>_DM' variables or mixed ':DM_indicator' attributes exist in this file, "
                    "so global data_mode should not be 'M' (OceanSITES Ref Table 4)."
                ),
                invalid_value=gdm,
            ))

    return problems


_QC_FLAG_TO_INDICATOR = dict(zip(_QC_FLAG_VALUES, _QC_INDICATOR_VALUES))


def _qc_indicator_vs_array_problems(variables: list[dict]) -> list[Problem]:
    """OceanSITES §2.5 / Table 2 cross-check between <PARAM>:QC_indicator and <PARAM>_QC."""
    problems: list[Problem] = []
    qc_vars = {
        name: v for v in (variables or [])
        if isinstance(v, dict) and (name := (v.get("name") or "").strip())
        and (v.get("var_type") == "qc" or (name.upper().endswith("_QC") and len(name) > 3))
    }
    if not qc_vars:
        return problems

    indicators: dict[str, tuple[str, str, str]] = {}
    valid_cf = {v.casefold(): v for v in _QC_INDICATOR_VALUES}
    for var in variables or []:
        if not isinstance(var, dict) or not (name := (var.get("name") or "").strip()):
            continue
        extra = var.get("extra_attrs")
        if not isinstance(extra, dict):
            continue
        for key, raw in extra.items():
            if _resolve_canonical_attr(key, VARIABLE) != "QC_indicator":
                continue
            val = (raw.decode(errors="replace") if isinstance(raw, bytes) else str(raw or "")).strip()
            if val.casefold() in valid_cf:
                indicators[name.casefold()] = (name, key, valid_cf[val.casefold()])

    for qc_name, qc_var in qc_vars.items():
        if not qc_name.upper().endswith("_QC"):
            continue
        parent_cf = qc_name[:-3].casefold()
        if parent_cf not in indicators:
            continue
        p_name, p_key, p_ind = indicators[parent_cf]

        raw_obs = qc_var.get("observed_values")
        obs = raw_obs if isinstance(raw_obs, (list, tuple, set)) else ([raw_obs] if raw_obs is not None else [])
        fill = _parse_flag_values(qc_var.get("_FillValue") or (qc_var.get("extra_attrs") or {}).get("_FillValue"))
        samples = _parse_flag_values(obs) - fill
        valid_flags = sorted(samples & set(_QC_FLAG_VALUES))
        if not valid_flags:
            continue

        if len(valid_flags) == 1:
            only_flag = valid_flags[0]
            expected_ind = _QC_FLAG_TO_INDICATOR[only_flag]
            if p_ind.casefold() != expected_ind.casefold():
                problems.append(Problem(
                    scope=VARIABLE,
                    var_name=p_name,
                    field=p_key,
                    severity=WARNING,
                    message=(
                        f"'{qc_name}' contains only QC flag {only_flag} ('{expected_ind}'), "
                        f"so '{p_name}:{p_key}' should be '{expected_ind}' instead of '{p_ind}' (OceanSITES §2.5)."
                    ),
                    invalid_value=p_ind,
                    valid_options=[expected_ind],
                    field_part="value",
                ))
        elif p_ind.casefold() != "unknown":
            flags_str = ", ".join(valid_flags)
            problems.append(Problem(
                scope=VARIABLE,
                var_name=p_name,
                field=p_key,
                severity=WARNING,
                message=(
                    f"'{qc_name}' contains multiple QC flags ({flags_str}), so '{p_name}:{p_key}' "
                    f"should be omitted when per-sample flags vary (OceanSITES §2.5)."
                ),
                invalid_value=p_ind,
                valid_options=["unknown"],
                field_part="value",
            ))

    return problems

def _is_fill_value_alias(key: str) -> bool:
    return bool(isinstance(key, str) and _FILL_VALUE_ALIAS_RE.match(key.strip()))

def _parse_flag_values(raw: Any) -> set[str]:
    """Normalize a flag_values scalar, list, or comma/space-separated string into canonical tokens."""
    if raw is None:
        return set()
    if hasattr(raw, "tolist"):
        raw = raw.tolist()
    if isinstance(raw, (list, tuple, set)):
        items = raw
    elif isinstance(raw, bytes):
        items = raw.decode("utf-8", errors="replace").replace(",", " ").split()
    else:
        s = str(raw).strip()
        if not s:
            return set()
        items = s.split(",") if "," in s else s.split()

    normalized: set[str] = set()
    for item in items:
        if isinstance(item, bytes):
            item = item.decode("utf-8", errors="replace")
        t = str(item).strip().strip("\x00")
        if not t:
            continue
        num = _parse_numeric(t)
        if isinstance(num, (int, float, np.number)):
            f = float(num)
            if math.isnan(f):
                normalized.add("nan")
            else:
                normalized.add(str(int(f)) if f.is_integer() else str(f))
        else:
            normalized.add(t)
    return normalized

def _extract_var_fill_raw(var: dict) -> tuple[Any, str]:
    """Return (raw_fill_value, field_name) from top-level or extra_attrs, or (None, '_FillValue')."""
    if not isinstance(var, dict):
        return None, "_FillValue"

    top_fill = _blank_to_none(var.get("_FillValue"))
    if top_fill is not None:
        return top_fill, "_FillValue"

    extra = var.get("extra_attrs") or {}
    if "_FillValue" in extra:
        val = _blank_to_none(extra.get("_FillValue"))
        if val is not None:
            return val, "_FillValue"

    for key, raw_val in extra.items():
        if _is_fill_value_alias(key):
            val = _blank_to_none(raw_val)
            if val is not None:
                return val, "_FillValue"

    return None, "_FillValue"


def _fill_values_match(orig_raw: Any, curr_raw: Any, raw_dtype: str | None) -> bool:
    orig_num = _parse_numeric(orig_raw)
    curr_num = _parse_numeric(curr_raw)
    if orig_num is None or curr_num is None:
        return str(orig_raw).strip() == str(curr_raw).strip()

    try:
        dt = np.dtype(raw_dtype) if raw_dtype else None
    except TypeError:
        dt = None

    if dt is not None and (np.issubdtype(dt, np.floating) or np.issubdtype(dt, np.integer)):
        try:
            c1 = dt.type(orig_num)
            c2 = dt.type(curr_num)
            if np.issubdtype(dt, np.floating):
                if np.isnan(c1) and np.isnan(c2):
                    return True
                if np.isnan(c1) != np.isnan(c2):
                    return False
                return bool(c1 == c2 or np.isclose(c1, c2, rtol=1e-6, atol=0.0))
            return bool(c1 == c2)
        except (TypeError, ValueError, OverflowError):
            pass

    if isinstance(orig_num, float) and isinstance(curr_num, float):
        if math.isnan(orig_num) and math.isnan(curr_num):
            return True
        return bool(orig_num == curr_num or math.isclose(orig_num, curr_num, rtol=1e-6, atol=0.0))
    return orig_num == curr_num


def _fill_value_data_mismatch_problems(
    variables: list[dict],
    original_variables: list[dict] | None,
) -> list[Problem]:
    """
    Allow users to assign a missing _FillValue or remove a forbidden _FillValue
    from a coordinate variable, while flagging an ERROR if an existing _FillValue
    is changed to a different value (or stripped from a non-coordinate variable)
    that no longer matches the raw data array.
    """
    if not original_variables:
        return []

    orig_by_name = {
        v["name"]: v
        for v in original_variables
        if isinstance(v, dict) and v.get("name")
    }
    problems: list[Problem] = []

    for var in variables:
        if not isinstance(var, dict):
            continue
        name = var.get("name")
        if not name or name not in orig_by_name:
            continue

        orig_var = orig_by_name[name]
        orig_fill, _ = _extract_var_fill_raw(orig_var)
        curr_fill, field_name = _extract_var_fill_raw(var)
        var_type = (var.get("var_type") or "").strip().lower()
        raw_dtype = var.get("dtype") or orig_var.get("dtype")

        if orig_fill is None:
            if curr_fill is not None:
                observed = var.get("observed_values") or orig_var.get("observed_values") or []
                in_observed = any(
                    _fill_values_match(obs_val, curr_fill, raw_dtype)
                    for obs_val in observed
                )
                if in_observed:
                    msg = (
                        f"Adding _FillValue = {curr_fill} updates the metadata header only—"
                        f"raw array values are not modified. {curr_fill} already appears "
                        f"in this variable's data array. Tools with auto-masking enabled will "
                        f"treat those existing {curr_fill} values as missing data."
                    )
                else:
                    msg = (
                        f"Adding _FillValue = {curr_fill} updates the metadata header only—"
                        f"raw array values are not modified. Tools with auto-masking enabled "
                        f"will treat any values matching {curr_fill} as missing data."
                    )
                problems.append(
                    Problem(
                        scope=VARIABLE,
                        var_name=name,
                        field=field_name,
                        severity=WARNING,
                        message=msg,
                    )
                )
            continue

        if curr_fill is None:
            if var_type == "coordinate":
                # Coordinate variables must not have _FillValue; allow removing it.
                continue
            problems.append(
                Problem(
                    scope=VARIABLE,
                    var_name=name,
                    field=field_name,
                    severity=ERROR,
                    message=(
                        f"_FillValue ({orig_fill}) was removed, but the data array was "
                        f"encoded with {orig_fill} as its fill value. Because this portal "
                        f"does not modify scientific data values, remove or replace the "
                        f"fill values in your NetCDF file on your end and re-upload."
                    ),
                )
            )
        elif not _fill_values_match(orig_fill, curr_fill, raw_dtype):
            problems.append(
                Problem(
                    scope=VARIABLE,
                    var_name=name,
                    field=field_name,
                    severity=ERROR,
                    message=(
                        f"_FillValue was changed from {orig_fill} to {curr_fill}, which "
                        f"does not match the fill values in the data array. Because this "
                        f"portal does not modify scientific data values, update _FillValue "
                        f"and the data array in your NetCDF file on your end and re-upload."
                    ),
                )
            )

    return problems
    
def _flag_data_values_problems(variables: list[dict]) -> list[Problem]:
    """
    CF §3.5: verify that every non-fill value present in a flag variable's data
    array is declared in its `flag_values` attribute.
    """
    problems: list[Problem] = []

    for var in variables:
        observed = var.get("observed_values")
        if not observed:
            continue

        name = var.get("name") or "(unnamed)"
        raw_flag_values = (
            var.get("flag_values")
            or (var.get("extra_attrs") or {}).get("flag_values")
            or (var.get("attributes") or {}).get("flag_values")
        )
        declared = _parse_flag_values(raw_flag_values)
        if not declared:
            # Missing flag_values itself is already handled by required-attribute checks
            continue

        # Also exclude _FillValue in case the user edited it in the UI
        fill_val = (
            var.get("_FillValue")
            or (var.get("extra_attrs") or {}).get("_FillValue")
            or (var.get("attributes") or {}).get("_FillValue")
        )
        fill_set = _parse_flag_values(fill_val)

        unexpected = []
        for val in observed:
            norm = next(iter(_parse_flag_values(val)), str(val))
            if norm not in declared and norm not in fill_set:
                unexpected.append(norm)

        if unexpected:
            unexpected_str = ", ".join(unexpected)
            problems.append(Problem(
                scope=VARIABLE,
                var_name=name,
                field="flag_values",
                severity=ERROR,
                message=(
                    f"Data for '{name}' contains value(s) not listed in "
                    f"flag_values: {unexpected_str}."
                ),
            ))

    return problems

def _sensor_attribute_problems(name: str, var: dict) -> list[Problem]:
    raw_extra = var.get("extra_attrs")
    extra_attrs = raw_extra if isinstance(raw_extra, dict) else {}

    problems = []
    for field, valid_options in (
        ("sensor_mount", _SENSOR_MOUNT_VALUES),
        ("sensor_orientation", _SENSOR_ORIENTATION_VALUES),
    ):
        value = extra_attrs.get(field)
        if value is None:
            continue
        if isinstance(value, bytes):
            value = value.decode(errors="replace")

        if isinstance(value, str):
            stripped = value.strip()
            if not stripped:
                continue

            tokens = [tok.strip() for tok in stripped.split(",")]
            if any(not tok for tok in tokens):
                problems.append(Problem(
                    scope=VARIABLE,
                    var_name=name,
                    field=field,
                    severity=WARNING,
                    message=f"{field} contains an empty entry in its comma-separated list.",
                    invalid_value=value,
                    valid_options=list(valid_options),
                    field_part="value",
                ))
                continue

            invalid_tokens = list(dict.fromkeys(tok for tok in tokens if tok not in valid_options))
            if not invalid_tokens:
                continue

            bad_str = ", ".join(repr(tok) for tok in invalid_tokens)
            problems.append(Problem(
                scope=VARIABLE,
                var_name=name,
                field=field,
                severity=WARNING,
                message=(
                    f"Invalid {field} value(s): {bad_str}. "
                    f"Each entry should be one of: {', '.join(valid_options)}."
                ),
                invalid_value=", ".join(invalid_tokens),
                valid_options=list(valid_options),
                field_part="value",
            ))
            continue

    if "instrument" in extra_attrs:
        inst_raw = extra_attrs["instrument"]
        if isinstance(inst_raw, bytes):
            inst_raw = inst_raw.decode(errors="replace")
        if isinstance(inst_raw, str) and inst_raw.strip():
            inst_name = inst_raw.strip()
            inline_sensor_attrs = sorted(k for k in extra_attrs if _SENSOR_ATTR_RE.match(k))
            for attr_name in inline_sensor_attrs:
                problems.append(Problem(
                    scope=VARIABLE,
                    var_name=name,
                    field=attr_name,
                    severity=WARNING,
                    message=(
                        f"Both 'instrument' and inline '{attr_name}' are present. "
                        "OceanSITES §2.4 / §5.3 states sensor_* metadata should be placed on the referenced "
                        f"umbrella instrument variable ({inst_name}) rather than duplicating inline."
                    ),
                    field_part="key",
                ))

    # 1. Attribute-level L22 codes (e.g. sensor_SeaVoX_L22_code)
    for attr_name in (k for k in extra_attrs if _SEAVOX_L22_ATTR_RE.search(k)):
        problems.extend(_validate_l22_value(name, attr_name, extra_attrs[attr_name], field_part="value"))

    # 2. Data-level L22 codes on umbrella ancillary variables (e.g. INST_SeaVoX_L22_code)
    if _SEAVOX_L22_ATTR_RE.search(name):
        for val in (var.get("observed_values") or []):
            problems.extend(_validate_l22_value(name, "observed_values", val, field_part=None))
            
    # 2b. JCOMMOPS sensor_data_start_date / sensor_data_end_date (OceanSITES §2.4)
    parsed_sensor_dates: dict[str, list[datetime]] = {}
    for field in ("sensor_data_start_date", "sensor_data_end_date"):
        if field not in extra_attrs:
            continue
        raw_val = extra_attrs[field]
        if isinstance(raw_val, bytes):
            raw_val = raw_val.decode(errors="replace")
        if raw_val is None or (isinstance(raw_val, str) and not raw_val.strip()):
            continue

        if not isinstance(raw_val, str):
            problems.append(Problem(
                scope=VARIABLE,
                var_name=name,
                field=field,
                severity=WARNING,
                message=(
                    f"'{raw_val}' is not a valid ISO 8601 UTC datetime for {field}. "
                    "Expected format: YYYY-MM-DDThh:mm:ssZ (OceanSITES §2.4)."
                ),
                invalid_value=raw_val if isinstance(raw_val, (int, float, bool)) else None,
                field_part="value",
            ))
            continue

        tokens = [tok.strip() for tok in raw_val.split(",")]
        if any(not tok for tok in tokens):
            problems.append(Problem(
                scope=VARIABLE,
                var_name=name,
                field=field,
                severity=WARNING,
                message=f"{field} contains an empty entry in its comma-separated list.",
                invalid_value=raw_val,
                field_part="value",
            ))
            continue

        parsed_list: list[datetime] = []
        invalid_tokens: list[str] = []
        for tok in tokens:
            dt = _parse_iso8601_utc(tok)
            if dt is None:
                invalid_tokens.append(tok)
            else:
                parsed_list.append(dt)

        if invalid_tokens:
            bad_str = ", ".join(repr(tok) for tok in invalid_tokens)
            problems.append(Problem(
                scope=VARIABLE,
                var_name=name,
                field=field,
                severity=WARNING,
                message=(
                    f"Invalid ISO 8601 UTC datetime(s) in {field}: {bad_str}. "
                    "Expected format: YYYY-MM-DDThh:mm:ssZ (OceanSITES §2.4)."
                ),
                invalid_value=", ".join(invalid_tokens),
                field_part="value",
            ))
        else:
            parsed_sensor_dates[field] = parsed_list

    starts = parsed_sensor_dates.get("sensor_data_start_date")
    ends = parsed_sensor_dates.get("sensor_data_end_date")
    if starts and ends:
        # Pairwise comparison; supports 1-to-1 lists or a single shared value paired with a multi-sensor list
        if len(starts) == len(ends):
            pairs = list(zip(starts, ends))
        elif len(starts) == 1:
            pairs = [(starts[0], e) for e in ends]
        elif len(ends) == 1:
            pairs = [(s, ends[0]) for s in starts]
        else:
            pairs = []  # Length mismatch is already flagged by step 3 below

        bad_positions = [i + 1 for i, (s, e) in enumerate(pairs) if e < s]
        if bad_positions:
            pos_note = (
                f" (sensor entry {', '.join(map(str, bad_positions))})"
                if len(pairs) > 1
                else ""
            )
            problems.append(Problem(
                scope=VARIABLE,
                var_name=name,
                field="sensor_data_end_date",
                severity=WARNING,
                message=(
                    f"sensor_data_end_date must be on or after sensor_data_start_date{pos_note} "
                    "(OceanSITES §2.4)."
                ),
                field_part="value",
            ))

    # 3. Check that multi-value sensor_* comma-separated lists have matching lengths
    multi_counts: dict[str, int] = {}
    for field, raw_val in extra_attrs.items():
        if not _SENSOR_ATTR_RE.match(field) or re.compile(r"^sensor_(?:comment|description|notes?)$", re.IGNORECASE).match(field):
            continue
        if isinstance(raw_val, bytes):
            raw_val = raw_val.decode(errors="replace")
        if not isinstance(raw_val, str) or not raw_val.strip():
            continue
        tokens = [tok.strip() for tok in raw_val.split(",") if tok.strip()]
        if len(tokens) > 1:
            multi_counts[field] = len(tokens)

    if len(set(multi_counts.values())) > 1:
        summary = ", ".join(f"{k} ({n})" for k, n in multi_counts.items())
        for field in multi_counts:
            problems.append(Problem(
                scope=VARIABLE,
                var_name=name,
                field=field,
                severity=WARNING,
                message=(
                    f"Multi-sensor comma-separated lists have mismatched lengths: {summary}. "
                    "Each multi-value sensor_* attribute should have one entry per sensor (or a single shared value)."
                ),
                field_part="value",
            ))

    return problems

def _validate_l22_value(
    var_name: str,
    field: str,
    raw_l22,
    field_part: str = "value",
) -> list[Problem]:
    """Validate a single or comma-separated SeaVoX L22 code string."""
    if isinstance(raw_l22, bytes):
        raw_l22 = raw_l22.decode(errors="replace")

    link_text = "SeaVoX Device Catalogue (L22) vocabulary"
    link_url = _seavox_collection_url("L22")

    if raw_l22 is None or (isinstance(raw_l22, str) and not raw_l22.strip()):
        return []

    if not isinstance(raw_l22, str):
        return [Problem(
            scope=VARIABLE,
            var_name=var_name,
            field=field,
            severity=WARNING,
            message=f"{field} must be a string containing one or more comma-separated L22 codes.",
            invalid_value=raw_l22 if isinstance(raw_l22, (int, float, bool)) else None,
            link_text=link_text,
            link_url=link_url,
            field_part=field_part,
        )]

    tokens = [tok.strip() for tok in raw_l22.split(",")]
    if any(not tok for tok in tokens):
        return [Problem(
            scope=VARIABLE,
            var_name=var_name,
            field=field,
            severity=WARNING,
            message=f"{field} contains an empty entry in its comma-separated list.",
            invalid_value=raw_l22,
            link_text=link_text,
            link_url=link_url,
            field_part=field_part,
        )]

    valid_l22_ids, vocab_notice = _get_seavox_preferred_labels("L22")
    if valid_l22_ids is None:
        return [Problem(
            scope=VARIABLE,
            var_name=var_name,
            field=field,
            severity=WARNING,
            message=f"Could not check {field} against the {link_text}. {vocab_notice or ''}".strip(),
            invalid_value=raw_l22,
            link_text=link_text,
            link_url=link_url,
            field_part=field_part,
        )]

    problems = []
    for raw_code in tokens:
        code = _normalize_l22_id(raw_code)
        if not code or not _L22_ID_RE.match(code):
            problems.append(Problem(
                scope=VARIABLE,
                var_name=var_name,
                field=field,
                severity=WARNING,
                message=(
                    f"Invalid SeaVoX L22 code '{raw_code}'. Expected an L22 ID "
                    "(e.g. 'TOOL0022' or 'SDN:L22::TOOL0022')."
                ),
                invalid_value=raw_code,
                link_text=link_text,
                link_url=link_url,
                field_part=field_part,
            ))
        elif code not in valid_l22_ids:
            problems.append(Problem(
                scope=VARIABLE,
                var_name=var_name,
                field=field,
                severity=WARNING,
                message=f"SeaVoX L22 code '{code}' was not found in the active {link_text}.",
                invalid_value=code,
                link_text=link_text,
                link_url=link_url,
                field_part=field_part,
            ))
    return problems

def _instrument_reference_problems(variables: list[dict]) -> list[Problem]:
    """Verify <PARAM>:instrument references existing variable(s) in the file (OceanSITES §2.4, §5.3)."""
    vars_by_name = {
        var.get("name"): var
        for var in variables
        if isinstance(var.get("name"), str) and var.get("name").strip()
    }
    referenced_umbrellas: set[str] = set()
    problems: list[Problem] = []

    for var in variables:
        extra_attrs = var.get("extra_attrs")
        if not isinstance(extra_attrs, dict) or "instrument" not in extra_attrs:
            continue

        var_name = var.get("name") or "(unnamed)"
        raw_val = extra_attrs["instrument"]
        if hasattr(raw_val, "tolist"):
            raw_val = raw_val.tolist()
        if isinstance(raw_val, bytes):
            raw_val = raw_val.decode(errors="replace")

        if raw_val is None or (isinstance(raw_val, str) and not raw_val.strip()):
            continue

        values = raw_val if isinstance(raw_val, (list, tuple)) else [raw_val]
        targets = []
        for item in values:
            if isinstance(item, bytes):
                item = item.decode(errors="replace")
            if not isinstance(item, str):
                problems.append(Problem(
                    scope=VARIABLE,
                    var_name=var_name,
                    field="instrument",
                    severity=ERROR,
                    message="instrument attribute must name an umbrella instrument variable in the file.",
                    invalid_value=item if isinstance(item, (int, float, bool)) else None,
                    field_part="value",
                ))
                targets = []
                break
            targets.extend(item.replace(",", " ").split())

        if not targets:
            continue

        if var_name in targets:
            problems.append(Problem(
                scope=VARIABLE,
                var_name=var_name,
                field="instrument",
                severity=ERROR,
                message=f"Variable '{var_name}' cannot reference itself in 'instrument'.",
                invalid_value=var_name,
                field_part="value",
            ))

        referenced_umbrellas.update(t for t in targets if t in vars_by_name and t != var_name)

        missing = list(dict.fromkeys(t for t in targets if t not in vars_by_name))
        if missing:
            problems.append(Problem(
                scope=VARIABLE,
                var_name=var_name,
                field="instrument",
                severity=ERROR,
                message=(
                    f"Referenced instrument variable(s) not found in file: {', '.join(missing)} "
                    "(OceanSITES §2.4)."
                ),
                invalid_value=", ".join(missing),
                field_part="value",
            ))

    # Map each ancillary variable of an umbrella instrument back to its umbrella (e.g. INST_MFGR -> INST)
    ancillary_to_umbrella: dict[str, str] = {}
    for umbrella_name in referenced_umbrellas:
        umbrella_var = vars_by_name.get(umbrella_name)
        if not umbrella_var:
            continue
        umbrella_extra = umbrella_var.get("extra_attrs") or {}
        raw_anc = umbrella_var.get("ancillary_variables") or umbrella_extra.get("ancillary_variables")
        if isinstance(raw_anc, bytes):
            raw_anc = raw_anc.decode(errors="replace")
        if isinstance(raw_anc, str) and raw_anc.strip():
            for anc_name in raw_anc.replace(",", " ").split():
                ancillary_to_umbrella.setdefault(anc_name, umbrella_name)

            # Warn if the umbrella variable itself also defines inline sensor_* attributes
            if isinstance(umbrella_extra, dict):
                for attr_name in sorted(k for k in umbrella_extra if _SENSOR_ATTR_RE.match(k)):
                    problems.append(Problem(
                        scope=VARIABLE,
                        var_name=umbrella_name,
                        field=attr_name,
                        severity=WARNING,
                        message=(
                            f"'{umbrella_name}' is an umbrella instrument variable with ancillary_variables. "
                            f"Adding '{attr_name}' mixes inline sensor_* attributes with the umbrella "
                            "instrument method (OceanSITES §5.3)."
                        ),
                        field_part="key",
                    ))

    # Warn if an umbrella's ancillary instrument variable also defines inline sensor_* attributes
    for anc_name, umbrella_name in ancillary_to_umbrella.items():
        anc_var = vars_by_name.get(anc_name)
        extra_attrs = (anc_var or {}).get("extra_attrs")
        if not isinstance(extra_attrs, dict):
            continue

        for attr_name in sorted(k for k in extra_attrs if _SENSOR_ATTR_RE.match(k)):
            problems.append(Problem(
                scope=VARIABLE,
                var_name=anc_name,
                field=attr_name,
                severity=WARNING,
                message=(
                    f"'{anc_name}' is referenced as an ancillary variable of umbrella instrument "
                    f"'{umbrella_name}'. Adding '{attr_name}' mixes inline sensor_* attributes "
                    "with the umbrella instrument method (OceanSITES §5.3)."
                ),
                field_part="key",
            ))

    return problems

def _parse_numeric(val):
    """Return a float/int if val is numeric (or a numeric string, including CDL 'NaNf'/'-999.0f'), else None."""
    if isinstance(val, bool) or val is None:
        return None
    if isinstance(val, (int, float, np.number)):
        return val
    if isinstance(val, str):
        s = val.strip()
        if not s:
            return None
        try:
            return int(s)
        except ValueError:
            try:
                return float(s)
            except ValueError:
                if len(s) > 1 and s[-1] in ("f", "F", "d", "D"):
                    try:
                        return float(s[:-1])
                    except ValueError:
                        return None
                return None
    return None


def _numeric_attr_problems(var: dict) -> list[Problem]:
    """
    CF §2.5.1 / §2.5.2 numeric attribute checks for a single variable:
      1. _FillValue, missing_value, valid_min, valid_max parse cleanly and fit variable dtype.
      2. All fill/missing attributes (e.g., _FillValue and missing_value) agree in value.
      3. valid_min < valid_max when both are present.
    """
    problems: list[Problem] = []
    name = var.get("name")
    raw_dtype = var.get("dtype")
    if not raw_dtype:
        return problems

    try:
        dt = np.dtype(raw_dtype)
    except TypeError:
        return problems

    if not (np.issubdtype(dt, np.integer) or np.issubdtype(dt, np.floating)):
        return problems

    extra = var.get("extra_attrs") or {}

    # 1. Collect all numeric attributes to check (top-level + extra_attrs)
    attrs_to_check: dict[str, object] = {}

    if var.get("_FillValue") is not None:
        attrs_to_check["_FillValue"] = var["_FillValue"]
    for k in ("valid_min", "valid_max"):
        if var.get(k) is not None:
            attrs_to_check[k] = var[k]
        elif k in extra:
            attrs_to_check[k] = extra[k]

    # Pick up any _FillValue / missing_value variants from extra_attrs via _FILL_ATTR_RE
    for k, v in extra.items():
        if _FILL_ATTR_RE.match(k):
            attrs_to_check[k] = v

    parsed_fill_values: dict[str, int | float] = {}
    parsed_attrs: dict[str, int | float] = {}

    # 2. Validate numeric parsing and dtype compatibility
    for attr_name, raw_val in attrs_to_check.items():
        if raw_val is None or (isinstance(raw_val, str) and not raw_val.strip()):
            continue

        num = _parse_numeric(raw_val)
        if num is None:
            problems.append(Problem(
                scope=VARIABLE,
                var_name=name,
                field=attr_name,
                severity=ERROR,
                message=f"'{attr_name}' must be a numeric value matching {dt.name}, not '{raw_val}'.",
                invalid_value=str(raw_val),
            ))
            continue

        if np.issubdtype(dt, np.integer):
            info = np.iinfo(dt)
            if isinstance(num, (float, np.floating)) and not math.isfinite(float(num)):
                problems.append(Problem(
                    scope=VARIABLE,
                    var_name=name,
                    field=attr_name,
                    severity=ERROR,
                    message=f"'{attr_name}' ({raw_val}) cannot be NaN or infinite for integer type {dt.name}.",
                    invalid_value=str(raw_val),
                ))
                continue
            if isinstance(num, (float, np.floating)) and not float(num).is_integer():
                problems.append(Problem(
                    scope=VARIABLE,
                    var_name=name,
                    field=attr_name,
                    severity=ERROR,
                    message=f"'{attr_name}' ({raw_val}) cannot have a fractional value for integer type {dt.name}.",
                    invalid_value=str(raw_val),
                ))
                continue
            if not (info.min <= num <= info.max):
                problems.append(Problem(
                    scope=VARIABLE,
                    var_name=name,
                    field=attr_name,
                    severity=ERROR,
                    message=f"'{attr_name}' ({raw_val}) is out of range for {dt.name} ({info.min} to {info.max}).",
                    invalid_value=str(raw_val),
                ))
                continue

        elif np.issubdtype(dt, np.floating):
            info = np.finfo(dt)
            if math.isfinite(num) and not (info.min <= num <= info.max):
                problems.append(Problem(
                    scope=VARIABLE,
                    var_name=name,
                    field=attr_name,
                    severity=ERROR,
                    message=f"'{attr_name}' ({raw_val}) overflows {dt.name} range.",
                    invalid_value=str(raw_val),
                ))
                continue

        parsed_attrs[attr_name] = num
        if _FILL_ATTR_RE.match(attr_name):
            parsed_fill_values[attr_name] = num

    # 3. If multiple fill/missing attributes exist, verify they are all equal
    if len(parsed_fill_values) > 1:
        items = list(parsed_fill_values.items())
        ref_name, ref_raw = items[0]
        ref_val = dt.type(ref_raw)

        for other_name, other_raw in items[1:]:
            other_val = dt.type(other_raw)
            both_nan = math.isnan(ref_val) and math.isnan(other_val)
            if not both_nan and ref_val != other_val:
                problems.append(Problem(
                    scope=VARIABLE,
                    var_name=name,
                    field=other_name,
                    severity=ERROR,
                    message=f"'{other_name}' ({other_raw}) must equal '{ref_name}' ({ref_raw}).",
                #    also_fields=[ref_name],
                ))

    # 4. Check valid_min < valid_max
    if "valid_min" in parsed_attrs and "valid_max" in parsed_attrs:
        vmin = dt.type(parsed_attrs["valid_min"])
        vmax = dt.type(parsed_attrs["valid_max"])
        if not (math.isnan(vmin) or math.isnan(vmax)) and vmin > vmax:
            problems.append(Problem(
                scope=VARIABLE,
                var_name=name,
                field="valid_min",
                severity=ERROR,
                message=f"'valid_min' ({parsed_attrs['valid_min']}) must be less than 'valid_max' ({parsed_attrs['valid_max']}).",
                #also_fields=["valid_max"],
            ))

    return problems

def _attribute_name_problems(
    extra_attrs: dict | None,
    scope: str,
    var_name: str | None = None,
    var_type: str | None = None,
) -> list[Problem]:
    """Check extra attribute names for CF §2.3 validity, top-level duplicates, and OceanSITES canonical names."""
    problems: list[Problem] = []
    if not extra_attrs:
        return problems

    if scope == GLOBAL:
        top_level_attrs = _TOP_LEVEL_GLOBAL_ATTRS
        labels = _GLOBAL_LABELS
    else:
        top_level_attrs = _TOP_LEVEL_VARIABLE_ATTRS_BY_TYPE.get(var_type, set())
        labels = _VARIABLE_LABELS

    for attr_name in extra_attrs:
        if attr_name in {"_FillValue"}:
            continue

        # 1. CF §2.3 naming syntax -> hard ERROR
        if not _CF_ATTR_NAME_RE.match(attr_name):
            suggested = re.sub(r"[^A-Za-z0-9_]+", "_", attr_name.strip()).strip("_")
            hint = f" (e.g., '{suggested}')" if suggested and _CF_ATTR_NAME_RE.match(suggested) else ""
            problems.append(Problem(
                scope=scope,
                var_name=var_name,
                field=attr_name,
                field_part="key",
                severity=ERROR,
                message=(
                    f"Names should start with a "
                    f"letter and contain only letters, digits, and underscores{hint}. CF §2.3."
                ),
                invalid_value=attr_name,
            ))
            continue

        # 2. Exact duplicate of a dedicated top-level form field -> hard ERROR
        if attr_name in top_level_attrs:
            label = labels.get(attr_name, attr_name)
            problems.append(Problem(
                scope=scope,
                var_name=var_name,
                field=attr_name,
                field_part="key",
                severity=ERROR,
                message=(
                    f"'{attr_name}' is already managed by the '{label}' field above. "
                    "Move the value there and remove this duplicate row."
                ),
                invalid_value=attr_name,
            ))
            continue

        # 3. Alias / miscased / reordered / misspelled canonical name -> WARNING
        canonical = _resolve_canonical_attr(attr_name, scope)
        also_fields = ()
        if canonical and attr_name != canonical:
            if canonical in top_level_attrs:
                label = labels.get(canonical, canonical)
                msg = (
                    f"'{attr_name}' corresponds to '{canonical}', which is already managed by "
                    f"the '{label}' field above. Move the value there and remove this row."
                )
                valid_options = None
            elif canonical in extra_attrs:
                msg = (
                    f"Both '{attr_name}' and '{canonical}' are present. "
                    f"Consolidate into '{canonical}' and remove '{attr_name}' "
                    "(OceanSITES v1.4)."
                )
                valid_options = None
                also_fields = (canonical,)
            else:
                msg = (
                    f"Consider renaming '{attr_name}' to '{canonical}' to match "
                    "the OceanSITES v1.4 manual."
                )
                valid_options = [canonical]

            problems.append(Problem(
                scope=scope,
                var_name=var_name,
                field=attr_name,
                field_part="key",
                severity=WARNING,
                message=msg,
                invalid_value=attr_name,
                valid_options=valid_options,
                also_fields=also_fields,
            ))

    return problems

def _norm_attr(name: str) -> str:
    return re.sub(r"[^a-z0-9]", "", name.lower())


def _token_signature(name: str) -> tuple[str, ...]:
    tokens: list[str] = []
    for raw in _ATTR_TOKEN_RE.findall(name):
        tok = raw.lower()
        tokens.extend(_ATTR_TOKEN_SYNONYMS.get(tok, (tok,)))
    return tuple(sorted(tokens))


_TOKEN_LOOKUP = {
    scope: {_token_signature(c): c for c in canonicals}
    for scope, canonicals in _CANONICAL_ATTRS_BY_SCOPE.items()
}

_FLAT_LOOKUP = {
    scope: {_norm_attr(c): c for c in canonicals}
    for scope, canonicals in _CANONICAL_ATTRS_BY_SCOPE.items()
}


def _resolve_canonical_attr(attr_name: str, scope: str) -> Optional[str]:
    """Map miscased, reordered, synonymized, or misspelled keys to OceanSITES canonical names."""
    if not isinstance(attr_name, str) or not attr_name.strip():
        return None

    canonicals = _CANONICAL_ATTRS_BY_SCOPE.get(scope, ())
    if attr_name in canonicals:
        return attr_name

    # 1. Order- and case-insensitive token match (with tight synonyms)
    sig = _token_signature(attr_name)
    if sig in _TOKEN_LOOKUP.get(scope, {}):
        return _TOKEN_LOOKUP[scope][sig]

    # 2. Smushed lowercase fallback (e.g. 'qcindicator', 'datecreated')
    flat_lookup = _FLAT_LOOKUP.get(scope, {})
    flat = _norm_attr(attr_name)
    if flat in flat_lookup:
        return flat_lookup[flat]

    # 3. Typo fallback (e.g. 'Convetions', 'QC_indcator')
    if len(flat) >= 6:
        known = _GLOBAL_FIELDS if scope == GLOBAL else _VARIABLE_FIELDS
        if attr_name not in known:
            hit = get_close_matches(flat, flat_lookup.keys(), n=1, cutoff=0.86)
            if hit:
                return flat_lookup[hit[0]]

    return None

def _is_temperature_variable(name: str, var: dict) -> bool:
    if var.get("var_type") in {"qc", "dm", "instrument", "coordinate"}:
        return False

    for attr in ("standard_name", "long_name"):
        val = var.get(attr)
        if isinstance(val, str) and "temperature" in val.strip().lower():
            return True

    if _OCEANSITES_PARAMETER_MAP.get(str(name).strip().upper(), "").endswith("temperature") or (
        "temperature" in _OCEANSITES_PARAMETER_MAP.get(str(name).strip().upper(), "")
    ):
        return True

    units = var.get("units")
    if isinstance(units, str) and units.strip():
        try:
            u = Unit(units.strip())
            # Excludes dimensionless '1' while catching degree_C, degC, K, degree_F, etc.
            if u.is_convertible(Unit("K")):
                return True
        except ValueError:
            pass

    return False

def _temperature_units_metadata_problems(name: str, var: dict) -> list[Problem]:
    """
    CF §3.1.2 (v1.11+): variables with a temperature standard_name should define
    `units_metadata` as one of 'temperature: on_scale', 'temperature: difference',
    or 'temperature: unknown'.
    """
    if not _is_temperature_variable(name, var):
        return []

    extra_attrs = var.get("extra_attrs")
    attrs = extra_attrs if isinstance(extra_attrs, dict) else {}
    raw_val = var.get("units_metadata") if var.get("units_metadata") is not None else attrs.get("units_metadata")

    if isinstance(raw_val, bytes):
        raw_val = raw_val.decode(errors="replace")
    val = raw_val.strip() if isinstance(raw_val, str) else None

    if not val:
        link_text = "CF Conventions §3.1.2"
        return [Problem(
            scope=VARIABLE,
            var_name=name,
            field="units_metadata",
            severity=WARNING,
            message=(
                f"Variable '{name}' represents a temperature quantity and should "
                f"include a 'units_metadata' attribute set to one of: "
                f"{', '.join(repr(v) for v in _UNITS_METADATA_TEMPERATURE_VALUES)} "
                f"({link_text})."
            ),
            valid_options=list(_UNITS_METADATA_TEMPERATURE_VALUES),
            link_text=link_text,
            link_url="https://cfconventions.org/Data/cf-conventions/cf-conventions-1.11/cf-conventions.html#temperature-units",
        )]

    if val not in _UNITS_METADATA_TEMPERATURE_VALUES:
        return [Problem(
            scope=VARIABLE,
            var_name=name,
            field="units_metadata",
            severity=WARNING,
            message=(
                f"'units_metadata' should be one of: "
                f"{', '.join(repr(v) for v in _UNITS_METADATA_TEMPERATURE_VALUES)}."
            ),
            invalid_value=val,
            valid_options=list(_UNITS_METADATA_TEMPERATURE_VALUES),
        )]

    return []

def _ancillary_variable_problems(variables: list[dict]) -> list[Problem]:
    by_name = {str(var.get("name") or "").casefold(): var for var in variables}
    problems = []

    def dimension_names(value):
        if isinstance(value, (list, tuple)):
            return tuple(str(item) for item in value)
        return tuple(str(value or "").split())

    for var in variables:
        var_type = var.get("var_type")
        if var_type not in ("dm", "uncertainty"):
            continue

        name = str(var.get("name") or "")
        suffix = "_DM" if var_type == "dm" else "_UNCERTAINTY"
        parameter_name = name[:-len(suffix)] if name.upper().endswith(suffix) else ""
        parameter = by_name.get(parameter_name.casefold())
        if parameter is None or parameter.get("var_type") != "data":
            problems.append(Problem(
                scope=VARIABLE,
                var_name=name,
                field="dimensions",
                message=f"A {var_type.upper()} variable must have a matching data variable.",
            ))
            continue

        if dimension_names(var.get("dimensions")) != dimension_names(parameter.get("dimensions")):
            problems.append(Problem(
                scope=VARIABLE,
                var_name=name,
                field="dimensions",
                message="Ancillary variable dimensions must match the paired data variable.",
            ))
        if (
            var_type == "uncertainty"
            and _blank_to_none(var.get("units")) != _blank_to_none(parameter.get("units"))
        ):
            problems.append(Problem(
                scope=VARIABLE,
                var_name=name,
                field="units",
                message="Uncertainty units must match the paired data variable.",
            ))
    return problems

def _ices_and_expocode_problems(global_attrs: dict) -> list[Problem]:
    """
    OceanSITES §2.2:
    - Validate platform_{deployment,recovery}_ship_ICES_code against SeaVoX C17.
    - Validate platform_{deployment,recovery}_cruise_ExpoCode format (<4-char ICES><YYYYMMDD>)
      and check its 4-char ICES prefix against C17 and *_ship_ICES_code when present.
    """
    if not isinstance(global_attrs, dict):
        return []

    extra = global_attrs.get("extra_global_attrs")
    extra = extra if isinstance(extra, dict) else {}

    def get_attr(canonical: str) -> tuple[str, str, bool]:
        """Return (actual_key, stripped_value, is_extra)."""
        if canonical in global_attrs and global_attrs.get(canonical) is not None:
            raw = global_attrs[canonical]
            val = (raw.decode(errors="replace") if isinstance(raw, bytes) else str(raw)).strip()
            return canonical, val, False
        for k, raw in extra.items():
            if (_resolve_canonical_attr(k, GLOBAL) or k) == canonical and raw is not None:
                val = (raw.decode(errors="replace") if isinstance(raw, bytes) else str(raw)).strip()
                return k, val, True
        return canonical, "", False

    resolved = {
        canon: get_attr(canon)
        for pair in _CRUISE_SHIP_PAIRS
        for canon in pair
    }
    if not any(val for _, val, _ in resolved.values()):
        return []

    valid_c17_ids, vocab_notice = _get_seavox_preferred_labels("C17")
    link_text = "ICES Platform Codes (C17) vocabulary"
    link_url = _seavox_collection_url("C17")

    problems: list[Problem] = []

    for ship_canon, expo_canon in _CRUISE_SHIP_PAIRS:
        ship_field, ship_val, ship_is_extra = resolved[ship_canon]
        expo_field, expo_val, expo_is_extra = resolved[expo_canon]
        ship_code_norm: Optional[str] = None
        expo_ices_norm: Optional[str] = None

        # 1. *_ship_ICES_code
        if ship_val:
            ship_upper = ship_val.upper()
            if not _ICES_CODE_RE.match(ship_upper):
                problems.append(Problem(
                    scope=GLOBAL,
                    field=ship_field,
                    severity=WARNING,
                    message=(
                        f"{ship_field} '{ship_val}' is not a 4-character ICES ship code, "
                        f"so it should be a 4-character alphanumeric code from the {link_text} "
                        "(e.g. '33RO'; OceanSITES §2.2)."
                    ),
                    invalid_value=ship_val,
                    link_text=link_text,
                    link_url=link_url,
                    field_part="value" if ship_is_extra else None,
                ))
            else:
                ship_code_norm = ship_upper
                if ship_val != ship_upper:
                    problems.append(Problem(
                        scope=GLOBAL,
                        field=ship_field,
                        severity=WARNING,
                        message=(
                            f"{ship_field} '{ship_val}' is not uppercase, so it should be "
                            f"'{ship_upper}' (OceanSITES §2.2)."
                        ),
                        invalid_value=ship_val,
                        valid_options=[ship_upper],
                        field_part="value" if ship_is_extra else None,
                    ))
                if valid_c17_ids is None:
                    problems.append(Problem(
                        scope=GLOBAL,
                        field=ship_field,
                        severity=WARNING,
                        message=f"Could not check {ship_field} against the {link_text}. {vocab_notice or ''}".strip(),
                        invalid_value=ship_val,
                        link_text=link_text,
                        link_url=link_url,
                        field_part="value" if ship_is_extra else None,
                    ))
                elif ship_upper not in valid_c17_ids:
                    problems.append(Problem(
                        scope=GLOBAL,
                        field=ship_field,
                        severity=WARNING,
                        message=(
                            f"ICES ship code '{ship_upper}' in {ship_field} was not found in the active "
                            f"{link_text}, so verify it against C17 (OceanSITES §2.2)."
                        ),
                        invalid_value=ship_upper,
                        link_text=link_text,
                        link_url=link_url,
                        field_part="value" if ship_is_extra else None,
                    ))

        # 2. *_cruise_ExpoCode
        if expo_val:
            expo_upper = expo_val.upper()
            m = _EXPOCODE_RE.match(expo_upper)
            if not m:
                problems.append(Problem(
                    scope=GLOBAL,
                    field=expo_field,
                    severity=WARNING,
                    message=(
                        f"{expo_field} '{expo_val}' does not match '<4-char ICES code><YYYYMMDD>', "
                        "so it should combine the 4-character ICES ship code and cruise start date "
                        "(e.g. '33RO20200615'; OceanSITES §2.2)."
                    ),
                    invalid_value=expo_val,
                    link_text=link_text,
                    link_url=link_url,
                    field_part="value" if expo_is_extra else None,
                ))
            else:
                ices_part = m.group("ices")
                y, mo, d = int(m.group("year")), int(m.group("month")), int(m.group("day"))
                expo_ices_norm = ices_part

                try:
                    datetime(y, mo, d)
                except ValueError:
                    problems.append(Problem(
                        scope=GLOBAL,
                        field=expo_field,
                        severity=WARNING,
                        message=(
                            f"Date '{m.group('year')}{m.group('month')}{m.group('day')}' in {expo_field} "
                            f"'{expo_val}' is not a valid calendar date, so it should use a valid YYYYMMDD "
                            "cruise start date (OceanSITES §2.2)."
                        ),
                        invalid_value=expo_val,
                        field_part="value" if expo_is_extra else None,
                    ))

                if expo_val != expo_upper:
                    problems.append(Problem(
                        scope=GLOBAL,
                        field=expo_field,
                        severity=WARNING,
                        message=(
                            f"{expo_field} '{expo_val}' is not uppercase, so it should be "
                            f"'{expo_upper}' (OceanSITES §2.2)."
                        ),
                        invalid_value=expo_val,
                        valid_options=[expo_upper],
                        field_part="value" if expo_is_extra else None,
                    ))

                if valid_c17_ids is None:
                    problems.append(Problem(
                        scope=GLOBAL,
                        field=expo_field,
                        severity=WARNING,
                        message=f"Could not check {expo_field} against the {link_text}. {vocab_notice or ''}".strip(),
                        invalid_value=expo_val,
                        link_text=link_text,
                        link_url=link_url,
                        field_part="value" if expo_is_extra else None,
                    ))
                elif ices_part not in valid_c17_ids:
                    problems.append(Problem(
                        scope=GLOBAL,
                        field=expo_field,
                        severity=WARNING,
                        message=(
                            f"ICES prefix '{ices_part}' in {expo_field} '{expo_val}' was not found in "
                            f"the active {link_text}, so verify the 4-character ship code (OceanSITES §2.2)."
                        ),
                        invalid_value=ices_part,
                        link_text=link_text,
                        link_url=link_url,
                        field_part="value" if expo_is_extra else None,
                    ))

        # 3. Cross-check ExpoCode prefix against *_ship_ICES_code
        if ship_code_norm and expo_ices_norm and ship_code_norm != expo_ices_norm:
            same_container = ship_is_extra == expo_is_extra
            problems.append(Problem(
                scope=GLOBAL,
                field=expo_field,
                severity=WARNING,
                message=(
                    f"{expo_field} '{expo_val}' starts with ICES code '{expo_ices_norm}', while "
                    f"{ship_field} is '{ship_val}', so both should reference the same 4-character "
                    "ICES ship code (OceanSITES §2.2)."
                ),
                invalid_value=expo_val,
                also_fields=(ship_field,) if same_container else (),
                field_part="value" if expo_is_extra else None,
            ))

    return problems

def _cell_methods_problems(variables: list[dict]) -> list[Problem]:
    """
    CF §7.3 / Appendix E & OceanSITES §2.4:
    Verify every `<name>: <method>` entry in `cell_methods` references an existing
    dimension or coordinate variable and uses a valid CF Appendix E method.
    """
    known_names: set[str] = set()
    for var in variables or []:
        if not isinstance(var, dict):
            continue
        v_name = var.get("name")
        if isinstance(v_name, str) and v_name.strip():
            v_name = v_name.strip()
            axis_val = str(
                var.get("axis")
                or (var.get("extra_attrs") or {}).get("axis")
                or (var.get("attributes") or {}).get("axis")
                or ""
            ).strip().upper()
            if var.get("var_type") == "coordinate" or axis_val in _AXIS_ORDER:
                known_names.add(v_name)

        raw_dims = var.get("dimensions")
        if isinstance(raw_dims, (list, tuple)):
            dims = [str(d).strip() for d in raw_dims if str(d).strip()]
        elif isinstance(raw_dims, str):
            dims = raw_dims.strip().split()
        else:
            dims = []
        known_names.update(dims)

    problems: list[Problem] = []
    for var in variables or []:
        if not isinstance(var, dict):
            continue
        extra_attrs = var.get("extra_attrs") or {}
        attributes = var.get("attributes") or {}
        raw_cm = (
            var.get("cell_methods")
            if var.get("cell_methods") is not None
            else extra_attrs.get("cell_methods")
            if "cell_methods" in extra_attrs
            else attributes.get("cell_methods")
        )
        if isinstance(raw_cm, bytes):
            raw_cm = raw_cm.decode(errors="replace")
        if raw_cm is None or (isinstance(raw_cm, str) and not raw_cm.strip()):
            continue

        var_name = var.get("name") or "(unnamed)"
        if not isinstance(raw_cm, str):
            problems.append(Problem(
                scope=VARIABLE,
                var_name=var_name,
                field="cell_methods",
                severity=WARNING,
                message="cell_methods must be a string of '<name>: <method>' entries (CF §7.3).",
                invalid_value=raw_cm if isinstance(raw_cm, (int, float, bool)) else None,
            ))
            continue

        cm_text = raw_cm.strip()
        # Strip parenthesized qualifiers like `(interval: 1 hour comment: ...)` before parsing entries
        stripped_text = re.sub(r"\([^)]*\)", " ", cm_text)
        matches = list(_CELL_METHOD_ENTRY_RE.finditer(stripped_text))

        if not matches:
            problems.append(Problem(
                scope=VARIABLE,
                var_name=var_name,
                field="cell_methods",
                severity=WARNING,
                message=(
                    f"Invalid cell_methods syntax '{cm_text}'. Expected '<name>: <method>' "
                    f"(valid CF Appendix E methods: {', '.join(sorted(_CF_CELL_METHODS))}; CF §7.3)."
                ),
                invalid_value=cm_text,
            ))
            continue

        # Ensure there are no stray non-whitespace/non-parenthesis tokens outside `<name>: <method>` pairs
        residual = stripped_text
        for m in reversed(matches):
            residual = residual[:m.start()] + " " + residual[m.end():]
        if residual.strip():
            problems.append(Problem(
                scope=VARIABLE,
                var_name=var_name,
                field="cell_methods",
                severity=WARNING,
                message=(
                    f"Could not parse all entries in cell_methods '{cm_text}'. "
                    "Use '<name>: <method>' format separated by spaces (CF §7.3)."
                ),
                invalid_value=cm_text,
            ))
            continue

        for m in matches:
            names_part = m.group(1)
            method = m.group(2).strip().lower()

            for ref_name in (part.strip() for part in names_part.split(":")):
                if ref_name not in known_names:
                    problems.append(Problem(
                        scope=VARIABLE,
                        var_name=var_name,
                        field="cell_methods",
                        severity=WARNING,
                        message=(
                            f"'{ref_name}' in cell_methods is not an existing dimension or "
                            "coordinate variable in the file (CF §7.3)."
                        ),
                        invalid_value=ref_name,
                    ))

            if method not in _CF_CELL_METHODS:
                problems.append(Problem(
                    scope=VARIABLE,
                    var_name=var_name,
                    field="cell_methods",
                    severity=WARNING,
                    message=(
                        f"'{m.group(2).strip()}' is not a valid CF Appendix E cell method. "
                        f"Expected one of: {', '.join(sorted(_CF_CELL_METHODS))} (CF §7.3)."
                    ),
                    invalid_value=m.group(2).strip(),
                    valid_options=sorted(_CF_CELL_METHODS),
                ))

    return problems

def _qc_indicator_already_set(extra_attrs: dict, val_str: str) -> bool:
    targets = _RETIRED_QC_PROCEDURE_TARGET_QC.get(val_str.casefold())
    if not targets:
        return False
    for k, v in extra_attrs.items():
        if k.strip().casefold() == "qc_indicator" and v is not None:
            val = v.decode(errors="replace") if isinstance(v, bytes) else str(v)
            if val.strip().casefold() in targets:
                return True
    return False
    
def _processing_level_problems(
    extra_attrs: Any, scope: str, var_name: Optional[str] = None
) -> list[Problem]:
    if not isinstance(extra_attrs, dict):
        return []

    matched_key = next(
        (k for k in extra_attrs if k.strip().casefold() == "processing_level"),
        None,
    )
    if matched_key is None:
        return []

    value = extra_attrs[matched_key]
    if isinstance(value, bytes):
        value = value.decode(errors="replace")
    if isinstance(value, str):
        value = value.strip()
        if value == "":
            return []
        if value.casefold() in {v.casefold() for v in _PROCESSING_LEVEL_VALUES}:
            return []
        if _OTHER_QC_PROCESS_PREFIX_RE.match(value):
            return []

    val_str = str(value).strip() if value is not None else ""
    mapped = _LEGACY_QC_PROCEDURE_MAP.get(val_str)
    retired_entry = _RETIRED_QC_PROCEDURE_INFO.get(val_str)
    if retired_entry is None:
        retired_entry = next(
            (
                (lbl, qc_hint)
                for lbl, qc_hint in _RETIRED_QC_PROCEDURE_INFO.values()
                if lbl.casefold() == val_str.casefold()
            ),
            None,
        )

    if mapped:
        message = (
            f"Legacy QC_procedure code {val_str} translates to '{mapped}' in OceanSITES v1.4."
        )
    elif retired_entry is not None:
        retired_label, qc_hint = retired_entry
        label_desc = (
            f"code {val_str} ('{retired_label}')"
            if val_str in _RETIRED_QC_PROCEDURE_INFO
            else f"'{retired_label}'"
        )
        hint_text = (
            f" {qc_hint}"
            if not _qc_indicator_already_set(extra_attrs, val_str)
            else ""
        )
        message = (
            f"{label_desc.capitalize()} is a retired v1.2 QC_procedure value.{hint_text} "
            "Use a v1.4 processing_level such as 'Raw instrument data', "
            "'Instrument data that has been converted to geophysical values', "
            "'Data manually reviewed', or 'Other QC process applied'."
        )
    else:
        message = (
            "Standardized processing_level should be one of: "
            f"{'; '.join(_PROCESSING_LEVEL_VALUES)}."
            "\n\nFor custom QC descriptions, start with "
            "'Other QC process applied: ...' and/or move notes to 'history' or 'comment'"
        )

    ordered_options = (
        [mapped] + [v for v in _PROCESSING_LEVEL_VALUES if v != mapped]
        if mapped in _PROCESSING_LEVEL_VALUES
        else list(_PROCESSING_LEVEL_VALUES)
    )

    return [Problem(
        scope=scope,
        var_name=var_name,
        field=matched_key,
        severity=WARNING,
        message=(
            message
        ),
        invalid_value=value if isinstance(value, (str, int, float, bool)) else None,
        valid_options=ordered_options,
        field_part="value",
    )]

def _qc_procedure_problems(
    extra_attrs: Any, scope: str, var_name: Optional[str] = None
) -> list[Problem]:
    """Warn when legacy OceanSITES v1.2 QC_procedure is present and suggest processing_level."""
    if not isinstance(extra_attrs, dict):
        return []

    problems: list[Problem] = []
    for attr_name, raw_val in extra_attrs.items():
        if attr_name.strip().casefold() != "qc_procedure":
            continue

        val = raw_val.decode(errors="replace") if isinstance(raw_val, bytes) else raw_val
        val_str = str(val).strip() if val is not None else ""

        problems.append(Problem(
            scope=scope,
            var_name=var_name,
            field=attr_name,
            severity=WARNING,
            message=(
                f"Consider renaming the '{attr_name}' attribute to 'processing_level'. "
                "QC_procedure was replaced by processing_level in OceanSITES v1.3."
            ),
            invalid_value=attr_name,
            field_part="key",
        ))

        mapped = _LEGACY_QC_PROCEDURE_MAP.get(val_str)
        retired_entry = _RETIRED_QC_PROCEDURE_INFO.get(val_str)
        if mapped:
            problems.append(Problem(
                scope=scope,
                var_name=var_name,
                field=attr_name,
                severity=WARNING,
                message=(
                    f"Legacy QC_procedure code {val_str} translates to '{mapped}' "
                    "under the updated processing_level key."
                ),
                invalid_value=val if isinstance(val, (str, int, float, bool)) else None,
                valid_options=[mapped],
                field_part="value",
            ))
        elif retired_entry is not None:
            retired_label, qc_hint = retired_entry
            hint_block = (
                f"\n\n{qc_hint} "
                if not _qc_indicator_already_set(extra_attrs, val_str)
                else ""
            )
            problems.append(Problem(
                scope=scope,
                var_name=var_name,
                field=attr_name,
                severity=WARNING,
                message=(
                    f"Legacy QC_procedure code {val_str} ('{retired_label}') has no direct "
                    "processing_level equivalent in OceanSITES v1.4."
                    f"{hint_block}"
                    "\n\nAfter renaming to processing_level, select the processing stage typically "
                    "'Raw instrument data' for uncalibrated sensor output or "
                    "'Instrument data that has been converted to geophysical values' if already in physical units.\n\n"
                ),
                invalid_value=val if isinstance(val, (str, int, float, bool)) else None,
                valid_options=list(_PROCESSING_LEVEL_VALUES),
                field_part="value",
            ))

    return problems
    
def _seavox_collection_url(collection_id: str) -> str:
    return (
        "https://vocab.nerc.ac.uk/collection/"
        f"{quote(collection_id, safe='')}/current/"
    )

_SEAVOX_CACHE = {}

def _normalize_l22_id(raw_code: str) -> str:
    """Extract uppercase L22 ID (e.g. 'TOOL0022') from bare IDs, SDN URNs, or NERC URIs."""
    return raw_code.strip().rstrip("/").upper().rsplit("/", 1)[-1].split("::")[-1]

def _get_seavox_preferred_labels(collection_id: str) -> tuple[frozenset[str] | None, str | None]:
    global _SEAVOX_CACHE
    collection_id = collection_id.upper()

    assets_dir = os.path.join(os.path.dirname(__file__), "..", "assets")
    json_path = resolve_vocabulary_path(f"seavox_{collection_id}.json", fallback_dir=assets_dir)
    mtime_ns = get_file_mtime_ns(json_path)

    cached = _SEAVOX_CACHE.get(collection_id)
    if cached is not None and cached[0] == mtime_ns:
        return cached[1], None

    try:
        with open(json_path, 'r', encoding='utf-8') as f:
            data = json.load(f)

        if collection_id in {"L22", "C17"} and isinstance(data, dict) and "@graph" not in data:
            ids = {_normalize_l22_id(k) for k in data if isinstance(k, str) and k.strip()}
            if not ids:
                return None, f"Local SeaVoX {collection_id} file contains no valid IDs."
            frozen_ids = frozenset(ids)
            _SEAVOX_CACHE[collection_id] = (mtime_ns, frozen_ids)
            return frozen_ids, None

        labels = set()
        for concept in data.get("@graph", []):
            if concept.get("owl:deprecated") in (True, "true", "True"):
                continue

            preferred_label = concept.get("skos:prefLabel")
            if isinstance(preferred_label, dict):
                if preferred_label.get("@language") != "en":
                    continue
                preferred_label = preferred_label.get("@value")

            if isinstance(preferred_label, str) and preferred_label.strip():
                labels.add(preferred_label.strip())

        if not labels:
            return None, f"Local SeaVoX {collection_id} file contains no valid labels."

        frozen_labels = frozenset(labels)
        _SEAVOX_CACHE[collection_id] = (mtime_ns, frozen_labels)
        return frozen_labels, None

    except FileNotFoundError:
        return None, f"Local vocabulary file for {collection_id} is missing. Run portal_core.refresh_vocabularies."
    except Exception as e:
        return None, f"Error reading local {collection_id} file: {e}"

def _seavox_vocabulary_value_problem(
    value: Any,
    attribute: str,
    collection_id: str,
    vocabulary_name: str,
    scope: str,
    var_name: Optional[str] = None,
    record: Optional[dict] = None,
) -> list[Problem]:

    recommendation = None

    if isinstance(value, bytes):
        value = value.decode(errors="replace")
    if isinstance(value, str):
        value = value.strip()
    is_empty = value is None or value == ""
    link_text = f"{vocabulary_name} ({collection_id}) vocabulary"
    if is_empty and not (scope == GLOBAL and attribute in ("sea_area", "area")):
        return []

    labels, vocabulary_notice = _get_seavox_preferred_labels(collection_id)

    if (
        not is_empty
        and labels is not None
        and isinstance(value, str)
        and value.casefold() in {lbl.casefold() for lbl in labels}
    ):
        if vocabulary_notice is None:
            return []
        message = (
            f"{attribute} matches the cached {link_text}, but it could not "
            f"be refreshed. {vocabulary_notice}"
        )
    elif labels is None:
        if is_empty:
            return []
        message = (
            f"Could not check {attribute} against the {link_text}. "
            f"{vocabulary_notice}"
        )
        if recommendation:
            message = f"{message} {recommendation}"
    else:
        message = f"{attribute} should be in the {link_text}."
        if vocabulary_notice:
            message = f"{message} {vocabulary_notice}"
        if scope == GLOBAL and attribute in ("sea_area", "area") and isinstance(record, dict):
            suggestions = _recommend_sea_areas_for_record(record, limit=3)
            if suggestions:
                formatted = ", ".join(f"'{s}'" for s in suggestions)
                message = f"{message} Suggested matches for these geospatial bounds: {formatted}."

    return [Problem(
        scope=scope,
        var_name=var_name,
        field=attribute,
        severity=WARNING,
        message=message,
        invalid_value=value if isinstance(value, (str, int, float, bool)) else None,
        valid_options=sorted(labels) if labels is not None else None,
        link_text=link_text,
        link_url=_seavox_collection_url(collection_id),
        field_part="value",
    )]


_SEAVOX_C19_SPATIAL_CACHE: Optional[tuple[Optional[int], list[dict]]] = None


def _normalize_lon_180(lon: float) -> float:
    """Wrap longitude into [-180, 180], preserving +180."""
    if lon == 180.0:
        return 180.0
    wrapped = ((lon + 180.0) % 360.0) - 180.0
    return 180.0 if wrapped == -180.0 and lon > 0 else wrapped


def _lon_segments(west: float, east: float) -> list[tuple[float, float]]:
    """Split a [west, east] longitude span into 1 or 2 non-wrapping [-180, 180] intervals."""
    w = _normalize_lon_180(west)
    e = _normalize_lon_180(east)
    if west == -180.0 and east == 180.0:
        return [(-180.0, 180.0)]
    if w <= e:
        return [(w, e)]
    return [(w, 180.0), (-180.0, e)]


def _lon_span_deg(west: float, east: float) -> float:
    return sum(max(0.0, hi - lo) for lo, hi in _lon_segments(west, east))


def _lon_overlap_deg(w1: float, e1: float, w2: float, e2: float) -> float:
    total = 0.0
    for a_lo, a_hi in _lon_segments(w1, e1):
        for b_lo, b_hi in _lon_segments(w2, e2):
            lo = max(a_lo, b_lo)
            hi = min(a_hi, b_hi)
            if hi > lo:
                total += hi - lo
    return total


def _lon_contains(
    outer_w: float,
    outer_e: float,
    inner_w: float,
    inner_e: float,
    tol: float = 1e-6,
) -> bool:
    outer_segs = _lon_segments(outer_w, outer_e)
    for in_lo, in_hi in _lon_segments(inner_w, inner_e):
        if in_lo == in_hi:
            if not any((o_lo - tol) <= in_lo <= (o_hi + tol) for o_lo, o_hi in outer_segs):
                return False
        else:
            covered = sum(
                max(0.0, min(in_hi, o_hi + tol) - max(in_lo, o_lo - tol))
                for o_lo, o_hi in outer_segs
            )
            if covered + tol < (in_hi - in_lo):
                return False
    return True


def _get_seavox_c19_spatial_nodes() -> list[dict]:
    """Load and cache C19 concepts that embed Spatial_Coverage bounding boxes."""
    global _SEAVOX_C19_SPATIAL_CACHE
    assets_dir = os.path.join(os.path.dirname(__file__), "..", "assets")
    json_path = resolve_vocabulary_path("seavox_C19.json", fallback_dir=assets_dir)
    mtime_ns = get_file_mtime_ns(json_path)

    if (
        isinstance(_SEAVOX_C19_SPATIAL_CACHE, tuple)
        and _SEAVOX_C19_SPATIAL_CACHE[0] == mtime_ns
    ):
        return _SEAVOX_C19_SPATIAL_CACHE[1]

    nodes: list[dict] = []
    try:
        with open(json_path, "r", encoding="utf-8") as f:
            data = json.load(f)

        for entry in data.get("@graph", []):
            if not isinstance(entry, dict):
                continue
            if "/collection/C19/current/" not in str(entry.get("@id", "")):
                continue
            if entry.get("owl:deprecated") is True:
                continue

            pref = entry.get("skos:prefLabel")
            label = pref.get("@value") if isinstance(pref, dict) else pref
            if not isinstance(label, str) or not label.strip():
                continue
            label = label.strip()

            defn = entry.get("skos:definition")
            raw_defn = defn.get("@value") if isinstance(defn, dict) else defn
            if not isinstance(raw_defn, str) or "Spatial_Coverage" not in raw_defn:
                continue

            try:
                parsed_defn = json.loads(raw_defn)
            except Exception:
                continue
            sc = parsed_defn.get("Spatial_Coverage") or (parsed_defn.get("node") or {}).get("Spatial_Coverage")
            if not isinstance(sc, dict):
                continue

            try:
                south = float(sc["Southernmost_latitude"])
                north = float(sc["Northernmost_latitude"])
                west = float(sc["Westernmost_longitude"])
                east = float(sc["Easternmost_longitude"])
            except (KeyError, TypeError, ValueError):
                continue

            if not all(math.isfinite(v) for v in (south, north, west, east)):
                continue
            if south > north:
                south, north = north, south

            lat_span = max(0.01, north - south)
            lon_span = max(0.01, _lon_span_deg(west, east))
            nodes.append({
                "label": label,
                "south": south,
                "north": north,
                "west": west,
                "east": east,
                "area": lat_span * lon_span,
            })
    except Exception:
        nodes = []

    _SEAVOX_C19_SPATIAL_CACHE = (mtime_ns, nodes)
    return nodes


def recommend_sea_areas(
    lat_min: Any,
    lat_max: Any,
    lon_min: Any,
    lon_max: Any,
    limit: int = 3,
) -> list[str]:
    """Return 1-3 SeaVoX C19 prefLabels matching the given geospatial lat/lon bounds."""
    try:
        s_lat = float(lat_min)
        n_lat = float(lat_max)
        w_lon = float(lon_min)
        e_lon = float(lon_max)
    except (TypeError, ValueError):
        return []

    if not all(math.isfinite(v) for v in (s_lat, n_lat, w_lon, e_lon)):
        return []
    if s_lat > n_lat or not (-90.0 <= s_lat <= 90.0 and -90.0 <= n_lat <= 90.0):
        return []
    if not (-180.0 <= w_lon <= 360.0 and -180.0 <= e_lon <= 360.0):
        return []

    nodes = _get_seavox_c19_spatial_nodes()
    if not nodes:
        return []

    is_point_lat = abs(n_lat - s_lat) < 1e-6
    is_point_lon = abs(_normalize_lon_180(e_lon) - _normalize_lon_180(w_lon)) < 1e-6
    query_area = max(1e-4, (n_lat - s_lat) * _lon_span_deg(w_lon, e_lon))

    containing: list[tuple[float, str]] = []
    overlapping: list[tuple[float, float, str]] = []

    for node in nodes:
        ns, nn, nw, ne = node["south"], node["north"], node["west"], node["east"]
        lat_inside = (ns - 1e-6) <= s_lat and n_lat <= (nn + 1e-6)
        lon_inside = _lon_contains(nw, ne, w_lon, e_lon)
        if lat_inside and lon_inside:
            containing.append((node["area"], node["label"]))
            continue

        lat_ov = min(n_lat, nn) - max(s_lat, ns)
        if is_point_lat and (ns - 1e-6) <= s_lat <= (nn + 1e-6):
            lat_ov = 1e-2
        if lat_ov <= 0:
            continue

        lon_ov = _lon_overlap_deg(w_lon, e_lon, nw, ne)
        if is_point_lon and _lon_contains(nw, ne, w_lon, e_lon):
            lon_ov = 1e-2
        if lon_ov <= 0:
            continue

        ov_area = lat_ov * lon_ov
        coverage_ratio = min(1.0, ov_area / query_area)
        overlapping.append((-coverage_ratio, node["area"], node["label"]))

    containing.sort(key=lambda item: (item[0], item[1]))
    overlapping.sort(key=lambda item: (item[0], item[1], item[2]))

    picks: list[str] = []
    seen: set[str] = set()
    for _, lbl in containing:
        if lbl not in seen:
            seen.add(lbl)
            picks.append(lbl)
            if len(picks) >= limit:
                return picks

    for _, _, lbl in overlapping:
        if lbl not in seen:
            seen.add(lbl)
            picks.append(lbl)
            if len(picks) >= limit:
                return picks

    return picks


def _recommend_sea_areas_for_record(record: dict, limit: int = 3) -> list[str]:
    extra = record.get("extra_global_attrs")
    extra_dict = extra if isinstance(extra, dict) else {}

    def _bound(name: str):
        val = record.get(name)
        return val if val is not None else extra_dict.get(name)

    return recommend_sea_areas(
        _bound("geospatial_lat_min"),
        _bound("geospatial_lat_max"),
        _bound("geospatial_lon_min"),
        _bound("geospatial_lon_max"),
        limit=limit,
    )


def _seavox_vocabulary_problems(
    record: Any, scope: str, var_name: Optional[str] = None
) -> list[Problem]:
    if not isinstance(record, dict):
        return []

    problems = []
    for attribute, collection_id, vocabulary_name, container, recommendation in (
        _SEAVOX_ATTRIBUTE_VOCABULARIES.get(scope, ())
    ):
        attributes = record.get(container) if container else record
        if not isinstance(attributes, dict) or attribute not in attributes:
            continue
        problems.extend(_seavox_vocabulary_value_problem(
            attributes[attribute],
            attribute,
            collection_id,
            vocabulary_name,
            scope,
            var_name,
            record=record if scope == GLOBAL else None,
        ))
        if recommendation:
            has_canonical = attribute == "area" and "sea_area" in attributes
            msg = (
                "Both 'area' and 'sea_area' are present. Consolidate into 'sea_area' "
                "and remove 'area' (OceanSITES v1.4)."
                if has_canonical
                else recommendation
            )
            problems.append(Problem(
                scope=scope,
                var_name=var_name,
                field=attribute,
                severity=WARNING,
                message=msg,
                field_part="key",
                also_fields=("sea_area",) if has_canonical else (),
            ))
    return problems

_THREDDS_CACHE = None

def _get_thredds_site_codes() -> set[str]:
    global _THREDDS_CACHE
    assets_dir = os.path.join(os.path.dirname(__file__), "..", "assets")
    xml_path = resolve_vocabulary_path("thredds_catalog.xml", fallback_dir=assets_dir)
    mtime_ns = get_file_mtime_ns(xml_path)

    if isinstance(_THREDDS_CACHE, tuple) and _THREDDS_CACHE[0] == mtime_ns:
        return _THREDDS_CACHE[1]

    try:
        tree = ET.parse(xml_path)
        root = tree.getroot()

        sites = set()
        for elem in root.iter():
            if elem.tag.endswith('catalogRef') or elem.tag.endswith('dataset'):
                for attr_key, attr_val in elem.attrib.items():
                    if attr_key.endswith('title') or attr_key == 'name':
                        if attr_val not in ("DATA", "catalog.xml", "oceansites", ""):
                            sites.add(attr_val.upper())

        _THREDDS_CACHE = (mtime_ns, sites)
        return sites

    except Exception as e:
        print(f"THREDDS LOCAL READ ERROR: {e}")
        return set()

_CF_CACHE = None

def _get_cf_standard_names() -> dict:
    global _CF_CACHE
    assets_dir = os.path.join(os.path.dirname(__file__), "..", "assets")
    json_path = resolve_vocabulary_path("cf_standard_names.json", fallback_dir=assets_dir)
    xml_path = resolve_vocabulary_path("cf-standard-name-table.xml", fallback_dir=assets_dir)
    mtime_ns = get_file_mtime_ns(json_path) or get_file_mtime_ns(xml_path)

    if isinstance(_CF_CACHE, tuple) and _CF_CACHE[0] == mtime_ns:
        return _CF_CACHE[1]

    try:
        if json_path.is_file():
            with open(json_path, "r", encoding="utf-8") as f:
                data = json.load(f)
            if isinstance(data, dict):
                _CF_CACHE = (mtime_ns, data)
                return data

        cf_dict = {}
        tree = ET.parse(xml_path)
        root = tree.getroot()

        for entry in root.findall("entry"):
            name = entry.get("id")
            units = entry.findtext("canonical_units")
            if name and units:
                cf_dict[name] = units

        for alias in root.findall("alias"):
            alias_name = alias.get("id")
            target_name = alias.findtext("entry_id")
            if alias_name and target_name and target_name in cf_dict:
                cf_dict[alias_name] = cf_dict[target_name]

        _CF_CACHE = (mtime_ns, cf_dict)
        return cf_dict
    except Exception as e:
        print(f"CF LOCAL READ ERROR: {e}")
        return {}

def _data_variable_name_problems(name: str, var: dict) -> list[Problem]:
    """Validates standard_name, long_name, and Parameter code mappings for Data Variables."""
    if var.get("var_type") != "data":
        return []

    problems = []
    
    standard_name = var.get("standard_name")
    if isinstance(standard_name, str): standard_name = standard_name.strip() or None
    
    long_name = var.get("long_name")
    if isinstance(long_name, str): long_name = long_name.strip() or None

    if not standard_name and not long_name:
        # Paint the standard_name box red
        problems.append(Problem(
            scope=VARIABLE,
            var_name=name,
            field="standard_name",
            severity=ERROR,
            message="Either standard_name or long_name must be provided."
        ))

    # Note: Pydantic already enforces that at least ONE is present, so we just check validity.
    active_name = None
    cf_names = _get_cf_standard_names()

    cf_link_text = "CF Standard Name Table"
    cf_link_url = "https://cfconventions.org/Data/cf-standard-names/current/build/cf-standard-name-table.html"

    # 1. Verify CF Standard Name legitimacy
    if not cf_names:
        # THE NETWORK CHECK: If the list is empty, warn the user instead of failing silently!
        problems.append(Problem(
            scope=VARIABLE, 
            var_name=name, 
            field="standard_name" if standard_name else "long_name", 
            severity=WARNING,
            message=f"Could not reach the server to validate this name against the {cf_link_text}. Network connection failed.",
            link_text=cf_link_text,
            link_url=cf_link_url
        ))
        active_name = standard_name or long_name
    else:
        if standard_name:
            if cf_names and standard_name not in cf_names:
                problems.append(Problem(
                    scope=VARIABLE,
                    var_name=name,
                    field="standard_name",
                    severity=ERROR,
                    message=(
                        f"'{standard_name}' is not in the official {cf_link_text}. "
                        "If this is a non-standard parameter, please clear this field and use "
                        "the 'Long Name' attribute instead."
                    ),
                    link_text=cf_link_text,
                    link_url=cf_link_url
                ))
                active_name = long_name or standard_name  # fallback for the mapping checks
            else:
                active_name = standard_name
        else:
            if long_name and cf_names and long_name in cf_names:
                problems.append(Problem(
                    scope=VARIABLE,
                    var_name=name,
                    field="long_name",
                    severity=ERROR,
                    message=(
                        f"'{long_name}' is a valid CF standard name. "
                        "We recommend moving it to the 'Standard name' field."
                    )
                ))
            active_name = long_name

    # 2. Cross-reference checks against the OceanSITES manual
    param_code = str(name).strip().upper()
    
    # Check if the parameter code matches the expected long_name / standard_name
    expected_active = _OCEANSITES_PARAMETER_MAP.get(param_code)
    if expected_active and active_name:
        if cf_names and expected_active not in cf_names:
            if long_name and long_name != expected_active:
                problems.append(Problem(
                    scope=VARIABLE,
                    var_name=name,
                    field="long_name",
                    severity=WARNING,
                    message=f"Parameter '{param_code}' typically uses the long_name '{expected_active}'.",
                    valid_options=[expected_active]
                ))
        elif active_name != expected_active:
            field = "standard_name" if (cf_names or standard_name) else "long_name"
            problems.append(Problem(
                scope=VARIABLE,
                var_name=name,
                field=field,
                severity=WARNING,
                message=f"Parameter '{param_code}' typically uses the {field} '{expected_active}'.",
                valid_options=[expected_active]
            ))

    # Check if the provided name expects a different parameter code
    if active_name in _OCEANSITES_REVERSE_MAP:
        expected_params = _OCEANSITES_REVERSE_MAP[active_name]
        if param_code not in expected_params:
            field = "standard_name" if standard_name == active_name else "long_name"
            problems.append(Problem(
                scope=VARIABLE,
                var_name=name,
                field=field,
                severity=WARNING,
                message=f"Name '{active_name}' is normally associated with parameter code(s): {', '.join(expected_params)}."
            ))

    # Check for UDUNITS unit compatability
    units = var.get("units") # Make sure to grab 'units' from your variable dictionary

    if not units or not isinstance(units, str):
        return problems
    
    #special cases
    if units.strip().lower() in ["psu", "pss-78"]:
        problems.append(Problem(
            scope=VARIABLE,
            var_name=name,
            field="units",
            severity=ERROR,
            message=(
                f"'{units}' is not a valid CF/UDUNITS unit because salinity is a dimensionless ratio. "
                "Per CF Conventions, for practical salinity, use '1' or '1e-3' instead."
                "For absolute salinity, use 'g/kg' (or 'g kg-1')."
            )
        ))
        return problems
    
    if units.strip().lower() in ["ntu", "fnu", "ftu"]:
        problems.append(Problem(
            scope=VARIABLE,
            var_name=name,
            field="units",
            severity=WARNING,
            message=(
                f"'{units}' is not a recognized CF/UDUNITS unit (turbidity units like NTU/FNU/FTU "
                "depend on optical measurement method/calibration rather than UDUNITS base units). "
                "Consider using dimensionless '1' (or '1e-3') for CF/UDUNITS compatibility and "
                "documenting the measurement method/scale in comments or instrument attributes."
            )
        ))
        return problems
    
    try:
        file_u = Unit(units)
    except ValueError:
        problems.append(Problem(
            scope=VARIABLE,
            var_name=name,
            field="units",
            severity=WARNING, 
            message=f"'{units}' is not a recognized UDUNITS-2 format."
        ))
        return problems
        
    if standard_name and cf_names and standard_name in cf_names:
        canonical = cf_names[standard_name]
        try:
            can_u = Unit(canonical)
            
            if not file_u.is_convertible(can_u):
                problems.append(Problem(
                    scope=VARIABLE,
                    var_name=name,
                    field="units",
                    severity=WARNING,
                    message=f"Units '{units}' are not compatible with standard_name '{standard_name}'. Expected a unit convertible to '{canonical}'."
                ))
        except ValueError:
            pass

    return problems
        
def _ancillary_reference_problems(variables: list[dict]) -> list[Problem]:
    variable_names = {
        var.get("name")
        for var in variables
        if isinstance(var.get("name"), str)
    }
    problems = []

    for var in variables:
        extra_attrs = var.get("extra_attrs")
        if not isinstance(extra_attrs, dict):
            continue

        for field in ("ancillary_variable", "ancillary_variables"):
            value = extra_attrs.get(field)
            if value is None:
                continue
            if hasattr(value, "tolist"):
                value = value.tolist()
            values = value if isinstance(value, (list, tuple)) else [value]
            references = []
            for item in values:
                if isinstance(item, bytes):
                    item = item.decode()
                references.extend(str(item).replace(",", " ").split())

            missing = list(dict.fromkeys(
                name for name in references if name not in variable_names
            ))
            if missing:
                problems.append(Problem(
                    scope=VARIABLE,
                    var_name=var.get("name") or "(unnamed)",
                    field=field,
                    message=(
                        f"Referenced variable(s) not found: {', '.join(missing)}."
                    ),
                ))

    return problems

def _get_ancillary_list(var: dict) -> list[str]:
    raw = (
        var.get("ancillary_variables")
        or (var.get("extra_attrs") or {}).get("ancillary_variables")
        or (var.get("attributes") or {}).get("ancillary_variables")
        or ""
    )
    if isinstance(raw, list):
        return [str(x).strip() for x in raw if str(x).strip()]
    return str(raw).strip().split()


def _missing_ancillary_reference_problems(variables: list[dict]) -> list[Problem]:
    """
    Bidirectional ancillary_variables check: if a variable's name matches a parent
    parameter (e.g. PARAM_QC, PARAM_DM, PARAMraw) or is POSITION_QC, warn when
    the parent variable does not list it in `ancillary_variables`.
    """
    var_by_name = {v["name"]: v for v in variables if v.get("name")}

    # Exclude CF bounds variables (e.g. TIME_BOUNDS) from being treated as ancillary_variables
    bounds_vars = {
        str(
            v.get("bounds")
            or (v.get("extra_attrs") or {}).get("bounds")
            or (v.get("attributes") or {}).get("bounds")
            or ""
        ).strip()
        for v in variables
    } - {""}

    # Map X/Y coordinate variables by axis so POSITION_QC isn't tied to hardcoded names
    xy_parents = [
        v["name"] for v in variables
        if v.get("name") and str(
            v.get("axis")
            or (v.get("extra_attrs") or {}).get("axis")
            or (v.get("attributes") or {}).get("axis")
            or ""
        ).strip().upper() in {"X", "Y"}
    ]

    # Longest parent names first so the most specific parent always matches
    parent_names = sorted(
        (
            v["name"] for v in variables
            if v.get("name") and v.get("var_type") in {"data", "coordinate"}
        ),
        key=len,
        reverse=True,
    )
    parent_patterns = [
        (p, re.compile(rf"^{re.escape(p)}(?:_[A-Za-z0-9_]+|[a-z][a-z0-9_]*)$"))
        for p in parent_names
    ]

    missing_by_parent: dict[str, list[str]] = {}

    for var in variables:
        anc_name = var.get("name")
        if not anc_name or anc_name in bounds_vars:
            continue

        matched_parents: list[str] = []
        if re.match(r"^POSITION(?:_[A-Za-z0-9_]+|[a-z][a-z0-9_]*)$", anc_name):
            matched_parents = xy_parents
        else:
            for parent_name, pattern in parent_patterns:
                if anc_name != parent_name and pattern.match(anc_name):
                    matched_parents = [parent_name]
                    break

        for parent_name in matched_parents:
            listed = set(_get_ancillary_list(var_by_name[parent_name]))
            if anc_name not in listed:
                missing_by_parent.setdefault(parent_name, []).append(anc_name)

    problems: list[Problem] = []
    for parent_name, missing in missing_by_parent.items():
        existing = _get_ancillary_list(var_by_name[parent_name])
        suggested = " ".join(existing + missing)
        missing_str = ", ".join(missing)
        problems.append(Problem(
            scope=VARIABLE,
            var_name=parent_name,
            field="ancillary_variables",
            severity=WARNING,
            message=(
                f"Ancillary variable(s) {missing_str} exist in the file but are not listed "
                f"in '{parent_name}:ancillary_variables'."
            ),
            valid_options=[suggested],
        ))

    return problems

def _qc_coverage_problems(variables: list[dict]) -> list[Problem]:
    """
    OceanSITES §2.5: warn if a data variable has neither <PARAM>:QC_indicator
    nor a QC variable (unlinked <PARAM>_QC is already handled by
    _missing_ancillary_reference_problems).
    """
    vars_by_cf = {
        v["name"].strip().casefold(): v
        for v in (variables or [])
        if isinstance(v, dict) and isinstance(v.get("name"), str) and v["name"].strip()
    }
    if not vars_by_cf:
        return []

    # Skip bounds or ancillary/coordinate targets that defaulted to var_type == "data"
    referenced_aux_cf: set[str] = set()
    for v in vars_by_cf.values():
        extra = v.get("extra_attrs") if isinstance(v.get("extra_attrs"), dict) else {}
        for attr in ("bounds", "coordinates"):
            raw = v.get(attr) or extra.get(attr) or ""
            if isinstance(raw, bytes):
                raw = raw.decode(errors="replace")
            for tok in str(raw).replace(",", " ").split():
                referenced_aux_cf.add(tok.casefold())
        for tok in _get_ancillary_list(v):
            referenced_aux_cf.add(tok.casefold())

    problems: list[Problem] = []
    for name_cf, var in vars_by_cf.items():
        if var.get("var_type") != "data" or name_cf in referenced_aux_cf:
            continue

        name = var["name"].strip()

        # 1. Covered by <PARAM>:QC_indicator
        extra = var.get("extra_attrs") if isinstance(var.get("extra_attrs"), dict) else {}
        has_qc_indicator = any(
            _resolve_canonical_attr(k, VARIABLE) == "QC_indicator"
            and (
                k != "QC_indicator"
                or _blank_to_none(
                    val.decode(errors="replace") if isinstance(val, bytes) else val
                ) is not None
            )
            for k, val in extra.items()
        )
        if has_qc_indicator:
            continue

        # 2. <PARAM>_QC exists in the file (_missing_ancillary_reference_problems handles linking)
        if f"{name_cf}_qc" in vars_by_cf:
            continue

        # 3. Covered by another linked QC variable in ancillary_variables (e.g. shared QC)
        if any(
            (target := vars_by_cf.get(tok.casefold())) is not None
            and (target.get("var_type") == "qc" or tok.upper().endswith("_QC"))
            for tok in _get_ancillary_list(var)
        ):
            continue

        problems.append(Problem(
            scope=VARIABLE,
            var_name=name,
            field="ancillary_variables",
            severity=WARNING,
            message=(
                f"'{name}' has neither '{name}:QC_indicator' nor a '{name}_QC' variable, "
                f"so it should define '{name}:QC_indicator' or provide a '{name}_QC' variable "
                "linked in ancillary_variables (OceanSITES §2.5)."
            ),
            invalid_value=None,
        ))

    return problems

# --------------------------------------------------------------
# Read helpers for the UI layer
# --------------------------------------------------------------
def blocks_submission(problems: list) -> bool:
    return any(p["severity"] == ERROR for p in problems or [])

def count_problems(problems: list) -> dict:
    problems = problems or []
    return {
        "errors": sum(1 for p in problems if p['severity'] == ERROR),
        "warnings": sum(1 for p in problems if p['severity'] == WARNING)
    }

def global_problems_by_field(problems: list) -> dict:
    """Top-level global fields only (excludes extra_global_attrs rows)."""
    out = {}
    for p in problems or []:
        if p["scope"] != GLOBAL or p.get("field_part") is not None:
            continue
        for target in (p["field"], *(p.get("also_fields") or ())):
            existing = out.get(target)
            if existing is None or (existing["severity"] != ERROR and p["severity"] == ERROR):
                out[target] = p
    return out


def global_extra_problems_by_field(problems: list) -> dict:
    """
    {attr_name: {'key': problem, 'value': problem}} for extra_global_attrs rows.
    Keeps `also_fields` on the same `field_part` ('key' -> 'key', 'value' -> 'value').
    """
    out: dict = {}
    for p in problems or []:
        if p["scope"] != GLOBAL or p.get("field_part") is None:
            continue
        part = p["field_part"]
        for target in (p["field"], *(p.get("also_fields") or ())):
            slot = out.setdefault(target, {})
            existing = slot.get(part)
            if existing is None or (existing["severity"] != ERROR and p["severity"] == ERROR):
                slot[part] = p
    return out

def variable_problems_by_name(problems: list) -> dict:
    """{var_name: {field_name: problem}} -- keyed to match nc-vars-store names"""
    out: dict = {}

    def add_problem(fields: dict, field: str, problem: dict) -> None:
        bucket = fields.setdefault(field, [])
        if problem not in bucket:
            bucket.append(problem)
            bucket.sort(key=lambda item: 0 if item["severity"] == ERROR else 1)

    for p in problems or []:
        if p["scope"] != VARIABLE:
            continue
        fields = out.setdefault(p["var_name"], {})
        add_problem(fields, p["field"], p)
        for other in p.get("also_fields") or ():
            add_problem(fields, other, p)
    return out

def error_count_by_variable(problems: list) -> dict:
    """{var_name: n} -- drives the count pill on a collapsed variable card."""
    counts: dict = {}
    for p in problems or []:
        if p["scope"] == VARIABLE and p["severity"] == ERROR:
            counts[p["var_name"]] = counts.get(p["var_name"], 0) + 1

    return counts

def warning_count_by_variable(problems: list) -> dict:
    """{var_name: n} -- drives the warning count pill on a variable card."""
    counts: dict = {}
    for p in problems or []:
        if p["scope"] == VARIABLE and p["severity"] == WARNING:
            counts[p["var_name"]] = counts.get(p["var_name"], 0) + 1

    return counts


    