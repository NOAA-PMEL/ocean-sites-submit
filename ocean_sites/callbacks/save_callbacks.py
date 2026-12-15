import os
import copy
import time
from sqlalchemy import select
from dash import Input, Output, State, html, no_update, ALL, ctx
from dash.exceptions import PreventUpdate
from sqlalchemy.orm import Session
from ocean_sites.utils import (
    build_metadata_diff, 
    summarize_diff_counts,
    validate_metadata,
    OceanSitesNetcdfParser,
    load_ocean_sites_metadata, 
    save_all_ocean_sites_metadata, 
    load_original_ocean_sites_metadata,
    build_global_attributes_dict,
    build_variables_list,
    GLOBAL, 
    VARIABLE
    )
from ocean_sites.layouts import(
    build_ledger_children,
)
from ocean_sites.layouts.modal_header import build_modal_filename_badge
from ocean_sites.utils.utils import _sanitize_for_json
from ocean_sites.tasks import export_submission_bundle_task
from portal_core.constants import (
    _OVERLAY_HIDDEN, 
    _PANEL_CLOSED, 
    UPLOAD_DIRECTORY,
    postgres_engine,
)
from ocean_sites.models.ocean_sites import NetcdfGlobalAttributes
from portal_core.models import Submission
from portal_core.utils import (
    get_oads_metadata_id,
    get_data_files,
    get_submissions_with_file_lists,
    update_submission_validation_counts,
    app_logger as log,
)
from portal_core.utils.auth_utils import (
    AuthenticationError,
    SubmissionAccessError,
    get_or_create_current_user,
    require_submission_access,
)
from portal_core.utils.carryover import (
    extract_prior_portal_edits,
    filter_matching_edits,
)


# Which tab owns which problem scope (must match the ids of the tabs given in instance_config.yaml)
_SCOPE_BY_TAB = {
    'about_this_file': GLOBAL,
    'data_variables': VARIABLE,
}

_COUNT_STYLE = {
    'fontSize': '9.5px', 
    'fontWeight': '700',
    'padding': '1px 6px',
    'borderRadius': '8px',
    'lineHeight': '1.5',
    'color': '#ff4d4d',                         # Vibrant high-contrast error crimson
    'backgroundColor': '#2a1215',               # Dark crimson solid background container
    'border': '1px solid rgba(255, 77, 77, 0.4)' # Translucent red accent border matching the cards
}

_WARNING_COUNT_STYLE = {
    **_COUNT_STYLE,
    'color': '#f7b44f',
    'backgroundColor': 'rgba(247, 180, 79, .1)',
    'border': '1px solid rgba(247, 180, 79, .45)',
}

def _check_submission_ownership(submission_id: str, *, require_editable: bool = False) -> None:
    """Resolve current user from session and verify submission ownership (no status locks)."""
    with Session(postgres_engine) as session:
        user = get_or_create_current_user(session)
        require_submission_access(
            session, submission_id, user, require_editable=require_editable
        )

def _persist_and_refresh_validation_counts(
    submission_id: str,
    problems: list[dict],
) -> list[dict]:
    """Persist error/warning counts for a submission and return refreshed grid rows."""
    error_count = sum(1 for p in problems if p.get("severity") == "error")
    warning_count = sum(1 for p in problems if p.get("severity") == "warning")
    update_submission_validation_counts(submission_id, error_count, warning_count)

    with Session(postgres_engine) as session:
        sub = session.get(Submission, submission_id)
        if sub is None:
            return no_update
        dashboard_user_id = sub.dashboard_user_id

    df = get_submissions_with_file_lists(dashboard_user_id, "")
    if not df.empty:
        df = df.sort_values(by="date_created", ascending=False)
    return df.to_dict("records")

def _active_global_extra_keys(
    extra_attr_key_ids, extra_attr_key_values, extra_attrs_store
) -> list[str]:
    """Return live key strings for non-removed global extra-attribute rows."""
    removed_uids = {
        row.get("uid")
        for row in (extra_attrs_store or [])
        if isinstance(row, dict) and row.get("removed")
    }
    return [
        val
        for id_obj, val in zip(extra_attr_key_ids or [], extra_attr_key_values or [])
        if isinstance(id_obj, dict) and id_obj.get("index") not in removed_uids
    ]

def register_callbacks(app):
    
    @app.callback(
        Output('parsed-data-store', 'data'),
        Output('edited-parsed-data-store', 'data'),
        Output('data-parse-status', 'children'),
        Output('original-parsed-data-store', 'data'),
        Output('metadata-load-signal-store', 'data'),
        Output('submissions', 'rowData', allow_duplicate=True),
        Output('pending-carryover-edits-store', 'data', allow_duplicate=True),
        Input('newly-uploaded-data-file', 'data'),
        State('current-submission', 'data'),
        State('original-parsed-data-store', 'data'),
        prevent_initial_call=True
    )
    def parse_uploaded_netcdf(newly_uploaded_signal, state_current_submission, state_original_data):
        """
        Callback to run the OceanSitesNetcdfParser on the .nc file after its uploaded 
        and store that metadata_dict into the parsed-data-store and edited-parsed-data-store.
        Both stores copy the same data since this is the initial seeding.
        """
        # Guard against initialization or an empty workspace state
        if not state_current_submission:
            raise PreventUpdate
            
        # Query the underlying DB and strictly require scan_status == 'clean'
        df_data = get_data_files(state_current_submission, "data")
        if not df_data.empty and "scan_status" in df_data.columns:
            df_data = df_data[df_data["scan_status"] == "clean"]

        # If no clean file exists yet, or it's a structural reset, clear out status silently
        if df_data.empty:
            return {}, {}, "", {}, {}, no_update, None
            
        # Get the latest uploaded row (optimized for single-file portal constraint)
        latest_file = df_data.iloc[-1]
        filename = latest_file['filename']
        
        # Guard file suffix validation safely
        if not str(filename).lower().endswith('.nc'):
            return no_update, no_update, html.Div(
            f"'{filename}' isn't a netCDF file - metadata fields won't auto-populate.",
            style={'color': '#f7b44f', 'fontSize': '12px', 'marginTop': '8px', 'fontWeight': 'bold'}
        ), no_update, no_update, no_update, None
            
        # Resolve the absolute system path where the generic upload callback dropped the file
        file_path = os.path.join(UPLOAD_DIRECTORY, str(state_current_submission), filename)
        # Verify file availability before passing to reader
        if not os.path.exists(file_path):
            raise PreventUpdate

        # oads_metadata_id = submission_db.get_or_create_oads_metadata_id(session=Session(constants.postgres_engine), submission_id=state_current_submission)
            
        try:
            # Instantiate parser directly from disk location—no base64 string splitting needed!
            parser = OceanSitesNetcdfParser(file_path)
            metadata_dict = _sanitize_for_json(copy.deepcopy(parser.metadata_dict))
            # Convert variable dimensions from lists to space-separated strings
            # to line up with the validator expectations from day one.
            for var in metadata_dict.get('variables', []):
                dims = var.get('dimensions')
                if isinstance(dims, (list, tuple)):
                    var['dimensions'] = " ".join(dims)

                if isinstance(var.get('extra_attrs'), dict) and 'long_name' in var['extra_attrs']:
                    var['long_name'] = var['extra_attrs'].pop('long_name')
        
        except Exception as e:
            return no_update, no_update, html.Div(
                f"Couldn't read metadata from {filename}: {str(e)}. "
                f"You can still fill in metadata manually.",
                style={'color': '#f76f6f', 'fontSize': '12px', 'marginTop': '8px'}
            ), no_update, no_update, no_update, no_update
        
        # Parsing succeeded- persis it. so DB failure is report distincly from parsing failure
        try:
            try:
                _check_submission_ownership(state_current_submission, require_editable=False)
            except (AuthenticationError, SubmissionAccessError, LookupError) as e:
                return (
                    no_update,
                    no_update,
                    html.Div(
                        str(e),
                        style={"color": "#f76f6f", "fontSize": "12px", "marginTop": "8px", "fontWeight": "bold"},
                    ),
                    no_update,
                    no_update,
                    no_update,
                    no_update
                )

            pending_carryover = None
            with Session(postgres_engine) as session:
                # Capture prior portal edits BEFORE overwriting DB rows with the new file
                prior_current = load_ocean_sites_metadata(session, state_current_submission)
                prior_og = load_original_ocean_sites_metadata(session, state_current_submission)
                if prior_current and prior_og:
                    prior_edits = extract_prior_portal_edits(prior_current, prior_og)
                    matched = filter_matching_edits(prior_edits, metadata_dict)
                    if matched.get("total_count", 0) > 0:
                        pending_carryover = {
                            "submission_id": state_current_submission,
                            "matched": matched,
                        }

                legacy_generated_fn = None
                if not (prior_og or {}).get("_filename"):
                    df_gen = get_data_files(state_current_submission, "generated")
                    if not df_gen.empty:
                        raw_gen = str(df_gen.iloc[0]["filename"])
                        candidate = os.path.basename(raw_gen)
                        if candidate and candidate != filename:
                            legacy_generated_fn = candidate

                prior_fn = (
                    (prior_og or {}).get("_filename")
                    or (
                        (state_original_data or {}).get("_filename")
                        if (state_original_data or {}).get("_submission_id") == state_current_submission
                        else None
                    )
                    or legacy_generated_fn
                )

                # Save the normalized metadata as the original snapshot.
                issues = save_all_ocean_sites_metadata(
                    session=session,
                    submission_id=state_current_submission,
                    netcdf_metadata_dict=metadata_dict,
                    is_new_upload=True,
                    filename=filename,
                    prior_filename=prior_fn,
                )
                persisted_og = load_original_ocean_sites_metadata(
                    session=session,
                    submission_id=state_current_submission,
                )
        except Exception as e:
            # Parsed fine, but saving to the DB blew up (session already rolled back)
            return no_update, no_update, html.Div(
                f"Parsed {filename}, but saving the metadata failed: {str(e)}. "
                f"Nothing was saved -- please try re-uploading. "
                f"Please review metadata in step 3.",
                style={'color': '#f76f6f', 'fontSize': '12px', 'marginTop': '8px', 'fontWeight': 'bold'}
            ), no_update, no_update, no_update, no_update

        metadata_dict['_submission_id'] = state_current_submission
        metadata_dict['_filename'] = filename

        original_store_payload = copy.deepcopy(persisted_og) if persisted_og else copy.deepcopy(metadata_dict)
        original_store_payload['_submission_id'] = state_current_submission
        original_store_payload['_filename'] = filename

        load_signal = {**metadata_dict, '_original_dict': original_store_payload}

        problems = validate_metadata(
            metadata_dict,
            original_store_payload,
            filename=filename,
        )
        grid_rows = _persist_and_refresh_validation_counts(
            state_current_submission, problems
        )

        try:
            export_submission_bundle_task.delay(
                submission_id=str(state_current_submission)
            )
        except Exception:
            log.exception(
                "Failed to enqueue export_submission_bundle_task on upload for submission_id=%s",
                state_current_submission,
            )

        return (
            metadata_dict,
            metadata_dict,
            html.Div(
                f"✅ Successfully parsed metadata from {filename} "
                f"({len(metadata_dict.get('variables', []))} variables, {len(metadata_dict.get('dimensions', []))} dimensions) "
                f"Please review metadata in step 3.",
                style={'color': '#38d9a9', 'fontSize': '12px', 'marginTop': '8px', 'fontWeight': 'bold'},
            ),
            original_store_payload,
            load_signal,
            grid_rows,
            pending_carryover,
        )

    @app.callback(
        Output('modal-filename-badge', 'children'),
        Output('modal-filename-badge', 'style'),
        Output('modal-filename-badge', 'title'),
        Input('metadata-load-signal-store', 'data'),
        Input('edited-parsed-data-store', 'data'),
        Input('metadata-problems-store', 'data'),
        State('current-submission', 'data'),
        prevent_initial_call=True,
    )
    def update_modal_filename_badge(load_signal, edited_data, problems, submission_id):
        filename = None
        for store in (edited_data, load_signal):
            if (
                isinstance(store, dict)
                and store.get('_submission_id') in (None, submission_id)
                and store.get('_filename')
            ):
                filename = store['_filename']
                break

        scoped_problems = [
            p for p in (problems or [])
            if p.get('_submission_id') in (None, submission_id)
        ]
        return build_modal_filename_badge(filename, scoped_problems)

    @app.callback(
        Output('edited-parsed-data-store', 'data', allow_duplicate=True),
        Output('original-parsed-data-store', 'data', allow_duplicate=True), # for comparing edits
        Output('metadata-load-signal-store', 'data', allow_duplicate=True), 
        Output('data-parse-status', 'children', allow_duplicate=True),   # <-- Clear file parse alerts
        Output('metadata-save-status', 'children', allow_duplicate=True),   # <-- Clear draft save alerts
        Input('current-submission', 'data'),
        Input('open-metadata-store', 'data'),
        prevent_initial_call=True
    )
    def load_existing_ocean_sites_metadata(state_current_submission, open_metadata_store):
        """
        Fires when the workspace loads/switches to a submission. If metadata was
        already saved for this submission (from a prior upload + edit session),
        hydrate edited-parsed-data-store with the CURRENT (possibly edited) DB
        state, so the UI fields auto-populate from where the user left off.

        If nothing's been saved yet (brand new submission, no upload yet), this
        does nothinga nd leaves the store for parse_uploaded_netcdf to populate 
        once a file is actually parsed.
        """
        log.info("Attempting to load ocean sites metadata from DB....")
        if not state_current_submission:
            raise PreventUpdate

        triggered = set(ctx.triggered_prop_ids)
        should_open = (
            'open-metadata-store.data' in triggered
            and open_metadata_store is not None
        )

        # When Edit -> Metadata is clicked on a different row, both current-submission
        # and open-metadata-store fire together; let the open-metadata-store pass handle it.
        if (
            triggered == {'current-submission.data'}
            and open_metadata_store is not None
        ):
            raise PreventUpdate
            
        try:
            _check_submission_ownership(state_current_submission, require_editable=False)
        except (AuthenticationError, SubmissionAccessError, LookupError):
            raise PreventUpdate

        with Session(postgres_engine) as session:
            metadata_dict = load_ocean_sites_metadata(
                session=session,
                submission_id=state_current_submission
            )
            original_dict = load_original_ocean_sites_metadata(
                session=session,
                submission_id=state_current_submission
            )

        df_data = get_data_files(state_current_submission, "data")
        filename = str(df_data.iloc[-1]['filename']) if not df_data.empty else None

        if metadata_dict is None:
            load_signal = {'_open_modal': True, '_filename': filename, '_submission_id': state_current_submission} if should_open else None
            return {}, {}, load_signal, "", ""

        metadata_dict['_submission_id'] = state_current_submission
        metadata_dict['_filename'] = filename
        if original_dict is not None:
            original_dict['_submission_id'] = state_current_submission
            if not original_dict.get('_filename'):
                original_dict['_filename'] = filename

        load_signal = {**metadata_dict, 
                      '_open_modal': should_open,
                      '_original_dict': original_dict,
                      '_load_ts': time.time(),
                      }

        log.info("The metadata was successfully loaded from the DB and added to the edited-parsed-data-store")
        return metadata_dict, original_dict, load_signal, "", ""

    @app.callback(
        Output('notifications', 'children', allow_duplicate=True),
        Output('metadata-save-status', 'children'),
        Output('metadata-modal-overlay', 'style', allow_duplicate=True),
        Output('wizard-panel', 'style', allow_duplicate=True),
        Output('wizard-overlay', 'style', allow_duplicate=True),
        Output('metadata-problems-store', 'data', allow_duplicate=True),
        Output('metadata-validation-mode', 'data', allow_duplicate=True),
        Output('submissions', 'rowData', allow_duplicate=True),
        Input('btn-save-metadata', 'n_clicks'),
        Input('btn-save-close-metadata', 'n_clicks'),
        State('current-submission', 'data'),
        State('nc-site-code', 'value'), # GLOBAL ATTRIBUTES START
        State('nc-platform-code', 'value'),
        State('nc-data-mode', 'value'),
        State('nc-data-type', 'value'),
        State('nc-format-version', 'value'),
        State('nc-update-interval', 'value'),
        State('nc-date-created', 'value'),
        State('nc-geospatial-lat-min', 'value'),
        State('nc-geospatial-lat-max', 'value'),
        State('nc-geospatial-lon-min', 'value'),
        State('nc-geospatial-lon-max', 'value'),
        State('nc-geospatial-vertical-min', 'value'),
        State('nc-geospatial-vertical-max', 'value'),
        State('nc-time-coverage-start', 'value'),
        State('nc-time-coverage-end', 'value'),
        State({'type': 'nc-extra-attr-key', 'index': ALL}, 'id'),
        State({'type': 'nc-extra-attr-key', 'index': ALL}, 'value'),
        State({'type': 'nc-extra-attr-value', 'index': ALL}, 'id'),
        State({'type': 'nc-extra-attr-value', 'index': ALL}, 'value'), #GLOBAL ATTRIBUTES END
        State('edited-parsed-data-store', 'data'), # <- for dimensions (not user editable)
        State('nc-vars-store', 'data'),
        State({'type': 'nc-var-standard-name', 'index': ALL}, 'id'), # VARIABLES START. Can map each id back to the variable
        State({'type': 'nc-var-standard-name', 'index': ALL}, 'value'),
        State({'type': 'nc-var-long-name', 'index': ALL}, 'id'),   
        State({'type': 'nc-var-long-name', 'index': ALL}, 'value'),
        State({'type': 'nc-var-units', 'index': ALL}, 'id'),
        State({'type': 'nc-var-units', 'index': ALL}, 'value'),
        State({'type': 'nc-var-fill-value', 'index': ALL}, 'id'),
        State({'type': 'nc-var-fill-value', 'index': ALL}, 'value'),
        State({'type': 'nc-var-coordinates', 'index': ALL}, 'id'),
        State({'type': 'nc-var-coordinates', 'index': ALL}, 'value'),
        State({'type': 'nc-var-axis', 'index': ALL}, 'id'),
        State({'type': 'nc-var-axis', 'index': ALL}, 'value'),
        State({'type': 'nc-var-flag-values', 'index': ALL}, 'id'),
        State({'type': 'nc-var-flag-values', 'index': ALL}, 'value'),
        State({'type': 'nc-var-flag-meanings', 'index': ALL}, 'id'),
        State({'type': 'nc-var-flag-meanings', 'index': ALL}, 'value'),
        State({'type': 'nc-var-extra-store', 'index': ALL}, 'id'),
        State({'type': 'nc-var-extra-store', 'index': ALL}, 'data'), 
        State({'type': 'nc-var-extra-attr-key', 'index': ALL, 'attr_uid': ALL}, 'id'),
        State({'type': 'nc-var-extra-attr-key', 'index': ALL, 'attr_uid': ALL}, 'value'),
        State({'type': 'nc-var-extra-attr-value', 'index': ALL, 'attr_uid': ALL}, 'id'),
        State({'type': 'nc-var-extra-attr-value', 'index': ALL, 'attr_uid': ALL}, 'value'), # VARIABLES END
        State('nc-extra-attrs-store', 'data'),
        State({'type': 'nc-var-extra-store', 'index': ALL}, 'id'),
        State({'type': 'nc-var-extra-store', 'index': ALL}, 'data'),
        State('original-parsed-data-store', 'data'),
        prevent_initial_call=True
    )
    def save_metadata(
        n_clicks, n_clicks_close, submission_id,
        site_code, platform_code, data_mode,
        data_type, format_version, update_interval,
        date_created, lat_min, lat_max, lon_min, lon_max,
        vertical_min, vertical_max, time_start, time_end,
        extra_attr_key_ids, extra_attr_key_values,
        extra_attr_value_ids, extra_attr_value_values, edited_parsed_data,
        vars_store, standard_name_ids, standard_name_values,
        long_name_ids, long_name_values,
        units_ids, units_values, fill_value_ids, fill_value_values,
        coordinate_ids, coordinate_values, axis_ids, axis_values,
        flag_values_ids, flag_values_values, 
        flag_meanings_ids, flag_meanings_values, 
        extra_var_store_ids, extra_var_store_values,
        var_extra_attr_key_ids, var_extra_attr_key_values,
        var_extra_attr_value_ids, var_extra_attr_value_values,
        extra_attrs_store, var_extra_store_ids2, var_extra_store_data2,
        original_parsed_data
        ):

        if not submission_id:
            raise PreventUpdate

        var_extra_stores = [
            {'id': i, 'data': d} for i, d in zip(var_extra_store_ids2, var_extra_store_data2)
        ]

        global_attributes = build_global_attributes_dict(
            site_code=site_code, platform_code=platform_code, data_mode=data_mode,
            data_type=data_type, format_version=format_version,
            update_interval=update_interval, date_created=date_created,
            lat_min=lat_min, lat_max=lat_max, lon_min=lon_min, lon_max=lon_max,
            vertical_min=vertical_min, vertical_max=vertical_max, 
            time_start=time_start, time_end=time_end,
            extra_attr_key_ids=extra_attr_key_ids, extra_attr_key_values=extra_attr_key_values,
            extra_attr_value_ids=extra_attr_value_ids, extra_attr_value_values=extra_attr_value_values,
            extra_attrs_store=extra_attrs_store
        )

        variables = build_variables_list(
            vars_store=vars_store, standard_name_ids=standard_name_ids, standard_name_values=standard_name_values, 
            long_name_ids=long_name_ids, long_name_values=long_name_values,
            units_ids=units_ids, units_values=units_values, fill_value_ids=fill_value_ids, fill_value_values=fill_value_values, 
            coordinate_ids=coordinate_ids, coordinate_values=coordinate_values, axis_ids=axis_ids, axis_values=axis_values,
            flag_values_ids=flag_values_ids, flag_values_values=flag_values_values,
            flag_meanings_ids=flag_meanings_ids, flag_meanings_values=flag_meanings_values,
            var_extra_attr_key_ids=var_extra_attr_key_ids, var_extra_attr_key_values=var_extra_attr_key_values,
            var_extra_attr_value_ids=var_extra_attr_value_ids, var_extra_attr_value_values=var_extra_attr_value_values,
            var_extra_stores=var_extra_stores
        )

        # --- 3. Dimensions arent' user-editable, so carry forward what was loaded
        dimensions = (edited_parsed_data or {}).get("dimensions", [])

        netcdf_metadata_dict = {
            "global_attributes": global_attributes,
            "dimensions": dimensions,
            "variables": variables
        }

        try:
            try:
                _check_submission_ownership(submission_id, require_editable=False)
            except (AuthenticationError, SubmissionAccessError, LookupError) as e:
                return (
                    no_update,
                    html.Div(
                        str(e),
                        style={"color": "#f76f6f", "fontSize": "12px"},
                    ),
                    no_update,
                    no_update,
                    no_update,
                    no_update,
                    no_update,
                    no_update,
                )
            with Session(postgres_engine) as session:
                issues = save_all_ocean_sites_metadata(
                    session=session,
                    submission_id=submission_id, 
                    netcdf_metadata_dict=netcdf_metadata_dict,
                    is_new_upload=False
                )

        except Exception as e:
            log.exception("Failed to save ocean sites metadata")
            return (
                no_update,
                html.Div(
                    f"Failed to save metadata: {e}",
                    style={'color': '#f76f6f', 'fontSize': '12px'},
                ),
                no_update, no_update, no_update, no_update, no_update, no_update,
            )

        global_extra_keys = _active_global_extra_keys(
            extra_attr_key_ids, extra_attr_key_values, extra_attrs_store
        )
        filename = (
            (edited_parsed_data or {}).get("_filename")
            or (original_parsed_data or {}).get("_filename")
        )
        problems = validate_metadata(
            netcdf_metadata_dict,
            original_parsed_data,
            global_extra_keys=global_extra_keys,
            filename=filename,
        )
        grid_rows = _persist_and_refresh_validation_counts(submission_id, problems)

        try:
            export_submission_bundle_task.delay(submission_id=str(submission_id))
        except Exception:
            log.exception(
                "Failed to enqueue export_submission_bundle_task for submission_id=%s",
                submission_id,
            )
            
        def _dismissible_banner(text: str, button_id: str, *, is_warning: bool = False) -> html.Div:
            accent = '#f7b44f' if is_warning else '#38d9a9'
            bg = 'rgba(247, 180, 79, 0.1)' if is_warning else 'rgba(56, 217, 169, 0.1)'
            border = '1px solid rgba(247, 180, 79, 0.3)' if is_warning else '1px solid rgba(56, 217, 169, 0.3)'
            return html.Div(
                [
                    html.Span(text, style={'lineHeight': '1.2'}),
                    html.Button(
                        '×',
                        id=button_id,
                        n_clicks=0,
                        title='Dismiss',
                        style={
                            'background': 'transparent',
                            'border': 'none',
                            'color': accent,
                            'fontSize': '16px',
                            'lineHeight': '1',
                            'cursor': 'pointer',
                            'padding': '0 2px',
                            'marginLeft': '12px',
                        },
                    ),
                ],
                style={
                    'display': 'flex',
                    'alignItems': 'center',
                    'justifyContent': 'space-between',
                    'backgroundColor': bg,
                    'border': border,
                    'borderRadius': '4px',
                    'color': accent,
                    'padding': '5px 12px',
                    'fontSize': '12.5px',
                    'marginBottom': '8px',
                },
            )

        errors = [p for p in problems if p['severity'] == 'error']
        warnings = [p for p in problems if p['severity'] == 'warning']
        close_after_save = (ctx.triggered_id == 'btn-save-close-metadata')

        validation_mode = {'loud_for': submission_id}

        if not close_after_save:
            if errors:
                msg = (
                    f"Saved as draft. {len(errors)} thing{'s' if len(errors) != 1 else ''} "
                    f"still need fixing before this can be submitted."
                )
                modal_banner = _dismissible_banner(msg, 'btn-dismiss-modal-save-status', is_warning=True)
            else:
                warn_suffix = (
                    f" ({len(warnings)} warning{'s' if len(warnings) != 1 else ''} remaining)"
                    if warnings
                    else ""
                )
                modal_banner = _dismissible_banner(
                    f"✅ Metadata saved{warn_suffix}.",
                    'btn-dismiss-modal-save-status',
                    is_warning=False,
                )

            return (
                no_update,
                modal_banner,
                no_update,
                no_update,
                no_update,
                problems,
                validation_mode,
                grid_rows,
            )

        if errors:
            top_banner = _dismissible_banner(
                f"Saved as draft. {len(errors)} thing{'s' if len(errors) != 1 else ''} "
                f"still need fixing before this can be submitted.",
                'btn-dismiss-notification',
                is_warning=True,
            )
        else:
            top_banner = _dismissible_banner(
                '✅ Metadata successfully saved.',
                'btn-dismiss-notification',
                is_warning=False,
            )

        return (
            top_banner,
            [],
            {'display': 'none'},
            _PANEL_CLOSED,
            _OVERLAY_HIDDEN,
            [],
            validation_mode,
            grid_rows,
        )

    @app.callback(
        Output('notifications', 'children', allow_duplicate=True),
        Input('btn-dismiss-notification', 'n_clicks'),
        prevent_initial_call=True,
    )
    def dismiss_notification(n_clicks):
        if not n_clicks:
            raise PreventUpdate
        return None

    @app.callback(
        Output('metadata-save-status', 'children', allow_duplicate=True),
        Input('btn-dismiss-modal-save-status', 'n_clicks'),
        prevent_initial_call=True,
    )
    def dismiss_modal_save_status(n_clicks):
        if not n_clicks:
            raise PreventUpdate
        return []

    @app.callback(
        Output('edited-parsed-data-store', 'data', allow_duplicate=True),
        Output('metadata-diff-store', 'data', allow_duplicate=True),
        Output('metadata-problems-store', 'data', allow_duplicate=True),
        Input('nc-site-code', 'value'), # GLOBAL ATTRIBUTES START
        Input('nc-platform-code', 'value'),
        Input('nc-data-mode', 'value'),
        Input('nc-data-type', 'value'),
        Input('nc-format-version', 'value'),
        Input('nc-update-interval', 'value'),
        Input('nc-date-created', 'value'),
        Input('nc-geospatial-lat-min', 'value'),
        Input('nc-geospatial-lat-max', 'value'),
        Input('nc-geospatial-lon-min', 'value'),
        Input('nc-geospatial-lon-max', 'value'),
        Input('nc-geospatial-vertical-min', 'value'),
        Input('nc-geospatial-vertical-max', 'value'),
        Input('nc-time-coverage-start', 'value'),
        Input('nc-time-coverage-end', 'value'),
        Input({'type': 'nc-extra-attr-key', 'index': ALL}, 'value'),
        Input({'type': 'nc-extra-attr-value', 'index': ALL}, 'value'),

        Input('nc-vars-store', 'data'),
        Input({'type': 'nc-var-standard-name', 'index': ALL}, 'value'),
        Input({'type': 'nc-var-long-name', 'index': ALL}, 'value'),
        Input({'type': 'nc-var-units', 'index': ALL}, 'value'),
        Input({'type': 'nc-var-fill-value', 'index': ALL}, 'value'),
        Input({'type': 'nc-var-coordinates', 'index': ALL}, 'value'),
        Input({'type': 'nc-var-axis', 'index': ALL}, 'value'),
        Input({'type': 'nc-var-flag-values', 'index': ALL}, 'value'),
        Input({'type': 'nc-var-flag-meanings', 'index': ALL}, 'value'),
        Input({'type': 'nc-var-extra-attr-key', 'index': ALL, 'attr_uid': ALL}, 'value'),
        Input({'type': 'nc-var-extra-attr-value', 'index': ALL, 'attr_uid': ALL}, 'value'), 

        Input('nc-extra-attrs-store', 'data'),
        Input({'type': 'nc-var-extra-store', 'index': ALL}, 'data'),

        State({'type': 'nc-extra-attr-key', 'index': ALL}, 'id'),
        State({'type': 'nc-extra-attr-value', 'index': ALL}, 'id'),
        State({'type': 'nc-var-standard-name', 'index': ALL}, 'id'),
        State({'type': 'nc-var-long-name', 'index': ALL}, 'id'),
        State({'type': 'nc-var-units', 'index': ALL}, 'id'),
        State({'type': 'nc-var-fill-value', 'index': ALL}, 'id'),
        State({'type': 'nc-var-coordinates', 'index': ALL}, 'id'),
        State({'type': 'nc-var-axis', 'index': ALL}, 'id'),
        State({'type': 'nc-var-flag-values', 'index': ALL}, 'id'),
        State({'type': 'nc-var-flag-meanings', 'index': ALL}, 'id'),
        State({'type': 'nc-var-extra-attr-key', 'index': ALL, 'attr_uid': ALL}, 'id'),
        State({'type': 'nc-var-extra-attr-value', 'index': ALL, 'attr_uid': ALL}, 'id'),

        State('edited-parsed-data-store', 'data'),
        State('original-parsed-data-store', 'data'),
        State({'type': 'nc-var-extra-store', 'index': ALL}, 'id'),
        State('current-submission', 'data'),
        prevent_initial_call=True
    )
    def sync_edited_store(
        site_code, platform_code, data_mode, data_type, format_version,
        update_interval, date_created, lat_min, lat_max, lon_min, lon_max,
        vertical_min, vertical_max, time_start, time_end, 
        extra_attr_key_values, extra_attr_value_values,
        vars_store, standard_name_values, long_name_values, units_values, fill_values_values,
        coordinate_values, axis_values, flag_values_values, flag_meanings_values,
        var_extra_attr_key_values, var_extra_attr_value_values,
        extra_attrs_store,
        var_extra_store_data2,
        extra_attr_key_ids, extra_attr_value_ids,
        standard_name_ids, long_name_ids, units_ids, fill_value_ids, coordinate_ids, axis_ids,
        flag_values_ids, flag_meanings_ids,
        var_extra_attr_key_ids, var_extra_attr_value_ids, current_edited_data,
        original_data, var_extra_store_ids2, submission_id
    ):
        """
        Mirrors live field values into edited-parsed-data-store and computes
        diff + validation problems in a single server round-trip.
        """
        if current_edited_data is None:
            raise PreventUpdate

        # Guard against premature sync calls during form initialization/loading
        # (when nc-vars-store is populated or before newly hydrated extra-attr DOM
        # inputs finish mounting), while still allowing Remove/Undo toggles.
        triggered_props = {t.get('prop_id') for t in (ctx.triggered or [])}
        mounted_global_uids = {i['index'] for i in (extra_attr_key_ids or [])}
        expected_global_uids = {
            e['uid'] for e in (extra_attrs_store or []) if not e.get('removed')
        }
        mounted_var_store_uids = {i['index'] for i in (var_extra_store_ids2 or [])}
        expected_var_uids = {
            v['uid'] for v in (vars_store or []) if v.get('uid')
        }
        if (
            not vars_store
            or 'nc-vars-store.data' in triggered_props
            or current_edited_data.get('_submission_id') != submission_id
            or not expected_global_uids.issubset(mounted_global_uids)
            or not expected_var_uids.issubset(mounted_var_store_uids)
        ):
            raise PreventUpdate

        var_extra_stores = [
            {'id': i, 'data': d} for i, d in zip(var_extra_store_ids2, var_extra_store_data2)
        ]

        global_attributes = build_global_attributes_dict(
            site_code=site_code, platform_code=platform_code, data_mode=data_mode,
            data_type=data_type, format_version=format_version,
            update_interval=update_interval, date_created=date_created,
            lat_min=lat_min, lat_max=lat_max, lon_min=lon_min, lon_max=lon_max,
            vertical_min=vertical_min, vertical_max=vertical_max, 
            time_start=time_start, time_end=time_end,
            extra_attr_key_ids=extra_attr_key_ids, extra_attr_key_values=extra_attr_key_values,
            extra_attr_value_ids=extra_attr_value_ids, extra_attr_value_values=extra_attr_value_values,
            extra_attrs_store=extra_attrs_store
        )

        variables = build_variables_list(
            vars_store=vars_store, standard_name_ids=standard_name_ids, standard_name_values=standard_name_values, 
            long_name_ids=long_name_ids, long_name_values=long_name_values,
            units_ids=units_ids, units_values=units_values, fill_value_ids=fill_value_ids, fill_value_values=fill_values_values, 
            coordinate_ids=coordinate_ids, coordinate_values=coordinate_values, axis_ids=axis_ids, axis_values=axis_values,
            flag_values_ids=flag_values_ids, flag_values_values=flag_values_values,
            flag_meanings_ids=flag_meanings_ids, flag_meanings_values=flag_meanings_values,
            var_extra_attr_key_ids=var_extra_attr_key_ids, var_extra_attr_key_values=var_extra_attr_key_values,
            var_extra_attr_value_ids=var_extra_attr_value_ids, var_extra_attr_value_values=var_extra_attr_value_values,
            var_extra_stores=var_extra_stores
        )

        next_edited_data = {
            **current_edited_data,
            "global_attributes": global_attributes,
            "variables": variables,
            "_global_extra_keys": _active_global_extra_keys(
                extra_attr_key_ids, extra_attr_key_values, extra_attrs_store
            ),
        }

        has_matching_orig = (
            isinstance(original_data, dict)
            and original_data.get("_submission_id") == submission_id
        )
        next_diff = (
            build_metadata_diff(original_data, next_edited_data)
            if has_matching_orig
            else no_update
        )
        next_problems = validate_metadata(
            next_edited_data,
            original_data if has_matching_orig else None,
            global_extra_keys=next_edited_data.get("_global_extra_keys"),
        )
        for p in next_problems:
            p['_submission_id'] = submission_id

        return next_edited_data, next_diff, next_problems

    @app.callback(
        Output('metadata-diff-store', 'data'),
        Input('original-parsed-data-store', 'data'),
        State('edited-parsed-data-store', 'data'),
        prevent_initial_call=True
    )
    def compute_metadata_diff(original, current):
        """
        Recomputes the full diff when the baseline (original-parsed-data-store)
        loads or resets (e.g. on upload, DB reload, or carryover). Live field
        edits compute diff directly inside sync_edited_store in one hop.
        """
        if not original or not current:
            return None
        if original.get("_submission_id") != current.get("_submission_id"):
            raise PreventUpdate

        return build_metadata_diff(original, current)

    @app.callback(
        Output('metadata-problems-store', 'data'),
        Input('original-parsed-data-store', 'data'),
        State('edited-parsed-data-store', 'data'),
        prevent_initial_call=True
    )
    def compute_metadata_problems(original, current):
        if not current:
            return []
        sub_id = current.get('_submission_id')
        if (
            original
            and original.get('_submission_id')
            and sub_id
            and original.get('_submission_id') != sub_id
        ):
            raise PreventUpdate

        problems = validate_metadata(
            current,
            original,
            global_extra_keys=current.get("_global_extra_keys"),
        )
        for p in problems:
            p['_submission_id'] = sub_id
        return problems

    @app.callback(
        Output('metadata-validation-mode', 'data'),
        Input('btn-save-metadata', 'n_clicks'),
        Input('btn-save-close-metadata', 'n_clicks'),
        Input('metadata-load-signal-store', 'data'),
        Input('newly-uploaded-data-file', 'data'),
        State('current-submission', 'data'),
        State('metadata-validation-mode', 'data'),
        prevent_initial_call=True,
    )
    def set_validation_mode(
        save_clicks, save_close_clicks, load_signal, newly_uploaded, submission_id, current_mode
    ):
        """
        This callback is a bit complicated and its because we wanted the metadata-validation-mode to
        be quiet after initial parsing, but then turn load after saving. We wanted the loudness to persist 
        after that even if a user switches off the submission or refreshes the UI
        """
        # Initialize the dict if it's empty (e.g., on first page load)
        current_mode = current_mode or {}
        trigger = ctx.triggered_id

        if not submission_id:
            return current_mode

        # 1. A file was JUST uploaded into this workspace
        if trigger == 'newly-uploaded-data-file':
            # Flag this submission as actively "quiet" for this session
            current_mode['quiet_for'] = submission_id
            if current_mode.get('loud_for') == submission_id:
                current_mode['loud_for'] = None
            return current_mode

        # 2. The user explicitly clicked Save
        if trigger in ('btn-save-metadata', 'btn-save-close-metadata'):
            # Flag this submission as loud, and remove the quiet flag
            current_mode['loud_for'] = submission_id
            if current_mode.get('quiet_for') == submission_id:
                current_mode['quiet_for'] = None
            return current_mode

        # 3. Data finished rendering (Page refresh, tab switch, or post-upload parse)
        if trigger == 'metadata-load-signal-store':
            if not load_signal or load_signal == {}:
                return current_mode
                
            # If we explicitly marked this submission as quiet due to a fresh upload 
            # in this active browser session, respect the quiet flag!
            if current_mode.get('quiet_for') == submission_id:
                return current_mode

            # Otherwise (page refresh, or tab switch AFTER clicking save), check the DB.
            # If a row exists, they've been here before -> Go Loud.
            with Session(postgres_engine) as session:
                oads_id = get_oads_metadata_id(session, submission_id)
                if oads_id is not None:
                    has_saved = session.execute(
                        select(NetcdfGlobalAttributes.id)
                        .where(NetcdfGlobalAttributes.oads_metadata_id == oads_id)
                    ).scalar_one_or_none()
                    
                    if has_saved is not None:
                        current_mode['loud_for'] = submission_id
                        return current_mode

        return current_mode

    @app.callback(
        Output('metadata-changes-title', 'children'),
        Output('metadata-changes-count-changed', 'children'),
        Output('metadata-changes-count-added', 'children'),
        Output('metadata-changes-count-removed', 'children'),
        Input('metadata-diff-store', 'data'),
        prevent_initial_call=True
    )
    def update_changes_bar(diff):
        if not diff:
            raise PreventUpdate

        counts = summarize_diff_counts(diff)
        total = counts['changed'] + counts['added'] + counts['removed']
        title = f"{total} change{'s' if total != 1 else ''} since import" if total else "No changes since import"
        history = diff.get("file_history") or []
        if len(history) > 1:
            title = f"{title} · {len(history)} file versions"

        return title, str(counts['changed']), str(counts['added']), str(counts['removed'])

    @app.callback(
        Output('metadata-changes-ledger', 'style'),
        Output('metadata-changes-chevron', 'style'),
        Input('metadata-changes-bar', 'n_clicks'),
        State('metadata-changes-ledger', 'style'),
        prevent_initial_call=True
    )
    def toggle_changes_ledger(n_clicks, current_style):
        is_open = current_style.get('display') != 'none'
        new_display = 'none' if is_open else 'block'
        return (
            {**current_style, 'display': new_display},
            {'color': '#666', 'fontSize': '10px', 'transform': 'none' if is_open else 'rotate(90deg)'},
        )

    @app.callback(
        Output('metadata-changes-ledger', 'children'),
        Input('metadata-diff-store', 'data'),
        prevent_initial_call=True
    )
    def update_changes_ledger(diff):
        if not diff:
            raise PreventUpdate
        return build_ledger_children(diff)

    @app.callback(
        Output({'type': 'sidebar-tab-count', 'index': ALL}, 'children'),
        Output({'type': 'sidebar-tab-count', 'index': ALL}, 'style'),
        Output({'type': 'sidebar-tab-warning-count', 'index': ALL}, 'children'),
        Output({'type': 'sidebar-tab-warning-count', 'index': ALL}, 'style'),
        Input('metadata-problems-store', 'data'),
        Input('metadata-validation-mode', 'data'),
        Input('current-submission', 'data'),
        prevent_initial_call=True
    )
    def update_sidebar_counts(problems, mode, submission_id):
        loud = bool(submission_id) and (mode or {}).get('loud_for') == submission_id
        problems = [
            p for p in (problems or [])
            if p.get('_submission_id') in (None, submission_id)
        ]
        all_problems = problems or []
        counted_errors = all_problems
        #counted_errors = (
        #    all_problems
        #    if loud
        #    else [p for p in all_problems if p['kind'] == 'missing']
        #)

        error_counts = {}
        for p in counted_errors:
            if p['severity'] != 'error':
                continue
            error_counts[p['scope']] = error_counts.get(p['scope'], 0) + 1

        warning_counts = {}
        for p in all_problems:
            if p['severity'] != 'warning':
                continue
            warning_counts[p['scope']] = warning_counts.get(p['scope'], 0) + 1

        error_children, error_styles = [], []
        for match in ctx.outputs_list[0]:
            n = error_counts.get(_SCOPE_BY_TAB.get(match['id']['index']), 0)
            error_children.append(str(n) if n else [])
            error_styles.append(_COUNT_STYLE if n else {'display': 'none'})

        warning_children, warning_styles = [], []
        for match in ctx.outputs_list[2]:
            n = warning_counts.get(_SCOPE_BY_TAB.get(match['id']['index']), 0)
            warning_children.append(str(n) if n else [])
            warning_styles.append(_WARNING_COUNT_STYLE if n else {'display': 'none'})

        return error_children, error_styles, warning_children, warning_styles