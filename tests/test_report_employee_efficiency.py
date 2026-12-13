"""Tests for Employee Efficiency (modules/reporting/reports/employee_efficiency.py).

Covers _rows_from_detail() and _rows_from_summary() -- pure functions, no DB
needed. See that module's docstring for the full evidence trail; in short:

    Adj Hrs = Est Hrs(operation) * Act Hrs(employee) / SUM(Act Hrs, all employees)
    % Eff = Adj Hrs / Act Hrs(employee) * 100

reverse-engineered by parsing two real xlsx exports cell-by-cell (JobBOSS's
own canned report and this module's own export for the same date range),
applied identically to Setup and Run. Replaces the ECI KB-article Run
formula and the "Setup Adj Hrs = Setup Est Hrs" approximation, both
confirmed wrong by live data (55.2% of real rows have Quantity=0 with a
real nonzero Adj E Hrs; Setup % Eff over 1000% for several employees under
the old approximation). Also covers the Detail grouping-key fix (group by
jot.Job_Operation, not the non-unique descriptive Job/Work_Center/
Operation_Service triple) and the two rules confirmed directly from
JobBOSS's own report source (Rework_Time=0, and Run Qty forced to 0 when
Run Act Hrs is 0).
"""

import re

import pytest

from modules.reporting.reports import REPORT_TYPES
from modules.reporting.reports.employee_efficiency import (
    EMPLOYEE_EFFICIENCY_DETAIL, EMPLOYEE_EFFICIENCY_SUMMARY,
    _EMPLOYEE_EFFICIENCY_DETAIL_QUERY, _EMPLOYEE_EFFICIENCY_SUMMARY_QUERY, _INDIRECT_TOTALS_CTE, _OP_TOTALS_CTE,
    _RUN_ADJ_HRS_CASE, _SETUP_ADJ_HRS_CASE, _rows_from_detail, _rows_from_summary,
)

# Both raw query strings hold {op_totals}/{indirect_totals}/{employee_clause}/
# {setup_adj_hrs}/{run_adj_hrs} placeholders (see module docstring on why
# .format(), not string concatenation) -- format them once here with a
# harmless employee_clause so every other test below can just substring-match
# the real, fully-assembled SQL.
_DETAIL_SQL = _EMPLOYEE_EFFICIENCY_DETAIL_QUERY.format(
    op_totals=_OP_TOTALS_CTE, indirect_totals=_INDIRECT_TOTALS_CTE, employee_clause="1=1",
    setup_adj_hrs=_SETUP_ADJ_HRS_CASE, run_adj_hrs=_RUN_ADJ_HRS_CASE)
_SUMMARY_SQL = _EMPLOYEE_EFFICIENCY_SUMMARY_QUERY.format(
    op_totals=_OP_TOTALS_CTE, indirect_totals=_INDIRECT_TOTALS_CTE, employee_clause="1=1",
    setup_adj_hrs=_SETUP_ADJ_HRS_CASE, run_adj_hrs=_RUN_ADJ_HRS_CASE)


def test_both_types_are_registered():
    assert "Employee Efficiency - Detail" in REPORT_TYPES
    assert "Employee Efficiency - Summary" in REPORT_TYPES


def test_op_totals_and_summary_rollup_exclude_indirect_work_centers():
    # Regression guard: indirect (non-production) time must never count
    # toward the proportional-share denominator or Summary's Setup/Run Act
    # Hrs rollup. It's the WORK CENTER that's marked Indirect
    # (Work_Center.Type), not the job.
    assert "JOIN Work_Center wc ON wc.Work_Center = jo.Work_Center" in _OP_TOTALS_CTE
    assert "wc.Type <> 'Indirect'" in _OP_TOTALS_CTE
    assert "JOIN Work_Center wc ON wc.Work_Center = jo.Work_Center" in _EMPLOYEE_EFFICIENCY_SUMMARY_QUERY
    assert "wc.Type <> 'Indirect'" in _EMPLOYEE_EFFICIENCY_SUMMARY_QUERY


def test_detail_does_not_exclude_indirect_work_centers():
    # Regression guard: unlike op_totals/op_rollup, Detail's own op_detail
    # CTE must NOT filter out Indirect -- confirmed against JobBOSS's real
    # export that Indirect time appears as real Detail line items. No
    # JOIN Work_Center at all in op_detail (jo.Work_Center -- the display
    # column -- is still selected via Job_Operation directly; nothing left
    # to filter on once the Type <> 'Indirect' check is gone).
    op_detail_start = _EMPLOYEE_EFFICIENCY_DETAIL_QUERY.index("op_detail AS (")
    op_detail_end = _EMPLOYEE_EFFICIENCY_DETAIL_QUERY.index(")\nSELECT op.Employee")
    op_detail_block = _EMPLOYEE_EFFICIENCY_DETAIL_QUERY[op_detail_start:op_detail_end]
    assert "JOIN Work_Center" not in op_detail_block
    assert "Indirect" not in op_detail_block


def test_detail_left_joins_op_totals_so_indirect_rows_survive():
    # Regression guard: Indirect Job_Operations have no matching row in
    # op_totals (which still excludes Indirect) -- a plain JOIN would
    # silently drop them from Detail's results entirely instead of showing
    # them with blank Adj Hrs/% Eff, same as the real report.
    assert "LEFT JOIN op_totals ot ON ot.Job_Operation = op.Job_Operation" in _EMPLOYEE_EFFICIENCY_DETAIL_QUERY


def test_both_queries_exclude_rework_time():
    # Regression guard: confirmed from JobBOSS's own report source
    # (LR_EmployeeEfficiency_Rpt.htm) -- every query there filters
    # Rework_Time=0.
    for sql in (_DETAIL_SQL, _SUMMARY_SQL):
        assert "jot.Rework_Time = 0" in sql


def test_both_queries_zero_run_qty_when_no_run_act_hrs():
    # Regression guard: also confirmed from JobBOSS's own report source --
    # IIF(ARHSum=0, 0, ARQSum). Detail still shows Run Qty as an
    # informational column; Summary doesn't show it at all, but the SQL
    # computing it (Detail only) must still apply this rule.
    assert "WHEN SUM(jot.Act_Run_Hrs) = 0 THEN 0 ELSE SUM(jot.Act_Run_Qty) END AS Run_Qty" in _DETAIL_SQL


def test_detail_groups_by_job_operation_not_descriptive_triple():
    # Regression guard for the grouping-key fix: Detail used to group by
    # (Job, Work_Center, Operation_Service), which isn't unique -- 303 real
    # (employee, Job, Work_Center, Operation_Service) combinations in a real
    # export turned out to be two genuinely distinct operations sharing a
    # display label. Must group by jot.Job_Operation like Summary always did.
    assert "GROUP BY jot.Employee, jot.Job_Operation, jo.Job, jo.Work_Center, jo.Operation_Service" in _DETAIL_SQL


def test_both_queries_compute_adj_hrs_via_proportional_share():
    # Regression guard for the real formula: Est Hrs * this employee's Act
    # Hrs / SUM(Act Hrs across every employee on that operation) -- for
    # both Setup and Run. Catches someone reintroducing a quantity-based
    # formula (the ECI KB article's, or "Setup Adj Hrs = Setup Est Hrs"),
    # both confirmed wrong against real data.
    for sql in (_DETAIL_SQL, _SUMMARY_SQL):
        assert "Total_Setup_Act_Hrs" in sql and "Total_Run_Act_Hrs" in sql
        assert "Setup_Est_Hrs * " in sql and "Setup_Act_Hrs / ot.Total_Setup_Act_Hrs" in sql
        assert "Run_Est_Hrs * " in sql and "Run_Act_Hrs / ot.Total_Run_Act_Hrs" in sql


def test_summary_excludes_unscoreable_ops_act_hrs_from_aggregate():
    # Regression guard for a real, live bug: an operation whose Adj_Hrs is
    # correctly NULLed (unscoreable -- e.g. a monthly ENGINEER/R&D overhead
    # bucket job, Est_Run_Hrs = 0) must ALSO have its own Act_Hrs/Est_Hrs
    # excluded from op_scored's columns, not just Adj_Hrs -- otherwise real
    # logged Act Hrs on an unscoreable op still inflates the outer
    # SUM(Act_Hrs) denominator even though the numerator correctly ignores
    # it. Confirmed live: one real employee with one scoreable operation
    # (Adj 4 / Act 2.92, matching JobBOSS's real export exactly -- 136.99%)
    # plus several Work_Center.Type='Direct' monthly overhead buckets showed
    # 0.6% before this guard (denominator diluted by ~637 unscoreable hours)
    # and 137.0% after -- an exact match to JobBOSS's own "Employee Total".
    op_scored_start = _SUMMARY_SQL.index("op_scored AS (")
    op_scored_end = _SUMMARY_SQL.index(")\nSELECT op.Employee, e.Department")
    op_scored_block = _SUMMARY_SQL[op_scored_start:op_scored_end]
    assert "THEN op.Setup_Act_Hrs END AS Setup_Act_Hrs" in op_scored_block
    assert "THEN op.Setup_Est_Hrs END AS Setup_Est_Hrs" in op_scored_block
    assert "THEN op.Run_Act_Hrs END AS Run_Act_Hrs" in op_scored_block
    assert "THEN op.Run_Est_Hrs END AS Run_Est_Hrs" in op_scored_block


def test_op_totals_denominator_is_not_employee_filtered():
    # Regression guard: the proportional-share denominator must sum Act Hrs
    # across EVERY employee who touched an operation, not just the ones the
    # Employee filter picked -- otherwise the share calculation is circular.
    # The raw (unformatted) query templates carry {employee_clause} only in
    # op_detail/op_rollup, never in _OP_TOTALS_CTE itself.
    assert "{employee_clause}" not in _OP_TOTALS_CTE


def test_both_queries_select_department_from_employee_not_work_center():
    # Department is Employee.Department -- the employee's own assigned
    # department -- not Work_Center.Department ("where the work happened").
    # Confirmed live: Employee.Work_Center is NULL for every active employee
    # on this install, so there's no deriving one from the other; they are
    # genuinely different columns. It's also an export-split option
    # (base.ReportDefinition.uses_department_tabs), not a query filter --
    # every department's rows are always fetched, so neither raw template
    # may carry a department-filter placeholder.
    assert "e.Department" in _EMPLOYEE_EFFICIENCY_DETAIL_QUERY
    assert "e.Department" in _EMPLOYEE_EFFICIENCY_SUMMARY_QUERY
    assert "wc.Department" not in _EMPLOYEE_EFFICIENCY_DETAIL_QUERY
    assert "wc.Department" not in _EMPLOYEE_EFFICIENCY_SUMMARY_QUERY
    assert "department_clause" not in _EMPLOYEE_EFFICIENCY_DETAIL_QUERY
    assert "department_clause" not in _EMPLOYEE_EFFICIENCY_SUMMARY_QUERY


def test_summary_department_does_not_change_the_one_row_per_employee_grain():
    # Department is a 1:1 attribute of the employee (not of the operation),
    # so adding e.Department to the GROUP BY (required by SQL Server
    # whenever a non-aggregated column is selected) doesn't split a given
    # employee into multiple rows -- Summary stays one row per employee,
    # same as before Department existed, just with the column attached.
    assert "GROUP BY op.Employee, e.Department, e.First_Name, e.Last_Name" in _SUMMARY_SQL


def test_both_employee_efficiency_types_declare_department_tabs():
    assert EMPLOYEE_EFFICIENCY_DETAIL.uses_department_tabs is True
    assert EMPLOYEE_EFFICIENCY_SUMMARY.uses_department_tabs is True


def test_indirect_totals_cte_does_not_exclude_indirect_work_centers():
    # Regression guard: this is the one CTE that must NOT filter out
    # Indirect work centers -- it needs both the indirect and non-indirect
    # hours to compute a ratio between them. Every other CTE in this module
    # (_OP_TOTALS_CTE, op_detail, op_rollup) does exclude Indirect via this
    # exact "wc.Type <> 'Indirect'" exclusion pattern.
    assert "wc.Type <> 'Indirect'" not in _INDIRECT_TOTALS_CTE
    assert "wc.Type = 'Indirect'" in _INDIRECT_TOTALS_CTE


def test_both_queries_compute_indirect_pct_via_left_join():
    # LEFT JOIN, not JOIN -- an employee with zero indirect time still has a
    # row in indirect_totals (grouped by jot.Employee across ALL their time,
    # not just Indirect), but this guards against a future edit tightening
    # it to an inner join and silently dropping employees from the report
    # if indirect_totals ever came up empty for them.
    for sql in (_DETAIL_SQL, _SUMMARY_SQL):
        assert "LEFT JOIN indirect_totals it ON it.Employee = op.Employee" in sql
        assert "CASE WHEN it.Total_Hrs > 0 THEN it.Indirect_Hrs / it.Total_Hrs * 100 END AS Indirect_Pct" in sql


def test_summary_groups_by_indirect_totals_columns_not_aggregated():
    # it.Indirect_Hrs/it.Total_Hrs are selected (via the CASE above) without
    # an aggregate function in a GROUP BY query -- SQL Server requires them
    # in the GROUP BY list, same reasoning as e.Department.
    assert "GROUP BY op.Employee, e.Department, e.First_Name, e.Last_Name, it.Indirect_Hrs, it.Total_Hrs" \
        in _SUMMARY_SQL


def test_op_totals_does_not_filter_by_employee_status():
    # Regression guard for a real, shipped-then-reverted bug: op_totals
    # once filtered to Status='Active', on the theory that the real
    # report's Active-only row population implied an Active-only
    # denominator too. Confirmed wrong with exact arithmetic -- Job 26734,
    # WELDING OP2 (Job_Operation 145813, Est_Run_Hrs=40): three real
    # contributors, 11.0 / 5.0 / 25.25 Act Hrs, only one of them Active.
    # JobBOSS's real Adj Hrs for the Active one is 10.6666666666667;
    # 40*11/41.25 = 10.666666666666666 matches to full float precision
    # only when the two Inactive coworkers' hours ARE included. No
    # Employee join/Status filter of any kind belongs in this CTE.
    assert "Status" not in _OP_TOTALS_CTE
    assert "JOIN Employee" not in _OP_TOTALS_CTE


def test_summary_never_blends_setup_and_run_hours():
    # Regression guard: Summary must never combine Setup+Run into "Total Act
    # Hrs"/"Total Est Hrs" -- the real report never does this (Setup isn't
    # part of any combined score), and Detail never did either.
    assert "Setup_Act_Hrs + " not in _SUMMARY_SQL
    assert "Setup_Est_Hrs + " not in _SUMMARY_SQL
    assert "Total_Act_Hrs" not in _SUMMARY_SQL.replace(
        "Total_Setup_Act_Hrs", "").replace("Total_Run_Act_Hrs", "")


def test_detail_formats_populated_row():
    # An operation with 2 employees contributing Run Act Hrs: this one did
    # 4.0 of a 10.0-hr total, so Adj Hrs = Run_Est(3.75) * 4.0/10.0 = 1.5,
    # % Eff = 1.5/4.0*100 = 37.5. Same shape for Setup: 1.25 of a 2.0-hr
    # total -> Adj = 1.5 * 1.25/2.0 = 0.9375, % Eff = 0.9375/1.25*100 = 75.0.
    raw = [{
        'Employee': 'A1234', 'First_Name': 'Sample', 'Last_Name': 'Operator',
        'Job': '30309', 'Work_Center': 'CNC MILL', 'Department': 'MACHINING', 'Operation_Service': '20',
        'Setup_Act_Hrs': 1.25, 'Setup_Est_Hrs': 1.5, 'Setup_Adj_Hrs': 0.9375,
        'Run_Act_Hrs': 4.0, 'Run_Est_Hrs': 3.75, 'Run_Qty': 50, 'Run_Adj_Hrs': 1.5,
        'Indirect_Pct': 12.5,
    }]
    rows = _rows_from_detail(raw)
    assert rows == [{
        'employee': 'Sample Operator', 'employee_code': 'A1234',
        'job': '30309', 'work_center': 'CNC MILL', 'department': 'MACHINING',
        'operation': '20', 'setup_act_hrs': '1.25', 'setup_est_hrs': '1.50',
        'setup_adj_hrs': '0.94', 'setup_pct_eff': '75.0',
        'run_act_hrs': '4.00', 'run_est_hrs': '3.75', 'run_qty': '50',
        'run_adj_hrs': '1.50', 'run_pct_eff': '37.5', 'pct_indirect': '12.5',
    }]


def test_detail_matches_real_two_employee_job_exactly():
    # Job 27652, CNC LATHE OP6 -- queried directly off the live database,
    # the strongest confirmation of the formula in this module: two real
    # employees, Setup Est/Run Est shared at 1.25 each, and the formula's
    # predicted Adj Hrs for both matches JobBOSS's own real exported values
    # exactly (see module docstring). SQL would compute Setup_Adj_Hrs/
    # Run_Adj_Hrs directly; asserted here as the pre-computed values a real
    # query would return.
    raw = [
        {
            'Employee': 'EMPF', 'First_Name': 'Emp', 'Last_Name': 'EMP-F',
            'Job': '27652', 'Work_Center': 'CNC LATHE', 'Operation_Service': 'OP6',
            'Setup_Act_Hrs': 1.0, 'Setup_Est_Hrs': 1.25, 'Setup_Adj_Hrs': 0.5,
            'Run_Act_Hrs': 2.5, 'Run_Est_Hrs': 1.25, 'Run_Qty': 0, 'Run_Adj_Hrs': 0.78125,
        },
        {
            'Employee': 'EMP-G', 'First_Name': 'Emp', 'Last_Name': 'G',
            'Job': '27652', 'Work_Center': 'CNC LATHE', 'Operation_Service': 'OP6',
            'Setup_Act_Hrs': 1.5, 'Setup_Est_Hrs': 1.25, 'Setup_Adj_Hrs': 0.75,
            'Run_Act_Hrs': 1.5, 'Run_Est_Hrs': 1.25, 'Run_Qty': 0, 'Run_Adj_Hrs': 0.46875,
        },
    ]
    rows = _rows_from_detail(raw)
    assert rows[0]['setup_adj_hrs'] == '0.50'
    assert rows[0]['run_adj_hrs'] == '0.78'
    assert rows[1]['setup_adj_hrs'] == '0.75'
    assert rows[1]['run_adj_hrs'] == '0.47'


def test_detail_falls_back_to_employee_code_when_name_blank():
    raw = [{
        'Employee': 'A1234', 'First_Name': None, 'Last_Name': None,
        'Job': '1', 'Work_Center': '', 'Operation_Service': '',
        'Setup_Act_Hrs': None, 'Setup_Est_Hrs': None, 'Setup_Adj_Hrs': None,
        'Run_Act_Hrs': None, 'Run_Est_Hrs': None, 'Run_Qty': None, 'Run_Adj_Hrs': None,
    }]
    rows = _rows_from_detail(raw)
    assert rows[0]['employee'] == 'A1234'
    assert rows[0]['setup_act_hrs'] == '0.00'
    assert rows[0]['run_qty'] == '0'
    # Setup_Adj_Hrs/Run_Adj_Hrs are both None (SQL returned NULL -- nobody,
    # across all employees, logged any Act Hrs on this operation) -- blank,
    # not "0.00"/"0.0".
    assert rows[0]['setup_adj_hrs'] == ''
    assert rows[0]['setup_pct_eff'] == ''
    assert rows[0]['run_adj_hrs'] == ''
    assert rows[0]['run_pct_eff'] == ''


def test_detail_blanks_adj_hrs_and_pct_eff_when_sql_returns_null():
    # Confirmed real case: an operation with real, nonzero Act Hrs logged,
    # but Adj Hrs is still NULL from SQL (e.g. Total_Run_Act_Hrs computed as
    # 0 for a reason that doesn't affect this row's own Act Hrs directly --
    # see module docstring's NULL-propagation note). Act Hrs must still show
    # as a real number; Adj Hrs/% Eff must blank, not show "0.00"/"0.0".
    raw = [{
        'Employee': 'EMPH', 'First_Name': 'H', 'Last_Name': 'Operator',
        'Job': '29718', 'Work_Center': 'CNC HMC', 'Operation_Service': 'OP6',
        'Setup_Act_Hrs': 2.0, 'Setup_Est_Hrs': 1.5, 'Setup_Adj_Hrs': None,
        'Run_Act_Hrs': 10.0, 'Run_Est_Hrs': 1.75, 'Run_Qty': 5629, 'Run_Adj_Hrs': None,
    }]
    rows = _rows_from_detail(raw)
    assert rows[0]['setup_act_hrs'] == '2.00'
    assert rows[0]['setup_adj_hrs'] == ''
    assert rows[0]['setup_pct_eff'] == ''
    assert rows[0]['run_act_hrs'] == '10.00'  # still shown -- real hours were logged
    assert rows[0]['run_adj_hrs'] == ''
    assert rows[0]['run_pct_eff'] == ''


def test_summary_formats_populated_row():
    # Department included: Employee.Department, the employee's own assigned
    # department (see test_summary_department_does_not_change_the_one_row_
    # per_employee_grain) -- still one row per employee.
    raw = [{
        'Employee': 'A1234', 'First_Name': 'Sample', 'Last_Name': 'Operator', 'Department': 'MACHINING',
        'Setup_Act_Hrs': 2.0, 'Setup_Est_Hrs': 2.5, 'Setup_Adj_Hrs': 2.0,
        'Run_Act_Hrs': 10.0, 'Run_Est_Hrs': 9.0, 'Run_Adj_Hrs': 8.0,
        'Indirect_Pct': 5.5,
    }]
    rows = _rows_from_summary(raw)
    assert rows == [{
        'employee': 'Sample Operator', 'department': 'MACHINING', 'setup_act_hrs': '2.00', 'setup_est_hrs': '2.50',
        'setup_adj_hrs': '2.00', 'setup_pct_eff': '100.0',  # 2.0 / 2.0 * 100
        'run_act_hrs': '10.00', 'run_est_hrs': '9.00',
        'run_adj_hrs': '8.00', 'run_pct_eff': '80.0',  # 8.0 / 10.0 * 100
        'pct_indirect': '5.5',
    }]


def test_run_adj_hrs_implements_the_real_equal_split_branch():
    # Regression guard for the real Crystal formula (module docstring,
    # "UPDATE"): a per-part Run_Method, multi-piece (Make_Quantity != 1)
    # operation computes Run Adj Hrs as Est_Run_Hrs / Run_EmpCount for a
    # completed operation -- not always the old flat proportional-share
    # formula. Make_Quantity = 1 and Run_Method = 'FixedHrs' must each still
    # take the hours-proportional branch (never equal-split).
    for sql in (_DETAIL_SQL, _SUMMARY_SQL):
        assert "op.Make_Quantity = 1" in sql
        assert "op.Run_Method = 'FixedHrs'" in sql
        assert "op.Run_Est_Hrs / ot.Run_EmpCount" in sql
    assert ("COUNT(DISTINCT CASE WHEN jot.Act_Run_Hrs > 0 THEN jot.Employee END) AS Run_EmpCount"
            in _OP_TOTALS_CTE)


_EQUAL_SPLIT_EXCEPTION_GUARDS = (
    {"op.Make_Quantity = 1"},
    {"op.Run_Method = 'FixedHrs'"},
    {"op.Status = 'C'", "ot.Total_Run_Qty = 0"},
)


def _is_exception_guard(condition):
    """True if condition contains every predicate of one documented
    exception as a whole AND-ed term, plus only more AND-ed terms. Whole
    terms, not a prefix (CodeRabbit, PR #360): "op.Make_Quantity = 10"
    starts with "op.Make_Quantity = 1" but is a different condition. Any OR
    could widen the guard, so none is accepted. SQL keywords are
    case-insensitive, so "or" and "and" count too (CodeRabbit, PR #363).
    """
    if re.search(r'\bOR\b', condition, re.IGNORECASE):
        return False
    terms = {' '.join(term.split()) for term in re.split(r'\bAND\b', condition, flags=re.IGNORECASE)}
    return any(guard <= terms for guard in _EQUAL_SPLIT_EXCEPTION_GUARDS)


def _equal_split_is_only_preceded_by_exception_guards(case_sql):
    """True if every WHEN ahead of the first equal-split branch is one of
    the documented exceptions -- Make_Quantity = 1, FixedHrs, or the
    completed-with-nothing-run guard -- or a narrower AND of one. Any other
    condition up there could take the row first and make the equal split
    unreachable. WHEN and THEN are matched in any case, or a lowercase
    "when" could hide a branch inside the clause before it.
    """
    clauses = re.split(r'\bWHEN\b', case_sql, flags=re.IGNORECASE)[1:]
    equal_split = next(i for i, c in enumerate(clauses) if "THEN op.Run_Est_Hrs / ot.Run_EmpCount" in c)
    conditions = [re.split(r'\bTHEN\b', clause, maxsplit=1, flags=re.IGNORECASE)[0].strip()
                  for clause in clauses[:equal_split]]
    return all(_is_exception_guard(condition) for condition in conditions)


def test_run_adj_hrs_equal_split_branch_is_not_shadowed():
    # CodeRabbit, PR #360: the substring checks above still pass if a new
    # unconditional proportional WHEN lands ahead of the equal split
    # (branch order is first-match-wins -- see _RUN_ADJ_HRS_CASE's comment).
    assert _equal_split_is_only_preceded_by_exception_guards(_RUN_ADJ_HRS_CASE)

    shadowing = _RUN_ADJ_HRS_CASE.replace(
        "WHEN op.Status = 'C' AND ot.Total_Run_Qty = 0",
        "WHEN op.Status = 'C'\n             THEN op.Run_Est_Hrs * op.Run_Act_Hrs / ot.Total_Run_Act_Hrs\n"
        "        WHEN op.Status = 'C' AND ot.Total_Run_Qty = 0",
        1,
    )
    assert shadowing != _RUN_ADJ_HRS_CASE
    assert not _equal_split_is_only_preceded_by_exception_guards(shadowing)


@pytest.mark.parametrize('look_alike', [
    "op.Make_Quantity = 10",                      # starts with "op.Make_Quantity = 1"
    "op.Run_Method = 'FixedHrs' OR op.Status = 'C'",  # an OR widens the guard
    "op.Status = 'C' AND ot.Total_Run_Qty = 0.5",  # starts with the third guard
    "op.Make_Quantity = 1 AND op.Status = 'C' or op.Status = 'C'",  # lowercase OR widens it
    "op.Make_Quantity = 1 THEN op.Run_Act_Hrs when op.Status = 'C'",  # lowercase WHEN hides a branch
])
def test_run_adj_hrs_shadowing_check_rejects_look_alike_guards(look_alike):
    # CodeRabbit, PR #360: a prefix match accepted "op.Make_Quantity = 10"
    # as the Make_Quantity = 1 exception, which would let a branch above
    # the equal split take ten-piece operations.
    shadowing = _RUN_ADJ_HRS_CASE.replace(
        "WHEN op.Status = 'C' AND ot.Total_Run_Qty = 0\n",
        f"WHEN {look_alike}\n             THEN op.Run_Est_Hrs * op.Run_Act_Hrs / ot.Total_Run_Act_Hrs\n"
        "        WHEN op.Status = 'C' AND ot.Total_Run_Qty = 0\n",
        1,
    )
    assert shadowing != _RUN_ADJ_HRS_CASE
    assert not _equal_split_is_only_preceded_by_exception_guards(shadowing)


def test_run_adj_hrs_shadowing_check_accepts_a_lowercase_and_guard():
    # A narrower AND of a documented exception is allowed above the equal
    # split in any keyword case (CodeRabbit, PR #363).
    narrower = _RUN_ADJ_HRS_CASE.replace(
        "WHEN op.Status = 'C' AND ot.Total_Run_Qty = 0\n",
        "WHEN op.Status = 'C' and ot.Total_Run_Qty = 0 and op.Run_Act_Hrs > 0\n"
        "             THEN 0\n"
        "        WHEN op.Status = 'C' AND ot.Total_Run_Qty = 0\n",
        1,
    )
    assert narrower != _RUN_ADJ_HRS_CASE
    assert _equal_split_is_only_preceded_by_exception_guards(narrower)


def test_run_empcount_counts_run_contributors_not_every_contributor():
    # Regression guard for the Job 16865 counterexample in the module
    # docstring: Run_EmpCount must count employees with real Run hours in
    # the operation/date range, not everyone who logged any time on it --
    # an employee who only logged Setup time must not inflate it.
    assert "WHEN jot.Act_Run_Hrs > 0 THEN jot.Employee" in _OP_TOTALS_CTE


def test_detail_left_joins_job_for_indirect_placeholder_rows():
    # Regression guard: Detail includes Indirect "job" rows (the month-
    # standing-in-for-Job convention, e.g. Job='2026-OCT') which have no
    # matching row in the real Job table -- a plain JOIN would silently drop
    # them from Detail entirely, the same failure mode op_totals' LEFT JOIN
    # already guards against.
    op_detail_start = _EMPLOYEE_EFFICIENCY_DETAIL_QUERY.index("op_detail AS (")
    op_detail_end = _EMPLOYEE_EFFICIENCY_DETAIL_QUERY.index(")\nSELECT op.Employee")
    op_detail_block = _EMPLOYEE_EFFICIENCY_DETAIL_QUERY[op_detail_start:op_detail_end]
    assert "LEFT JOIN Job j ON j.Job = jo.Job" in op_detail_block


def test_summary_inner_joins_job_since_indirect_already_excluded():
    # Unlike Detail, Summary's op_rollup already excludes Indirect via its
    # Work_Center join, so every surviving row has a genuine Job -- a plain
    # JOIN (not LEFT) is correct and intentional here.
    op_rollup_start = _EMPLOYEE_EFFICIENCY_SUMMARY_QUERY.index("op_rollup AS (")
    op_rollup_end = _EMPLOYEE_EFFICIENCY_SUMMARY_QUERY.index("op_scored AS (")
    op_rollup_block = _EMPLOYEE_EFFICIENCY_SUMMARY_QUERY[op_rollup_start:op_rollup_end]
    assert "JOIN Job j ON j.Job = jo.Job" in op_rollup_block
    assert "LEFT JOIN Job" not in op_rollup_block


def test_summary_handles_zero_hours_without_crashing():
    raw = [{
        'Employee': 'B5678', 'First_Name': None, 'Last_Name': None, 'Department': None,
        'Setup_Act_Hrs': None, 'Setup_Est_Hrs': None, 'Setup_Adj_Hrs': None,
        'Run_Act_Hrs': None, 'Run_Est_Hrs': None, 'Run_Adj_Hrs': None, 'Indirect_Pct': None,
    }]
    rows = _rows_from_summary(raw)
    assert rows == [{
        'employee': 'B5678', 'department': '', 'setup_act_hrs': '0.00', 'setup_est_hrs': '0.00',
        'setup_adj_hrs': '0.00', 'setup_pct_eff': '',
        'run_act_hrs': '0.00', 'run_est_hrs': '0.00',
        'run_adj_hrs': '0.00', 'run_pct_eff': '', 'pct_indirect': '',
    }]
