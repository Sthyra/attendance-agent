"""
Daily Notification Orchestrator — entry-point invoked by the 06:00 IST routine trigger.

Idempotent: if the report_date already appears in the audit log, exits 0 without
sending any notifications.

Runnable from the agents/ directory via:
    PYTHONPATH=. python daily_notification_runner.py --help
or from the workspace root via:
    PYTHONPATH=src python -c "from agents.daily_notification_runner import run; print('ok')"
"""

from __future__ import annotations

import json
import logging
import os
import sys
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

from agents.report_generator.generator import get_employee_attendance_summary
from agents.notification_agent.notifier import send_notifications, send_ceo_daily_digest
from agents.notification_agent.models import NotificationRecipients

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s %(message)s",
    stream=sys.stderr,
)
logger = logging.getLogger(__name__)


def _audit_log_path() -> Path:
    return Path(os.environ.get(
        "ATTENDANCE_AUDIT_LOG_PATH",
        str(Path(__file__).parent.parent.parent / "attendance_audit_log.jsonl"),
    ))


def _already_run(report_date: str) -> bool:
    path = _audit_log_path()
    if not path.exists():
        return False
    with open(path, encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                entry = json.loads(line)
                if entry.get("action") == "daily_notification_run" and entry.get("report_date") == report_date:
                    return True
            except (json.JSONDecodeError, TypeError):
                continue
    return False


def _append_audit(
    action: str,
    report_date: str,
    employee_count: int,
    notifications_sent: int,
    failures: int,
    status: str = "ok",
) -> None:
    path = _audit_log_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    entry = {
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "action": action,
        "report_date": report_date,
        "employee_count": employee_count,
        "notifications_sent": notifications_sent,
        "failures": failures,
        "status": status,
    }
    with open(path, "a", encoding="utf-8") as f:
        f.write(json.dumps(entry) + "\n")


def run(*, report_date: str | None = None) -> None:
    """
    Execute the daily notification pipeline.

    Parameters
    ----------
    report_date : str, optional
        ISO date string (YYYY-MM-DD) for the target day. Defaults to yesterday.
    """
    target = date.fromisoformat(report_date) if report_date else (date.today() - timedelta(days=1))
    report_date_iso = target.isoformat()

    logger.info("Daily notification run for %s", report_date_iso)

    # ── Idempotency ────────────────────────────────────────────────────────────
    if _already_run(report_date_iso):
        logger.info("Already ran for %s — skipping", report_date_iso)
        sys.exit(0)

    # ── Step 1: Produce employee summaries ──────────────────────────────────
    try:
        summaries = get_employee_attendance_summary(report_date=report_date_iso)
        logger.info("Got %d employee summaries for %s", len(summaries), report_date_iso)
    except Exception as exc:
        logger.error("Failed to get employee summaries: %s", exc)
        _append_audit(
            action="daily_notification_run",
            report_date=report_date_iso,
            employee_count=0,
            notifications_sent=0,
            failures=1,
            status="failed",
        )
        sys.exit(1)

    # ── Step 2: Send absentee / threshold emails ────────────────────────────
    notifications_sent = 0
    failures = 0
    try:
        recipients = NotificationRecipients.from_env()
        entries, failed_count = send_notifications(summaries, recipients, report_date=report_date_iso)
        notifications_sent = sum(1 for e in entries if e.status == "sent")
        failures = failed_count
        logger.info("Sent %d notifications, %d failures", notifications_sent, failures)
    except Exception as exc:
        logger.error("Failed to send notifications: %s", exc)
        _append_audit(
            action="daily_notification_run",
            report_date=report_date_iso,
            employee_count=len(summaries),
            notifications_sent=notifications_sent,
            failures=failures + 1,
            status="failed",
        )
        sys.exit(1)

    # ── Step 3: Send CEO digest ─────────────────────────────────────────────
    try:
        recipients = NotificationRecipients.from_env()
        entry = send_ceo_daily_digest(summaries, recipients.ceo_email, report_date=report_date_iso)
        if entry.status == "sent":
            notifications_sent += 1
        elif entry.status == "failed":
            failures += 1
        logger.info("CEO digest status: %s", entry.status)
    except Exception as exc:
        logger.error("Failed to send CEO digest: %s", exc)
        _append_audit(
            action="daily_notification_run",
            report_date=report_date_iso,
            employee_count=len(summaries),
            notifications_sent=notifications_sent,
            failures=failures + 1,
            status="failed",
        )
        sys.exit(1)

    # ── Audit log on success ─────────────────────────────────────────────────
    _append_audit(
        action="daily_notification_run",
        report_date=report_date_iso,
        employee_count=len(summaries),
        notifications_sent=notifications_sent,
        failures=failures,
        status="ok",
    )
    logger.info("Daily notification run completed: %d sent, %d failures", notifications_sent, failures)


if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser(description="Daily notification orchestrator")
    parser.add_argument(
        "--date",
        metavar="YYYY-MM-DD",
        help="Report date (default: yesterday)",
    )
    args = parser.parse_args()
    run(report_date=args.date)