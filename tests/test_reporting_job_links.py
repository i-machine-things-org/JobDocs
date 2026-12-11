"""Tests for ReportingModule._resolve_job_links() -- the xlsx-export
hyperlink lookup that lets a Job Report's Job ID column open its job
folder when clicked (modules/reporting/module.py).

Uses a real AppContext + real (file-backed, tmp_path) SearchIndex, same
pattern as tests/test_job_module.py, rather than a mock -- find_job_by_number()/
find_jobs_by_numbers() are thin SQL wrappers, no real benefit to mocking them.
"""

import os

import pytest

pytest.importorskip("PyQt6")

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from pathlib import Path  # noqa: E402

from core.app_context import AppContext  # noqa: E402
from modules.reporting.module import ReportingModule  # noqa: E402


def _make_app_context(tmp_path, cf_root):
    return AppContext(
        settings={
            'job_folder_structure': '{customer}/{job_folder}',
            'customer_files_dir': str(cf_root),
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


def _make_module(ctx):
    mod = ReportingModule()
    mod.initialize(ctx)
    return mod


def test_resolves_indexed_job_to_its_folder_uri(tmp_path):
    cf_root = tmp_path / 'customer_files'
    job_dir = cf_root / 'Acme' / '30309_Bracket'
    job_dir.mkdir(parents=True)

    ctx = _make_app_context(tmp_path, cf_root)
    ctx.get_search_index().add_job('', 'Acme', '30309', 'Bracket', [], str(job_dir))

    mod = _make_module(ctx)
    result = mod._resolve_job_links(['30309'])

    assert result == {'30309': Path(job_dir).as_uri()}


def test_subcomponent_job_number_resolves_via_parent_folder(tmp_path):
    """A sub-assembly's own Job value (e.g. "30274A") has no folder of its
    own -- only its numeric parent ("30274") does. See job_report.py's
    Assembly_Level comment and _JOB_NUMBER_PREFIX_RE in module.py.
    """
    cf_root = tmp_path / 'customer_files'
    job_dir = cf_root / 'Acme' / '30274_Frame'
    job_dir.mkdir(parents=True)

    ctx = _make_app_context(tmp_path, cf_root)
    ctx.get_search_index().add_job('', 'Acme', '30274', 'Frame', [], str(job_dir))

    mod = _make_module(ctx)
    result = mod._resolve_job_links(['30274A'])

    assert result == {'30274A': Path(job_dir).as_uri()}


def test_unindexed_job_number_is_simply_omitted(tmp_path):
    cf_root = tmp_path / 'customer_files'
    job_dir = cf_root / 'Acme' / '30309_Bracket'
    job_dir.mkdir(parents=True)

    ctx = _make_app_context(tmp_path, cf_root)
    ctx.get_search_index().add_job('', 'Acme', '30309', 'Bracket', [], str(job_dir))

    mod = _make_module(ctx)
    result = mod._resolve_job_links(['99999'])

    assert result == {}


def test_stale_index_entry_whose_folder_no_longer_exists_is_skipped(tmp_path):
    """A matched index row pointing at a folder that's since been renamed or
    deleted must not produce a hyperlink to a dead path.
    """
    cf_root = tmp_path / 'customer_files'
    missing_dir = cf_root / 'Acme' / '30309_Bracket'  # never created

    ctx = _make_app_context(tmp_path, cf_root)
    ctx.get_search_index().add_job('', 'Acme', '30309', 'Bracket', [], str(missing_dir))

    mod = _make_module(ctx)
    result = mod._resolve_job_links(['30309'])

    assert result == {}


def test_empty_index_returns_no_links(tmp_path):
    cf_root = tmp_path / 'customer_files'
    ctx = _make_app_context(tmp_path, cf_root)

    mod = _make_module(ctx)
    result = mod._resolve_job_links(['30309'])

    assert result == {}
