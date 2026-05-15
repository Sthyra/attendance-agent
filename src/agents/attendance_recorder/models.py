"""Canonical data models for attendance recording."""
from dataclasses import dataclass, asdict
from datetime import datetime, date
from enum import Enum
from typing import Optional


class AttendanceStatus(Enum):
    PASS = "PASS"
    FAIL = "FAIL"
    FLAGGED = "FLAGGED"
    UNKNOWN = "UNKNOWN"


class SubmissionSource(Enum):
    EMAIL_CLICK = "email_click"
    MANUAL = "manual"
    BULK_IMPORT = "bulk_import"
    API = "api"


class ValidatorVerdict(Enum):
    APPROVED = "approved"
    REJECTED = "rejected"
    PENDING = "pending"
    SKIPPED = "skipped"


@dataclass
class AttendanceRecord:
    employee_id: str
    date: str  # ISO format YYYY-MM-DD
    status: AttendanceStatus
    latitude: Optional[float] = None
    longitude: Optional[float] = None
    recorded_at: Optional[datetime] = None
    source: Optional[SubmissionSource] = None
    validator_verdict: Optional[ValidatorVerdict] = None

    def to_dict(self) -> dict:
        result = {
            "employee_id": self.employee_id,
            "date": self.date,
            "status": self.status.value,
            "latitude": self.latitude,
            "longitude": self.longitude,
            "recorded_at": self.recorded_at.isoformat() if self.recorded_at else None,
            "source": self.source.value if self.source else None,
            "validator_verdict": self.validator_verdict.value if self.validator_verdict else None,
        }
        return result

    @classmethod
    def from_dict(cls, data: dict) -> "AttendanceRecord":
        return cls(
            employee_id=str(data["employee_id"]),
            date=str(data["date"]),
            status=AttendanceStatus(data["status"]),
            latitude=data.get("latitude"),
            longitude=data.get("longitude"),
            recorded_at=datetime.fromisoformat(data["recorded_at"]) if data.get("recorded_at") else None,
            source=SubmissionSource(data["source"]) if data.get("source") else None,
            validator_verdict=ValidatorVerdict(data["validator_verdict"]) if data.get("validator_verdict") else None,
        )