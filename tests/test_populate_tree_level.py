"""Tests for SearchModule._populate_tree_level()'s os.scandir()-based
listing -- correctness coverage for the rewrite from os.listdir() +
per-entry os.path.isdir()/GetFileAttributesW (each a separate network
round trip per entry on a mapped drive) to os.scandir(), which reuses the
stat info the directory read already returned. Measured on a real 371-file
customer blueprint folder: ~2s -> ~1ms for selecting that search result
(user report). Reparse-point/permitted-roots coverage lives in
test_search_readonly.py; this file covers hidden-file filtering and
sort/placeholder behavior, unaffected by readonly_mode.
"""

import ctypes
import os
import platform

import pytest
from PyQt6.QtCore import Qt
from PyQt6.QtWidgets import QApplication, QTreeWidget

from core.app_context import AppContext
from modules.search.module import SearchModule

_QAPP = QApplication.instance() or QApplication([])


def _context(settings=None) -> AppContext:
    return AppContext(
        settings=settings or {},
        history={},
        config_dir=None,
        save_settings_callback=lambda: None,
        save_history_callback=lambda: None,
        log_message_callback=lambda *a: None,
        show_error_callback=lambda *a: None,
        show_info_callback=lambda *a: None,
        get_customer_list_callback=lambda: [],
        add_to_history_callback=lambda *a: None,
        readonly_mode=False,
    )


def _make_module() -> SearchModule:
    module = SearchModule()
    module._app_context = _context()
    module._widget = None
    return module


class TestPopulateTreeLevelHiddenFiles:
    def test_dotfile_is_excluded(self, tmp_path):
        (tmp_path / '.hidden_dotfile').write_text('x')
        (tmp_path / 'visible.txt').write_text('x')
        module = _make_module()
        tree = QTreeWidget()

        module._populate_tree_level(tree.invisibleRootItem(), str(tmp_path))

        root = tree.invisibleRootItem()
        names = [root.child(i).text(0) for i in range(root.childCount())]
        assert names == ['visible.txt']

    def test_windows_hidden_attribute_is_excluded(self, tmp_path):
        if platform.system() != 'Windows':
            pytest.skip("Windows hidden file attribute")
        hidden_file = tmp_path / 'secret.txt'
        hidden_file.write_text('x')
        visible_file = tmp_path / 'visible.txt'
        visible_file.write_text('x')
        FILE_ATTRIBUTE_HIDDEN = 0x2
        assert ctypes.windll.kernel32.SetFileAttributesW(str(hidden_file), FILE_ATTRIBUTE_HIDDEN)

        module = _make_module()
        tree = QTreeWidget()

        module._populate_tree_level(tree.invisibleRootItem(), str(tmp_path))

        root = tree.invisibleRootItem()
        names = [root.child(i).text(0) for i in range(root.childCount())]
        assert names == ['visible.txt']


class TestPopulateTreeLevelSortAndPlaceholder:
    def test_directories_sort_before_files_then_alphabetically(self, tmp_path):
        (tmp_path / 'zebra.txt').write_text('x')
        (tmp_path / 'apple.txt').write_text('x')
        (tmp_path / 'Bravo_dir').mkdir()
        (tmp_path / 'alpha_dir').mkdir()
        module = _make_module()
        tree = QTreeWidget()

        module._populate_tree_level(tree.invisibleRootItem(), str(tmp_path))

        root = tree.invisibleRootItem()
        names = [root.child(i).text(0) for i in range(root.childCount())]
        assert names == ['alpha_dir', 'Bravo_dir', 'apple.txt', 'zebra.txt']

    def test_directory_gets_an_expand_placeholder_file_does_not(self, tmp_path):
        (tmp_path / 'a_dir').mkdir()
        (tmp_path / 'a_file.txt').write_text('x')
        module = _make_module()
        tree = QTreeWidget()

        module._populate_tree_level(tree.invisibleRootItem(), str(tmp_path))

        root = tree.invisibleRootItem()
        by_name = {root.child(i).text(0): root.child(i) for i in range(root.childCount())}
        assert by_name['a_dir'].childCount() == 1
        assert by_name['a_dir'].child(0).data(0, module._PLACEHOLDER_ROLE) is True
        assert by_name['a_file.txt'].childCount() == 0

    def test_item_path_data_round_trips(self, tmp_path):
        target = tmp_path / 'a_file.txt'
        target.write_text('x')
        module = _make_module()
        tree = QTreeWidget()

        module._populate_tree_level(tree.invisibleRootItem(), str(tmp_path))

        root = tree.invisibleRootItem()
        item = root.child(0)
        assert item.data(0, Qt.ItemDataRole.UserRole) == str(target)

    def test_missing_directory_yields_no_items_without_raising(self, tmp_path):
        module = _make_module()
        tree = QTreeWidget()

        module._populate_tree_level(tree.invisibleRootItem(), str(tmp_path / 'does_not_exist'))

        assert tree.invisibleRootItem().childCount() == 0


class TestPopulateTreeLevelPerformance:
    """Not a timing assertion (flaky by nature) -- proves scandir() is
    actually used, not a lingering os.listdir()/os.path.isdir() path, by
    failing if either of the old per-entry stat calls is reached at all."""

    def test_does_not_call_os_path_isdir_or_listdir(self, tmp_path, monkeypatch):
        (tmp_path / 'a_dir').mkdir()
        (tmp_path / 'a_file.txt').write_text('x')

        def _fail(*_args, **_kwargs):
            raise AssertionError("must use os.scandir(), not os.listdir()/os.path.isdir() per entry")

        monkeypatch.setattr(os, 'listdir', _fail)
        monkeypatch.setattr(os.path, 'isdir', _fail)

        module = _make_module()
        tree = QTreeWidget()
        module._populate_tree_level(tree.invisibleRootItem(), str(tmp_path))

        assert tree.invisibleRootItem().childCount() == 2
