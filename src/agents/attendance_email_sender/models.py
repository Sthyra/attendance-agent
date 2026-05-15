"""Canonical data models for attendance email sender."""
from dataclasses import dataclass
from datetime import datetime
from enum import Enum
from typing import Optional


class SendStatus(Enum):
    SENT = "sent"
    FAILED = "failed"
    SKIPPED = "skipped"


@dataclass
class SendLogEntry:
    employee_id: str
    date: str  # ISO format YYYY-MM-DD
    email: str
    jwt_sub: str
    status: SendStatus
    sent_at: datetime
    error: Optional[str] = None

    def to_dict(self) -> dict:
        return {
            "employee_id": self.employee_id,
            "date": self.date,
            "email": self.email,
            "jwt_sub": self.jwt_sub,
            "status": self.status.value,
            "sent_at": self.sent_at.isoformat(),
            "error": self.error,
        }
