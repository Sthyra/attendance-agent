"""ReportGenerator core — aggregates attendance records and produces reports."""

from __future__ import annotations

import json
import logging
import os
import time
import uuid
from collections import defaultdict
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Optional

from .models import (
    AggregationScope,
    AttendanceRow,
    AttendanceStatus,
    DepartmentSummary,
    Report,
    ReportFormat,
    ReportType,
)
from agents.notification_agent.models import attendance_summary_from_records, EmployeeAttendanceSummary

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Store path helpers
# ---------------------------------------------------------------------------

def _store_path() -> Path:
    return Path(os.environ.get(
        "ATTENDANCE_STORE_PATH",
        str(Path(__file__).parent.parent / "attendance_recorder" / "attendance_store.jsonl"),
    ))


def _employee_roster_path() -> Path:
    return Path(os.environ.get(
        "EMPLOYEE_ROSTER_XLSX_PATH",
        str(Path(__file__).parent.parent / "employee_data_ingester" / "roster.xlsx"),
    ))


# ---------------------------------------------------------------------------
# Store I/O
# ---------------------------------------------------------------------------

def _load_store(path: Path) -> list[dict]:
    if not path.exists():
        return []
    with open(path, encoding="utf-8") as f:
        return [json.loads(line) for line in f if line.strip()]


# ---------------------------------------------------------------------------
# Date range helpers
# ---------------------------------------------------------------------------

def _date_range(start: date, end: date) -> list[date]:
    if end < start:
        end, start = start, end
    out: list[date] = []
    cur = start
    while cur <= end:
        out.append(cur)
        cur += timedelta(days=1)
    return out


def _parse_date(value: str | date | None, fallback: date) -> date:
    if value is None:
        return fallback
    if isinstance(value, date):
        return value
    return date.fromisoformat(str(value))


# ---------------------------------------------------------------------------
# Record aggregation
# ---------------------------------------------------------------------------

def _build_employee_index(employees: list[dict]) -> dict[str, dict]:
    """Map employee_id -> canonical employee record."""
    return {emp["employee_id"]: emp for emp in employees}


def _load_roster_employees() -> dict[str, dict]:
    """Load the employee roster via the ingester (uses env var for xlsx path)."""
    try:
        from employee_data_ingester.ingester import run as ingest
        raw = ingest(source="xlsx")
        return _build_employee_index(raw)
    except Exception as exc:
        logger.warning("Could not load employee roster via ingester: %s", exc)
        return {}


def _load_pii_index() -> dict[str, dict]:
    """
    Load the restricted PII index (employee_id → name, email, manager_email, department).
    This supplements the roster when names/emails are needed for notifications.
    Falls back silently if the file is absent.
    """
    pii_path = Path(os.environ.get(
        "EMPLOYEE_PII_PATH",
        str(Path(__file__).parent.parent / "employee_data_ingester" / "employee_pii.jsonl"),
    ))
    if not pii_path.exists():
        logger.debug("PII index not found at %s — employee names/emails will be empty", pii_path)
        return {}
    records: list[dict] = []
    with open(pii_path, encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                records.append(json.loads(line))
            except json.JSONDecodeError:
                continue
    return {rec["employee_id"]: rec for rec in records}


def _aggregate_records(
    records: list[dict],
    start_date: date,
    end_date: date,
    employee_index: dict[str, dict],
    scope: AggregationScope,
    department: Optional[str],
) -> list[AttendanceRow]:
    """
    Return attendance rows for the given date window, optionally filtered.
    Unmatched employee_ids are returned with name="" and dept=None.
    """
    rows: list[AttendanceRow] = []
    for rec in records:
        rec_date = _parse_date(None, date.today())
        try:
            rec_date = date.fromisoformat(str(rec.get("date", ""))[:10])
        except (ValueError, TypeError):
            continue

        if not (start_date <= rec_date <= end_date):
            continue

        emp_id = str(rec.get("employee_id", ""))
        emp = employee_index.get(emp_id, {})

        if scope == AggregationScope.DEPARTMENT and department:
            if emp.get("department") != department:
                continue

        status_str = str(rec.get("status", "UNKNOWN"))
        try:
            status = AttendanceStatus(status_str)
        except ValueError:
            status = AttendanceStatus.UNKNOWN

        rows.append(AttendanceRow(
            employee_id=emp_id,
            name=emp.get("name", ""),
            department=emp.get("department"),
            date=rec_date.isoformat(),
            status=status,
            latitude=rec.get("latitude"),
            longitude=rec.get("longitude"),
        ))

    return rows


def _compute_department_summaries(rows: list[AttendanceRow]) -> list[DepartmentSummary]:
    by_dept: dict[str, list[AttendanceRow]] = defaultdict(list)
    for row in rows:
        dept = row.department or "Unknown"
        by_dept[dept].append(row)

    summaries: list[DepartmentSummary] = []
    for dept, dept_rows in sorted(by_dept.items()):
        total = len(dept_rows)
        present = sum(1 for r in dept_rows if r.status == AttendanceStatus.PASS)
        absent = sum(1 for r in dept_rows if r.status == AttendanceStatus.FAIL)
        flagged = sum(1 for r in dept_rows if r.status == AttendanceStatus.FLAGGED)
        rate = present / total if total > 0 else 0.0
        summaries.append(DepartmentSummary(
            department=dept,
            total=total,
            present=present,
            absent=absent,
            flagged=flagged,
            attendance_rate=round(rate * 100, 1),
        ))
    return summaries


def _company_attendance_rate(rows: list[AttendanceRow]) -> float:
    if not rows:
        return 0.0
    return round(sum(1 for r in rows if r.status == AttendanceStatus.PASS) / len(rows) * 100, 1)


# ---------------------------------------------------------------------------
# Core generator
# ---------------------------------------------------------------------------

def generate(
    *,
    report_type: ReportType,
    start_date: Optional[str | date] = None,
    end_date: Optional[str | date] = None,
    scope: AggregationScope = AggregationScope.COMPANY_WIDE,
    department: Optional[str] = None,
    format: ReportFormat = ReportFormat.HTML_EMAIL,
    store_path: Optional[str | Path] = None,
) -> Report:
    """
    Produce a report of the given type.

    Parameters
    ----------
    report_type : DAILY | WEEKLY | MONTHLY
    start_date, end_date : ISO date strings or date objects.
        Inferred from report_type + end_date if not provided.
    scope : COMPANY_WIDE | DEPARTMENT | TEAM
        DEPARTMENT filters to a specific department; pass dept via `department`.
        TEAM is accepted but scoped to department (one team per dept for now).
    department : str — required when scope is DEPARTMENT
    format : HTML_EMAIL | PDF — passed to formatter; stored in report metadata
    store_path : override the default attendance store path

    Returns
    -------
    Report object with rows, department_summaries, and metadata.
    """
    t0 = time.monotonic()

    today = date.today()
    end_dt = _parse_date(end_date, today)

    if report_type == ReportType.DAILY:
        start_dt = end_dt
    elif report_type == ReportType.WEEKLY:
        start_dt = end_dt - timedelta(days=6)
    elif report_type == ReportType.MONTHLY:
        start_dt = end_dt - timedelta(days=29)
    else:
        start_dt = _parse_date(start_date, end_dt - timedelta(days=6))

    # Normalise to ISO strings
    start_str = start_dt.isoformat()
    end_str = end_dt.isoformat()

    # Load records + roster
    path = Path(store_path) if store_path else _store_path()
    records = _load_store(path)
    emp_index = _load_roster_employees()

    rows = _aggregate_records(records, start_dt, end_dt, emp_index, scope, department)

    dept_summaries = _compute_department_summaries(rows)
    company_rate = _company_attendance_rate(rows)
    unique_emp_ids = len({r.employee_id for r in rows})

    elapsed_ms = (time.monotonic() - t0) * 1000

    return Report(
        id=f"rpt-{uuid.uuid4().hex[:8]}",
        type=report_type,
        scope=scope,
        department=department,
        start_date=start_str,
        end_date=end_str,
        generated_at=datetime.now(timezone.utc),
        generation_time_ms=round(elapsed_ms, 2),
        rows=rows,
        employee_count=unique_emp_ids,
        row_count=len(rows),
        department_summaries=dept_summaries,
        company_attendance_rate=company_rate,
    )


# ---------------------------------------------------------------------------
# Convenience helpers
# ---------------------------------------------------------------------------

def generate_daily(
    *,
    dt: Optional[date | str] = None,
    scope: AggregationScope = AggregationScope.COMPANY_WIDE,
    department: Optional[str] = None,
    format: ReportFormat = ReportFormat.HTML_EMAIL,
    store_path: Optional[str | Path] = None,
) -> Report:
    """Daily attendance report for the given date (default: today)."""
    d = _parse_date(dt, date.today())
    return generate(
        report_type=ReportType.DAILY,
        start_date=d.isoformat(),
        end_date=d.isoformat(),
        scope=scope,
        department=department,
        format=format,
        store_path=store_path,
    )


def generate_weekly(
    *,
    end_date: Optional[date | str] = None,
    scope: AggregationScope = AggregationScope.COMPANY_WIDE,
    department: Optional[str] = None,
    format: ReportFormat = ReportFormat.HTML_EMAIL,
    store_path: Optional[str | Path] = None,
) -> Report:
    """Weekly report covering the 7 days ending on end_date (default: today)."""
    d = _parse_date(end_date, date.today())
    return generate(
        report_type=ReportType.WEEKLY,
        end_date=d.isoformat(),
        scope=scope,
        department=department,
        format=format,
        store_path=store_path,
    )


def get_employee_attendance_summary(
    *,
    report_date: str,
    store_path: Optional[str | Path] = None,
) -> list[EmployeeAttendanceSummary]:
    """
    Return per-employee attendance summaries for a single date.

    Employee name, email, department, and manager_email are enriched from
    the restricted PII index (employee_pii.jsonl) to avoid pulling those
    fields from attendance_store.jsonl (which doesn't contain them).
    """
    dt = date.fromisoformat(report_date)
    path = Path(store_path) if store_path else _store_path()
    records = _load_store(path)
    # Filter to the target date
    filtered = [
        rec for rec in records
        if str(rec.get("date", ""))[:10] == report_date
    ]
    summaries = attendance_summary_from_records(filtered)
    # Enrich with PII data (name, email, department, manager_email)
    pii_index = _load_pii_index()
    for s in summaries:
        pii = pii_index.get(s.employee_id, {})
        if pii:
            s.name = pii.get("name", s.name) or s.name
            s.email = pii.get("email", s.email) or s.email
            s.department = pii.get("department", s.department) or s.department
            s.manager_email = pii.get("manager_email", s.manager_email) or s.manager_email
    return summaries


def generate_monthly(
    *,
    end_date: Optional[date | str] = None,
    scope: AggregationScope = AggregationScope.COMPANY_WIDE,
    department: Optional[str] = None,
    format: ReportFormat = ReportFormat.HTML_EMAIL,
    store_path: Optional[str | Path] = None,
) -> Report:
    """Monthly report covering the 30 days ending on end_date (default: today)."""
    d = _parse_date(end_date, date.today())
    return generate(
        report_type=ReportType.MONTHLY,
        end_date=d.isoformat(),
        scope=scope,
        department=department,
        format=format,
        store_path=store_path,
    )