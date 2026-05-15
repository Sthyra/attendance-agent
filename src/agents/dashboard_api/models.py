"""Dashboard API request/response models."""

from dataclasses import dataclass, asdict, field
from datetime import datetime
from typing import Optional


# ---------------------------------------------------------------------------
# Manager session (populated by auth middleware)
# ---------------------------------------------------------------------------

@dataclass
class ManagerSession:
    """Authenticated manager identity — injected by get_current_manager()."""
    manager_id: str
    email: str
    name: Optional[str] = None

    @property
    def avatar_initial(self) -> str:
        return (self.name or self.email)[0].upper() if (self.name or self.email) else "?"


# ---------------------------------------------------------------------------
# Employee roster
# ---------------------------------------------------------------------------

@dataclass
class EmployeeDTO:
    """GET /api/attendance/employees — team roster for the authenticated manager."""
    id: str
    name: str
    department: Optional[str]
    avatar_initial: str

    def to_dict(self) -> dict:
        return asdict(self)


# ---------------------------------------------------------------------------
# Attendance record
# ---------------------------------------------------------------------------

@dataclass
class AttendanceRecordDTO:
    """
    GET /api/attendance/records — per-employee attendance record.

    Status is derived from AttendanceValidator output:
      - present  : PASS verdict (valid geo + time check-in)
      - late     : PASS verdict but check-in > time window boundary
      - absent   : FAIL verdict (geo fence violation OR no valid check-in)
      - no-record: no attendance record found for (employee_id, date)
    """
    employee_id: str
    name: str
    check_in_time: Optional[str]  # ISO datetime or None
    status: str  # present | absent | late | no-record
    validation_flags: list[str]   # human-readable rule failure labels
    note: Optional[str]

    def to_dict(self) -> dict:
        return asdict(self)


# ---------------------------------------------------------------------------
# Note
# ---------------------------------------------------------------------------

@dataclass
class NoteBody:
    """POST /api/attendance/:recordId/note — request body."""
    reason: str


# ---------------------------------------------------------------------------
# Report metadata
# ---------------------------------------------------------------------------

@dataclass
class ReportMetadataDTO:
    """GET /api/reports/latest — most recent ReportGenerator output metadata."""
    title: str
    generated_at: str  # ISO datetime
    row_count: int
    download_url: Optional[str] = None

    def to_dict(self) -> dict:
        return {
            "title": self.title,
            "generatedAt": self.generated_at,
            "rowCount": self.row_count,
            "downloadUrl": self.download_url,
        }