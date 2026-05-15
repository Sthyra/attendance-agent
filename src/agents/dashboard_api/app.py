"""
Dashboard API — FastAPI app for the manager attendance dashboard.

All routes require an authenticated manager session.

Routes:
  GET  /api/attendance/employees       — team roster
  GET  /api/attendance/records        — per-employee attendance (date, teamId query params)
  POST /api/attendance/:recordId/note — create/update note
  DELETE /api/attendance/:recordId/note — remove note
  GET  /api/reports/latest             — most recent report metadata
  GET  /                              — dashboard UI (serves index.html)
  GET  /static/...                    — static assets

Start:
  uvicorn dashboard_api.app:app --reload --port 8000

Environment variables:
  PAPERCLIP_API_URL  — Paperclip API base (triggers real session auth)
  PAPERCLIP_API_KEY  — Bearer token for Paperclip API calls
  EMPLOYEE_PII_PATH  — path to employee_pii.jsonl (default: ingester dir)
  ATTENDANCE_STORE_PATH — path to attendance_store.jsonl (default: recorder dir)
  REPORTS_STORE_PATH — path to reports_store.jsonl (default: generator dir)
"""

import os
from pathlib import Path
from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.staticfiles import StaticFiles

from .routes import attendance, notes, reports

_app_root = Path(__file__).parent
_ui_root   = _app_root.parent / "dashboard_ui"
_static_root = _ui_root / "static"

app = FastAPI(
    title="Manager Attendance Dashboard API",
    version="1.0.0",
    description="API for the manager attendance dashboard, wired to ReportGenerator and AttendanceValidator.",
)

# Allow browser-based dev clients (dashboard UI)
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

app.include_router(attendance.router)
app.include_router(notes.router)
app.include_router(reports.router)

# Serve dashboard UI and static assets
if _static_root.exists():
    app.mount("/static", StaticFiles(directory=str(_static_root)), name="static")

@app.get("/")
async def dashboard_ui():
    """Serve the dashboard HTML page."""
    index_path = _ui_root / "index.html"
    if index_path.exists():
        from fastapi.responses import FileResponse
        return FileResponse(str(index_path))
    return {"error": "Dashboard UI not found. Run the ingester and recorder agents first."}

@app.get("/health")
async def health():
    return {"status": "ok"}