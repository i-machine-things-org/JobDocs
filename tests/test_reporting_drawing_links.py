"""Tests for ReportingModule._resolve_drawing_links() -- the xlsx-export
hyperlink lookup that lets a Job Report's Drawing column open its blueprint
PDF when clicked (modules/reporting/module.py), internal-report-only sibling
of _resolve_job_links() (tests/test_reporting_job_links.py).

Returns one URI-or-None per ROW (parallel to the input lists), not a dict
keyed by drawing text -- see _resolve_drawing_links()'s own docstring for
why a shared-text key is unsafe here (CodeRabbit finding on PR #357).

Uses a real AppContext + real (file-backed, tmp_path) SearchIndex, same
pattern as test_reporting_job_links.py -- bp_files rows are inserted
directly via sqlite (same as tests/test_search_index.py's _insert_bp_file),
since SearchIndex has no incremental add_bp_file() to call instead.
"""

import json
import os
import sqlite3

import pytest

pytest.importorskip("PyQt6")

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from core.app_context import AppContext  # noqa: E402
from modules.reporting import module as reporting_module  # noqa: E402
from modules.reporting.module import ReportingModule  # noqa: E402


@pytest.fixture(scope="module")
def qapp():
    # Only the xlsx test builds a real QTableWidget, which needs one.
    from PyQt6.QtWidgets import QApplication
    yield QApplication.instance() or QApplication([])


@pytest.fixture(autouse=True)
def _isolated_alias_config_dir(tmp_path, monkeypatch):
    """Drawing lookups resolve each row's customer through
    customer_aliases.json under get_config_dir() -- point that at an empty
    per-test dir so the real machine's aliases never leak in. Returns the
    dir so a test can write its own aliases file.
    """
    config_dir = tmp_path / '_aliases_config'
    config_dir.mkdir()
    monkeypatch.setattr(reporting_module, 'get_config_dir', lambda: config_dir)
    return config_dir


def _make_app_context(tmp_path, cf_root, bp_root=None):
    return AppContext(
        settings={
            'job_folder_structure': '{customer}/{job_folder}',
            'customer_files_dir': str(cf_root),
            'blueprints_dir': str(bp_root) if bp_root else '',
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


def _insert_bp_file(index, *, filename, dir_path, prefix='BP', customer='Acme', mtime=1.0):
    name_no_ext = filename.rsplit('.', 1)[0]
    with sqlite3.connect(str(index._db_path)) as conn:
        conn.execute(
            """INSERT INTO bp_files (prefix, customer, filename, name_no_ext, dir_path, rel_path, mtime)
               VALUES (?, ?, ?, ?, ?, ?, ?)""",
            (prefix, customer, filename, name_no_ext, dir_path, '.', mtime),
        )


def _make_module(ctx):
    mod = ReportingModule()
    mod.initialize(ctx)
    return mod


def test_resolves_drawing_via_blueprints_index(tmp_path):
    cf_root = tmp_path / 'customer_files'
    bp_root = tmp_path / 'blueprints'
    drawing_dir = bp_root / 'Acme'
    drawing_dir.mkdir(parents=True)
    (drawing_dir / 'DWG-A rev2.pdf').write_bytes(b'%PDF-1.4 fake')

    ctx = _make_app_context(tmp_path, cf_root, bp_root)
    _insert_bp_file(ctx.get_search_index(), filename='DWG-A rev2.pdf', dir_path=str(drawing_dir))

    mod = _make_module(ctx)
    result = mod._resolve_drawing_links(['30309'], ['DWG-A'])

    assert result == [(drawing_dir / 'DWG-A rev2.pdf').as_uri()]


def test_falls_back_to_job_folder_when_not_in_blueprints_index(tmp_path):
    """A blueprint added job-only (never linked into blueprints_dir, e.g.
    via "Add to Existing" with dest='job') must still resolve by checking
    the job's own resolved folder.
    """
    cf_root = tmp_path / 'customer_files'
    job_dir = cf_root / 'Acme' / '30309_Bracket'
    job_dir.mkdir(parents=True)
    (job_dir / 'DWG-A.pdf').write_bytes(b'%PDF-1.4 fake')

    ctx = _make_app_context(tmp_path, cf_root)
    ctx.get_search_index().add_job('', 'Acme', '30309', 'Bracket', [], str(job_dir))

    mod = _make_module(ctx)
    result = mod._resolve_drawing_links(['30309'], ['DWG-A'])

    assert result == [(job_dir / 'DWG-A.pdf').as_uri()]


def test_blueprints_index_takes_priority_over_job_folder(tmp_path):
    cf_root = tmp_path / 'customer_files'
    bp_root = tmp_path / 'blueprints'
    job_dir = cf_root / 'Acme' / '30309_Bracket'
    job_dir.mkdir(parents=True)
    (job_dir / 'DWG-A.pdf').write_bytes(b'%PDF-1.4 fake job copy')
    drawing_dir = bp_root / 'Acme'
    drawing_dir.mkdir(parents=True)
    (drawing_dir / 'DWG-A.pdf').write_bytes(b'%PDF-1.4 fake blueprints copy')

    ctx = _make_app_context(tmp_path, cf_root, bp_root)
    ctx.get_search_index().add_job('', 'Acme', '30309', 'Bracket', [], str(job_dir))
    _insert_bp_file(ctx.get_search_index(), filename='DWG-A.pdf', dir_path=str(drawing_dir))

    mod = _make_module(ctx)
    result = mod._resolve_drawing_links(['30309'], ['DWG-A'])

    assert result == [(drawing_dir / 'DWG-A.pdf').as_uri()]


def test_stale_blueprint_index_entry_falls_through_to_job_folder(tmp_path):
    """CodeRabbit finding on PR #357: a bp_files row pointing at a PDF
    that's since been deleted must not suppress the job-folder fallback --
    only a VALID indexed match should take priority over it.
    """
    cf_root = tmp_path / 'customer_files'
    bp_root = tmp_path / 'blueprints'
    job_dir = cf_root / 'Acme' / '30309_Bracket'
    job_dir.mkdir(parents=True)
    (job_dir / 'DWG-A.pdf').write_bytes(b'%PDF-1.4 fake job copy')
    drawing_dir = bp_root / 'Acme'
    drawing_dir.mkdir(parents=True)
    # Indexed in bp_files, but the file itself was never actually created --
    # simulates a stale index entry for a since-deleted/moved file.

    ctx = _make_app_context(tmp_path, cf_root, bp_root)
    ctx.get_search_index().add_job('', 'Acme', '30309', 'Bracket', [], str(job_dir))
    _insert_bp_file(ctx.get_search_index(), filename='DWG-A.pdf', dir_path=str(drawing_dir))

    mod = _make_module(ctx)
    result = mod._resolve_drawing_links(['30309'], ['DWG-A'])

    assert result == [(job_dir / 'DWG-A.pdf').as_uri()]


def test_different_jobs_sharing_drawing_text_each_get_their_own_pdf(tmp_path):
    """CodeRabbit finding on PR #357: two DIFFERENT jobs sharing the exact
    same Drawing cell text, each with its OWN distinct job-only PDF, must
    each resolve to THEIR OWN file -- not have one job's row silently
    overwrite the other's in a shared-by-value map.
    """
    cf_root = tmp_path / 'customer_files'
    job_dir_1 = cf_root / 'Acme' / '10001_PartA'
    job_dir_1.mkdir(parents=True)
    (job_dir_1 / 'DWG-SHARED.pdf').write_bytes(b'%PDF-1.4 job 1 copy')
    job_dir_2 = cf_root / 'Acme' / '10002_PartB'
    job_dir_2.mkdir(parents=True)
    (job_dir_2 / 'DWG-SHARED.pdf').write_bytes(b'%PDF-1.4 job 2 copy')

    ctx = _make_app_context(tmp_path, cf_root)
    ctx.get_search_index().add_job('', 'Acme', '10001', 'PartA', [], str(job_dir_1))
    ctx.get_search_index().add_job('', 'Acme', '10002', 'PartB', [], str(job_dir_2))

    mod = _make_module(ctx)
    result = mod._resolve_drawing_links(['10001', '10002'], ['DWG-SHARED', 'DWG-SHARED'])

    assert result == [
        (job_dir_1 / 'DWG-SHARED.pdf').as_uri(),
        (job_dir_2 / 'DWG-SHARED.pdf').as_uri(),
    ]


def test_same_drawing_number_resolves_independently_per_job(tmp_path):
    """Two different jobs sharing the same drawing value: one has its PDF
    only in its own job folder, the other has no PDF anywhere. Each row
    gets its own independent result (None for the one with no PDF).
    """
    cf_root = tmp_path / 'customer_files'
    job_dir_1 = cf_root / 'Acme' / '10001_PartA'
    job_dir_1.mkdir(parents=True)
    job_dir_2 = cf_root / 'Acme' / '10002_PartB'
    job_dir_2.mkdir(parents=True)
    (job_dir_2 / 'DWG-SHARED.pdf').write_bytes(b'%PDF-1.4 fake')

    ctx = _make_app_context(tmp_path, cf_root)
    ctx.get_search_index().add_job('', 'Acme', '10001', 'PartA', [], str(job_dir_1))
    ctx.get_search_index().add_job('', 'Acme', '10002', 'PartB', [], str(job_dir_2))

    mod = _make_module(ctx)
    result = mod._resolve_drawing_links(['10001', '10002'], ['DWG-SHARED', 'DWG-SHARED'])

    assert result == [None, (job_dir_2 / 'DWG-SHARED.pdf').as_uri()]


def test_unresolved_drawing_is_simply_omitted(tmp_path):
    cf_root = tmp_path / 'customer_files'
    job_dir = cf_root / 'Acme' / '30309_Bracket'
    job_dir.mkdir(parents=True)

    ctx = _make_app_context(tmp_path, cf_root)
    ctx.get_search_index().add_job('', 'Acme', '30309', 'Bracket', [], str(job_dir))

    mod = _make_module(ctx)
    result = mod._resolve_drawing_links(['30309'], ['DWG-NOPE'])

    assert result == [None]


def test_blank_drawing_values_are_skipped(tmp_path):
    # A populated-but-non-matching index (not an empty one -- that's covered
    # separately below) with blank/whitespace-only Drawing cells must not
    # raise or produce any link entries.
    cf_root = tmp_path / 'customer_files'
    job_dir = cf_root / 'Acme' / '30309_Bracket'
    job_dir.mkdir(parents=True)
    ctx = _make_app_context(tmp_path, cf_root)
    ctx.get_search_index().add_job('', 'Acme', '30309', 'Bracket', [], str(job_dir))

    mod = _make_module(ctx)
    result = mod._resolve_drawing_links(['30309', '30309'], ['', '   '])

    assert result == [None, None]


def test_empty_index_returns_no_links(tmp_path):
    cf_root = tmp_path / 'customer_files'
    ctx = _make_app_context(tmp_path, cf_root)

    mod = _make_module(ctx)
    result = mod._resolve_drawing_links(['30309'], ['DWG-A'])

    assert result == [None]


def test_customer_scoping_resolves_both_rows_a_cross_customer_refusal_cannot(tmp_path):
    """Regression guard (CodeRabbit follow-up, PR #357, discussion_r4894150639):
    passing each row's own customer scopes the lookup instead of relying on
    find_blueprint_pdfs()'s after-the-fact ambiguity check -- the exact
    same two-customer setup that test_cross_customer_match_is_refused
    refuses (unscoped) resolves correctly here once each row's customer is
    known.
    """
    cf_root = tmp_path / 'customer_files'
    bp_root = tmp_path / 'blueprints'
    acme_dir = bp_root / 'Acme'
    acme_dir.mkdir(parents=True)
    (acme_dir / 'DWG-A.pdf').write_bytes(b'%PDF-1.4 acme copy')
    beta_dir = bp_root / 'Beta'
    beta_dir.mkdir(parents=True)
    (beta_dir / 'DWG-A.pdf').write_bytes(b'%PDF-1.4 beta copy')

    ctx = _make_app_context(tmp_path, cf_root, bp_root)
    _insert_bp_file(ctx.get_search_index(), filename='DWG-A.pdf', dir_path=str(acme_dir), customer='Acme')
    _insert_bp_file(ctx.get_search_index(), filename='DWG-A.pdf', dir_path=str(beta_dir), customer='Beta')

    mod = _make_module(ctx)
    result = mod._resolve_drawing_links(['10001', '10002'], ['DWG-A', 'DWG-A'], ['Acme', 'Beta'])

    assert result == [(acme_dir / 'DWG-A.pdf').as_uri(), (beta_dir / 'DWG-A.pdf').as_uri()]


def test_customer_scoping_prevents_wrong_customer_link_when_only_one_is_indexed(tmp_path):
    """Regression guard (CodeRabbit follow-up, PR #357, discussion_r4894150639):
    the specific gap the between-customer refusal above can't catch -- when
    ONLY Beta's PDF is indexed (Acme's own PDF exists only in its job
    folder, not indexed at all), find_blueprint_pdfs()'s ambiguity check
    never fires (only one customer's rows match at all), so without
    customer scoping Beta's indexed PDF would be silently handed to Acme's
    row. With scoping, Acme's row correctly misses the index lookup and
    falls through to its own job-folder PDF instead.
    """
    cf_root = tmp_path / 'customer_files'
    bp_root = tmp_path / 'blueprints'
    beta_dir = bp_root / 'Beta'
    beta_dir.mkdir(parents=True)
    (beta_dir / 'DWG-SHARED.pdf').write_bytes(b'%PDF-1.4 beta copy')
    acme_job_dir = cf_root / 'Acme' / '10001_PartA'
    acme_job_dir.mkdir(parents=True)
    (acme_job_dir / 'DWG-SHARED.pdf').write_bytes(b'%PDF-1.4 acme job-folder copy')

    ctx = _make_app_context(tmp_path, cf_root, bp_root)
    _insert_bp_file(ctx.get_search_index(), filename='DWG-SHARED.pdf', dir_path=str(beta_dir), customer='Beta')
    ctx.get_search_index().add_job('', 'Acme', '10001', 'PartA', [], str(acme_job_dir))

    mod = _make_module(ctx)
    result = mod._resolve_drawing_links(['10001'], ['DWG-SHARED'], ['Acme'])

    assert result == [(acme_job_dir / 'DWG-SHARED.pdf').as_uri()]


def test_cross_customer_match_is_refused(tmp_path):
    """SearchIndex.find_blueprint_pdfs() refuses an ambiguous match across
    two different customers' blueprint folders -- confirm that refusal
    propagates through to a None result rather than linking to the wrong
    customer's file (CodeRabbit finding on PR #357).
    """
    cf_root = tmp_path / 'customer_files'
    bp_root = tmp_path / 'blueprints'
    acme_dir = bp_root / 'Acme'
    acme_dir.mkdir(parents=True)
    (acme_dir / 'DWG-A.pdf').write_bytes(b'%PDF-1.4 acme copy')
    beta_dir = bp_root / 'Beta'
    beta_dir.mkdir(parents=True)
    (beta_dir / 'DWG-A.pdf').write_bytes(b'%PDF-1.4 beta copy')

    ctx = _make_app_context(tmp_path, cf_root, bp_root)
    _insert_bp_file(ctx.get_search_index(), filename='DWG-A.pdf', dir_path=str(acme_dir), customer='Acme')
    _insert_bp_file(ctx.get_search_index(), filename='DWG-A.pdf', dir_path=str(beta_dir), customer='Beta')

    mod = _make_module(ctx)
    result = mod._resolve_drawing_links(['30309'], ['DWG-A'])

    assert result == [None]


def test_confirmed_alias_scopes_the_lookup_to_the_real_folder_name(tmp_path, _isolated_alias_config_dir):
    """CodeRabbit, PR #360: the index stores the real folder name and
    compares it exactly, so scoping by the raw JobBOSS value ("FABCO SYS")
    missed a drawing filed under the confirmed folder "Fabco Systems LLC".
    """
    cf_root = tmp_path / 'customer_files'
    (cf_root / 'Fabco Systems LLC').mkdir(parents=True)
    bp_root = tmp_path / 'blueprints'
    drawing_dir = bp_root / 'Fabco Systems LLC'
    drawing_dir.mkdir(parents=True)
    (drawing_dir / 'DWG-A.pdf').write_bytes(b'%PDF-1.4 fake')
    (_isolated_alias_config_dir / 'customer_aliases.json').write_text(
        json.dumps({'FABCO SYS': 'Fabco Systems LLC'}), encoding='utf-8',
    )

    ctx = _make_app_context(tmp_path, cf_root, bp_root)
    _insert_bp_file(ctx.get_search_index(), filename='DWG-A.pdf', dir_path=str(drawing_dir),
                    customer='Fabco Systems LLC')

    mod = _make_module(ctx)
    result = mod._resolve_drawing_links(['10001'], ['DWG-A'], ['FABCO SYS'])

    assert result == [(drawing_dir / 'DWG-A.pdf').as_uri()]


def test_raw_customer_value_still_matches_a_blueprint_folder_named_like_it(tmp_path):
    # The customer-files folder matched an abbreviation, but the blueprints
    # tree kept a folder named exactly like the JobBOSS value -- that match
    # must survive the name resolution above.
    cf_root = tmp_path / 'customer_files'
    (cf_root / 'Fabco Systems LLC').mkdir(parents=True)
    bp_root = tmp_path / 'blueprints'
    drawing_dir = bp_root / 'FABCO SYS'
    drawing_dir.mkdir(parents=True)
    (drawing_dir / 'DWG-A.pdf').write_bytes(b'%PDF-1.4 fake')

    ctx = _make_app_context(tmp_path, cf_root, bp_root)
    _insert_bp_file(ctx.get_search_index(), filename='DWG-A.pdf', dir_path=str(drawing_dir), customer='FABCO SYS')

    mod = _make_module(ctx)
    result = mod._resolve_drawing_links(['10001'], ['DWG-A'], ['FABCO SYS'])

    assert result == [(drawing_dir / 'DWG-A.pdf').as_uri()]


def test_alias_stops_the_raw_name_matching_another_customers_blueprint_folder(tmp_path, _isolated_alias_config_dir):
    """CodeRabbit, PR #360: an alias is how a user fixes a JobBOSS name that
    exactly matches a different customer's folder. Here JobBOSS "ACME" is
    Acme Tool Inc, while the "ACME" folders belong to another company, so
    the raw-name blueprint match must not be linked -- and must not stop
    the job-folder fallback from finding the row's own PDF.
    """
    cf_root = tmp_path / 'customer_files'
    (cf_root / 'ACME').mkdir(parents=True)
    job_dir = cf_root / 'Acme Tool Inc' / '10001_Bracket'
    job_dir.mkdir(parents=True)
    (job_dir / 'DWG-A.pdf').write_bytes(b'%PDF-1.4 the right copy')
    bp_root = tmp_path / 'blueprints'
    other_dir = bp_root / 'ACME'
    other_dir.mkdir(parents=True)
    (other_dir / 'DWG-A.pdf').write_bytes(b'%PDF-1.4 the other company')
    (_isolated_alias_config_dir / 'customer_aliases.json').write_text(
        json.dumps({'ACME': 'Acme Tool Inc'}), encoding='utf-8',
    )

    ctx = _make_app_context(tmp_path, cf_root, bp_root)
    _insert_bp_file(ctx.get_search_index(), filename='DWG-A.pdf', dir_path=str(other_dir), customer='ACME')
    ctx.get_search_index().add_job('', 'Acme Tool Inc', '10001', 'Bracket', [], str(job_dir))

    mod = _make_module(ctx)
    result = mod._resolve_drawing_links(['10001'], ['DWG-A'], ['ACME'])

    assert result == [(job_dir / 'DWG-A.pdf').as_uri()]


def test_resolved_customer_name_never_links_another_customers_drawing(tmp_path, _isolated_alias_config_dir):
    cf_root = tmp_path / 'customer_files'
    (cf_root / 'Fabco Systems LLC').mkdir(parents=True)
    bp_root = tmp_path / 'blueprints'
    beta_dir = bp_root / 'Beta'
    beta_dir.mkdir(parents=True)
    (beta_dir / 'DWG-A.pdf').write_bytes(b'%PDF-1.4 beta copy')
    (_isolated_alias_config_dir / 'customer_aliases.json').write_text(
        json.dumps({'FABCO SYS': 'Fabco Systems LLC'}), encoding='utf-8',
    )

    ctx = _make_app_context(tmp_path, cf_root, bp_root)
    _insert_bp_file(ctx.get_search_index(), filename='DWG-A.pdf', dir_path=str(beta_dir), customer='Beta')

    mod = _make_module(ctx)
    result = mod._resolve_drawing_links(['10001'], ['DWG-A'], ['FABCO SYS'])

    assert result == [None]


def test_job_folder_fallback_never_uses_another_customers_folder(tmp_path):
    """CodeRabbit, PR #360: the job-folder fallback looked up "30274" without
    a customer and took the newest folder, so Acme's row could link the
    drawing inside a newer Beta folder that starts with the same digits.
    """
    cf_root = tmp_path / 'customer_files'
    acme_dir = cf_root / 'Acme' / '30274_Frame'
    beta_dir = cf_root / 'Beta' / '30274_Other'
    acme_dir.mkdir(parents=True)
    beta_dir.mkdir(parents=True)
    (beta_dir / 'DWG-A.pdf').write_bytes(b'%PDF-1.4 beta copy')

    ctx = _make_app_context(tmp_path, cf_root)
    ctx.get_search_index().add_job('', 'Acme', '30274', 'Frame', [], str(acme_dir), mtime=1.0)
    ctx.get_search_index().add_job('', 'Beta', '30274', 'Other', [], str(beta_dir), mtime=2.0)

    mod = _make_module(ctx)
    assert mod._resolve_drawing_links(['30274A'], ['DWG-A'], ['Acme']) == [None]

    (acme_dir / 'DWG-A.pdf').write_bytes(b'%PDF-1.4 acme copy')
    assert mod._resolve_drawing_links(['30274A'], ['DWG-A'], ['Acme']) == [(acme_dir / 'DWG-A.pdf').as_uri()]


@pytest.mark.parametrize('blank', ['', '   ', None])
def test_blank_customer_never_links_another_customers_drawing(tmp_path, blank):
    # CodeRabbit, PR #360: a blank Customer cell ran both the blueprints-index
    # lookup and the job-folder fallback unscoped, so a row could link Beta's
    # indexed PDF or the PDF in Beta's job folder.
    cf_root = tmp_path / 'customer_files'
    bp_root = tmp_path / 'blueprints'
    bp_dir = bp_root / 'Beta'
    bp_dir.mkdir(parents=True)
    (bp_dir / 'DWG-B.pdf').write_bytes(b'%PDF-1.4 beta blueprint')
    job_dir = cf_root / 'Beta' / '30274_Other'
    job_dir.mkdir(parents=True)
    (job_dir / 'DWG-A.pdf').write_bytes(b'%PDF-1.4 beta job-folder copy')

    ctx = _make_app_context(tmp_path, cf_root, bp_root)
    _insert_bp_file(ctx.get_search_index(), filename='DWG-B.pdf', dir_path=str(bp_dir), customer='Beta')
    ctx.get_search_index().add_job('', 'Beta', '30274', 'Other', [], str(job_dir))

    mod = _make_module(ctx)
    # Unscoped (no customer column) both would link -- so the fixture can.
    assert mod._resolve_drawing_links(['30274', '30274'], ['DWG-A', 'DWG-B']) == [
        (job_dir / 'DWG-A.pdf').as_uri(), (bp_dir / 'DWG-B.pdf').as_uri(),
    ]
    assert mod._resolve_drawing_links(['30274', '30274'], ['DWG-A', 'DWG-B'], [blank, blank]) == [None, None]


def test_job_folder_fallback_skips_a_directory_named_like_a_pdf(tmp_path):
    # CodeRabbit, PR #360: os.listdir() also returns directories, and one
    # named "DWG-A.pdf" must never be linked as the drawing.
    cf_root = tmp_path / 'customer_files'
    job_dir = cf_root / 'Acme' / '30309_Bracket'
    (job_dir / 'DWG-A.pdf').mkdir(parents=True)

    ctx = _make_app_context(tmp_path, cf_root)
    ctx.get_search_index().add_job('', 'Acme', '30309', 'Bracket', [], str(job_dir))

    mod = _make_module(ctx)
    assert mod._resolve_drawing_links(['30309'], ['DWG-A'], ['Acme']) == [None]

    (job_dir / 'DWG-A rev2.pdf').write_bytes(b'%PDF-1.4 real file')
    assert mod._resolve_drawing_links(['30309'], ['DWG-A'], ['Acme']) == [(job_dir / 'DWG-A rev2.pdf').as_uri()]


def test_job_folder_fallback_checks_the_sub_jobs_folder_then_its_parents(tmp_path):
    cf_root = tmp_path / 'customer_files'
    parent_dir = cf_root / 'Acme' / '30274_Frame'
    sub_dir = cf_root / 'Acme' / '30274A_Bracket'
    parent_dir.mkdir(parents=True)
    sub_dir.mkdir(parents=True)
    (parent_dir / 'DWG-P.pdf').write_bytes(b'%PDF-1.4 parent copy')
    (sub_dir / 'DWG-S.pdf').write_bytes(b'%PDF-1.4 sub-job copy')
    ctx = _make_app_context(tmp_path, cf_root)
    ctx.get_search_index().add_job('', 'Acme', '30274', 'Frame', [], str(parent_dir), mtime=1.0)
    ctx.get_search_index().add_job('', 'Acme', '30274A', 'Bracket', [], str(sub_dir), mtime=2.0)

    mod = _make_module(ctx)
    result = mod._resolve_drawing_links(['30274A', '30274A'], ['DWG-S', 'DWG-P'], ['Acme', 'Acme'])

    assert result == [(sub_dir / 'DWG-S.pdf').as_uri(), (parent_dir / 'DWG-P.pdf').as_uri()]


def test_older_indexed_revision_is_linked_when_the_newest_was_deleted(tmp_path):
    # CodeRabbit, PR #360: only the newest indexed hit was returned, so
    # deleting rev2 hid rev1, which is still on disk.
    cf_root = tmp_path / 'customer_files'
    bp_root = tmp_path / 'blueprints'
    drawing_dir = bp_root / 'Acme'
    drawing_dir.mkdir(parents=True)
    (drawing_dir / 'DWG-A rev1.pdf').write_bytes(b'%PDF-1.4 rev1')

    ctx = _make_app_context(tmp_path, cf_root, bp_root)
    index = ctx.get_search_index()
    _insert_bp_file(index, filename='DWG-A rev1.pdf', dir_path=str(drawing_dir), mtime=1.0)
    _insert_bp_file(index, filename='DWG-A rev2.pdf', dir_path=str(drawing_dir), mtime=2.0)  # deleted since

    mod = _make_module(ctx)
    result = mod._resolve_drawing_links(['30309'], ['DWG-A'], ['Acme'])

    assert result == [(drawing_dir / 'DWG-A rev1.pdf').as_uri()]


def test_indexed_drawing_outside_the_configured_blueprint_root_is_not_linked(tmp_path):
    # CodeRabbit, PR #360: index rows from a root since removed from
    # Settings stay until an index update purges them; the old share may
    # still be reachable.
    cf_root = tmp_path / 'customer_files'
    bp_root = tmp_path / 'blueprints'
    bp_root.mkdir()
    old_dir = tmp_path / 'old_blueprints' / 'Acme'
    old_dir.mkdir(parents=True)
    (old_dir / 'DWG-A.pdf').write_bytes(b'%PDF-1.4 old share')

    ctx = _make_app_context(tmp_path, cf_root, bp_root)
    _insert_bp_file(ctx.get_search_index(), filename='DWG-A.pdf', dir_path=str(old_dir))

    mod = _make_module(ctx)
    assert mod._resolve_drawing_links(['30309'], ['DWG-A'], ['Acme']) == [None]


def test_job_folder_outside_the_configured_customer_root_is_not_searched(tmp_path):
    cf_root = tmp_path / 'customer_files'
    (cf_root / 'Acme').mkdir(parents=True)
    old_job_dir = tmp_path / 'old_customer_files' / 'Acme' / '30309_Bracket'
    old_job_dir.mkdir(parents=True)
    (old_job_dir / 'DWG-A.pdf').write_bytes(b'%PDF-1.4 old share')

    ctx = _make_app_context(tmp_path, cf_root)
    ctx.get_search_index().add_job('', 'Acme', '30309', 'Bracket', [], str(old_job_dir))

    mod = _make_module(ctx)
    assert mod._resolve_drawing_links(['30309'], ['DWG-A'], ['Acme']) == [None]


def _symlink_or_skip(target, link):
    try:
        os.symlink(target, link)
    except (OSError, NotImplementedError):
        pytest.skip("can't create symlinks here")


def test_job_folder_symlink_into_a_removed_blueprint_root_is_not_linked(tmp_path):
    # CodeRabbit, PR #363: with link_type 'symbolic', a job's PDF is a
    # symlink into blueprint storage. Its folder is under the customer
    # root, but the file it opens can be on a blueprint root since removed
    # from Settings.
    cf_root = tmp_path / 'customer_files'
    bp_root = tmp_path / 'blueprints'
    bp_root.mkdir()
    old_pdf = tmp_path / 'old_blueprints' / 'Acme' / 'DWG-A.pdf'
    old_pdf.parent.mkdir(parents=True)
    old_pdf.write_bytes(b'%PDF-1.4 old share')
    job_dir = cf_root / 'Acme' / '30309_Bracket'
    job_dir.mkdir(parents=True)
    _symlink_or_skip(old_pdf, job_dir / 'DWG-A.pdf')

    ctx = _make_app_context(tmp_path, cf_root, bp_root)
    ctx.get_search_index().add_job('', 'Acme', '30309', 'Bracket', [], str(job_dir))

    mod = _make_module(ctx)
    assert mod._resolve_drawing_links(['30309'], ['DWG-A'], ['Acme']) == [None]

    # The refused link doesn't stop the search: a real copy next to it is
    # still found.
    (job_dir / 'DWG-A rev1.pdf').write_bytes(b'%PDF-1.4 real file')
    assert mod._resolve_drawing_links(['30309'], ['DWG-A'], ['Acme']) == [(job_dir / 'DWG-A rev1.pdf').as_uri()]


def test_job_folder_symlink_into_a_configured_blueprint_root_is_linked(tmp_path):
    cf_root = tmp_path / 'customer_files'
    bp_pdf = tmp_path / 'blueprints' / 'Acme' / 'DWG-A.pdf'
    bp_pdf.parent.mkdir(parents=True)
    bp_pdf.write_bytes(b'%PDF-1.4 blueprint')
    job_dir = cf_root / 'Acme' / '30309_Bracket'
    job_dir.mkdir(parents=True)
    _symlink_or_skip(bp_pdf, job_dir / 'DWG-A.pdf')

    ctx = _make_app_context(tmp_path, cf_root, tmp_path / 'blueprints')
    ctx.get_search_index().add_job('', 'Acme', '30309', 'Bracket', [], str(job_dir))

    mod = _make_module(ctx)
    assert mod._resolve_drawing_links(['30309'], ['DWG-A'], ['Acme']) == [(job_dir / 'DWG-A.pdf').as_uri()]


def test_a_shared_job_folder_is_listed_once_per_export(tmp_path, monkeypatch):
    # CodeRabbit, PR #360: sub-jobs without their own folder all fall back
    # to the parent's, which was listed once per row. Each row must still
    # get its own drawing.
    cf_root = tmp_path / 'customer_files'
    parent_dir = cf_root / 'Acme' / '30274_Frame'
    parent_dir.mkdir(parents=True)
    for name in ('DWG-A.pdf', 'DWG-B.pdf', 'DWG-C.pdf'):
        (parent_dir / name).write_bytes(b'%PDF-1.4 fake')
    ctx = _make_app_context(tmp_path, cf_root)
    ctx.get_search_index().add_job('', 'Acme', '30274', 'Frame', [], str(parent_dir))

    listed = []
    real_listdir = os.listdir

    def counting_listdir(path='.'):
        listed.append(os.fspath(path))
        return real_listdir(path)

    monkeypatch.setattr(os, 'listdir', counting_listdir)
    mod = _make_module(ctx)
    result = mod._resolve_drawing_links(
        ['30274A', '30274B', '30274C'], ['DWG-A', 'DWG-B', 'DWG-C'], ['Acme', 'Acme', 'Acme'])

    assert result == [(parent_dir / name).as_uri() for name in ('DWG-A.pdf', 'DWG-B.pdf', 'DWG-C.pdf')]
    assert listed.count(str(parent_dir)) == 1


def test_xlsx_links_a_drawing_whose_cell_text_gets_escaped(qapp, tmp_path):
    """CodeRabbit, PR #360: the Drawing "-076A" is written as "'-076A" so
    Excel can't read it as a formula. Links were resolved from that escaped
    text and never matched "-076A.pdf"; they must come from the raw value.
    """
    from openpyxl import load_workbook
    from PyQt6.QtWidgets import QTableWidget, QTableWidgetItem
    from modules.reporting.reports import REPORTS

    cf_root = tmp_path / 'customer_files'
    job_dir = cf_root / 'Acme' / '30309_Bracket'
    job_dir.mkdir(parents=True)
    bp_root = tmp_path / 'blueprints'
    drawing_dir = bp_root / 'Acme'
    drawing_dir.mkdir(parents=True)
    (drawing_dir / '-076A.pdf').write_bytes(b'%PDF-1.4 fake')
    ctx = _make_app_context(tmp_path, cf_root, bp_root)
    _insert_bp_file(ctx.get_search_index(), filename='-076A.pdf', dir_path=str(drawing_dir))
    ctx.get_search_index().add_job('', 'Acme', '30309', 'Bracket', [], str(job_dir))

    report_def = REPORTS['Job Report']
    mod = _make_module(ctx)
    mod._last_report_type = 'Job Report'
    mod._last_customer_facing = False
    mod._last_filters = {}
    table = QTableWidget()
    table.setColumnCount(len(report_def.headers))
    for col, label in enumerate(report_def.headers):
        table.setHorizontalHeaderItem(col, QTableWidgetItem(label))
    table.insertRow(0)
    values = {'customer': 'Acme', report_def.job_number_column: '30309', report_def.drawing_column: '-076A'}
    for col, key in enumerate(report_def.columns):
        table.setItem(0, col, QTableWidgetItem(values.get(key, 'x')))
    mod.report_table = table

    out = tmp_path / 'out.xlsx'
    mod._export_xlsx(str(out))

    ws = load_workbook(out).active
    cells = {cell.value: cell for row in ws.iter_rows() for cell in row if cell.value is not None}
    assert cells["'-076A"].hyperlink.target == (drawing_dir / '-076A.pdf').as_uri()
    assert cells[30309].hyperlink.target == job_dir.as_uri()  # written as a number
