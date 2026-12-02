from dash import html

_FILENAME_BADGE_BASE_STYLE = {
    'display': 'inline-flex',
    'alignItems': 'center',
    'gap': '9px',
    'position': 'relative',
    'fontFamily': 'monospace',
    'fontSize': '17px',
    'fontWeight': '700',
    'letterSpacing': '0.01em',
    'padding': '6px 14px',
    'borderRadius': '7px',
    'maxWidth': '55vw',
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

    fname_problems = [
        p for p in (problems or [])
        if p.get('scope') == 'global'
        and (p.get('field') == 'filename' or 'filename' in (p.get('also_fields') or ()))
    ]
    has_error = any(p.get('severity') == 'error' for p in fname_problems)
    has_warn = bool(fname_problems)

    icon = '✕' if has_error else ('⚠️' if has_warn else '📄')
    children = [
        html.Span(icon, style={'fontSize': '15px', 'flexShrink': 0}),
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
        accent = '#ff4d4d' if has_error else '#f7b44f'
        bg = '#2a1215' if has_error else 'rgba(247, 180, 79, .1)'
        border = '1px solid rgba(255, 77, 77, .45)' if has_error else '1px solid rgba(247, 180, 79, .45)'
        messages = [p['message'] for p in fname_problems]

        children.append(
            html.Span(
                [html.Span(f"{icon} {msg}", style={'display': 'block'}) for msg in messages],
                className='nc-field-tooltip',
                style={
                    **_FILENAME_TOOLTIP_STYLE,
                    'border': border,
                    'color': accent,
                },
            )
        )
        style = {
            **_FILENAME_BADGE_BASE_STYLE,
            'color': accent,
            'backgroundColor': bg,
            'border': border,
            'cursor': 'help',
        }
        title = f"{filename}\n" + "\n".join(messages)
    else:
        style = {
            **_FILENAME_BADGE_BASE_STYLE,
            'color': '#e8e8e8',
            'backgroundColor': '#1a1a1a',
            'border': '1px solid #383838',
            'cursor': 'default',
        }
        title = filename

    return children, style, title