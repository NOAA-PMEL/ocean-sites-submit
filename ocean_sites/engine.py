from portal_core.engine import PortalEngine
from ocean_sites.layouts import changes_bar, modal_header
from ocean_sites.utils.variable_types import get_dataset_var_colors
from dash import dcc

class Engine(PortalEngine):

    name = "ocean_sites"

    def metadata_tabs(self):
        return [
            {"id": "about_this_file", "label": "Global Attributes", "icon":"🗃️"},
            {"id": "data_variables", "label": "Variables", "icon": "🏷️"}
        ]

    def modal_header_extras(self):
        return [modal_header.create_modal_filename_badge()]

    def modal_after_header(self):
        return [changes_bar.create_changes_bar(), changes_bar.create_changes_ledger()]

    def sidebar_tab_extras(self, tab):
        return [changes_bar.create_tab_count_badge(tab)]

    def preview_var_colors(self, filepath: str) -> dict[str, str]:
        return get_dataset_var_colors(filepath)

    def app_stores(self):
        return [
            dcc.Store(id='parsed-data-store'), # can be used to store any parsed data 
            dcc.Store(id='metadata-load-signal-store'), # Used to load and render metatadata from db upon metadata modal opening,=.
            dcc.Store(id='edited-parsed-data-store'), # used to store edited metadata (from the og parsed data). 
            dcc.Store(id='original-parsed-data-store'), # used to pull in the original metadata to make comparisons to updated metadata
            dcc.Store(id='metadata-diff-store'), # For storing the difference between the uploaded metadata and what's been edited
            dcc.Store(id='metadata-problems-store', data=[]), # Used to store validation problems in the metadata
            dcc.Store(id='metadata-validation-mode', data={}),
            dcc.Store(id='ocean-sites-download-nc-store'),
            dcc.Download(id='ocean-sites-nc-download'),
            dcc.Store(id='ocean-sites-pending-export-store'),
            dcc.Interval(
                id='ocean-sites-export-poll-interval',
                interval=1500,
                n_intervals=0,
                disabled=True,
            ),
        ]