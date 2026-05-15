"""AttendanceResponseCollector — receives link clicks, validates JWT, records responses."""
from __future__ import annotations

import json
import logging
import os
import uuid
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Optional, Union

import jwt
from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.responses import JSONResponse, RedirectResponse
from pydantic import BaseModel
from slowapi import Limiter
from slowapi.errors import RateLimitExceeded
from slowapi.util import get_remote_address
from starlette.middleware.base import BaseHTTPMiddleware

from .models import AttendanceResponse, ResponseStatus

# Lazy import to avoid circular dependency; recorder lives in a sibling package
import importlib
_attendance_recorder = None

# AttendanceValidator — imported lazily so collector starts without it
_validator = None


def _get_validator():
    global _validator
    if _validator is not None:
        return _validator
    try:
        from attendance_validator import AttendanceValidator
        from attendance_validator.models import (
            AttendanceValidatorConfig,
            GeoRuleConfig,
            TimeWindowRuleConfig,
        )

        geo_lat = float(os.environ.get("VALIDATOR_GEO_LAT", "0"))
        geo_lon = float(os.environ.get("VALIDATOR_GEO_LON", "0"))
        geo_radius = float(os.environ.get("VALIDATOR_GEO_RADIUS_M", "500"))
        time_tolerance = int(os.environ.get("VALIDATOR_TIME_TOLERANCE_MIN", "30"))
        shift_hour = int(os.environ.get("VALIDATOR_SHIFT_START_HOUR", "9"))
        shift_min = int(os.environ.get("VALIDATOR_SHIFT_START_MINUTE", "0"))
        flag_late = int(os.environ.get("VALIDATOR_FLAG_LATE_MINUTES", "240"))

        config = AttendanceValidatorConfig(
            geo=GeoRuleConfig(
                name="geo_fence",
                office_lat=geo_lat,
                office_lon=geo_lon,
                radius_m=geo_radius,
            ),
            time_window=TimeWindowRuleConfig(
                name="time_window",
                tolerance_min=time_tolerance,
                shift_start_hour=shift_hour,
                shift_start_minute=shift_min,
            ),
            flag_late_submissions_minutes=flag_late,
        )
        _validator = AttendanceValidator(config)
        logger.info(
            "[AttendanceValidator] initialized geo_fence(radius=%sm office=(%.6f,%.6f)) "
            "time_window(tolerance=%smin shift=%02d:%02d) flag_late=%smin",
            geo_radius, geo_lat, geo_lon,
            time_tolerance, shift_hour, shift_min, flag_late,
        )
        return _validator
    except Exception as exc:
        logger.warning("[AttendanceValidator] failed to initialize: %s — validation disabled", exc)
        _validator = False  # sentinel: disabled
        return None


def _get_recorder():
    global _attendance_recorder
    if _attendance_recorder is None:
        try:
            _attendance_recorder = importlib.import_module("attendance_recorder.recorder")
        except ImportError:
            _attendance_recorder = False
    return _attendance_recorder


logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Rate limiting (slowapi)
# ---------------------------------------------------------------------------

limiter = Limiter(key_func=get_remote_address)
_app_state_limiter = limiter  # accessible for tests via monkeypatch


class XRequestIDMiddleware(BaseHTTPMiddleware):
    """Inject X-Request-ID into every response for audit trail correlation."""

    async def dispatch(self, request: Request, call_next):
        request_id = request.headers.get("X-Request-ID") or str(uuid.uuid4())
        response = await call_next(request)
        response.headers["X-Request-ID"] = request_id
        return response


app = FastAPI(title="AttendanceResponseCollector")
app.state.limiter = limiter
app.add_middleware(XRequestIDMiddleware)


def _rate_limit_exceeded_handler(request: Request, exc: RateLimitExceeded) -> JSONResponse:
    """Add Retry-After header so clients know when to retry."""
    retry_after = getattr(exc, "retry_after", 60)
    return JSONResponse(
        {"error": "rate_limit_exceeded", "detail": exc.detail},
        status_code=429,
        headers={"Retry-After": str(retry_after)},
    )


app.add_exception_handler(RateLimitExceeded, _rate_limit_exceeded_handler)


def _response_log_path() -> Path:
    return Path(os.environ.get(
        "ATTENDANCE_RESPONSE_LOG_PATH",
        str(Path(__file__).parent / "response_log.jsonl"),
    ))


def _used_tokens_path() -> Path:
    return Path(os.environ.get(
        "USED_TOKENS_PATH",
        str(Path(__file__).parent / "used_tokens.jsonl"),
    ))


# ---------------------------------------------------------------------------
# JWT validation
# ---------------------------------------------------------------------------

def _is_jti_used(jti: str) -> bool:
    """Return True if the jti already appears in the used_tokens log."""
    path = _used_tokens_path()
    if not path.exists():
        return False
    try:
        with open(path, encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                entry = json.loads(line)
                if entry.get("jti") == jti:
                    return True
    except (json.JSONDecodeError, OSError):
        pass
    return False


def _mark_jti_used(jti: str, employee_id: str, dt: date, token: str) -> None:
    """Mark a JTI as used by appending a line to the used-tokens log."""
    path = _used_tokens_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    entry = {
        "jti": jti,
        "employee_id": employee_id,
        "date": dt.isoformat(),
        "token": token,
        "marked_at": datetime.now(timezone.utc).isoformat(),
    }
    with open(path, "a", encoding="utf-8") as f:
        f.write(json.dumps(entry) + "\n")


def decode_token(token: str, public_key: str) -> dict:
    """
    Decode and validate an RS256-signed JWT.

    Raises HTTPException 401 on expiry, replay (jti already used), or invalid signature.
    All decode attempts are logged with process ID and outcome for forensics.
    """
    pid = os.getpid()
    try:
        payload = jwt.decode(token, public_key, algorithms=["RS256"])
        jti = payload.get("jti")
        if jti and _is_jti_used(jti):
            logger.warning("[JWT decode] pid=%d outcome=REPLAYED jti=%s", pid, jti)
            raise HTTPException(status_code=401, detail="Token has already been used")
        # JTI is NOT marked used here — that happens only in _append_response
        # after the attendance record is confirmed written. This allows step-1
        # redirect and the subsequent step-2 cookie-based call to both decode
        # the same JTI without triggering REPLAYED.
        logger.info("[JWT decode] pid=%d outcome=VALID jti=%s sub=%s", pid, jti, payload.get("sub"))
        return payload
    except jwt.ExpiredSignatureError:
        logger.warning("[JWT decode] pid=%d outcome=EXPIRED", pid)
        raise HTTPException(status_code=401, detail="Token has expired")
    except jwt.InvalidTokenError as e:
        logger.warning("[JWT decode] pid=%d outcome=INVALID error=%s", pid, e)
        raise HTTPException(status_code=401, detail="Invalid token")


# ---------------------------------------------------------------------------
# Idempotency
# ---------------------------------------------------------------------------

def _load_log(path: Path) -> list[dict]:
    if not path.exists():
        return []
    with open(path, encoding="utf-8") as f:
        return [json.loads(line) for line in f if line.strip()]


def _is_duplicate(employee_id: str, dt: date, path: Path) -> bool:
    key = f"{employee_id}:{dt.isoformat()}"
    for entry in _load_log(path):
        if f"{entry['employee_id']}:{entry['date']}" == key:
            return True
    return False


def _append_response(resp: AttendanceResponse, path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a", encoding="utf-8") as f:
        f.write(json.dumps(resp.to_dict()) + "\n")


# ---------------------------------------------------------------------------
# Request/Response models
# ---------------------------------------------------------------------------

class ClickResponse(BaseModel):
    employee_id: str
    date: str
    status: str


# ---------------------------------------------------------------------------
# HTTPS enforcement + token cookie helpers
# ---------------------------------------------------------------------------

TOKEN_COOKIE = "attendance_token"
TOKEN_TTL_SECONDS = 300  # 5 minutes — short-lived session after link click


class HTTPSEnforcementMiddleware(BaseHTTPMiddleware):
    """Reject non-HTTPS requests in production to prevent token leakage (MOD-26)."""

    async def dispatch(self, request: Request, call_next):
        if os.environ.get("ENFORCE_HTTPS", "true").lower() != "true":
            return await call_next(request)
        if request.url.scheme == "http":
            host = request.headers.get("host", "").split(":")[0]
            # Allow loopback for local development
            if not host.startswith("127.") and not host.startswith("localhost"):
                return JSONResponse(
                    {"error": "https_required", "detail": "This endpoint requires HTTPS"},
                    status_code=403,
                    headers={"Strict-Transport-Security": "max-age=31536000; includeSubDomains"},
                )
        return await call_next(request)


app.add_middleware(HTTPSEnforcementMiddleware)


def _employee_id_key(request: Request) -> str:
    """Rate-limit key based on the employee_id query parameter."""
    return request.query_params.get("employee_id", "unknown")


@app.get("/attend", response_model=None)
@limiter.limit("10/minute")  # per-IP rate limit
@limiter.limit("3/hour", key_func=_employee_id_key)  # per-employee_id rate limit
def record_attendance(
    request: Request,
    token: Optional[str] = Query(default=None, description="JWT signed by AttendanceEmailSender"),
    lat: float = Query(..., description="Latitude of click location"),
    lon: float = Query(..., description="Longitude of click location"),
    ts: str = Query(..., description="ISO 8601 timestamp of click"),
    employee_id: str = Query(..., description="Employee ID (validated against JWT sub claim)"),
) -> Union[ClickResponse, RedirectResponse]:
    """
    Record a link click from an attendance confirmation email.

    Flow:
    1. If JWT is in the query string and no attendance_token cookie is present,
       validate the JWT, set an HttpOnly SameSite=Lax Secure cookie, and redirect
       to a clean URL (no token in query string).  The cookie holds the validated JWT.
    2. Subsequent calls (with the cookie) use the cookie value for authentication,
       skipping re-validation of the query-string token.

    Enforces one response per employee per day via an idempotency key of
    employee_id + date. If the employee has already responded for this
    date, returns 200 with status "duplicate" without creating a new log entry.
    """
    public_key: str
    try:
        public_key = os.environ["JWT_VERIFICATION_KEY"]
    except KeyError:
        raise HTTPException(status_code=500, detail="JWT_VERIFICATION_KEY environment variable is not set")

    cookies = request.cookies
    cookie_token = cookies.get(TOKEN_COOKIE)

    if token is not None and cookie_token is None:
        # First click: validate JWT from query string, set cookie, redirect clean
        payload = decode_token(token, public_key)
        jwt_employee_id = payload.get("sub")
        if jwt_employee_id and jwt_employee_id != employee_id:
            raise HTTPException(status_code=403, detail="employee_id mismatch")

        redirect_url = str(request.url.remove_query_params("token"))
        redirect_response = RedirectResponse(url=redirect_url, status_code=303)
        redirect_response.set_cookie(
            key=TOKEN_COOKIE,
            value=token,
            max_age=TOKEN_TTL_SECONDS,
            httponly=True,
            secure=True,
            samesite="lax",
        )
        return redirect_response

    elif cookie_token is None:
        # No token in query string and no cookie — auth failure
        raise HTTPException(status_code=401, detail="Missing authentication token or cookie")

    # Subsequent call: use cookie-based session (already validated at redirect time)
    payload = decode_token(cookie_token, public_key)
    jwt_employee_id = payload.get("sub")
    if jwt_employee_id and jwt_employee_id != employee_id:
        raise HTTPException(status_code=403, detail="employee_id mismatch")

    try:
        click_dt = datetime.fromisoformat(ts)
    except ValueError:
        raise HTTPException(status_code=400, detail=f"Invalid ts format: {ts!r}")

    dt = click_dt.astimezone(timezone.utc).date()

    log_path = _response_log_path()
    if _is_duplicate(employee_id, dt, log_path):
        logger.info("Duplicate response ignored for employee_id=%s date=%s", employee_id, dt.isoformat())
        return ClickResponse(
            employee_id=employee_id,
            date=dt.isoformat(),
            status=ResponseStatus.DUPLICATE.value,
        )

    resp = AttendanceResponse(
        employee_id=employee_id,
        date=dt.isoformat(),
        latitude=lat,
        longitude=lon,
        timestamp=click_dt,
        status=ResponseStatus.RECORDED,
    )

    _append_response(resp, log_path)

    # Mark JTI used only after the response is confirmed written.
    # This allows both step-1 (redirect, JTI decoded here) and step-2
    # (cookie re-validation, same JTI decoded again) to succeed.
    jti = payload.get("jti")
    if jti:
        _mark_jti_used(
            jti,
            payload.get("sub", ""),
            datetime.now(timezone.utc).date(),
            cookie_token,
        )

    logger.info(
        "Attendance recorded employee_id=%s date=%s lat=%.4f lon=%.4f",
        employee_id, dt.isoformat(), lat, lon,
    )

    # Run AttendanceValidator to get geo + time verdict
    validator_verdict = None
    validator_log = None
    v = _get_validator()
    if v:
        try:
            validation = v.validate_from_response(
                submission_dt=click_dt,
                employee_lat=lat,
                employee_lon=lon,
            )
            validator_verdict_map = {
                "PASS": recorder.ValidatorVerdict.APPROVED,
                "FAIL": recorder.ValidatorVerdict.REJECTED,
                "FLAGGED": recorder.ValidatorVerdict.PENDING,
            }
            validator_verdict = validator_verdict_map.get(validation.verdict.value)
            validator_log = validation.log_summary
            logger.info(
                "[AttendanceValidator] employee_id=%s verdict=%s log=%s",
                employee_id, validation.verdict.value, validator_log,
            )
        except Exception as exc:
            logger.error("[AttendanceValidator] validation failed: %s", exc)

    recorder = _get_recorder()
    if recorder and recorder != False:
        try:
            from attendance_recorder.models import AttendanceStatus

            # Map validator verdict to AttendanceStatus
            status_map = {
                recorder.ValidatorVerdict.APPROVED: AttendanceStatus.PASS,
                recorder.ValidatorVerdict.REJECTED: AttendanceStatus.FAIL,
                recorder.ValidatorVerdict.PENDING: AttendanceStatus.FLAGGED,
            }
            status = status_map.get(validator_verdict, AttendanceStatus.UNKNOWN)
            recorder.record_attendance(
                employee_id=employee_id,
                dt=dt,
                status=status,
                latitude=lat,
                longitude=lon,
                source=recorder.SubmissionSource.EMAIL_CLICK,
                validator_verdict=validator_verdict,
            )
            logger.info("Persisted to attendance_store: employee_id=%s date=%s verdict=%s status=%s",
                        employee_id, dt.isoformat(), validator_verdict, status)
        except Exception as exc:
            logger.error("Failed to persist attendance record: %s", exc)

    return ClickResponse(
        employee_id=employee_id,
        date=dt.isoformat(),
        status=ResponseStatus.RECORDED.value,
    )
