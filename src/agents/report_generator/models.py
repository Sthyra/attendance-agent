"""Canonical data models for report generation."""

from dataclasses import dataclass, field, asdict
from datetime import date, datetime
from enum import Enum
from typing import Optional


class ReportType(Enum):
    DAILY = "daily"
    WEEKLY = "weekly"
    MONTHLY = "monthly"


class ReportFormat(Enum):
    HTML_EMAIL = "html_email"
    PDF = "pdf"


class AggregationScope(Enum):
    COMPANY_WIDE = "company_wide"
    DEPARTMENT = "department"
    TEAM = "team"


class AttendanceStatus(Enum):
    PASS = "PASS"
    FAIL = "FAIL"
    FLAGGED = "FLAGGED"
    UNKNOWN = "UNKNOWN"


# ---------------------------------------------------------------------------
# Report row
# ---------------------------------------------------------------------------

@dataclass
class AttendanceRow:
    employee_id: str
    name: str
    department: Optional[str]
    date: str
    status: AttendanceStatus
    latitude: Optional[float] = None
    longitude: Optional[float] = None

    def to_dict(self) -> dict:
        return {
            "employee_id": self.employee_id,
            "name": self.name,
            "department": self.department,
            "date": self.date,
            "status": self.status.value,
            "latitude": self.latitude,
            "longitude": self.longitude,
        }


# ---------------------------------------------------------------------------
# Department summary
# ---------------------------------------------------------------------------

@dataclass
class DepartmentSummary:
    department: str
    total: int
    present: int
    absent: int
    flagged: int
    attendance_rate: float

    def to_dict(self) -> dict:
        return asdict(self)


# ---------------------------------------------------------------------------
# Complete report payload
# ---------------------------------------------------------------------------

@dataclass
class Report:
    id: str
    type: ReportType
    scope: AggregationScope
    department: Optional[str]
    start_date: str
    end_date: str
    generated_at: datetime
    generation_time_ms: float
    rows: list[AttendanceRow]
    employee_count: int
    row_count: int
    department_summaries: list[DepartmentSummary]
    company_attendance_rate: float

    def to_dict(self) -> dict:
        return {
            "id": self.id,
            "type": self.type.value,
            "scope": self.scope.value,
            "department": self.department,
            "start_date": self.start_date,
            "end_date": self.end_date,
            "generated_at": self.generated_at.isoformat(),
            "generation_time_ms": self.generation_time_ms,
            "employee_count": self.employee_count,
            "row_count": self.row_count,
            "department_summaries": [s.to_dict() for s in self.department_summaries],
            "company_attendance_rate": self.company_attendance_rate,
        }