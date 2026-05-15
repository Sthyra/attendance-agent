"""EmployeeDataIngester — reads roster from Google Sheets or local .xlsx, emits canonical Employee JSON."""
from __future__ import annotations
import json
import logging
import os
import tempfile
from pathlib import Path
from typing import Optional, Union, Literal

from .models import Employee
from .google_sheets import read_google_sheet
from .excel_parser import read_xlsx

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# PII scoping: output is split into two files to enforce least-privilege
#
#   employee_index.jsonl  — employee_id + date only (public, all agents)
#   employee_pii.jsonl    — name + email + manager_email (restricted access)
#
# This prevents incidental exposure of PII to agents (e.g. ReportGenerator)
# that only need to iterate employee IDs for aggregation.
# ---------------------------------------------------------------------------

_INDEX_PATH_ENV = "EMPLOYEE_INDEX_PATH"
_PII_PATH_ENV = "EMPLOYEE_PII_PATH"


def _default_index_path() -> Path:
    return Path(os.environ.get(
        _INDEX_PATH_ENV,
        str(Path(__file__).parent / "employee_index.jsonl"),
    ))


def _default_pii_path() -> Path:
    return Path(os.environ.get(
        _PII_PATH_ENV,
        str(Path(__file__).parent / "employee_pii.jsonl"),
    ))


# ---------------------------------------------------------------------------
# Canonical column names accepted by from_dict
# ---------------------------------------------------------------------------
_REQUIRED_FIELDS = ["employee_id", "name", "email"]
_OPTIONAL_FIELDS = ["manager_email", "department"]

# Normalise header variations
_COLUMN_ALIASES = {
    "employee id": "employee_id",
    "emp id": "employee_id",
    "emp_id": "employee_id",
    "eid": "employee_id",
    "full name": "name",
    "fullname": "name",
    "email address": "email",
    "e-mail": "email",
    "manager e-mail": "manager_email",
    "mgr email": "manager_email",
    "mgr_email": "manager_email",
    "dept": "department",
    "department name": "department",
}


def _normalise(row: dict) -> dict:
    """Lowercase all keys and resolve aliases so callers always use canonical names."""
    normalised = {}
    for k, v in row.items():
        key = str(k).strip().lower()
        key = _COLUMN_ALIASES.get(key, key)
        # strip value
        normalised[key] = str(v).strip() if v is not None else ""
    return normalised


def _parse_row(row: dict) -> Optional[Employee]:
    """
    Convert a raw row dict to an Employee.
    Returns None and logs a warning if any required field is missing / empty.
    """
    row = _normalise(row)

    missing = [f for f in _REQUIRED_FIELDS if not row.get(f)]
    if missing:
        logger.warning("Skipping row with missing required fields %s: %s", missing, row)
        return None

    return Employee(
        employee_id=row["employee_id"],
        name=row["name"],
        email=row["email"],
        manager_email=row.get("manager_email") or None,
        department=row.get("department") or None,
    )


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------

def run(
    *,
    source: Literal["google_sheet", "xlsx"] = "xlsx",
    spreadsheet_id: Optional[str] = None,
    range_spec: Optional[str] = None,
    credentials_path: Optional[str] = None,
    xlsx_path: Optional[str] = None,
    index_path: Optional[Path] = None,
    pii_path: Optional[Path] = None,
) -> list[dict]:
    """
    Ingest employee records from a roster source and write two scoped output files.

    Output split (least-privilege PII scoping — MOD-23):
    - employee_index.jsonl  — employee_id, date_ingested (no PII)
    - employee_pii.jsonl    — name, email, manager_email, department (restricted access)

    Parameters
    ----------
    source : "google_sheet" or "xlsx"
    spreadsheet_id : Google Sheets spreadsheet ID (required when source="google_sheet")
    range_spec : Sheet range such as "Sheet1!A1:Z999" (required for Google Sheets)
    credentials_path : Path to service-account JSON (defaults to GOOGLE_APPLICATION_CREDENTIALS env var)
    xlsx_path : Local path to .xlsx file (required when source="xlsx")
    index_path : Override path for employee_index.jsonl
    pii_path  : Override path for employee_pii.jsonl

    Returns
    -------
    List[dict] of employee_id + date_ingested (the index — safe for general agents).
    """
    raw_rows: list[dict]
    source_label: str

    if source == "google_sheet":
        spreadsheet_id = spreadsheet_id or os.environ.get("GOOGLE_SHEETS_SPREADSHEET_ID")
        range_spec = range_spec or os.environ.get("GOOGLE_SHEETS_RANGE_SPEC", "Sheet1!A1:Z999")
        credentials_path = credentials_path or os.environ.get("GOOGLE_APPLICATION_CREDENTIALS")

        if not spreadsheet_id:
            raise ValueError("spreadsheet_id is required for Google Sheets source")
        if not range_spec:
            raise ValueError("range_spec is required for Google Sheets source")

        raw_rows, source_label = read_google_sheet(spreadsheet_id, range_spec, credentials_path)

    elif source == "xlsx":
        xlsx_path = xlsx_path or os.environ.get("EMPLOYEE_ROSTER_XLSX_PATH")
        if not xlsx_path:
            raise ValueError("xlsx_path is required for xlsx source (or set EMPLOYEE_ROSTER_XLSX_PATH env var)")
        raw_rows, source_label = read_xlsx(xlsx_path)

    else:
        raise ValueError(f"Unknown source: {source!r}. Use 'google_sheet' or 'xlsx'.")

    logger.info("Ingestion source=%s | rows_read=%d", source_label, len(raw_rows))

    # Deduplicate: last occurrence wins (idempotent — replaces stale entries)
    seen: dict[str, Employee] = {}
    skipped = 0
    for raw in raw_rows:
        emp = _parse_row(raw)
        if emp is None:
            skipped += 1
            continue
        seen[emp.employee_id] = emp

    employees = list(seen.values())
    logger.info(
        "Ingestion complete | source=%s | total=%d | unique=%d | skipped=%d",
        source_label, len(raw_rows), len(employees), skipped,
    )

    # Resolve output paths
    idx_path = index_path or _default_index_path()
    pii_file_path = pii_path or _default_pii_path()

    # Atomic write: write to temp file in same directory, then rename
    # This prevents partial writes if two processes race on ingest
    def _atomic_write(path: Path, lines: list[str]) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", dir=path.parent,
            prefix=".tmp_employee_", suffix=".jsonl", delete=False,
        )
        try:
            with tmp:
                tmp.writelines(lines)
            os.replace(tmp.name, path)
        except Exception:
            Path(tmp.name).unlink(missing_ok=True)
            raise

    from datetime import date, datetime, timezone

    index_lines: list[str] = []
    pii_lines: list[str] = []
    date_ingested = date.today().isoformat()

    for emp in employees:
        # Index: no PII — safe for all agents (scheduler, reporter, etc.)
        idx = json.dumps({
            "employee_id": emp.employee_id,
            "date_ingested": date_ingested,
        })
        index_lines.append(idx + "\n")

        # PII file: name + emails + manager — only given to agents that need it
        pii = json.dumps({
            "employee_id": emp.employee_id,
            "name": emp.name,
            "email": emp.email,
            "manager_email": emp.manager_email,
            "department": emp.department,
            "date_ingested": date_ingested,
        })
        pii_lines.append(pii + "\n")

    _atomic_write(idx_path, index_lines)
    _atomic_write(pii_file_path, pii_lines)

    logger.info(
        "PII scoping: wrote %d entries | index=%s | pii=%s",
        len(employees), idx_path, pii_file_path,
    )

    # Return the index for general use; callers that need name/email must
    # read from the restricted employee_pii.jsonl path explicitly.
    return [{"employee_id": emp.employee_id, "date_ingested": date_ingested} for emp in employees]