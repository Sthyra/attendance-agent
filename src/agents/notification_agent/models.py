"""Canonical data models for notification routing."""
from __future__ import annotations

import json
import logging
from dataclasses import dataclass, asdict
from datetime import date, datetime, timezone
from enum import Enum
from pathlib import Path
from typing import Optional

from agents.attendance_recorder.models import AttendanceStatus

logger = logging.getLogger(__name__)


class NotificationType(Enum):
    INDIVIDUAL_ALERT = "individual_alert"
    MANAGER_DIGEST = "manager_digest"
    CEO_DIGEST = "ceo_digest"


class NotificationRecipient(Enum):
    HR = "hr"
    MANAGER = "manager"
    CEO = "ceo"


@dataclass
class NotificationThresholds:
    """Configurable thresholds that trigger notification routing."""
    absent_count_for_hr_alert: int = 3
    absent_count_for_manager_alert: int = 1
    absent_count_for_ceo_digest: int = 5
    late_count_for_hr_alert: int = 5
    late_count_for_manager_alert: int = 2

    @classmethod
    def from_env(cls) -> "NotificationThresholds":
        import os
        return cls(
            absent_count_for_hr_alert=int(os.environ.get("NOTIF_HR_ABSENT_THRESHOLD", "3")),
            absent_count_for_manager_alert=int(os.environ.get("NOTIF_MGR_ABSENT_THRESHOLD", "1")),
            absent_count_for_ceo_digest=int(os.environ.get("NOTIF_CEO_ABSENT_THRESHOLD", "5")),
            late_count_for_hr_alert=int(os.environ.get("NOTIF_HR_LATE_THRESHOLD", "5")),
            late_count_for_manager_alert=int(os.environ.get("NOTIF_MGR_LATE_THRESHOLD", "2")),
        )


@dataclass
class NotificationRecipients:
    hr_email: str
    ceo_email: str
    # Per-department or per-employee manager mapping populated from employee data
    manager_by_dept: dict[str, str]  # dept → manager email
    manager_by_employee_id: dict[str, str]  # emp_id → manager email

    @classmethod
    def from_env(cls) -> "NotificationRecipients":
        import os
        import json
        manager_map: dict[str, str] = {}
        raw = os.environ.get("MANAGER_EMAIL_MAP_JSON", "{}")
        try:
            manager_map = json.loads(raw)
        except (json.JSONDecodeError, TypeError):
            pass
        return cls(
            hr_email=os.environ["HR_EMAIL"],
            ceo_email=os.environ["CEO_EMAIL"],
            manager_by_dept={},
            manager_by_employee_id=manager_map,
        )


@dataclass
class NotificationEntry:
    notification_id: str
    report_date: str  # ISO YYYY-MM-DD
    recipient: str  # email address
    recipient_type: NotificationRecipient
    notification_type: NotificationType
    employee_ids: list[str]
    subject: str
    body: str
    status: str  # "sent", "failed", "skipped_idempotent"
    sent_at: datetime
    error: Optional[str] = None

    def to_dict(self) -> dict:
        return {
            "notification_id": self.notification_id,
            "report_date": self.report_date,
            "recipient": self.recipient,
            "recipient_type": self.notification_type.value,
            "notification_type": self.notification_type.value,
            "employee_ids": self.employee_ids,
            "subject": self.subject,
            "body": self.body,
            "status": self.status,
            "sent_at": self.sent_at.isoformat(),
            "error": self.error,
        }

    @classmethod
    def from_dict(cls, data: dict) -> "NotificationEntry":
        return cls(
            notification_id=str(data["notification_id"]),
            report_date=str(data["report_date"]),
            recipient=str(data["recipient"]),
            recipient_type=NotificationRecipient(data["recipient_type"]),
            notification_type=NotificationType(data["notification_type"]),
            employee_ids=data["employee_ids"],
            subject=str(data["subject"]),
            body=str(data["body"]),
            status=str(data["status"]),
            sent_at=datetime.fromisoformat(data["sent_at"]),
            error=data.get("error"),
        )


@dataclass
class EmployeeAttendanceSummary:
    """Aggregated attendance data for a single employee over a date range."""
    employee_id: str
    name: str
    email: str
    department: str
    manager_email: str
    absent_count: int = 0
    late_count: int = 0
    flagged_count: int = 0
    pass_count: int = 0
    total_days: int = 0

    @property
    def is_absent_streak(self) -> bool:
        return self.absent_count >= 3

    @property
    def is_late_streak(self) -> bool:
        return self.late_count >= 2

    def to_dict(self) -> dict:
        return asdict(self)


# ---------------------------------------------------------------------------
# Notification log — idempotency tracking
# ---------------------------------------------------------------------------

def _log_path() -> Path:
    import os
    return Path(os.environ.get(
        "NOTIFICATION_LOG_PATH",
        str(Path(__file__).parent / "notification_log.jsonl"),
    ))


def _load_notification_log(log_path: Optional[Path] = None) -> list[dict]:
    path = log_path or _log_path()
    if not path.exists():
        return []
    with open(path, encoding="utf-8") as f:
        return [json.loads(line) for line in f if line.strip()]


def already_notified(recipient: str, report_date: str, notification_type: NotificationType, log_path: Optional[Path] = None) -> bool:
    """
    Return True if a 'sent' notification already exists for this
    recipient + report_date + type combination (idempotency key).
    """
    key = f"{recipient}:{report_date}:{notification_type.value}"
    for entry in _load_notification_log(log_path):
        if (f"{entry['recipient']}:{entry['report_date']}:{entry['notification_type']}" == key
                and entry["status"] == "sent"):
            return True
    return False


def append_notification(entry: NotificationEntry, log_path: Optional[Path] = None) -> None:
    """Append one notification entry to the JSONL log."""
    path = log_path or _log_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a", encoding="utf-8") as f:
        f.write(json.dumps(entry.to_dict()) + "\n")


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def make_notification_id(recipient: str, report_date: str, notification_type: NotificationType) -> str:
    """Stable ID string for deduplication across runs."""
    return f"notif-{recipient}-{report_date}-{notification_type.value}"


def attendance_summary_from_records(records: list[dict]) -> list[EmployeeAttendanceSummary]:
    """Derive per-employee summaries from raw attendance_store.jsonl records."""
    by_emp: dict[str, dict] = {}
    for rec in records:
        emp_id = str(rec.get("employee_id", ""))
        if emp_id not in by_emp:
            by_emp[emp_id] = {
                "absent": 0, "late": 0, "flagged": 0, "pass": 0,
                "name": rec.get("name", ""),
                "email": rec.get("email", ""),
                "department": rec.get("department", ""),
                "manager_email": rec.get("manager_email", ""),
            }
        status = rec.get("status", "")
        if status == AttendanceStatus.FAIL.value:
            by_emp[emp_id]["absent"] += 1
        elif status == AttendanceStatus.FLAGGED.value:
            by_emp[emp_id]["flagged"] += 1
        elif status == AttendanceStatus.PASS.value:
            by_emp[emp_id]["pass"] += 1

    summaries = []
    for emp_id, stats in by_emp.items():
        total = sum([stats["absent"], stats["late"], stats["flagged"], stats["pass"]])
        summaries.append(EmployeeAttendanceSummary(
            employee_id=emp_id,
            name=stats["name"],
            email=stats["email"],
            department=stats["department"],
            manager_email=stats["manager_email"],
            absent_count=stats["absent"],
            late_count=stats["late"],
            flagged_count=stats["flagged"],
            pass_count=stats["pass"],
            total_days=total,
        ))
    return summaries