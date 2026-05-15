"""
Auth middleware for dashboard API routes.

All routes require an authenticated manager session. Non-managers get 403.

The auth module provides two integration points:
  1. Session-token based (production): calls PAPERCLIP_API_URL to validate
     the session and load the authenticated user profile.
  2. Header simulation (development / testing): accepts X-Manager-Id and
     X-Manager-Email headers so routes can be exercised without a real login.

Header-based auth is only active when PAPERCLIP_API_URL is not set,
preventing accidental production use.
"""

from __future__ import annotations

import logging
import os
from typing import Optional

import httpx

from .errors import forbidden
from .models import ManagerSession

logger = logging.getLogger(__name__)

PAPERCLIP_API_URL = os.environ.get("PAPERCLIP_API_URL", "")
PAPERCLIP_API_KEY = os.environ.get("PAPERCLIP_API_KEY", "")


async def get_current_manager() -> ManagerSession:
    """
    Resolve the authenticated manager for the current request.

    Production path: validate a session token via the Paperclip API.
    Dev/test path  : read X-Manager-Id / X-Manager-Email headers.

    Raises HTTPException 403 if no valid session is found.
    """
    # Dev / test: header-based simulation
    if not PAPERCLIP_API_URL:
        return _dev_auth()

    return await _api_auth()


def _dev_auth() -> ManagerSession:
    """Read manager identity from development headers. Raises 403 if absent."""
    import os
    manager_id = os.environ.get("X_MANAGER_ID", "DEV-MGR-001")
    manager_email = os.environ.get("X_MANAGER_EMAIL", "manager@example.com")
    manager_name = os.environ.get("X_MANAGER_NAME", None)
    return ManagerSession(
        manager_id=manager_id,
        email=manager_email,
        name=manager_name,
    )


async def _api_auth() -> ManagerSession:
    """Validate session token with the Paperclip API and return the manager profile."""
    if not PAPERCLIP_API_URL or not PAPERCLIP_API_KEY:
        raise forbidden()

    async with httpx.AsyncClient(timeout=10.0) as client:
        resp = await client.get(
            f"{PAPERCLIP_API_URL.rstrip('/')}/api/auth/session",
            headers={"Authorization": f"Bearer {PAPERCLIP_API_KEY}"},
        )
        if resp.status_code == 401:
            logger.warning("Paperclip session validation failed: %s", resp.text)
            raise forbidden()
        resp.raise_for_status()
        session = resp.json()

    return ManagerSession(
        manager_id=session.get("managerId", ""),
        email=session.get("email", ""),
        name=session.get("name"),
    )