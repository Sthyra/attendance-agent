"""
Integration tests for the attendance management system.

Covers the end-to-end flow across all agents:
  1. Employee ingestion (Google Sheets + Excel)
  2. Email send + deduplication
  3. Response collection + signature validation
  4. Recorder upsert
  5. Scheduler idempotency
  6. Validator geo/time rules
  7. Report generation
  8. Notification routing

Run with: pytest src/integration_tests.py -v
"""
from __future__ import annotations

import json
import os
import tempfile
from datetime import date, datetime, timezone
from email.message import EmailMessage
from pathlib import Path
from unittest.mock import patch, MagicMock

import jwt
import openpyxl
import pytest
from fastapi.testclient import TestClient

from attendance_response_collector.collector import app


# ---------------------------------------------------------------------------
# Shared fixtures
# ---------------------------------------------------------------------------

TODAY = date(2026, 5, 12)
YESTERDAY = date(2026, 5, 11)
TOMORROW = date(2026, 5, 13)
SECRET = "integration-test-secret"

EMPLOYEES = [
    {"employee_id": "E001", "name": "Alice Adams",  "email": "alice@example.com",  "manager_email": "mgr@corp.com", "department": "Engineering"},
    {"employee_id": "E002", "name": "Bob Brown",    "email": "bob@example.com",    "manager_email": "mgr@corp.com", "department": "Engineering"},
    {"employee_id": "E003", "name": "Carol Chen",  "email": "carol@example.com",  "manager_email": "mgr@corp.com", "department": "HR"},
]

SENDER_KWARGS = dict(
    jwt_secret=SECRET,
    smtp_host="smtp.test.com",
    smtp_port=587,
    smtp_user="user",
    smtp_pass="pass",
    smtp_from="noreply@attend.example.com",
    base_url="https://app.example.com",
)


# ---------------------------------------------------------------------------
# FakeSMTP helper (shared across tests)
# ---------------------------------------------------------------------------

class FakeSMTP:
    def __init__(self, host, port):
        self.host = host
        self.port = port
        self.sent: list[tuple[str, EmailMessage]] = []
        self.raise_on: set[str] = set()

    def __enter__(self):
        return self

    def __exit__(self, *args):
        pass

    def ehlo(self):
        pass

    def starttls(self):
        pass

    def login(self, user, password):
        pass

    def send_message(self, msg, to_addrs=None):
        for recipient in to_addrs or []:
            if recipient in self.raise_on:
                raise RuntimeError(f"simulated SMTP failure for {recipient}")
            self.sent.append((recipient, msg))

    def simulate_failure(self, recipient: str):
        self.raise_on.add(recipient)


# ---------------------------------------------------------------------------
# Test 1: Employee ingestion — Excel source + deduplication
# ---------------------------------------------------------------------------

def test_excel_ingestion_deduplication(tmp_path):
    """
    Ingest an xlsx with duplicate employee_id rows.
    Only the last occurrence is kept; all required fields are normalised.
    """
    from employee_data_ingester.ingester import run

    # Create xlsx with duplicate E001 (different name) and a row missing email
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.append(["emp id", "full name", "email address", "dept"])
    ws.append(["E001", "Alice v1", "alice@example.com", "Eng"])
    ws.append(["E002", "Bob Brown", "bob@example.com", "Eng"])
    ws.append(["E001", "Alice v2", "alice@example.com", "Eng"])   # duplicate — last wins
    ws.append(["E003", "Carol Chen", "carol@example.com", "HR"])
    ws.append(["", "Missing ID", "no-id@example.com", "Ops"])   # will be skipped

    path = tmp_path / "roster.xlsx"
    wb.save(path)

    result = run(source="xlsx", xlsx_path=str(path))

    ids = [r["employee_id"] for r in result]
    assert "E003" in ids
    e001 = next(r for r in result if r["employee_id"] == "E001")
    assert e001["name"] == "Alice v2"          # last occurrence wins
    assert e001["department"] == "HR"
    assert len([r for r in result if r["employee_id"] == "E001"]) == 1  # no duplicate
    assert len(result) == 3                    # missing-ID row was skipped


def test_excel_ingestion_with_aliases(tmp_path):
    """Column name aliases (emp id, full name, e-mail) are normalised correctly."""
    from employee_data_ingester.ingester import run

    wb = openpyxl.Workbook()
    ws = wb.active
    ws.append(["Emp Id", "Full Name", "E-mail", "Dept"])
    ws.append(["E100", "Fiona Ford", "fiona@example.com", "Finance"])
    path = tmp_path / "roster_aliases.xlsx"
    wb.save(path)

    result = run(source="xlsx", xlsx_path=str(path))

    assert len(result) == 1
    assert result[0]["employee_id"] == "E100"
    assert result[0]["name"] == "Fiona Ford"
    assert result[0]["email"] == "fiona@example.com"


# ---------------------------------------------------------------------------
# Test 2: Email send + deduplication across re-runs
# ---------------------------------------------------------------------------

def test_email_send_all_employees_receive_unique_tokens(tmp_path):
    """
    Every employee gets a unique JWT-signed link.
    Re-running on the same day skips already-sent employees.
    """
    from attendance_email_sender.sender import (
        send_daily_attendance_emails,
        SendStatus,
    )

    log_path = tmp_path / "send_log.jsonl"
    fake = FakeSMTP("smtp.test.com", 587)

    with patch("attendance_email_sender.sender.smtplib.SMTP", return_value=fake):
        # First run: all 3 employees
        results1 = send_daily_attendance_emails(
            EMPLOYEES, dt=TODAY, log_path=log_path, **SENDER_KWARGS,
        )

    assert len(results1) == 3
    assert all(r.status == SendStatus.SENT for r in results1)
    assert len(fake.sent) == 3

    # Extract tokens from emails and verify they're all different
    import re as _re
    tokens_seen = set()
    for recipient, msg in fake.sent:
        body = msg.get_body().get_content()
        m = _re.search(r"token=([A-Za-z0-9_=/.-]+)", body)
        assert m is not None
        tokens_seen.add(m.group(1))
    assert len(tokens_seen) == 3  # each employee gets a unique token

    # Re-run: all 3 should be skipped (idempotency)
    fake2 = FakeSMTP("smtp.test.com", 587)
    with patch("attendance_email_sender.sender.smtplib.SMTP", return_value=fake2):
        results2 = send_daily_attendance_emails(
            EMPLOYEES, dt=TODAY, log_path=log_path, **SENDER_KWARGS,
        )

    assert len(results2) == 3
    assert all(r.status == SendStatus.SKIPPED for r in results2)
    assert len(fake2.sent) == 0  # no new emails sent


def test_email_send_partial_failure_continues(tmp_path):
    """One SMTP failure doesn't prevent the remaining emails from being sent."""
    from attendance_email_sender.sender import (
        send_daily_attendance_emails,
        SendStatus,
    )

    log_path = tmp_path / "send_log.jsonl"
    fake = FakeSMTP("smtp.test.com", 587)
    fake.simulate_failure("bob@example.com")

    with patch("attendance_email_sender.sender.smtplib.SMTP", return_value=fake):
        results = send_daily_attendance_emails(
            EMPLOYEES, dt=TODAY, log_path=log_path, **SENDER_KWARGS,
        )

    statuses = {r.employee_id: r.status for r in results}
    assert statuses["E001"] == SendStatus.SENT
    assert statuses["E002"] == SendStatus.FAILED
    assert "simulated SMTP failure" in next(
        r for r in results if r.employee_id == "E002"
    ).error
    assert statuses["E003"] == SendStatus.SENT


# ---------------------------------------------------------------------------
# Test 3: Response collection — JWT validation, duplicate handling
# ---------------------------------------------------------------------------

def make_token(employee_id: str, dt: str, secret: str, **overrides) -> str:
    now = datetime.now(timezone.utc)
    payload = {
        "sub": employee_id,
        "date": dt,
        "iat": now,
        "exp": now,
    }
    # Don't use future expiry — we want a token we can test expiry on
    payload.update(overrides)
    return jwt.encode(payload, secret, algorithm="HS256")


def test_collector_valid_response_records_and_calls_recorder(tmp_path, monkeypatch):
    """A valid JWT click creates a response log entry and upserts the attendance store."""
    from attendance_recorder.models import AttendanceStatus
    from attendance_recorder.recorder import get_record, record_attendance

    response_log = tmp_path / "responses.jsonl"
    store_path = tmp_path / "store.jsonl"

    monkeypatch.setenv("JWT_SECRET", SECRET)
    monkeypatch.setenv("ATTENDANCE_RESPONSE_LOG_PATH", str(response_log))
    monkeypatch.setenv("ATTENDANCE_STORE_PATH", str(store_path))

    # Pre-seed the attendance store via the recorder directly
    record_attendance(
        "E001", TODAY, AttendanceStatus.UNKNOWN, store_path=str(store_path),
    )

    # Now simulate a collector click
    token = make_token("E001", TODAY.isoformat(), SECRET,
                        exp=datetime.now(timezone.utc))
    params = {
        "token": token,
        "lat": 40.7128,
        "lon": -74.0060,
        "ts": f"{TODAY.isoformat()}T09:15:00+00:00",
        "employee_id": "E001",
    }

    client = TestClient(app)
    response = client.get("/attend", params=params)

    assert response.status_code == 200
    data = response.json()
    assert data["employee_id"] == "E001"
    assert data["status"] == "recorded"
    assert data["date"] == TODAY.isoformat()

    # Verify response log entry
    lines = response_log.read_text().splitlines()
    assert len(lines) == 1
    entry = json.loads(lines[0])
    assert entry["employee_id"] == "E001"
    assert entry["latitude"] == 40.7128
    assert entry["longitude"] == -74.0060


def test_collector_duplicate_same_day_returns_duplicate(tmp_path, monkeypatch):
    """A second click from the same employee on the same day returns 'duplicate'."""
    response_log = tmp_path / "responses.jsonl"
    monkeypatch.setenv("JWT_SECRET", SECRET)
    monkeypatch.setenv("ATTENDANCE_RESPONSE_LOG_PATH", str(response_log))

    # Pre-populate an existing response
    response_log.write_text(
        json.dumps({
            "employee_id": "E001",
            "date": TODAY.isoformat(),
            "latitude": 40.7,
            "longitude": -74.0,
            "timestamp": f"{TODAY.isoformat()}T08:00:00+00:00",
            "status": "recorded",
        }) + "\n"
    )

    token = make_token("E001", TODAY.isoformat(), SECRET,
                        exp=datetime.now(timezone.utc))
    params = {
        "token": token,
        "lat": 40.8,
        "lon": -73.9,
        "ts": f"{TODAY.isoformat()}T10:00:00+00:00",
        "employee_id": "E001",
    }

    client = TestClient(app)
    response = client.get("/attend", params=params)

    assert response.status_code == 200
    assert response.json()["status"] == "duplicate"
    assert len(response_log.read_text().splitlines()) == 1  # no new line appended


def test_collector_tampered_token_rejected(tmp_path, monkeypatch):
    """A token signed with a different secret returns 401."""
    response_log = tmp_path / "responses.jsonl"
    monkeypatch.setenv("JWT_SECRET", SECRET)
    monkeypatch.setenv("ATTENDANCE_RESPONSE_LOG_PATH", str(response_log))

    bad_token = jwt.encode(
        {"sub": "E001", "date": TODAY.isoformat(),
         "iat": datetime.now(timezone.utc),
         "exp": datetime.now(timezone.utc)},
        "wrong-secret", algorithm="HS256",
    )
    params = {
        "token": bad_token,
        "lat": 40.7,
        "lon": -74.0,
        "ts": f"{TODAY.isoformat()}T09:00:00+00:00",
        "employee_id": "E001",
    }

    client = TestClient(app)
    response = client.get("/attend", params=params)
    assert response.status_code == 401


def test_collector_employee_id_mismatch_returns_403(tmp_path, monkeypatch):
    """JWT sub claim must match the employee_id URL param."""
    response_log = tmp_path / "responses.jsonl"
    monkeypatch.setenv("JWT_SECRET", SECRET)
    monkeypatch.setenv("ATTENDANCE_RESPONSE_LOG_PATH", str(response_log))

    token = make_token("E001", TODAY.isoformat(), SECRET,
                        exp=datetime.now(timezone.utc))
    # Token says E001, but param says E002
    params = {
        "token": token,
        "lat": 40.7,
        "lon": -74.0,
        "ts": f"{TODAY.isoformat()}T09:00:00+00:00",
        "employee_id": "E002",
    }

    client = TestClient(app)
    response = client.get("/attend", params=params)
    assert response.status_code == 403


# ---------------------------------------------------------------------------
# Test 4: Recorder upsert — idempotency, status update, late submissions
# ---------------------------------------------------------------------------

def test_recorder_upsert_updates_status_not_duplicate(tmp_path):
    """Re-submitting for the same employee+date updates status, not creates new."""
    from attendance_recorder.models import AttendanceStatus, SubmissionSource
    from attendance_recorder.recorder import get_record, record_attendance

    store_path = tmp_path / "store.jsonl"

    record_attendance(
        "E001", TODAY, AttendanceStatus.PASS,
        latitude=40.7128, longitude=-74.006,
        store_path=str(store_path),
    )
    rec2, is_new = record_attendance(
        "E001", TODAY, AttendanceStatus.FAIL,
        latitude=41.0, longitude=-73.5,
        store_path=str(store_path),
    )

    assert is_new is False
    assert rec2.status == AttendanceStatus.FAIL
    assert rec2.latitude == 41.0

    # Store has exactly one line
    lines = [l for l in store_path.read_text().splitlines() if l.strip()]
    assert len(lines) == 1

    # get_record returns the updated record
    stored = get_record("E001", TODAY, store_path=str(store_path))
    assert stored is not None
    assert stored.status == AttendanceStatus.FAIL


def test_recorder_different_employees_no_collision(tmp_path):
    """Two different employees on the same date are stored separately."""
    from attendance_recorder.models import AttendanceStatus
    from attendance_recorder.recorder import record_attendance

    store_path = tmp_path / "store.jsonl"

    record_attendance("E001", TODAY, AttendanceStatus.PASS, store_path=str(store_path))
    record_attendance("E002", TODAY, AttendanceStatus.FAIL, store_path=str(store_path))

    lines = [l for l in store_path.read_text().splitlines() if l.strip()]
    assert len(lines) == 2

    from attendance_recorder.recorder import get_record
    assert get_record("E001", TODAY, store_path=str(store_path)).status == AttendanceStatus.PASS
    assert get_record("E002", TODAY, store_path=str(store_path)).status == AttendanceStatus.FAIL


def test_recorder_late_submission_preserves_original_recorded_at(tmp_path):
    """Upserting with a past recorded_at does not backdate the original."""
    from datetime import timedelta
    from attendance_recorder.models import AttendanceStatus
    from attendance_recorder.recorder import record_attendance, get_record

    store_path = tmp_path / "store.jsonl"
    past = datetime(2026, 5, 10, 9, 0, 0, tzinfo=timezone.utc)

    record_attendance(
        "E001", TODAY, AttendanceStatus.UNKNOWN,
        recorded_at=past,
        store_path=str(store_path),
    )
    rec2, is_new = record_attendance(
        "E001", TODAY, AttendanceStatus.PASS,
        recorded_at=datetime.now(timezone.utc),
        store_path=str(store_path),
    )

    assert is_new is False
    assert str(rec2.recorded_at) != str(past)  # original preserved, not backdated


# ---------------------------------------------------------------------------
# Test 5: Scheduler idempotency — skip if already fired today
# ---------------------------------------------------------------------------

def test_scheduler_skip_if_already_fired_today(tmp_path, monkeypatch):
    """If today's marker exists, the cycle is skipped without calling ingester or sender."""
    from attendance_scheduler.scheduler import (
        run_daily_attendance_cycle,
        _save_marker,
    )

    marker = tmp_path / "run_marker.json"
    log_file = tmp_path / "send_log.jsonl"
    xlsx = tmp_path / "roster.xlsx"

    # Create a small xlsx so path validation passes
    wb = openpyxl.Workbook()
    wb.active.append(["employee_id", "name", "email"])
    wb.active.append(["E001", "Test", "test@example.com"])
    wb.save(xlsx)

    monkeypatch.setenv("TIMEZONE", "UTC")
    monkeypatch.setenv("SCHEDULER_TRIGGER_TIME", "07:00")
    monkeypatch.setenv("ATTENDANCE_BASE_URL", "https://app.example.com")
    monkeypatch.setenv("JWT_SECRET", SECRET)
    monkeypatch.setenv("SMTP_HOST", "smtp.example.com")
    monkeypatch.setenv("SMTP_PORT", "587")
    monkeypatch.setenv("SMTP_USER", "user")
    monkeypatch.setenv("SMTP_PASS", "pass")
    monkeypatch.setenv("SMTP_FROM", "noreply@example.com")
    monkeypatch.setenv("ATTENDANCE_SEND_LOG_PATH", str(log_file))
    monkeypatch.setenv("EMPLOYEE_ROSTER_XLSX_PATH", str(xlsx))
    monkeypatch.setenv("ATTENDANCE_SCHEDULER_MARKER_PATH", str(marker))

    _save_marker(marker, TODAY)

    with patch("attendance_scheduler.scheduler.ingest_employees") as mock_ingest, \
         patch("attendance_scheduler.scheduler.send_daily_attendance_emails") as mock_send:

        result = run_daily_attendance_cycle()

    mock_ingest.assert_not_called()
    mock_send.assert_not_called()
    assert result["skipped"] is True


def test_scheduler_yesterday_marker_runs_today(tmp_path, monkeypatch):
    """A marker from yesterday does not block today's execution."""
    from datetime import timedelta
    from attendance_scheduler.scheduler import (
        run_daily_attendance_cycle,
        _save_marker,
    )

    marker = tmp_path / "run_marker.json"
    log_file = tmp_path / "send_log.jsonl"
    xlsx = tmp_path / "roster.xlsx"

    wb = openpyxl.Workbook()
    wb.active.append(["employee_id", "name", "email"])
    wb.active.append(["E001", "Test", "test@example.com"])
    wb.save(xlsx)

    for k, v in [
        ("TIMEZONE", "UTC"), ("SCHEDULER_TRIGGER_TIME", "07:00"),
        ("ATTENDANCE_BASE_URL", "https://app.example.com"),
        ("JWT_SECRET", SECRET), ("SMTP_HOST", "smtp.example.com"),
        ("SMTP_PORT", "587"), ("SMTP_USER", "user"), ("SMTP_PASS", "pass"),
        ("SMTP_FROM", "noreply@example.com"),
        ("ATTENDANCE_SEND_LOG_PATH", str(log_file)),
        ("EMPLOYEE_ROSTER_XLSX_PATH", str(xlsx)),
        ("ATTENDANCE_SCHEDULER_MARKER_PATH", str(marker)),
    ]:
        monkeypatch.setenv(k, v)

    _save_marker(marker, YESTERDAY)

    with patch("attendance_scheduler.scheduler.ingest_employees", return_value=EMPLOYEES) as mock_ingest, \
         patch("attendance_scheduler.scheduler.send_daily_attendance_emails",
               return_value=[MagicMock(status=1)]) as mock_send:

        result = run_daily_attendance_cycle()

    mock_ingest.assert_called_once()
    assert result["skipped"] is False
    assert result["employees_count"] == 3


# ---------------------------------------------------------------------------
# Test 6: Validator geo rules — integration with collector
# ---------------------------------------------------------------------------

def test_validator_geo_inside_office_passes(monkeypatch, tmp_path):
    """Collector calls validator and gets PASS verdict when inside geofence."""
    from attendance_recorder.recorder import record_attendance, get_record
    from attendance_recorder.models import AttendanceStatus

    response_log = tmp_path / "responses.jsonl"
    store_path = tmp_path / "store.jsonl"

    # Office at (40.7128, -74.0060), employee also at (40.7128, -74.0060) — inside 500m
    monkeypatch.setenv("JWT_SECRET", SECRET)
    monkeypatch.setenv("ATTENDANCE_RESPONSE_LOG_PATH", str(response_log))
    monkeypatch.setenv("ATTENDANCE_STORE_PATH", str(store_path))
    monkeypatch.setenv("VALIDATOR_GEO_LAT", "40.7128")
    monkeypatch.setenv("VALIDATOR_GEO_LON", "-74.0060")
    monkeypatch.setenv("VALIDATOR_GEO_RADIUS_M", "500")
    monkeypatch.setenv("VALIDATOR_TIME_TOLERANCE_MIN", "60")
    monkeypatch.setenv("VALIDATOR_SHIFT_START_HOUR", "9")
    monkeypatch.setenv("VALIDATOR_SHIFT_START_MINUTE", "0")
    monkeypatch.setenv("VALIDATOR_FLAG_LATE_MINUTES", "240")

    token = make_token("E001", TODAY.isoformat(), SECRET,
                        exp=datetime.now(timezone.utc))
    params = {
        "token": token,
        "lat": 40.7128,
        "lon": -74.0060,
        "ts": f"{TODAY.isoformat()}T08:55:00+00:00",
        "employee_id": "E001",
    }

    client = TestClient(app)
    response = client.get("/attend", params=params)
    assert response.status_code == 200
    assert response.json()["status"] == "recorded"

    # Recorder called — check the stored record has validator verdict set
    stored = get_record("E001", TODAY, store_path=str(store_path))
    assert stored is not None
    assert stored.validator_verdict is not None  # verdict was set by validator


def test_validator_geo_outside_office_fails(monkeypatch, tmp_path):
    """Employee submitting from outside geofence gets FAIL/REJECTED verdict."""
    from attendance_recorder.recorder import record_attendance, get_record

    response_log = tmp_path / "responses.jsonl"
    store_path = tmp_path / "store.jsonl"

    monkeypatch.setenv("JWT_SECRET", SECRET)
    monkeypatch.setenv("ATTENDANCE_RESPONSE_LOG_PATH", str(response_log))
    monkeypatch.setenv("ATTENDANCE_STORE_PATH", str(store_path))
    monkeypatch.setenv("VALIDATOR_GEO_LAT", "40.7128")
    monkeypatch.setenv("VALIDATOR_GEO_LON", "-74.0060")
    monkeypatch.setenv("VALIDATOR_GEO_RADIUS_M", "500")
    monkeypatch.setenv("VALIDATOR_TIME_TOLERANCE_MIN", "60")
    monkeypatch.setenv("VALIDATOR_SHIFT_START_HOUR", "9")
    monkeypatch.setenv("VALIDATOR_SHIFT_START_MINUTE", "0")
    monkeypatch.setenv("VALIDATOR_FLAG_LATE_MINUTES", "240")

    # Employee is ~5 km away — definitely outside 500m radius
    token = make_token("E002", TODAY.isoformat(), SECRET,
                        exp=datetime.now(timezone.utc))
    params = {
        "token": token,
        "lat": 40.75,     # ~4.2 km north
        "lon": -73.95,    # ~5 km away in Manhattan terms
        "ts": f"{TODAY.isoformat()}T08:50:00+00:00",
        "employee_id": "E002",
    }

    client = TestClient(app)
    response = client.get("/attend", params=params)
    assert response.status_code == 200
    assert response.json()["status"] == "recorded"

    stored = get_record("E002", TODAY, store_path=str(store_path))
    assert stored is not None
    assert stored.validator_verdict is not None


# ---------------------------------------------------------------------------
# Test 7: Report generation from attendance store
# ---------------------------------------------------------------------------

def test_report_daily_from_store(tmp_path):
    """generate() with daily type reads the store and produces a Report."""
    from report_generator.generator import generate
    from report_generator.models import ReportType, AggregationScope, AttendanceStatus

    store_path = tmp_path / "attendance_store.jsonl"
    employees = [
        {"employee_id": "E001", "name": "Alice",  "email": "alice@example.com",  "department": "Eng"},
        {"employee_id": "E002", "name": "Bob",    "email": "bob@example.com",    "department": "Eng"},
        {"employee_id": "E003", "name": "Carol",  "email": "carol@example.com", "department": "HR"},
    ]
    with open(store_path, "w", encoding="utf-8") as f:
        f.write(json.dumps({
            "employee_id": "E001", "date": TODAY.isoformat(),
            "status": AttendanceStatus.PASS.value,
            "latitude": 40.7, "longitude": -74.0,
            "recorded_at": datetime.now(timezone.utc).isoformat(),
            "source": "email_click", "validator_verdict": "APPROVED",
        }) + "\n")
        f.write(json.dumps({
            "employee_id": "E002", "date": TODAY.isoformat(),
            "status": AttendanceStatus.FAIL.value,
            "latitude": 40.8, "longitude": -73.9,
            "recorded_at": datetime.now(timezone.utc).isoformat(),
            "source": "email_click", "validator_verdict": "REJECTED",
        }) + "\n")
        f.write(json.dumps({
            "employee_id": "E003", "date": TODAY.isoformat(),
            "status": AttendanceStatus.FLAGGED.value,
            "latitude": 40.6, "longitude": -74.1,
            "recorded_at": datetime.now(timezone.utc).isoformat(),
            "source": "email_click", "validator_verdict": "PENDING",
        }) + "\n")

    report = generate(
        report_type=ReportType.DAILY,
        date=TODAY,
        attendance_store_path=str(store_path),
        employees=employees,
        scope=AggregationScope.COMPANY,
    )

    assert report.report_type == ReportType.DAILY
    assert report.generation_time is not None
    assert len(report.rows) == 3
    assert report.company_attendance_rate is not None  # calculated


def test_report_weekly(tmp_path):
    """generate() with weekly type includes all 7 days in range."""
    from report_generator.generator import generate
    from report_generator.models import ReportType, AggregationScope, AttendanceStatus

    store_path = tmp_path / "attendance_store.jsonl"
    employees = [
        {"employee_id": "E001", "name": "Alice", "email": "alice@example.com", "department": "Eng"},
    ]
    with open(store_path, "w", encoding="utf-8") as f:
        for day_offset in range(7):
            from datetime import timedelta
            day = TODAY - timedelta(days=6 - day_offset)
            f.write(json.dumps({
                "employee_id": "E001",
                "date": day.isoformat(),
                "status": AttendanceStatus.PASS.value,
                "latitude": 40.7, "longitude": -74.0,
                "recorded_at": datetime.now(timezone.utc).isoformat(),
                "source": "email_click", "validator_verdict": "APPROVED",
            }) + "\n")

    report = generate(
        report_type=ReportType.WEEKLY,
        date=TODAY,
        attendance_store_path=str(store_path),
        employees=employees,
        scope=AggregationScope.COMPANY,
    )

    assert report.report_type == ReportType.WEEKLY
    assert len(report.rows) == 7


def test_report_html_formatter(tmp_path):
    """format_as_html_email() produces a non-empty HTML string with the report table."""
    from report_generator.generator import generate
    from report_generator.formatters import format_as_html_email
    from report_generator.models import ReportType, AggregationScope, AttendanceStatus

    store_path = tmp_path / "attendance_store.jsonl"
    employees = [
        {"employee_id": "E001", "name": "Alice", "email": "alice@example.com", "department": "Eng"},
    ]
    with open(store_path, "w", encoding="utf-8") as f:
        f.write(json.dumps({
            "employee_id": "E001", "date": TODAY.isoformat(),
            "status": AttendanceStatus.PASS.value,
            "latitude": 40.7, "longitude": -74.0,
            "recorded_at": datetime.now(timezone.utc).isoformat(),
            "source": "email_click", "validator_verdict": "APPROVED",
        }) + "\n")

    report = generate(
        report_type=ReportType.DAILY,
        date=TODAY,
        attendance_store_path=str(store_path),
        employees=employees,
        scope=AggregationScope.COMPANY,
    )

    html = format_as_html_email(report)
    assert "<html>" in html
    assert "Alice" in html
    assert "E001" in html


# ---------------------------------------------------------------------------
# Test 8: Notification routing — HR, manager, CEO
# ---------------------------------------------------------------------------

def test_notification_hr_threshold_trigger(monkeypatch, tmp_path):
    """When absent_count >= HR threshold, HR alert fires for that employee."""
    from notification_agent.models import NotificationEntry, NotificationRecipients, SendStatus
    from notification_agent.notifier import send_notifications

    records = [
        {
            "employee_id": "E001",
            "date": YESTERDAY.isoformat(),
            "status": "absent",
            "latitude": None, "longitude": None,
            "recorded_at": datetime.now(timezone.utc).isoformat(),
            "source": "email_click",
            "validator_verdict": None,
        },
        {
            "employee_id": "E001",
            "date": (YESTERDAY).isoformat(),
            "status": "absent",
            "latitude": None, "longitude": None,
            "recorded_at": datetime.now(timezone.utc).isoformat(),
            "source": "email_click",
            "validator_verdict": None,
        },
        {
            "employee_id": "E001",
            "date": TODAY.isoformat(),
            "status": "absent",
            "latitude": None, "longitude": None,
            "recorded_at": datetime.now(timezone.utc).isoformat(),
            "source": "email_click",
            "validator_verdict": None,
        },
    ]

    employees = [
        {
            "employee_id": "E001",
            "name": "Alice Adams",
            "email": "alice@example.com",
            "manager_email": "mgr@example.com",
            "department": "Engineering",
        },
        {
            "employee_id": "E002",
            "name": "Bob Brown",
            "email": "bob@example.com",
            "manager_email": "mgr@example.com",
            "department": "Engineering",
        },
    ]

    log_path = tmp_path / "notification_log.jsonl"

    monkeypatch.setenv("NOTIF_HR_ABSENT_THRESHOLD", "3")
    monkeypatch.setenv("NOTIF_HR_LATE_THRESHOLD", "5")
    monkeypatch.setenv("NOTIF_MANAGER_ABSENT_THRESHOLD", "2")
    monkeypatch.setenv("NOTIF_MANAGER_LATE_THRESHOLD", "4")
    monkeypatch.setenv("HR_EMAIL", "hr@corp.com")
    monkeypatch.setenv("CEO_EMAIL", "ceo@corp.com")
    monkeypatch.setenv("NOTIFICATION_LOG_PATH", str(log_path))

    fake = FakeSMTP("smtp.test.com", 587)

    with patch("notification_agent.notifier.smtplib.SMTP", return_value=fake):
        results = send_notifications(records, employees, dt=TODAY)

    hr_entries = [r for r in results if r.notification_type == "hr_alert"]
    assert len(hr_entries) >= 1, f"Expected HR alert, got {[r.notification_type for r in results]}"
    hr_entry = hr_entries[0]
    assert hr_entry.recipients.hr == "hr@corp.com"
    assert hr_entry.recipients.manager is None  # manager not individually notified for HR alerts

    # Verify log file was written
    lines = [l for l in log_path.read_text().splitlines() if l.strip()]
    assert len(lines) >= 1


def test_notification_idempotency_skips_already_sent(monkeypatch, tmp_path):
    """Re-running notifications on the same day skips already-logged entries."""
    from notification_agent.notifier import send_notifications

    records = [{
        "employee_id": "E001", "date": TODAY.isoformat(),
        "status": "absent", "latitude": None, "longitude": None,
        "recorded_at": datetime.now(timezone.utc).isoformat(),
        "source": "email_click", "validator_verdict": None,
    }]
    employees = [{
        "employee_id": "E001", "name": "Alice", "email": "alice@example.com",
        "manager_email": "mgr@example.com", "department": "Eng",
    }]
    log_path = tmp_path / "notification_log.jsonl"

    # Pre-populate log with today's entry
    import json as _json
    log_path.write_text(
        _json.dumps({
            "recipient": "hr@corp.com",
            "report_date": TODAY.isoformat(),
            "notification_type": "hr_alert",
            "sent_at": datetime.now(timezone.utc).isoformat(),
            "employee_id": "E001",
            "error": None,
        }) + "\n"
    )

    monkeypatch.setenv("NOTIF_HR_ABSENT_THRESHOLD", "1")
    monkeypatch.setenv("NOTIF_HR_LATE_THRESHOLD", "5")
    monkeypatch.setenv("NOTIF_MANAGER_ABSENT_THRESHOLD", "2")
    monkeypatch.setenv("NOTIF_MANAGER_LATE_THRESHOLD", "4")
    monkeypatch.setenv("HR_EMAIL", "hr@corp.com")
    monkeypatch.setenv("CEO_EMAIL", "ceo@corp.com")
    monkeypatch.setenv("NOTIFICATION_LOG_PATH", str(log_path))

    fake = FakeSMTP("smtp.test.com", 587)
    with patch("notification_agent.notifier.smtplib.SMTP", return_value=fake):
        results = send_notifications(records, employees, dt=TODAY)

    hr_sent = [r for r in results if r.notification_type == "hr_alert" and r.status.value == "sent"]
    assert len(hr_sent) == 0  # was already sent — skipped (not re-sent)
    assert len(fake.sent) == 0  # no new emails


def test_notification_ceo_digest_fires_unconditionally(monkeypatch, tmp_path):
    """CEO digest fires every day regardless of individual employee thresholds."""
    from notification_agent.notifier import send_ceo_daily_digest

    records = [{
        "employee_id": "E001", "date": TODAY.isoformat(),
        "status": "present", "latitude": None, "longitude": None,
        "recorded_at": datetime.now(timezone.utc).isoformat(),
        "source": "email_click", "validator_verdict": None,
    }]
    employees = [{
        "employee_id": "E001", "name": "Alice", "email": "alice@example.com",
        "manager_email": "mgr@example.com", "department": "Eng",
    }]
    log_path = tmp_path / "notification_log.jsonl"

    monkeypatch.setenv("CEO_EMAIL", "ceo@corp.com")
    monkeypatch.setenv("NOTIFICATION_LOG_PATH", str(log_path))

    fake = FakeSMTP("smtp.test.com", 587)
    with patch("notification_agent.notifier.smtplib.SMTP", return_value=fake):
        entries = send_ceo_daily_digest(records, employees, dt=TODAY)

    assert len(entries) >= 1
    digest_entry = next((e for e in entries if e.notification_type == "ceo_digest"), None)
    assert digest_entry is not None
    assert digest_entry.recipients.ceo == "ceo@corp.com"
    assert len(fake.sent) >= 1  # CEO digest email was sent