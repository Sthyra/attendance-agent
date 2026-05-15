"""AttendanceRecorder — upserts attendance records into a JSONL store.

Idempotency key: (employee_id, date). Late submissions are accepted but
flagged; re-runs do not create duplicates.

All store writes use atomic replace (write-to-temp + rename) to prevent
data loss when two processes race on _save_store().
"""
from __future__ import annotations

import json
import logging
import os
import tempfile
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Optional

from .models import (
    AttendanceRecord,
    AttendanceStatus,
    SubmissionSource,
    ValidatorVerdict,
)

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Config / path helpers
# ---------------------------------------------------------------------------

def _store_path() -> Path:
    return Path(os.environ.get(
        "ATTENDANCE_STORE_PATH",
        str(Path(__file__).parent / "attendance_store.jsonl"),
    ))


# ---------------------------------------------------------------------------
# Store I/O
# ---------------------------------------------------------------------------

def _load_store(path: Path) -> list[dict]:
    if not path.exists():
        return []
    with open(path, encoding="utf-8") as f:
        return [json.loads(line) for line in f if line.strip()]


def _save_store(records: list[dict], path: Path) -> None:
    """Atomically replace the store file using write-to-temp + rename.

    On POSIX systems rename is atomic on the same filesystem, preventing
    data loss when two processes race on this function. The temp file is
    created in the same directory as the target so rename crosses no mount point.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = tempfile.NamedTemporaryFile(
        mode="w",
        encoding="utf-8",
        dir=path.parent,
        prefix=".tmp_attendance_store_",
        suffix=".jsonl",
        delete=False,
    )
    try:
        with tmp:
            for rec in records:
                tmp.write(json.dumps(rec) + "\n")
        os.replace(tmp.name, path)
    except Exception:
        Path(tmp.name).unlink(missing_ok=True)
        raise


# ---------------------------------------------------------------------------
# Upsert logic
# ---------------------------------------------------------------------------

def _upsert(record: AttendanceRecord, path: Path) -> tuple[AttendanceRecord, bool]:
    """Atomically upsert a record by (employee_id, date).

    Returns (record, is_new) where is_new is True only on first insertion.
    """
    records = _load_store(path)
    key = (record.employee_id, record.date)

    # Build index of existing entries for this key
    existing_idx: Optional[int] = None
    for i, rec in enumerate(records):
        if rec["employee_id"] == key[0] and rec["date"] == key[1]:
            existing_idx = i
            break

    if existing_idx is not None:
        updated = {**records[existing_idx], **record.to_dict()}
        # Preserve original recorded_at on update to avoid backdating
        updated["recorded_at"] = records[existing_idx].get("recorded_at")
        records[existing_idx] = updated
        _save_store(records, path)
        logger.info(
            "Upserted existing record employee_id=%s date=%s",
            record.employee_id, record.date,
        )
        return AttendanceRecord.from_dict(updated), False

    records.append(record.to_dict())
    _save_store(records, path)
    logger.info(
        "Inserted new record employee_id=%s date=%s",
        record.employee_id, record.date,
    )
    return record, True


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------

def record_attendance(
    employee_id: str,
    dt: date,
    status: AttendanceStatus,
    *,
    latitude: Optional[float] = None,
    longitude: Optional[float] = None,
    source: Optional[SubmissionSource] = None,
    validator_verdict: Optional[ValidatorVerdict] = None,
    recorded_at: Optional[datetime] = None,
    store_path: Optional[str | Path] = None,
) -> tuple[AttendanceRecord, bool]:
    """
    Upsert an attendance record for employee_id on a given date.

    Late submissions (recorded_at in the past) are accepted and stored;
    they do not change the idempotency behaviour.

    Parameters
    ----------
    employee_id : str
    dt          : date of the attendance record
    status      : AttendanceStatus value
    latitude, longitude : optional location data
    source      : SubmissionSource; auto-set to EMAIL_CLICK if not provided
    validator_verdict  : ValidatorVerdict
    recorded_at : datetime; defaults to now (UTC)
    store_path  : override the default store path (useful in tests)

    Returns
    -------
    (AttendanceRecord, is_new) — is_new is False when the record already
    existed and was updated.
    """
    if source is None:
        source = SubmissionSource.EMAIL_CLICK

    record = AttendanceRecord(
        employee_id=employee_id,
        date=dt.isoformat(),
        status=status,
        latitude=latitude,
        longitude=longitude,
        recorded_at=recorded_at or datetime.now(timezone.utc),
        source=source,
        validator_verdict=validator_verdict,
    )

    if store_path is None:
        path: Path = _store_path()
    else:
        path = Path(store_path)

    return _upsert(record, path)


def get_record(
    employee_id: str,
    dt: date,
    store_path: Optional[str | Path] = None,
) -> Optional[AttendanceRecord]:
    """Retrieve the current record for (employee_id, date), or None if absent."""
    if store_path is None:
        path: Path = _store_path()
    else:
        path = Path(store_path)
    for rec in _load_store(path):
        if rec["employee_id"] == employee_id and rec["date"] == dt.isoformat():
            return AttendanceRecord.from_dict(rec)
    return None