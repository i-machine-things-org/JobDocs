"""Tests for Search's secondary search locations -- extra, admin-configured
read-only reference folders (e.g. CAM Files, Posted Code) searched by a
job's drawing/part number for the newest matching file. Covers
_get_secondary_locations(), _find_secondary_matches(), their merge into
_on_result_selected()'s Job Contents tree, _is_within_permitted_roots()
picking them up, and that the one write-capable context menu action
("Blueprints Path") is withheld for a secondary-location match -- it
hard-links the file, and these locations are strictly read-only (never
indexed, linked, or copied).
"""

import os
import sqlite3
import time
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from unittest.mock import MagicMock, patch

from PyQt6.QtCore import Qt
from PyQt6.QtWidgets import QApplication, QTreeWidget, QTreeWidgetItem

from core.app_context import AppContext
from modules.search.module import SearchModule, _extract_dashed_tokens

_QAPP = QApplication.instance() or QApplication([])


@contextmanager
def _patched_search_module_global(name: str, **mock_kwargs):
    """patch.dict on a name in modules.search.module's own globals, not
    patch('modules.search.module.<name>') -- see test_search_readonly.py's
    identical helper for why: dev-mode dynamic plugin loading can register
    a second, distinct module object under the same dotted name, and
    sys.modules may hold that copy instead of the one SearchModule's
    methods actually read from. Patching the function's own __globals__
    dict is correct regardless of which module object sys.modules
    currently holds."""
    mock = MagicMock(**mock_kwargs)
    with patch.dict(SearchModule._open_item_externally.__globals__, {name: mock}):
        yield mock


def _context(tmp_path: Path, settings: dict, *, readonly_mode: bool = False) -> AppContext:
    return AppContext(
        settings=settings,
        history={},
        config_dir=tmp_path,
        save_settings_callback=MagicMock(),
        save_history_callback=MagicMock(),
        log_message_callback=MagicMock(),
        show_error_callback=MagicMock(),
        show_info_callback=MagicMock(),
        get_customer_list_callback=MagicMock(return_value=[]),
        add_to_history_callback=MagicMock(),
        readonly_mode=readonly_mode,
    )


def _make_bare_module(app_context: AppContext) -> SearchModule:
    module = SearchModule()
    module._app_context = app_context
    module._widget = None
    return module


class TestGetSecondaryLocations:
    def test_filters_to_existing_dirs_and_keeps_configured_label(self, tmp_path):
        cam_dir = tmp_path / 'CAM Files'
        cam_dir.mkdir()
        settings = {
            'secondary_search_locations': [
                {'label': 'CAM Files', 'path': str(cam_dir)},
                {'label': 'Missing', 'path': str(tmp_path / 'Posted Code')},
            ]
        }
        module = _make_bare_module(_context(tmp_path, settings))

        assert module._get_secondary_locations() == [('CAM Files', str(cam_dir))]

    def test_blank_label_defaults_to_path_basename(self, tmp_path):
        posted_dir = tmp_path / 'Posted Code'
        posted_dir.mkdir()
        settings = {'secondary_search_locations': [{'label': '', 'path': str(posted_dir)}]}
        module = _make_bare_module(_context(tmp_path, settings))

        assert module._get_secondary_locations() == [('Posted Code', str(posted_dir))]

    def test_no_setting_returns_empty(self, tmp_path):
        module = _make_bare_module(_context(tmp_path, {}))

        assert module._get_secondary_locations() == []


class TestFindSecondaryMatches:
    def _write(self, path: Path, content: str, age_seconds: float):
        path.write_text(content)
        now = time.time()
        os.utime(path, (now - age_seconds, now - age_seconds))

    def test_picks_newest_matching_file_per_location(self, tmp_path):
        cam_dir = tmp_path / 'CAM Files'
        cam_dir.mkdir()
        self._write(cam_dir / '27173_RevA.nc', 'old', age_seconds=100)
        self._write(cam_dir / '27173_RevB.nc', 'new', age_seconds=0)
        self._write(cam_dir / '99999_Other.nc', 'unrelated', age_seconds=0)
        settings = {'secondary_search_locations': [{'label': 'CAM Files', 'path': str(cam_dir)}]}
        module = _make_bare_module(_context(tmp_path, settings))

        matches = module._find_secondary_matches(['27173'])

        assert matches == [('CAM Files', str(cam_dir / '27173_RevB.nc'))]

    def test_matches_case_insensitively(self, tmp_path):
        cam_dir = tmp_path / 'CAM Files'
        cam_dir.mkdir()
        (cam_dir / 'dwg-a.nc').write_text('x')
        settings = {'secondary_search_locations': [{'label': 'CAM Files', 'path': str(cam_dir)}]}
        module = _make_bare_module(_context(tmp_path, settings))

        matches = module._find_secondary_matches(['DWG-A'])

        assert matches == [('CAM Files', str(cam_dir / 'dwg-a.nc'))]

    def test_matches_against_any_of_multiple_drawings(self, tmp_path):
        cam_dir = tmp_path / 'CAM Files'
        cam_dir.mkdir()
        (cam_dir / 'DWG-B.nc').write_text('x')
        settings = {'secondary_search_locations': [{'label': 'CAM Files', 'path': str(cam_dir)}]}
        module = _make_bare_module(_context(tmp_path, settings))

        matches = module._find_secondary_matches(['DWG-A', 'DWG-B'])

        assert matches == [('CAM Files', str(cam_dir / 'DWG-B.nc'))]

    def test_no_match_omits_the_location_entirely(self, tmp_path):
        cam_dir = tmp_path / 'CAM Files'
        cam_dir.mkdir()
        (cam_dir / 'unrelated.nc').write_text('x')
        settings = {'secondary_search_locations': [{'label': 'CAM Files', 'path': str(cam_dir)}]}
        module = _make_bare_module(_context(tmp_path, settings))

        assert module._find_secondary_matches(['27173']) == []

    def test_subdirectory_named_like_the_drawing_is_not_a_match(self, tmp_path):
        """A filename filter over a directory listing must also check
        isfile() (CODING_NOTES: File & Directory Operations) -- a
        directory named after the drawing number must not be returned."""
        cam_dir = tmp_path / 'CAM Files'
        cam_dir.mkdir()
        (cam_dir / '27173_folder').mkdir()
        settings = {'secondary_search_locations': [{'label': 'CAM Files', 'path': str(cam_dir)}]}
        module = _make_bare_module(_context(tmp_path, settings))

        assert module._find_secondary_matches(['27173']) == []

    def test_finds_matches_nested_in_subfolders(self, tmp_path):
        """These are real-world CNC shares organized into per-job or
        per-customer subfolders, not flat directories -- a match living
        one or more levels deep must still be found."""
        cam_dir = tmp_path / 'CAM Files'
        nested = cam_dir / 'Acme' / '2026'
        nested.mkdir(parents=True)
        (nested / '27173_RevA.nc').write_text('x')
        settings = {'secondary_search_locations': [{'label': 'CAM Files', 'path': str(cam_dir)}]}
        module = _make_bare_module(_context(tmp_path, settings))

        matches = module._find_secondary_matches(['27173'])

        assert matches == [('CAM Files', str(nested / '27173_RevA.nc'))]

    def test_newest_wins_across_different_subfolder_depths(self, tmp_path):
        cam_dir = tmp_path / 'CAM Files'
        shallow = cam_dir / 'Acme'
        deep = cam_dir / 'Acme' / '2026' / 'Rev2'
        shallow.mkdir(parents=True)
        deep.mkdir(parents=True)
        self._write(shallow / '27173_old.nc', 'old', age_seconds=100)
        self._write(deep / '27173_new.nc', 'new', age_seconds=0)
        settings = {'secondary_search_locations': [{'label': 'CAM Files', 'path': str(cam_dir)}]}
        module = _make_bare_module(_context(tmp_path, settings))

        matches = module._find_secondary_matches(['27173'])

        assert matches == [('CAM Files', str(deep / '27173_new.nc'))]

    def test_blank_or_empty_drawings_short_circuits_without_scanning(self, tmp_path):
        cam_dir = tmp_path / 'CAM Files'
        cam_dir.mkdir()
        (cam_dir / 'anything.nc').write_text('x')
        settings = {'secondary_search_locations': [{'label': 'CAM Files', 'path': str(cam_dir)}]}
        module = _make_bare_module(_context(tmp_path, settings))

        assert module._find_secondary_matches([]) == []
        assert module._find_secondary_matches(['']) == []

    def test_one_bad_location_does_not_abort_the_rest(self, tmp_path):
        """Wrap directory scans in OSError handlers, log and continue
        (CODING_NOTES: File & Directory Operations) -- one bad location
        must not prevent a match in another configured location."""
        missing_dir = tmp_path / 'does_not_exist'
        cam_dir = tmp_path / 'CAM Files'
        cam_dir.mkdir()
        (cam_dir / '27173_RevA.nc').write_text('x')
        module = _make_bare_module(_context(tmp_path, {}))
        # _get_secondary_locations() itself already filters out
        # non-existent dirs via os.path.isdir() -- bypass it here to
        # exercise _find_secondary_matches()'s own OSError guard directly
        # (e.g. a dir removed between the isdir() check and the scan).
        module._get_secondary_locations = MagicMock(return_value=[
            ('Missing', str(missing_dir)), ('CAM Files', str(cam_dir)),
        ])

        matches = module._find_secondary_matches(['27173'])

        assert matches == [('CAM Files', str(cam_dir / '27173_RevA.nc'))]


class TestOnResultSelectedMergesSecondaryMatches:
    def _module_with_result(self, tmp_path, settings, drawings, job_path=None):
        module = _make_bare_module(_context(tmp_path, settings))
        module.folder_tree = QTreeWidget()
        module.file_preview = None
        if job_path is None:
            job_path = tmp_path / 'job'
            job_path.mkdir()
        module.search_results = [{
            'path': str(job_path), 'drawings': drawings, 'customer': 'Acme', 'job_number': '1',
        }]
        return module

    def test_secondary_match_added_as_bracketed_top_level_item(self, tmp_path):
        cam_dir = tmp_path / 'CAM Files'
        cam_dir.mkdir()
        (cam_dir / '27173_RevA.nc').write_text('x')
        settings = {'secondary_search_locations': [{'label': 'CAM Files', 'path': str(cam_dir)}]}
        module = self._module_with_result(tmp_path, settings, ['27173'])

        module._on_result_selected(0)

        root = module.folder_tree.invisibleRootItem()
        names = [root.child(i).text(0) for i in range(root.childCount())]
        assert '[CAM Files] 27173_RevA.nc' in names

    def test_secondary_match_item_carries_path_and_role(self, tmp_path):
        cam_dir = tmp_path / 'CAM Files'
        cam_dir.mkdir()
        match_file = cam_dir / '27173_RevA.nc'
        match_file.write_text('x')
        settings = {'secondary_search_locations': [{'label': 'CAM Files', 'path': str(cam_dir)}]}
        module = self._module_with_result(tmp_path, settings, ['27173'])

        module._on_result_selected(0)

        root = module.folder_tree.invisibleRootItem()
        secondary_items = [
            root.child(i) for i in range(root.childCount())
            if root.child(i).data(0, SearchModule._SECONDARY_MATCH_ROLE)
        ]
        assert len(secondary_items) == 1
        assert secondary_items[0].data(0, Qt.ItemDataRole.UserRole) == str(match_file)

    def test_ordinary_job_folder_entries_are_not_flagged_as_secondary(self, tmp_path):
        job_path = tmp_path / 'job'
        job_path.mkdir()
        (job_path / 'quote.pdf').write_text('x')
        module = self._module_with_result(tmp_path, {}, ['27173'], job_path=job_path)

        module._on_result_selected(0)

        root = module.folder_tree.invisibleRootItem()
        assert root.childCount() == 1
        assert root.child(0).data(0, SearchModule._SECONDARY_MATCH_ROLE) is None

    def test_secondary_matches_still_shown_when_job_folder_is_missing(self, tmp_path):
        cam_dir = tmp_path / 'CAM Files'
        cam_dir.mkdir()
        (cam_dir / '27173_RevA.nc').write_text('x')
        settings = {'secondary_search_locations': [{'label': 'CAM Files', 'path': str(cam_dir)}]}
        module = self._module_with_result(
            tmp_path, settings, ['27173'], job_path=tmp_path / 'missing_job'
        )

        module._on_result_selected(0)

        root = module.folder_tree.invisibleRootItem()
        names = [root.child(i).text(0) for i in range(root.childCount())]
        assert '(folder not found)' in names
        assert '[CAM Files] 27173_RevA.nc' in names


class TestOnResultSelectedFallsBackToSearchTermWithNoRow:
    """A part/drawing number typed into Search with no matching (or no
    currently Active) JobBOSS job has zero rows to select at all --
    itemSelectionChanged never fires, so the only way a secondary-location
    match still surfaces is by also matching against the raw search term,
    not just a selected row's own drawings (user report, PR #367
    follow-up: searching "50-02126" against a share containing that exact
    file found nothing because the search itself returned 0 job results)."""

    def _module(self, tmp_path, settings, search_term=''):
        module = _make_bare_module(_context(tmp_path, settings))
        module.folder_tree = QTreeWidget()
        module.file_preview = None
        module.search_results = []
        module._last_search_term = search_term
        return module

    def test_matches_the_search_term_when_no_row_is_selected(self, tmp_path):
        cam_dir = tmp_path / 'CAM Files'
        cam_dir.mkdir()
        (cam_dir / '50-02126 Rev A.mcam').write_text('x')
        settings = {'secondary_search_locations': [{'label': 'CAM Files', 'path': str(cam_dir)}]}
        module = self._module(tmp_path, settings, search_term='50-02126')

        module._on_result_selected(-1)

        root = module.folder_tree.invisibleRootItem()
        names = [root.child(i).text(0) for i in range(root.childCount())]
        assert '[CAM Files] 50-02126 Rev A.mcam' in names
        assert '(folder not found)' not in names, \
            "no result exists to select at all -- don't show a 'not found' placeholder for it"

    def test_no_search_term_and_no_row_shows_nothing(self, tmp_path):
        cam_dir = tmp_path / 'CAM Files'
        cam_dir.mkdir()
        (cam_dir / 'anything.mcam').write_text('x')
        settings = {'secondary_search_locations': [{'label': 'CAM Files', 'path': str(cam_dir)}]}
        module = self._module(tmp_path, settings, search_term='')

        module._on_result_selected(-1)

        assert module.folder_tree.invisibleRootItem().childCount() == 0

    def test_selected_row_still_combines_its_own_drawings_with_the_search_term(self, tmp_path):
        """The search term and the selected row's drawings are both fed
        in -- searching by customer name (term doesn't match any CAM
        filename) must not regress a job whose own drawing number does."""
        cam_dir = tmp_path / 'CAM Files'
        cam_dir.mkdir()
        (cam_dir / 'DWG-42.mcam').write_text('x')
        settings = {'secondary_search_locations': [{'label': 'CAM Files', 'path': str(cam_dir)}]}
        module = self._module(tmp_path, settings, search_term='acme')
        job_path = tmp_path / 'job'
        job_path.mkdir()
        module.search_results = [{
            'path': str(job_path), 'drawings': ['DWG-42'], 'customer': 'Acme', 'job_number': '1',
        }]

        module._on_result_selected(0)

        root = module.folder_tree.invisibleRootItem()
        names = [root.child(i).text(0) for i in range(root.childCount())]
        assert '[CAM Files] DWG-42.mcam' in names


class TestIsWithinPermittedRootsIncludesSecondaryLocations:
    def test_secondary_location_file_is_permitted(self, tmp_path):
        cam_dir = tmp_path / 'CAM Files'
        cam_dir.mkdir()
        match_file = cam_dir / '27173_RevA.nc'
        match_file.write_text('x')
        settings = {'secondary_search_locations': [{'label': 'CAM Files', 'path': str(cam_dir)}]}
        module = _make_bare_module(_context(tmp_path, settings, readonly_mode=True))

        assert module._is_within_permitted_roots(str(match_file)) is True

    def test_file_outside_every_configured_root_is_not_permitted(self, tmp_path):
        cam_dir = tmp_path / 'CAM Files'
        cam_dir.mkdir()
        settings = {'secondary_search_locations': [{'label': 'CAM Files', 'path': str(cam_dir)}]}
        module = _make_bare_module(_context(tmp_path, settings, readonly_mode=True))
        outside_file = tmp_path / 'elsewhere' / 'file.nc'
        outside_file.parent.mkdir()
        outside_file.write_text('x')

        assert module._is_within_permitted_roots(str(outside_file)) is False


class TestSecondaryMatchContextMenuWithholdsBlueprintsPath:
    """"Blueprints Path" hard-links the right-clicked file into the
    blueprints folder -- the one write-capable action reachable from the
    Job Contents panel's context menu. A secondary-location match must
    never offer it, since those locations are strictly read-only.

    folder_tree is a MagicMock here, not a real QTreeWidget: calling
    _show_file_context_menu() for real would reach
    self.folder_tree.viewport().mapToGlobal(pos), which needs a live native
    window handle. That's harmless in isolation, but blows up once this
    process has already created a few hundred other Qt widgets earlier in
    a full-suite run -- confirmed by bisection: this test passes alone or
    in this file alone, but hangs specifically when run after the rest of
    tests/ in one pytest session. Mocking the tree sidesteps real window
    creation entirely, which is all this test needs anyway -- it only
    checks which action labels _show_file_context_menu() adds to its menu.
    """

    def _item(self, path: str, *, secondary: bool) -> QTreeWidgetItem:
        item = QTreeWidgetItem([os.path.basename(path)])
        item.setData(0, Qt.ItemDataRole.UserRole, path)
        if secondary:
            item.setData(0, SearchModule._SECONDARY_MATCH_ROLE, True)
        return item

    def _action_labels(self, module: SearchModule, item: QTreeWidgetItem) -> list:
        module.folder_tree = MagicMock()
        module.folder_tree.itemAt.return_value = item
        with _patched_search_module_global('QMenu') as mock_menu_cls:
            mock_menu = mock_menu_cls.return_value
            mock_menu.addAction.return_value = MagicMock()
            module._show_file_context_menu(None)
        return [call.args[0] for call in mock_menu.addAction.call_args_list]

    def test_blueprints_path_omitted_for_secondary_match(self, tmp_path):
        a_file = tmp_path / 'match.nc'
        a_file.write_text('x')
        module = _make_bare_module(_context(tmp_path, {}, readonly_mode=False))
        item = self._item(str(a_file), secondary=True)

        labels = self._action_labels(module, item)

        assert 'Blueprints Path' not in labels

    def test_blueprints_path_still_offered_for_an_ordinary_job_file(self, tmp_path):
        a_file = tmp_path / 'drawing.pdf'
        a_file.write_text('x')
        module = _make_bare_module(_context(tmp_path, {}, readonly_mode=False))
        item = self._item(str(a_file), secondary=False)

        labels = self._action_labels(module, item)

        assert 'Blueprints Path' in labels


class TestSearchFromIndexRefreshesSecondaryMatchesWithNoSelection:
    """_search_from_index()'s own _apply_sort() call never restores a
    selection (it's always a fresh search there) -- itemSelectionChanged
    doesn't fire on its own, so without an explicit refresh a secondary-
    location match for the typed term would never appear even when the
    index *does* find job results, exactly like the zero-result case
    (user report, PR #367 follow-up)."""

    def _module(self, tmp_path, settings):
        module = _make_bare_module(_context(tmp_path, settings))
        module.folder_tree = QTreeWidget()
        module.file_preview = None
        module.search_table = MagicMock()
        module.search_table.currentRow.return_value = -1
        module.search_status_label = MagicMock()
        module._active_job_filter = None
        return module

    def test_success_path_still_shows_a_secondary_match_for_the_term(self, tmp_path):
        cam_dir = tmp_path / 'CAM Files'
        cam_dir.mkdir()
        (cam_dir / '50-02126 Rev A.mcam').write_text('x')
        settings = {'secondary_search_locations': [{'label': 'CAM Files', 'path': str(cam_dir)}]}
        module = self._module(tmp_path, settings)
        # _execute_search() (the only real caller) always sets this before
        # calling _search_from_index() -- set it directly here since the
        # test calls _search_from_index() on its own.
        module._last_search_term = '50-02126'
        module._index = MagicMock()
        module._index.search_jobs.return_value = [
            {'date': datetime(2026, 1, 1), 'customer': 'Acme', 'job_number': '1001',
             'po_number': '', 'description': '', 'drawings': [], 'path': str(tmp_path / 'job')},
        ]
        module._index.search_quotes.return_value = []
        # Force the secondary-location lookup's own fallback path (not
        # under test here -- see TestFindSecondaryMatchInIndex below for
        # that) so this test exercises the real file on disk rather than
        # a MagicMock's own truthy default return value.
        module._index.is_secondary_root_indexed.return_value = False

        result = module._search_from_index('50-02126', True, True, True, True, False)

        assert result is True
        root = module.folder_tree.invisibleRootItem()
        names = [root.child(i).text(0) for i in range(root.childCount())]
        assert '[CAM Files] 50-02126 Rev A.mcam' in names


class TestFindSecondaryMatchInIndex:
    """_find_secondary_match_in_index() is the fast path _find_secondary_matches()
    tries first -- only trusted when is_secondary_root_indexed() confirms
    the root has been indexed at all (a cheap existence check, not a live
    staleness re-verification -- see that method's own docstring for why).
    "never indexed" and "confirmed no match" must both fall through to a
    live scan, not just the latter."""

    def test_uses_the_index_when_root_is_indexed(self, tmp_path):
        module = _make_bare_module(_context(tmp_path, {}))
        module._index = MagicMock()
        module._index.is_secondary_root_indexed.return_value = True
        module._index.find_secondary_file.return_value = '/indexed/match.nc'

        result = module._find_secondary_match_in_index(['27173'], '/some/root')

        assert result == '/indexed/match.nc'
        module._index.find_secondary_file.assert_called_once_with(['27173'], '/some/root')

    def test_returns_none_when_root_is_not_indexed(self, tmp_path):
        module = _make_bare_module(_context(tmp_path, {}))
        module._index = MagicMock()
        module._index.is_secondary_root_indexed.return_value = False

        result = module._find_secondary_match_in_index(['27173'], '/some/root')

        assert result is None
        module._index.find_secondary_file.assert_not_called()

    def test_returns_none_when_index_is_unavailable(self, tmp_path):
        module = _make_bare_module(_context(tmp_path, {}))
        module._index = None

        assert module._find_secondary_match_in_index(['27173'], '/some/root') is None

    def test_returns_none_on_query_failure_instead_of_raising(self, tmp_path):
        module = _make_bare_module(_context(tmp_path, {}))
        module._index = MagicMock()
        module._index.is_secondary_root_indexed.side_effect = sqlite3.Error("database is locked")

        assert module._find_secondary_match_in_index(['27173'], '/some/root') is None


class TestFindSecondaryMatchesUsesIndexWhenAvailable:
    def test_uses_indexed_result_instead_of_scanning_disk(self, tmp_path):
        """The configured root exists (so _get_secondary_locations() keeps
        it) but is otherwise empty -- a live-scan fallback would find
        nothing here, so a returned match proves the (mocked) indexed
        path was actually taken, not the live scan."""
        settings = {'secondary_search_locations': [{'label': 'CAM Files', 'path': str(tmp_path)}]}
        module = _make_bare_module(_context(tmp_path, settings))
        module._index = MagicMock()
        module._index.is_secondary_root_indexed.return_value = True
        module._index.find_secondary_file.return_value = str(tmp_path / 'indexed_only.mcam')

        matches = module._find_secondary_matches(['27173'])

        assert matches == [('CAM Files', str(tmp_path / 'indexed_only.mcam'))]

    def test_falls_back_to_live_scan_when_root_not_indexed(self, tmp_path):
        cam_dir = tmp_path / 'CAM Files'
        cam_dir.mkdir()
        (cam_dir / '27173_RevA.nc').write_text('x')
        settings = {'secondary_search_locations': [{'label': 'CAM Files', 'path': str(cam_dir)}]}
        module = _make_bare_module(_context(tmp_path, settings))
        module._index = MagicMock()
        module._index.is_secondary_root_indexed.return_value = False

        matches = module._find_secondary_matches(['27173'])

        assert matches == [('CAM Files', str(cam_dir / '27173_RevA.nc'))]
        module._index.find_secondary_file.assert_not_called()


class TestExtractDashedTokens:
    """core.search_index._parse_job_folder()'s drawings extraction only
    fires when the folder name itself encodes a drawing segment behind an
    underscore -- a job named just "<job_number>_<description>" gets an
    empty drawings list even when the part number is sitting in the free-
    text description (e.g. "lever arm 198-D-M49A"), so searching by job
    number instead of by the part number itself found no secondary-location
    match at all (user report)."""

    def test_extracts_a_dash_separated_token(self):
        assert _extract_dashed_tokens('lever arm 198-d-m49a') == ['198-d-m49a']

    def test_no_dashes_returns_nothing(self):
        assert _extract_dashed_tokens('lever arm bracket') == []

    def test_blank_description_returns_nothing(self):
        assert _extract_dashed_tokens('') == []

    def test_multiple_tokens_all_extracted(self):
        assert _extract_dashed_tokens('DWG-A and DWG-B') == ['DWG-A', 'DWG-B']


class TestOnResultSelectedUsesDashedTokensFromDescription:
    def test_description_part_number_feeds_the_secondary_lookup(self, tmp_path):
        cam_dir = tmp_path / 'CAM Files'
        cam_dir.mkdir()
        (cam_dir / '198-D-M49AA Rev 3.mcam').write_text('x')
        settings = {'secondary_search_locations': [{'label': 'CAM Files', 'path': str(cam_dir)}]}
        module = _make_bare_module(_context(tmp_path, settings))
        module.folder_tree = QTreeWidget()
        module.file_preview = None
        module._last_search_term = ''
        job_path = tmp_path / 'job'
        job_path.mkdir()
        module.search_results = [{
            'path': str(job_path), 'drawings': [], 'description': 'lever arm 198-d-m49a',
            'customer': 'Acme', 'job_number': '28441',
        }]

        module._on_result_selected(0)

        root = module.folder_tree.invisibleRootItem()
        names = [root.child(i).text(0) for i in range(root.childCount())]
        assert '[CAM Files] 198-D-M49AA Rev 3.mcam' in names
