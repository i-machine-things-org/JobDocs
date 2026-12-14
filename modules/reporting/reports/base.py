"""Shared shape every report type in modules/reporting/reports/ declares once.

Deliberately no PyQt imports here -- this package stays UI-framework-agnostic,
matching shared/jobboss_db.py's existing boundary. resize_mode is a
plain string ("stretch"/"interactive"); modules/reporting/module.py is the one
place that translates it to a QHeaderView.ResizeMode value.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional, Tuple


@dataclass(frozen=True)
class ReportDefinition:
    """Everything modules/reporting/module.py needs to drive one report type
    generically, without an if/elif branch of its own for it.
    """

    name: str
    columns: Tuple[str, ...]
    headers: List[str]
    fetch: Callable[[Dict[str, Any], Dict[str, Any]], List[Dict[str, str]]]
    resize_mode: str = "stretch"
    uses_dates: bool = False
    # Only meaningful when uses_dates is True. Required (Jobs by Date Range,
    # Employee Efficiency): both dates must be picked, or generate_report()
    # refuses to run. Optional (Top Customers): either both picked (ranged)
    # or both left at "(No Filter)" (all time) -- picking just one is the
    # only rejected combination.
    dates_required: bool = False
    uses_customer_filter: bool = False
    uses_employee_filter: bool = False
    uses_exclude_assemblies: bool = False
    # Row dicts carry a 'department' key, and the UI offers a "By Department"
    # export checkbox: when checked, _export_xlsx() splits the data rows
    # into one worksheet tab per department instead of one combined sheet.
    # Export-only (like footer_lines) -- CSV/PDF have no native multi-tab
    # concept, so they always stay a single flat output regardless of this
    # checkbox; only xlsx actually splits.
    uses_department_tabs: bool = False
    # Column KEYS (subset of `columns`) eligible for the "By Department"
    # export's trailing average row -- restricts _department_average_row()
    # (modules/reporting/module.py) to genuine metric columns (hours, %,
    # qty). An identifier column (job/operation/employee) has no sensible
    # average even when every value in it happens to parse as a number.
    # Empty tuple (the default) passes no restriction down, meaning no
    # average row makes sense to compute -- only meaningful alongside
    # uses_department_tabs.
    average_columns: Tuple[str, ...] = ()
    # xlsx export only (like average_columns): insert an "<Employee> Total"
    # row plus a blank spacer row after each employee's consecutive block of
    # rows, matching JobBOSS's own native Detail report layout (one row per
    # operation, grouped into per-employee blocks each closed out by a total
    # line). Relies on `fetch`'s own SQL already ordering rows so one
    # employee's rows are contiguous -- this does not re-sort. Because the
    # inserted rows break the uniform shape an Excel Table/AutoFilter range
    # requires, a report with this on does not get wrapped in a Table.
    uses_employee_total_rows: bool = False
    # Given one formatted row dict, return the column KEY to highlight red
    # (e.g. 'sched_end'), or None. None (the default) means this report never
    # highlights anything.
    row_highlight: Optional[Callable[[Dict[str, str]], Optional[str]]] = field(default=None)
    # Shown in the exported title block's "Date Range:" line when uses_dates
    # is True but no date filter was actually applied. None means "N/A".
    date_label_when_unset: Optional[str] = None
    # Plain-text lines appended after the data rows in CSV/xlsx exports (one
    # row per line, first column only) -- e.g. Employee Efficiency's formula
    # summary. None (the default) means no footer. Export-only, not shown in
    # the on-screen report_table.
    footer_lines: Optional[List[str]] = None
    # Column KEY (subset of `columns`) holding a job number that can be
    # resolved to that job's folder on disk. xlsx export only: when set,
    # module.py best-effort turns that column's cells into a clickable
    # hyperlink opening the job folder, via the local SQLite search index --
    # a cell for a job the index can't resolve (not yet indexed, no folder
    # on disk under that number, etc.) just stays plain text. None (the
    # default) means no report type's columns get this treatment.
    job_number_column: Optional[str] = None
    # Column KEY (subset of `columns`) holding a drawing number that can be
    # resolved to its blueprint PDF on disk -- same xlsx-only, best-effort
    # hyperlink treatment as job_number_column, via SearchIndex.
    # find_blueprint_pdf()/find_blueprint_pdfs(), but checked against
    # bp_files (and, as a fallback, the resolved job's own folder) instead
    # of the jobs table. Internal export only: module.py's
    # _effective_report_def() clears this (like job_number_column) for a
    # customer-facing export -- a local filesystem path has no meaning, and
    # is a minor information leak, once the file leaves this machine. None
    # (the default) means no report type's columns get this treatment.
    drawing_column: Optional[str] = None
    # Column KEYS (subset of `columns`) to drop from every export format
    # when the Reports tab's "Customer-Facing Export" checkbox is checked --
    # e.g. an internal classification code, the (redundant once the file is
    # scoped to one customer) Customer column, or free-text shop-floor notes
    # not meant to leave the building. module.py also unconditionally clears
    # job_number_column for a customer-facing export (job-folder links are a
    # local filesystem path, meaningless -- and a minor information leak --
    # outside this machine). An empty tuple (the default) means this report
    # type has no customer-facing variant at all; the checkbox is disabled
    # for it (see ReportingModule._update_filter_enabled_state).
    customer_facing_hidden_columns: Tuple[str, ...] = ()
