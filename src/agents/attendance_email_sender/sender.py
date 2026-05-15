"""AttendanceEmailSender — sends daily attendance-check emails with JWT-signed links."""
from __future__ import annotations

import json
import logging
import os
import smtplib
import uuid
from datetime import date, datetime, timedelta, timezone
from email.message import EmailMessage
from pathlib import Path
from typing import Optional

import jwt

from .models import SendLogEntry, SendStatus

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# JWT helpers
# ---------------------------------------------------------------------------

def _used_tokens_path() -> Path:
    return Path(os.environ.get(
        "USED_TOKENS_PATH",
        str(Path(__file__).parent / "used_tokens.jsonl"),
    ))


def _mark_jti_used(jti: str, employee_id: str, dt: date, token: str) -> None:
    path = _used_tokens_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    entry = {
        "jti": jti,
        "employee_id": employee_id,
        "date": dt.isoformat(),
        "token": token,
        "marked_at": datetime.now(timezone.utc).isoformat(),
    }
    with open(path, "a", encoding="utf-8") as f:
        f.write(json.dumps(entry) + "\n")


def build_token(employee_id: str, dt: date, private_key: str) -> tuple[str, str]:
    """
    Create an RS256-signed JWT containing employee_id, date, and a jti UUID.

    Returns a (token, jti) tuple so the caller can track which jtis have been used.
    """
    jti = str(uuid.uuid4())
    expiry_hours = int(os.environ.get("JWT_EXPIRY_HOURS", "4"))
    payload = {
        "sub": employee_id,
        "date": dt.isoformat(),
        "iat": datetime.now(timezone.utc),
        "exp": datetime.now(timezone.utc) + timedelta(hours=expiry_hours),
        "jti": jti,
    }
    token = jwt.encode(payload, private_key, algorithm="RS256")
    return token, jti


def attendance_link(token: str, base_url: str) -> str:
    return f"{base_url}/attend?token={token}"


# ---------------------------------------------------------------------------
# Send-log helpers (idempotency)
# ---------------------------------------------------------------------------

def _load_send_log(log_path: Path) -> list[dict]:
    """Load existing send log from JSONL file, returning empty list if absent."""
    if not log_path.exists():
        return []
    with open(log_path, encoding="utf-8") as f:
        return [json.loads(line) for line in f if line.strip()]


def _already_sent(employee_id: str, dt: date, log_path: Path) -> bool:
    """Return True if a SENT entry for this employee+date already exists."""
    key = f"{employee_id}:{dt.isoformat()}"
    for entry in _load_send_log(log_path):
        if f"{entry['employee_id']}:{entry['date']}" == key and entry["status"] == SendStatus.SENT.value:
            return True
    return False


def _append_log(entry: SendLogEntry, log_path: Path) -> None:
    """Append one JSON line to the send log file."""
    log_path.parent.mkdir(parents=True, exist_ok=True)
    with open(log_path, "a", encoding="utf-8") as f:
        f.write(json.dumps(entry.to_dict()) + "\n")


# ---------------------------------------------------------------------------
# Email helpers
# ---------------------------------------------------------------------------

def _render_email(name: str, link: str, from_addr: str) -> EmailMessage:
    """Build a simple HTML attendance-check email."""
    msg = EmailMessage()
    msg["Subject"] = "Attendance Check — Action Required"
    msg["From"] = from_addr
    html = f"""<html>
<body style="font-family: Arial, sans-serif; max-width: 600px; margin: auto; padding: 20px;">
  <h2>Hi {name},</h2>
  <p>Please click the button below to confirm your attendance for today.</p>
  <p style="margin: 24px 0;">
    <a href="{link}" style="background-color: #007bff; color: white; padding: 12px 24px;
       text-decoration: none; border-radius: 4px; font-size: 16px;">Confirm Attendance</a>
  </p>
  <p style="color: #666; font-size: 13px;">If the button doesn't work, copy and paste this link into your browser:<br/>
  <a href="{link}">{link}</a></p>
</body>
</html>"""
    msg.set_content(html, subtype="html")
    return msg


def _send_smtp(msg: EmailMessage, to: str, host: str, port: int, user: str, password: str) -> None:
    with smtplib.SMTP(host, port) as server:
        server.ehlo()
        server.starttls()
        server.ehlo()
        server.login(user, password)
        server.send_message(msg, to_addrs=[to])


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------

def send_daily_attendance_emails(
    employees: list[dict],
    dt: Optional[date] = None,
    *,
    jwt_private_key: Optional[str] = None,
    smtp_host: Optional[str] = None,
    smtp_port: Optional[int] = None,
    smtp_user: Optional[str] = None,
    smtp_pass: Optional[str] = None,
    smtp_from: Optional[str] = None,
    base_url: Optional[str] = None,
    log_path: Optional[Path] = None,
) -> list[SendLogEntry]:
    """
    Send one attendance-check email per employee for the given date.

    Skips employees that already have a SENT entry in the log for this date
    (idempotency via employee_id + date key).

    Parameters
    ----------
    employees : list of dicts with at least 'employee_id', 'name', 'email'
    dt        : date to use for the send; defaults to today (UTC).
    jwt_private_key : RS256 private key (PEM). Falls back to JWT_SIGNING_KEY env var.
    smtp_*, base_url, log_path :
                Optional overrides for env-driven config (enables clean testing).

    Returns
    -------
    List of SendLogEntry (one per employee attempted).
    """
    dt = dt or date.today()

    # Resolve config — use explicit args first, fall back to env vars
    cfg_jwt_private_key = jwt_private_key or os.environ["JWT_SIGNING_KEY"]
    cfg_smtp_host   = smtp_host   or os.environ["SMTP_HOST"]
    cfg_smtp_port   = smtp_port   or int(os.environ.get("SMTP_PORT", "587"))
    cfg_smtp_user   = smtp_user   or os.environ["SMTP_USER"]
    cfg_smtp_pass   = smtp_pass   or os.environ["SMTP_PASS"]
    cfg_smtp_from   = smtp_from   or os.environ["SMTP_FROM"]
    cfg_base_url    = (base_url   or os.environ["ATTENDANCE_BASE_URL"]).rstrip("/")
    if not cfg_base_url.startswith("https://"):
        raise ValueError(
            f"ATTENDANCE_BASE_URL must use https://, got '{cfg_base_url}'. "
            "HTTP URLs are rejected to prevent token leakage over insecure channels."
        )
    cfg_log_path    = log_path    or Path(os.environ.get(
        "ATTENDANCE_SEND_LOG_PATH",
        str(Path(__file__).parent / "send_log.jsonl"),
    ))

    results: list[SendLogEntry] = []

    for emp in employees:
        employee_id = str(emp.get("employee_id") or emp.get("emp_id") or emp.get("id") or "")
        name = emp.get("name") or "Employee"
        email = emp.get("email")

        if not employee_id or not email:
            logger.warning("Skipping employee with missing employee_id or email: %s", emp)
            continue

        if _already_sent(employee_id, dt, cfg_log_path):
            logger.info("Skipping already-sent employee_id=%s date=%s", employee_id, dt.isoformat())
            entry = SendLogEntry(
                employee_id=employee_id,
                date=dt.isoformat(),
                email=email,
                jwt_sub=employee_id,
                status=SendStatus.SKIPPED,
                sent_at=datetime.now(timezone.utc),
            )
            results.append(entry)
            continue

        token, _jti = build_token(employee_id, dt, cfg_jwt_private_key)
        link = attendance_link(token, cfg_base_url)

        try:
            msg = _render_email(name, link, cfg_smtp_from)
            msg["To"] = email
            _send_smtp(msg, email, cfg_smtp_host, cfg_smtp_port, cfg_smtp_user, cfg_smtp_pass)
            status = SendStatus.SENT
            error: Optional[str] = None
            logger.info("Sent attendance email to %s <%s>", name, email)
        except Exception as exc:  # broad to avoid partial failures killing the batch
            status = SendStatus.FAILED
            error = str(exc)
            logger.error("Failed to send to %s <%s>: %s", name, email, exc)

        entry = SendLogEntry(
            employee_id=employee_id,
            date=dt.isoformat(),
            email=email,
            jwt_sub=employee_id,
            status=status,
            sent_at=datetime.now(timezone.utc),
            error=error,
        )
        _append_log(entry, cfg_log_path)
        results.append(entry)

    return results
