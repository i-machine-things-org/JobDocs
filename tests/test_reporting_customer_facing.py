"""Tests for the Reports tab's "Customer-Facing Export" feature
(modules/reporting/module.py): the naming convention, the column-stripping
applied before CSV/PDF/xlsx are written, and the customer-folder "Reports"
subfolder used as the default save location.

_customer_facing_export_filename() and ReportingModule._effective_report_def()
are pure/attribute-only -- no QApplication needed, same reasoning as
_export_title_block() in test_reporting_module_export_safety.py.
_customer_reports_dir() uses a real AppContext against tmp_path, same
pattern as test_reporting_job_links.py, rather than a mock.
"""

import json
import os

import pytest

pytest.importorskip("PyQt6")

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PyQt6.QtWidgets import QApplication, QDialog, QFileDialog, QTableWidget, QTableWidgetItem  # noqa: E402

from modules.reporting import module as reporting_module  # noqa: E402
from modules.reporting.module import (  # noqa: E402
    ReportingModule, _ExportOptionsDialog, _customer_facing_export_filename, _is_customer_word_prefix_match,
)
from modules.reporting.reports import REPORTS  # noqa: E402
from modules.reporting.reports.base import ReportDefinition  # noqa: E402

from core.app_context import AppContext  # noqa: E402


@pytest.fixture(scope="module")
def qapp():
    # Required before constructing any real widget (QTableWidget,
    # _ExportOptionsDialog) below -- see tests/test_multi_select_add_to_job.py
    # for the same pattern. Without this, a widget constructed with no
    # QApplication yet running can hang/crash instead of raising a clean
    # Python exception.
    app = QApplication.instance() or QApplication([])
    yield app


@pytest.fixture(autouse=True)
def _isolated_alias_config_dir(tmp_path, monkeypatch):
    """_customer_reports_dir() reads customer_aliases.json from
    get_config_dir() -- every test here gets its own empty tmp directory
    for that instead of the real machine's actual JobDocs config dir (which
    may hold real, machine-specific alias entries this module must not
    depend on, or be affected by, to stay deterministic across machines/CI).
    Returns the directory so a test can write its own customer_aliases.json
    into it to test alias behavior specifically.
    """
    config_dir = tmp_path / '_aliases_config'
    config_dir.mkdir()
    monkeypatch.setattr(reporting_module, 'get_config_dir', lambda: config_dir)
    return config_dir


def test_customer_facing_filename_matches_naming_convention():
    name = _customer_facing_export_filename('ACME Corp', 'Job Report', 'xlsx')
    assert name.startswith('JD-ACME Corp-JobReport')
    assert name.endswith('.xlsx')
    datestamp = name[len('JD-ACME Corp-JobReport'):-len('.xlsx')]
    assert len(datestamp) == 8 and datestamp.isdigit()


def test_customer_facing_filename_sanitizes_invalid_characters_in_customer_name():
    name = _customer_facing_export_filename('Acme/Beta:Corp', 'Job Report', 'csv')
    assert '/' not in name and ':' not in name.split('-', 1)[1]


def test_customer_facing_filename_falls_back_when_customer_blank():
    name = _customer_facing_export_filename('', 'Job Report', 'pdf')
    assert name.startswith('JD-Customer-JobReport')


def _bare_module(report_type, customer_facing):
    mod = ReportingModule()
    mod._last_report_type = report_type
    mod._last_customer_facing = customer_facing
    return mod


def test_effective_report_def_unchanged_when_not_customer_facing():
    mod = _bare_module('Job Report', customer_facing=False)
    report_def = mod._effective_report_def()
    assert report_def is REPORTS['Job Report']


def test_effective_report_def_drops_hidden_columns_and_clears_job_link():
    mod = _bare_module('Job Report', customer_facing=True)
    report_def = mod._effective_report_def()
    original = REPORTS['Job Report']
    for key in original.customer_facing_hidden_columns:
        assert key not in report_def.columns
    assert report_def.job_number_column is None
    assert report_def.drawing_column is None
    # Every surviving column is still present, in the same relative order.
    kept = [k for k in original.columns if k not in original.customer_facing_hidden_columns]
    assert list(report_def.columns) == kept


def test_effective_report_def_unchanged_for_report_type_with_no_customer_facing_variant():
    # Jobs by Customer has no customer_facing_hidden_columns -- the checkbox
    # is disabled for it in the UI, but _effective_report_def() must still
    # be a safe no-op if _last_customer_facing were somehow left set from a
    # previous (Job Report) run.
    mod = _bare_module('Jobs by Customer', customer_facing=True)
    report_def = mod._effective_report_def()
    assert report_def is REPORTS['Jobs by Customer']


def _make_app_context(tmp_path, cf_root, itar_cf_root=None):
    return AppContext(
        settings={
            'job_folder_structure': '{customer}/{job_folder}',
            'customer_files_dir': str(cf_root),
            'itar_customer_files_dir': str(itar_cf_root) if itar_cf_root else '',
            'blueprints_dir': '',
        },
        history={},
        config_dir=tmp_path,
        save_settings_callback=lambda: None,
        save_history_callback=lambda: None,
        log_message_callback=lambda *a: None,
        show_error_callback=lambda *a: None,
        show_info_callback=lambda *a: None,
        get_customer_list_callback=lambda: [],
        add_to_history_callback=lambda *a: None,
    )


def test_customer_reports_dir_creates_reports_subfolder_for_existing_customer(tmp_path):
    cf_root = tmp_path / 'customer_files'
    (cf_root / 'Acme').mkdir(parents=True)

    mod = ReportingModule()
    mod.initialize(_make_app_context(tmp_path, cf_root))

    reports_dir = mod._customer_reports_dir('Acme')
    assert reports_dir == str(cf_root / 'Acme' / 'Reports')
    assert os.path.isdir(reports_dir)


def test_customer_reports_dir_matches_case_and_whitespace_insensitively(tmp_path):
    """Reproduces a real mismatch: the Reports tab's Customer filter is
    populated from the JobBOSS DB's free-text Customer field, which is
    maintained completely independently of the actual folder name on disk
    (unlike the Job/Quote tabs, whose customer list comes straight from
    folder names) -- a case or trailing-whitespace difference between the
    two must not make the default-save-location lookup silently miss a
    folder that really does exist.
    """
    cf_root = tmp_path / 'customer_files'
    (cf_root / 'Acme Corp').mkdir(parents=True)

    mod = ReportingModule()
    mod.initialize(_make_app_context(tmp_path, cf_root))

    reports_dir = mod._customer_reports_dir('ACME CORP ')
    assert reports_dir == str(cf_root / 'Acme Corp' / 'Reports')


def test_word_prefix_match_matches_a_real_abbreviation():
    assert _is_customer_word_prefix_match(['FABCO', 'SYS'], 'Fabco Systems LLC')


def test_word_prefix_match_rejects_wrong_order_or_unrelated_words():
    assert not _is_customer_word_prefix_match(['SYS', 'FABCO'], 'Fabco Systems LLC')
    assert not _is_customer_word_prefix_match(['ACME'], 'Fabco Systems LLC')


def test_word_prefix_match_requires_folder_to_have_at_least_as_many_words():
    # "FABCO SYSTEMS INC" has 3 words -- "Fabco Systems LLC" also has 3,
    # but the 3rd word doesn't share a prefix ("Inc" vs "LLC").
    assert not _is_customer_word_prefix_match(['FABCO', 'SYSTEMS', 'INC'], 'Fabco Systems LLC')
    # More customer words than the folder has at all -- can't match.
    assert not _is_customer_word_prefix_match(['FABCO', 'SYSTEMS', 'LLC', 'EXTRA'], 'Fabco Systems LLC')


def test_word_prefix_match_false_for_empty_customer_words():
    assert not _is_customer_word_prefix_match([], 'Fabco Systems LLC')


def test_load_customer_aliases_reads_real_file(tmp_path, _isolated_alias_config_dir):
    (_isolated_alias_config_dir / 'customer_aliases.json').write_text(
        json.dumps({'FABCO SYS': 'Fabco Systems LLC'}), encoding='utf-8',
    )
    mod = ReportingModule()
    assert mod._load_customer_aliases() == {'FABCO SYS': 'Fabco Systems LLC'}


def test_load_customer_aliases_missing_file_returns_empty(tmp_path):
    # _isolated_alias_config_dir (autouse) creates the dir but never the
    # file itself -- this is the common case (no aliases saved yet).
    mod = ReportingModule()
    assert mod._load_customer_aliases() == {}


def test_load_customer_aliases_corrupt_file_returns_empty(tmp_path, _isolated_alias_config_dir):
    (_isolated_alias_config_dir / 'customer_aliases.json').write_text('{not valid json', encoding='utf-8')
    mod = ReportingModule()
    assert mod._load_customer_aliases() == {}


def test_load_customer_aliases_undecodable_file_returns_empty(tmp_path, _isolated_alias_config_dir):
    # CodeRabbit, PR #360: invalid UTF-8 raises UnicodeDecodeError, not
    # JSONDecodeError -- it must still fall back to "no aliases".
    (_isolated_alias_config_dir / 'customer_aliases.json').write_bytes(b'{"ACME": "Acme \xff Inc"}')
    mod = ReportingModule()
    assert mod._load_customer_aliases() == {}


def test_load_customer_aliases_drops_entries_whose_value_is_not_a_string(tmp_path, _isolated_alias_config_dir):
    # CodeRabbit, PR #360: {"ACME": 1} passes the dict check but would
    # crash _customer_reports_dir() at alias_target.strip().
    (_isolated_alias_config_dir / 'customer_aliases.json').write_text(
        json.dumps({'ACME': 1, 'BETA': None, 'FABCO SYS': 'Fabco Systems LLC'}), encoding='utf-8',
    )
    mod = ReportingModule()
    assert mod._load_customer_aliases() == {'FABCO SYS': 'Fabco Systems LLC'}


def test_customer_reports_dir_ignores_a_non_string_alias_and_matches_the_folder(tmp_path, _isolated_alias_config_dir):
    (_isolated_alias_config_dir / 'customer_aliases.json').write_text(json.dumps({'ACME': 1}), encoding='utf-8')
    cf_root = tmp_path / 'customer_files'
    (cf_root / 'Acme').mkdir(parents=True)

    mod = ReportingModule()
    mod.initialize(_make_app_context(tmp_path, cf_root))

    assert mod._customer_reports_dir('ACME') == str(cf_root / 'Acme' / 'Reports')


def test_customer_reports_dir_prefers_alias_over_other_matching(tmp_path, _isolated_alias_config_dir):
    """A saved alias wins outright, even for a renamed/merged customer where
    the DB value and the real folder share no textual relationship at all
    (confirmed live against a real shop's data, with a fictitious example
    here: JobBOSS "OLDCORP" -> folder "Newline Industries Inc") --
    something neither the exact-normalized match nor the word-prefix
    heuristic could ever resolve on their own.
    """
    cf_root = tmp_path / 'customer_files'
    (cf_root / 'Newline Industries Inc').mkdir(parents=True)
    (_isolated_alias_config_dir / 'customer_aliases.json').write_text(
        json.dumps({'OLDCORP': 'Newline Industries Inc'}), encoding='utf-8',
    )

    mod = ReportingModule()
    mod.initialize(_make_app_context(tmp_path, cf_root))

    reports_dir = mod._customer_reports_dir('OLDCORP')
    assert reports_dir == str(cf_root / 'Newline Industries Inc' / 'Reports')


def test_customer_reports_dir_falls_through_when_alias_target_no_longer_exists(tmp_path, _isolated_alias_config_dir):
    cf_root = tmp_path / 'customer_files'
    cf_root.mkdir()  # no folder matching the alias target, or anything else
    (_isolated_alias_config_dir / 'customer_aliases.json').write_text(
        json.dumps({'OLDCORP': 'Some Renamed Or Deleted Folder'}), encoding='utf-8',
    )

    mod = ReportingModule()
    mod.initialize(_make_app_context(tmp_path, cf_root))

    assert mod._customer_reports_dir('OLDCORP') is None


def test_customer_reports_dir_matches_a_genuine_abbreviation(tmp_path):
    """Reproduces a real production mismatch (fictitious names here):
    JobBOSS's Customer field can be an abbreviated "FABCO SYS" while the
    real folder on disk is "Fabco Systems LLC" -- not just a case/whitespace
    difference (which the exact-normalized match already handles), a
    genuinely different, shorter string. See
    _is_customer_word_prefix_match().
    """
    cf_root = tmp_path / 'customer_files'
    (cf_root / 'Fabco Systems LLC').mkdir(parents=True)
    (cf_root / 'Redwood Fabrication').mkdir(parents=True)  # a decoy that must NOT match

    mod = ReportingModule()
    mod.initialize(_make_app_context(tmp_path, cf_root))

    reports_dir = mod._customer_reports_dir('FABCO SYS')
    assert reports_dir == str(cf_root / 'Fabco Systems LLC' / 'Reports')


def test_customer_reports_dir_refuses_an_ambiguous_abbreviation(tmp_path):
    """A short/generic customer value that could plausibly abbreviate more
    than one real folder must not guess -- defaulting into the WRONG
    customer's folder is worse than defaulting into none at all.
    """
    cf_root = tmp_path / 'customer_files'
    (cf_root / 'ABC Corporation').mkdir(parents=True)
    (cf_root / 'ABC Industries').mkdir(parents=True)

    mod = ReportingModule()
    mod.initialize(_make_app_context(tmp_path, cf_root))

    assert mod._customer_reports_dir('ABC') is None


def test_customer_reports_dir_finds_itar_customer_folder(tmp_path):
    cf_root = tmp_path / 'customer_files'
    itar_root = tmp_path / 'itar_customer_files'
    cf_root.mkdir()
    (itar_root / 'Acme').mkdir(parents=True)

    mod = ReportingModule()
    mod.initialize(_make_app_context(tmp_path, cf_root, itar_root))

    reports_dir = mod._customer_reports_dir('Acme')
    assert reports_dir == str(itar_root / 'Acme' / 'Reports')


def test_customer_reports_dir_prefers_itar_alias_over_standard_root_abbreviation(tmp_path, _isolated_alias_config_dir):
    """Regression guard (CodeRabbit, PR #357): matching used to run per root
    in order (standard, then ITAR), returning on the FIRST root that
    produced any match at all -- so a mere word-prefix abbreviation guess
    in the standard root could win over a confirmed alias that only exists
    in the ITAR root, checked second. Candidates must be collected from
    both roots before alias/exact/prefix precedence is applied.
    """
    cf_root = tmp_path / 'customer_files'
    itar_root = tmp_path / 'itar_customer_files'
    # A decoy in the standard root that the word-prefix heuristic alone
    # would happily match (and, under the old per-root loop, would win
    # immediately since the standard root is checked first).
    (cf_root / 'Oldcorp Fabrication').mkdir(parents=True)
    (itar_root / 'Newline Industries Inc').mkdir(parents=True)
    (_isolated_alias_config_dir / 'customer_aliases.json').write_text(
        json.dumps({'OLDCORP': 'Newline Industries Inc'}), encoding='utf-8',
    )

    mod = ReportingModule()
    mod.initialize(_make_app_context(tmp_path, cf_root, itar_root))

    reports_dir = mod._customer_reports_dir('OLDCORP')
    assert reports_dir == str(itar_root / 'Newline Industries Inc' / 'Reports')


def test_customer_reports_dir_refuses_ambiguous_abbreviation_across_both_roots(tmp_path):
    """Regression guard (CodeRabbit, PR #357): the word-prefix heuristic's
    "exactly one candidate" uniqueness check used to run per root
    separately -- so one candidate in the standard root and a different
    one in the ITAR root could each pass their own root's check, when the
    customer value is genuinely ambiguous once both roots are considered
    together. Must refuse to guess, same as the single-root ambiguous case.
    """
    cf_root = tmp_path / 'customer_files'
    itar_root = tmp_path / 'itar_customer_files'
    (cf_root / 'ABC Corporation').mkdir(parents=True)
    (itar_root / 'ABC Industries').mkdir(parents=True)

    mod = ReportingModule()
    mod.initialize(_make_app_context(tmp_path, cf_root, itar_root))

    assert mod._customer_reports_dir('ABC') is None


def test_customer_reports_dir_refuses_to_pick_a_root_when_both_have_the_customer(tmp_path):
    """CodeRabbit, PR #360: an "Acme" folder under both the standard and the
    ITAR root is two real folders, and a report row has no ITAR flag to
    choose between them. Listing order used to pick the standard root,
    which could file an ITAR customer's report in the standard tree.
    """
    cf_root = tmp_path / 'customer_files'
    itar_root = tmp_path / 'itar_customer_files'
    (cf_root / 'Acme').mkdir(parents=True)
    (itar_root / 'Acme').mkdir(parents=True)

    mod = ReportingModule()
    mod.initialize(_make_app_context(tmp_path, cf_root, itar_root))

    assert mod._customer_reports_dir('Acme') is None
    assert not (cf_root / 'Acme' / 'Reports').exists()
    assert not (itar_root / 'Acme' / 'Reports').exists()


def test_customer_reports_dir_refuses_an_alias_whose_target_exists_under_both_roots(
        tmp_path, _isolated_alias_config_dir):
    cf_root = tmp_path / 'customer_files'
    itar_root = tmp_path / 'itar_customer_files'
    (cf_root / 'Newline Industries Inc').mkdir(parents=True)
    (itar_root / 'Newline Industries Inc').mkdir(parents=True)
    (_isolated_alias_config_dir / 'customer_aliases.json').write_text(
        json.dumps({'OLDCORP': 'Newline Industries Inc'}), encoding='utf-8',
    )

    mod = ReportingModule()
    mod.initialize(_make_app_context(tmp_path, cf_root, itar_root))

    assert mod._customer_reports_dir('OLDCORP') is None


def test_customer_folder_candidates_returns_both_roots_for_one_customer_name(tmp_path):
    # Same name under both roots: one customer for naming (drawing/job
    # lookups key off the folder name), but not one folder to save into.
    cf_root = tmp_path / 'customer_files'
    itar_root = tmp_path / 'itar_customer_files'
    (cf_root / 'Fabco Systems LLC').mkdir(parents=True)
    (itar_root / 'Fabco Systems LLC').mkdir(parents=True)

    mod = ReportingModule()
    mod.initialize(_make_app_context(tmp_path, cf_root, itar_root))

    candidates = mod._customer_folder_candidates('FABCO SYS')
    assert sorted(d for _e, d in candidates) == sorted([str(cf_root), str(itar_root)])
    assert {e for e, _d in candidates} == {'Fabco Systems LLC'}


def test_customer_reports_dir_returns_none_when_customer_folder_missing(tmp_path):
    cf_root = tmp_path / 'customer_files'
    cf_root.mkdir()

    mod = ReportingModule()
    mod.initialize(_make_app_context(tmp_path, cf_root))

    assert mod._customer_reports_dir('NoSuchCustomer') is None


def test_customer_reports_dir_rejects_a_customer_value_that_escapes_the_base_dir(tmp_path):
    """A garbled JobBOSS customer value that happens to look like an
    absolute path must never resolve somewhere outside cf_dir. Matching is
    now done by comparing against cf_dir's own os.listdir() entries (see
    _customer_reports_dir()) rather than joining the raw value into a path
    directly, so this can't happen by construction -- no real folder is
    ever literally named after an absolute path string, so the match
    simply fails and this returns None.
    """
    cf_root = tmp_path / 'customer_files'
    cf_root.mkdir()
    escape_target = tmp_path / 'escaped'
    escape_target.mkdir()

    mod = ReportingModule()
    mod.initialize(_make_app_context(tmp_path, cf_root))

    assert mod._customer_reports_dir(str(escape_target)) is None
    assert not (escape_target / 'Reports').exists()


def test_job_report_customer_facing_columns_are_a_subset_of_its_columns():
    report = REPORTS['Job Report']
    unknown = set(report.customer_facing_hidden_columns) - set(report.columns)
    assert not unknown


def test_job_report_still_has_a_job_column_after_stripping():
    # The whole point of Job Report -- the job number itself -- must survive
    # the customer-facing strip even though 'customer' (Customer ID) doesn't.
    report = REPORTS['Job Report']
    assert 'job' in report.columns
    assert 'job' not in report.customer_facing_hidden_columns


def test_customer_facing_hidden_columns_default_empty_for_plain_report_definition():
    report_def = ReportDefinition(
        name="Test", columns=('a', 'b'), headers=['A', 'B'], fetch=lambda s, f: [],
    )
    assert report_def.customer_facing_hidden_columns == ()


def _populate_report_table(mod, report_def):
    """A minimal report_table good enough for export_report()'s own
    rowCount()==0 guard and _export_table_rows() -- cell content doesn't
    matter for these tests, only that getSaveFileName's 3rd (directory)
    argument comes out right, which happens before any cell value is read.
    """
    table = QTableWidget()
    table.setColumnCount(len(report_def.headers))
    for col, label in enumerate(report_def.headers):
        table.setHorizontalHeaderItem(col, QTableWidgetItem(label))
    table.insertRow(0)
    for col in range(len(report_def.columns)):
        table.setItem(0, col, QTableWidgetItem('x'))
    mod.report_table = table


def _mock_export_dialog(monkeypatch, fmt, destination):
    monkeypatch.setattr(_ExportOptionsDialog, 'exec', lambda self: QDialog.DialogCode.Accepted)
    monkeypatch.setattr(_ExportOptionsDialog, 'selected_format', lambda self: fmt)
    monkeypatch.setattr(_ExportOptionsDialog, 'selected_destination', lambda self: destination)


def _capture_save_dialog_dir(monkeypatch):
    """Patches QFileDialog.getSaveFileName to record its 3rd (directory/
    default-filename) argument and return ('', '') -- export_report() bails
    out right after on an empty path, before ever touching report_table's
    cell content or writing a file, so this is enough to test exactly what
    default location/name was computed without exercising the rest of the
    export pipeline (already covered elsewhere in this file).
    """
    captured = {}

    def fake_save(*args, **kwargs):
        captured['dir'] = args[2] if len(args) > 2 else kwargs.get('directory')
        return ('', '')

    monkeypatch.setattr(QFileDialog, 'getSaveFileName', staticmethod(fake_save))
    return captured


def test_export_report_defaults_into_customer_folder_even_when_not_customer_facing(qapp, tmp_path, monkeypatch):
    """A single-customer-filtered report must default into that customer's
    Reports folder on "Save to disk" regardless of whether Customer-Facing
    Export is checked -- this default isn't scoped to that checkbox, it
    applies to any report run for exactly one customer.
    """
    cf_root = tmp_path / 'customer_files'
    (cf_root / 'Acme').mkdir(parents=True)

    report_def = REPORTS['Job Report']
    mod = ReportingModule()
    mod.initialize(_make_app_context(tmp_path, cf_root))
    mod._last_report_type = 'Job Report'
    mod._last_customer_facing = False
    mod._last_filters = {'customers': ['Acme']}
    _populate_report_table(mod, report_def)

    _mock_export_dialog(monkeypatch, 'xlsx', 'disk')
    captured = _capture_save_dialog_dir(monkeypatch)

    mod.export_report()

    assert captured['dir'] == str(cf_root / 'Acme' / 'Reports' / 'JD_JobReport.xlsx')


def test_export_report_uses_customer_facing_name_and_folder_when_checked(qapp, tmp_path, monkeypatch):
    cf_root = tmp_path / 'customer_files'
    (cf_root / 'Acme').mkdir(parents=True)

    report_def = REPORTS['Job Report']
    mod = ReportingModule()
    mod.initialize(_make_app_context(tmp_path, cf_root))
    mod._last_report_type = 'Job Report'
    mod._last_customer_facing = True
    mod._last_filters = {'customers': ['Acme']}
    _populate_report_table(mod, report_def)

    _mock_export_dialog(monkeypatch, 'xlsx', 'disk')
    captured = _capture_save_dialog_dir(monkeypatch)

    mod.export_report()

    expected_dir = str(cf_root / 'Acme' / 'Reports')
    assert os.path.dirname(captured['dir']) == expected_dir
    assert os.path.basename(captured['dir']).startswith('JD-Acme-JobReport')


def test_export_report_has_no_default_dir_when_more_than_one_customer_selected(qapp, tmp_path, monkeypatch):
    cf_root = tmp_path / 'customer_files'
    (cf_root / 'Acme').mkdir(parents=True)
    (cf_root / 'Beta').mkdir(parents=True)

    report_def = REPORTS['Job Report']
    mod = ReportingModule()
    mod.initialize(_make_app_context(tmp_path, cf_root))
    mod._last_report_type = 'Job Report'
    mod._last_customer_facing = False
    mod._last_filters = {'customers': ['Acme', 'Beta']}
    _populate_report_table(mod, report_def)

    _mock_export_dialog(monkeypatch, 'xlsx', 'disk')
    captured = _capture_save_dialog_dir(monkeypatch)

    mod.export_report()

    assert captured['dir'] == 'JD_JobReport.xlsx'  # bare filename -- Qt's own default behavior


def test_export_report_has_no_default_dir_when_no_customer_filter_applied(qapp, tmp_path, monkeypatch):
    cf_root = tmp_path / 'customer_files'
    (cf_root / 'Acme').mkdir(parents=True)

    report_def = REPORTS['Job Report']
    mod = ReportingModule()
    mod.initialize(_make_app_context(tmp_path, cf_root))
    mod._last_report_type = 'Job Report'
    mod._last_customer_facing = False
    mod._last_filters = {}  # "All" customers
    _populate_report_table(mod, report_def)

    _mock_export_dialog(monkeypatch, 'xlsx', 'disk')
    captured = _capture_save_dialog_dir(monkeypatch)

    mod.export_report()

    assert captured['dir'] == 'JD_JobReport.xlsx'


class _FakeCheckBox:
    def __init__(self, checked=False):
        self._checked = checked

    def isChecked(self):
        return self._checked

    def setChecked(self, value):
        self._checked = value

    def setEnabled(self, _value):
        pass


class _FakeCombo:
    def __init__(self, text):
        self._text = text

    def currentText(self):
        return self._text


class _FakeButton:
    def setEnabled(self, _value):
        pass


class _FakeLabel:
    def setText(self, _value):
        pass


class _FakeSignal:
    """Stores the connected slot so a test can fire it manually -- simulates
    the worker's success/error signal actually completing, rather than just
    being connected and never invoked (which would silently skip whatever
    _on_report_rows()/_on_report_error() themselves do, e.g. committing
    self._last_*).
    """

    def __init__(self):
        self._slot = None

    def connect(self, slot):
        self._slot = slot

    def emit(self, *args):
        self._slot(*args)


def _wire_fake_worker(monkeypatch, captured):
    """Patches _ReportWorker with a fake that records its filters and
    stashes itself in captured['worker'] so a test can manually fire
    .success.emit(rows) or .error.emit(message) afterward, to exercise
    _on_report_rows()/_on_report_error() for real rather than just checking
    what generate_report() constructed the worker with.
    """
    class _FakeWorker:
        def __init__(self, settings, report_type, filters):
            captured['filters'] = filters
            self.success = _FakeSignal()
            self.error = _FakeSignal()
            captured['worker'] = self

        def start(self):
            pass

    monkeypatch.setattr(reporting_module, '_ReportWorker', _FakeWorker)
    monkeypatch.setattr(reporting_module, 'is_configured', lambda settings: True)


def test_generate_report_forces_exclude_assemblies_for_customer_facing(qapp, tmp_path, monkeypatch):
    """A customer-facing export must never include assembly sub-jobs (e.g.
    "30274A" under parent "30274") -- the query filter has to be forced
    regardless of what the separate "Exclude assembly sub-jobs" checkbox
    shows, since a customer-facing run's on-screen report and export both
    come from the same generate_report() query.
    """
    cf_root = tmp_path / 'customer_files'
    cf_root.mkdir()
    ctx = _make_app_context(tmp_path, cf_root)

    captured = {}
    _wire_fake_worker(monkeypatch, captured)

    report_def = REPORTS['Job Report']
    mod = ReportingModule()
    mod.initialize(ctx)
    mod.report_type_combo = _FakeCombo('Job Report')
    mod.customer_facing_check = _FakeCheckBox(checked=True)
    mod.exclude_assemblies_check = _FakeCheckBox(checked=False)  # left unchecked by the user
    mod.department_split_check = _FakeCheckBox(checked=False)
    mod.generate_report_btn = _FakeButton()
    mod.report_status_label = _FakeLabel()
    mod._selected_customers = ['Acme']
    mod._selected_employees = []
    mod.report_table = QTableWidget()

    mod.generate_report()

    assert captured['filters'].get('exclude_assemblies') is True
    # Not yet committed -- see test_generate_report_does_not_commit_metadata_until_success.
    assert mod._last_customer_facing is False

    captured['worker'].success.emit([{key: '' for key in report_def.columns}])
    assert mod._last_customer_facing is True


def test_generate_report_respects_unchecked_exclude_assemblies_when_not_customer_facing(tmp_path, monkeypatch):
    cf_root = tmp_path / 'customer_files'
    cf_root.mkdir()
    ctx = _make_app_context(tmp_path, cf_root)

    captured = {}
    _wire_fake_worker(monkeypatch, captured)

    mod = ReportingModule()
    mod.initialize(ctx)
    mod.report_type_combo = _FakeCombo('Job Report')
    mod.customer_facing_check = _FakeCheckBox(checked=False)
    mod.exclude_assemblies_check = _FakeCheckBox(checked=False)
    mod.department_split_check = _FakeCheckBox(checked=False)
    mod.generate_report_btn = _FakeButton()
    mod.report_status_label = _FakeLabel()
    mod._selected_customers = []
    mod._selected_employees = []

    mod.generate_report()

    assert 'exclude_assemblies' not in captured['filters']


def test_generate_report_does_not_commit_metadata_until_success(qapp, tmp_path, monkeypatch):
    """Regression guard (CodeRabbit finding on PR #357): generate_report()
    must not update self._last_* (report_type/filters/customer_facing/
    department_split) until the query actually succeeds. Previously these
    were set synchronously in generate_report() itself, before the worker
    even ran -- so switching to Customer-Facing Export for a different
    customer, generating, and having THAT query fail left report_table's
    STALE rows from the previous successful (possibly multi-customer,
    non-customer-facing) run paired with the NEW request's already-updated
    metadata. export_report()'s only guard is rowCount() == 0, which the
    stale rows don't trip -- so the stale rows could get exported into a
    file named/stripped for the new (wrong) customer, with the Customer ID
    column already gone. Setting self._last_* only inside _on_report_rows()
    (which only ever runs on confirmed success) makes the pairing atomic.
    """
    cf_root = tmp_path / 'customer_files'
    cf_root.mkdir()
    ctx = _make_app_context(tmp_path, cf_root)

    captured = {}
    _wire_fake_worker(monkeypatch, captured)

    report_def = REPORTS['Job Report']
    mod = ReportingModule()
    mod.initialize(ctx)
    mod.report_type_combo = _FakeCombo('Job Report')
    mod.customer_facing_check = _FakeCheckBox(checked=True)
    mod.exclude_assemblies_check = _FakeCheckBox(checked=False)
    mod.department_split_check = _FakeCheckBox(checked=False)
    mod.generate_report_btn = _FakeButton()
    mod.report_status_label = _FakeLabel()
    mod._selected_customers = ['Acme']
    mod._selected_employees = []
    mod.report_table = QTableWidget()

    # Simulate a previous successful, non-customer-facing run already
    # sitting in report_table/_last_* before this new attempt.
    mod._last_report_type = 'Job Report'
    mod._last_filters = {}
    mod._last_customer_facing = False
    mod._last_department_split = False
    mod.report_table.setColumnCount(len(report_def.headers))
    mod.report_table.insertRow(0)

    mod.generate_report()

    # Still the OLD values -- generate_report() must not have touched them.
    assert mod._last_customer_facing is False
    assert mod._last_filters == {}
    assert mod.report_table.rowCount() == 1

    captured['worker'].error.emit("boom")

    # Still untouched after a failure -- the previous coherent pairing
    # survives intact, and generate_report_btn is usable again.
    assert mod._last_customer_facing is False
    assert mod._last_filters == {}
    assert mod.report_table.rowCount() == 1


def _module_with_fake_filter_widgets(exclude_assemblies_checked):
    mod = ReportingModule()
    mod.report_type_combo = _FakeCombo('Job Report')
    mod.customer_facing_check = _FakeCheckBox(checked=False)
    mod.exclude_assemblies_check = _FakeCheckBox(checked=exclude_assemblies_checked)
    mod.department_split_check = _FakeCheckBox(checked=False)
    for name in ('customer_filter_btn', 'employee_filter_btn', 'report_start_date', 'report_end_date'):
        setattr(mod, name, _FakeButton())
    return mod


def _toggle_customer_facing(mod, checked):
    mod.customer_facing_check.setChecked(checked)
    mod._on_customer_facing_toggled(checked)


@pytest.mark.parametrize('user_choice', [False, True])
def test_customer_facing_toggle_restores_the_users_exclude_assemblies_choice(user_choice):
    """CodeRabbit, PR #360: turning Customer-Facing Export on forces "Exclude
    assembly sub-jobs" on; turning it back off must restore whatever the
    user had chosen, not leave it forced on for the next internal report.
    """
    mod = _module_with_fake_filter_widgets(exclude_assemblies_checked=user_choice)

    _toggle_customer_facing(mod, True)
    assert mod.exclude_assemblies_check.isChecked() is True

    _toggle_customer_facing(mod, False)
    assert mod.exclude_assemblies_check.isChecked() is user_choice


def test_customer_facing_toggle_twice_on_still_restores_the_original_choice():
    mod = _module_with_fake_filter_widgets(exclude_assemblies_checked=False)

    _toggle_customer_facing(mod, True)
    mod._on_customer_facing_toggled(True)  # a repeat "on" must not overwrite the saved choice with the forced value
    _toggle_customer_facing(mod, False)

    assert mod.exclude_assemblies_check.isChecked() is False


def test_export_report_abandons_export_when_a_new_report_lands_during_the_save_dialog(qapp, tmp_path, monkeypatch):
    """CodeRabbit, PR #360: a report started before Export was clicked can
    finish while the (modal, event-loop-running) Save dialog is open. The
    path was proposed from customer-facing report A (JD-Acme-..., Acme's
    folder); the rows now in report_table belong to the new report. Writing
    them to A's path could put an internal report in a customer's folder,
    so the export must be abandoned instead.
    """
    cf_root = tmp_path / 'customer_files'
    (cf_root / 'Acme').mkdir(parents=True)

    report_def = REPORTS['Job Report']
    mod = ReportingModule()
    mod.initialize(_make_app_context(tmp_path, cf_root))
    mod._last_report_type = 'Job Report'
    mod._last_customer_facing = True
    mod._last_filters = {'customers': ['Acme']}
    _populate_report_table(mod, report_def)
    mod.generate_report_btn = _FakeButton()
    mod.report_status_label = _FakeLabel()

    _mock_export_dialog(monkeypatch, 'xlsx', 'disk')

    def fake_save(*_args, **_kwargs):
        # The earlier internal (not customer-facing, all customers) report
        # completes while the dialog is up.
        mod._on_report_rows([{key: 'new' for key in report_def.columns}], 'Job Report', {}, False, False)
        return (str(tmp_path / 'chosen.xlsx'), '')

    monkeypatch.setattr(QFileDialog, 'getSaveFileName', staticmethod(fake_save))
    written = []
    monkeypatch.setattr(mod, '_export_xlsx', lambda path: written.append(path))
    errors = []
    monkeypatch.setattr(mod, 'show_error', lambda title, _msg: errors.append(title))

    mod.export_report()

    assert written == []
    assert errors == ["Report Changed"]


def test_export_report_writes_when_no_report_lands_during_the_dialogs(qapp, tmp_path, monkeypatch):
    cf_root = tmp_path / 'customer_files'
    (cf_root / 'Acme').mkdir(parents=True)

    report_def = REPORTS['Job Report']
    mod = ReportingModule()
    mod.initialize(_make_app_context(tmp_path, cf_root))
    mod._last_report_type = 'Job Report'
    mod._last_customer_facing = True
    mod._last_filters = {'customers': ['Acme']}
    _populate_report_table(mod, report_def)

    _mock_export_dialog(monkeypatch, 'xlsx', 'disk')
    monkeypatch.setattr(
        QFileDialog, 'getSaveFileName', staticmethod(lambda *_a, **_k: (str(tmp_path / 'chosen.xlsx'), '')))
    written = []
    monkeypatch.setattr(mod, '_export_xlsx', lambda path: written.append(path))
    monkeypatch.setattr(mod, 'show_info', lambda *_a: None)

    mod.export_report()

    assert written == [str(tmp_path / 'chosen.xlsx')]


def test_pdf_export_keeps_line_breaks_inside_a_cell(qapp, tmp_path, monkeypatch):
    """CodeRabbit, PR #360: Qt's rich text turns a raw LF inside a <td> into a
    space, so separate Shipping Instructions lines ran together in the PDF.
    The cell must carry <br/> markup, added after HTML escaping. The real
    PDF is rendered and read back, so this fails if the export stops
    printing too (CodeRabbit, PR #360).
    """
    import fitz
    import PyQt6.QtGui

    captured = {}
    real_document = PyQt6.QtGui.QTextDocument

    class _RecordingDocument(real_document):
        def setHtml(self, markup):
            captured['html'] = markup
            super().setHtml(markup)

    monkeypatch.setattr(PyQt6.QtGui, 'QTextDocument', _RecordingDocument)

    mod = ReportingModule()
    mod._last_report_type = 'Job Report'
    mod._last_customer_facing = False
    mod._last_filters = {}
    # Three columns, not Job Report's full set: in a cell that narrow Qt
    # wraps the text anyway, and the PDF couldn't show whether the break
    # came from the data. Here the joined text fits on one line easily.
    monkeypatch.setattr(mod, '_effective_report_def', lambda: None)
    table = QTableWidget()
    table.setColumnCount(3)
    for col, label in enumerate(('Job', 'Shipping Instructions', 'Notes')):
        table.setHorizontalHeaderItem(col, QTableWidgetItem(label))
    table.insertRow(0)
    for col, value in enumerate(('30309', 'Ship via A & B\r\nCall first', 'one line')):
        table.setItem(0, col, QTableWidgetItem(value))
    mod.report_table = table

    out = tmp_path / 'out.pdf'
    mod._export_pdf(str(out))

    # Markup first, to tell an escaping failure from a layout one.
    assert 'Ship via A &amp; B<br/>Call first' in captured['html']
    # Word positions, not text lines: get_text() joins a row's cells onto
    # one line. "Call" must start a new line at the cell's left edge,
    # under "Ship", instead of following "B".
    with fitz.open(str(out)) as pdf:
        words = {word[4]: word for word in pdf[0].get_text('words')}
    ship, call = words['Ship'], words['Call']
    assert call[1] > ship[3] - 1  # top of "Call" is below the "Ship" line
    assert abs(call[0] - ship[0]) < 1


def test_pdf_export_fails_when_the_pdf_cannot_be_written(qapp, tmp_path, monkeypatch):
    """CodeRabbit, PR #360: QTextDocument.print() returns nothing when Qt
    can't open the PDF for writing, so the export said "Export Successful"
    for a file that was never written.
    """
    cf_root = tmp_path / 'customer_files'
    cf_root.mkdir()
    report_def = REPORTS['Job Report']
    mod = ReportingModule()
    mod.initialize(_make_app_context(tmp_path, cf_root))
    mod._last_report_type = 'Job Report'
    mod._last_customer_facing = False
    mod._last_filters = {}
    _populate_report_table(mod, report_def)

    _mock_export_dialog(monkeypatch, 'pdf', 'disk')
    unwritable = tmp_path / 'no such folder' / 'out.pdf'
    monkeypatch.setattr(QFileDialog, 'getSaveFileName', staticmethod(lambda *_a, **_k: (str(unwritable), '')))
    errors, infos = [], []
    monkeypatch.setattr(mod, 'show_error', lambda title, _msg: errors.append(title))
    monkeypatch.setattr(mod, 'show_info', lambda title, _msg: infos.append(title))

    mod.export_report()

    assert errors == ["Export Failed"]
    assert infos == []
    assert not unwritable.exists()


def test_pdf_export_fails_when_the_write_is_incomplete(qapp, tmp_path, monkeypatch):
    """CodeRabbit, PR #360 promotion review: Qt's PDF engine closes the
    destination and reports Idle, not Error, even when the write stopped
    partway through (e.g. the disk filled up mid-print), so the printer-
    state check alone missed a truncated file.
    """
    import PyQt6.QtGui

    real_document = PyQt6.QtGui.QTextDocument

    class _TruncatingDocument(real_document):
        def print(self, printer):
            # A disk filling up mid-write: some bytes land, but not the
            # trailer/%%EOF a complete PDF ends with, and the printer's own
            # state stays at its default (Idle) -- this stub isn't the real
            # Qt PDF engine that would otherwise produce that same mismatch.
            with open(printer.outputFileName(), 'wb') as f:
                f.write(b'%PDF-1.4\n% truncated, no trailer')

    monkeypatch.setattr(PyQt6.QtGui, 'QTextDocument', _TruncatingDocument)

    cf_root = tmp_path / 'customer_files'
    cf_root.mkdir()
    report_def = REPORTS['Job Report']
    mod = ReportingModule()
    mod.initialize(_make_app_context(tmp_path, cf_root))
    mod._last_report_type = 'Job Report'
    mod._last_customer_facing = False
    mod._last_filters = {}
    _populate_report_table(mod, report_def)

    _mock_export_dialog(monkeypatch, 'pdf', 'disk')
    out = tmp_path / 'out.pdf'
    monkeypatch.setattr(QFileDialog, 'getSaveFileName', staticmethod(lambda *_a, **_k: (str(out), '')))
    errors, infos = [], []
    monkeypatch.setattr(mod, 'show_error', lambda title, _msg: errors.append(title))
    monkeypatch.setattr(mod, 'show_info', lambda title, _msg: infos.append(title))

    mod.export_report()

    assert errors == ["Export Failed"]
    assert infos == []


def test_customer_facing_filename_replaces_control_characters():
    # CodeRabbit, PR #360: a tab survives sanitize_filename(), and Windows
    # refuses it in a file name -- the "Open with default program" export
    # writes this name with no Save dialog to fix it in.
    name = _customer_facing_export_filename('Acme\tInc\r', 'Job Report', 'csv')
    assert name.startswith('JD-Acme_Inc_-JobReport')
    assert not any(ord(ch) < 32 or ord(ch) == 127 for ch in name)


def test_alias_lookup_survives_a_config_dir_that_cannot_be_created(tmp_path, monkeypatch):
    # CodeRabbit, PR #360: get_config_dir() creates the folder and raised
    # before the alias file's error handler, stopping the export.
    def broken_config_dir():
        raise FileExistsError("a file is in the way")

    monkeypatch.setattr(reporting_module, 'get_config_dir', broken_config_dir)
    cf_root = tmp_path / 'customer_files'
    (cf_root / 'Acme').mkdir(parents=True)
    mod = ReportingModule()
    mod.initialize(_make_app_context(tmp_path, cf_root))

    assert mod._load_customer_aliases() == {}
    assert mod._customer_reports_dir('Acme') == str(cf_root / 'Acme' / 'Reports')


def _single_customer_export(tmp_path, monkeypatch, save_result, *, reports_exists=False, write=None):
    """Run export_report() for one customer (Acme) with the Save dialog
    returning save_result. Returns (module, reports folder, errors)."""
    cf_root = tmp_path / 'customer_files'
    reports = cf_root / 'Acme' / 'Reports'
    (cf_root / 'Acme').mkdir(parents=True)
    if reports_exists:
        reports.mkdir()
    report_def = REPORTS['Job Report']
    mod = ReportingModule()
    mod.initialize(_make_app_context(tmp_path, cf_root))
    mod._last_report_type = 'Job Report'
    mod._last_customer_facing = False
    mod._last_filters = {'customers': ['Acme']}
    _populate_report_table(mod, report_def)
    mod.generate_report_btn = _FakeButton()
    mod.report_status_label = _FakeLabel()
    _mock_export_dialog(monkeypatch, 'xlsx', 'disk')
    monkeypatch.setattr(QFileDialog, 'getSaveFileName', staticmethod(lambda *_a, **_k: save_result(mod, reports)))
    monkeypatch.setattr(mod, '_export_xlsx', write or (lambda path: open(path, 'wb').close()))
    errors = []
    monkeypatch.setattr(mod, 'show_error', lambda title, _msg: errors.append(title))
    monkeypatch.setattr(mod, 'show_info', lambda *_a: None)
    mod.export_report()
    return mod, reports, errors


def test_cancelled_export_removes_the_reports_folder_it_created(qapp, tmp_path, monkeypatch):
    # CodeRabbit, PR #360: the folder is created so the Save dialog can open
    # in it; Cancel must not leave it behind on the shared drive.
    _mod, reports, _errors = _single_customer_export(tmp_path, monkeypatch, lambda _m, _r: ('', ''))
    assert not reports.exists()


def test_cancelled_export_keeps_a_reports_folder_that_already_existed(qapp, tmp_path, monkeypatch):
    _mod, reports, _errors = _single_customer_export(
        tmp_path, monkeypatch, lambda _m, _r: ('', ''), reports_exists=True)
    assert reports.is_dir()


def test_export_saved_into_the_new_reports_folder_keeps_it(qapp, tmp_path, monkeypatch):
    _mod, reports, _errors = _single_customer_export(
        tmp_path, monkeypatch, lambda _m, r: (str(r / 'chosen.xlsx'), ''))
    assert (reports / 'chosen.xlsx').is_file()


def test_export_saved_elsewhere_removes_the_unused_reports_folder(qapp, tmp_path, monkeypatch):
    _mod, reports, _errors = _single_customer_export(
        tmp_path, monkeypatch, lambda _m, _r: (str(tmp_path / 'elsewhere.xlsx'), ''))
    assert (tmp_path / 'elsewhere.xlsx').is_file()
    assert not reports.exists()


def test_abandoned_export_removes_the_reports_folder_it_created(qapp, tmp_path, monkeypatch):
    def report_lands_during_dialog(mod, reports):
        report_def = REPORTS['Job Report']
        mod._on_report_rows([{key: 'new' for key in report_def.columns}], 'Job Report', {}, False, False)
        return (str(reports / 'chosen.xlsx'), '')

    _mod, reports, errors = _single_customer_export(tmp_path, monkeypatch, report_lands_during_dialog)
    assert errors == ["Report Changed"]
    assert not reports.exists()


def test_failed_export_removes_the_reports_folder_it_created(qapp, tmp_path, monkeypatch):
    def failing_write(_path):
        raise OSError("disk full")

    _mod, reports, errors = _single_customer_export(
        tmp_path, monkeypatch, lambda _m, r: (str(r / 'chosen.xlsx'), ''), write=failing_write)
    assert errors == ["Export Failed"]
    assert not reports.exists()
