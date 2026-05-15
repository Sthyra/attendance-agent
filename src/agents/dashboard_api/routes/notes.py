"""Note routes — create, update, and delete manager notes on attendance records."""

from typing import Optional
from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel

from ..auth import get_current_manager
from ..errors import not_found, bad_request
from ..models import ManagerSession

router = APIRouter(prefix="/api/attendance", tags=["notes"])


class NoteBody(BaseModel):
    reason: str


def _load_attendance_records() -> list[dict]:
    import json, os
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


def _save_attendance_records(records: list[dict]) -> None:
    import json, os, tempfile
    from pathlib import Path

    path = Path(os.environ.get(
        "ATTENDANCE_STORE_PATH",
        str(Path(__file__).parent.parent.parent / "attendance_recorder" / "attendance_store.jsonl"),
    ))

    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = tempfile.NamedTemporaryFile(
        mode="w", encoding="utf-8", dir=path.parent,
        prefix=".tmp_attendance_store_", suffix=".jsonl", delete=False,
    )
    try:
        with tmp:
            for rec in records:
                tmp.write(json.dumps(rec) + "\n")
        os.replace(tmp.name, path)
    except Exception:
        Path(tmp.name).unlink(missing_ok=True)
        raise


def _resolve_record(record_id: str) -> tuple[Optional[dict], list[dict]]:
    """
    Locate a record by record_id.

    record_id format: {employee_id}:{date}   e.g.  E001:2026-05-13

    Returns (record, full_store) or (None, full_store).
    Raises 404 if the format is valid but no record exists.
    """
    parts = record_id.split(":")
    if len(parts) != 2:
        raise bad_request(
            f"Invalid record_id format '{record_id}'. Expected {{employee_id}}:{{date}} (e.g. E001:2026-05-13)."
        )

    employee_id, date_str = parts[0], parts[1]

    store = _load_attendance_records()

    for rec in store:
        if rec.get("employee_id") == employee_id and rec.get("date") == date_str:
            return rec, store

    return None, store


@router.post("/{record_id}/note")
async def upsert_note(
    record_id: str,
    body: NoteBody,
    manager: ManagerSession = Depends(get_current_manager),
) -> dict:
    """
    Create or update a manager note on an attendance record.

    The note is stored directly on the record in the attendance store.
    Reason may be up to 500 characters.
    """
    if not body.reason.strip():
        raise bad_request("reason cannot be empty")

    if len(body.reason) > 500:
        raise bad_request("reason cannot exceed 500 characters")

    record, store = _resolve_record(record_id)

    if record is None:
        raise not_found(f"No attendance record found for '{record_id}'")

    # Update or add the note field
    record["note"] = body.reason.strip()
    record["note_manager_id"] = manager.manager_id
    record["note_updated_at"] = __import__("datetime").datetime.utcnow().isoformat()

    _save_attendance_records(store)

    return {"status": "ok", "record_id": record_id, "note": body.reason.strip()}


@router.delete("/{record_id}/note")
async def delete_note(
    record_id: str,
    manager: ManagerSession = Depends(get_current_manager),
) -> dict:
    """
    Remove the manager note from an attendance record.
    """
    record, store = _resolve_record(record_id)

    if record is None:
        raise not_found(f"No attendance record found for '{record_id}'")

    record.pop("note", None)
    record.pop("note_manager_id", None)
    record.pop("note_updated_at", None)

    _save_attendance_records(store)

    return {"status": "ok", "record_id": record_id, "note": None}