import re
from typing import Any
import numpy as np
import xarray as xr

from portal_core.utils.netcdf_parser import NetcdfParser
from ocean_sites.models import OCEAN_SITES_GLOBAL_ATTR_FIELDS
from ocean_sites.utils.variable_types import (
    collect_instrument_variable_names,
    infer_special_variable_type,
)


class OceanSitesNetcdfParser(NetcdfParser):
    """OceanSITES v1.4 extensions on top of generic CF NetcdfParser."""

    portal_global_attrs = OCEAN_SITES_GLOBAL_ATTR_FIELDS

    QC = "qc"
    DM = "dm"
    UNCERTAINTY = "uncertainty"
    INSTRUMENT = "instrument"
    FORMAT_VERSION = "format_version"

    ROLE_ATTR_SPECS = {
        **NetcdfParser.ROLE_ATTR_SPECS,
        "qc": ("units", "_FillValue", "flag_values", "flag_meanings"),
        "dm": ("flag_values", "flag_meanings"),
        "uncertainty": ("units", "_FillValue"),
        "instrument": (),
    }

    _SEAVOX_L22_VAR_RE = re.compile(r"(?:^|_)seavox_l22_code$", re.IGNORECASE)

    def normalize_global_attrs(self, global_info: dict[str, Any]) -> dict[str, Any]:
        fv = global_info.get(self.FORMAT_VERSION)
        if isinstance(fv, (int, float, np.number)) and not isinstance(fv, (bool, np.bool_)):
            global_info[self.FORMAT_VERSION] = f"{float(fv):g}"
        elif isinstance(fv, (bytes, np.bytes_)):
            global_info[self.FORMAT_VERSION] = fv.decode("utf-8", errors="replace").strip("\x00 ")
        elif isinstance(fv, str):
            global_info[self.FORMAT_VERSION] = fv.strip("\x00 ")
        return global_info

    def infer_variable_type(self, name: str, var: xr.DataArray) -> str:
        return infer_special_variable_type(name) or self.DATA

    def extract_observed_values(self, name: str, var_type: str, var: xr.DataArray) -> Any:
        if var_type in (self.QC, self.DM):
            return self._extract_unique_flag_values(var)
        if self._SEAVOX_L22_VAR_RE.search(name):
            return self._extract_unique_string_values(var)
        return super().extract_observed_values(name, var_type, var)

    def postprocess_variables(self, variables: list[dict[str, Any]]) -> list[dict[str, Any]]:
        instrument_var_names = collect_instrument_variable_names(variables)
        for var_info in variables:
            if (
                var_info.get(self.NAME) in instrument_var_names
                and var_info.get(self.VAR_TYPE) == self.DATA
            ):
                var_info[self.VAR_TYPE] = self.INSTRUMENT
                extra = var_info.setdefault(self.EXTRA_ATTRS, {})
                if "long_name" in extra and "long_name" not in var_info:
                    var_info["long_name"] = extra.pop("long_name")
                for key, attr_name in (
                    (self.UNITS, "units"),
                    (self.FILL_VALUE, "_FillValue"),
                    (self.COORDINATES, "coordinates"),
                ):
                    val = var_info.pop(key, None)
                    if val is not None and attr_name not in extra:
                        extra[attr_name] = val
        return variables