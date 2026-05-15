"""Tests for dashboard API routes."""
import json
import os
import tempfile
from pathlib import Path

import pytest

_temp_dir = tempfile.mkdtemp()

os.environ.setdefault("EMPLOYEE_PII_PATH", str(Path(_temp_dir) / "employees.jsonl"))
os.environ.setdefault("ATTENDANCE_STORE_PATH", str(Path(_temp_dir) / "records.jsonl"))
os.environ.setdefault("REPORTS_STORE_PATH", str(Path(_temp_dir) / "reports.jsonl"))
# Dev mode auth: clear PAPERCLIP_API_URL so _dev_auth() path is used,
# then inject manager identity via headers.
os.environ.pop("PAPERCLIP_API_URL", None)


@pytest.fixture
def client():
    import sys
    sys.path.insert(0, str(Path(__file__).parent.parent.parent))
    # Patch module-level vars so get_current_manager() hits _dev_auth()
    from agents.dashboard_api import auth
    auth.PAPERCLIP_API_URL = ""
    auth.PAPERCLIP_API_KEY = ""
    # Set dev-mode manager identity
    os.environ.setdefault("X_MANAGER_ID", "DEV-MGR-001")
    os.environ.setdefault("X_MANAGER_EMAIL", "manager@example.com")

    from agents.dashboard_api.app import app
    from httpx import ASGITransport, AsyncClient
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://test")


# ---------------------------------------------------------------------------
# Attendance records
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_get_records_no_employees(client):
    """No employees ingested yet → empty list."""
    resp = await client.get("/api/attendance/records?date=2026-05-13")
    assert resp.status_code == 200
    assert resp.json() == []


@pytest.mark.asyncio
async def test_get_employees_empty(client):
    """No employees yet → empty team."""
    resp = await client.get("/api/attendance/employees")
    assert resp.status_code == 200
    assert resp.json() == []


# ---------------------------------------------------------------------------
# Notes CRUD
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_note_record_not_found(client):
    """Note on nonexistent record → 404."""
    resp = await client.post(
        "/api/attendance/E999:2026-05-13/note",
        json={"reason": "Sick day"},
    )
    assert resp.status_code == 404


@pytest.mark.asyncio
async def test_note_bad_record_id_format(client):
    """Invalid record_id format → 400."""
    resp = await client.post(
        "/api/attendance/bad-format/note",
        json={"reason": "Sick day"},
    )
    assert resp.status_code == 400


@pytest.mark.asyncio
async def test_note_empty_reason(client):
    """Empty reason → 400."""
    resp = await client.post(
        "/api/attendance/E001:2026-05-13/note",
        json={"reason": "   "},
    )
    assert resp.status_code == 400


# ---------------------------------------------------------------------------
# Health
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_health(client):
    resp = await client.get("/health")
    assert resp.status_code == 200
    assert resp.json() == {"status": "ok"}


# ---------------------------------------------------------------------------
# Reports
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_reports_empty(client):
    """No reports generated → structured empty response."""
    resp = await client.get("/api/reports/latest")
    assert resp.status_code == 200
    data = resp.json()
    assert data["available"] is False
    assert data["report"] is None