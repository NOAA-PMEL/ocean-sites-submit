from __future__ import annotations

import copy
from dataclasses import dataclass, field
from pathlib import Path
import re
import shutil
from typing import Any

import netCDF4 as nc
import numpy as np


@dataclass
class ExportResult:
    source_path: Path
    output_path: Path
    patched_global_attrs: list[str] = field(default_factory=list)
    patched_variables: list[str] = field(default_factory=list)
    removed_global_attrs: list[str] = field(default_factory=list)
    removed_var_attrs: dict[str, list[str]] = field(default_factory=dict)


class NetcdfMetadataPatcher:
    """
    Copies an existing NetCDF file and patches global and variable attributes
    in place while preserving variable arrays, dimensions, and encodings.
    """

    STRUCTURAL_VAR_KEYS = {
        "name",
        "var_type",
        "dtype",
        "dimensions",
        "observed_values",
        "extra_attrs",
    }
    NON_GLOBAL_ATTR_KEYS = {"extra_global_attrs", "og_netcdf_metadata"}
    IMMUTABLE_VAR_ATTRS = {"_FillValue", "_fillvalue", "fill_value", "FillValue"}
    SCALAR_NUMERIC_ATTRS = {"valid_min", "valid_max"}
    _MISSING_VALUE_RE = re.compile(r"^_?missing_?value$", re.IGNORECASE)

    def patch(
        self,
        source_path: str | Path,
        metadata_dict: dict[str, Any],
        output_path: str | Path,
        original_metadata_dict: dict[str, Any] | None = None,
    ) -> ExportResult:
        src = Path(source_path)
        dst = Path(output_path)

        if not src.is_file():
            raise FileNotFoundError(f"Source NetCDF file not found: {src}")
        if src.resolve() == dst.resolve():
            raise ValueError(
                f"Refusing to overwrite source NetCDF file in place: {src}"
            )

        meta = copy.deepcopy(metadata_dict or {})
        orig_meta = (
            copy.deepcopy(original_metadata_dict)
            if original_metadata_dict is not None
            else None
        )

        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src, dst)

        result = ExportResult(source_path=src, output_path=dst)

        try:
            with nc.Dataset(dst, mode="r+") as ds:
                self._patch_global_attrs(ds, meta, orig_meta, result)
                self._patch_variable_attrs(ds, meta, orig_meta, result)
                ds.sync()
        except Exception:
            dst.unlink(missing_ok=True)
            raise

        return result

    def _flatten_global_attrs(self, metadata_dict: dict[str, Any]) -> dict[str, Any]:
        global_section = dict(metadata_dict.get("global_attributes") or {})
        extra = dict(global_section.get("extra_global_attrs") or {})
        merged = {**global_section, **extra}
        return {
            k: v
            for k, v in merged.items()
            if k not in self.NON_GLOBAL_ATTR_KEYS and not self._is_empty(v)
        }

    def _flatten_var_attrs(
        self, var_entry: dict[str, Any], nc_dtype: np.dtype
    ) -> dict[str, Any]:
        extra = dict(var_entry.get("extra_attrs") or {})
        merged = {**var_entry, **extra}
        var_name = str(var_entry.get("name", "<unknown>"))

        attrs: dict[str, Any] = {}
        for k, v in merged.items():
            if k in self.STRUCTURAL_VAR_KEYS or k in self.IMMUTABLE_VAR_ATTRS:
                continue
            if self._is_empty(v):
                continue
            attrs[k] = self._cast_var_attr(k, v, nc_dtype, var_name)
        return attrs

    def _patch_global_attrs(
        self,
        ds: nc.Dataset,
        meta: dict[str, Any],
        orig_meta: dict[str, Any] | None,
        result: ExportResult,
    ) -> None:
        target_attrs = self._flatten_global_attrs(meta)
        orig_attrs = (
            self._flatten_global_attrs(orig_meta) if orig_meta is not None else {}
        )

        if orig_meta is not None:
            for attr_name in list(ds.ncattrs()):
                if attr_name in orig_attrs and attr_name not in target_attrs:
                    delattr(ds, attr_name)
                    result.removed_global_attrs.append(attr_name)

        for key, val in target_attrs.items():
            ds.setncattr(key, self._normalize_attr_value(val, key=key, var_name="<global>"))
            result.patched_global_attrs.append(key)

    def _patch_variable_attrs(
        self,
        ds: nc.Dataset,
        meta: dict[str, Any],
        orig_meta: dict[str, Any] | None,
        result: ExportResult,
    ) -> None:
        orig_vars_by_name = {
            v["name"]: v
            for v in (orig_meta.get("variables") or [])
            if isinstance(v, dict) and v.get("name")
        } if orig_meta is not None else {}

        for var_entry in meta.get("variables") or []:
            var_name = var_entry.get("name")
            if not var_name or var_name not in ds.variables:
                continue

            nc_var = ds.variables[var_name]
            nc_dtype = np.dtype(nc_var.dtype)
            target_attrs = self._flatten_var_attrs(var_entry, nc_dtype)

            orig_entry = orig_vars_by_name.get(var_name)
            if orig_entry is not None:
                orig_attrs = self._flatten_var_attrs(orig_entry, nc_dtype)
                removed_for_var: list[str] = []
                for attr_name in list(nc_var.ncattrs()):
                    if attr_name in self.IMMUTABLE_VAR_ATTRS:
                        continue
                    if attr_name in orig_attrs and attr_name not in target_attrs:
                        delattr(nc_var, attr_name)
                        removed_for_var.append(attr_name)
                if removed_for_var:
                    result.removed_var_attrs[var_name] = removed_for_var

            for key, val in target_attrs.items():
                nc_var.setncattr(
                    key, self._normalize_attr_value(val, key=key, var_name=var_name)
                )

            result.patched_variables.append(var_name)

    def _cast_var_attr(
        self, key: str, value: Any, nc_dtype: np.dtype, var_name: str
    ) -> Any:
        is_numeric = np.issubdtype(nc_dtype, np.integer) or np.issubdtype(
            nc_dtype, np.floating
        )
        if not is_numeric:
            return value

        if key in self.SCALAR_NUMERIC_ATTRS or self._MISSING_VALUE_RE.match(key):
            out_key = "missing_value" if self._MISSING_VALUE_RE.match(key) else key
            try:
                num = float(value) if isinstance(value, str) else value
                return (out_key, nc_dtype.type(num))
            except (TypeError, ValueError) as exc:
                raise ValueError(
                    f"Attribute {key!r} ({value!r}) for variable {var_name!r} "
                    f"is incompatible with dtype {nc_dtype}"
                ) from exc

        if key == "flag_values":
            try:
                if isinstance(value, str):
                    parts = [p for p in value.replace(",", " ").split() if p]
                    arr = np.array([float(p) for p in parts], dtype=nc_dtype)
                else:
                    arr = np.asarray(value, dtype=nc_dtype)
                return (key, arr)
            except (TypeError, ValueError) as exc:
                raise ValueError(
                    f"Attribute 'flag_values' ({value!r}) for variable {var_name!r} "
                    f"is incompatible with dtype {nc_dtype}"
                ) from exc

        return value

    def _normalize_attr_value(self, value: Any, key: str, var_name: str) -> Any:
        if isinstance(value, tuple) and len(value) == 2 and isinstance(value[0], str):
            _, value = value
        if isinstance(value, np.generic):
            return value.item()
        if isinstance(value, np.ndarray):
            return value.item() if value.ndim == 0 else value
        if isinstance(value, (list, tuple)):
            if not value:
                return ""
            if all(isinstance(x, str) for x in value):
                return ", ".join(x.strip() for x in value if x.strip())
            return np.asarray(value)
        if isinstance(value, (str, int, float, bool)):
            return value
        raise TypeError(
            f"Unsupported NetCDF attribute type {type(value).__name__} for "
            f"{key!r} on {var_name!r}"
        )

    @staticmethod
    def _is_empty(value: Any) -> bool:
        if value is None:
            return True
        if isinstance(value, str) and not value.strip():
            return True
        if isinstance(value, (dict, list, tuple)) and len(value) == 0:
            return True
        return False
