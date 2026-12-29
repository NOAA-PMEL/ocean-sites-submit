from ocean_sites.engine import OCEAN_SITES_GLOBAL_ATTRIBUTE_FIELDS
from portal_core.layouts import (
    diff_badge_children,
    diff_badge_style,
    render_global_attr_note as _global_attr_note,
    render_field_label as _field_label,
    build_global_attrs_tab,
    _nc_key,
    _field_block,
    _err_text,
    _coverage_field,
    _extra_attr_row_children,
    _extra_attr_row,
)

def create_tab_content():
    return build_global_attrs_tab(
        global_attribute_fields=OCEAN_SITES_GLOBAL_ATTRIBUTE_FIELDS,
        section_title="Identification",
    )