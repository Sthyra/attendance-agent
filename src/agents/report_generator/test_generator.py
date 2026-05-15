"""Tests for ReportGenerator."""
from __future__ import annotations

import json
import os
import tempfile
from datetime import date, datetime, timezone

import pytest

from .models import (
    AggregationScope,
    AttendanceRow,
    AttendanceStatus,
    DepartmentSummary,
    Report,
    ReportFormat,
    ReportType,
)
from .generator import (
    generate,
    generate_daily,
    generate_monthly,
    generate_weekly,
)
from .formatters import format_as_html_email


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------

def make_store(tmp_dir: str, records: list[dict]) -> str:
    path = os.path.join(tmp_dir, "attendance_store.jsonl")
    with open(path, "w", encoding="utf-8") as f:
        for rec in records:
            f.write(json.dumps(rec) + "\n")
    return path


def make_roster(tmp_dir: str, employees: list[dict]) -> str:
    import openpyxl
    path = os.path.join(tmp_dir, "roster.xlsx")
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.append(["employee_id", "name", "email", "department"])
    for emp in employees:
        ws.append([emp["employee_id"], emp["name"], emp["email"], emp.get("department", "")])
    wb.save(path)
    return path


# ---------------------------------------------------------------------------
# Report model tests
# ---------------------------------------------------------------------------

class TestReportModels:
    def test_attendance_row_to_dict(self):
        row = AttendanceRow(
            employee_id="E001",
            name="Alice Adams",
            department="Engineering",
            date="2026-05-13",
            status=AttendanceStatus.PASS,
            latitude=22.5,
            longitude=88.3,
        )
        d = row.to_dict()
        assert d["employee_id"] == "E001"
        assert d["status"] == "PASS"
        assert d["latitude"] == 22.5

    def test_department_summary_to_dict(self):
        s = DepartmentSummary(
            department="Sales",
            total=10,
            present=8,
            absent=1,
            flagged=1,
            attendance_rate=80.0,
        )
        d = s.to_dict()
        assert d["department"] == "Sales"
        assert d["attendance_rate"] == 80.0

    def test_report_to_dict(self):
        r = Report(
            id="rpt-abc12345",
            type=ReportType.DAILY,
            scope=AggregationScope.COMPANY_WIDE,
            department=None,
            start_date="2026-05-13",
            end_date="2026-05-13",
            generated_at=datetime(2026, 5, 13, 10, 0, 0, tzinfo=timezone.utc),
            generation_time_ms=12.5,
            rows=[],
            employee_count=0,
            row_count=0,
            department_summaries=[],
            company_attendance_rate=0.0,
        )
        d = r.to_dict()
        assert d["id"] == "rpt-abc12345"
        assert d["type"] == "daily"
        assert d["scope"] == "company_wide"


# ---------------------------------------------------------------------------
# Generate tests
# ---------------------------------------------------------------------------

class TestGenerateDaily:
    def test_daily_report_empty_store(self, tmp_path):
        store_path = make_store(str(tmp_path), [])
        rosters_path = make_roster(str(tmp_path), [])

        os.environ["ATTENDANCE_STORE_PATH"] = store_path
        os.environ["EMPLOYEE_ROSTER_XLSX_PATH"] = rosters_path

        r = generate(report_type=ReportType.DAILY, end_date="2026-05-13")

        assert r.type == ReportType.DAILY
        assert r.start_date == "2026-05-13"
        assert r.end_date == "2026-05-13"
        assert r.generation_time_ms > 0
        assert r.row_count == 0

    def test_daily_report_single_record(self, tmp_path):
        store_path = make_store(str(tmp_path), [
            {
                "employee_id": "E001",
                "date": "2026-05-13",
                "status": "PASS",
                "latitude": 22.5,
                "longitude": 88.3,
                "recorded_at": datetime(2026, 5, 13, 9, 0, 0, tzinfo=timezone.utc).isoformat(),
            },
        ])
        roster_path = make_roster(str(tmp_path), [
            {"employee_id": "E001", "name": "Alice Adams", "email": "alice@corp.com", "department": "Engineering"},
        ])

        os.environ["ATTENDANCE_STORE_PATH"] = store_path
        os.environ["EMPLOYEE_ROSTER_XLSX_PATH"] = roster_path

        r = generate(report_type=ReportType.DAILY, end_date="2026-05-13")

        assert r.row_count == 1
        assert r.rows[0].employee_id == "E001"
        assert r.rows[0].status == AttendanceStatus.PASS

    def test_daily_report_filters_out_of_range(self, tmp_path):
        store_path = make_store(str(tmp_path), [
            {"employee_id": "E001", "date": "2026-05-10", "status": "PASS"},
            {"employee_id": "E002", "date": "2026-05-13", "status": "FAIL"},
            {"employee_id": "E003", "date": "2026-05-15", "status": "PASS"},
        ])
        roster_path = make_roster(str(tmp_path), [])

        os.environ["ATTENDANCE_STORE_PATH"] = store_path
        os.environ["EMPLOYEE_ROSTER_XLSX_PATH"] = roster_path

        r = generate(report_type=ReportType.DAILY, end_date="2026-05-13")

        assert r.row_count == 1
        assert r.rows[0].employee_id == "E002"

    def test_daily_report_department_scope_filter(self, tmp_path):
        store_path = make_store(str(tmp_path), [
            {"employee_id": "E001", "date": "2026-05-13", "status": "PASS"},
            {"employee_id": "E002", "date": "2026-05-13", "status": "FAIL"},
        ])
        roster_path = make_roster(str(tmp_path), [
            {"employee_id": "E001", "name": "Alice", "email": "a@corp.com", "department": "Engineering"},
            {"employee_id": "E002", "name": "Bob", "email": "b@corp.com", "department": "Sales"},
        ])

        os.environ["ATTENDANCE_STORE_PATH"] = store_path
        os.environ["EMPLOYEE_ROSTER_XLSX_PATH"] = roster_path

        r = generate(
            report_type=ReportType.DAILY,
            end_date="2026-05-13",
            scope=AggregationScope.DEPARTMENT,
            department="Engineering",
        )

        assert r.row_count == 1
        assert r.rows[0].department == "Engineering"
        assert r.department == "Engineering"


class TestGenerateWeekly:
    def test_weekly_report_date_range(self, tmp_path):
        store_path = make_store(str(tmp_path), [
            {"employee_id": "E001", "date": "2026-05-07", "status": "PASS"},
            {"employee_id": "E001", "date": "2026-05-13", "status": "PASS"},
        ])
        roster_path = make_roster(str(tmp_path), [
            {"employee_id": "E001", "name": "Alice", "email": "a@corp.com", "department": "Engineering"},
        ])

        os.environ["ATTENDANCE_STORE_PATH"] = store_path
        os.environ["EMPLOYEE_ROSTER_XLSX_PATH"] = roster_path

        r = generate(report_type=ReportType.WEEKLY, end_date="2026-05-13")

        assert r.start_date == "2026-05-07"
        assert r.end_date == "2026-05-13"
        assert r.row_count == 2


class TestGenerateMonthly:
    def test_monthly_report_date_range(self, tmp_path):
        store_path = make_store(str(tmp_path), [
            {"employee_id": "E001", "date": "2026-04-14", "status": "PASS"},
            {"employee_id": "E001", "date": "2026-05-13", "status": "PASS"},
        ])
        roster_path = make_roster(str(tmp_path), [
            {"employee_id": "E001", "name": "Alice", "email": "a@corp.com", "department": "Engineering"},
        ])

        os.environ["ATTENDANCE_STORE_PATH"] = store_path
        os.environ["EMPLOYEE_ROSTER_XLSX_PATH"] = roster_path

        r = generate(report_type=ReportType.MONTHLY, end_date="2026-05-13")

        assert r.start_date == "2026-04-14"
        assert r.end_date == "2026-05-13"
        assert r.row_count == 2


class TestCompanyAttendanceRate:
    def test_rate_100_percent(self, tmp_path):
        store_path = make_store(str(tmp_path), [
            {"employee_id": "E001", "date": "2026-05-13", "status": "PASS"},
            {"employee_id": "E002", "date": "2026-05-13", "status": "PASS"},
        ])
        roster_path = make_roster(str(tmp_path), [
            {"employee_id": "E001", "name": "Alice", "email": "a@corp.com", "department": "Eng"},
            {"employee_id": "E002", "name": "Bob", "email": "b@corp.com", "department": "Eng"},
        ])

        os.environ["ATTENDANCE_STORE_PATH"] = store_path
        os.environ["EMPLOYEE_ROSTER_XLSX_PATH"] = roster_path

        r = generate(report_type=ReportType.DAILY, end_date="2026-05-13")
        assert r.company_attendance_rate == 100.0

    def test_rate_50_percent(self, tmp_path):
        store_path = make_store(str(tmp_path), [
            {"employee_id": "E001", "date": "2026-05-13", "status": "PASS"},
            {"employee_id": "E002", "date": "2026-05-13", "status": "FAIL"},
        ])
        roster_path = make_roster(str(tmp_path), [
            {"employee_id": "E001", "name": "Alice", "email": "a@corp.com", "department": "Eng"},
            {"employee_id": "E002", "name": "Bob", "email": "b@corp.com", "department": "Eng"},
        ])

        os.environ["ATTENDANCE_STORE_PATH"] = store_path
        os.environ["EMPLOYEE_ROSTER_XLSX_PATH"] = roster_path

        r = generate(report_type=ReportType.DAILY, end_date="2026-05-13")
        assert r.company_attendance_rate == 50.0

    def test_rate_zero_empty(self, tmp_path):
        store_path = make_store(str(tmp_path), [])
        roster_path = make_roster(str(tmp_path), [])

        os.environ["ATTENDANCE_STORE_PATH"] = store_path
        os.environ["EMPLOYEE_ROSTER_XLSX_PATH"] = roster_path

        r = generate(report_type=ReportType.DAILY, end_date="2026-05-13")
        assert r.company_attendance_rate == 0.0


class TestDepartmentSummaries:
    def test_summaries_aggregated_correctly(self, tmp_path):
        store_path = make_store(str(tmp_path), [
            {"employee_id": "E001", "date": "2026-05-13", "status": "PASS"},
            {"employee_id": "E002", "date": "2026-05-13", "status": "PASS"},
            {"employee_id": "E003", "date": "2026-05-13", "status": "FAIL"},
            {"employee_id": "E004", "date": "2026-05-13", "status": "FLAGGED"},
        ])
        roster_path = make_roster(str(tmp_path), [
            {"employee_id": "E001", "name": "A", "email": "a@corp.com", "department": "Engineering"},
            {"employee_id": "E002", "name": "B", "email": "b@corp.com", "department": "Engineering"},
            {"employee_id": "E003", "name": "C", "email": "c@corp.com", "department": "Engineering"},
            {"employee_id": "E004", "name": "D", "email": "d@corp.com", "department": "Sales"},
        ])

        os.environ["ATTENDANCE_STORE_PATH"] = store_path
        os.environ["EMPLOYEE_ROSTER_XLSX_PATH"] = roster_path

        r = generate(report_type=ReportType.DAILY, end_date="2026-05-13")

        eng = next((s for s in r.department_summaries if s.department == "Engineering"), None)
        assert eng is not None
        assert eng.total == 3
        assert eng.present == 2
        assert eng.absent == 1
        assert eng.flagged == 0

        sales = next((s for s in r.department_summaries if s.department == "Sales"), None)
        assert sales is not None
        assert sales.total == 1
        assert sales.flagged == 1


# ---------------------------------------------------------------------------
# Convenience helper tests
# ---------------------------------------------------------------------------

class TestGenerateHelpers:
    def test_generate_daily_helper(self, tmp_path):
        store_path = make_store(str(tmp_path), [
            {"employee_id": "E001", "date": "2026-05-13", "status": "PASS"},
        ])
        roster_path = make_roster(str(tmp_path), [
            {"employee_id": "E001", "name": "Alice", "email": "a@corp.com", "department": "Eng"},
        ])
        os.environ["ATTENDANCE_STORE_PATH"] = store_path
        os.environ["EMPLOYEE_ROSTER_XLSX_PATH"] = roster_path

        r = generate_daily(dt=date(2026, 5, 13))
        assert r.type == ReportType.DAILY
        assert r.row_count == 1

    def test_generate_weekly_helper(self, tmp_path):
        store_path = make_store(str(tmp_path), [])
        roster_path = make_roster(str(tmp_path), [])
        os.environ["ATTENDANCE_STORE_PATH"] = store_path
        os.environ["EMPLOYEE_ROSTER_XLSX_PATH"] = roster_path

        r = generate_weekly(end_date=date(2026, 5, 13))
        assert r.type == ReportType.WEEKLY

    def test_generate_monthly_helper(self, tmp_path):
        store_path = make_store(str(tmp_path), [])
        roster_path = make_roster(str(tmp_path), [])
        os.environ["ATTENDANCE_STORE_PATH"] = store_path
        os.environ["EMPLOYEE_ROSTER_XLSX_PATH"] = roster_path

        r = generate_monthly(end_date=date(2026, 5, 13))
        assert r.type == ReportType.MONTHLY


# ---------------------------------------------------------------------------
# HTML formatter tests
# ---------------------------------------------------------------------------

class TestHtmlFormatter:
    def test_html_email_contains_summary(self, tmp_path):
        r = Report(
            id="rpt-test001",
            type=ReportType.DAILY,
            scope=AggregationScope.COMPANY_WIDE,
            department=None,
            start_date="2026-05-13",
            end_date="2026-05-13",
            generated_at=datetime(2026, 5, 13, 10, 0, 0, tzinfo=timezone.utc),
            generation_time_ms=5.0,
            rows=[],
            employee_count=0,
            row_count=0,
            department_summaries=[],
            company_attendance_rate=0.0,
        )
        html = format_as_html_email(r)
        assert "Attendance Report" in html
        assert "rpt-test001" in html
        assert "DAILY" in html

    def test_html_email_contains_records(self, tmp_path):
        r = Report(
            id="rpt-test002",
            type=ReportType.WEEKLY,
            scope=AggregationScope.DEPARTMENT,
            department="Engineering",
            start_date="2026-05-07",
            end_date="2026-05-13",
            generated_at=datetime(2026, 5, 13, 10, 0, 0, tzinfo=timezone.utc),
            generation_time_ms=8.0,
            rows=[
                AttendanceRow(
                    employee_id="E001",
                    name="Alice Adams",
                    department="Engineering",
                    date="2026-05-13",
                    status=AttendanceStatus.PASS,
                ),
                AttendanceRow(
                    employee_id="E002",
                    name="Bob Brown",
                    department="Engineering",
                    date="2026-05-13",
                    status=AttendanceStatus.FAIL,
                ),
            ],
            employee_count=2,
            row_count=2,
            department_summaries=[],
            company_attendance_rate=50.0,
        )
        html = format_as_html_email(r)
        assert "Alice Adams" in html
        assert "Bob Brown" in html
        assert "PASS" in html
        assert "FAIL" in html

    def test_html_email_greeting(self, tmp_path):
        r = Report(
            id="rpt-test003",
            type=ReportType.DAILY,
            scope=AggregationScope.COMPANY_WIDE,
            department=None,
            start_date="2026-05-13",
            end_date="2026-05-13",
            generated_at=datetime(2026, 5, 13, 10, 0, 0, tzinfo=timezone.utc),
            generation_time_ms=3.0,
            rows=[],
            employee_count=0,
            row_count=0,
            department_summaries=[],
            company_attendance_rate=0.0,
        )
        html = format_as_html_email(r, recipient_name="HR Team")
        assert "Hi HR Team" in html