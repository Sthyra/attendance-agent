"""Google Sheets API client for reading employee rosters."""
from __future__ import annotations
import logging
from typing import Optional, Tuple, List

logger = logging.getLogger(__name__)

MISSING_DEPS_MSG = (
    "google-api-python-client and google-auth are required for Sheets ingestion. "
    "Install with: pip install google-api-python-client google-auth"
)


def read_google_sheet(
    spreadsheet_id: str,
    range_spec: str,
    credentials_path: Optional[str] = None,
) -> Tuple[List[dict], str]:
    """
    Read employee rows from a Google Sheets spreadsheet.

    Returns (rows, source) where rows is a list of dicts with keys:
    employee_id, name, email, manager_email, department.
    """
    try:
        from googleapiclient.discovery import build
        from google.auth import load_credentials_from_file
    except ImportError:
        raise ImportError(MISSING_DEPS_MSG)

    creds = load_credentials_from_file(credentials_path)[0] if credentials_path else None
    service = build("sheets", "v4", credentials=creds)
    sheet = service.spreadsheets()

    result = sheet.values().get(spreadsheetId=spreadsheet_id, range=range_spec).execute()
    values: List[List[str]] = result.get("values", [])

    if not values:
        return [], f"gs://{spreadsheet_id}/{range_spec}"

    header = [c.strip().lower() for c in values[0]]
    rows: list[dict] = []
    for i, row in enumerate(values[1:], start=2):
        record = {header[j]: (row[j] if j < len(row) else "") for j in range(len(header))}
        rows.append(record)

    source = f"gs://{spreadsheet_id}/{range_spec}"
    return rows, source