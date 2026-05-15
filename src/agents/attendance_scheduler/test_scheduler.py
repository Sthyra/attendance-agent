"""Tests for AttendanceScheduler."""
from __future__ import annotations

import json
import os
import tempfile
from datetime import date
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from attendance_scheduler.scheduler import (
    run_daily_attendance_cycle,
    trigger_now,
    _marker_path,
    _load_marker,
    _save_marker,
)
from attendance_email_sender.sender import SendStatus


# ---------------------------------------------------------------------------
# Test fixtures
# ---------------------------------------------------------------------------

FAKE_EMPLOYEES = [
    {"employee_id": "E001", "name": "Alice",  "email": "alice@example.com"},
    {"employee_id": "E002", "name": "Bob",    "email": "bob@example.com"},
]


def fake_send_result(status: str):
    """Return a mock SendLogEntry with the given SendStatus enum value."""
    entry = MagicMock()
    entry.status = getattr(SendStatus, status.upper())
    return entry


# ---------------------------------------------------------------------------
# Marker helpers
# ---------------------------------------------------------------------------

def test_load_marker_returns_none_when_missing(tmp_path: Path):
    missing = tmp_path / "does_not_exist.json"
    result = _load_marker(missing)
    assert result is None


def test_save_and_load_marker_roundtrip(tmp_path: Path):
    marker = tmp_path / "run_marker.json"
    today = date.today()
    _save_marker(marker, today)
    assert _load_marker(marker) == today.isoformat()


# ---------------------------------------------------------------------------
# run_daily_attendance_cycle — mocked integration
# ---------------------------------------------------------------------------

@pytest.fixture(autouse=True)
def minimal_env(tmp_path: Path):
    """Set up minimal env vars for the scheduler and clean up after."""
    marker = tmp_path / "run_marker.json"
    log_file = tmp_path / "send_log.jsonl"
    xlsx = tmp_path / "roster.xlsx"
    xlsx.touch()

    env = {
        "TIMEZONE":                    "UTC",
        "SCHEDULER_TRIGGER_TIME":      "07:00",
        "ATTENDANCE_BASE_URL":         "https://attend.example.com",
        "JWT_SECRET":                  "test-secret",
        "SMTP_HOST":                   "smtp.example.com",
        "SMTP_PORT":                   "587",
        "SMTP_USER":                   "user",
        "SMTP_PASS":                   "pass",
        "SMTP_FROM":                   "noreply@example.com",
        "ATTENDANCE_SEND_LOG_PATH":    str(log_file),
        "EMPLOYEE_ROSTER_XLSX_PATH":   str(xlsx),
        "ATTENDANCE_SCHEDULER_MARKER_PATH": str(marker),
    }
    for k, v in env.items():
        os.environ[k] = v
    yield marker
    for k in env:
        os.environ.pop(k, None)


class TestDailyCycleHappyPath:
    def test_full_chain_is_called(self, minimal_env):
        """ingest_employees and send_daily_attendance_emails are both invoked."""
        with patch("attendance_scheduler.scheduler.ingest_employees", return_value=FAKE_EMPLOYEES) as mock_ingest, \
             patch("attendance_scheduler.scheduler.send_daily_attendance_emails",
                   return_value=[
                       fake_send_result("sent"),
                       fake_send_result("sent"),
                   ]) as mock_send:

            result = run_daily_attendance_cycle()

        mock_ingest.assert_called_once()
        mock_send.assert_called_once()
        assert result["emails_sent"] == 2
        assert result["employees_count"] == 2
        assert result["skipped"] is False

    def test_empty_roster_raises(self, minimal_env):
        """An empty roster from the ingester causes the cycle to raise."""
        with patch("attendance_scheduler.scheduler.ingest_employees", return_value=[]), \
             pytest.raises(RuntimeError, match="empty roster"):
            run_daily_attendance_cycle()


class TestIdempotency:
    def test_already_run_today_skips_chain(self, minimal_env):
        """If today's run-date marker exists, ingest and send are never called."""
        # Write today's marker
        _save_marker(minimal_env, date.today())

        with patch("attendance_scheduler.scheduler.ingest_employees") as mock_ingest, \
             patch("attendance_scheduler.scheduler.send_daily_attendance_emails") as mock_send:

            result = run_daily_attendance_cycle()

        mock_ingest.assert_not_called()
        mock_send.assert_not_called()
        assert result["skipped"] is True

    def test_yesterday_marker_runs_today(self, minimal_env):
        """A marker from yesterday does not block today's run."""
        from datetime import timedelta
        yesterday = date.today() - timedelta(days=1)
        _save_marker(minimal_env, yesterday)

        with patch("attendance_scheduler.scheduler.ingest_employees", return_value=FAKE_EMPLOYEES), \
             patch("attendance_scheduler.scheduler.send_daily_attendance_emails",
                   return_value=[fake_send_result("sent")]):

            result = run_daily_attendance_cycle()

        assert result["skipped"] is False


class TestEmailResultCounting:
    def test_counts_sent_failed_skipped(self, minimal_env):
        with patch("attendance_scheduler.scheduler.ingest_employees", return_value=FAKE_EMPLOYEES), \
             patch("attendance_scheduler.scheduler.send_daily_attendance_emails",
                   return_value=[
                       fake_send_result("sent"),
                       fake_send_result("failed"),
                       fake_send_result("skipped"),
                   ]):

            result = run_daily_attendance_cycle()

        assert result["emails_sent"] == 1
        assert result["emails_failed"] == 1
        assert result["emails_skipped"] == 1


class TestTriggerNow:
    def test_trigger_now_calls_cycle(self):
        with patch("attendance_scheduler.scheduler.run_daily_attendance_cycle",
                   return_value={"ok": True}) as mock:
            result = trigger_now()
        mock.assert_called_once_with(dt=None)
        assert result == {"ok": True}

    def test_trigger_now_forwards_dt(self):
        fixed_date = date(2026, 3, 15)
        with patch("attendance_scheduler.scheduler.run_daily_attendance_cycle",
                   return_value={"ok": True}) as mock:
            trigger_now(dt=fixed_date)
        mock.assert_called_once_with(dt=fixed_date)
