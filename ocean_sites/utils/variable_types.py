from typing import Optional
import numpy as np

OCEAN_SITES_EXTRA_VARIABLE_ROLES: dict[str, dict] = {
    "qc": {
        "label": "QC",
        "color": "#f7b44f",
        "fields": [
            {"field": "long_name", "label": "Long name", "placeholder": "Descriptive name"},
            {
                "field": "flag_values",
                "label": "Flag values",
                "placeholder": "e.g. 0b, 1b, 2b, 3b, 4b, 7b, 8b, 9b",
                "monospace": True,
                "span": 3,
            },
            {
                "field": "flag_meanings",
                "label": "Flag meanings",
                "placeholder": "e.g. unknown good_data probably_good_data potentially_correctable_bad_data bad_data nominal_value interpolated_value missing_value",
                "monospace": True,
                "span": 3,
            },
        ],
        "persisted_fields": ("long_name", "_FillValue", "flag_values", "flag_meanings"),
    },
    "dm": {
        "label": "DM",
        "color": "#63a6ff",
        "fields": [
            {"field": "long_name", "label": "Long name", "placeholder": "Descriptive name"},
            {
                "field": "flag_values",
                "label": "Flag values",
                "placeholder": "R, P, D",
                "monospace": True,
                "span": 3,
            },
            {
                "field": "flag_meanings",
                "label": "Flag meanings",
                "placeholder": "real-time provisional delayed-mode",
                "monospace": True,
                "span": 3,
            },
        ],
        "persisted_fields": ("long_name", "flag_values", "flag_meanings"),
    },
    "uncertainty": {
        "label": "Uncertainty",
        "color": "#f472b6",
        "fields": [
            {"field": "long_name", "label": "Long name", "placeholder": "Descriptive name"},
            {"field": "units", "label": "Units", "placeholder": "Must match the paired data variable"},
            {"field": "_FillValue", "label": "Fill value", "placeholder": "NetCDF Float fill value", "monospace": True},
        ],
        "persisted_fields": ("long_name", "units", "_FillValue"),
    },
    "instrument": {
        "label": "Instrument",
        "color": "#cbd5e1",
        "fields": [
            {"field": "long_name", "label": "Long name", "placeholder": "Descriptive name", "span": 3},
        ],
        "persisted_fields": ("long_name",),
    },
}

VAR_TYPE_COLORS: dict[str, str] = {
    "data": "#b968e0",        # Purple (Data)
    "coordinate": "#38d9a9",  # Teal (Coord)
    **{role: cfg["color"] for role, cfg in OCEAN_SITES_EXTRA_VARIABLE_ROLES.items()},
}

def _split_attr_refs(raw_val) -> list[str]:
    if raw_val is None:
        return []
    if hasattr(raw_val, "tolist"):
        raw_val = raw_val.tolist()
    if isinstance(raw_val, (bytes, np.bytes_)):
        raw_val = raw_val.decode("utf-8", errors="replace")
    items = raw_val if isinstance(raw_val, (list, tuple)) else [raw_val]
    refs: list[str] = []
    for item in items:
        if isinstance(item, (bytes, np.bytes_)):
            item = item.decode("utf-8", errors="replace")
        if isinstance(item, str):
            refs.extend(item.replace(",", " ").split())
    return refs


def collect_instrument_variable_names(variables: list[dict]) -> set[str]:
    """
    Return variable names participating in the OceanSITES §5.3 instrument pattern:
    variables referenced by `<PARAM>:instrument` and variables listed in
    `ancillary_variables` on those umbrella instrument variables.
    """
    vars_by_name = {
        v["name"]: v
        for v in variables
        if isinstance(v, dict) and isinstance(v.get("name"), str) and v["name"].strip()
    }

    umbrellas: set[str] = set()
    for v in variables:
        if not isinstance(v, dict):
            continue
        extra = v.get("extra_attrs")
        attrs = v.get("attributes")
        raw_inst = (
            v.get("instrument")
            or (extra.get("instrument") if isinstance(extra, dict) else None)
            or (attrs.get("instrument") if isinstance(attrs, dict) else None)
        )
        for target in _split_attr_refs(raw_inst):
            if target in vars_by_name:
                umbrellas.add(target)

    instrument_vars: set[str] = set(umbrellas)
    for u_name in umbrellas:
        u_var = vars_by_name[u_name]
        extra = u_var.get("extra_attrs")
        attrs = u_var.get("attributes")
        raw_anc = (
            u_var.get("ancillary_variables")
            or (extra.get("ancillary_variables") if isinstance(extra, dict) else None)
            or (attrs.get("ancillary_variables") if isinstance(attrs, dict) else None)
        )
        for anc_name in _split_attr_refs(raw_anc):
            if anc_name in vars_by_name:
                instrument_vars.add(anc_name)

    return instrument_vars

def infer_special_variable_type(name: str) -> Optional[str]:
    """Return the OceanSITES special type indicated by a variable-name suffix."""
    normalized_name = (name or "").upper()
    for suffix, var_type in (
        ("_QC", "qc"),
        ("_DM", "dm"),
        ("_UNCERTAINTY", "uncertainty"),
    ):
        if normalized_name.endswith(suffix):
            return var_type
    if "QC" in normalized_name:
        return "qc"
    return None

def get_dataset_var_colors(filepath: str) -> dict[str, str]:
    """Return {var_name: hex_color} matching OceanSITES VarType badge colors."""
    if not filepath or not filepath.endswith(".nc"):
        return {}
    try:
        import xarray as xr

        with xr.open_dataset(filepath) as ds:
            var_records = []
            var_types: dict[str, str] = {}

            for name in ds.coords:
                var_types[str(name)] = "coordinate"

            for name, da in ds.data_vars.items():
                name_str = str(name)
                vtype = infer_special_variable_type(name_str) or "data"
                var_types[name_str] = vtype
                var_records.append({
                    "name": name_str,
                    "var_type": vtype,
                    "attributes": dict(da.attrs),
                })

            for inst_name in collect_instrument_variable_names(var_records):
                if var_types.get(inst_name) == "data":
                    var_types[inst_name] = "instrument"

            return {
                name: VAR_TYPE_COLORS[vtype]
                for name, vtype in var_types.items()
                if vtype in VAR_TYPE_COLORS
            }
    except Exception:
        return {}