"""Local .xlsx parser for reading employee rosters."""
from __future__ import annotations
import logging
from typing import Tuple, List

logger = logging.getLogger(__name__)

MISSING_DEPS_MSG = (
    "openpyxl is required for .xlsx file parsing. "
    "Install with: pip install openpyxl"
)


def read_xlsx(file_path: str) -> tuple[list[dict], str]:
    """
    Read employee rows from a local .xlsx file.

    Expected columns: employee_id, name, email, manager_email, department
    (header row is required; column names are case-insensitive).
    """
    try:
        import openpyxl
    except ImportError:
        raise ImportError(MISSING_DEPS_MSG)

    wb = openpyxl.load_workbook(file_path, read_only=True, data_only=True)
    ws = wb.active

    rows_iter = iter(ws.iter_rows(values_only=True))
    raw_header = next(rows_iter, None)
    if not raw_header:
        return [], f"file://{file_path}"

    header = [str(c).strip().lower() if c is not None else "" for c in raw_header]
    records: List[dict] = []

    for row in rows_iter:
        record = {header[j]: ((row[j] if row[j] is not None else "") if j < len(row) else "") for j in range(len(header))}
        records.append(record)

    wb.close()
    return records, f"file://{file_path}"