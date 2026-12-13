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
from modules.reporting import module as reporting_module  # noqa: E402
from modules.reporting.module import ReportingModule  # noqa: E402


@pytest.fixture(autouse=True)
def _isolated_alias_config_dir(tmp_path, monkeypatch):
    """Customer-scoped lookups read customer_aliases.json from
    get_config_dir() -- keep the real machine's aliases out of these tests.
    """
    config_dir = tmp_path / '_aliases_config'
    config_dir.mkdir()
    monkeypatch.setattr(reporting_module, 'get_config_dir', lambda: config_dir)
    return config_dir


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


def _two_customers_share_job_number(tmp_path):
    """Acme's real 30274 folder plus a NEWER Beta folder whose name happens
    to start with the same digits -- the case where "newest folder with
    this number" picks the wrong customer (CodeRabbit, PR #360)."""
    cf_root = tmp_path / 'customer_files'
    acme_dir = cf_root / 'Acme' / '30274_Frame'
    beta_dir = cf_root / 'Beta' / '30274_Other'
    acme_dir.mkdir(parents=True)
    beta_dir.mkdir(parents=True)
    ctx = _make_app_context(tmp_path, cf_root)
    ctx.get_search_index().add_job('', 'Acme', '30274', 'Frame', [], str(acme_dir), mtime=1.0)
    ctx.get_search_index().add_job('', 'Beta', '30274', 'Other', [], str(beta_dir), mtime=2.0)
    return ctx, acme_dir, beta_dir


def test_customer_scoping_links_the_rows_own_customer_folder_not_a_newer_one(tmp_path):
    ctx, acme_dir, _beta_dir = _two_customers_share_job_number(tmp_path)

    mod = _make_module(ctx)
    result = mod._resolve_job_links(['30274A'], ['Acme'])

    assert result == {'30274A': Path(acme_dir).as_uri()}


def test_customer_scoping_matches_the_folder_case_insensitively(tmp_path):
    ctx, acme_dir, _beta_dir = _two_customers_share_job_number(tmp_path)

    mod = _make_module(ctx)
    result = mod._resolve_job_links(['30274'], ['ACME '])

    assert result == {'30274': Path(acme_dir).as_uri()}


def test_unresolvable_customer_leaves_the_cell_unlinked(tmp_path):
    ctx, _acme_dir, _beta_dir = _two_customers_share_job_number(tmp_path)

    mod = _make_module(ctx)
    result = mod._resolve_job_links(['30274'], ['Gamma'])

    assert result == {}


def test_without_customers_a_number_shared_by_two_customers_is_unlinked(tmp_path):
    ctx, _acme_dir, _beta_dir = _two_customers_share_job_number(tmp_path)

    mod = _make_module(ctx)
    result = mod._resolve_job_links(['30274'])

    assert result == {}


@pytest.mark.parametrize('blank', ['', '   ', None])
def test_blank_customer_never_links_another_customers_folder(tmp_path, blank):
    # CodeRabbit, PR #360: a blank Customer cell resolved to '', which ran
    # the lookup unscoped -- with only Beta holding 30274, the row got Beta's
    # folder. Its customer is unknown, so the cell stays plain text.
    cf_root = tmp_path / 'customer_files'
    beta_dir = cf_root / 'Beta' / '30274_Other'
    beta_dir.mkdir(parents=True)
    ctx = _make_app_context(tmp_path, cf_root)
    ctx.get_search_index().add_job('', 'Beta', '30274', 'Other', [], str(beta_dir))

    mod = _make_module(ctx)
    assert mod._resolve_job_links(['30274']) == {'30274': Path(beta_dir).as_uri()}  # unscoped would link it
    assert mod._resolve_job_links(['30274'], [blank]) == {}
    # The map is keyed by Job ID text, so a known-customer row sharing the
    # ID must not hand the blank row's cell a link either.
    assert mod._resolve_job_links(['30274', '30274'], ['Beta', blank]) == {}


def test_same_job_id_resolving_differently_on_two_rows_is_unlinked(tmp_path):
    # job_link_map is keyed by the displayed Job ID text, so it can hold only
    # one folder per Job ID -- if two rows disagree, linking either is a guess.
    ctx, _acme_dir, _beta_dir = _two_customers_share_job_number(tmp_path)

    mod = _make_module(ctx)
    result = mod._resolve_job_links(['30274', '30274'], ['Acme', 'Beta'])

    assert result == {}


def test_sub_job_with_its_own_folder_links_that_folder_before_its_parent(tmp_path):
    # SearchIndex now keeps a sub-job's suffix ("30274A_Frame" -> "30274A",
    # CodeRabbit, PR #360), so the full Job value is tried before the parent's
    # digit run.
    cf_root = tmp_path / 'customer_files'
    parent_dir = cf_root / 'Acme' / '30274_Frame'
    sub_dir = cf_root / 'Acme' / '30274A_Bracket'
    parent_dir.mkdir(parents=True)
    sub_dir.mkdir(parents=True)
    ctx = _make_app_context(tmp_path, cf_root)
    ctx.get_search_index().add_job('', 'Acme', '30274', 'Frame', [], str(parent_dir), mtime=1.0)
    ctx.get_search_index().add_job('', 'Acme', '30274A', 'Bracket', [], str(sub_dir), mtime=2.0)

    mod = _make_module(ctx)
    result = mod._resolve_job_links(['30274A', '30274'], ['Acme', 'Acme'])

    assert result == {'30274A': Path(sub_dir).as_uri(), '30274': Path(parent_dir).as_uri()}


def test_sub_job_with_only_its_own_folder_still_links(tmp_path):
    cf_root = tmp_path / 'customer_files'
    sub_dir = cf_root / 'Acme' / '30274A_Bracket'
    sub_dir.mkdir(parents=True)
    ctx = _make_app_context(tmp_path, cf_root)
    ctx.get_search_index().add_job('', 'Acme', '30274A', 'Bracket', [], str(sub_dir))

    mod = _make_module(ctx)

    assert mod._resolve_job_links(['30274A'], ['Acme']) == {'30274A': Path(sub_dir).as_uri()}


def test_an_older_folder_is_linked_when_the_newest_was_deleted(tmp_path):
    # CodeRabbit, PR #360: only the newest indexed folder was returned, so a
    # deleted newest copy sent the link to the parent number (or nowhere)
    # while an older folder for the same Job ID was still there.
    cf_root = tmp_path / 'customer_files'
    old_dir = cf_root / 'Acme' / '30274A_Bracket'
    old_dir.mkdir(parents=True)
    parent_dir = cf_root / 'Acme' / '30274_Frame'
    parent_dir.mkdir(parents=True)

    ctx = _make_app_context(tmp_path, cf_root)
    index = ctx.get_search_index()
    index.add_job('', 'Acme', '30274A', 'Bracket', [], str(old_dir), mtime=1.0)
    index.add_job('', 'Acme', '30274A', 'Bracket', [], str(cf_root / 'Acme' / '30274A_Bracket NEW'), mtime=2.0)
    index.add_job('', 'Acme', '30274', 'Frame', [], str(parent_dir), mtime=3.0)

    mod = _make_module(ctx)
    assert mod._resolve_job_links(['30274A'], ['Acme']) == {'30274A': Path(old_dir).as_uri()}


def test_folder_outside_the_configured_customer_root_is_not_linked(tmp_path):
    # CodeRabbit, PR #360: index rows from a root since removed from
    # Settings stay until an index update purges them; the old share may
    # still be reachable.
    cf_root = tmp_path / 'customer_files'
    (cf_root / 'Acme').mkdir(parents=True)
    old_dir = tmp_path / 'old_customer_files' / 'Acme' / '30309_Bracket'
    old_dir.mkdir(parents=True)

    ctx = _make_app_context(tmp_path, cf_root)
    ctx.get_search_index().add_job('', 'Acme', '30309', 'Bracket', [], str(old_dir))

    mod = _make_module(ctx)
    assert mod._resolve_job_links(['30309'], ['Acme']) == {}

