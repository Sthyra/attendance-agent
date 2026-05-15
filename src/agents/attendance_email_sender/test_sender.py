from __future__ import annotations

import json
from datetime import date
from email.message import EmailMessage
from pathlib import Path
from unittest.mock import patch, MagicMock

import pytest

from attendance_email_sender.sender import (
    send_daily_attendance_emails,
    build_token,
    attendance_link,
    SendStatus,
)


# ---------------------------------------------------------------------------
# Mock SMTP helper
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
# Test fixtures
# ---------------------------------------------------------------------------

EMPLOYEE_LIST = [
    {"employee_id": "E001", "name": "Alice Adams",  "email": "alice@example.com",  "department": "Engineering"},
    {"employee_id": "E002", "name": "Bob Brown",    "email": "bob@example.com",    "department": "Sales"},
    {"employee_id": "E003", "name": "Carol Chen",  "email": "carol@example.com",  "department": "HR"},
]

TODAY = date(2026, 5, 12)

# RSA keypair for tests (use the same key for both signing and verifying)
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.hazmat.primitives import serialization

_test_private = rsa.generate_private_key(public_exponent=65537, key_size=2048)
_TEST_PRIVATE_PEM = _test_private.private_bytes(
    encoding=serialization.Encoding.PEM,
    format=serialization.PrivateFormat.TraditionalOpenSSL,
    encryption_algorithm=serialization.NoEncryption(),
).decode()
_TEST_PUBLIC_PEM = _test_private.public_key().public_bytes(
    encoding=serialization.Encoding.PEM,
    format=serialization.PublicFormat.SubjectPublicKeyInfo,
).decode()

SENDER_KWARGS = dict(
    jwt_private_key=_TEST_PRIVATE_PEM,
    smtp_host="smtp.test.com",
    smtp_port=587,
    smtp_user="user",
    smtp_pass="pass",
    smtp_from="noreply@test.com",
    base_url="https://app.example.com",
)


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------

def test_build_token_returns_tuple_and_jti():
    """
    build_token returns (token, jti) and the token contains jti, sub, date, exp.
    """
    token, jti = build_token("E001", TODAY, _TEST_PRIVATE_PEM)
    import jwt
    decoded = jwt.decode(token, _TEST_PUBLIC_PEM, algorithms=["RS256"])
    assert decoded["sub"] == "E001"
    assert decoded["date"] == "2026-05-12"
    assert "jti" in decoded
    assert decoded["jti"] == jti
    assert len(jti) == 36  # UUID format


def test_attendance_link():
    link = attendance_link("abc123", "https://app.example.com")
    assert link == "https://app.example.com/attend?token=abc123"


def test_send_daily_all_sent(tmp_path):
    """All employees receive an email when no prior send log exists."""
    log_path = tmp_path / "send_log.jsonl"
    fake = FakeSMTP("smtp.test.com", 587)

    with patch("attendance_email_sender.sender.smtplib.SMTP", return_value=fake):
        results = send_daily_attendance_emails(
            EMPLOYEE_LIST,
            dt=TODAY,
            log_path=log_path,
            **SENDER_KWARGS,
        )

    assert len(results) == 3
    assert all(r.status == SendStatus.SENT for r in results)
    assert len(fake.sent) == 3
    recipient_emails = {r for r, _ in fake.sent}
    assert recipient_emails == {"alice@example.com", "bob@example.com", "carol@example.com"}

    # Verify each sent message contains a valid RS256 JWT link
    import jwt as _jwt
    import re
    for recipient, msg in fake.sent:
        body = msg.get_body().get_content()
        token = re.search(r"token=([A-Za-z0-9_=/.-]+)", body).group(1)
        decoded = _jwt.decode(token, _TEST_PUBLIC_PEM, algorithms=["RS256"])
        assert decoded["sub"] in {"E001", "E002", "E003"}
        assert "jti" in decoded


def test_send_daily_idempotency(tmp_path):
    """Re-running skips employees already in the send log."""
    log_path = tmp_path / "send_log.jsonl"
    log_path.write_text(
        json.dumps({
            "employee_id": "E001", "date": "2026-05-12",
            "email": "alice@example.com", "jwt_sub": "E001",
            "status": "sent", "sent_at": "2026-05-12T09:00:00+00:00", "error": None,
        }) + "\n"
    )

    fake = FakeSMTP("smtp.test.com", 587)
    with patch("attendance_email_sender.sender.smtplib.SMTP", return_value=fake):
        results = send_daily_attendance_emails(
            EMPLOYEE_LIST,
            dt=TODAY,
            log_path=log_path,
            **SENDER_KWARGS,
        )

    assert len(results) == 3
    statuses = {r.employee_id: r.status for r in results}
    assert statuses["E001"] == SendStatus.SKIPPED
    assert statuses["E002"] == SendStatus.SENT
    assert statuses["E003"] == SendStatus.SENT
    assert len(fake.sent) == 2


def test_send_daily_partial_failure(tmp_path):
    """A SMTP failure on one recipient is logged but doesn't stop others."""
    log_path = tmp_path / "send_log.jsonl"
    fake = FakeSMTP("smtp.test.com", 587)
    fake.simulate_failure("bob@example.com")

    with patch("attendance_email_sender.sender.smtplib.SMTP", return_value=fake):
        results = send_daily_attendance_emails(
            EMPLOYEE_LIST,
            dt=TODAY,
            log_path=log_path,
            **SENDER_KWARGS,
        )

    statuses = {r.employee_id: r.status for r in results}
    assert statuses["E001"] == SendStatus.SENT
    assert statuses["E002"] == SendStatus.FAILED
    assert statuses["E003"] == SendStatus.SENT
    error_entry = next(r for r in results if r.status == SendStatus.FAILED)
    assert "simulated failure" in error_entry.error


def test_send_daily_missing_fields_skipped(tmp_path):
    """Employees missing employee_id or email are skipped gracefully."""
    bad_list = [
        {"name": "No ID", "email": "no@id.com"},
        {"employee_id": "E999"},
        {"email": "missing@id.com"},
    ]
    log_path = tmp_path / "send_log.jsonl"
    fake = FakeSMTP("smtp.test.com", 587)

    with patch("attendance_email_sender.sender.smtplib.SMTP", return_value=fake):
        results = send_daily_attendance_emails(
            bad_list,
            dt=TODAY,
            log_path=log_path,
            **SENDER_KWARGS,
        )

    assert len(results) == 0
    assert len(fake.sent) == 0
