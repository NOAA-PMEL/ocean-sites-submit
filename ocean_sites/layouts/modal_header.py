from dash import html

_FILENAME_BADGE_BASE_STYLE = {
    'display': 'inline-flex',
    'alignItems': 'center',
    'gap': '7px',
    'position': 'relative',
    'fontFamily': 'monospace',
    'fontSize': '12.5px',
    'padding': '5px 12px',
    'borderRadius': '6px',
    'maxWidth': '50vw',
    'minWidth': 0,
}

_FILENAME_TOOLTIP_STYLE = {
    'position': 'absolute',
    'top': 'calc(100% + 8px)',
    'left': '50%',
    'transform': 'translateX(-50%)',
    'backgroundColor': '#181818',
    'border': '1px solid rgba(247, 180, 79, .45)',
    'borderRadius': '5px',
    'padding': '8px 11px',
    'fontSize': '11px',
    'lineHeight': '1.45',
    'whiteSpace': 'normal',
    'width': 'max-content',
    'maxWidth': '440px',
    'display': 'none',
    'boxShadow': '0 6px 16px rgba(0,0,0,.6)',
    'zIndex': '1050',
    'fontFamily': 'sans-serif',
    'color': '#f7b44f',
    'fontWeight': '400',
    'textTransform': 'none',
    'letterSpacing': 'normal',
}


def create_modal_filename_badge():
    return html.Div(
        id='modal-filename-badge',
        className='nc-field-dot',
        style={'display': 'none'},
        children=[],
    )


def build_modal_filename_badge(filename, problems=None):
    """Returns (children, style, title_attr) for modal-filename-badge."""
    if not filename:
        return [], {'display': 'none'}, ''

    fname_warnings = [
        p['message']
        for p in (problems or [])
        if p.get('scope') == 'global' and p.get('field') == 'filename'
    ]
    has_warn = bool(fname_warnings)

    children = [
        html.Span('⚠️' if has_warn else '📄', style={'fontSize': '11px', 'flexShrink': 0}),
        html.Span(
            filename,
            style={
                'overflow': 'hidden',
                'textOverflow': 'ellipsis',
                'whiteSpace': 'nowrap',
            },
        ),
    ]

    if has_warn:
        children.append(
            html.Span(
                [html.Span(f"⚠️ {msg}", style={'display': 'block'}) for msg in fname_warnings],
                className='nc-field-tooltip',
                style=_FILENAME_TOOLTIP_STYLE,
            )
        )
        style = {
            **_FILENAME_BADGE_BASE_STYLE,
            'color': '#f7b44f',
            'backgroundColor': 'rgba(247, 180, 79, .1)',
            'border': '1px solid rgba(247, 180, 79, .45)',
            'cursor': 'help',
        }
        title = f"{filename}\n" + "\n".join(fname_warnings)
    else:
        style = {
            **_FILENAME_BADGE_BASE_STYLE,
            'color': '#ccc',
            'backgroundColor': '#1a1a1a',
            'border': '1px solid #383838',
            'cursor': 'default',
        }
        title = filename

    return children, style, title