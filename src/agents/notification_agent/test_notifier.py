"""Tests for NotificationAgent — notifier.py and models.py."""
from __future__ import annotations

import json
import os
import tempfile
from datetime import date
from email.message import EmailMessage
from pathlib import Path
from unittest.mock import patch

import pytest

from notification_agent.models import (
    EmployeeAttendanceSummary,
    NotificationEntry,
    NotificationRecipient,
    NotificationRecipients,
    NotificationThresholds,
    NotificationType,
    already_notified,
    append_notification,
    attendance_summary_from_records,
    make_notification_id,
)
from notification_agent.notifier import (
    send_notifications,
    send_ceo_daily_digest,
    _check_thresholds,
)


# ---------------------------------------------------------------------------
# Fake SMTP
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
                raise RuntimeError(f"simulated failure for {recipient}")
            self.sent.append((recipient, msg))

    def simulate_failure(self, recipient: str):
        self.raise_on.add(recipient)


# ---------------------------------------------------------------------------
# Shared fixtures
# ---------------------------------------------------------------------------

def make_recipients() -> NotificationRecipients:
    return NotificationRecipients(
        hr_email="hr@corp.com",
        ceo_email="ceo@corp.com",
        manager_by_dept={
            "Engineering": "eng_mgr@corp.com",
            "Sales": "sales_mgr@corp.com",
            "HR": "hr_mgr@corp.com",
        },
        manager_by_employee_id={},
    )


def make_thresholds() -> NotificationThresholds:
    return NotificationThresholds(
        absent_count_for_hr_alert=3,
        absent_count_for_manager_alert=1,
        absent_count_for_ceo_digest=5,
        late_count_for_hr_alert=5,
        late_count_for_manager_alert=2,
    )


SUMMARIES_ALL = [
    EmployeeAttendanceSummary(
        employee_id="E001", name="Alice Adams",
        email="alice@corp.com", department="Engineering",
        manager_email="eng_mgr@corp.com",
        absent_count=4, late_count=1, flagged_count=0, pass_count=2, total_days=7,
    ),
    EmployeeAttendanceSummary(
        employee_id="E002", name="Bob Brown",
        email="bob@corp.com", department="Sales",
        manager_email="sales_mgr@corp.com",
        absent_count=1, late_count=3, flagged_count=1, pass_count=2, total_days=7,
    ),
    EmployeeAttendanceSummary(
        employee_id="E003", name="Carol Chen",
        email="carol@corp.com", department="HR",
        manager_email="hr_mgr@corp.com",
        absent_count=0, late_count=0, flagged_count=0, pass_count=7, total_days=7,
    ),
]

SMTP_KWARGS = dict(
    smtp_host="smtp.test.com",
    smtp_port=587,
    smtp_user="user",
    smtp_pass="pass",
    smtp_from="noreply@corp.com",
)

REPORT_DATE = "2026-05-12"


# ---------------------------------------------------------------------------
# Model tests
# ---------------------------------------------------------------------------

def test_make_notification_id():
    nid = make_notification_id("hr@corp.com", "2026-05-12", NotificationType.INDIVIDUAL_ALERT)
    assert nid == "notif-hr@corp.com-2026-05-12-individual_alert"


def test_already_notified_false_for_empty_log(tmp_path):
    log = tmp_path / "notification_log.jsonl"
    assert already_notified("hr@corp.com", "2026-05-12", NotificationType.INDIVIDUAL_ALERT, log) is False


def test_already_notified_true_when_sent_entry_exists(tmp_path):
    log = tmp_path / "notification_log.jsonl"
    log.write_text(json.dumps({
        "notification_id": "n1",
        "report_date": "2026-05-12",
        "recipient": "hr@corp.com",
        "recipient_type": "hr",
        "notification_type": "individual_alert",
        "employee_ids": ["E001"],
        "subject": "Alert",
        "body": "Body",
        "status": "sent",
        "sent_at": "2026-05-12T09:00:00+00:00",
        "error": None,
    }) + "\n")

    assert already_notified("hr@corp.com", "2026-05-12", NotificationType.INDIVIDUAL_ALERT, log) is True
    # Different date → not found
    assert already_notified("hr@corp.com", "2026-05-13", NotificationType.INDIVIDUAL_ALERT, log) is False
    # Different type → not found
    assert already_notified("hr@corp.com", "2026-05-12", NotificationType.CEO_DIGEST, log) is False
    # Failed status → still false (idempotency key only checks "sent")
    log.write_text(json.dumps({
        "notification_id": "n1",
        "report_date": "2026-05-12",
        "recipient": "hr@corp.com",
        "recipient_type": "hr",
        "notification_type": "individual_alert",
        "employee_ids": ["E001"],
        "subject": "Alert",
        "body": "Body",
        "status": "failed",
        "sent_at": "2026-05-12T09:00:00+00:00",
        "error": "smtp error",
    }) + "\n")
    assert already_notified("hr@corp.com", "2026-05-12", NotificationType.INDIVIDUAL_ALERT, log) is False


def test_append_and_load_entry(tmp_path):
    entry = NotificationEntry(
        notification_id="notif-test-1",
        report_date="2026-05-12",
        recipient="hr@corp.com",
        recipient_type=NotificationRecipient.HR,
        notification_type=NotificationType.INDIVIDUAL_ALERT,
        employee_ids=["E001", "E002"],
        subject="Test Alert",
        body="Test body",
        status="sent",
        sent_at=__import__("datetime").datetime.now(__import__("datetime").timezone.utc),
    )
    append_notification(entry, tmp_path / "log.jsonl")
    entries = json.loads((tmp_path / "log.jsonl").read_text())
    assert entries["recipient"] == "hr@corp.com"
    assert entries["status"] == "sent"


def test_attendance_summary_from_records():
    raw = [
        {"employee_id": "E001", "status": "FAIL", "name": "Alice", "email": "alice@x.com", "department": "Eng", "manager_email": "mgr@x.com"},
        {"employee_id": "E001", "status": "FAIL", "name": "Alice", "email": "alice@x.com", "department": "Eng", "manager_email": "mgr@x.com"},
        {"employee_id": "E001", "status": "PASS", "name": "Alice", "email": "alice@x.com", "department": "Eng", "manager_email": "mgr@x.com"},
        {"employee_id": "E002", "status": "FLAGGED", "name": "Bob", "email": "bob@x.com", "department": "Sales", "manager_email": "mgr@x.com"},
    ]
    summaries = attendance_summary_from_records(raw)
    by_id = {s.employee_id: s for s in summaries}
    assert by_id["E001"].absent_count == 2
    assert by_id["E001"].pass_count == 1
    assert by_id["E002"].flagged_count == 1


def test_thresholds_from_env(tmp_path):
    with patch.dict(os.environ, {
        "NOTIF_HR_ABSENT_THRESHOLD": "5",
        "NOTIF_MGR_ABSENT_THRESHOLD": "2",
        "NOTIF_CEO_ABSENT_THRESHOLD": "10",
        "NOTIF_HR_LATE_THRESHOLD": "7",
        "NOTIF_MGR_LATE_THRESHOLD": "3",
    }):
        t = NotificationThresholds.from_env()
        assert t.absent_count_for_hr_alert == 5
        assert t.absent_count_for_manager_alert == 2
        assert t.absent_count_for_ceo_digest == 10
        assert t.late_count_for_hr_alert == 7
        assert t.late_count_for_manager_alert == 3


def test_check_thresholds():
    t = make_thresholds()
    # Both manager and HR absent thresholds exceeded
    s = EmployeeAttendanceSummary(
        employee_id="E001", name="Alice", email="a@x.com", department="Eng",
        manager_email="mgr@x.com", absent_count=4, late_count=0, flagged_count=0, pass_count=0, total_days=4,
    )
    exceeded = _check_thresholds(s, t)
    assert any("Absent" in x for x in exceeded)
    assert any("manager" in x.lower() for x in exceeded)
    assert any("HR" in x or "hr" in x.lower() for x in exceeded)


# ---------------------------------------------------------------------------
# send_notifications integration tests
# ---------------------------------------------------------------------------

def test_send_notifications_hr_alert(tmp_path):
    """HR alert fires when absent_count >= hr_alert_threshold."""
    log_path = tmp_path / "notif_log.jsonl"
    fake = FakeSMTP("smtp.test.com", 587)

    with patch("notification_agent.notifier.smtplib.SMTP", return_value=fake):
        results = send_notifications(
            summaries=SUMMARIES_ALL,
            recipients=make_recipients(),
            report_date=REPORT_DATE,
            log_path=log_path,
            thresholds=make_thresholds(),
            **SMTP_KWARGS,
        )

    hr_result = next((r for r in results if r.recipient_type == NotificationRecipient.HR), None)
    assert hr_result is not None
    assert hr_result.status == "sent"
    assert "E001" in hr_result.employee_ids  # E001 absent=4 >= hr threshold 3

    hr_email = next((r for r, _ in fake.sent if "hr@corp.com" in r), None)
    assert hr_email is not None


def test_send_notifications_manager_alerts(tmp_path):
    """Managers receive alerts for employees exceeding their thresholds."""
    log_path = tmp_path / "notif_log.jsonl"
    fake = FakeSMTP("smtp.test.com", 587)

    with patch("notification_agent.notifier.smtplib.SMTP", return_value=fake):
        results = send_notifications(
            summaries=SUMMARIES_ALL,
            recipients=make_recipients(),
            report_date=REPORT_DATE,
            log_path=log_path,
            thresholds=make_thresholds(),
            **SMTP_KWARGS,
        )

    manager_results = [r for r in results if r.recipient_type == NotificationRecipient.MANAGER]
    assert len(manager_results) >= 2  # E001 → eng_mgr, E002 → sales_mgr
    manager_emails = {r.recipient for r in manager_results}
    assert "eng_mgr@corp.com" in manager_emails
    assert "sales_mgr@corp.com" in manager_emails


def test_send_notifications_idempotency(tmp_path):
    """Re-running does not re-send already-sent notifications."""
    log_path = tmp_path / "notif_log.jsonl"
    fake = FakeSMTP("smtp.test.com", 587)

    with patch("notification_agent.notifier.smtplib.SMTP", return_value=fake):
        # First run
        results1 = send_notifications(
            summaries=SUMMARIES_ALL,
            recipients=make_recipients(),
            report_date=REPORT_DATE,
            log_path=log_path,
            thresholds=make_thresholds(),
            **SMTP_KWARGS,
        )
        first_sent = [r for r in results1 if r.status == "sent"]
        initial_count = len(fake.sent)

        # Second run — same date
        fake2 = FakeSMTP("smtp.test.com", 587)
        with patch("notification_agent.notifier.smtplib.SMTP", return_value=fake2):
            results2 = send_notifications(
                summaries=SUMMARIES_ALL,
                recipients=make_recipients(),
                report_date=REPORT_DATE,
                log_path=log_path,
                thresholds=make_thresholds(),
                **SMTP_KWARGS,
            )
        # Should have skipped/been idempotent
        skipped = [r for r in results2 if r.status == "skipped_idempotent"]
        assert len(skipped) > 0


def test_send_notifications_no_alerts_when_thresholds_not_met(tmp_path):
    """When no employee exceeds thresholds, no HR/manager alerts are sent."""
    # E003 has perfect attendance — no thresholds exceeded for anyone
    clean_summaries = [SUMMARIES_ALL[2]]  # Carol Chen, no absences/lates

    log_path = tmp_path / "notif_log.jsonl"
    fake = FakeSMTP("smtp.test.com", 587)

    with patch("notification_agent.notifier.smtplib.SMTP", return_value=fake):
        results = send_notifications(
            summaries=clean_summaries,
            recipients=make_recipients(),
            report_date=REPORT_DATE,
            log_path=log_path,
            thresholds=make_thresholds(),
            **SMTP_KWARGS,
        )

    hr_results = [r for r in results if r.recipient_type == NotificationRecipient.HR]
    assert len(hr_results) == 0


def test_send_notifications_partial_smtp_failure(tmp_path):
    """One SMTP failure doesn't block other notifications."""
    log_path = tmp_path / "notif_log.jsonl"
    fake = FakeSMTP("smtp.test.com", 587)
    fake.simulate_failure("eng_mgr@corp.com")

    with patch("notification_agent.notifier.smtplib.SMTP", return_value=fake):
        results = send_notifications(
            summaries=SUMMARIES_ALL,
            recipients=make_recipients(),
            report_date=REPORT_DATE,
            log_path=log_path,
            thresholds=make_thresholds(),
            **SMTP_KWARGS,
        )

    statuses = {r.recipient: r.status for r in results}
    # HR should succeed
    hr_status = next(r.status for r in results if r.recipient_type == NotificationRecipient.HR)
    assert hr_status == "sent"
    # eng manager should fail
    assert statuses.get("eng_mgr@corp.com") == "failed"


# ---------------------------------------------------------------------------
# CEO digest tests
# ---------------------------------------------------------------------------

def test_send_ceo_daily_digest_sent(tmp_path):
    """CEO digest sends regardless of threshold status."""
    log_path = tmp_path / "notif_log.jsonl"
    fake = FakeSMTP("smtp.test.com", 587)

    with patch("notification_agent.notifier.smtplib.SMTP", return_value=fake):
        entry = send_ceo_daily_digest(
            summaries=SUMMARIES_ALL,
            ceo_email="ceo@corp.com",
            report_date=REPORT_DATE,
            log_path=log_path,
            **SMTP_KWARGS,
        )

    assert entry.status == "sent"
    assert entry.recipient == "ceo@corp.com"
    assert entry.notification_type == NotificationType.CEO_DIGEST
    sent_to_ceo = next((r for r, _ in fake.sent if "ceo@corp.com" in r), None)
    assert sent_to_ceo is not None


def test_send_ceo_daily_digest_idempotency(tmp_path):
    """Re-sending same date CEO digest is skipped."""
    log_path = tmp_path / "notif_log.jsonl"
    fake = FakeSMTP("smtp.test.com", 587)

    with patch("notification_agent.notifier.smtplib.SMTP", return_value=fake):
        entry1 = send_ceo_daily_digest(
            summaries=SUMMARIES_ALL,
            ceo_email="ceo@corp.com",
            report_date=REPORT_DATE,
            log_path=log_path,
            **SMTP_KWARGS,
        )
        assert entry1.status == "sent"

        # Second run — same date, should skip
        fake2 = FakeSMTP("smtp.test.com", 587)
        with patch("notification_agent.notifier.smtplib.SMTP", return_value=fake2):
            entry2 = send_ceo_daily_digest(
                summaries=SUMMARIES_ALL,
                ceo_email="ceo@corp.com",
                report_date=REPORT_DATE,
                log_path=log_path,
                **SMTP_KWARGS,
            )
        assert entry2.status == "skipped_idempotent"
        # No new email sent
        assert len(fake2.sent) == 0


def test_send_ceo_daily_digest_different_date_not_skipped(tmp_path):
    """Different report date re-sends the CEO digest (not a duplicate)."""
    log_path = tmp_path / "notif_log.jsonl"
    fake = FakeSMTP("smtp.test.com", 587)

    with patch("notification_agent.notifier.smtplib.SMTP", return_value=fake):
        entry1 = send_ceo_daily_digest(
            summaries=SUMMARIES_ALL,
            ceo_email="ceo@corp.com",
            report_date="2026-05-12",
            log_path=log_path,
            **SMTP_KWARGS,
        )
        entry2 = send_ceo_daily_digest(
            summaries=SUMMARIES_ALL,
            ceo_email="ceo@corp.com",
            report_date="2026-05-13",
            log_path=log_path,
            **SMTP_KWARGS,
        )

    assert entry1.status == "sent"
    assert entry2.status == "sent"
    assert len(fake.sent) == 2


def test_send_ceo_daily_digest_failure(tmp_path):
    """SMTP failure is recorded and logged."""
    log_path = tmp_path / "notif_log.jsonl"
    fake = FakeSMTP("smtp.test.com", 587)
    fake.simulate_failure("ceo@corp.com")

    with patch("notification_agent.notifier.smtplib.SMTP", return_value=fake):
        entry = send_ceo_daily_digest(
            summaries=SUMMARIES_ALL,
            ceo_email="ceo@corp.com",
            report_date=REPORT_DATE,
            log_path=log_path,
            **SMTP_KWARGS,
        )

    assert entry.status == "failed"
    assert entry.error is not None