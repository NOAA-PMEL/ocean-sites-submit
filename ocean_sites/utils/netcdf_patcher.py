from __future__ import annotations

import copy
from dataclasses import dataclass, field
import math
import os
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
    deleted_variables: list[str] = field(default_factory=list)
    patched_fill_values: list[str] = field(default_factory=list)
    rebuilt_container: bool = False


class NetcdfMetadataPatcher:
    """
    Exports an updated NetCDF file with patched global and variable attributes
    while keeping all variable data arrays bit-for-bit untouched.

    Uses a fast copy-and-patch path when variable _FillValue declarations are
    unchanged, and recreates the NetCDF container (copying raw unmasked,
    unscaled data arrays verbatim) only when a variable's _FillValue attribute
    is added, modified, or removed.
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
    SCALAR_NUMERIC_ATTRS = {"valid_min", "valid_max"}
    _FILL_VALUE_RE = re.compile(r"^_?fill_?value_?$", re.IGNORECASE)
    _MISSING_VALUE_RE = re.compile(r"^_?missing_?value_?$", re.IGNORECASE)

    @classmethod
    def _is_fill_value_key(cls, key: str) -> bool:
        return bool(cls._FILL_VALUE_RE.match(key))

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
        tmp_dst = dst.with_name(f".{dst.name}.{os.getpid()}.tmp")
        result = ExportResult(source_path=src, output_path=dst)

        with nc.Dataset(src, mode="r") as src_ds:
            fill_changes = self._plan_fill_value_changes(src_ds, meta, orig_meta)
            deleted_vars = self._plan_deleted_variables(src_ds, meta, orig_meta)

        try:
            if not fill_changes and not deleted_vars:
                shutil.copy2(src, tmp_dst)
                with nc.Dataset(tmp_dst, mode="r+") as ds:
                    self._patch_global_attrs(ds, meta, orig_meta, result)
                    self._patch_variable_attrs(ds, meta, orig_meta, result)
                    ds.sync()
            else:
                result.rebuilt_container = True
                result.patched_fill_values = list(fill_changes.keys())
                result.deleted_variables = sorted(deleted_vars)
                self._copy_with_updated_fill_values(
                    src=src,
                    dst=tmp_dst,
                    meta=meta,
                    orig_meta=orig_meta,
                    fill_changes=fill_changes,
                    deleted_vars=deleted_vars,
                    result=result,
                )
            os.replace(tmp_dst, dst)
        except Exception:
            tmp_dst.unlink(missing_ok=True)
            raise

        return result

    def _plan_deleted_variables(
        self,
        src_ds: nc.Dataset,
        meta: dict[str, Any],
        orig_meta: dict[str, Any] | None,
    ) -> set[str]:
        if "variables" not in meta:
            return set()
        kept_names = {
            v.get("name")
            for v in (meta.get("variables") or [])
            if isinstance(v, dict) and v.get("name")
        }
        return {vname for vname in src_ds.variables if vname not in kept_names}

    def _plan_fill_value_changes(
        self,
        src_ds: nc.Dataset,
        meta: dict[str, Any],
        orig_meta: dict[str, Any] | None,
    ) -> dict[str, tuple[bool, Any]]:
        changes: dict[str, tuple[bool, Any]] = {}

        for var_entry in meta.get("variables") or []:
            if not isinstance(var_entry, dict):
                continue
            var_name = var_entry.get("name")
            if not var_name or var_name not in src_ds.variables:
                continue

            src_var = src_ds.variables[var_name]
            nc_dtype = self._resolve_var_dtype(src_var)

            has_orig = "_FillValue" in src_var.ncattrs()
            orig_fill = src_var.getncattr("_FillValue") if has_orig else None

            raw_target = self._find_raw_fill_value(var_entry)
            if has_orig and raw_target is not None:
                orig_scalar = orig_fill.item() if isinstance(orig_fill, np.generic) else orig_fill
                if str(raw_target).strip() == str(orig_scalar).strip():
                    continue

            has_target, target_fill, explicitly_present = (
                self._extract_target_fill_value(var_entry, nc_dtype, var_name)
            )

            if has_target:
                if not has_orig or not self._fill_values_equal(
                    orig_fill, target_fill, nc_dtype
                ):
                    changes[var_name] = (True, target_fill)
            elif has_orig and (orig_meta is not None or explicitly_present):
                changes[var_name] = (False, None)

        return changes

    def _copy_with_updated_fill_values(
        self,
        src: Path,
        dst: Path,
        meta: dict[str, Any],
        orig_meta: dict[str, Any] | None,
        fill_changes: dict[str, tuple[bool, Any]],
        deleted_vars: set[str] | None = None,
        result: ExportResult | None = None,
    ) -> None:
        with nc.Dataset(src, mode="r") as src_ds, nc.Dataset(
            dst, mode="w", format=src_ds.data_model
        ) as dst_ds:
            for dim_name, dim in src_ds.dimensions.items():
                dst_ds.createDimension(
                    dim_name, None if dim.isunlimited() else len(dim)
                )

            for attr_name in src_ds.ncattrs():
                dst_ds.setncattr(attr_name, src_ds.getncattr(attr_name))

            self._patch_global_attrs(dst_ds, meta, orig_meta, result)

            is_nc4 = dst_ds.data_model in ("NETCDF4", "NETCDF4_CLASSIC")

            skip_vars = deleted_vars or set()
            for var_name, src_var in src_ds.variables.items():
                if var_name in skip_vars:
                    continue
                has_orig = "_FillValue" in src_var.ncattrs()
                orig_fill = src_var.getncattr("_FillValue") if has_orig else None

                if var_name in fill_changes:
                    has_new_fill, new_fill = fill_changes[var_name]
                    create_fill = new_fill if has_new_fill else None
                else:
                    create_fill = orig_fill if has_orig else None

                create_kwargs: dict[str, Any] = {"fill_value": create_fill}

                if src_var.datatype is not str:
                    endian = src_var.endian()
                    if endian in ("little", "big", "native"):
                        create_kwargs["endian"] = endian

                if is_nc4 and src_var.dimensions:
                    chunking = src_var.chunking()
                    if chunking == "contiguous":
                        create_kwargs["contiguous"] = True
                    elif isinstance(chunking, (list, tuple)) and len(chunking) == len(
                        src_var.dimensions
                    ):
                        create_kwargs["chunksizes"] = tuple(chunking)

                    filters = src_var.filters() or {}
                    if filters.get("zlib"):
                        create_kwargs["zlib"] = True
                        create_kwargs["complevel"] = int(filters.get("complevel", 4))
                    if filters.get("shuffle"):
                        create_kwargs["shuffle"] = True
                    if filters.get("fletcher32"):
                        create_kwargs["fletcher32"] = True

                legacy_untyped_fill = None
                try:
                    dst_var = dst_ds.createVariable(
                        var_name,
                        src_var.datatype,
                        src_var.dimensions,
                        **create_kwargs,
                    )
                except (TypeError, ValueError):
                    if var_name in fill_changes or create_kwargs.get("fill_value") is None:
                        raise
                    legacy_untyped_fill = create_kwargs.pop("fill_value")
                    dst_var = dst_ds.createVariable(
                        var_name,
                        src_var.datatype,
                        src_var.dimensions,
                        **create_kwargs,
                    )

                if legacy_untyped_fill is not None:
                    dst_var.setncattr("_FillValue", legacy_untyped_fill)

                for attr_name in src_var.ncattrs():
                    if self._is_fill_value_key(attr_name):
                        continue
                    dst_var.setncattr(attr_name, src_var.getncattr(attr_name))

                src_var.set_auto_scale(False)
                dst_var.set_auto_scale(False)
                src_var.set_auto_mask(False)
                dst_var.set_auto_mask(False)

                raw_data = src_var[...] if src_var.ndim == 0 else src_var[:]
                if src_var.ndim == 0:
                    scalar_val = (
                        raw_data.item()
                        if isinstance(raw_data, np.ndarray)
                        else raw_data
                    )
                    dst_var.assignValue(scalar_val)
                else:
                    dst_var[:] = raw_data

            self._patch_variable_attrs(dst_ds, meta, orig_meta, result)
            dst_ds.sync()

    @staticmethod
    def _resolve_var_dtype(nc_var: nc.Variable) -> np.dtype:
        if nc_var.datatype is str:
            return np.dtype("O")
        return np.dtype(nc_var.dtype)

    def _find_raw_fill_value(self, var_entry: dict[str, Any]) -> Any:
        extra = dict(var_entry.get("extra_attrs") or {})
        merged = {**var_entry, **extra}
        for key, raw_val in merged.items():
            if self._is_fill_value_key(key) and not self._is_empty(raw_val):
                return raw_val
        return None

    def _extract_target_fill_value(
        self, var_entry: dict[str, Any], nc_dtype: np.dtype, var_name: str
    ) -> tuple[bool, Any, bool]:
        extra = dict(var_entry.get("extra_attrs") or {})
        merged = {**var_entry, **extra}
        explicitly_present = False

        for key, raw_val in merged.items():
            if not self._is_fill_value_key(key):
                continue
            explicitly_present = True
            if self._is_empty(raw_val):
                continue
            cast_val = self._cast_scalar_to_dtype(
                raw_val, nc_dtype, "_FillValue", var_name
            )
            return True, cast_val, True

        return False, None, explicitly_present

    def _fill_values_equal(
        self, orig_fill: Any, target_fill: Any, nc_dtype: np.dtype
    ) -> bool:
        try:
            c1 = self._cast_scalar_to_dtype(
                orig_fill, nc_dtype, "_FillValue", "<compare>"
            )
            c2 = self._cast_scalar_to_dtype(
                target_fill, nc_dtype, "_FillValue", "<compare>"
            )
        except (TypeError, ValueError):
            return bool(orig_fill == target_fill)

        if np.issubdtype(nc_dtype, np.floating):
            if np.isnan(c1) and np.isnan(c2):
                return True
            if np.isnan(c1) != np.isnan(c2):
                return False
            return bool(c1 == c2 or np.isclose(c1, c2, rtol=1e-6, atol=0.0))

        return bool(c1 == c2)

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
            if k in self.STRUCTURAL_VAR_KEYS or self._is_fill_value_key(k):
                continue
            if self._is_empty(v):
                continue
            out_key = "missing_value" if self._MISSING_VALUE_RE.match(k) else k
            attrs[out_key] = self._cast_var_attr(out_key, v, nc_dtype, var_name)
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
            ds.setncattr(
                key, self._normalize_attr_value(val, key=key, var_name="<global>")
            )
            result.patched_global_attrs.append(key)

    def _patch_variable_attrs(
        self,
        ds: nc.Dataset,
        meta: dict[str, Any],
        orig_meta: dict[str, Any] | None,
        result: ExportResult,
    ) -> None:
        orig_vars_by_name = (
            {
                v["name"]: v
                for v in (orig_meta.get("variables") or [])
                if isinstance(v, dict) and v.get("name")
            }
            if orig_meta is not None
            else {}
        )

        for var_entry in meta.get("variables") or []:
            var_name = var_entry.get("name")
            if not var_name or var_name not in ds.variables:
                continue

            nc_var = ds.variables[var_name]
            nc_dtype = self._resolve_var_dtype(nc_var)
            target_attrs = self._flatten_var_attrs(var_entry, nc_dtype)

            orig_entry = orig_vars_by_name.get(var_name)
            if orig_entry is not None:
                orig_attrs = self._flatten_var_attrs(orig_entry, nc_dtype)
                removed_for_var: list[str] = []
                for attr_name in list(nc_var.ncattrs()):
                    if self._is_fill_value_key(attr_name):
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

    @staticmethod
    def _parse_cdl_float(value: Any) -> float:
        if isinstance(value, str):
            s = value.strip()
            try:
                return float(s)
            except ValueError:
                if len(s) > 1 and s[-1] in ("f", "F", "d", "D"):
                    return float(s[:-1])
                raise
        return float(value)

    def _cast_scalar_to_dtype(
        self, value: Any, nc_dtype: np.dtype, key: str, var_name: str
    ) -> Any:
        if isinstance(value, np.generic):
            value = value.item()

        try:
            if np.issubdtype(nc_dtype, np.floating):
                return nc_dtype.type(self._parse_cdl_float(value))

            if np.issubdtype(nc_dtype, np.integer):
                if isinstance(value, str):
                    try:
                        num = int(value)
                    except ValueError:
                        fval = self._parse_cdl_float(value)
                        if not math.isfinite(fval) or not fval.is_integer():
                            raise ValueError(f"Non-integer value {value!r}")
                        num = int(fval)
                elif isinstance(value, float):
                    if not math.isfinite(value) or not value.is_integer():
                        raise ValueError(f"Non-integer value {value!r}")
                    num = int(value)
                else:
                    num = int(value)

                info = np.iinfo(nc_dtype)
                if num < info.min or num > info.max:
                    raise ValueError(
                        f"Value {num} out of bounds for {nc_dtype} ({info.min}..{info.max})"
                    )
                return nc_dtype.type(num)

            if nc_dtype.kind == "S":
                return value if isinstance(value, bytes) else str(value).encode("utf-8")

            return str(value)
        except (TypeError, ValueError) as exc:
            raise ValueError(
                f"Attribute {key!r} ({value!r}) for variable {var_name!r} "
                f"is incompatible with dtype {nc_dtype}"
            ) from exc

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
                cast_val = self._cast_scalar_to_dtype(value, nc_dtype, key, var_name)
                return (out_key, cast_val)
            except ValueError:
                return (out_key, str(value))

        if key == "flag_values":
            try:
                if isinstance(value, str):
                    parts = [p for p in value.replace(",", " ").split() if p]
                    arr = np.array([self._parse_cdl_float(p) for p in parts], dtype=nc_dtype)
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
            _, typed_val = value
            if isinstance(typed_val, np.floating):
                return typed_val
            value = typed_val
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
        if isinstance(value, bool):
            return int(value)
        if isinstance(value, int):
            if value > np.iinfo(np.int64).max or value < np.iinfo(np.int64).min:
                return float(value)
            return value
        if isinstance(value, (str, float)):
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