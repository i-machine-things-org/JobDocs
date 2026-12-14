"""
Reporting Module - JobBOSS DB reporting (experimental)

Pulls job data straight out of a JobBOSS SQL Server instead of showing
placeholder sample data. Connection details are configured in Settings >
Advanced Settings. Generic UI glue only -- every report type's query, row
shape, and filter requirements live in modules/reporting/reports/ (one file
per report type, see that package's __init__.py for the registry); this
file has no per-report-type branches, so adding a report type never
requires editing it.
"""

import sys
import csv
import dataclasses
import html
import json
import os
import re
import sqlite3
import tempfile
from datetime import datetime
from pathlib import Path
from typing import Dict, List, Optional, Tuple
from PyQt6.QtCore import QDate, QThread, pyqtSignal, QObject, QEvent, Qt, QTimer, QUrl
from PyQt6.QtGui import QColor, QDesktopServices
from PyQt6.QtWidgets import (
    QWidget, QTableWidgetItem, QFileDialog, QHeaderView, QAbstractItemView,
    QDateEdit, QCalendarWidget, QDialog, QDialogButtonBox, QListWidget,
    QListWidgetItem, QPushButton, QVBoxLayout, QHBoxLayout, QComboBox, QFormLayout
)
from PyQt6 import uic

from core.base_module import BaseModule
from shared.jobboss_db import is_configured, test_connection, fetch_customers, fetch_employees
from shared.utils import get_config_dir, sanitize_filename
from modules.reporting.reports import REPORTS, REPORT_TYPES

# Exported cells (Description/Notes/Customer/PO etc.) are free text sourced
# from JobBOSS -- neutralize values Excel/CSV readers treat as formula
# triggers (a note starting with "=" becomes a live formula on open; "+"/"-"/
# "@"/tab/CR are also sniffed by Excel's CSV importer). Prefixing with "'"
# is the standard mitigation (matches how Excel itself stores a manually
# typed "'=foo" as literal text).
_FORMULA_TRIGGER_CHARS = ('=', '+', '-', '@', '\t', '\r')


def _neutralize_formula_cell(value: str) -> str:
    if not value or not value.startswith(_FORMULA_TRIGGER_CHARS):
        return value
    # A plain negative number ("-5.2") is not a formula-injection risk --
    # only "-"-leading *text* is. Exempting it keeps numeric columns that
    # can go negative (e.g. a revenue credit) from being corrupted into
    # text cells; every other trigger char is still unconditionally
    # neutralized, since none of them are legitimate in a formatted number.
    if value.startswith('-'):
        try:
            float(value)
            return value
        except ValueError:
            pass
    return f"'{value}"


def _path_is_under(path: str, roots: List[str]) -> bool:
    """True if path's real location is inside one of roots, which must
    already be os.path.normcase(os.path.realpath(...))'d -- same check as
    SearchModule._is_within_permitted_roots(). Excel links use it so an index
    row left over from a root since removed from Settings is never linked
    while that old share is still reachable (CodeRabbit, PR #360).
    """
    real = os.path.normcase(os.path.realpath(path))
    for root in roots:
        try:
            if os.path.commonpath([real, root]) == root:
                return True
        except ValueError:
            continue  # different drive/mount -- not a match
    return False


def _first_live_dir(match: Optional[Dict], roots: List[str]) -> Optional[str]:
    """The newest of a find_jobs_by_numbers() match's folders that is under
    roots and still a directory. Every candidate is tried, not just the
    newest: the index can lag a folder deleted since (CodeRabbit, PR #360).
    """
    if not match:
        return None
    return next((p for p in match['paths'] if _path_is_under(p, roots) and os.path.isdir(p)), None)


# Deliberately narrower than what int()/float() themselves accept: no
# exponent notation ("1e5"), no "nan"/"inf"/"infinity" text, no leading "+".
# float("nan")/float("inf") both succeed in plain Python, which would
# silently turn a literal text value spelled like one of those words into a
# special float instead of leaving it as text.
_SIMPLE_NUMBER_RE = re.compile(r'^-?\d+(\.\d+)?$')

# The parent job number inside a Job cell value. An assembly sub-component
# (e.g. "30274A") normally has no folder of its own, only its parent
# ("30274") does (see job_report.py's Assembly_Level comment), so a job-folder
# hyperlink falls back to this leading digit run. SearchIndex._parse_job_folder()
# keeps a sub-job's suffix when such a folder does exist ("30274A_Frame" ->
# "30274A"), so _job_folder_lookup_keys() tries the full value first.
_JOB_NUMBER_PREFIX_RE = re.compile(r'^(\d+)')


def _job_folder_lookup_keys(value: str, customer: str) -> List[Tuple[str, str]]:
    """(customer, job_number) pairs to try, in order, for one Job cell: the
    full value (a sub-job's own folder, if it has one), then its parent's
    digit run. Empty when the value has no leading digits at all.
    """
    match = _JOB_NUMBER_PREFIX_RE.match(value or '')
    if not match:
        return []
    base = match.group(1)
    full = (value or '').strip()
    keys = [(customer, full)] if full.upper() != base else []
    keys.append((customer, base))
    return keys


_WORD_RE = re.compile(r'[A-Za-z0-9]+')


def _is_customer_word_prefix_match(customer_words: List[str], folder_name: str) -> bool:
    """True if folder_name's words, in order, each start with the
    corresponding word in customer_words (case-insensitively) -- e.g.
    customer_words ['FABCO', 'SYS'] matches folder_name "Fabco Systems LLC"
    ('Fabco'.startswith('fabco'), 'Systems'.startswith('sys')), with the
    real folder name allowed extra trailing words ("LLC") the abbreviated
    JobBOSS value has no counterpart for.

    Backs _customer_reports_dir()'s fallback match for when the JobBOSS DB's
    Customer field is a genuine abbreviation of the real company name, not
    just a case/whitespace variant of it (confirmed live against a real
    shop's data) -- very common with older ERP installs, where the Customer
    field historically had a short length limit. Only ever called as a
    fallback after an exact (normalized) match already failed, and the
    caller requires the set of matching folders to be exactly one before
    trusting any result from this -- a short/generic customer value (e.g.
    "ABC") could otherwise match several unrelated real customers, and
    guessing wrong here is worse than not guessing at all (see
    _customer_reports_dir()).
    """
    folder_words = _WORD_RE.findall(folder_name)
    if not customer_words or len(customer_words) > len(folder_words):
        return False
    return all(fw.casefold().startswith(cw.casefold()) for cw, fw in zip(customer_words, folder_words))


def _numeric_or_text(value: str):
    """A numeric-looking cell value as a real int/float, or the original
    string if it isn't one.

    _export_table_rows() pulls everything from report_table as .text() --
    always a str, even "103.90" -- and openpyxl stores a plain str exactly
    as given, as a text cell, regardless of its content (unlike Excel's own
    CSV-open heuristic, which infers numbers from unquoted plain text).
    Every numeric export column (hours, quantities, % Eff) was landing in
    Excel as text: the "number stored as text" warning on every cell, and
    SUM() across the column silently returning 0 since there are no real
    number cells to add. int() tried first so whole numbers (e.g. Run Qty)
    don't round-trip display as "5.0". XLSX-only -- CSV has no native type
    system, so a plain "103.90" there is already correctly inferred as a
    number when Excel opens the file.

    A whole-number value only converts if it round-trips back to the exact
    same string: "30309" (a Job number) becomes int 30309 -- fine to sort/
    filter numerically, and str(30309) == "30309" so nothing is lost -- but
    "0012345" (a PO/part number with a real leading zero) does NOT round-
    trip (str(12345) == "12345" != "0012345") and stays text, since int()
    would otherwise silently discard a digit that's part of the real
    identifier, not a formatting artifact.
    """
    if not value or not _SIMPLE_NUMBER_RE.match(value):
        return value
    if '.' in value:
        return float(value)
    as_int = int(value)
    return as_int if str(as_int) == value else value


def _report_name_words(report_type: Optional[str]) -> str:
    """Each run of letters/digits in report_type, title-cased and
    concatenated (regex split on everything else: spaces, "-", etc.) -- e.g.
    "Employee Efficiency - Detail" -> "EmployeeEfficiencyDetail". Shared by
    _default_export_filename() and _customer_facing_export_filename() below.
    Falls back to a plain "Report" if report_type is somehow unset
    (export_report() always sets it before either caller runs, but this
    stays a safe default rather than crashing on None).
    """
    words = re.findall(r'[A-Za-z0-9]+', report_type or '') or ['Report']
    return ''.join(w.capitalize() for w in words)


def _default_export_filename(report_type: Optional[str], fmt: str) -> str:
    """"JD_<ReportName>.<fmt>" -- e.g. "Job Report" -> "JD_JobReport.xlsx".
    Replaces the old timestamp-based "report_20261021_120144.xlsx" name,
    which told a user nothing about which report a file was without opening
    it -- especially awkward once several exports pile up in one folder.
    """
    return f"JD_{_report_name_words(report_type)}.{fmt}"


# sanitize_filename() leaves control characters (tab, CR, ...) alone, and
# Windows refuses them in a file name.
_CONTROL_CHARS_RE = re.compile(r'[\x00-\x1f\x7f]')


def _customer_facing_export_filename(customer: str, report_type: Optional[str], fmt: str) -> str:
    """"JD-<Customer>-<ReportName><YYYYMMDD>.<fmt>" -- the naming convention
    for a customer-facing export (see ReportDefinition.
    customer_facing_hidden_columns), distinct from _default_export_filename()'s
    internal "JD_<ReportName>.<fmt>" so the two are never confused sitting in
    the same folder. E.g. "JD-ACME Corp-JobReport20261210.xlsx".

    customer is free text straight out of the JobBOSS DB, not guaranteed to
    be filename-safe (unlike report_type, which only ever comes from this
    app's own REPORT_TYPES) -- run through sanitize_filename() first. Control
    characters are replaced too: a JobBOSS customer typed with a tab would
    otherwise fail the "Open with default program" export, which writes this
    name with no Save dialog to fix it in (CodeRabbit, PR #360).
    """
    safe_customer = _CONTROL_CHARS_RE.sub('_', sanitize_filename(customer)).strip() or 'Customer'
    datestamp = datetime.now().strftime('%Y%m%d')
    return f"JD-{safe_customer}-{_report_name_words(report_type)}{datestamp}.{fmt}"


def _group_rows_by_department(data_rows: list, department_col: int) -> list:
    """Group already-exported row lists by their Department column value,
    preserving first-seen order -- matches the SQL's own ORDER BY, so rows
    for one department stay in that relative order within their group.

    Backs the "By Department" export checkbox (base.ReportDefinition.
    uses_department_tabs): _export_xlsx() writes one worksheet tab per
    group this returns, instead of one combined sheet. A blank Department
    value (a work center with that column unset in JobBOSS) gets its own
    group rather than being silently dropped or merged into another one.
    """
    groups: dict = {}
    order = []
    for row in data_rows:
        department = row[department_col] or '(No Department)'
        if department not in groups:
            groups[department] = []
            order.append(department)
        groups[department].append(row)
    return [(department, groups[department]) for department in order]


_INVALID_SHEET_NAME_CHARS = frozenset(':\\/?*[]')


def _safe_sheet_name(name: str, used_names: set) -> str:
    """An Excel-legal worksheet name derived from a Department value.

    Excel worksheet names: <=31 chars, none of : \\ / ? * [ ], and unique
    within the workbook -- openpyxl raises if two sheets share a title,
    which truncation/sanitizing could cause even for two distinct
    department values. Mutates `used_names`, adding whatever name this
    call actually picks.
    """
    cleaned = ''.join('_' if c in _INVALID_SHEET_NAME_CHARS else c for c in (name or '')).strip()
    base = (cleaned or 'Sheet')[:31]
    candidate = base
    n = 2
    while candidate in used_names:
        suffix = f"_{n}"
        candidate = base[:31 - len(suffix)] + suffix
        n += 1
    used_names.add(candidate)
    return candidate


def _department_average_row(data_rows: list, average_columns: Optional[set] = None) -> list:
    """One extra row for a department's sheet: 'Department Average' in the
    first column, then the arithmetic mean of each other eligible column
    across every row in this group.

    average_columns restricts averaging to these column INDICES (the real
    metric columns -- hours, %, qty). None (the default, for callers with
    no column-type info) means every column is eligible. Restricting
    matters because an identifier column (job/operation/employee) can be
    all-numeric by coincidence (e.g. every value in a Job column is a bare
    number) and would otherwise get a meaningless average -- callers that
    know their column layout (_export_xlsx, via ReportDefinition.
    average_columns) should always pass the real metric-column set rather
    than relying on this default.

    Within an eligible column, a blank cell ('') means "not scoreable" (e.g.
    an Indirect operation's blank Adj Hrs) and is excluded from that
    column's average rather than voiding the whole column -- but any OTHER
    non-numeric value is a genuine anomaly and still blanks the whole
    column, same as before this function took an average_columns argument.
    """
    if not data_rows:
        return []
    width = len(data_rows[0])
    row = [''] * width
    row[0] = 'Department Average'
    eligible = (
        range(1, width) if average_columns is None
        else sorted(c for c in average_columns if 0 < c < width)
    )
    for col in eligible:
        values = []
        for r in data_rows:
            cell = r[col]
            if cell == '':
                continue
            try:
                values.append(float(cell))
            except (TypeError, ValueError):
                values = None
                break
        if values:
            row[col] = round(sum(values) / len(values), 2)
    return row


def _employee_total_rows(data_rows: list, report_def) -> list:
    """data_rows with an '<Employee> Total' row plus a blank spacer row
    inserted after each employee's consecutive block, matching JobBOSS's own
    native Detail report layout (one block per employee, each closed out by
    a total line). Relies on the rows already being grouped -- the report's
    own SQL ORDER BY puts one employee's rows together -- this does not
    re-sort or merge non-contiguous runs of the same employee.

    Groups by the 'employee_code' column when the report has one, not the
    displayed 'employee' name column -- two different real employees can
    share an identical formatted display name, which would otherwise merge
    their rows into one wrong combined Total.

    Within each employee's block, Setup/Run Act Hrs, Est Hrs, and Adj Hrs
    are each summed only across rows where that block's Adj Hrs is
    non-blank -- the same "not scoreable, exclude from both sides of the
    ratio" rule already applied per-cell (module docstring's "When JobBOSS
    blanks an Adj Hrs cell") and in Summary's own aggregate. % Eff is then
    the ratio of those sums, not an average of the rows' own % Eff values.
    % Indirect is a per-employee constant already identical on every one of
    that employee's rows, so it's copied from the first row rather than
    re-derived. A no-op (returns data_rows unchanged) if the column shape
    doesn't actually look like Detail's.
    """
    if not data_rows or 'employee' not in report_def.columns:
        return data_rows
    col = {name: i for i, name in enumerate(report_def.columns)}
    blocks = (
        ('setup_act_hrs', 'setup_est_hrs', 'setup_adj_hrs', 'setup_pct_eff'),
        ('run_act_hrs', 'run_est_hrs', 'run_adj_hrs', 'run_pct_eff'),
    )
    if not all(key in col for block in blocks for key in block):
        return data_rows
    name_idx = col['employee']
    # Group by the stable employee CODE when available, not the formatted
    # display name -- two different real employees can share an identical
    # "First Last" display name (confirmed live: two such pairs exist in
    # this shop's own Employee table), which would otherwise merge their
    # rows into one wrong combined Total whenever that happens to land them
    # adjacent in the query's own ORDER BY. (CodeRabbit, PR #344) Falls back
    # to the display name only for a report shape with no employee_code
    # column at all.
    group_idx = col.get('employee_code', name_idx)
    width = len(data_rows[0])

    def _num(value):
        try:
            return float(value)
        except (TypeError, ValueError):
            return None

    def _total_row(display_name: str, group: list) -> list:
        row = [''] * width
        row[name_idx] = f"{display_name} Total"
        for act_key, est_key, adj_key, pct_key in blocks:
            act_total = est_total = adj_total = 0.0
            scoreable = False
            for r in group:
                if r[col[adj_key]] == '':
                    continue
                scoreable = True
                act_total += _num(r[col[act_key]]) or 0.0
                est_total += _num(r[col[est_key]]) or 0.0
                adj_total += _num(r[col[adj_key]]) or 0.0
            if scoreable:
                # Strings, not raw floats -- every other cell in data_rows is
                # a string (same convention _numeric_or_text() downstream
                # assumes throughout this file), and this matches the same
                # f"{...:.2f}"/f"{...:.1f}" formatting _rows_from_detail()
                # already uses for these same columns.
                row[col[act_key]] = f"{act_total:.2f}"
                row[col[est_key]] = f"{est_total:.2f}"
                row[col[adj_key]] = f"{adj_total:.2f}"
                row[col[pct_key]] = f"{(adj_total / act_total * 100):.1f}" if act_total else ''
        if 'pct_indirect' in col:
            row[col['pct_indirect']] = group[0][col['pct_indirect']]
        return row

    result = []
    i, n = 0, len(data_rows)
    while i < n:
        group_key = data_rows[i][group_idx]
        j = i
        while j < n and data_rows[j][group_idx] == group_key:
            j += 1
        group = data_rows[i:j]
        result.extend(group)
        result.append(_total_row(group[0][name_idx], group))
        if j < n:
            result.append([''] * width)
        i = j
    return result


# A quoted, literal "%" -- NOT Excel's native unquoted "%" format code, which
# multiplies the stored value by 100 before displaying it. Our % Eff values
# are already stored in percent-point units (e.g. 136.9 meaning "136.9%"),
# not as a 0-1 fraction, so the native format would misdisplay 136.9 as
# "13690%". Rounds to the nearest whole percent for display only -- the full
# precision value is still what's stored in the cell and used by any
# formula/SUM() built on top of it in Excel. Matches JobBOSS's own real
# export exactly: its %Eff cells use the number format `#,##0[$%-409]`, a
# different-looking but equivalent "integer, literal % suffix, no auto-
# scaling" format (confirmed by inspecting a real export -- 85% of its %Eff
# cells store genuine non-integer values under that display mask).
_PCT_DISPLAY_FORMAT = '0"%"'


def _write_xlsx_report_sheet(ws, title_block: list, headers: list, data_rows: list, report_def,
                             average_row: Optional[list] = None, table_name: str = "ReportTable",
                             job_link_map: Optional[Dict[str, str]] = None,
                             drawing_links: Optional[List[Optional[str]]] = None):
    """Write one worksheet's worth of a report export: title block, header
    row, data rows, row_highlight() fill, bold styling, an Excel Table/
    AutoFilter, an optional trailing average row, and the report's footer
    lines -- everything _export_xlsx() used to do inline for its one-and-
    only sheet. Factored out so the "By Department" checkbox can call this
    once per department tab instead of once for the whole file; a plain,
    non-split export is just this called once.

    average_row (e.g. from _department_average_row()) is appended after the
    Table block, same placement reasoning as footer_lines below -- never
    part of the Table's own range, so Excel's AutoFilter/sort can't reorder
    it away from the bottom.

    job_link_map (from ReportingModule._resolve_job_links()) maps a raw
    report_def.job_number_column cell VALUE to a file:// URI -- value-keyed
    is correct there, since two rows sharing the same Job ID really are the
    same job. drawing_links (from _resolve_drawing_links()) is instead one
    URI-or-None per ROW, same order as data_rows: two different jobs can
    show the same Drawing text while each having a different job-only PDF,
    so a value-keyed map could only hold one of them and would wrongly
    apply it to both rows (CodeRabbit finding on PR #357). Either way, a
    cell with no resolved link (no report-level link column, index
    unavailable, or that particular value/row not resolved) is left as
    plain text -- this is strictly additive styling, never required for a
    correct export.
    """
    from openpyxl.styles import Alignment, Font, PatternFill
    from openpyxl.utils import get_column_letter
    from openpyxl.worksheet.table import Table, TableStyleInfo

    for row in title_block:
        ws.append(row)
    header_row_idx = len(title_block) + 1

    # openpyxl's Table requires non-empty, unique headers -- some report
    # types repurpose blank columns for aggregate data (e.g. Top
    # Customers), so blanks get a placeholder name here; the on-screen
    # report_table is unaffected, this only changes what lands in the file.
    safe_headers = []
    seen = set()
    for i, h in enumerate(headers, start=1):
        name = h.strip() if h and h.strip() else f"Column{i}"
        if name in seen:
            name = f"{name}_{i}"
        seen.add(name)
        safe_headers.append(name)

    # Column KEYS ending in "_pct_eff" (e.g. setup_pct_eff, run_pct_eff) --
    # a naming convention shared by Detail and Summary -- get the display
    # format above. Data-driven by report_def.columns rather than a
    # hardcoded column letter so it applies to whichever report actually
    # has these columns, not just Employee Efficiency specifically.
    pct_eff_cols = (
        {i for i, key in enumerate(report_def.columns, start=1) if key.endswith('_pct_eff')}
        if report_def else set()
    )

    job_col_idx = (
        report_def.columns.index(report_def.job_number_column)
        if report_def and report_def.job_number_column in report_def.columns else None
    )
    drawing_col_idx = (
        report_def.columns.index(report_def.drawing_column)
        if report_def and report_def.drawing_column in report_def.columns else None
    )

    def _apply_link(sheet_row: int, col_idx: int, target: Optional[str]):
        if not target:
            return
        link_cell = ws.cell(row=sheet_row, column=col_idx + 1)
        link_cell.hyperlink = target
        link_cell.font = Font(color='0563C1', underline='single')

    ws.append(safe_headers)
    for row_idx, row in enumerate(data_rows):
        ws.append([_numeric_or_text(v) for v in row])
        # The row just appended, computed once -- not ws.max_row, which
        # scans every populated cell on each call (quadratic over a long
        # export; CodeRabbit, PR #360) and also doesn't advance past an
        # all-empty row (see the Department Average note below).
        sheet_row = header_row_idx + 1 + row_idx
        if pct_eff_cols:
            for col_idx in pct_eff_cols:
                ws.cell(row=sheet_row, column=col_idx).number_format = _PCT_DISPLAY_FORMAT
        # Any cell with an embedded line break (e.g. Job Report's Shipping
        # Instructions) needs Excel's own "Wrap Text" format to actually show
        # more than its first line -- an embedded "\n" alone just overflows
        # un-rendered into neighboring cells. Checked by content, not column
        # key, so this applies to any report's multi-line field without this
        # generic file needing to know which report/column that is.
        for col_idx, value in enumerate(row, start=1):
            if isinstance(value, str) and '\n' in value:
                ws.cell(row=sheet_row, column=col_idx).alignment = Alignment(wrap_text=True, vertical='top')
        if job_col_idx is not None and job_link_map:
            _apply_link(sheet_row, job_col_idx, job_link_map.get(row[job_col_idx]))
        if drawing_col_idx is not None and drawing_links is not None and row_idx < len(drawing_links):
            _apply_link(sheet_row, drawing_col_idx, drawing_links[row_idx])

    # Same row_highlight() flag as the on-screen report_table
    # (_on_report_rows) -- reapplied here from the exported string values
    # rather than read back off the QTableWidgetItem brushes, so this
    # stays correct even if someone exports without ever having the tab
    # open. Matched by column KEY (zip report_def.columns with the
    # exported row, same as _on_report_rows), not by header label -- one
    # shared way to find "which column" instead of two.
    if report_def and report_def.row_highlight and data_rows:
        red_fill = PatternFill(start_color='FFCCCC', end_color='FFCCCC', fill_type='solid')
        for i, row in enumerate(data_rows):
            row_dict = dict(zip(report_def.columns, row))
            highlight_key = report_def.row_highlight(row_dict)
            if highlight_key and highlight_key in report_def.columns:
                col_idx = report_def.columns.index(highlight_key)
                ws.cell(row=header_row_idx + 1 + i, column=col_idx + 1).fill = red_fill

    ws['A1'].font = Font(bold=True, size=12)
    for cell in ws[header_row_idx]:
        cell.font = Font(bold=True)
    # Freeze everything at/above the column header row (title block + the
    # header row itself) so it stays visible in Excel while scrolling
    # through data rows below -- applies to every report type's export
    # since they all funnel through this one function. Column A (not, say,
    # "B{row}") means no columns are frozen, only rows -- a wide report like
    # Job Report should still scroll its later columns normally.
    ws.freeze_panes = f"A{header_row_idx + 1}"
    for col_cells in ws.columns:
        width = max((len(str(c.value)) for c in col_cells if c.value is not None), default=0)
        ws.column_dimensions[col_cells[0].column_letter].width = max(10, min(40, width + 2))

    # Wrap header + data in a real Excel Table with its AutoFilter, so the
    # exported file opens already sortable/filterable per column in Excel
    # -- not just a plain value dump. Skipped for a header-only (no data
    # rows) export: nothing to sort/filter, and Excel's Table requires at
    # least one row below the header. Also skipped when uses_employee_
    # total_rows inserted Total/blank rows into data_rows -- an Excel Table
    # range requires every row to be real, uniformly-shaped data, which the
    # inserted rows aren't.
    uses_total_rows = bool(report_def and report_def.uses_employee_total_rows)
    if len(data_rows) > 0 and not uses_total_rows:
        last_col_letter = get_column_letter(len(safe_headers))
        table_ref = f"A{header_row_idx}:{last_col_letter}{ws.max_row}"
        table = Table(displayName=table_name, ref=table_ref)
        table.tableStyleInfo = TableStyleInfo(
            name="TableStyleMedium2", showFirstColumn=False, showLastColumn=False,
            showRowStripes=True, showColumnStripes=False,
        )
        ws.add_table(table)

    # Both appended after the Table block (table_ref above was already
    # fixed to header+data only) and after column-width sizing, so neither
    # a long average value nor a long footer line blows out every column's
    # width.
    if average_row is not None:
        # ws.max_row is computed from populated cells, not rows appended --
        # ws.append([]) (the blank spacer) writes no cells at all, so it
        # does NOT advance max_row even though it does occupy a real row.
        # Computing avg_row_idx as max_row + 1 right after that append (the
        # original code here) landed one row too early -- on the blank
        # spacer, not the average row -- so neither the bold font nor this
        # number format were ever actually reaching the real average row.
        # Reading max_row AFTER appending average_row itself sidesteps the
        # gap entirely, since that row always has real cell content (at
        # least the "Department Average" label).
        ws.append([])
        ws.append(average_row)
        avg_row_idx = ws.max_row
        for cell in ws[avg_row_idx]:
            cell.font = Font(bold=True)
        for col_idx in pct_eff_cols:
            ws.cell(row=avg_row_idx, column=col_idx).number_format = _PCT_DISPLAY_FORMAT

    if report_def and report_def.footer_lines:
        ws.append([])
        for line in report_def.footer_lines:
            ws.append([line])


# Fill color for whatever cell a report's row_highlight() flags (see
# modules/reporting/reports/base.py) -- currently only Job Report's
# Scheduled-End-past-Promise-Date flag, mirroring Report Fixer's Fix &
# Export red-highlight rule for the same comparison.
_LATE_FILL_COLOR = QColor(255, 204, 204)

# Cap on auto-fit column width (px) -- without it, one row with an unusually
# long Description/Notes value would stretch that single column wide enough
# to push every other column off-screen. The horizontal scrollbar (Interactive
# resize mode already enables it) covers genuinely-wide content beyond this;
# the user can still drag a capped column wider by hand if they want to see
# the full value without scrolling.
_MAX_AUTO_COLUMN_WIDTH = 300


class _CustomerPickerDialog(QDialog):
    """Pick zero, one, or several items for a report filter.

    Generic (value, label) checklist -- reused for both the Customer picker
    (value == label, a plain customer name straight off fetch_customers())
    and the Employee picker (value = the 6-char Employee code the SQL filter
    actually matches on, label = a human-readable "Name (Code)" display
    string off fetch_employees()); `title`/`noun` just relabel the dialog
    for whichever filter opened it.

    Zero checked means "All", not "none" -- Clear really clears back to All,
    it doesn't produce an empty/no-match report.
    """

    def __init__(self, items: list, selected: list, parent=None,
                 title: str = "Select Customers", noun: str = "Customers"):
        super().__init__(parent)
        self.setWindowTitle(title)
        self.resize(320, 420)
        layout = QVBoxLayout(self)

        self.list_widget = QListWidget()
        selected_set = set(selected)
        for value, label in items:
            item = QListWidgetItem(label)
            item.setData(Qt.ItemDataRole.UserRole, value)
            item.setFlags(item.flags() | Qt.ItemFlag.ItemIsUserCheckable)
            item.setCheckState(Qt.CheckState.Checked if value in selected_set else Qt.CheckState.Unchecked)
            self.list_widget.addItem(item)
        layout.addWidget(self.list_widget)

        btn_row = QHBoxLayout()
        select_all_btn = QPushButton("Select All")
        select_all_btn.clicked.connect(lambda: self._set_all(Qt.CheckState.Checked))
        clear_btn = QPushButton(f"Clear (All {noun})")
        clear_btn.clicked.connect(lambda: self._set_all(Qt.CheckState.Unchecked))
        btn_row.addWidget(select_all_btn)
        btn_row.addWidget(clear_btn)
        btn_row.addStretch()
        layout.addLayout(btn_row)

        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel)
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)

    def _set_all(self, state: Qt.CheckState):
        for i in range(self.list_widget.count()):
            self.list_widget.item(i).setCheckState(state)

    def selected_values(self) -> list:
        return [
            self.list_widget.item(i).data(Qt.ItemDataRole.UserRole)
            for i in range(self.list_widget.count())
            if self.list_widget.item(i).checkState() == Qt.CheckState.Checked
        ]


class _ExportOptionsDialog(QDialog):
    """Format + Destination picker shown before every export, mirroring
    JobBOSS's own Crystal Reports export dialog (Format / Destination
    dropdowns) rather than letting the OS Save dialog's filter list be the
    only format choice. Defaults (Excel / Save to disk) reproduce this
    module's pre-existing export_report() behavior exactly, so accepting
    without changing anything is a no-op change for existing users.
    """

    _FORMATS = [("xlsx", "Excel (.xlsx)"), ("csv", "CSV (.csv)"), ("pdf", "PDF (.pdf)")]
    _DESTINATIONS = [("disk", "Save to disk"), ("app", "Open with default program")]

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setWindowTitle("Export Report")
        layout = QFormLayout(self)

        self.format_combo = QComboBox()
        for value, label in self._FORMATS:
            self.format_combo.addItem(label, value)
        layout.addRow("Format:", self.format_combo)

        self.destination_combo = QComboBox()
        for value, label in self._DESTINATIONS:
            self.destination_combo.addItem(label, value)
        layout.addRow("Destination:", self.destination_combo)

        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel)
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout.addRow(buttons)

    def selected_format(self) -> str:
        return self.format_combo.currentData()

    def selected_destination(self) -> str:
        return self.destination_combo.currentData()


class _DateCalendarPopupFilter(QObject):
    """Double-click a QDateEdit to drop down a small calendar for picking a
    date, in addition to Qt's built-in dropdown-arrow click (calendarPopup).
    Built on public QCalendarWidget/QWidget APIs rather than QDateEdit's
    private popup internals, which aren't safe to trigger programmatically.

    QAbstractSpinBox (QDateEdit's base) routes mouse events for the visible
    text to its internal child QLineEdit, not to the QDateEdit itself -- so
    this must be installed on date_edit.lineEdit(), not date_edit directly,
    or a real double-click never reaches eventFilter() at all.
    """

    def __init__(self, date_edit: QDateEdit, parent=None):
        super().__init__(parent)
        self._date_edit = date_edit

    def eventFilter(self, obj, event) -> bool:
        if event.type() == QEvent.Type.MouseButtonDblClick:
            self._show_popup()
            return True
        return False

    def _show_popup(self):
        date_edit = self._date_edit
        calendar = QCalendarWidget()
        calendar.setWindowFlags(Qt.WindowType.Popup)
        calendar.setSelectedDate(date_edit.date())

        def pick(qdate):
            date_edit.setDate(qdate)
            calendar.close()

        calendar.clicked.connect(pick)
        calendar.activated.connect(pick)
        calendar.move(date_edit.mapToGlobal(date_edit.rect().bottomLeft()))
        calendar.show()
        self._popup = calendar  # keep alive while shown; see CODING_NOTES.md on non-modal dialogs


class _ConnectWorker(QThread):
    """One-shot connection test, off the GUI thread (mirrors main.py's _PluginInstallWorker)."""

    finished_ok = pyqtSignal(bool, str)

    def __init__(self, settings: dict):
        super().__init__()
        self._settings = settings

    def run(self):
        ok, message = test_connection(self._settings)
        self.finished_ok.emit(ok, message)


class _CustomerListWorker(QThread):
    """Fetches the distinct customer list to populate the Customer filter combo."""

    success = pyqtSignal(list)
    error = pyqtSignal(str)

    def __init__(self, settings: dict):
        super().__init__()
        self._settings = settings

    def run(self):
        try:
            customers = fetch_customers(self._settings)
        except Exception as exc:
            self.error.emit(f"Customer list query failed ({type(exc).__name__})")
        else:
            self.success.emit(customers)


class _EmployeeListWorker(QThread):
    """Fetches the active employee list to populate the Employee filter picker."""

    success = pyqtSignal(list)
    error = pyqtSignal(str)

    def __init__(self, settings: dict):
        super().__init__()
        self._settings = settings

    def run(self):
        try:
            employees = fetch_employees(self._settings)
        except Exception as exc:
            self.error.emit(f"Employee list query failed ({type(exc).__name__})")
        else:
            self.success.emit(employees)


class _ReportWorker(QThread):
    """Runs one report query off the GUI thread."""

    success = pyqtSignal(list)
    error = pyqtSignal(str)

    def __init__(self, settings: dict, report_type: str, filters: dict):
        super().__init__()
        self._settings = settings
        self._report_type = report_type
        self._filters = filters

    def run(self):
        try:
            if not is_configured(self._settings):
                raise RuntimeError("JobBOSS DB is not configured")
            rows = REPORTS[self._report_type].fetch(self._settings, self._filters)
        except Exception as exc:
            # Only the exception type, not str(exc) -- same rule as
            # shared/jobboss_db.py's test_connection().
            self.error.emit(f"Report query failed ({type(exc).__name__})")
        else:
            self.success.emit(rows)


class ReportingModule(BaseModule):
    """Module for generating and exporting JobBOSS reports"""

    def __init__(self):
        super().__init__()
        self._widget = None
        # Widget references
        self.report_type_combo = None
        self.report_table = None
        self.report_status_label = None
        self.generate_report_btn = None
        self.db_status_indicator = None
        self.customer_filter_btn = None
        self.employee_filter_btn = None
        self.department_split_check = None
        self.exclude_assemblies_check = None
        self.customer_facing_check = None
        self.report_start_date = None
        self.report_end_date = None
        self._available_customers = []
        self._selected_customers = []
        self._available_employees = []
        self._selected_employees = []
        self._last_department_split = False
        self._last_customer_facing = False
        # The user's own "Exclude assembly sub-jobs" choice from just before
        # Customer-Facing Export forced it on -- put back when that mode is
        # turned off (None = nothing to restore).
        self._exclude_assemblies_before_customer_facing: Optional[bool] = None

        self._db_ready = False
        self._connect_worker = None
        self._report_worker = None
        self._customer_worker = None
        self._employee_worker = None

        # Metadata for whatever report is currently in report_table, captured
        # at generate time so Export reflects what was actually run even if
        # the combo/filters have changed since (not whatever they show now).
        self._last_report_type = None
        self._last_filters = {}
        self._last_generated_at = None
        # Bumped every time _on_report_rows() replaces report_table + the
        # _last_* metadata, so export_report() can tell if a report finished
        # while one of its modal dialogs was open.
        self._report_revision = 0

    def get_name(self) -> str:
        return "Reports (Beta)"

    def get_order(self) -> int:
        return 80  # Eighth tab

    def is_experimental(self) -> bool:
        return True  # This module is experimental

    def initialize(self, app_context):
        super().initialize(app_context)

    def get_widget(self) -> QWidget:
        if self._widget is None:
            self._widget = self._create_widget()
        return self._widget

    def _create_widget(self) -> QWidget:
        """Create the reporting tab widget"""
        widget = QWidget()

        # Load UI file
        ui_file = self._get_ui_path('reporting/ui/reporting_tab.ui')
        uic.loadUi(ui_file, widget)

        # Store widget references
        self.report_type_combo = widget.report_type_combo
        self.report_table = widget.report_table
        self.report_status_label = widget.report_status_label
        self.generate_report_btn = widget.generate_report_btn
        self.db_status_indicator = widget.db_status_indicator
        self.customer_filter_btn = widget.customer_filter_btn
        self.employee_filter_btn = widget.employee_filter_btn
        self.department_split_check = widget.department_split_check
        self.exclude_assemblies_check = widget.exclude_assemblies_check
        self.customer_facing_check = widget.customer_facing_check
        self.report_start_date = widget.report_start_date
        self.report_end_date = widget.report_end_date
        # End defaults to today, not "(No Filter)" -- "through today" is the
        # overwhelmingly common upper bound, so this saves a click on every
        # date-filtered report. Start has no equally obvious default, so it
        # stays at reporting_tab.ui's "(No Filter)" sentinel (minimumDate)
        # until the user actually picks one.
        self.report_end_date.setDate(QDate.currentDate())

        self._start_date_popup_filter = _DateCalendarPopupFilter(self.report_start_date, widget)
        self.report_start_date.lineEdit().installEventFilter(self._start_date_popup_filter)
        self._end_date_popup_filter = _DateCalendarPopupFilter(self.report_end_date, widget)
        self.report_end_date.lineEdit().installEventFilter(self._end_date_popup_filter)

        # Setup table properties
        self.report_table.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.Stretch)
        self.report_table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        # Multi-line cell values (e.g. Job Report's Shipping Instructions)
        # need both of these -- wordWrap alone still clips to a one-line-tall
        # row, and resizeRowsToContents() alone has nothing wrapped to size
        # to. Harmless for every other, single-line column.
        self.report_table.setWordWrap(True)
        # Job Report uses resize_mode="interactive" (see _update_table_headers),
        # so a user narrowing a wrapped column after the report has already
        # loaded needs row heights recalculated again -- Qt's wordWrap doesn't
        # do that on its own, it would just clip the now-taller cell. Debounced
        # (restart-on-every-signal single-shot timer) rather than calling
        # resizeRowsToContents() directly from sectionResized, since that
        # signal fires continuously while a column border is being dragged and
        # the resize itself is O(rows).
        self._row_resize_timer = QTimer(widget)
        self._row_resize_timer.setSingleShot(True)
        self._row_resize_timer.setInterval(150)
        self._row_resize_timer.timeout.connect(self.report_table.resizeRowsToContents)
        self.report_table.horizontalHeader().sectionResized.connect(lambda *_: self._row_resize_timer.start())

        # Connect signals
        self.db_status_indicator.clicked.connect(self.connect_to_db)
        self.generate_report_btn.clicked.connect(self.generate_report)
        self.customer_filter_btn.clicked.connect(self._open_customer_picker)
        self.employee_filter_btn.clicked.connect(self._open_employee_picker)
        self.customer_facing_check.toggled.connect(self._on_customer_facing_toggled)
        widget.export_report_btn.clicked.connect(self.export_report)

        # Populated from the reports registry, not reporting_tab.ui's XML --
        # adding a report type means adding a file to modules/reporting/reports/,
        # never touching this .ui file.
        self.report_type_combo.clear()
        self.report_type_combo.addItems(REPORT_TYPES)

        self.report_type_combo.currentTextChanged.connect(self._on_report_type_changed)
        self._on_report_type_changed(self.report_type_combo.currentText())

        # Auto-connect as soon as the tab is opened -- no manual "Connect"
        # step anymore. get_widget() caches this QWidget, so _create_widget()
        # (and this call) only run once per app session; db_status_indicator
        # is clickable to retry if this attempt fails or the server was
        # briefly unreachable.
        self.connect_to_db()

        return widget

    def _on_report_type_changed(self, report_type: str):
        self._update_filter_enabled_state(report_type)
        # Only reset rows/headers immediately if nothing's in flight -- if a
        # report is still running, leave the old (still internally consistent)
        # headers/rows in place rather than resetting to the new type's empty
        # layout; _on_report_rows() applies the correct headers for whichever
        # report actually completes, using the type that was really queried.
        if self._report_worker is None or not self._report_worker.isRunning():
            self.report_table.setRowCount(0)
            self._update_table_headers(report_type)

    def _update_filter_enabled_state(self, report_type: str):
        """Grey out the Customer/Employee/Date filters when the selected
        report type doesn't use them, instead of silently ignoring whatever's
        set.
        """
        report_def = REPORTS[report_type]
        self.customer_filter_btn.setEnabled(report_def.uses_customer_filter)
        self.employee_filter_btn.setEnabled(report_def.uses_employee_filter)
        self.department_split_check.setEnabled(report_def.uses_department_tabs)
        # A customer-facing export forces sub-jobs excluded regardless of
        # this checkbox (see generate_report()) -- disabled while Customer-
        # Facing Export is checked so it can't look unchecked/editable while
        # that's happening. _on_customer_facing_toggled() is what actually
        # checks it when the user turns Customer-Facing Export on.
        self.exclude_assemblies_check.setEnabled(
            report_def.uses_exclude_assemblies and not self.customer_facing_check.isChecked()
        )
        self.customer_facing_check.setEnabled(bool(report_def.customer_facing_hidden_columns))
        self.report_start_date.setEnabled(report_def.uses_dates)
        self.report_end_date.setEnabled(report_def.uses_dates)

    def _on_customer_facing_toggled(self, checked: bool):
        """Force "Exclude assembly sub-jobs" on (and disable it) while
        Customer-Facing Export is checked -- a customer-facing report must
        never include a sub-job like "30274A" under parent "30274".
        generate_report() enforces the actual query filter unconditionally
        in this case regardless of UI state; this just keeps the checkbox
        from visibly showing "unchecked" while that's happening, the same
        "don't silently ignore whatever's set" rule _update_filter_enabled_state
        already follows for the other filters.

        Turning the mode off restores whatever the checkbox held before it
        was forced on, so an internal report run afterward doesn't silently
        drop sub-jobs the user never asked to exclude.
        """
        if checked:
            if self._exclude_assemblies_before_customer_facing is None:
                self._exclude_assemblies_before_customer_facing = self.exclude_assemblies_check.isChecked()
            self.exclude_assemblies_check.setChecked(True)
        elif self._exclude_assemblies_before_customer_facing is not None:
            self.exclude_assemblies_check.setChecked(self._exclude_assemblies_before_customer_facing)
            self._exclude_assemblies_before_customer_facing = None
        self._update_filter_enabled_state(self.report_type_combo.currentText())

    def _report_columns(self, report_type: str) -> tuple:
        """The row-dict keys to pull into report_table, in column order, for report_type."""
        return REPORTS[report_type].columns

    def _update_table_headers(self, report_type: str):
        """Apply the headers/column count/resize mode the registered report
        declares for itself -- every report type owns its own headers now, no
        shared fallback.
        """
        report_def = REPORTS[report_type]
        headers = report_def.headers

        self.report_table.setColumnCount(len(headers))
        for col, label in enumerate(headers):
            self.report_table.setHorizontalHeaderItem(col, QTableWidgetItem(label))

        # Stretch-to-fit reads fine for 5 columns but crams Job Report's 16
        # into illegibly narrow slivers -- Interactive lets the user resize
        # and scroll instead.
        resize_mode = (QHeaderView.ResizeMode.Interactive if report_def.resize_mode == "interactive"
                       else QHeaderView.ResizeMode.Stretch)
        self.report_table.horizontalHeader().setSectionResizeMode(resize_mode)

    def _get_ui_path(self, relative_path: str) -> Path:
        """Get path to UI file"""
        if getattr(sys, 'frozen', False):
            application_path = Path(sys._MEIPASS)
        else:
            application_path = Path(__file__).parent.parent.parent

        ui_file = application_path / 'modules' / relative_path
        if not ui_file.exists():
            raise FileNotFoundError(f"UI file not found: {ui_file}")
        return ui_file

    def _jobboss_settings(self) -> dict:
        """Collect the non-secret JobBOSS DB connection settings; the password
        itself is looked up from the OS credential store by shared.jobboss_db.
        """
        return {
            'jobboss_db_host': self.app_context.get_setting('jobboss_db_host', ''),
            'jobboss_db_port': self.app_context.get_setting('jobboss_db_port', ''),
            'jobboss_db_name': self.app_context.get_setting('jobboss_db_name', ''),
            'jobboss_db_user': self.app_context.get_setting('jobboss_db_user', ''),
        }

    # ==================== Database Connection ====================

    def connect_to_db(self):
        """Test the JobBOSS DB connection and refresh the status indicator.

        Called once automatically when the tab first opens, and again on
        every click of db_status_indicator itself (the only way to retry,
        since get_widget() caches this QWidget -- _create_widget() and this
        initial call only run once per app session). No popup here even
        when unconfigured/unreachable -- that would fire on every tab open
        for anyone who hasn't set up DB access yet. generate_report() does
        its own is_configured() check and shows a real error dialog instead,
        since that's a deliberate user action, not something that just ran
        silently in the background.
        """
        # Guard against the auto-connect-on-open call racing a quick manual
        # click of db_status_indicator (now the only way to retry): replacing
        # self._connect_worker while the old one is still running drops its
        # only reference (it has no Qt parent), and Qt aborts the process on
        # "destroyed while thread is still running" once that worker's run()
        # eventually finishes. Same pattern as _load_customer_list() below.
        if self._connect_worker is not None and self._connect_worker.isRunning():
            return

        settings = self._jobboss_settings()
        if not is_configured(settings):
            self._db_ready = False
            self._set_db_status_indicator(
                "#999", "JobBOSS database not configured -- see Settings > Advanced Settings. Click to retry."
            )
            return

        self._set_db_status_indicator("#999", "Connecting to JobBOSS database...")

        self._connect_worker = _ConnectWorker(settings)
        self._connect_worker.finished_ok.connect(self._on_connect_result)
        self._connect_worker.start()

    def _on_connect_result(self, ok: bool, message: str):
        self._db_ready = ok
        if ok:
            self._set_db_status_indicator("#2e8b2e", "Connected to JobBOSS database. Click to re-check.")
            self.log_message("Connected to JobBOSS DB")
            self._load_customer_list()
            self._load_employee_list()
        else:
            self._set_db_status_indicator("#c0392b", f"{message} Click to retry.")

    def _set_db_status_indicator(self, color: str, tooltip: str):
        self.db_status_indicator.setStyleSheet(
            f"QPushButton {{ background-color: {color}; border-radius: 7px; border: none; }}"
        )
        self.db_status_indicator.setToolTip(tooltip)

    def _load_customer_list(self):
        """Populate the Customer filter combo from JobBOSS after a successful connect."""
        # Guard against Connect -> Disconnect -> Connect faster than the
        # distinct-customer query finishes: replacing self._customer_worker
        # while the old one is still running drops its only reference (it has
        # no Qt parent), and Qt aborts the process on "destroyed while thread
        # is still running" once that worker's run() eventually finishes.
        if self._customer_worker is not None and self._customer_worker.isRunning():
            return
        self._customer_worker = _CustomerListWorker(self._jobboss_settings())
        self._customer_worker.success.connect(self._on_customers_loaded)
        self._customer_worker.error.connect(
            lambda msg: self.log_message(f"Reporting: {msg}")
        )
        self._customer_worker.start()

    def _on_customers_loaded(self, customers: list):
        self._available_customers = customers
        # Drop any previously-selected customer that's no longer in the list
        # (e.g. reconnected to a different JobBOSS DB) rather than silently
        # filtering on a name that can never match again.
        customer_set = set(customers)
        self._selected_customers = [c for c in self._selected_customers if c in customer_set]
        self._update_customer_filter_button_text()

    def _open_customer_picker(self):
        items = [(name, name) for name in self._available_customers]
        dialog = _CustomerPickerDialog(
            items, self._selected_customers, self._widget,
            title="Select Customers", noun="Customers")
        if dialog.exec() == QDialog.DialogCode.Accepted:
            self._selected_customers = dialog.selected_values()
            self._update_customer_filter_button_text()

    def _update_customer_filter_button_text(self):
        n = len(self._selected_customers)
        if n == 0:
            text = "Customers: All"
        elif n == 1:
            text = f"Customer: {self._selected_customers[0]}"
        else:
            text = f"Customers: {n} selected"
        self.customer_filter_btn.setText(text)

    def _load_employee_list(self):
        """Populate the Employee filter picker from JobBOSS after a successful connect."""
        if self._employee_worker is not None and self._employee_worker.isRunning():
            return
        self._employee_worker = _EmployeeListWorker(self._jobboss_settings())
        self._employee_worker.success.connect(self._on_employees_loaded)
        self._employee_worker.error.connect(
            lambda msg: self.log_message(f"Reporting: {msg}")
        )
        self._employee_worker.start()

    def _on_employees_loaded(self, employees: list):
        self._available_employees = employees
        codes = {e['code'] for e in employees}
        self._selected_employees = [c for c in self._selected_employees if c in codes]
        self._update_employee_filter_button_text()

    def _open_employee_picker(self):
        items = [(e['code'], f"{e['name']} ({e['code']})") for e in self._available_employees]
        dialog = _CustomerPickerDialog(
            items, self._selected_employees, self._widget,
            title="Select Employees", noun="Employees")
        if dialog.exec() == QDialog.DialogCode.Accepted:
            self._selected_employees = dialog.selected_values()
            self._update_employee_filter_button_text()

    def _employee_name_by_code(self) -> dict:
        return {e['code']: e['name'] for e in self._available_employees}

    def _update_employee_filter_button_text(self):
        n = len(self._selected_employees)
        if n == 0:
            text = "Employees: All"
        elif n == 1:
            name = self._employee_name_by_code().get(self._selected_employees[0], self._selected_employees[0])
            text = f"Employee: {name}"
        else:
            text = f"Employees: {n} selected"
        self.employee_filter_btn.setText(text)

    @staticmethod
    def _picked_date(date_edit: QDateEdit):
        """The QDate as a Python date, or None if still at the "(No Filter)"
        sentinel (date_edit's minimumDate, set in reporting_tab.ui).
        """
        if date_edit.date() == date_edit.minimumDate():
            return None
        return date_edit.date().toPyDate()

    # ==================== Report Generation ====================

    def generate_report(self):
        """Generate a report by querying the JobBOSS DB on a background thread.

        One generic filter-building block driven by the report's declared
        flags (base.ReportDefinition) -- a new report type with any
        combination of these flags needs no new code here.
        """
        # A cheap, synchronous local-settings check, not the _db_ready flag --
        # that depends on the auto-connect test's async round-trip, which
        # may still be running or may have failed transiently even though
        # the DB is reachable now. Letting the real query attempt (below)
        # be the actual source of truth for reachability means a slow/flaky
        # first connect doesn't permanently block Generate Report; only a
        # genuinely unconfigured DB does, which deserves this clear message
        # instead of _on_report_error()'s generic "(ExceptionType)" text.
        if not is_configured(self._jobboss_settings()):
            self.show_error(
                "Not Configured",
                "Set the JobBOSS DB connection (Host, Database, Username, Password) "
                "in Settings > Advanced Settings first."
            )
            return

        report_type = self.report_type_combo.currentText()
        report_def = REPORTS[report_type]
        filters = {}

        customer_facing = bool(report_def.customer_facing_hidden_columns) and self.customer_facing_check.isChecked()
        if customer_facing and len(self._selected_customers) != 1:
            self.show_error(
                "Customer-Facing Export",
                "Select exactly one customer (Customer filter) before generating a customer-facing export."
            )
            return

        if report_def.uses_customer_filter and self._selected_customers:
            filters['customers'] = list(self._selected_customers)
        if report_def.uses_employee_filter and self._selected_employees:
            filters['employees'] = list(self._selected_employees)
        # A customer-facing export must never include assembly sub-jobs
        # (e.g. "30274A" under parent "30274") regardless of the "Exclude
        # assembly sub-jobs" checkbox's own state -- _on_customer_facing_toggled()
        # already forces that checkbox checked+disabled while this is on, but
        # the actual guarantee has to live here too: a report type with no
        # uses_exclude_assemblies support can't be forced either way, and
        # this is what the query itself (not just what gets exported) obeys.
        if report_def.uses_exclude_assemblies and (self.exclude_assemblies_check.isChecked() or customer_facing):
            filters['exclude_assemblies'] = True

        if report_def.uses_dates:
            start = self._picked_date(self.report_start_date)
            end = self._picked_date(self.report_end_date)
            if report_def.dates_required:
                if start is None or end is None:
                    self.show_error(
                        "Invalid Date",
                        "Pick both a Start Date and End Date (double-click a field, or use its "
                        "dropdown arrow, to open the calendar)."
                    )
                    return
                filters['start_date'] = start
                filters['end_date'] = end
            else:
                if (start is None) != (end is None):
                    self.show_error(
                        "Invalid Date",
                        "Pick both Start Date and End Date, or leave both as \"(No Filter)\" for all time."
                    )
                    return
                if start is not None and end is not None:
                    filters['start_date'] = start
                    filters['end_date'] = end

        self.generate_report_btn.setEnabled(False)
        self.report_status_label.setText(f"Running '{report_type}'...")

        # NOT committed to self._last_* here -- see _on_report_rows(). These
        # are only *candidate* values for this in-flight query; report_table
        # still holds the previous run's rows until (and unless) this one
        # actually succeeds.
        department_split = report_def.uses_department_tabs and self.department_split_check.isChecked()

        self._report_worker = _ReportWorker(self._jobboss_settings(), report_type, filters)
        self._report_worker.success.connect(
            lambda rows: self._on_report_rows(rows, report_type, filters, department_split, customer_facing)
        )
        self._report_worker.error.connect(self._on_report_error)
        self._report_worker.start()

    def _on_report_rows(self, rows: list, report_type: str, filters: dict,
                        department_split: bool, customer_facing: bool):
        self.generate_report_btn.setEnabled(True)

        # Committed together with the rows, atomically, only on success --
        # CodeRabbit finding on PR #357: generate_report() used to set these
        # synchronously before the worker even ran, so a failed re-generate
        # (e.g. switching to Customer-Facing + a different customer, then
        # the query erroring) left report_table's STALE rows from the
        # *previous* successful run paired with the *new* request's
        # already-updated metadata -- export_report()'s only guard is
        # rowCount() == 0, which the stale rows don't trip. For a
        # Customer-Facing export specifically, that mismatch could silently
        # export a different customer's rows into a file whose Customer ID
        # column had already been stripped: a real confidentiality leak,
        # not just a cosmetic label mismatch. Setting these here instead --
        # in the same method that's about to overwrite report_table's rows,
        # never called except on confirmed success -- makes that pairing
        # atomic: either both update together, or (on error) neither does,
        # leaving the previous coherent report+metadata pair fully intact.
        self._last_report_type = report_type
        self._last_filters = filters
        self._last_department_split = department_split
        self._last_customer_facing = customer_facing
        self._report_revision += 1

        # report_type (the parameter, captured at generate_report() time),
        # not the live combo/field selection -- both can change while this
        # report is still running in the background, and these rows were
        # produced from whatever was actually sent to the worker.
        report_def = REPORTS[report_type]
        columns = report_def.columns
        # Apply headers for the report type that was actually queried, not
        # whatever the combo currently shows -- otherwise a combo switch
        # while this query was running leaves stale, mismatched headers/
        # column-count in place and setItem()/the highlight lookup below can
        # silently truncate or index into a None cell.
        self._update_table_headers(report_type)

        self.report_table.setRowCount(0)
        for row in rows:
            r = self.report_table.rowCount()
            self.report_table.insertRow(r)
            for col, key in enumerate(columns):
                self.report_table.setItem(r, col, QTableWidgetItem(row.get(key, '')))
            highlight_key = report_def.row_highlight(row) if report_def.row_highlight else None
            if highlight_key:
                self.report_table.item(r, columns.index(highlight_key)).setBackground(_LATE_FILL_COLOR)

        # Auto-fit columns to their actual content (header + widest cell) now
        # that the table is populated -- Interactive resize mode's default
        # column widths don't reflect content at all, which is what made Job
        # Report's 16 columns read as compacted/truncated. No-op in Stretch
        # mode (the 5-column reports): Stretch always re-fills the viewport
        # width regardless, so this has no lasting visible effect there.
        self.report_table.resizeColumnsToContents()
        for col in range(self.report_table.columnCount()):
            if self.report_table.columnWidth(col) > _MAX_AUTO_COLUMN_WIDTH:
                self.report_table.setColumnWidth(col, _MAX_AUTO_COLUMN_WIDTH)
        # After columns (above), not before -- row heights need to wrap
        # against each column's final width, e.g. Shipping Instructions
        # capped at _MAX_AUTO_COLUMN_WIDTH rather than its pre-cap auto width.
        self.report_table.resizeRowsToContents()

        self._last_generated_at = datetime.now()
        self.report_status_label.setText(f"Showing {len(rows)} record(s) for '{report_type}'")
        self.log_message(f"Generated report: {report_type} ({len(rows)} rows)")

    def _on_report_error(self, message: str):
        self.generate_report_btn.setEnabled(True)
        self.report_status_label.setText("Report failed.")
        self.show_error("Report Failed", message)

    def _date_range_label(self) -> str:
        start = self._last_filters.get('start_date')
        end = self._last_filters.get('end_date')
        if start and end:
            return f"{start.strftime('%Y-%m-%d')} to {end.strftime('%Y-%m-%d')}"
        report_def = REPORTS.get(self._last_report_type)
        if report_def and report_def.date_label_when_unset:
            return report_def.date_label_when_unset
        return "N/A"

    def _export_title_block(self) -> list:
        generated = self._last_generated_at
        report_def = REPORTS.get(self._last_report_type)
        rows = [
            ["Report:", self._last_report_type or ""],
            ["Date Range:", self._date_range_label()],
        ]
        if report_def and report_def.uses_customer_filter:
            customers = self._last_filters.get('customers')
            value = ", ".join(customers) if customers else "All"
            rows.append(["Customers:", _neutralize_formula_cell(value)])
        if report_def and report_def.uses_employee_filter:
            codes = self._last_filters.get('employees')
            name_by_code = self._employee_name_by_code()
            labels = [name_by_code.get(c, c) for c in codes] if codes else []
            value = ", ".join(labels) if labels else "All"
            rows.append(["Employees:", _neutralize_formula_cell(value)])
        rows.append(["Generated:", generated.strftime('%Y-%m-%d %H:%M:%S') if generated else ""])
        rows.append([])
        return rows

    def _effective_report_def(self):
        """REPORTS[self._last_report_type], adjusted for a customer-facing
        export (self._last_customer_facing): report_def.
        customer_facing_hidden_columns dropped from `columns`, and
        job_number_column/drawing_column both cleared so a customer-facing
        file never gets a job-folder or blueprint-PDF hyperlink (a local
        filesystem path, meaningless -- and a minor information leak --
        once it leaves this machine).

        Every export method (_export_csv/_export_pdf/_export_xlsx) calls
        this instead of REPORTS.get(...) directly, since row_highlight and
        link resolution all key off report_def.columns *positionally* --
        they need to see the same (possibly narrowed) column set
        _export_table_rows() below actually wrote, or they'd point at the
        wrong cell. ReportDefinition is a frozen dataclass, so this returns
        a new instance via dataclasses.replace() rather than mutating the
        shared registry entry.
        """
        report_def = REPORTS.get(self._last_report_type)
        if report_def is None or not self._last_customer_facing or not report_def.customer_facing_hidden_columns:
            return report_def
        hidden = set(report_def.customer_facing_hidden_columns)
        kept_columns = tuple(key for key in report_def.columns if key not in hidden)
        return dataclasses.replace(report_def, columns=kept_columns, job_number_column=None, drawing_column=None)

    def _export_table_rows(self) -> tuple:
        """(headers, data_rows) from report_table, as plain strings -- with
        any customer_facing_hidden_columns dropped first when
        self._last_customer_facing is set, so every export format gets the
        same narrowed shape from this one place rather than each
        re-implementing the column filter.

        Positions are resolved against the FULL (unfiltered) report_def.columns
        here, matching how report_table itself was populated in
        _on_report_rows() -- then _effective_report_def() above filters that
        same tuple the same way, so the two stay aligned for row_highlight/
        job-link lookups downstream.
        """
        headers = [
            self.report_table.horizontalHeaderItem(col).text()
            for col in range(self.report_table.columnCount())
        ]
        data_rows = []
        for row in range(self.report_table.rowCount()):
            data_rows.append([
                self.report_table.item(row, col).text() if self.report_table.item(row, col) else ""
                for col in range(self.report_table.columnCount())
            ])

        report_def = REPORTS.get(self._last_report_type)
        if self._last_customer_facing and report_def and report_def.customer_facing_hidden_columns:
            hidden = set(report_def.customer_facing_hidden_columns)
            keep_idx = [i for i, key in enumerate(report_def.columns) if key not in hidden]
            headers = [headers[i] for i in keep_idx]
            data_rows = [[row[i] for i in keep_idx] for row in data_rows]

        return headers, data_rows

    _EXPORT_FILTERS = {
        'xlsx': "Excel Files (*.xlsx)",
        'csv': "CSV Files (*.csv)",
        'pdf': "PDF Files (*.pdf)",
    }
    _EXPORT_METHODS_BY_FORMAT = {
        'xlsx': '_export_xlsx',
        'csv': '_export_csv',
        'pdf': '_export_pdf',
    }

    def export_report(self):
        """Export report to Excel (.xlsx), CSV, or PDF -- to disk, or opened
        directly in the OS's default program for that file type.
        """
        if self.report_table.rowCount() == 0:
            self.show_error("No Data", "Generate a report first before exporting")
            return

        # Both dialogs below are modal and run Qt's event loop, so a report
        # started earlier can finish while one is open and replace
        # report_table + _last_* underneath this export. The file name and
        # folder are picked from the report that was on screen when Export
        # was clicked; writing a different report's rows to that path (e.g.
        # an internal report into one customer's folder under a JD-<Customer>
        # name) must never happen, so the export is abandoned instead.
        revision_at_start = self._report_revision

        dialog = _ExportOptionsDialog(self._widget)
        if dialog.exec() != QDialog.DialogCode.Accepted:
            return
        fmt = dialog.selected_format()
        destination = dialog.selected_destination()

        # The special "JD-<Customer>-..." filename only applies to an actual
        # Customer-Facing Export (generate_report() already refused to run
        # one without exactly one customer selected, so _last_filters
        # ['customers'] is guaranteed to hold exactly that one name here).
        # The default SAVE LOCATION below is broader: it applies to every
        # report filtered down to exactly one customer, Customer-Facing or
        # not -- most reports get run for one customer at a time, and all of
        # them belong in that customer's own folder regardless of this
        # particular export's naming/column-stripping.
        single_customer = self._last_filters.get('customers')
        single_customer = single_customer[0] if single_customer and len(single_customer) == 1 else None
        if self._last_customer_facing:
            default_name = _customer_facing_export_filename(single_customer, self._last_report_type, fmt)
        else:
            default_name = _default_export_filename(self._last_report_type, fmt)

        # A Reports folder created just so the Save dialog could open in it.
        # Removed again, if still empty, whenever this export ends without
        # writing into it: Cancel, a report change, a failed write, or a
        # file saved somewhere else (CodeRabbit, PR #360).
        new_reports_dir = None

        def discard_unused_reports_dir():
            if new_reports_dir:
                try:
                    os.rmdir(new_reports_dir)  # only succeeds while it's empty
                except OSError:
                    pass

        if destination == 'disk':
            # Defaults into that customer's own Reports folder instead of
            # Qt's remembered last-used directory (or the process's CWD, if
            # no QFileDialog has been used yet this session) -- the save
            # dialog should open somewhere useful without the user having to
            # navigate there by hand every time. Falls back to a bare
            # filename (Qt's own default behavior) if no matching customer
            # folder is found on disk.
            reports_dir, created = (
                self._ensure_customer_reports_dir(single_customer) if single_customer else (None, False)
            )
            new_reports_dir = reports_dir if created else None
            default_path = os.path.join(reports_dir, default_name) if reports_dir else default_name
            file_path, _selected_filter = QFileDialog.getSaveFileName(
                self._widget, "Export Report", default_path, self._EXPORT_FILTERS[fmt]
            )
            if not file_path:
                discard_unused_reports_dir()
                return
            if not file_path.lower().endswith(f'.{fmt}'):
                file_path += f'.{fmt}'
        else:
            # 'app' destination: no save-location prompt, write to a temp
            # file and hand it straight to the OS's default handler --
            # matches how JobBOSS's own "Application" export destination
            # behaves (opens directly, doesn't ask where to save first).
            # Needs a timestamp suffix here (unlike the Save dialog's
            # default_name above) -- re-exporting the same report type
            # twice in a row would otherwise reuse the exact same temp
            # path, and overwriting it while the first export is still open
            # in Excel fails with a permission error instead of opening a
            # fresh copy.
            stem, _, suffix = default_name.rpartition('.')
            temp_name = f"{stem}_{datetime.now().strftime('%H%M%S')}.{suffix}"
            file_path = str(Path(tempfile.gettempdir()) / temp_name)

        if self._report_revision != revision_at_start:
            discard_unused_reports_dir()
            self.show_error(
                "Report Changed",
                "A new report finished loading while the export dialog was open, so nothing was "
                "exported. Check the report on screen, then export again.",
            )
            return

        try:
            getattr(self, self._EXPORT_METHODS_BY_FORMAT[fmt])(file_path)
        except Exception as e:
            discard_unused_reports_dir()
            self.show_error("Export Failed", f"Failed to export report:\n{str(e)}")
            return
        discard_unused_reports_dir()

        if destination == 'app':
            if not QDesktopServices.openUrl(QUrl.fromLocalFile(file_path)):
                self.show_error(
                    "Couldn't Open File",
                    f"The report was exported, but no default program could be found to open it:\n{file_path}",
                )
            self.log_message(f"Exported report and opened: {file_path}")
        else:
            self.show_info("Export Successful", f"Report exported to:\n{file_path}")
            self.log_message(f"Exported report to: {file_path}")

    def _export_csv(self, file_path: str):
        headers, data_rows = self._export_table_rows()
        safe_rows = [[_neutralize_formula_cell(v) for v in row] for row in data_rows]
        report_def = self._effective_report_def()
        # utf-8-sig, not the platform-default encoding (cp1252 on Windows) --
        # a customer name or note containing a character outside cp1252 would
        # otherwise raise UnicodeEncodeError and fail the export; the BOM also
        # makes Excel itself open the file as UTF-8 instead of guessing wrong.
        with open(file_path, 'w', newline='', encoding='utf-8-sig') as f:
            writer = csv.writer(f)
            writer.writerows(self._export_title_block())
            writer.writerow(headers)
            writer.writerows(safe_rows)
            if report_def and report_def.footer_lines:
                writer.writerow([])
                writer.writerows([[line] for line in report_def.footer_lines])

    # Ruled-report look shared by the header band and the data table below it
    # (shop-schedule's printed Foreman's-Report-style layout, adapted to
    # Qt's HTML/CSS subset). Confirmed empirically, not just by reading Qt's
    # docs: QTextDocument renders border-bottom-{width,style,color} set on a
    # <td>/<th> itself, but silently drops the same properties set on the
    # enclosing <table> -- every rule line below is on a cell, never a table.
    _PDF_HDR_BORDER = 'border-bottom-width:2px; border-bottom-style:solid; border-bottom-color:#000;'
    _PDF_TH_STYLE = (
        'text-align:left; font-size:8pt; font-weight:bold; padding:3px 4px; '
        'border-bottom-width:1px; border-bottom-style:solid; border-bottom-color:#000;'
    )
    _PDF_TD_STYLE = (
        'padding:3px 4px; vertical-align:top; '
        'border-bottom-width:1px; border-bottom-style:solid; border-bottom-color:#ccc;'
    )

    def _export_pdf(self, file_path: str):
        """Render the title block, table, and footer as HTML and print it
        to a PDF via Qt's own QTextDocument/QPrinter -- no extra dependency
        beyond the PyQt6 install this app already requires. No formula-
        injection neutralizing needed here (unlike CSV/xlsx): a PDF has no
        spreadsheet engine to execute a cell value as a formula, so only
        HTML-escaping (for the markup itself, e.g. a note containing "<"/"&")
        applies.
        """
        from PyQt6.QtGui import QPageLayout, QTextDocument
        from PyQt6.QtPrintSupport import QPrinter

        def esc(value) -> str:
            return html.escape(str(value)) if value not in (None, "") else ""

        def esc_cell(value) -> str:
            # Qt's rich-text layout turns a raw line feed into a space, which
            # ran multi-line cells (Shipping Instructions, Notes) together
            # (CodeRabbit, PR #360). <br/> is added after escaping so it
            # stays markup rather than becoming literal text.
            text = esc(value).replace('\r\n', '\n').replace('\r', '\n')
            return text.replace('\n', '<br/>')

        title_block = self._export_title_block()
        headers, data_rows = self._export_table_rows()
        report_def = self._effective_report_def()

        highlighted_cells = set()
        if report_def and report_def.row_highlight:
            for row_idx, row in enumerate(data_rows):
                row_dict = dict(zip(report_def.columns, row))
                highlight_key = report_def.row_highlight(row_dict)
                if highlight_key and highlight_key in report_def.columns:
                    highlighted_cells.add((row_idx, report_def.columns.index(highlight_key)))

        # _export_title_block() is shared with CSV/xlsx export, so its shape
        # (a list of [label, value] rows, "Report:" first, "Generated:"
        # last, a blank spacer row at the very end) stays as-is here too --
        # just re-laid-out into a 3-column header band instead of printed as
        # stacked "Label: value" paragraphs: the report name becomes a big
        # centered title, "Generated:" moves to the right, everything else
        # (Date Range, and whichever filters this report uses) stacks in
        # reduced-size text on the left.
        meta_rows = [row for row in title_block if row]
        title = esc(meta_rows[0][1]) if meta_rows else esc(self._last_report_type)
        generated_line = ' '.join(esc(cell) for cell in meta_rows[-1]) if len(meta_rows) > 1 else ''
        left_lines = [' '.join(esc(cell) for cell in row) for row in meta_rows[1:-1]]

        parts = ['<html><body style="font-family: sans-serif; font-size: 9pt; color:#000;">']
        parts.append('<table width="100%" cellspacing="0" cellpadding="0" style="margin-bottom:10px;"><tr>')
        parts.append(
            f'<td width="33%" style="font-size:8pt; vertical-align:bottom; padding-bottom:6px; '
            f'{self._PDF_HDR_BORDER}">{"<br/>".join(left_lines)}</td>'
        )
        parts.append(
            f'<td width="34%" style="font-size:16pt; font-weight:bold; text-align:center; '
            f'vertical-align:bottom; padding-bottom:6px; {self._PDF_HDR_BORDER}">{title}</td>'
        )
        parts.append(
            f'<td width="33%" style="font-size:8pt; text-align:right; vertical-align:bottom; '
            f'padding-bottom:6px; {self._PDF_HDR_BORDER}">{generated_line}</td>'
        )
        parts.append('</tr></table>')

        parts.append('<table border="0" cellspacing="0" cellpadding="0" style="width:100%;">')
        parts.append('<tr>' + ''.join(f'<th style="{self._PDF_TH_STYLE}">{esc(h)}</th>' for h in headers) + '</tr>')
        for row_idx, row in enumerate(data_rows):
            cells = []
            for col_idx, value in enumerate(row):
                # Bold red text, not a filled cell background, to match the
                # same "flag this value" treatment as shop-schedule's print
                # layout (its .overdue class) rather than JobDocs' prior look.
                extra = ' color:#cc0000; font-weight:bold;' if (row_idx, col_idx) in highlighted_cells else ''
                cells.append(f'<td style="{self._PDF_TD_STYLE}{extra}">{esc_cell(value)}</td>')
            parts.append('<tr>' + ''.join(cells) + '</tr>')
        parts.append('</table>')

        if report_def and report_def.footer_lines:
            parts.append('<p>&nbsp;</p>')
            for line in report_def.footer_lines:
                parts.append(f'<p style="font-size:7.5pt; color:#444444;">{esc(line)}</p>')
        parts.append('</body></html>')

        document = QTextDocument()
        document.setHtml(''.join(parts))

        printer = QPrinter(QPrinter.PrinterMode.HighResolution)
        printer.setOutputFormat(QPrinter.OutputFormat.PdfFormat)
        printer.setOutputFileName(file_path)
        printer.setPageOrientation(QPageLayout.Orientation.Landscape)
        document.print(printer)
        # print() returns nothing. A PDF Qt couldn't open for writing (a
        # read-only share, a file open in another program) only shows up as
        # the printer's Error state, so without this the export said
        # "Export Successful" for a file that was never written (CodeRabbit,
        # PR #360). The state belongs to this print, so an older file at
        # the same path can't hide the failure.
        if printer.printerState() == QPrinter.PrinterState.Error:
            raise OSError(f"Couldn't write the PDF to {file_path}")
        # The printer's state alone doesn't catch every write failure: Qt's
        # PDF engine closes the destination and reports Idle, not Error,
        # even when the write stopped partway through -- e.g. the disk
        # filled up mid-print (CodeRabbit, PR #360 promotion review). The
        # trailer and the %%EOF marker are the last bytes a complete PDF
        # writes, so their absence means the file is truncated.
        if not self._pdf_is_complete(file_path):
            raise OSError(f"The PDF at {file_path} wasn't fully written")

    @staticmethod
    def _pdf_is_complete(file_path: str) -> bool:
        """True if file_path ends with a PDF's closing %%EOF marker. Checked
        after every PDF print (see _export_pdf()) -- a disk that fills up
        mid-write leaves a file with no trailer, since that's written last.
        """
        try:
            size = os.path.getsize(file_path)
            with open(file_path, 'rb') as f:
                f.seek(max(0, size - 32))
                tail = f.read()
        except OSError:
            return False
        return size > 0 and b'%%EOF' in tail

    def _export_xlsx(self, file_path: str):
        from openpyxl import Workbook

        title_block = self._export_title_block()
        headers, raw_rows = self._export_table_rows()
        # Neutralizing here (not just in _export_csv) matters for xlsx too --
        # openpyxl auto-detects data_type='f' (formula) for any plain string
        # cell value starting with "=", so an unprefixed JobBOSS note would
        # become a *real* live formula, not just something Excel's CSV import
        # heuristically treats as one. Safe to do once, upfront: date/numeric
        # columns never start with a trigger char, so the highlight lookup
        # below (which reads these same data_rows by index) is unaffected.
        # Links are resolved from raw_rows instead: an escaped "'-076A" would
        # never match "-076A.pdf", and "'+Acme" would scope the lookup to the
        # wrong customer (CodeRabbit, PR #360).
        data_rows = [[_neutralize_formula_cell(v) for v in row] for row in raw_rows]
        report_def = self._effective_report_def()

        department_col = None
        if (self._last_department_split and report_def is not None
                and report_def.uses_department_tabs and 'department' in report_def.columns):
            department_col = report_def.columns.index('department')

        average_columns = None
        if report_def is not None and report_def.average_columns:
            average_columns = {
                report_def.columns.index(key)
                for key in report_def.average_columns if key in report_def.columns
            }

        uses_total_rows = bool(report_def and report_def.uses_employee_total_rows)

        # 'customer' scopes both the job-folder and the blueprints-index
        # lookups to each row's own customer (CodeRabbit, PR #357/#360) --
        # None (not a missing/empty column) when the report type has no
        # customer column at all, so both fall back to their unscoped
        # behavior rather than erroring.
        customer_col_idx = (
            report_def.columns.index('customer')
            if report_def is not None and 'customer' in report_def.columns else None
        )
        row_customers = [row[customer_col_idx] for row in raw_rows] if customer_col_idx is not None else None

        job_link_map: Dict[str, str] = {}
        if report_def is not None and report_def.job_number_column in report_def.columns:
            job_col_idx = report_def.columns.index(report_def.job_number_column)
            job_values = [row[job_col_idx] for row in raw_rows]
            raw_link_map = self._resolve_job_links(job_values, row_customers)
            # The writer looks each link up by the escaped text it writes, so
            # re-key the map by that text. Two raw values that escape to the
            # same text get no link rather than one taking the other's.
            raw_by_cell: Dict[str, set] = {}
            for value in job_values:
                raw_by_cell.setdefault(_neutralize_formula_cell(value), set()).add(value)
            job_link_map = {
                cell: raw_link_map[next(iter(raws))] for cell, raws in raw_by_cell.items()
                if len(raws) == 1 and next(iter(raws)) in raw_link_map
            }

        drawing_links: Optional[List[Optional[str]]] = None
        if (report_def is not None and report_def.drawing_column in report_def.columns
                and report_def.job_number_column in report_def.columns):
            drawing_col_idx = report_def.columns.index(report_def.drawing_column)
            job_col_idx = report_def.columns.index(report_def.job_number_column)
            drawing_links = self._resolve_drawing_links(
                [row[job_col_idx] for row in raw_rows],
                [row[drawing_col_idx] for row in raw_rows],
                row_customers,
            )

        wb = Workbook()
        if department_col is not None:
            # drawing_links is row-indexed against the full, ungrouped
            # data_rows -- _group_rows_by_department() redistributes rows
            # into a different order/subset per department, so those
            # indices wouldn't line up with each department's own sheet_rows
            # here. No currently-registered report sets both drawing_column
            # and uses_department_tabs (only Job Report sets the former, and
            # it doesn't use department tabs), so this is deliberately left
            # unsupported rather than re-deriving a per-department index
            # mapping for a combination that can't happen yet -- safe
            # failure mode (no drawing links on this branch), not a silent
            # misalignment.
            used_sheet_names: set = set()
            for i, (department, rows) in enumerate(_group_rows_by_department(data_rows, department_col)):
                ws = wb.active if i == 0 else wb.create_sheet()
                ws.title = _safe_sheet_name(department, used_sheet_names)
                table_name = "ReportTable" if i == 0 else f"ReportTable{i + 1}"
                # Average computed from the clean per-operation rows, before
                # Total/blank rows are interleaved -- those rows would
                # otherwise double-count already-summed values into the
                # department's own average.
                avg_row = _department_average_row(rows, average_columns)
                sheet_rows = _employee_total_rows(rows, report_def) if uses_total_rows else rows
                _write_xlsx_report_sheet(
                    ws, title_block, headers, sheet_rows, report_def,
                    average_row=avg_row, table_name=table_name, job_link_map=job_link_map)
        else:
            ws = wb.active
            ws.title = "Report"
            if uses_total_rows:
                data_rows = _employee_total_rows(data_rows, report_def)
            _write_xlsx_report_sheet(
                ws, title_block, headers, data_rows, report_def,
                job_link_map=job_link_map, drawing_links=drawing_links)

        wb.save(file_path)

    def _resolve_job_links(self, job_numbers: List[str], customers: Optional[List[str]] = None) -> Dict[str, str]:
        """Map each raw Job ID cell value to a file:// URI for its job folder,
        for _write_xlsx_report_sheet() to turn into a clickable hyperlink.

        Best-effort only -- returns {} (every cell stays plain text) rather
        than raising whenever the folder can't be confidently resolved: no
        search index yet (fresh install, background indexer hasn't completed
        a pass), a query failure, or a job number genuinely not indexed. The
        lookup key is each value's leading digit run, not the value itself --
        see _JOB_NUMBER_PREFIX_RE. A resolved path is also confirmed to still
        exist on disk before being linked, since the index can lag a folder
        that was since renamed or moved.

        customers (parallel to job_numbers, one per row) scopes each lookup
        to that row's own customer folder (CodeRabbit, PR #360): looking up
        "30274" for Acme's "30274A" must not land on a newer Beta folder that
        starts with the same digits. Without customers, a number whose
        indexed folders span more than one customer stays unlinked. A row
        whose Customer cell is blank stays unlinked as well: its customer is
        unknown, and an empty scope would search every customer. If the
        same Job ID shows on rows that resolve to different folders, that
        Job ID is left unlinked too, since the map is keyed by the text.
        Only folders under the customer roots currently in Settings are
        linked (see _path_is_under()).
        """
        search_index = self.app_context.get_search_index()
        if search_index is None or not search_index.is_populated():
            return {}
        cf_roots, _bp_roots = self._configured_roots()

        index_customers = (
            self._index_customer_names(customers) if customers is not None else [''] * len(job_numbers)
        )
        keys_by_row: Dict[int, List[Tuple[str, str]]] = {}
        # Job IDs shown on a row with a blank Customer cell. '' would run the
        # lookup unscoped and could land on another customer's folder
        # (CodeRabbit, PR #360), and the map is keyed by the Job ID text, so
        # linking that ID for any row would link the blank row's cell too.
        unknown_customer_values = set()
        for i, value in enumerate(job_numbers):
            customer = index_customers[i] if i < len(index_customers) else ''
            if customers is not None and not customer:
                unknown_customer_values.add(value)
                continue
            keys = _job_folder_lookup_keys(value, customer)
            if keys:
                keys_by_row[i] = keys
        if not keys_by_row:
            return {}

        try:
            found = search_index.find_jobs_by_numbers(list({k for keys in keys_by_row.values() for k in keys}))
        except sqlite3.Error as exc:
            self.log_message(f"Reporting: job folder link lookup failed ({type(exc).__name__})")
            return {}

        uris_by_value: Dict[str, set] = {}
        for i, keys in keys_by_row.items():
            uri = None
            for key in keys:
                job_dir = _first_live_dir(found.get(key), cf_roots)
                if job_dir:
                    try:
                        uri = Path(job_dir).as_uri()
                    except ValueError:
                        uri = None
                    break
            uris_by_value.setdefault(job_numbers[i], set()).add(uri)
        return {
            value: next(iter(uris)) for value, uris in uris_by_value.items()
            if len(uris) == 1 and None not in uris and value not in unknown_customer_values
        }

    def _resolve_drawing_links(
        self, job_numbers: List[str], drawings: List[str], customers: Optional[List[str]] = None,
    ) -> List[Optional[str]]:
        """One file:// URI (or None) per row, parallel to job_numbers/
        drawings, for _write_xlsx_report_sheet() to turn into a clickable
        hyperlink on that exact row's Drawing cell.

        customers (parallel to job_numbers/drawings, one per row) scopes
        each row's blueprints-index lookup to its own customer (CodeRabbit
        follow-up, PR #357, discussion_r4894150639): without it, a drawing
        substring matching only ONE customer's indexed PDF is accepted even
        when that customer isn't the row's own -- SearchIndex.
        find_blueprint_pdf()'s between-customer ambiguity check only fires
        when MULTIPLE customers' rows match, so a single wrong-customer
        match slips through silently. Pass None (or omit) when the calling
        report type has no customer column of its own -- falls back to the
        old unscoped lookup for every row rather than crash. Root (standard
        vs. ITAR) is NOT scoped -- Job Report's own rows (the only caller
        today) carry no ITAR flag to scope by; see SearchIndex.
        find_blueprint_pdf()'s own docstring for why that's deliberately
        left for a future change rather than guessed at here.

        Row-indexed, not value-keyed like _resolve_job_links()'s dict --
        CodeRabbit finding on PR #357: two DIFFERENT jobs can show the same
        Drawing text (e.g. both literally "DWG-SHARED") while each having
        its own DIFFERENT job-only PDF (not indexed in bp_files at all, so
        the blueprints-index lookup below can't disambiguate them either).
        A dict keyed by that shared text could only ever hold one of the
        two jobs' paths, silently handing the OTHER job's row a link to
        the wrong PDF. A plain list keeps each row's resolution tied to
        that row's own job, never shared with another row that merely
        displays the same drawing text.

        job_numbers is the SAME per-row list _resolve_job_links() receives:
        a blueprint PDF can live in the blueprints directory (indexed in
        bp_files, checked first via SearchIndex.find_blueprint_pdfs()) OR
        only inside the job's own folder -- confirmed live, hard-linking a
        dropped/pre-existing blueprint into both places is only the
        *default* link_type, and "Add to Existing"'s dest='job' option
        skips blueprints entirely, so a job whose drawing isn't found (or
        whose indexed match no longer exists on disk -- a second
        CodeRabbit finding on the same PR: a stale index entry must not
        suppress this fallback) gets a second, non-recursive os.listdir()
        of that job's own resolved folder (same "drawing number somewhere
        in the filename, ends in .pdf" match SearchIndex.find_blueprint_pdf()
        itself uses).

        Best-effort only, same as _resolve_job_links(): a row's entry stays
        None whenever nothing can be confidently resolved (no search index
        yet, a query failure, a blank Drawing cell, a drawing with no PDF
        actually present on disk, or an ambiguous between-customer match --
        see SearchIndex.find_blueprint_pdfs()).
        """
        row_count = len(drawings)
        results: List[Optional[str]] = [None] * row_count

        search_index = self.app_context.get_search_index()
        if search_index is None or not search_index.is_populated():
            return results

        cf_roots, bp_roots = self._configured_roots()
        terms = [(d or '').strip() for d in drawings]
        raw_customers = (
            [(c or '').strip() for c in customers] if customers is not None else [''] * row_count
        )
        aliases = self._load_customer_aliases() if customers is not None else {}
        folder_customers = (
            self._index_customer_names(raw_customers, aliases) if customers is not None else raw_customers
        )

        def _alias_supersedes_raw(i: int) -> bool:
            target = aliases.get(raw_customers[i].upper())
            return bool(target) and target.strip().casefold() == folder_customers[i].strip().casefold()

        # The confirmed folder name first, then the raw JobBOSS value: the
        # blueprints tree can still have a folder named exactly like the
        # JobBOSS value when the customer-files folder matched an
        # abbreviation. Not when a confirmed alias chose the folder, though
        # (CodeRabbit, PR #360): an alias is how a user fixes a raw name that
        # matches a different customer's folder, so a blueprint folder with
        # the raw name may well be that other customer's.
        lookup_customers = [
            (folder_customers[i],) if folder_customers[i] == raw_customers[i] or _alias_supersedes_raw(i)
            else (folder_customers[i], raw_customers[i])
            for i in range(row_count)
        ]
        # A blank Customer cell (in a report that has the column) means the
        # row's customer is unknown, not "any customer": an empty scope would
        # run both lookups below unscoped and could link another customer's
        # drawing (CodeRabbit, PR #360). Such rows stay unlinked.
        unknown_customer = [customers is not None and not raw_customers[i] for i in range(row_count)]
        unique_pairs = {
            (c, terms[i]) for i in range(row_count)
            if terms[i] and not unknown_customer[i] for c in lookup_customers[i]
        }
        if not unique_pairs:
            return results

        try:
            found = search_index.find_blueprint_pdfs(list(unique_pairs))
        except sqlite3.Error as exc:
            self.log_message(f"Reporting: drawing link lookup failed ({type(exc).__name__})")
            found = {}

        def _indexed_path(i: int) -> Optional[str]:
            # Every indexed candidate is tried, newest first: the newest may
            # have been deleted since indexing while an older revision of
            # the same drawing is still there (CodeRabbit, PR #360).
            for customer in lookup_customers[i]:
                match = found.get((customer, terms[i]))
                for path in (match['paths'] if match else ()):
                    if _path_is_under(path, bp_roots) and os.path.isfile(path):
                        return path
            return None

        indexed = [
            _indexed_path(i) if terms[i] and not unknown_customer[i] else None for i in range(row_count)
        ]

        # Only rows whose indexed match is missing or stale (deleted since
        # indexing) need the job-folder fallback -- a valid blueprints-index
        # match always wins. Each row is checked against its OWN job's
        # folder independently (no shared dict keyed by term), so two jobs
        # sharing a Drawing value never suppress each other.
        job_keys: Dict[int, List[Tuple[str, str]]] = {}
        for i in range(row_count):
            term = terms[i]
            if not term or unknown_customer[i] or indexed[i] is not None:
                continue
            # Scoped to the row's own customer folder, same as
            # _resolve_job_links() (CodeRabbit, PR #360) -- an unscoped
            # number could land on another customer's folder and link that
            # customer's PDF. A sub-job's own folder is tried before its
            # parent's (see _job_folder_lookup_keys()).
            keys = _job_folder_lookup_keys(job_numbers[i], folder_customers[i]) if i < len(job_numbers) else []
            if keys:
                job_keys[i] = keys

        if job_keys:
            # Batched into one find_jobs_by_numbers() call rather than one
            # connection per row, same reasoning as _resolve_job_links().
            try:
                job_matches = search_index.find_jobs_by_numbers(list({k for keys in job_keys.values() for k in keys}))
            except sqlite3.Error:
                job_matches = {}
            # Listed once per folder for the whole export: many sub-jobs can
            # share one parent folder (CodeRabbit, PR #360). Only the
            # listing is shared; each row still matches its own Drawing.
            listings: Dict[str, Optional[List[str]]] = {}
            link_roots = cf_roots + bp_roots

            def _listing(folder: str) -> Optional[List[str]]:
                if folder not in listings:
                    try:
                        listings[folder] = os.listdir(folder)
                    except OSError:
                        listings[folder] = None
                return listings[folder]

            for i, keys in job_keys.items():
                term_lower = terms[i].lower()
                for key in keys:
                    job_dir = _first_live_dir(job_matches.get(key), cf_roots)
                    names = _listing(job_dir) if job_dir else None
                    if names is None:
                        continue
                    # isfile(), same as the indexed path's check: a folder
                    # named like "DWG-A.pdf" must not be linked in place of
                    # a real PDF (CodeRabbit, PR #360). The file's own real
                    # location is checked too, not just its folder's: with
                    # link_type 'symbolic' it's a symlink into blueprint
                    # storage, which may be a root since removed from
                    # Settings (CodeRabbit, PR #363).
                    pdf_name = next(
                        (name for name in names
                         if term_lower in name.lower() and name.lower().endswith('.pdf')
                         and os.path.isfile(os.path.join(job_dir, name))
                         and _path_is_under(os.path.join(job_dir, name), link_roots)),
                        None,
                    )
                    if pdf_name:
                        try:
                            results[i] = Path(os.path.join(job_dir, pdf_name)).as_uri()
                        except ValueError:
                            pass
                        break

        for i in range(row_count):
            if results[i] is not None:
                continue
            path = indexed[i]
            if path is None:
                continue
            try:
                results[i] = Path(path).as_uri()
            except ValueError:
                continue

        return results

    def _load_customer_aliases(self) -> Dict[str, str]:
        """Manual JobBOSS-Customer-value -> real-folder-name overrides from
        customer_aliases.json under get_config_dir() -- the SAME file (same
        path, same UPPER-cased key convention) the Report Fixer plugin's own
        "Customer Preview" alias feature already reads/writes
        (jobdocs-report-fixer/module.py's _load_customer_aliases/
        _save_customer_alias). Confirmed live to already contain mappings no
        automatic heuristic could ever reconstruct -- e.g. a renamed/merged
        customer (one fictitious example: "OLDCORP" -> "Newline Industries
        Inc") with no textual relationship between the two names at all.

        Read-only here -- this module has no UI for creating a new alias
        (Report Fixer's does); it only benefits from whatever a user has
        already confirmed there. Not cached: _customer_reports_dir() is
        called at most once or twice per export, not in a hot loop, so
        staying current with Report Fixer's own writes (a separate process'
        plugin instance, potentially) matters more than saving one file read.
        """
        try:
            # get_config_dir() creates the folder, so it can fail too (e.g.
            # a file where the folder should be) -- inside the handler, so
            # that falls back to no aliases as well (CodeRabbit, PR #360).
            alias_file = get_config_dir() / 'customer_aliases.json'
            if not alias_file.exists():
                return {}
            with open(alias_file, 'r', encoding='utf-8') as f:
                aliases = json.load(f)
        except (OSError, ValueError) as exc:
            # ValueError covers both json.JSONDecodeError and a file that
            # isn't valid UTF-8 (UnicodeDecodeError) -- either way, carry on
            # without aliases rather than failing the export.
            self.log_message(f"Reporting: couldn't read customer_aliases.json ({type(exc).__name__})")
            return {}
        if not isinstance(aliases, dict):
            return {}
        # A hand-edited entry like {"ACME": 1} is dropped here so that
        # customer falls through to folder matching instead of crashing
        # _customer_reports_dir() on alias_target.strip().
        return {key: value for key, value in aliases.items() if isinstance(value, str)}

    def _configured_roots(self) -> Tuple[List[str], List[str]]:
        """(customer-files roots, blueprint roots) currently in Settings,
        standard and ITAR, real-pathed and normcased for _path_is_under().
        """
        cf_roots: List[str] = []
        bp_roots: List[str] = []
        for is_itar in (False, True):
            bp_dir, cf_dir = self.app_context.get_directories(is_itar)
            if cf_dir:
                cf_roots.append(os.path.normcase(os.path.realpath(cf_dir)))
            if bp_dir:
                bp_roots.append(os.path.normcase(os.path.realpath(bp_dir)))
        return cf_roots, bp_roots

    def _customer_folder_entries(self) -> List[Tuple[str, str]]:
        """(folder_name, cf_dir) for every customer folder directly under
        customer_files_dir and itar_customer_files_dir -- the candidate set
        _customer_folder_candidates() matches a JobBOSS customer value
        against. Listed once per export, not once per row.
        """
        entries: List[Tuple[str, str]] = []
        for is_itar in (False, True):
            _blueprints_dir, cf_dir = self.app_context.get_directories(is_itar)
            if not cf_dir or not os.path.isdir(cf_dir):
                continue
            try:
                names = [e for e in os.listdir(cf_dir) if os.path.isdir(os.path.join(cf_dir, e))]
            except OSError:
                continue
            entries.extend((e, cf_dir) for e in names)
        return entries

    def _customer_folder_candidates(
        self, customer: str, entries: Optional[List[Tuple[str, str]]] = None,
        aliases: Optional[Dict[str, str]] = None,
    ) -> List[Tuple[str, str]]:
        """Every (folder_name, cf_dir) the JobBOSS customer value matches at
        the most confident level that matches anything at all, across BOTH
        roots together: a confirmed alias, then a case/whitespace-
        insensitive exact match, then a word-prefix abbreviation -- the
        last only when every candidate is the same folder name, so a short
        value that could abbreviate two different customers stays
        unresolved. See _customer_reports_dir() for why each level exists.

        More than one entry back means the same name sits under both roots
        (or twice on a case-sensitive filesystem): one customer for naming
        purposes, but no single folder. Pass entries/aliases when resolving
        many values in a row, so the roots and alias file are read once.
        """
        if entries is None:
            entries = self._customer_folder_entries()
        if aliases is None:
            aliases = self._load_customer_aliases()
        alias_target = aliases.get(customer.strip().upper())
        alias_target_normalized = alias_target.strip().casefold() if alias_target else None
        if alias_target_normalized:
            found = [(e, d) for e, d in entries if e.strip().casefold() == alias_target_normalized]
            if found:
                return found
        normalized_target = customer.strip().casefold()
        found = [(e, d) for e, d in entries if e.strip().casefold() == normalized_target]
        if found:
            return found
        customer_words = _WORD_RE.findall(customer)
        found = [(e, d) for e, d in entries if _is_customer_word_prefix_match(customer_words, e)]
        if len({e.strip().casefold() for e, _d in found}) == 1:
            return found
        return []

    def _index_customer_names(self, customers: List[str], aliases: Optional[Dict[str, str]] = None) -> List[str]:
        """Per row, the customer folder name the search index files that
        row's JobBOSS customer value under -- the confirmed folder from
        _customer_folder_candidates() (alias, exact, or unique
        abbreviation), or the stripped raw value when nothing resolves.
        The index stores real folder names (jobs.customer/bp_files.customer)
        and compares them exactly, so a raw value like "FABCO SYS" would
        never match "Fabco Systems LLC" (CodeRabbit, PR #360). Resolved
        once per distinct value. Pass aliases if already loaded.
        """
        entries = self._customer_folder_entries()
        if aliases is None:
            aliases = self._load_customer_aliases()
        resolved: Dict[str, str] = {}
        names = []
        for raw in customers:
            value = (raw or '').strip()
            if value not in resolved:
                candidates = self._customer_folder_candidates(value, entries, aliases) if value else []
                resolved[value] = candidates[0][0] if candidates else value
            names.append(resolved[value])
        return names

    def _customer_reports_dir(self, customer: str) -> Optional[str]:
        """The path half of _ensure_customer_reports_dir()."""
        return self._ensure_customer_reports_dir(customer)[0]

    def _ensure_customer_reports_dir(self, customer: str) -> Tuple[Optional[str], bool]:
        """(path, created) for the customer's own "Reports" subfolder under customer_files_dir
        (or itar_customer_files_dir), for defaulting a customer-facing
        export's save location.

        Only returns a path if the customer's own top-level folder already
        exists on disk, so this never creates a brand-new customer folder
        just to hang a Reports subfolder off it. The Reports subfolder
        itself IS created on demand when missing -- the point of this
        default is that the user never has to create it by hand first.
        created is True only when this call made it, so export_report() can
        remove it again if the export doesn't end up writing into it.
        Returns (None, False) (callers then fall back to Qt's own remembered
        last-used directory) if no matching customer folder is found in
        either base dir, or if creating the Reports subfolder fails.

        customer is the JobBOSS DB's free-text Customer field (from
        fetch_customers()'s `SELECT DISTINCT Customer FROM Job`), which is
        maintained completely independently from the real folder name on
        disk -- unlike the Job/Quote tabs, whose own customer list (main.py's
        get_customer_list()) comes straight from folder names, so no
        matching is needed there at all. Three mismatches are handled, in
        order of confidence: a manually-confirmed alias (see
        _load_customer_aliases()) wins outright if its target still exists;
        failing that, a case/whitespace difference (e.g. DB "ACME CORP " vs.
        folder "Acme Corp") matches exactly once normalized; failing that, a
        genuine abbreviation (confirmed live against a real shop's data: DB
        "FABCO SYS" vs. the real folder "Fabco Systems LLC" -- also present
        as an alias now, so this heuristic mainly matters for a customer
        nobody's confirmed yet) falls back to
        _is_customer_word_prefix_match(), but ONLY if exactly
        one folder qualifies -- a short/generic customer value matching more
        than one real folder is treated as unresolvable rather than
        guessing. Either way the match comes from a real os.listdir() of
        cf_dir, and the result is built by joining cf_dir with that
        listing's own exact entry name -- which also means the resulting
        path is inherently a real child of cf_dir, with no separate
        path-containment check needed the way joining raw free text
        directly would require.
        """
        candidates = self._customer_folder_candidates(customer)
        if len(candidates) != 1:
            # Nothing matched, or two real folders matched at the same
            # confidence -- e.g. an "Acme" under both the standard and the
            # ITAR root (CodeRabbit, PR #360). A report row carries no ITAR
            # flag to choose between them, and listing order must not
            # choose either, so leave the Save dialog at its normal location.
            return None, False
        match, match_cf_dir = candidates[0]

        reports_dir = os.path.join(match_cf_dir, match, 'Reports')
        if os.path.isdir(reports_dir):
            return reports_dir, False
        try:
            os.makedirs(reports_dir)
        except FileExistsError:
            # Made by someone else in the meantime -- or a file in the way,
            # which the Save dialog can't open either.
            return (reports_dir, False) if os.path.isdir(reports_dir) else (None, False)
        except OSError as exc:
            self.log_message(
                f"Reporting: couldn't create Reports folder for {customer} ({type(exc).__name__})"
            )
            return None, False
        return reports_dir, True

    def cleanup(self):
        """Cleanup resources.

        No persistent JobBOSS connection to close here --
        shared.jobboss_db's connect()/test_connection() each open a pytds
        connection in their own `with` block and close it before returning,
        every single call, so there's never a live session held open
        between calls for this to disconnect. What actually needs cleanup
        is the background workers: wait for any still in flight (most
        importantly _connect_worker, since a module teardown mid-connect
        could otherwise leave a QThread running after its receiver is gone)
        and reset local state so nothing stale (a green "connected"
        indicator with no backing worker) survives this module being torn
        down and rebuilt.
        """
        workers = (self._connect_worker, self._report_worker, self._customer_worker, self._employee_worker)
        for worker in workers:
            if worker is not None and worker.isRunning():
                worker.wait(2000)
        self._db_ready = False
