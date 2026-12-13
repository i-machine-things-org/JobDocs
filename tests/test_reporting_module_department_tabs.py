"""Tests for the "By Department" export-split feature in
modules/reporting/module.py: _group_rows_by_department(), _safe_sheet_name(),
_department_average_row(), and _write_xlsx_report_sheet().

All four are pure functions (or, for _write_xlsx_report_sheet, operate on a
plain openpyxl worksheet with no PyQt involved) -- no QApplication needed,
same reasoning as _neutralize_formula_cell()/_numeric_or_text() in
test_reporting_module_export_safety.py.

Context: a first attempt at "filter Employee Efficiency by department"
(an IN-clause query filter + multi-select picker) worked in isolation but
the user wanted something simpler and more useful -- a single "By
Department" checkbox that splits the xlsx export into one worksheet tab
per department, each with a trailing Department Average row, instead of
restricting which rows come back at all. See modules/reporting/reports/
employee_efficiency.py's docstring and base.ReportDefinition.
uses_department_tabs.
"""

from openpyxl import Workbook

from modules.reporting.module import (
    _department_average_row, _group_rows_by_department, _safe_sheet_name, _write_xlsx_report_sheet,
)
from modules.reporting.reports.base import ReportDefinition


def test_group_rows_by_department_preserves_first_seen_order():
    rows = [
        ['Bugs', 'MACHINING'],
        ['Daffy', 'WELDING'],
        ['Elmer', 'MACHINING'],
    ]
    groups = _group_rows_by_department(rows, department_col=1)
    assert [dept for dept, _ in groups] == ['MACHINING', 'WELDING']
    assert groups[0][1] == [['Bugs', 'MACHINING'], ['Elmer', 'MACHINING']]
    assert groups[1][1] == [['Daffy', 'WELDING']]


def test_group_rows_by_department_gives_blank_department_its_own_group():
    rows = [['Bugs', ''], ['Daffy', 'WELDING']]
    groups = _group_rows_by_department(rows, department_col=1)
    assert groups[0] == ('(No Department)', [['Bugs', '']])
    assert groups[1] == ('WELDING', [['Daffy', 'WELDING']])


def test_safe_sheet_name_strips_invalid_excel_characters():
    used = set()
    assert _safe_sheet_name('CNC/LATHE', used) == 'CNC_LATHE'


def test_safe_sheet_name_truncates_to_31_chars():
    used = set()
    name = _safe_sheet_name('A' * 40, used)
    assert len(name) == 31
    assert name == 'A' * 31


def test_safe_sheet_name_dedupes_collisions():
    used = set()
    first = _safe_sheet_name('MACHINING', used)
    second = _safe_sheet_name('MACHINING', used)
    assert first == 'MACHINING'
    assert second == 'MACHINING_2'
    assert first != second


def test_safe_sheet_name_falls_back_when_name_is_blank_after_cleaning():
    used = set()
    assert _safe_sheet_name('///', used) == '___'
    assert _safe_sheet_name('', set()) == 'Sheet'


def test_department_average_row_labels_first_column_and_averages_numeric_columns():
    # Employee/text column (0) is never averaged; two numeric columns (1, 2)
    # average cleanly; mixed column (3) has one non-numeric entry and must
    # stay blank rather than averaging only the numeric subset.
    rows = [
        ['Bugs', '10', '75.0', 'N/A'],
        ['Daffy', '20', '85.0', '5'],
    ]
    avg = _department_average_row(rows)
    assert avg[0] == 'Department Average'
    assert avg[1] == 15.0
    assert avg[2] == 80.0
    assert avg[3] == ''


def test_department_average_row_empty_input_returns_empty():
    assert _department_average_row([]) == []


def test_department_average_row_excludes_blank_cells_without_voiding_the_column():
    # A blank cell ('') means "not scoreable" (e.g. an Indirect operation's
    # blank Adj Hrs) -- it must be excluded from the average, not void the
    # whole column the way a genuine non-numeric anomaly ('N/A') still does.
    rows = [
        ['Bugs', '10.0', ''],
        ['Daffy', '20.0', '5.0'],
    ]
    avg = _department_average_row(rows)
    assert avg[1] == 15.0
    assert avg[2] == 5.0  # averaged over just the one real value, not voided


def test_department_average_row_restricts_to_average_columns():
    # Column 1 ('job') is all-numeric by coincidence but excluded from
    # average_columns -- must stay blank even though it would otherwise
    # pass the numeric check. Column 2 ('hours') is included and averages.
    rows = [
        ['Bugs', '30101', '10.0'],
        ['Daffy', '30102', '20.0'],
    ]
    avg = _department_average_row(rows, average_columns={2})
    assert avg[1] == ''
    assert avg[2] == 15.0


def _report_def(**overrides):
    defaults = dict(
        name="Test Report", columns=('employee', 'department', 'hours'),
        headers=['Employee', 'Department', 'Hours'], fetch=lambda settings, filters: [],
    )
    defaults.update(overrides)
    return ReportDefinition(**defaults)


def test_write_xlsx_report_sheet_includes_average_row_and_table():
    wb = Workbook()
    ws = wb.active
    data_rows = [['Bugs', 'MACHINING', '10.00'], ['Daffy', 'MACHINING', '20.00']]
    _write_xlsx_report_sheet(
        ws, title_block=[['Title'], []], headers=['Employee', 'Department', 'Hours'],
        data_rows=data_rows, report_def=_report_def(),
        average_row=_department_average_row(data_rows), table_name='ReportTable',
    )
    values = [[cell.value for cell in row] for row in ws.iter_rows()]
    assert ['Department Average', '', 15.0] in values
    assert ws.tables['ReportTable'] is not None


def test_average_row_bold_font_lands_on_the_average_row_not_the_blank_spacer():
    # Regression guard: ws.max_row is computed from populated cells, so
    # ws.append([]) (the blank spacer before the average row) doesn't
    # advance it -- a naive `avg_row_idx = ws.max_row + 1` computed right
    # after that append lands one row too early, on the spacer itself,
    # silently never bolding the real average row.
    wb = Workbook()
    ws = wb.active
    data_rows = [['Bugs', 'MACHINING', '10.00'], ['Daffy', 'MACHINING', '20.00']]
    _write_xlsx_report_sheet(
        ws, title_block=[['Title'], []], headers=['Employee', 'Department', 'Hours'],
        data_rows=data_rows, report_def=_report_def(),
        average_row=_department_average_row(data_rows),
    )
    avg_row = [r for r in ws.iter_rows() if r[0].value == 'Department Average'][0]
    assert all(cell.font.bold for cell in avg_row)
    spacer_row = [r for r in ws.iter_rows() if r[0].value is None and r[0].row < avg_row[0].row][-1]
    assert not any(cell.font.bold for cell in spacer_row)


def test_write_xlsx_report_sheet_without_average_row_matches_old_single_sheet_behavior():
    wb = Workbook()
    ws = wb.active
    data_rows = [['Bugs', 'MACHINING', '10.00']]
    _write_xlsx_report_sheet(
        ws, title_block=[['Title'], []], headers=['Employee', 'Department', 'Hours'],
        data_rows=data_rows, report_def=_report_def(),
    )
    values = [[cell.value for cell in row] for row in ws.iter_rows()]
    assert all('Department Average' not in row for row in values)


def test_pct_eff_columns_get_percent_display_format():
    # Our % Eff values are stored in percent-point units (136.9 meaning
    # "136.9%"), not Excel's native 0-1 fraction -- so the format must be a
    # quoted literal '0"%"', not the unquoted '%' code (which would multiply
    # by 100 and misdisplay 136.9 as "13690%"). Matches JobBOSS's own real
    # export: integer display, full precision still the stored value.
    report_def = _report_def(
        columns=('employee', 'setup_pct_eff', 'hours'),
        headers=['Employee', 'Setup % Eff', 'Hours'],
    )
    wb = Workbook()
    ws = wb.active
    _write_xlsx_report_sheet(
        ws, title_block=[['Title'], []], headers=report_def.headers,
        data_rows=[['Bugs', '136.9', '10.00']], report_def=report_def,
    )
    data_row = list(ws.iter_rows())[-1]
    pct_cell, hours_cell = data_row[1], data_row[2]
    assert pct_cell.value == 136.9
    assert pct_cell.number_format == '0"%"'
    # Only the _pct_eff column gets it -- an ordinary numeric column (Hours)
    # must not be reinterpreted as a percentage.
    assert hours_cell.number_format != '0"%"'


def test_freeze_panes_pins_title_block_and_header_row():
    # title_block has 2 rows (a title line + a blank spacer) -> headers land
    # on row 3 -> data starts row 4, which is exactly what should stay
    # scrollable while rows 1-3 stay pinned in Excel.
    report_def = _report_def()
    wb = Workbook()
    ws = wb.active
    _write_xlsx_report_sheet(
        ws, title_block=[['Title'], []], headers=['Employee', 'Department', 'Hours'],
        data_rows=[['Bugs', 'MACHINING', '10.00']], report_def=report_def,
    )
    assert ws.freeze_panes == 'A4'


def test_freeze_panes_applies_to_every_department_tab():
    # _write_xlsx_report_sheet() is called once per department tab -- the
    # freeze must be set independently on each worksheet it writes, not just
    # the first.
    report_def = _report_def()
    wb = Workbook()
    for i, (title_block, sheet_name) in enumerate([
        ([['Title A'], []], 'A'), ([['Title B'], [], []], 'B'),
    ]):
        ws = wb.active if i == 0 else wb.create_sheet()
        ws.title = sheet_name
        _write_xlsx_report_sheet(
            ws, title_block=title_block, headers=['Employee', 'Department', 'Hours'],
            data_rows=[['Bugs', 'MACHINING', '10.00']], report_def=report_def,
            table_name=f"ReportTable{i + 1}",
        )
    assert wb['A'].freeze_panes == 'A4'
    assert wb['B'].freeze_panes == 'A5'


def test_job_link_map_adds_hyperlink_and_blue_underline_font():
    report_def = _report_def(
        columns=('job', 'description'), headers=['Job', 'Description'], job_number_column='job',
    )
    wb = Workbook()
    ws = wb.active
    _write_xlsx_report_sheet(
        ws, title_block=[['Title'], []], headers=report_def.headers,
        data_rows=[['30309', 'Bracket']], report_def=report_def,
        job_link_map={'30309': 'file:///C:/Jobs/30309'},
    )
    job_cell = list(ws.iter_rows())[-1][0]
    assert job_cell.hyperlink.target == 'file:///C:/Jobs/30309'
    assert job_cell.font.underline == 'single'


def test_job_link_map_leaves_unresolved_cell_plain():
    report_def = _report_def(
        columns=('job', 'description'), headers=['Job', 'Description'], job_number_column='job',
    )
    wb = Workbook()
    ws = wb.active
    _write_xlsx_report_sheet(
        ws, title_block=[['Title'], []], headers=report_def.headers,
        data_rows=[['99999', 'Bracket']], report_def=report_def,
        job_link_map={},
    )
    job_cell = list(ws.iter_rows())[-1][0]
    assert job_cell.hyperlink is None


def test_job_and_drawing_links_both_apply_independently_in_the_same_row():
    # Regression guard: job_link_map (value-keyed) and drawing_links
    # (row-indexed) are applied via separate mechanisms -- each column must
    # get ONLY its own source's styling, never the other's.
    report_def = _report_def(
        columns=('job', 'drawing', 'description'), headers=['Job', 'Drawing', 'Description'],
        job_number_column='job', drawing_column='drawing',
    )
    wb = Workbook()
    ws = wb.active
    _write_xlsx_report_sheet(
        ws, title_block=[['Title'], []], headers=report_def.headers,
        data_rows=[['30309', 'DWG-A', 'Bracket']], report_def=report_def,
        job_link_map={'30309': 'file:///C:/Jobs/30309'},
        drawing_links=['file:///C:/Blueprints/DWG-A.pdf'],
    )
    job_cell, drawing_cell, desc_cell = list(ws.iter_rows())[-1]
    assert job_cell.hyperlink.target == 'file:///C:/Jobs/30309'
    assert drawing_cell.hyperlink.target == 'file:///C:/Blueprints/DWG-A.pdf'
    assert desc_cell.hyperlink is None


def test_links_and_wrapping_land_on_each_rows_own_sheet_row():
    # Guard for computing each appended row's index directly instead of
    # re-reading ws.max_row per cell (CodeRabbit, PR #360): every row's
    # styling must still land on that row, across several data rows.
    report_def = _report_def(
        columns=('job', 'drawing', 'description'), headers=['Job', 'Drawing', 'Description'],
        job_number_column='job', drawing_column='drawing',
    )
    wb = Workbook()
    ws = wb.active
    _write_xlsx_report_sheet(
        ws, title_block=[['Title'], []], headers=report_def.headers,
        data_rows=[['10001', 'DWG-A', 'one'], ['10002', 'DWG-B', 'two\nlines'], ['10003', 'DWG-C', 'three']],
        report_def=report_def,
        job_link_map={'10001': 'file:///J/10001', '10003': 'file:///J/10003'},
        drawing_links=[None, 'file:///B/DWG-B.pdf', None],
    )
    # title (row 1), spacer (row 2), headers (row 3), data rows 4-6
    assert ws['A4'].hyperlink.target == 'file:///J/10001'
    assert ws['A5'].hyperlink is None
    assert ws['A6'].hyperlink.target == 'file:///J/10003'
    assert ws['B5'].hyperlink.target == 'file:///B/DWG-B.pdf'
    assert ws['B4'].hyperlink is None and ws['B6'].hyperlink is None
    assert ws['C5'].alignment.wrap_text is True
    assert not ws['C4'].alignment.wrap_text and not ws['C6'].alignment.wrap_text


def test_no_job_number_column_means_no_hyperlink_even_with_a_populated_map():
    # A map keyed by values that happen to coincide with some other column
    # must never be consulted when the report type has no job_number_column
    # declared at all (default None).
    report_def = _report_def(
        columns=('employee', 'department', 'hours'), headers=['Employee', 'Department', 'Hours'],
    )
    wb = Workbook()
    ws = wb.active
    _write_xlsx_report_sheet(
        ws, title_block=[['Title'], []], headers=report_def.headers,
        data_rows=[['Bugs', 'MACHINING', '10.00']], report_def=report_def,
        job_link_map={'Bugs': 'file:///C:/should/not/apply'},
    )
    for row in ws.iter_rows():
        for cell in row:
            assert cell.hyperlink is None


def test_pct_eff_format_applied_to_average_row_too():
    report_def = _report_def(
        columns=('employee', 'department', 'run_pct_eff'),
        headers=['Employee', 'Department', 'Run % Eff'],
        average_columns=('run_pct_eff',),
    )
    data_rows = [['Bugs', 'MACHINING', '50.0'], ['Daffy', 'MACHINING', '150.0']]
    wb = Workbook()
    ws = wb.active
    _write_xlsx_report_sheet(
        ws, title_block=[['Title'], []], headers=report_def.headers,
        data_rows=data_rows, report_def=report_def,
        average_row=_department_average_row(data_rows, average_columns={2}),
    )
    avg_row = [r for r in ws.iter_rows() if r[0].value == 'Department Average'][0]
    assert avg_row[2].number_format == '0"%"'
