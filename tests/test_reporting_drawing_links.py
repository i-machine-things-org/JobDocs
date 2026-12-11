"""Tests for ReportingModule._resolve_drawing_links() -- the xlsx-export
hyperlink lookup that lets a Job Report's Drawing column open its blueprint
PDF when clicked (modules/reporting/module.py), internal-report-only sibling
of _resolve_job_links() (tests/test_reporting_job_links.py).

Uses a real AppContext + real (file-backed, tmp_path) SearchIndex, same
pattern as test_reporting_job_links.py -- bp_files rows are inserted
directly via sqlite (same as tests/test_search_index.py's _insert_bp_file),
since SearchIndex has no incremental add_bp_file() to call instead.
"""

import os
import sqlite3

import pytest

pytest.importorskip("PyQt6")

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from core.app_context import AppContext  # noqa: E402
from modules.reporting.module import ReportingModule  # noqa: E402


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

    assert result == {'DWG-A': (drawing_dir / 'DWG-A rev2.pdf').as_uri()}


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

    assert result == {'DWG-A': (job_dir / 'DWG-A.pdf').as_uri()}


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

    assert result == {'DWG-A': (drawing_dir / 'DWG-A.pdf').as_uri()}


def test_same_drawing_number_resolves_independently_per_job(tmp_path):
    """Two different jobs sharing the same drawing value: one has its PDF
    only in its own job folder, the other has no PDF anywhere. Regression
    guard for a first-draft bug where only the FIRST row sharing a drawing
    value was ever checked against a job folder, via a naive
    `drawings.index(value)` lookup.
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

    assert result == {'DWG-SHARED': (job_dir_2 / 'DWG-SHARED.pdf').as_uri()}


def test_unresolved_drawing_is_simply_omitted(tmp_path):
    cf_root = tmp_path / 'customer_files'
    job_dir = cf_root / 'Acme' / '30309_Bracket'
    job_dir.mkdir(parents=True)

    ctx = _make_app_context(tmp_path, cf_root)
    ctx.get_search_index().add_job('', 'Acme', '30309', 'Bracket', [], str(job_dir))

    mod = _make_module(ctx)
    result = mod._resolve_drawing_links(['30309'], ['DWG-NOPE'])

    assert result == {}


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

    assert result == {}


def test_empty_index_returns_no_links(tmp_path):
    cf_root = tmp_path / 'customer_files'
    ctx = _make_app_context(tmp_path, cf_root)

    mod = _make_module(ctx)
    result = mod._resolve_drawing_links(['30309'], ['DWG-A'])

    assert result == {}
