from __future__ import annotations

import json
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

import jwt
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi.testclient import TestClient

from attendance_response_collector.collector import app


# ---------------------------------------------------------------------------
# RSA keypair fixture
# ---------------------------------------------------------------------------

@pytest.fixture
def rsa_keypair():
    private = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    pub_pem = private.public_key().public_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PublicFormat.SubjectPublicKeyInfo,
    )
    priv_pem = private.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.TraditionalOpenSSL,
        encryption_algorithm=serialization.NoEncryption(),
    )
    return priv_pem.decode(), pub_pem.decode()


@pytest.fixture(autouse=True)
def reset_limiter(monkeypatch, tmp_path):
    """Reset in-memory rate limit counters and isolate token replay log for each test."""
    from attendance_response_collector.collector import limiter
    limiter.reset()
    # Each test gets its own used_tokens.jsonl so jti-replay checks don't bleed across tests
    monkeypatch.setenv("ENFORCE_HTTPS", "false")
    monkeypatch.setenv("USED_TOKENS_PATH", str(tmp_path / "used_tokens.jsonl"))


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def make_token(employee_id: str, dt: str, private_pem: str, **overrides) -> str:
    now = datetime.now(timezone.utc)
    payload = {
        "sub": employee_id,
        "date": dt,
        "iat": now,
        "exp": now + timedelta(hours=4),
        "jti": "test-jti-" + overrides.get("jti", "default"),
    }
    payload.update(overrides)
    return jwt.encode(payload, private_pem, algorithm="RS256")


TODAY = "2026-05-12"
PARAMS = {
    "lat": 40.7128,
    "lon": -74.0060,
    "ts": "2026-05-12T09:15:00+00:00",
    "employee_id": "E001",
}


# ---------------------------------------------------------------------------
# Tests — existing (updated for RS256)
# ---------------------------------------------------------------------------

def test_record_attendance_success(rsa_keypair, monkeypatch, tmp_path):
    """A valid RS256 token triggers 303 redirect; following it records with cookie."""
    priv_pem, pub_pem = rsa_keypair
    log_path = tmp_path / "responses.jsonl"
    monkeypatch.setenv("JWT_VERIFICATION_KEY", pub_pem)
    monkeypatch.setenv("ATTENDANCE_RESPONSE_LOG_PATH", str(log_path))

    client = TestClient(app)
    params = dict(PARAMS, token=make_token("E001", TODAY, priv_pem))
    response = client.get("/attend", params=params, follow_redirects=True)

    assert response.status_code == 200
    data = response.json()
    assert data["employee_id"] == "E001"
    assert data["status"] == "recorded"
    assert data["date"] == TODAY

    lines = log_path.read_text().splitlines()
    assert len(lines) == 1
    entry = json.loads(lines[0])
    assert entry["employee_id"] == "E001"
    assert entry["status"] == "recorded"


def test_record_attendance_duplicate_same_day(rsa_keypair, monkeypatch, tmp_path):
    """A second click from the same employee on the same day returns DUPLICATE."""
    priv_pem, pub_pem = rsa_keypair
    log_path = tmp_path / "responses.jsonl"
    log_path.write_text(
        json.dumps({
            "employee_id": "E001",
            "date": TODAY,
            "latitude": 40.7,
            "longitude": -74.0,
            "timestamp": "2026-05-12T09:00:00+00:00",
            "status": "recorded",
        }) + "\n"
    )
    monkeypatch.setenv("JWT_VERIFICATION_KEY", pub_pem)
    monkeypatch.setenv("ATTENDANCE_RESPONSE_LOG_PATH", str(log_path))

    client = TestClient(app)
    params = dict(PARAMS, token=make_token("E001", TODAY, priv_pem))
    response = client.get("/attend", params=params, follow_redirects=True)

    assert response.status_code == 200
    data = response.json()
    assert data["status"] == "duplicate"

    assert len(log_path.read_text().splitlines()) == 1


def test_record_attendance_different_employee(rsa_keypair, monkeypatch, tmp_path):
    """Employee E002 responding on the same day is recorded separately."""
    priv_pem, pub_pem = rsa_keypair
    log_path = tmp_path / "responses.jsonl"
    monkeypatch.setenv("JWT_VERIFICATION_KEY", pub_pem)
    monkeypatch.setenv("ATTENDANCE_RESPONSE_LOG_PATH", str(log_path))

    client = TestClient(app)
    params = dict(PARAMS, token=make_token("E002", TODAY, priv_pem), employee_id="E002")
    response = client.get("/attend", params=params, follow_redirects=True)

    assert response.status_code == 200
    assert response.json()["status"] == "recorded"

    lines = log_path.read_text().splitlines()
    assert len(lines) == 1
    assert json.loads(lines[0])["employee_id"] == "E002"


def test_record_attendance_different_date(rsa_keypair, monkeypatch, tmp_path):
    """Same employee on a different date is recorded as a separate entry."""
    priv_pem, pub_pem = rsa_keypair
    log_path = tmp_path / "responses.jsonl"
    monkeypatch.setenv("JWT_VERIFICATION_KEY", pub_pem)
    monkeypatch.setenv("ATTENDANCE_RESPONSE_LOG_PATH", str(log_path))

    other_date = "2026-05-13"
    client = TestClient(app)
    params = {
        "lat": 40.7, "lon": -74.0,
        "ts": "2026-05-13T10:00:00+00:00",
        "employee_id": "E001",
        "token": make_token("E001", other_date, priv_pem),
    }
    response = client.get("/attend", params=params, follow_redirects=True)

    assert response.status_code == 200
    assert response.json()["status"] == "recorded"
    assert response.json()["date"] == "2026-05-13"
    assert len(log_path.read_text().splitlines()) == 1


def test_record_attendance_invalid_token(rsa_keypair, monkeypatch, tmp_path):
    """An invalid or tampered token returns 401."""
    priv_pem, pub_pem = rsa_keypair
    log_path = tmp_path / "responses.jsonl"
    monkeypatch.setenv("JWT_VERIFICATION_KEY", pub_pem)
    monkeypatch.setenv("ATTENDANCE_RESPONSE_LOG_PATH", str(log_path))

    client = TestClient(app)
    params = dict(PARAMS, token="not.a.valid.jwt.token")
    response = client.get("/attend", params=params, follow_redirects=False)

    assert response.status_code == 401
    assert not log_path.exists() or log_path.read_text().strip() == ""


def test_record_attendance_employee_id_mismatch(rsa_keypair, monkeypatch, tmp_path):
    """Token sub claim that doesn't match the employee_id param returns 403."""
    priv_pem, pub_pem = rsa_keypair
    log_path = tmp_path / "responses.jsonl"
    monkeypatch.setenv("JWT_VERIFICATION_KEY", pub_pem)
    monkeypatch.setenv("ATTENDANCE_RESPONSE_LOG_PATH", str(log_path))

    params = dict(PARAMS, token=make_token("E001", TODAY, priv_pem), employee_id="E002")
    client = TestClient(app)
    response = client.get("/attend", params=params, follow_redirects=False)

    assert response.status_code == 403
    assert not log_path.exists() or log_path.read_text().strip() == ""


def test_record_attendance_invalid_ts(rsa_keypair, monkeypatch, tmp_path):
    """A malformed ts query param returns 400."""
    priv_pem, pub_pem = rsa_keypair
    log_path = tmp_path / "responses.jsonl"
    monkeypatch.setenv("JWT_VERIFICATION_KEY", pub_pem)
    monkeypatch.setenv("ATTENDANCE_RESPONSE_LOG_PATH", str(log_path))

    client = TestClient(app)
    params = dict(PARAMS, ts="not-a-date", token=make_token("E001", TODAY, priv_pem))
    response = client.get("/attend", params=params, follow_redirects=True)

    assert response.status_code == 400
    assert "Invalid ts format" in response.json()["detail"]


def test_record_attendance_missing_env_key(rsa_keypair, monkeypatch, tmp_path):
    """Without JWT_VERIFICATION_KEY env var, the endpoint returns 500."""
    log_path = tmp_path / "responses.jsonl"
    monkeypatch.delenv("JWT_VERIFICATION_KEY", raising=False)
    monkeypatch.setenv("ATTENDANCE_RESPONSE_LOG_PATH", str(log_path))

    client = TestClient(app)
    params = dict(PARAMS)
    response = client.get("/attend", params=params)
    assert response.status_code == 500
    assert "JWT_VERIFICATION_KEY" in response.json()["detail"]


# ---------------------------------------------------------------------------
# Security tests — MOD-21
# ---------------------------------------------------------------------------

def test_replay_token_returns_401(rsa_keypair, monkeypatch, tmp_path):
    """
    Replaying a consumed token (same jti) returns 401 'Token has already been used'.

    MOD-21: Fix JWT replay vulnerability — tokens carry a jti that is checked
    against used_tokens.jsonl before acceptance.
    """
    priv_pem, pub_pem = rsa_keypair
    log_path = tmp_path / "responses.jsonl"
    used_tokens_path = tmp_path / "used_tokens.jsonl"
    jti = "replay-test-jti-001"

    monkeypatch.setenv("JWT_VERIFICATION_KEY", pub_pem)
    monkeypatch.setenv("ATTENDANCE_RESPONSE_LOG_PATH", str(log_path))
    monkeypatch.setenv("USED_TOKENS_PATH", str(used_tokens_path))

    # Pre-populate used_tokens.jsonl with the jti we will try to replay
    used_tokens_path.write_text(
        json.dumps({
            "jti": jti,
            "employee_id": "E001",
            "date": TODAY,
            "token": "already-used-token-placeholder",
            "marked_at": datetime.now(timezone.utc).isoformat(),
        }) + "\n"
    )

    client = TestClient(app)
    params = dict(PARAMS, token=make_token("E001", TODAY, priv_pem, jti=jti))
    response = client.get("/attend", params=params)

    assert response.status_code == 401
    assert "already been used" in response.json()["detail"]
    assert not log_path.exists() or log_path.read_text().strip() == ""


def test_token_signed_with_wrong_key_returns_401(rsa_keypair, monkeypatch, tmp_path):
    """
    A token signed with a different RSA key returns 401.

    MOD-21: Switch to RS256 asymmetric signing — only the sender holds the
    private key; the collector uses the public key and rejects tokens
    signed by any other key.
    """
    priv_pem, _pub_pem = rsa_keypair

    # Generate a second unrelated keypair — what an attacker would use
    attacker_private = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    attacker_pub_pem = attacker_private.public_key().public_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PublicFormat.SubjectPublicKeyInfo,
    ).decode()

    log_path = tmp_path / "responses.jsonl"
    monkeypatch.setenv("JWT_VERIFICATION_KEY", attacker_pub_pem)
    monkeypatch.setenv("ATTENDANCE_RESPONSE_LOG_PATH", str(log_path))

    client = TestClient(app)
    # Token signed with the real sender key, but collector checks against attacker's key
    params = dict(PARAMS, token=make_token("E001", TODAY, priv_pem))
    response = client.get("/attend", params=params)

    assert response.status_code == 401
    assert "Invalid token" in response.json()["detail"]


def test_expired_token_returns_401(rsa_keypair, monkeypatch, tmp_path):
    """
    A token past its expiry window returns 401 'Token has expired'.

    MOD-21: JWT_EXPIRY_HOURS defaults to 4h (reduced from 48h), narrowing
    the replay window significantly.
    """
    priv_pem, pub_pem = rsa_keypair
    log_path = tmp_path / "responses.jsonl"
    monkeypatch.setenv("JWT_VERIFICATION_KEY", pub_pem)
    monkeypatch.setenv("ATTENDANCE_RESPONSE_LOG_PATH", str(log_path))

    now = datetime.now(timezone.utc)
    payload = {
        "sub": "E001",
        "date": TODAY,
        "iat": now - timedelta(hours=5),
        "exp": now - timedelta(hours=1),  # expired 1 hour ago
        "jti": "expired-jti-001",
    }
    expired_token = jwt.encode(payload, priv_pem, algorithm="RS256")

    client = TestClient(app)
    params = dict(PARAMS, token=expired_token)
    response = client.get("/attend", params=params)

    assert response.status_code == 401
    assert "expired" in response.json()["detail"].lower()
