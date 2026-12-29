from ocean_sites.utils.variable_types import OCEAN_SITES_EXTRA_VARIABLE_ROLES
from portal_core.layouts import (
    build_variables_tab,
    _dimension_pill,
    _dimension_strip,
    _var_err_pill_style,
    _var_warn_pill_style,
    _var_type_badge as _base_var_type_badge,
    _var_field_label,
    _attr_inputs_for_type as _base_attr_inputs_for_type,
    _var_card_body_children as _base_var_card_body_children,
    _imported_var_card as _base_imported_var_card,
)

def _var_type_badge(var_type: str):
    return _base_var_type_badge(var_type, variable_roles=OCEAN_SITES_EXTRA_VARIABLE_ROLES)


def _attr_inputs_for_type(uid: str, var_type: str, attributes: dict):
    return _base_attr_inputs_for_type(
        uid, var_type, attributes, variable_roles=OCEAN_SITES_EXTRA_VARIABLE_ROLES
    )

def _var_card_body_children(uid: str, var_type: str, attributes: dict, extra_store_data: list):
    return _base_var_card_body_children(
        uid, var_type, attributes, extra_store_data, variable_roles=OCEAN_SITES_EXTRA_VARIABLE_ROLES
    )


def _imported_var_card(
    uid: str,
    name: str,
    var_type: str,
    dtype: str,
    dimensions: str,
    attributes: dict,
    original_extra_attrs=None,
):
    return _base_imported_var_card(
        uid,
        name,
        var_type,
        dtype,
        dimensions,
        attributes,
        original_extra_attrs=original_extra_attrs,
        variable_roles=OCEAN_SITES_EXTRA_VARIABLE_ROLES,
    )

def create_tab_content():
    return build_variables_tab(variable_roles=OCEAN_SITES_EXTRA_VARIABLE_ROLES)