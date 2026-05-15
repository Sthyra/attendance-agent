"""Canonical data models for attendance response collection."""
from dataclasses import dataclass
from datetime import datetime
from enum import Enum
from typing import Optional


class ResponseStatus(Enum):
    RECORDED = "recorded"
    DUPLICATE = "duplicate"


@dataclass
class AttendanceResponse:
    employee_id: str
    date: str  # ISO format YYYY-MM-DD
    latitude: Optional[float]
    longitude: Optional[float]
    timestamp: datetime
    status: ResponseStatus

    def to_dict(self) -> dict:
        return {
            "employee_id": self.employee_id,
            "date": self.date,
            "latitude": self.latitude,
            "longitude": self.longitude,
            "timestamp": self.timestamp.isoformat(),
            "status": self.status.value,
        }