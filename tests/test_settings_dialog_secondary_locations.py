"""Tests for the Settings dialog's "Secondary Search Locations (Read-Only)"
group -- the dynamic add/remove list backing the 'secondary_search_locations'
setting Search's _get_secondary_locations()/_find_secondary_matches() read
(see tests/test_search_secondary_locations.py for those).
"""

import os

import pytest

pytest.importorskip("PyQt6")

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PyQt6.QtWidgets import QApplication  # noqa: E402

from core.settings_dialog import SettingsDialog  # noqa: E402


@pytest.fixture(scope="module")
def qapp():
    app = QApplication.instance() or QApplication([])
    yield app


class TestSecondaryLocationRowsLoadFromSettings:
    def test_existing_entries_populate_a_row_each(self, qapp):
        settings = {
            'secondary_search_locations': [
                {'label': 'CAM Files', 'path': r'Z:\CNC DATA\CAM Files'},
                {'label': 'Posted Code', 'path': r'Z:\CNC DATA\Posted Code'},
            ]
        }
        dialog = SettingsDialog(settings)

        assert len(dialog._secondary_location_rows) == 2
        assert dialog._secondary_location_rows[0].label_edit.text() == 'CAM Files'
        assert dialog._secondary_location_rows[0].path_edit.text() == r'Z:\CNC DATA\CAM Files'
        assert dialog._secondary_location_rows[1].path_edit.text() == r'Z:\CNC DATA\Posted Code'

    def test_no_entries_starts_with_no_rows(self, qapp):
        dialog = SettingsDialog({})

        assert dialog._secondary_location_rows == []


class TestAddAndRemoveSecondaryLocationRow:
    def test_add_location_appends_an_empty_row(self, qapp):
        dialog = SettingsDialog({})

        dialog._add_secondary_location_row()

        assert len(dialog._secondary_location_rows) == 1
        assert dialog._secondary_location_rows[0].path_edit.text() == ''

    def test_remove_drops_the_row(self, qapp):
        dialog = SettingsDialog({})
        dialog._add_secondary_location_row('CAM Files', r'Z:\CAM')
        dialog._add_secondary_location_row('Posted Code', r'Z:\Posted')
        row_to_remove = dialog._secondary_location_rows[0]

        dialog._remove_secondary_location_row(row_to_remove)

        assert len(dialog._secondary_location_rows) == 1
        assert dialog._secondary_location_rows[0].path_edit.text() == r'Z:\Posted'


class TestSaveSerializesSecondaryLocations:
    def test_save_collects_label_and_path_from_each_row(self, qapp):
        dialog = SettingsDialog({})
        dialog._add_secondary_location_row('CAM Files', r'Z:\CNC DATA\CAM Files')
        dialog._add_secondary_location_row('Posted Code', r'Z:\CNC DATA\Posted Code')

        dialog.save()

        assert dialog.settings['secondary_search_locations'] == [
            {'label': 'CAM Files', 'path': r'Z:\CNC DATA\CAM Files'},
            {'label': 'Posted Code', 'path': r'Z:\CNC DATA\Posted Code'},
        ]

    def test_save_skips_rows_with_a_blank_path(self, qapp):
        dialog = SettingsDialog({})
        dialog._add_secondary_location_row('Incomplete', '')
        dialog._add_secondary_location_row('CAM Files', r'Z:\CAM')

        dialog.save()

        assert dialog.settings['secondary_search_locations'] == [
            {'label': 'CAM Files', 'path': r'Z:\CAM'},
        ]

    def test_save_defaults_blank_label_to_path_basename(self, qapp):
        # Forward slash, not backslash: os.path.basename() only splits on
        # '\\' on Windows (ntpath), not on POSIX (CI's "Tests" job runs on
        # ubuntu-latest) -- '/' splits correctly on both (CODING_NOTES: CI
        # / GitHub Actions, on Windows-only path literals in portable tests).
        dialog = SettingsDialog({})
        dialog._add_secondary_location_row('', 'Z:/CNC DATA/Posted Code')

        dialog.save()

        assert dialog.settings['secondary_search_locations'] == [
            {'label': 'Posted Code', 'path': 'Z:/CNC DATA/Posted Code'},
        ]

    def test_save_round_trips_existing_settings_unchanged(self, qapp):
        settings = {
            'secondary_search_locations': [
                {'label': 'CAM Files', 'path': r'Z:\CNC DATA\CAM Files'},
            ]
        }
        dialog = SettingsDialog(settings)

        dialog.save()

        assert dialog.settings['secondary_search_locations'] == [
            {'label': 'CAM Files', 'path': r'Z:\CNC DATA\CAM Files'},
        ]

    def test_save_strips_a_quote_wrapped_pasted_path(self, qapp):
        """Windows Explorer's "Copy as path" wraps a multi-word path in
        double quotes -- store the clean path, not the literal quotes
        (user report, PR #367 follow-up)."""
        dialog = SettingsDialog({})
        dialog._add_secondary_location_row('Posted Code', '"Z:\\CNC DATA\\Posted Code"')

        dialog.save()

        assert dialog.settings['secondary_search_locations'] == [
            {'label': 'Posted Code', 'path': 'Z:\\CNC DATA\\Posted Code'},
        ]

    def test_save_converts_a_file_uri_pasted_path(self, qapp):
        """A folder dragged from a browser can paste as a file:// URI
        instead of a plain path (user report, PR #367 follow-up)."""
        dialog = SettingsDialog({})
        dialog._add_secondary_location_row('CAM Files', 'file:///Z:/CNC DATA/CAM Files')

        dialog.save()

        assert dialog.settings['secondary_search_locations'] == [
            {'label': 'CAM Files', 'path': 'Z:/CNC DATA/CAM Files'},
        ]
