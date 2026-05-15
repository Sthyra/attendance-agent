"""Attendance routes for the manager dashboard API."""

from fastapi import APIRouter, Depends, HTTPException, Query
from datetime import date
from typing import Optional

from ..auth import get_current_manager
from ..errors import forbidden, not_found, bad_request
from ..models import (
    EmployeeDTO,
    AttendanceRecordDTO,
    ManagerSession,
)

router = APIRouter(prefix="/api/attendance", tags=["attendance"])


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _load_pii_employees() -> list[dict]:
    """Load the employee PII store. Returns [] if not yet populated."""
    import os, json
    from pathlib import Path

    path = Path(os.environ.get(
        "EMPLOYEE_PII_PATH",
        str(Path(__file__).parent.parent.parent / "employee_data_ingester" / "employee_pii.jsonl"),
    ))
    if not path.exists():
        return []

    employees = []
    with open(path, encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if line:
                employees.append(json.loads(line))
    return employees


def _load_attendance_records() -> list[dict]:
    """Load the attendance record store."""
    import os, json
    from pathlib import Path

    path = Path(os.environ.get(
        "ATTENDANCE_STORE_PATH",
        str(Path(__file__).parent.parent.parent / "attendance_recorder" / "attendance_store.jsonl"),
    ))
    if not path.exists():
        return []

    records = []
    with open(path, encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if line:
                records.append(json.loads(line))
    return records


def _derive_status(record: dict, check_in_dt: Optional[str]) -> tuple[str, list[str]]:
    """
    Derive dashboard status from an attendance record and its validator output.

    Status mapping:
      - no-record : no record found for (employee_id, date)
      - late      : check-in time > configured time window boundary
      - absent    : geo fence violation OR no valid check-in within window
      - present   : valid check-in within geo fence and time window
    """
    flags: list[str] = []

    validator_verdict = record.get("validator_verdict")

    # Build rule-result flags from raw record fields (stored by validator)
    validator_rules = record.get("validation_rule_results") or []
    for rule in validator_rules:
        if rule.get("verdict") == "FAIL":
            flags.append(rule.get("rule_name", "unknown_rule"))

    if not check_in_dt:
        # No check-in at all → absent
        return "absent", flags

    # Map validator verdict to dashboard status
    if validator_verdict in ("APPROVED", "approved"):
        # Check time boundary for late detection
        # The record's check_in_time is already stored; we compare against
        # the time_window boundary stored in the record metadata (shift_start)
        shift_start_str = record.get("shift_start")
        if shift_start_str:
            from datetime import datetime, timezone
            try:
                shift_start = datetime.fromisoformat(shift_start_str.replace("Z", "+00:00"))
                check_in = datetime.fromisoformat(check_in_dt.replace("Z", "+00:00"))
                # Late if check-in > shift_start + tolerance (30 min default)
                from datetime import timedelta
                late_threshold = shift_start + timedelta(minutes=30)
                if check_in > late_threshold:
                    return "late", flags
            except Exception:
                pass
        return "present", flags

    if validator_verdict in ("REJECTED", "rejected"):
        # Geo fail or time fail → absent
        return "absent", flags

    # PENDING or SKIPPED — treat as no-record for dashboard purposes
    return "absent", flags


# ---------------------------------------------------------------------------
# Routes
# ---------------------------------------------------------------------------

@router.get("/employees")
async def get_employees(
    manager: ManagerSession = Depends(get_current_manager),
) -> list[dict]:
    """
    Return the team roster for the authenticated manager.

    Each employee returns: id, name, department, avatar_initial.
    """
    employees = _load_pii_employees()

    # Filter to employees whose manager_email matches the authenticated manager
    team = [
        emp for emp in employees
        if emp.get("manager_email") == manager.email
    ]

    return [
        EmployeeDTO(
            id=emp["employee_id"],
            name=emp.get("name", ""),
            department=emp.get("department"),
            avatar_initial=(emp.get("name", manager.email) or manager.email)[0].upper(),
        ).to_dict()
        for emp in team
    ]


@router.get("/records")
async def get_records(
    date: date = Query(..., description="Date in YYYY-MM-DD format"),
    teamId: Optional[str] = Query(None, description="Filter to a specific team/department"),
    manager: ManagerSession = Depends(get_current_manager),
) -> list[dict]:
    """
    Per-employee attendance records for the given date and team.

    Returns, per employee: employee_id, name, check_in_time, status,
    validation_flags, note.
    """
    date_str = date.isoformat()

    # Load employees for the manager's team
    employees = _load_pii_employees()
    team = [emp for emp in employees if emp.get("manager_email") == manager.email]
    if teamId:
        team = [emp for emp in team if emp.get("department") == teamId]

    # Load attendance records
    records_store = _load_attendance_records()

    results: list[dict] = []
    for emp in team:
        emp_id = emp["employee_id"]

        # Find record for this employee/date
        matching = [
            rec for rec in records_store
            if rec.get("employee_id") == emp_id and rec.get("date") == date_str
        ]

        if not matching:
            results.append(AttendanceRecordDTO(
                employee_id=emp_id,
                name=emp.get("name", ""),
                check_in_time=None,
                status="no-record",
                validation_flags=[],
                note=None,
            ).to_dict())
            continue

        rec = matching[0]
        check_in = rec.get("recorded_at")
        status, flags = _derive_status(rec, check_in)
        note = rec.get("note") or rec.get("manager_note")

        results.append(AttendanceRecordDTO(
            employee_id=emp_id,
            name=emp.get("name", ""),
            check_in_time=check_in,
            status=status,
            validation_flags=flags,
            note=note,
        ).to_dict())

    return results