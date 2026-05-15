"""NotificationAgent — routes attendance reports and alerts to HR, manager, and CEO."""
from __future__ import annotations

import logging
import os
import smtplib
from datetime import date, datetime, timezone
from email.message import EmailMessage
from pathlib import Path
from typing import Optional

from .models import (
    EmployeeAttendanceSummary,
    NotificationEntry,
    NotificationRecipients,
    NotificationThresholds,
    NotificationType,
    NotificationRecipient,
    already_notified,
    append_notification,
    make_notification_id,
)

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# SMTP helpers
# ---------------------------------------------------------------------------

def _resolve_smtp_config(kwargs: dict) -> dict:
    return {
        "host":     kwargs.get("smtp_host")      or os.environ["SMTP_HOST"],
        "port":     kwargs.get("smtp_port")      or int(os.environ.get("SMTP_PORT", "587")),
        "user":     kwargs.get("smtp_user")      or os.environ["SMTP_USER"],
        "pass":     kwargs.get("smtp_pass")      or os.environ["SMTP_PASS"],
        "from_addr":kwargs.get("smtp_from")       or os.environ["SMTP_FROM"],
    }


def _send_smtp(msg: EmailMessage, to: str, cfg: dict) -> None:
    with smtplib.SMTP(cfg["host"], cfg["port"]) as server:
        server.ehlo()
        server.starttls()
        server.ehlo()
        server.login(cfg["user"], cfg["pass"])
        server.send_message(msg, to_addrs=[to])


# ---------------------------------------------------------------------------
# Email rendering
# ---------------------------------------------------------------------------

def _render_alert_email(
    recipient_name: str,
    recipient_type: str,
    summaries: list[EmployeeAttendanceSummary],
    report_date: str,
    threshold_exceeded: str,
) -> EmailMessage:
    """Render an alert email for HR or manager."""
    if recipient_type == NotificationRecipient.HR.value:
        role_label = "HR Team"
    else:
        role_label = "Manager"

    body_lines = [
        f"This is an automated attendance alert generated on {report_date}.",
        f"",
        f"Threshold exceeded: {threshold_exceeded}",
        f"",
        f"Affected employees:",
        "",
    ]
    for s in summaries:
        body_lines.append(
            f"  - {s.name} ({s.employee_id}) | Dept: {s.department} | "
            f"Absent: {s.absent_count}, Late: {s.late_count}, Flagged: {s.flagged_count}"
        )
    body_lines.append("")
    body_lines.append("Please take appropriate action.")

    body = "\n".join(body_lines)
    subject = f"Attendance Alert — {threshold_exceeded} [{report_date}]"

    msg = EmailMessage()
    msg["Subject"] = subject
    msg["From"] = os.environ.get("SMTP_FROM", "noreply@company.com")
    msg["To"] = recipient_name
    msg.set_content(body)
    return msg


def _render_manager_digest(
    manager_email: str,
    summaries: list[EmployeeAttendanceSummary],
    report_date: str,
) -> EmailMessage:
    """Render a daily manager digest email."""
    lines = [
        f"Daily Attendance Digest — {report_date}",
        "",
        f"This report covers {len(summaries)} employee(s) in your team.",
        "",
    ]
    for s in summaries:
        lines.append(
            f"  {s.name} ({s.employee_id}) | Absent: {s.absent_count} | "
            f"Late: {s.late_count} | Flagged: {s.flagged_count} | Pass: {s.pass_count}"
        )
    lines.append("")
    lines.append("Please review and take action where necessary.")

    body = "\n".join(lines)
    msg = EmailMessage()
    msg["Subject"] = f"Attendance Daily Digest — {report_date}"
    msg["From"] = os.environ.get("SMTP_FROM", "noreply@company.com")
    msg["To"] = manager_email
    msg.set_content(body)
    return msg


def _render_ceo_digest(
    summaries_by_dept: dict[str, list[EmployeeAttendanceSummary]],
    all_summaries: list[EmployeeAttendanceSummary],
    report_date: str,
    thresholds: NotificationThresholds,
    ceo_email: str,
) -> EmailMessage:
    """Render the CEO daily attendance digest."""
    total_absent = sum(s.absent_count for s in all_summaries)
    total_late = sum(s.late_count for s in all_summaries)
    total_flagged = sum(s.flagged_count for s in all_summaries)

    lines = [
        f"CEO Daily Attendance Digest — {report_date}",
        "",
        f"Overview: {len(all_summaries)} employees tracked across {len(summaries_by_dept)} departments.",
        f"  Total Absences: {total_absent}",
        f"  Total Late:     {total_late}",
        f"  Total Flagged:  {total_flagged}",
        "",
        "Breakdown by department:",
        "",
    ]
    for dept, dept_summaries in summaries_by_dept.items():
        lines.append(f"  [{dept}] ({len(dept_summaries)} employees)")
        for s in dept_summaries:
            lines.append(
                f"    {s.name} ({s.employee_id}) | "
                f"A:{s.absent_count} L:{s.late_count} F:{s.flagged_count} P:{s.pass_count}"
            )
        lines.append("")

    body = "\n".join(lines)
    msg = EmailMessage()
    msg["Subject"] = f"CEO Attendance Digest — {report_date}"
    msg["From"] = os.environ.get("SMTP_FROM", "noreply@company.com")
    msg["To"] = ceo_email
    msg.set_content(body)
    return msg


# ---------------------------------------------------------------------------
# Threshold evaluation helpers
# ---------------------------------------------------------------------------

def _check_thresholds(summary: EmployeeAttendanceSummary, thresholds: NotificationThresholds) -> list[str]:
    """Return list of threshold labels exceeded for one employee."""
    exceeded = []
    if summary.absent_count >= thresholds.absent_count_for_manager_alert:
        exceeded.append(f"Absent ×{summary.absent_count} (manager threshold: {thresholds.absent_count_for_manager_alert})")
    if summary.absent_count >= thresholds.absent_count_for_hr_alert:
        exceeded.append(f"Absent ×{summary.absent_count} (HR threshold: {thresholds.absent_count_for_hr_alert})")
    if summary.late_count >= thresholds.late_count_for_manager_alert:
        exceeded.append(f"Late ×{summary.late_count} (manager threshold: {thresholds.late_count_for_manager_alert})")
    if summary.late_count >= thresholds.late_count_for_hr_alert:
        exceeded.append(f"Late ×{summary.late_count} (HR threshold: {thresholds.late_count_for_hr_alert})")
    return exceeded


# ---------------------------------------------------------------------------
# Core routing logic
# ---------------------------------------------------------------------------

def _send_notification(
    entry: NotificationEntry,
    log_path: Path,
    smtp_cfg: dict,
) -> NotificationEntry:
    """Send one notification and update log. Idempotent — skips if already logged as sent."""
    if already_notified(entry.recipient, entry.report_date, entry.notification_type, log_path):
        entry = NotificationEntry(
            notification_id=entry.notification_id,
            report_date=entry.report_date,
            recipient=entry.recipient,
            recipient_type=entry.recipient_type,
            notification_type=entry.notification_type,
            employee_ids=entry.employee_ids,
            subject=entry.subject,
            body=entry.body,
            status="skipped_idempotent",
            sent_at=datetime.now(timezone.utc),
        )
        logger.info("Skipping already-notified: %s", entry.notification_id)
        return entry

    msg = EmailMessage()
    msg["Subject"] = entry.subject
    msg["From"] = smtp_cfg["from_addr"]
    msg["To"] = entry.recipient
    msg.set_content(entry.body)

    try:
        _send_smtp(msg, entry.recipient, smtp_cfg)
        entry = NotificationEntry(
            notification_id=entry.notification_id,
            report_date=entry.report_date,
            recipient=entry.recipient,
            recipient_type=entry.recipient_type,
            notification_type=entry.notification_type,
            employee_ids=entry.employee_ids,
            subject=entry.subject,
            body=entry.body,
            status="sent",
            sent_at=datetime.now(timezone.utc),
        )
        logger.info("Notification sent: %s → %s", entry.notification_id, entry.recipient)
    except Exception as exc:
        entry = NotificationEntry(
            notification_id=entry.notification_id,
            report_date=entry.report_date,
            recipient=entry.recipient,
            recipient_type=entry.recipient_type,
            notification_type=entry.notification_type,
            employee_ids=entry.employee_ids,
            subject=entry.subject,
            body=entry.body,
            status="failed",
            sent_at=datetime.now(timezone.utc),
            error=str(exc),
        )
        logger.error("Notification failed: %s → %s: %s", entry.notification_id, entry.recipient, exc)

    append_notification(entry, log_path)
    return entry


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------

def send_notifications(
    summaries: list[EmployeeAttendanceSummary],
    recipients: NotificationRecipients,
    report_date: Optional[str] = None,
    *,
    log_path: Optional[Path] = None,
    smtp_host: Optional[str] = None,
    smtp_port: Optional[int] = None,
    smtp_user: Optional[str] = None,
    smtp_pass: Optional[str] = None,
    smtp_from: Optional[str] = None,
    thresholds: Optional[NotificationThresholds] = None,
) -> list[NotificationEntry]:
    """
    Route notifications to HR, managers, and CEO based on attendance thresholds.

    Parameters
    ----------
    summaries : list[EmployeeAttendanceSummary]
        Per-employee attendance summaries derived from attendance_store.jsonl.
    recipients : NotificationRecipients
        HR email, CEO email, and manager mappings.
    report_date : str
        ISO date string for the report (YYYY-MM-DD). Defaults to today.
    log_path : Path, optional
        Override notification log path.
    smtp_* : str/int, optional
        Override SMTP configuration.
    thresholds : NotificationThresholds, optional
        Override notification thresholds. Defaults to env-driven values.

    Returns
    -------
    tuple[list[NotificationEntry], int]
        List of one entry per notification attempted, and a count of failed
        notifications that may need retry.
    """
    report_date = report_date or date.today().isoformat()
    thresholds = thresholds or NotificationThresholds.from_env()
    log_path = log_path or Path(os.environ.get(
        "NOTIFICATION_LOG_PATH",
        str(Path(__file__).parent / "notification_log.jsonl"),
    ))

    smtp_cfg = _resolve_smtp_config({
        "smtp_host": smtp_host, "smtp_port": smtp_port,
        "smtp_user": smtp_user, "smtp_pass": smtp_pass, "smtp_from": smtp_from,
    })

    results: list[NotificationEntry] = []

    # ── HR alerts: employees exceeding HR absent/late thresholds ──────────────
    hr_affected = [
        s for s in summaries
        if s.absent_count >= thresholds.absent_count_for_hr_alert
        or s.late_count >= thresholds.late_count_for_hr_alert
    ]
    if hr_affected:
        body_lines = [f"Automated HR alert — {report_date}", "",
                      "The following employees have exceeded attendance thresholds:", ""]
        for s in hr_affected:
            reasons = _check_thresholds(s, thresholds)
            body_lines.append(
                f"  {s.name} ({s.employee_id}) | Dept: {s.department} | "
                f"Absent: {s.absent_count} | Late: {s.late_count} | Flagged: {s.flagged_count}"
            )
        body = "\n".join(body_lines)
        entry = NotificationEntry(
            notification_id=make_notification_id(recipients.hr_email, report_date, NotificationType.INDIVIDUAL_ALERT),
            report_date=report_date,
            recipient=recipients.hr_email,
            recipient_type=NotificationRecipient.HR,
            notification_type=NotificationType.INDIVIDUAL_ALERT,
            employee_ids=[s.employee_id for s in hr_affected],
            subject=f"Attendance Alert — HR Review Required [{report_date}]",
            body=body,
            status="pending",
            sent_at=datetime.now(timezone.utc),
        )
        results.append(_send_notification(entry, log_path, smtp_cfg))

    # ── Manager alerts: employees exceeding manager thresholds ──────────────
    by_manager: dict[str, list[EmployeeAttendanceSummary]] = {}
    for s in summaries:
        if s.absent_count >= thresholds.absent_count_for_manager_alert or s.late_count >= thresholds.late_count_for_manager_alert:
            mgr = s.manager_email
            by_manager.setdefault(mgr, []).append(s)

    for manager_email, manager_summaries in by_manager.items():
        exceeded_labels = "; ".join(
            label for s in manager_summaries for label in _check_thresholds(s, thresholds)
        )
        body_lines = [
            f"Manager Attendance Alert — {report_date}",
            "",
            f"Threshold exceeded: {exceeded_labels}",
            "",
        ]
        for s in manager_summaries:
            body_lines.append(
                f"  {s.name} ({s.employee_id}) | Dept: {s.department} | "
                f"Absent: {s.absent_count} | Late: {s.late_count}"
            )
        body_lines.append("")
        body_lines.append("Please review and take appropriate action.")
        body = "\n".join(body_lines)

        entry = NotificationEntry(
            notification_id=make_notification_id(manager_email, report_date, NotificationType.INDIVIDUAL_ALERT),
            report_date=report_date,
            recipient=manager_email,
            recipient_type=NotificationRecipient.MANAGER,
            notification_type=NotificationType.INDIVIDUAL_ALERT,
            employee_ids=[s.employee_id for s in manager_summaries],
            subject=f"Attendance Alert — Action Required [{report_date}]",
            body=body,
            status="pending",
            sent_at=datetime.now(timezone.utc),
        )
        results.append(_send_notification(entry, log_path, smtp_cfg))

    return results, sum(1 for e in results if e.status == "failed")


def send_ceo_daily_digest(
    summaries: list[EmployeeAttendanceSummary],
    ceo_email: str,
    report_date: Optional[str] = None,
    *,
    log_path: Optional[Path] = None,
    smtp_host: Optional[str] = None,
    smtp_port: Optional[int] = None,
    smtp_user: Optional[str] = None,
    smtp_pass: Optional[str] = None,
    smtp_from: Optional[str] = None,
) -> NotificationEntry:
    """
    Send the CEO a daily attendance digest automatically.

    This function should be called daily (e.g. via a routine or scheduler)
    to provide the CEO with a company-wide attendance overview regardless
    of whether any individual thresholds were exceeded.

    Idempotency: tracked by recipient=ceo_email + report_date + notification_type.
    """
    report_date = report_date or date.today().isoformat()
    log_path = log_path or Path(os.environ.get(
        "NOTIFICATION_LOG_PATH",
        str(Path(__file__).parent / "notification_log.jsonl"),
    ))

    smtp_cfg = _resolve_smtp_config({
        "smtp_host": smtp_host, "smtp_port": smtp_port,
        "smtp_user": smtp_user, "smtp_pass": smtp_pass, "smtp_from": smtp_from,
    })

    # Group by department
    summaries_by_dept: dict[str, list[EmployeeAttendanceSummary]] = {}
    for s in summaries:
        summaries_by_dept.setdefault(s.department or "Unknown", []).append(s)

    thresholds = NotificationThresholds.from_env()
    msg = _render_ceo_digest(summaries_by_dept, summaries, report_date, thresholds, ceo_email)

    notif_id = make_notification_id(ceo_email, report_date, NotificationType.CEO_DIGEST)
    entry = NotificationEntry(
        notification_id=notif_id,
        report_date=report_date,
        recipient=ceo_email,
        recipient_type=NotificationRecipient.CEO,
        notification_type=NotificationType.CEO_DIGEST,
        employee_ids=[s.employee_id for s in summaries],
        subject=msg["Subject"],
        body=msg.get_body().get_content(),
        status="pending",
        sent_at=datetime.now(timezone.utc),
    )

    if already_notified(ceo_email, report_date, NotificationType.CEO_DIGEST, log_path):
        entry = NotificationEntry(
            notification_id=notif_id,
            report_date=report_date,
            recipient=ceo_email,
            recipient_type=NotificationRecipient.CEO,
            notification_type=NotificationType.CEO_DIGEST,
            employee_ids=[s.employee_id for s in summaries],
            subject=msg["Subject"],
            body=msg.get_body().get_content(),
            status="skipped_idempotent",
            sent_at=datetime.now(timezone.utc),
        )
        logger.info("CEO digest already sent for %s", report_date)
        append_notification(entry, log_path)
        return entry

    try:
        _send_smtp(msg, ceo_email, smtp_cfg)
        entry = NotificationEntry(
            notification_id=notif_id,
            report_date=report_date,
            recipient=ceo_email,
            recipient_type=NotificationRecipient.CEO,
            notification_type=NotificationType.CEO_DIGEST,
            employee_ids=[s.employee_id for s in summaries],
            subject=msg["Subject"],
            body=msg.get_body().get_content(),
            status="sent",
            sent_at=datetime.now(timezone.utc),
        )
        logger.info("CEO digest sent to %s for %s", ceo_email, report_date)
    except Exception as exc:
        entry = NotificationEntry(
            notification_id=notif_id,
            report_date=report_date,
            recipient=ceo_email,
            recipient_type=NotificationRecipient.CEO,
            notification_type=NotificationType.CEO_DIGEST,
            employee_ids=[s.employee_id for s in summaries],
            subject=msg["Subject"],
            body=msg.get_body().get_content(),
            status="failed",
            sent_at=datetime.now(timezone.utc),
            error=str(exc),
        )
        logger.error("CEO digest failed for %s: %s", report_date, exc)

    append_notification(entry, log_path)
    return entry