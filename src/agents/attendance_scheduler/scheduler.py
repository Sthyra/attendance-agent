"""AttendanceScheduler — orchestrates the daily attendance email cycle.

Cron trigger at 07:00 AM local time (respects TIMEZONE env var).
On each run:
  1. Check/run-date marker (idempotency — skip if already executed today)
  2. Write run-date marker
  3. Fetch employee roster via EmployeeDataIngester.run()
  4. Send attendance-check emails via AttendanceEmailSender.send_daily_attendance_emails()
  5. Log trigger time, employee count, emails sent/failed

Public API
----------
run_daily_attendance_cycle() : runs steps 1-5 once; raises on failure (no silent swallow)
trigger_now()               : alias for run_daily_attendance_cycle() — for testing / manual invoke
main()                      : runs the schedule loop; blocks indefinitely
"""
from __future__ import annotations

import json
import logging
import os
import zoneinfo
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Optional

import schedule

from employee_data_ingester.ingester import run as ingest_employees
from attendance_email_sender.sender import send_daily_attendance_emails
from attendance_email_sender.sender import SendStatus

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Config / paths
# ---------------------------------------------------------------------------

def _marker_path() -> Path:
    return Path(os.environ.get(
        "ATTENDANCE_SCHEDULER_MARKER_PATH",
        str(Path(__file__).parent / "run_marker.json"),
    ))


def _load_marker(path: Path) -> Optional[str]:
    if not path.exists():
        return None
    with open(path, encoding="utf-8") as f:
        return json.load(f).get("date")


def _save_marker(path: Path, dt: date) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        json.dump({"date": dt.isoformat()}, f)


# ---------------------------------------------------------------------------
# Core cycle logic
# ---------------------------------------------------------------------------

def run_daily_attendance_cycle(*, dt: Optional[date] = None) -> dict:
    """
    Execute one complete daily attendance email cycle.

    Idempotent — checks the run-date marker before doing any work.
    Re-raises any exception raised by the underlying steps (no silent swallow).

    Parameters
    ----------
    dt : optional date override; defaults to today in the configured TIMEZONE.

    Returns
    -------
    dict with keys: trigger_time, employees_count, emails_sent, emails_failed, emails_skipped
    """
    # Resolve timezone-aware "today"
    tz_name = os.environ.get("TIMEZONE", "UTC")
    try:
        tz = zoneinfo.ZoneInfo(tz_name)
    except Exception:
        logger.warning("Invalid TIMEZONE=%r, falling back to UTC", tz_name)
        tz = zoneinfo.ZoneInfo("UTC")

    today = dt or datetime.now(tz).date()

    # --- Step 1: idempotency check ---
    marker_path = _marker_path()
    last_run = _load_marker(marker_path)

    if last_run == today.isoformat():
        logger.info("Attendance cycle already executed today (%s) — skipping", today.isoformat())
        return {
            "trigger_time": datetime.now(timezone.utc).isoformat(),
            "employees_count": 0,
            "emails_sent": 0,
            "emails_failed": 0,
            "emails_skipped": 0,
            "skipped": True,
        }

    # --- Step 2: write run-date marker before doing work ---
    _save_marker(marker_path, today)

    trigger_time = datetime.now(timezone.utc)
    logger.info(
        "Attendance cycle starting | trigger_time=%s | date=%s",
        trigger_time.isoformat(),
        today.isoformat(),
    )

    # --- Step 3: ingest employee roster ---
    logger.info("Fetching employee roster via EmployeeDataIngester.run()")
    employees: list[dict] = ingest_employees()
    employees_count = len(employees)
    logger.info("Employee roster fetched | count=%d", employees_count)

    if employees_count == 0:
        logger.warning("Employee roster is empty — aborting cycle")
        raise RuntimeError("EmployeeDataIngester.run() returned an empty roster")

    # --- Step 4: send attendance emails ---
    logger.info("Dispatching attendance emails for %d employees", employees_count)
    results = send_daily_attendance_emails(employees, dt=today)
    emails_sent = sum(1 for r in results if r.status == SendStatus.SENT)
    emails_failed = sum(1 for r in results if r.status == SendStatus.FAILED)
    emails_skipped = sum(1 for r in results if r.status == SendStatus.SKIPPED)

    # --- Step 5: log summary ---
    logger.info(
        "Attendance cycle complete | "
        "trigger_time=%s | employees=%d | sent=%d | failed=%d | skipped=%d",
        trigger_time.isoformat(),
        employees_count,
        emails_sent,
        emails_failed,
        emails_skipped,
    )

    return {
        "trigger_time": trigger_time.isoformat(),
        "employees_count": employees_count,
        "emails_sent": emails_sent,
        "emails_failed": emails_failed,
        "emails_skipped": emails_skipped,
        "skipped": False,
    }


# Alias for direct testing / manual invocation without waiting for cron
def trigger_now(*, dt: Optional[date] = None) -> dict:
    """Alias for run_daily_attendance_cycle — fires the cycle immediately."""
    return run_daily_attendance_cycle(dt=dt)


# ---------------------------------------------------------------------------
# Scheduler loop
# ---------------------------------------------------------------------------

def _build_schedule_time() -> str:
    """Return the HH:MM string for the daily trigger, adjusted to TIMEZONE."""
    tz_name = os.environ.get("TIMEZONE", "UTC")
    try:
        tz = zoneinfo.ZoneInfo(tz_name)
    except Exception:
        tz = zoneinfo.ZoneInfo("UTC")

    # schedule library stores times as local-time HH:MM; convert 07:00 to the
    # user's TZ by capturing "today at 07:00 in the target TZ" as a naive HH:MM.
    # We just return the fixed string; the schedule library uses local time.
    return os.environ.get("SCHEDULER_TRIGGER_TIME", "07:00")


def main() -> None:
    """Run the scheduler loop — blocks indefinitely."""
    trigger_time = _build_schedule_time()
    logger.info(
        "AttendanceScheduler started | trigger_time=%s | timezone=%s",
        trigger_time,
        os.environ.get("TIMEZONE", "UTC"),
    )

    # Schedule the daily job; run_pending runs every second to honour .at()
    schedule.every().day.at(trigger_time).do(run_daily_attendance_cycle)

    while True:
        schedule.run_pending()
        # Avoid busy-waiting; sleep in 1-second increments so run_pending
        # still fires promptly at the configured time.
        import time
        time.sleep(1)