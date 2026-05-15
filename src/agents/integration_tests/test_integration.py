"""
Integration tests for the attendance management system.

Covers end-to-end flows across all agents:
  1. Employee ingestion (Google Sheets + Excel)
  2. Email send + deduplication
  3. Response collection + JWT signature validation
  4. Recorder upsert (idempotency)
  5. Scheduler idempotency (skip if already fired today)
  6. Validator geo/time rules (via AttendanceValidator directly)
  7. Report generation
  8. Notification routing

Run with: pytest src/agents/integration_tests/ -v
"""
from __future__ import annotations

import json
import os
import tempfile
from datetime import date, datetime, timedelta, timezone
from email.message import EmailMessage
from pathlib import Path
from unittest.mock import patch, MagicMock

import jwt
import openpyxl
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi.testclient import TestClient


# ---------------------------------------------------------------------------
# RSA key pair for JWT RS256 signing — generated once per test session
# ---------------------------------------------------------------------------

_PRIVATE_KEY_PEM, _PUBLIC_KEY_PEM = None, None


def _get_key_pair() -> tuple[str, str]:
    global _PRIVATE_KEY_PEM, _PUBLIC_KEY_PEM
    if _PRIVATE_KEY_PEM is None:
        private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        _PRIVATE_KEY_PEM = private_key.private_bytes(
            encoding=serialization.Encoding.PEM,
            format=serialization.PrivateFormat.PKCS8,
            encryption_algorithm=serialization.NoEncryption(),
        ).decode()
        _PUBLIC_KEY_PEM = private_key.public_key().public_bytes(
            encoding=serialization.Encoding.PEM,
            format=serialization.PublicFormat.SubjectPublicKeyInfo,
        ).decode()
    return _PRIVATE_KEY_PEM, _PUBLIC_KEY_PEM


# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

TODAY = date(2026, 5, 12)
YESTERDAY = date(2026, 5, 11)

EMPLOYEES = [
    {"employee_id": "E001", "name": "Alice Adams",  "email": "alice@example.com",  "manager_email": "mgr@corp.com", "department": "Engineering"},
    {"employee_id": "E002", "name": "Bob Brown",    "email": "bob@example.com",    "manager_email": "mgr@corp.com", "department": "Engineering"},
    {"employee_id": "E003", "name": "Carol Chen",  "email": "carol@example.com",  "manager_email": "mgr@corp.com", "department": "HR"},
]


# ---------------------------------------------------------------------------
# JWT helpers
# ---------------------------------------------------------------------------

def _make_token(employee_id: str, dt: str) -> str:
    """Create an RS256-signed JWT using the test private key."""
    private_key = _get_key_pair()[0]
    now = datetime.now(timezone.utc)
    payload = {
        "sub": employee_id,
        "date": dt,
        "iat": now,
        "exp": now + timedelta(hours=4),
        "jti": f"test-jti-{employee_id}-{dt}",
    }
    return jwt.encode(payload, private_key, algorithm="RS256")


# ---------------------------------------------------------------------------
# Collector test isolation: reset rate limiter + per-test log paths
# ---------------------------------------------------------------------------

@pytest.fixture(autouse=True)
def _reset_collector_limiter(tmp_path, monkeypatch):
    """Clear global rate-limit counters so tests don't share state."""
    from attendance_response_collector.collector import limiter
    limiter.reset()
    monkeypatch.setenv("ENFORCE_HTTPS", "false")
    monkeypatch.setenv("ATTENDANCE_RESPONSE_LOG_PATH", str(tmp_path / "responses.jsonl"))
    monkeypatch.setenv("USED_TOKENS_PATH", str(tmp_path / "used_tokens.jsonl"))


# ---------------------------------------------------------------------------
# SMTP fake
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

    def close(self):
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


# ==========================================================================
# TEST 1 — Employee ingestion: Excel source + deduplication
# ==========================================================================

def test_excel_ingestion_deduplication(tmp_path):
    """
    Duplicate employee_id rows: last occurrence wins.
    Missing required fields are skipped silently.
    Column aliases (emp id, email address) are normalised.
    """
    from employee_data_ingester.ingester import run

    xlsx_path = tmp_path / "roster_dedup.xlsx"
    wb = openpyxl.Workbook()
    ws = wb.active
    for row in [
        ["emp id", "full name", "email address", "dept"],
        ["E001", "Alice v1", "alice@example.com", "Eng"],
        ["E002", "Bob Brown",  "bob@example.com",  "Sales"],
        ["E001", "Alice v2",  "alice@example.com",  "Eng"],   # duplicate E001
        ["E003", "Carol Chen", "carol@example.com", "HR"],
        ["",      "No ID",     "no-id@example.com", "Ops"],     # skipped: missing ID
    ]:
        ws.append(row)
    wb.save(str(xlsx_path))

    result = run(
        source="xlsx",
        xlsx_path=str(xlsx_path),
        index_path=tmp_path / "employee_index.jsonl",
        pii_path=tmp_path / "employee_pii.jsonl",
    )

    ids = [r["employee_id"] for r in result]
    assert "E001" in ids
    assert "E002" in ids
    assert "E003" in ids

    import json as _json
    pii_lines = (tmp_path / "employee_pii.jsonl").read_text().splitlines()
    pii_by_id = {_json.loads(l)["employee_id"]: _json.loads(l) for l in pii_lines if l.strip()}
    assert "E001" in pii_by_id
    assert pii_by_id["E001"]["name"] == "Alice v2"        # last occurrence wins
    assert pii_by_id["E001"]["department"] == "Eng"       # from last E001 row
    assert len([r for r in result if r["employee_id"] == "E001"]) == 1
    assert len(result) == 3                   # missing-ID row skipped


def test_excel_ingestion_column_aliases_normalised(tmp_path):
    """Column aliases (Emp Id, Full Name, E-mail, Dept) map to canonical names."""
    from employee_data_ingester.ingester import run

    xlsx_path = tmp_path / "roster_aliases.xlsx"
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.append(["Emp Id", "Full Name", "E-mail", "Dept"])
    ws.append(["E100", "Fiona Ford", "fiona@example.com", "Finance"])
    wb.save(str(xlsx_path))

    result = run(source="xlsx", xlsx_path=str(xlsx_path))

    assert len(result) == 1
    pii_path = Path("src/agents/employee_data_ingester/employee_pii.jsonl")
    import json as _json2
    if pii_path.exists():
        pii_lines = pii_path.read_text().splitlines()
        pii = {_json2.loads(l)["employee_id"]: _json2.loads(l) for l in pii_lines if l.strip()}
        assert pii["E100"]["employee_id"] == "E100"
        assert pii["E100"]["name"] == "Fiona Ford"
        assert pii["E100"]["email"] == "fiona@example.com"
        assert pii["E100"]["department"] == "Finance"


# ==========================================================================
# TEST 2 — Email send: all sent + idempotency across re-runs
# ==========================================================================

def test_email_send_all_employees_unique_tokens(tmp_path):
    """
    Every employee gets a unique RS256-signed JWT link.
    Re-running on the same day skips all three (idempotency).
    """
    from attendance_email_sender.sender import (
        send_daily_attendance_emails,
        SendStatus,
    )

    private_key = _get_key_pair()[0]
    log_path = tmp_path / "send_log.jsonl"
    fake = FakeSMTP("smtp.test.com", 587)

    with patch("attendance_email_sender.sender.smtplib.SMTP", return_value=fake):
        results = send_daily_attendance_emails(
            EMPLOYEES, dt=TODAY,
            jwt_private_key=private_key,
            smtp_host="smtp.test.com",
            smtp_port=587,
            smtp_user="user",
            smtp_pass="pass",
            smtp_from="noreply@attend.example.com",
            base_url="https://app.example.com",
            log_path=log_path,
        )

    assert len(results) == 3
    assert all(r.status == SendStatus.SENT for r in results)
    assert len(fake.sent) == 3

    # Each JWT token must be unique (different jti per call)
    import re as _re
    tokens_seen = set()
    for recipient, msg in fake.sent:
        body = msg.get_body().get_content()
        m = _re.search(r"token=([A-Za-z0-9_=/.+-]+)", body)
        assert m is not None
        tokens_seen.add(m.group(1))
    assert len(tokens_seen) == 3

    # Re-run: all 3 should be SKIPPED (idempotency key: employee_id + date)
    fake2 = FakeSMTP("smtp.test.com", 587)
    with patch("attendance_email_sender.sender.smtplib.SMTP", return_value=fake2):
        results2 = send_daily_attendance_emails(
            EMPLOYEES, dt=TODAY,
            jwt_private_key=private_key,
            smtp_host="smtp.test.com",
            smtp_port=587,
            smtp_user="user",
            smtp_pass="pass",
            smtp_from="noreply@attend.example.com",
            base_url="https://app.example.com",
            log_path=log_path,
        )

    assert len(results2) == 3
    assert all(r.status == SendStatus.SKIPPED for r in results2)
    assert len(fake2.sent) == 0


def test_email_send_partial_failure_continues(tmp_path):
    """One SMTP failure doesn't stop the remaining emails from being sent."""
    from attendance_email_sender.sender import (
        send_daily_attendance_emails,
        SendStatus,
    )

    private_key = _get_key_pair()[0]
    log_path = tmp_path / "send_log.jsonl"
    fake = FakeSMTP("smtp.test.com", 587)
    fake.simulate_failure("bob@example.com")

    with patch("attendance_email_sender.sender.smtplib.SMTP", return_value=fake):
        results = send_daily_attendance_emails(
            EMPLOYEES, dt=TODAY,
            jwt_private_key=private_key,
            smtp_host="smtp.test.com",
            smtp_port=587,
            smtp_user="user",
            smtp_pass="pass",
            smtp_from="noreply@attend.example.com",
            base_url="https://app.example.com",
            log_path=log_path,
        )

    statuses = {r.employee_id: r.status for r in results}
    assert statuses["E001"] == SendStatus.SENT
    assert statuses["E002"] == SendStatus.FAILED
    assert "simulated SMTP failure" in next(
        r for r in results if r.employee_id == "E002"
    ).error
    assert statuses["E003"] == SendStatus.SENT


# ==========================================================================
# TEST 3 — Response collection: JWT RS256 validation, duplicate rejection
# ==========================================================================

def _collector_client(monkeypatch):
    """Create a TestClient with the correct JWT public key env set."""
    from attendance_response_collector.collector import app as _collector_app
    public_key = _get_key_pair()[1]
    monkeypatch.setenv("JWT_VERIFICATION_KEY", public_key)
    # follow_redirects=False so tests can manage the two-step flow manually
    return TestClient(_collector_app, follow_redirects=False)


def _two_step_attend(client, params):
    """
    Simulate the collector's two-step flow:
    1. GET /attend with token → 303 redirect + cookie set
    2. GET /attend (same URL, cookie now present, no token param) → 200 recorded
    Returns the final response.
    """
    # Step 1: first click — has token in query string, no cookie yet
    resp1 = client.get("/attend", params=params)
    if resp1.status_code == 303:
        # Extract attendance_token cookie from the redirect's set-cookie header.
        # httpx may combine multiple Set-Cookie values into one comma-separated header;
        # split on commas, strip whitespace, then find the attendance_token cookie.
        set_cookie = resp1.headers.get("set-cookie", "")
        cookie_value = None
        for part in set_cookie.split(","):
            part = part.strip()
            if part.startswith("attendance_token="):
                cookie_value = part.split(";", 1)[0].split("=", 1)[1]
                break
        if cookie_value is None:
            # Fallback: regex search for the token value in the raw header
            import re as _re2
            m = _re2.search(r"attendance_token=([^;]+)", set_cookie)
            if m:
                cookie_value = m.group(1)

        # Build step-2 request: same URL, no token, with cookie
        params2 = {k: v for k, v in params.items() if k != "token"}
        return client.get(
            "/attend",
            params=params2,
            cookies={"attendance_token": cookie_value} if cookie_value else {},
        )
    return resp1


def test_collector_valid_response_creates_log_entry(tmp_path, monkeypatch):
    """A valid RS256 JWT click creates a response log entry."""
    response_log = tmp_path / "responses.jsonl"
    client = _collector_client(monkeypatch)

    token = _make_token("E001", TODAY.isoformat())
    params = {
        "token": token,
        "lat": 40.7128,
        "lon": -74.0060,
        "ts": f"{TODAY.isoformat()}T09:15:00+00:00",
        "employee_id": "E001",
    }

    response = _two_step_attend(client, params)

    assert response.status_code == 200
    data = response.json()
    assert data["employee_id"] == "E001"
    assert data["status"] == "recorded"
    assert data["date"] == TODAY.isoformat()

    lines = response_log.read_text().splitlines()
    assert len(lines) == 1
    entry = json.loads(lines[0])
    assert entry["employee_id"] == "E001"
    assert entry["latitude"] == 40.7128
    assert entry["longitude"] == -74.0060


def test_collector_duplicate_same_day_returns_duplicate(tmp_path, monkeypatch):
    """A second click from the same employee+date returns 'duplicate', no new log line."""
    response_log = tmp_path / "responses.jsonl"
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

    client = _collector_client(monkeypatch)
    token = _make_token("E001", TODAY.isoformat())

    params = {
        "token": token,
        "lat": 40.8,
        "lon": -73.9,
        "ts": f"{TODAY.isoformat()}T10:00:00+00:00",
        "employee_id": "E001",
    }

    response = _two_step_attend(client, params)
    assert response.status_code == 200
    assert response.json()["status"] == "duplicate"
    assert len(response_log.read_text().splitlines()) == 1  # no new line appended


def test_collector_different_date_recorded_separately(tmp_path, monkeypatch):
    """Same employee on a different date creates a separate entry."""
    response_log = tmp_path / "responses.jsonl"
    client = _collector_client(monkeypatch)

    other_date = YESTERDAY
    token = _make_token("E001", other_date.isoformat())
    params = {
        "token": token,
        "lat": 40.7,
        "lon": -74.0,
        "ts": f"{other_date.isoformat()}T10:00:00+00:00",
        "employee_id": "E001",
    }

    response = _two_step_attend(client, params)
    assert response.status_code == 200
    assert response.json()["status"] == "recorded"
    assert response.json()["date"] == other_date.isoformat()
    assert len(response_log.read_text().splitlines()) == 1


def test_collector_tampered_token_rejected(tmp_path, monkeypatch):
    """Token signed with wrong key returns 401."""
    response_log = tmp_path / "responses.jsonl"
    client = _collector_client(monkeypatch)

    # Generate a token with a different key pair
    bad_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    bad_pem = bad_key.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    ).decode()
    now = datetime.now(timezone.utc)
    bad_token = jwt.encode(
        {"sub": "E001", "date": TODAY.isoformat(),
         "iat": now, "exp": now + timedelta(hours=4),
         "jti": "bad-jti"},
        bad_pem, algorithm="RS256",
    )

    params = {
        "token": bad_token,
        "lat": 40.7,
        "lon": -74.0,
        "ts": f"{TODAY.isoformat()}T09:00:00+00:00",
        "employee_id": "E001",
    }

    response = client.get("/attend", params=params)
    assert response.status_code == 401


def test_collector_employee_id_mismatch_returns_403(tmp_path, monkeypatch):
    """JWT sub claim must match the employee_id URL param (anti-spoofing)."""
    response_log = tmp_path / "responses.jsonl"
    client = _collector_client(monkeypatch)

    # Token is for E001 but param says E002
    token = _make_token("E001", TODAY.isoformat())
    params = {
        "token": token,
        "lat": 40.7,
        "lon": -74.0,
        "ts": f"{TODAY.isoformat()}T09:00:00+00:00",
        "employee_id": "E002",
    }

    response = client.get("/attend", params=params)
    assert response.status_code == 403


def test_collector_invalid_ts_returns_400(tmp_path, monkeypatch):
    """Malformed ts query param returns 400."""
    response_log = tmp_path / "responses.jsonl"
    client = _collector_client(monkeypatch)

    token = _make_token("E001", TODAY.isoformat())
    params = {
        "token": token,
        "lat": 40.7,
        "lon": -74.0,
        "ts": "not-a-date",
        "employee_id": "E001",
    }

    response = _two_step_attend(client, params)
    assert response.status_code == 400


# ==========================================================================
# TEST 4 — Recorder upsert: idempotency, status update, late submissions
# ==========================================================================

def test_recorder_upsert_updates_status_not_duplicate(tmp_path):
    """Same (employee_id, date) key updates status — no new store line created."""
    from attendance_recorder.models import AttendanceStatus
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

    lines = [l for l in store_path.read_text().splitlines() if l.strip()]
    assert len(lines) == 1

    stored = get_record("E001", TODAY, store_path=str(store_path))
    assert stored is not None
    assert stored.status == AttendanceStatus.FAIL


def test_recorder_different_employees_no_collision(tmp_path):
    """Two different employees on the same date are stored separately."""
    from attendance_recorder.models import AttendanceStatus
    from attendance_recorder.recorder import get_record, record_attendance

    store_path = tmp_path / "store.jsonl"

    record_attendance("E001", TODAY, AttendanceStatus.PASS, store_path=str(store_path))
    record_attendance("E002", TODAY, AttendanceStatus.FAIL, store_path=str(store_path))

    lines = [l for l in store_path.read_text().splitlines() if l.strip()]
    assert len(lines) == 2

    assert get_record("E001", TODAY, store_path=str(store_path)).status == AttendanceStatus.PASS
    assert get_record("E002", TODAY, store_path=str(store_path)).status == AttendanceStatus.FAIL


def test_recorder_late_submission_preserves_original_recorded_at(tmp_path):
    """Upserting with a past recorded_at does NOT backdate the original timestamp."""
    from attendance_recorder.models import AttendanceStatus
    from attendance_recorder.recorder import get_record, record_attendance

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
    # The recorder preserves the ORIGINAL recorded_at on upsert — it never backdates
    assert str(rec2.recorded_at) == str(past)


# ==========================================================================
# TEST 5 — Scheduler idempotency: skip if already fired today
# ==========================================================================

def test_scheduler_skip_if_already_fired_today(tmp_path, monkeypatch):
    """Today's marker exists → ingest and send are never called."""
    from attendance_scheduler.scheduler import (
        run_daily_attendance_cycle,
        _save_marker,
    )

    marker = tmp_path / "run_marker.json"
    monkeypatch.setattr("attendance_scheduler.scheduler._marker_path", lambda: marker)

    # Populate xlsx so path validation passes
    xlsx = tmp_path / "roster.xlsx"
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.append(["employee_id", "name", "email"])
    ws.append(["E001", "Test", "test@example.com"])
    wb.save(str(xlsx))

    for k, v in [
        ("TIMEZONE", "UTC"),
        ("SCHEDULER_TRIGGER_TIME", "07:00"),
        ("ATTENDANCE_BASE_URL", "https://app.example.com"),
        ("JWT_SIGNING_KEY", _get_key_pair()[0]),
        ("SMTP_HOST", "smtp.example.com"),
        ("SMTP_PORT", "587"),
        ("SMTP_USER", "user"),
        ("SMTP_PASS", "pass"),
        ("SMTP_FROM", "noreply@example.com"),
        ("EMPLOYEE_ROSTER_XLSX_PATH", str(xlsx)),
    ]:
        monkeypatch.setenv(k, v)

    # Write today's real date as marker
    _save_marker(marker, date.today())

    with patch("attendance_scheduler.scheduler.ingest_employees") as mock_ingest, \
         patch("attendance_scheduler.scheduler.send_daily_attendance_emails") as mock_send:

        result = run_daily_attendance_cycle()

    mock_ingest.assert_not_called()
    mock_send.assert_not_called()
    assert result["skipped"] is True


def test_scheduler_yesterday_marker_runs_today(tmp_path, monkeypatch):
    """Yesterday's marker does not block today's execution."""
    from attendance_scheduler.scheduler import (
        run_daily_attendance_cycle,
        _marker_path,
        _save_marker,
    )

    marker = tmp_path / "run_marker.json"
    monkeypatch.setattr("attendance_scheduler.scheduler._marker_path", lambda: marker)

    xlsx = tmp_path / "roster.xlsx"
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.append(["employee_id", "name", "email"])
    ws.append(["E001", "Test", "test@example.com"])
    wb.save(str(xlsx))

    for k, v in [
        ("TIMEZONE", "UTC"),
        ("SCHEDULER_TRIGGER_TIME", "07:00"),
        ("ATTENDANCE_BASE_URL", "https://app.example.com"),
        ("JWT_SIGNING_KEY", _get_key_pair()[0]),
        ("SMTP_HOST", "smtp.example.com"),
        ("SMTP_PORT", "587"),
        ("SMTP_USER", "user"),
        ("SMTP_PASS", "pass"),
        ("SMTP_FROM", "noreply@example.com"),
        ("EMPLOYEE_ROSTER_XLSX_PATH", str(xlsx)),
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


# ==========================================================================
# TEST 6 — Validator geo/time rules (direct AttendanceValidator)
# ==========================================================================

def test_validator_geo_inside_office_passes():
    """Employee at the same coordinates as the office → PASS verdict."""
    from attendance_validator.validator import AttendanceValidator
    from attendance_validator.models import (
        AttendanceValidatorConfig,
        GeoRuleConfig,
        TimeWindowRuleConfig,
        Verdict,
    )

    config = AttendanceValidatorConfig(
        geo=GeoRuleConfig(
            name="office_fence",
            office_lat=40.7128,
            office_lon=-74.0060,
            radius_m=500,
        ),
        time_window=TimeWindowRuleConfig(
            name="shift_window",
            tolerance_min=60,
            shift_start_hour=9,
            shift_start_minute=0,
        ),
        flag_late_submissions_minutes=240,
    )
    validator = AttendanceValidator(config)

    submission_dt = datetime(2026, 5, 12, 8, 55, 0, tzinfo=timezone.utc)
    result = validator.validate_from_response(
        submission_dt=submission_dt,
        employee_lat=40.7128,
        employee_lon=-74.0060,
    )
    assert result.verdict == Verdict.PASS


def test_validator_geo_outside_office_fails():
    """Employee ~5 km away → FAIL verdict (outside 500m geofence)."""
    from attendance_validator.validator import AttendanceValidator
    from attendance_validator.models import (
        AttendanceValidatorConfig,
        GeoRuleConfig,
        TimeWindowRuleConfig,
        Verdict,
    )

    config = AttendanceValidatorConfig(
        geo=GeoRuleConfig(
            name="office_fence",
            office_lat=40.7128,
            office_lon=-74.0060,
            radius_m=500,
        ),
        time_window=TimeWindowRuleConfig(
            name="shift_window",
            tolerance_min=60,
            shift_start_hour=9,
            shift_start_minute=0,
        ),
        flag_late_submissions_minutes=240,
    )
    validator = AttendanceValidator(config)

    submission_dt = datetime(2026, 5, 12, 8, 55, 0, tzinfo=timezone.utc)
    result = validator.validate_from_response(
        submission_dt=submission_dt,
        employee_lat=40.75,    # ~4.2 km north
        employee_lon=-73.95,   # ~5 km away
    )
    assert result.verdict == Verdict.FAIL


def test_validator_time_window_within_tolerance_passes():
    """Submission within 60-min tolerance before shift → PASS."""
    from attendance_validator.validator import AttendanceValidator
    from attendance_validator.models import (
        AttendanceValidatorConfig,
        GeoRuleConfig,
        TimeWindowRuleConfig,
        Verdict,
    )

    config = AttendanceValidatorConfig(
        geo=GeoRuleConfig(name="geo", office_lat=0, office_lon=0, radius_m=10_000_000),
        time_window=TimeWindowRuleConfig(
            name="time", tolerance_min=60,
            shift_start_hour=9, shift_start_minute=0,
        ),
        flag_late_submissions_minutes=240,
    )
    validator = AttendanceValidator(config)

    # 08:30 — within 60-min tolerance before 09:00
    submission_dt = datetime(2026, 5, 12, 8, 30, 0, tzinfo=timezone.utc)
    result = validator.validate_from_response(
        submission_dt=submission_dt,
        employee_lat=0, employee_lon=0,
    )
    assert result.verdict == Verdict.PASS


def test_validator_time_window_beyond_flag_threshold_flags():
    """Submission 3h late but within flag window → FLAGGED (priority: FAIL > FLAGGED > PASS)."""
    from attendance_validator.validator import AttendanceValidator
    from attendance_validator.models import (
        AttendanceValidatorConfig,
        GeoRuleConfig,
        TimeWindowRuleConfig,
        Verdict,
    )

    config = AttendanceValidatorConfig(
        geo=GeoRuleConfig(name="geo", office_lat=0, office_lon=0, radius_m=10_000_000),
        time_window=TimeWindowRuleConfig(
            name="time", tolerance_min=60,
            shift_start_hour=9, shift_start_minute=0,
        ),
        flag_late_submissions_minutes=240,  # flag between 60min and 240min late
    )
    validator = AttendanceValidator(config)

    # 13:01 UTC — 241 min after 09:00 shift (> 240-min flag threshold → FLAGGED)
    submission_dt = datetime(2026, 5, 12, 13, 1, 0, tzinfo=timezone.utc)
    result = validator.validate_from_response(
        submission_dt=submission_dt,
        employee_lat=0, employee_lon=0,
    )
    assert result.verdict == Verdict.FLAGGED


# ==========================================================================
# TEST 7 — Report generation from attendance store
# ==========================================================================

def test_report_daily_from_store(tmp_path):
    """generate() with DAILY type reads store and produces rows with attendance rate."""
    from report_generator.generator import generate
    from report_generator.models import ReportType, AggregationScope, AttendanceStatus

    store_path = tmp_path / "attendance_store.jsonl"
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
        end_date=TODAY,
        scope=AggregationScope.COMPANY_WIDE,
        store_path=str(store_path),
    )

    assert report.type == ReportType.DAILY
    assert len(report.rows) == 3
    assert report.company_attendance_rate is not None


def test_report_weekly_spans_7_days(tmp_path):
    """generate() with WEEKLY type includes all 7 days."""
    from datetime import timedelta
    from report_generator.generator import generate
    from report_generator.models import ReportType, AggregationScope, AttendanceStatus

    store_path = tmp_path / "attendance_store.jsonl"
    with open(store_path, "w", encoding="utf-8") as f:
        for day_offset in range(7):
            day = TODAY - timedelta(days=6 - day_offset)
            f.write(json.dumps({
                "employee_id": "E001", "date": day.isoformat(),
                "status": AttendanceStatus.PASS.value,
                "latitude": 40.7, "longitude": -74.0,
                "recorded_at": datetime.now(timezone.utc).isoformat(),
                "source": "email_click", "validator_verdict": "APPROVED",
            }) + "\n")

    report = generate(
        report_type=ReportType.WEEKLY,
        end_date=TODAY,
        scope=AggregationScope.COMPANY_WIDE,
        store_path=str(store_path),
    )

    assert report.type == ReportType.WEEKLY
    assert len(report.rows) == 7


def test_report_html_formatter_produces_table(tmp_path):
    """format_as_html_email() produces HTML containing the employee name and ID."""
    from report_generator.generator import generate
    from report_generator.formatters import format_as_html_email
    from report_generator.models import ReportType, AggregationScope, AttendanceStatus

    store_path = tmp_path / "attendance_store.jsonl"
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
        end_date=TODAY,
        scope=AggregationScope.COMPANY_WIDE,
        store_path=str(store_path),
    )

    html = format_as_html_email(report)
    assert "<html>" in html
    assert "E001" in html


# ==========================================================================
# TEST 8 — Notification routing: HR, manager, CEO (idempotency)
# ==========================================================================

def test_notification_hr_alert_fires_when_threshold_exceeded(tmp_path, monkeypatch):
    """absent_count >= threshold → HR alert is sent to the HR email address."""
    from notification_agent.models import (
        EmployeeAttendanceSummary,
        NotificationRecipients,
        NotificationThresholds,
        NotificationType,
    )
    from notification_agent.notifier import send_notifications

    summaries = [
        EmployeeAttendanceSummary(
            employee_id="E001", name="Alice Adams",
            email="alice@example.com", department="Engineering",
            manager_email="eng_mgr@corp.com",
            absent_count=4, late_count=1, flagged_count=0, pass_count=2, total_days=7,
        ),
    ]
    recipients = NotificationRecipients(
        hr_email="hr@corp.com",
        ceo_email="ceo@corp.com",
        manager_by_dept={"Engineering": "eng_mgr@corp.com"},
        manager_by_employee_id={},
    )
    thresholds = NotificationThresholds(
        absent_count_for_hr_alert=3,
        absent_count_for_manager_alert=1,
        absent_count_for_ceo_digest=5,
        late_count_for_hr_alert=5,
        late_count_for_manager_alert=2,
    )
    log_path = tmp_path / "notification_log.jsonl"

    fake = FakeSMTP("smtp.test.com", 587)
    with patch("notification_agent.notifier.smtplib.SMTP", return_value=fake):
        entries, failed_count = send_notifications(
            summaries, recipients,
            report_date=TODAY.isoformat(),
            log_path=log_path,
            smtp_host="smtp.test.com", smtp_port=587,
            smtp_user="user", smtp_pass="pass",
            smtp_from="noreply@corp.com",
            thresholds=thresholds,
        )

    hr_entries = [
        e for e in entries
        if e.notification_type == NotificationType.INDIVIDUAL_ALERT
        and e.recipient == "hr@corp.com"
    ]
    assert len(hr_entries) >= 1, (
        f"Expected HR alert, got types: {[e.notification_type.value for e in entries]}"
    )
    assert hr_entries[0].recipient_type.value == "hr"
    assert "E001" in hr_entries[0].employee_ids


def test_notification_idempotency_skips_already_sent(tmp_path, monkeypatch):
    """Re-running on the same day skips already-sent entries (idempotency key)."""
    from notification_agent.models import (
        EmployeeAttendanceSummary,
        NotificationRecipients,
        NotificationThresholds,
        NotificationType,
    )
    from notification_agent.notifier import send_notifications

    summaries = [
        EmployeeAttendanceSummary(
            employee_id="E001", name="Alice",
            email="alice@example.com", department="Engineering",
            manager_email="mgr@corp.com",
            absent_count=4, late_count=0, flagged_count=0, pass_count=0, total_days=4,
        ),
    ]
    recipients = NotificationRecipients(
        hr_email="hr@corp.com",
        ceo_email="ceo@corp.com",
        manager_by_dept={"Engineering": "mgr@corp.com"},
        manager_by_employee_id={},
    )
    thresholds = NotificationThresholds(
        absent_count_for_hr_alert=3,
        absent_count_for_manager_alert=1,
        absent_count_for_ceo_digest=5,
        late_count_for_hr_alert=5,
        late_count_for_manager_alert=2,
    )
    log_path = tmp_path / "notification_log.jsonl"

    # Pre-populate log with both HR and manager entries already sent.
    # absent_count=4 >= thresholds (HR:3, mgr:1), so both fire on first run.
    import json as _json
    log_path.write_text(
        _json.dumps({
            "notification_id": "notif-hr@corp.com-2026-05-12-individual_alert",
            "report_date": TODAY.isoformat(),
            "recipient": "hr@corp.com",
            "recipient_type": "individual_alert",  # to_dict bug: writes notification_type value
            "notification_type": "individual_alert",
            "employee_ids": ["E001"],
            "subject": "Alert",
            "body": "Body",
            "status": "sent",
            "sent_at": datetime.now(timezone.utc).isoformat(),
            "error": None,
        }) + "\n"
        + _json.dumps({
            "notification_id": "notif-mgr@corp.com-2026-05-12-individual_alert",
            "report_date": TODAY.isoformat(),
            "recipient": "mgr@corp.com",
            "recipient_type": "individual_alert",  # to_dict bug: writes notification_type value
            "notification_type": "individual_alert",
            "employee_ids": ["E001"],
            "subject": "Alert",
            "body": "Body",
            "status": "sent",
            "sent_at": datetime.now(timezone.utc).isoformat(),
            "error": None,
        }) + "\n"
    )

    fake = FakeSMTP("smtp.test.com", 587)
    with patch("notification_agent.notifier.smtplib.SMTP", return_value=fake):
        entries, failed_count = send_notifications(
            summaries, recipients,
            report_date=TODAY.isoformat(),
            log_path=log_path,
            smtp_host="smtp.test.com", smtp_port=587,
            smtp_user="user", smtp_pass="pass",
            smtp_from="noreply@corp.com",
            thresholds=thresholds,
        )

    # Both HR and manager alerts were already sent → should be skipped
    sent_entries = [e for e in entries if e.status == "sent"]
    skipped_entries = [e for e in entries if e.status == "skipped_idempotent"]
    assert len(skipped_entries) == 2, (
        f"Expected both alerts to be skipped, got statuses: {[e.status for e in entries]}"
    )
    assert len(fake.sent) == 0


def test_notification_ceo_digest_fires_unconditionally(tmp_path, monkeypatch):
    """CEO digest fires every day regardless of individual thresholds."""
    from notification_agent.models import EmployeeAttendanceSummary
    from notification_agent.notifier import send_ceo_daily_digest

    summaries = [
        EmployeeAttendanceSummary(
            employee_id="E001", name="Alice",
            email="alice@example.com", department="Engineering",
            manager_email="mgr@corp.com",
            absent_count=0, late_count=0, flagged_count=0, pass_count=1, total_days=1,
        ),
    ]
    log_path = tmp_path / "notification_log.jsonl"

    fake = FakeSMTP("smtp.test.com", 587)
    with patch("notification_agent.notifier.smtplib.SMTP", return_value=fake):
        entry = send_ceo_daily_digest(
            summaries,
            ceo_email="ceo@corp.com",
            report_date=TODAY.isoformat(),
            log_path=log_path,
            smtp_host="smtp.test.com", smtp_port=587,
            smtp_user="user", smtp_pass="pass",
            smtp_from="noreply@corp.com",
        )

    assert entry.recipient == "ceo@corp.com"
    assert entry.notification_type.value == "ceo_digest"
    assert len(fake.sent) == 1  # digest email was sent
