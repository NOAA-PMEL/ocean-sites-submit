import math
import xarray as xr
import re
from typing import Any
import numpy as np
import netCDF4 as nc
from portal_core.utils import app_logger as log
from ocean_sites.utils.variable_types import infer_special_variable_type, collect_instrument_variable_names

_FILL_VALUE_ALIAS_RE = re.compile(r"^_*fill_?value_*$", re.IGNORECASE)
def _pop_fill_value_alias(attribute_dict: dict) -> Any:
    """Pop canonical '_FillValue' or any underscore/casing variant (e.g. '_FillValue_')."""
    if "_FillValue" in attribute_dict:
        return attribute_dict.pop("_FillValue")
    for key in list(attribute_dict.keys()):
        if isinstance(key, str) and _FILL_VALUE_ALIAS_RE.match(key.strip()):
            return attribute_dict.pop(key)
    return None


def _normalize_nc_var_attr(value: Any) -> Any:
    """Preserve floating-point NaN variable attributes as CDL strings ('NaNf' / 'NaN')."""
    if isinstance(value, np.ndarray):
        if value.ndim <= 1 and value.size == 1 and np.issubdtype(value.dtype, np.floating):
            scalar = value.reshape(())[()]
            if np.isnan(scalar):
                return "NaNf" if isinstance(scalar, (np.float16, np.float32)) else "NaN"
        if np.issubdtype(value.dtype, np.floating) and np.isnan(value).any():
            is_f32 = value.dtype in (np.dtype("float16"), np.dtype("float32"))
            nan_token = "NaNf" if is_f32 else "NaN"
            return [
                nan_token if (isinstance(x, (float, np.floating)) and np.isnan(x)) else x
                for x in value.tolist()
            ]
        return value
    if isinstance(value, np.floating) and np.isnan(value):
        return "NaNf" if isinstance(value, (np.float16, np.float32)) else "NaN"
    if isinstance(value, float) and math.isnan(value):
        return "NaN"
    return value


class OceanSitesNetcdfParser:

    # SQL Alchemy NetcdfGlobalAttributes fields
    SITE_CODE = "site_code"
    PLATFORM_CODE = "platform_code"
    DATA_MODE = "data_mode"
    DATA_TYPE = "data_type"
    FORMAT_VERSION = "format_version"
    UPDATE_INTERVAL = "update_interval"
    DATE_CREATED = "date_created"
    GEOSPATIAL_LAT_MIN = "geospatial_lat_min"
    GEOSPATIAL_LAT_MAX = "geospatial_lat_max"
    GEOSPATIAL_LON_MIN = "geospatial_lon_min"
    GEOSPATIAL_LON_MAX = "geospatial_lon_max"
    GEOSPATIAL_VERTICAL_MIN = "geospatial_vertical_min"
    GEOSPATIAL_VERTICAL_MAX = "geospatial_vertical_max"
    TIME_COVERAGE_START = "time_coverage_start"
    TIME_COVERAGE_END = "time_coverage_end"
    EXTRA_GLOBAL_ATTRS = "extra_global_attrs"

    # SQL Alchemy NetcdfDimension fields
    SIZE = "size"
    UNLIMITED = "unlimited"
    OBSERVED_VALUES = "observed_values"

    # VAR_TYPE enums for variables
    COORDINATE = "coordinate"
    DATA = "data"
    QC = "qc"
    DM = "dm"
    UNCERTAINTY = "uncertainty"
    INSTRUMENT = "instrument"
    
    # SQL Alchemy NetcdfVariable fields
    NAME = "name" # also for dimension table
    VAR_TYPE = "var_type"
    DTYPE = "dtype"
    DIMENSIONS = "dimensions"
    STANDARD_NAME = "standard_name"
    UNITS = "units"
    FILL_VALUE = "_FillValue" # required for data variables
    COORDINATES = "coordinates" # required for data variables
    AXIS = "axis" # required for coordinate variables
    FLAG_VALUES = "flag_values" # required for qc variables 
    FLAG_MEANINGS = "flag_meanings" # required for qc variables
    EXTRA_ATTRS = "extra_attrs"
    
    def __init__(self, netcdf_path: str):

        self.netcdf_path = netcdf_path
        self.ds = self.read_netcdf()
        self.metadata_dict = self.create_metadata_dict()

    def create_metadata_dict(self):
        """
        Creates a dictionary of the parsed netCDF metadata. To be
        used in the UI. Looks like:
            {
            "global_attributes": {
                                    "platfrom_code":
                                    "site_code:, 
                                    other required attributes...
                                    "extra_global_attrs": {
                                                            some_global_attr: 1,
                                                            some_global_attr: 2,
                                                            }
                                    },
            "dimensions": [
                                {
                                    "name:,
                                    "size",
                                    "unlimited"
                                },
            },
            "variables": [
                            {
                                "name":
                                other_required_attributes...
                                other required attributes...
                                "extra_attrs": {
                                                        some_var_attr: 1,
                                                        some_var_attr: 2,
                                                        }
                            } 
                            ]
        """
        return {
            "global_attributes": self.read_global_attrs(),
            "dimensions": self.read_dimensions(),
            "variables": self.read_variables()
        }

    def read_netcdf(self):

        try:
            ds = xr.open_dataset(self.netcdf_path, decode_times=False, decode_cf=False)
            log.info("NetCDF loaded successfully!")
            return ds
        except FileNotFoundError:
            log.error(f"Error: The file at '{self.netcdf_path}' could not be found. Check the path.")
        except Exception as e:
            # This catches other issues like corruption, missing engine dependencies, etc.
            log.error(f"An error occurred while trying to open the file: {e}")

    def read_global_attrs(self):
        """
        Reads the global attributes and puts in a dictionary that matches the
        SQL Alchemy fields.
        """
        required_global_attrs = [
                            self.SITE_CODE,
                            self.PLATFORM_CODE,
                            self.DATA_MODE,
                            self.DATA_TYPE,
                            self.FORMAT_VERSION,
                            self.UPDATE_INTERVAL,
                            self.DATE_CREATED,
                            self.GEOSPATIAL_LAT_MIN,
                            self.GEOSPATIAL_LAT_MAX,
                            self.GEOSPATIAL_LON_MIN,
                            self.GEOSPATIAL_LON_MAX,
                            self.GEOSPATIAL_VERTICAL_MIN,
                            self.GEOSPATIAL_VERTICAL_MAX,
                            self.TIME_COVERAGE_START,
                            self.TIME_COVERAGE_END,
                        ]
        global_attrs = self.ds.attrs

        # Add required global attributes that exist to the global_info dict
        global_info = {}
            
        try:
            for required_attr in required_global_attrs:
                if required_attr in global_attrs:
                    global_info[required_attr] = global_attrs.get(required_attr)
                    global_attrs.pop(required_attr)

            #special handling for format version if not a string
            fv = global_info.get(self.FORMAT_VERSION)
            if isinstance(fv, (int, float, np.number)) and not isinstance(fv, (bool, np.bool_)):
                global_info[self.FORMAT_VERSION] = f"{float(fv):g}"
            elif isinstance(fv, (bytes, np.bytes_)):
                global_info[self.FORMAT_VERSION] = fv.decode("utf-8", errors="replace").strip("\x00 ")
            elif isinstance(fv, str):
                global_info[self.FORMAT_VERSION] = fv.strip("\x00 ")

            # Add additional/optional attributes
            global_info[self.EXTRA_GLOBAL_ATTRS] = global_attrs
            return global_info
  
        except Exception as e:
            log.error(f"An unexpected error occurred while reading netcdf global attributes: {e}")

    def read_dimensions(self):
        """
        Need to use the netCD4 library to extract dimension info for 
        unlimited since I can't do this using xarray.
        """
        try:
            with nc.Dataset(self.netcdf_path) as src:
                dims_list = [
                    {
                        self.NAME: name,
                        self.SIZE: len(dim),
                        self.UNLIMITED: dim.isunlimited()
                    }
                    for name, dim in src.dimensions.items()
                ]
            return dims_list
        except Exception as e:
            log.error(f"An unexpected error occurred while reading netcdf dimensions: {e}")
        
    @staticmethod
    def _extract_coordinate_bounds(var: xr.DataArray) -> dict | None:
        """Return {'min': float, 'max': float} for a numeric coordinate variable, masking fill values."""
        if var.size == 0 or var.size > 1_000_000:
            return None
        if not np.issubdtype(var.dtype, np.number) or np.issubdtype(var.dtype, np.bool_):
            return None
        try:
            arr = np.asarray(var.values, dtype=np.float64)
        except (TypeError, ValueError):
            return None

        mask = np.isfinite(arr)
        for fill_key in ("_FillValue", "missing_value"):
            if fill_key in var.attrs:
                try:
                    fv = float(var.attrs[fill_key])
                    if np.isfinite(fv):
                        mask &= ~np.isclose(arr, fv, rtol=1e-6, atol=1e-6)
                except (TypeError, ValueError):
                    pass

        valid = arr[mask]
        if valid.size == 0:
            return None
        return {"min": float(np.min(valid)), "max": float(np.max(valid))}

    def read_variables(self):
        variables = []

        # Process coordinate variables first:
        try:
            for name, var in self.ds.coords.items():
                raw_attrs = {k: _normalize_nc_var_attr(v) for k, v in var.attrs.items()}
                attribute_dict, required_fields = self.peel_out_required_var_attrs(raw_attrs, var_type="coordinate")
                var_info = {
                    self.NAME: name,
                    self.VAR_TYPE: self.COORDINATE,
                    self.DTYPE: str(var.dtype),
                    self.DIMENSIONS: list(var.dims),
                    self.EXTRA_ATTRS: attribute_dict,
                    } | required_fields # merge with required fields
                bounds = self._extract_coordinate_bounds(var)
                if bounds is not None:
                    var_info[self.OBSERVED_VALUES] = bounds
                variables.append(var_info)
        except Exception as e:
            log.error(f"An unexpected error occurred while reading netcdf coordinate variables: {e}")


        # Process data and OceanSITES ancillary variables next
        try:
            for name, var in self.ds.data_vars.items():
                var_type = infer_special_variable_type(name) or self.DATA
                raw_attrs = {k: _normalize_nc_var_attr(v) for k, v in var.attrs.items()}
                attribute_dict, required_fields = self.peel_out_required_var_attrs(
                    raw_attrs, var_type=var_type
                )
                var_info = {
                    self.NAME: name,
                    self.VAR_TYPE: var_type,
                    self.DTYPE: str(var.dtype),
                    self.DIMENSIONS: list(var.dims),
                    self.EXTRA_ATTRS: attribute_dict,
                } | required_fields

                if (
                    var_type in (self.QC, self.DM)
                    or "flag_values" in var.attrs
                    or "flag_meanings" in var.attrs
                ):
                    var_info[self.OBSERVED_VALUES] = self._extract_unique_flag_values(var)
                elif self._SEAVOX_L22_VAR_RE.search(name):
                    var_info[self.OBSERVED_VALUES] = self._extract_unique_string_values(var)

                variables.append(var_info)
        except Exception as e:
            log.error(f"An unexpected error occurred while reading netcdf data/qc variables: {e}")

        instrument_var_names = collect_instrument_variable_names(variables)
        for var_info in variables:
            if var_info.get(self.NAME) in instrument_var_names and var_info.get(self.VAR_TYPE) == self.DATA:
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

    def peel_out_required_var_attrs(self, attribute_dict: dict, var_type: str) -> tuple[dict, dict]:
        """
        Peels out any required variable attributes based on the variabe type. Returns two
        dictionaries - the updated attribue_dict with the required fields removed, and a 
        dictionary of the required fields.
            
            attributed_dict:    The dictionary for the attribute key value pairs
                                for the specified variable
            var_type:           The variable type. Either: data, coordinate, or qc
        """
        required_dict = {}

        if var_type == "data":
            # skip coordinates because this info is not in the attribute dict
            if "standard_name" in attribute_dict.keys():
                required_dict[self.STANDARD_NAME] = attribute_dict.get("standard_name")
                attribute_dict.pop("standard_name")
            if "units" in attribute_dict.keys():
                required_dict[self.UNITS] = attribute_dict.get("units")
                attribute_dict.pop("units")
            fill_val = _pop_fill_value_alias(attribute_dict)
            if fill_val is not None:
                required_dict[self.FILL_VALUE] = fill_val
            if "coordinates" in attribute_dict.keys():
                required_dict[self.COORDINATES] = attribute_dict.get("coordinates")
                attribute_dict.pop("coordinates")
        elif var_type == "coordinate":
            if "standard_name" in attribute_dict.keys():
                required_dict[self.STANDARD_NAME] = attribute_dict.get("standard_name")
                attribute_dict.pop("standard_name")
            if "units" in attribute_dict.keys():
                required_dict[self.UNITS] = attribute_dict.get("units")
                attribute_dict.pop("units")
            if "axis" in attribute_dict.keys():
                required_dict[self.AXIS] = attribute_dict.get("axis")
                attribute_dict.pop("axis")
        elif var_type == "qc":
            if "units" in attribute_dict.keys():
                required_dict[self.UNITS] = attribute_dict.get("units")
                attribute_dict.pop("units")
            fill_val = _pop_fill_value_alias(attribute_dict)
            if fill_val is not None:
                required_dict[self.FILL_VALUE] = fill_val
            if "flag_values" in attribute_dict.keys():
                required_dict[self.FLAG_VALUES] = self._format_flag_values(
                    attribute_dict.get("flag_values")
                )
                attribute_dict.pop("flag_values")
            if "flag_meanings" in attribute_dict.keys():
                required_dict[self.FLAG_MEANINGS] = attribute_dict.get("flag_meanings")
                attribute_dict.pop("flag_meanings")
        elif var_type == "dm":
            if "flag_values" in attribute_dict:
                required_dict[self.FLAG_VALUES] = self._format_flag_values(
                    attribute_dict.pop("flag_values")
                )
            if "flag_meanings" in attribute_dict:
                required_dict[self.FLAG_MEANINGS] = attribute_dict.pop("flag_meanings")
        elif var_type == "uncertainty":
            if "units" in attribute_dict:
                required_dict[self.UNITS] = attribute_dict.pop("units")
            fill_val = _pop_fill_value_alias(attribute_dict)
            if fill_val is not None:
                required_dict[self.FILL_VALUE] = fill_val
        elif var_type == "instrument":
            pass


        return attribute_dict, required_dict

    @staticmethod
    def _format_flag_values(value) -> str:
        if hasattr(value, "tolist"):
            value = value.tolist()
        if isinstance(value, (list, tuple)):
            values = value
        else:
            values = [value]
        return ", ".join(
            item.decode() if isinstance(item, bytes) else str(item)
            for item in values
        )

    _FILL_ATTR_RE = re.compile(r"^_*fill_?value_*$|^_*missing_?value_*$", re.IGNORECASE)
    _SEAVOX_L22_VAR_RE = re.compile(r"(?:^|_)seavox_l22_code$", re.IGNORECASE)

    @classmethod
    def _extract_unique_flag_values(cls, var) -> list:
        """Return sorted unique non-fill values from an xarray DataArray (decode_cf=False)."""
        data = np.asarray(var.values).ravel()

        # Collect all fill / missing values using flexible key matching
        for key, raw_fill in var.attrs.items():
            if not cls._FILL_ATTR_RE.match(str(key)) or raw_fill is None or not data.size:
                continue
            fill_vals = (
                raw_fill.tolist() if hasattr(raw_fill, "tolist") else raw_fill
            )
            if not isinstance(fill_vals, (list, tuple)):
                fill_vals = [fill_vals]
            for fv in fill_vals:
                if np.issubdtype(data.dtype, np.floating) and isinstance(fv, (float, np.floating)) and np.isnan(fv):
                    data = data[~np.isnan(data)]
                else:
                    data = data[data != fv]

        if np.issubdtype(data.dtype, np.floating) and data.size:
            data = data[~np.isnan(data)]

        if data.size == 0:
            return []

        result = []
        for val in np.unique(data):
            if isinstance(val, (bytes, np.bytes_)):
                decoded = val.decode("utf-8", errors="replace").strip("\x00 ")
                if decoded:
                    result.append(decoded)
            elif isinstance(val, np.integer):
                result.append(int(val))
            elif isinstance(val, np.floating):
                result.append(int(val) if val.is_integer() else float(val))
            else:
                result.append(str(val))
        return result

    @classmethod
    def _extract_unique_string_values(cls, var) -> list[str]:
        """Return unique non-empty, non-fill strings from a char ('S1') or string xarray DataArray."""
        raw = np.asarray(var.values)
        if raw.size == 0:
            return []

        # Classic NetCDF char arrays (e.g. shape (n_inst, strlen) or (strlen,), dtype='|S1')
        if raw.dtype.kind == "S" and raw.dtype.itemsize == 1 and raw.ndim >= 1:
            raw = nc.chartostring(raw)

        fill_strings = set()
        for key, raw_fill in var.attrs.items():
            if cls._FILL_ATTR_RE.match(str(key)) and raw_fill is not None:
                fv = (
                    raw_fill.decode("utf-8", errors="replace")
                    if isinstance(raw_fill, (bytes, np.bytes_))
                    else str(raw_fill)
                )
                fill_strings.add(fv.replace("\x00", "").strip())

        seen = set()
        values = []
        for item in np.atleast_1d(raw).ravel().tolist():
            if isinstance(item, (bytes, np.bytes_)):
                item = item.decode("utf-8", errors="replace")
            if not isinstance(item, str):
                continue
            cleaned = item.replace("\x00", "").strip()
            if cleaned and cleaned not in fill_strings and cleaned not in seen:
                seen.add(cleaned)
                values.append(cleaned)
        return values