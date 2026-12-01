from typing import Optional
import numpy as np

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