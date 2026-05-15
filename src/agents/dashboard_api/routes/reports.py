"""Report routes for the manager dashboard API."""

from fastapi import APIRouter, Depends

from ..auth import get_current_manager
from ..models import ManagerSession, ReportMetadataDTO

router = APIRouter(prefix="/api/reports", tags=["reports"])


def _load_reports_store() -> list[dict]:
    """Load the ReportGenerator output metadata store.

    The ReportGenerator writes reports to REPORTS_STORE_PATH (env var) or
    <agent_dir>/report_generator/reports_store.jsonl by default.
    """
    import json, os
    from pathlib import Path

    path = Path(os.environ.get(
        "REPORTS_STORE_PATH",
        str(Path(__file__).parent.parent.parent / "report_generator" / "reports_store.jsonl"),
    ))
    if not path.exists():
        return []

    reports = []
    with open(path, encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if line:
                reports.append(json.loads(line))
    return reports


@router.get("/latest")
async def get_latest_report(
    manager: ManagerSession = Depends(get_current_manager),
) -> dict:
    """
    Return metadata for the most recent ReportGenerator output.

    Returns: title, generatedAt, rowCount, downloadUrl (or null).
    Returns structured empty response so the UI can show "no reports yet" state.
    """
    reports = _load_reports_store()

    if not reports:
        return {
            "report": None,
            "available": False,
        }

    # Sort by generated_at descending — most recent first
    def sort_key(r: dict):
        import datetime
        try:
            return datetime.datetime.fromisoformat(r["generated_at"])
        except (KeyError, ValueError):
            return datetime.datetime.min

    reports.sort(key=sort_key, reverse=True)
    latest = reports[0]

    title = latest.get("title") or latest.get("report_type", "Attendance Report")
    return {
        "report": ReportMetadataDTO(
            title=title,
            generated_at=latest.get("generated_at", ""),
            row_count=latest.get("row_count", 0),
            download_url=latest.get("download_url") or latest.get("url"),
        ).to_dict(),
        "available": True,
    }