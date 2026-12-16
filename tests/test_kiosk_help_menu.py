"""Tests for the Kiosk (read-only) install's Help menu.

Kiosk installs previously got no menu bar at all (main.py only called
setup_menu() when readonly_mode was False). Kiosk now gets a Help-only menu
bar via setup_kiosk_help_menu(), with every Help action except Run Setup
Wizard — Kiosk never ships the OOBE wizard module, so that action would
have nothing to launch (see main.py's _apply_kiosk_dirs_override docstring).
"""

import os

import pytest

pytest.importorskip("PyQt6")

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PyQt6.QtWidgets import QApplication  # noqa: E402

import main  # noqa: E402


@pytest.fixture(scope="module")
def qapp():
    app = QApplication.instance() or QApplication([])
    yield app


def _make_window(tmp_path, monkeypatch, *, readonly: bool):
    monkeypatch.setattr(main, 'get_config_dir', lambda: tmp_path)
    monkeypatch.setattr(main, '_is_readonly_install', lambda: readonly)
    return main.JobDocsMainWindow()


def _menu_titles(window) -> list[str]:
    menubar = window.menuBar()
    return [action.text().replace('&', '') for action in menubar.actions()]


def _help_menu(window):
    menubar = window.menuBar()
    for action in menubar.actions():
        if action.text().replace('&', '') == 'Help':
            return action.menu()
    raise AssertionError("no Help menu found")


class TestKioskHelpMenu:
    def test_kiosk_gets_only_a_help_menu(self, qapp, tmp_path, monkeypatch):
        win = _make_window(tmp_path, monkeypatch, readonly=True)

        assert _menu_titles(win) == ['Help']

    def test_kiosk_help_menu_has_no_run_setup_wizard(self, qapp, tmp_path, monkeypatch):
        win = _make_window(tmp_path, monkeypatch, readonly=True)

        help_actions = [a.text().replace('&', '') for a in _help_menu(win).actions() if a.text()]

        assert not any('Run Setup Wizard' in text for text in help_actions)

    def test_kiosk_help_menu_keeps_other_actions(self, qapp, tmp_path, monkeypatch):
        win = _make_window(tmp_path, monkeypatch, readonly=True)

        help_actions = [a.text().replace('&', '') for a in _help_menu(win).actions() if a.text()]

        assert any('Check for' in text and 'Updates' in text for text in help_actions)
        assert any('Re-enable Update' in text for text in help_actions)
        assert any(text == 'About' for text in help_actions)

    def test_full_install_still_gets_file_tools_and_help_menus(self, qapp, tmp_path, monkeypatch):
        win = _make_window(tmp_path, monkeypatch, readonly=False)

        titles = _menu_titles(win)
        assert 'File' in titles
        assert 'Help' in titles

        help_actions = [a.text().replace('&', '') for a in _help_menu(win).actions() if a.text()]
        assert any('Run Setup Wizard' in text for text in help_actions)
