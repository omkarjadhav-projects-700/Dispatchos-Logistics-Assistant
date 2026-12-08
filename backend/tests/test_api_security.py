import os
import tempfile
from pathlib import Path

import pytest
from sqlalchemy import event
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

_test_db = tempfile.TemporaryDirectory(prefix="dispatchos-security-")
os.environ["DATABASE_URL"] = f"sqlite:///{(Path(_test_db.name) / 'test.sqlite').as_posix()}"
os.environ["AUTO_MIGRATE"] = "true"
os.environ["SEED_DEMO_DATA"] = "true"

from backend.db import engine
from backend.main import _validate_production_config, app
from backend.security import issue_demo_session, verify_demo_session

if engine.dialect.name == "sqlite":
    @event.listens_for(engine, "connect")
    def enable_sqlite_foreign_keys(dbapi_connection, _connection_record):
        cursor = dbapi_connection.cursor()
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.close()


@pytest.fixture(scope="module", autouse=True)
def close_test_database():
    yield
    engine.dispose()
    _test_db.cleanup()


@pytest.fixture
def client():
    with TestClient(app) as test_client:
        yield test_client


def test_workflow_prepare_rejects_unauthenticated_persona_spoofing(client):
    response = client.post(
        "/api/actions/prepare",
        json={
            "user_id": "exec-07",
            "workflow": "reschedule",
            "shipment_id": "SH-504",
            "detail": "Recipient unavailable",
        },
        headers={"Origin": "http://testserver"},
    )

    assert response.status_code == 401


def test_bootstrap_does_not_trust_a_user_id_query_parameter(client):
    response = client.get("/api/bootstrap?user_id=exec-07")

    assert response.status_code == 401


def test_demo_session_rejects_cross_origin_requests(client):
    response = client.post(
        "/api/demo/session",
        json={"user_id": "exec-07"},
        headers={"Origin": "https://attacker.invalid"},
    )

    assert response.status_code == 403


def test_demo_session_sets_http_only_strict_cookie(client):
    response = client.post(
        "/api/demo/session",
        json={"user_id": "exec-07"},
        headers={"Origin": "http://testserver"},
    )

    assert response.status_code == 200
    cookie = response.headers["set-cookie"].lower()
    assert "httponly" in cookie
    assert "samesite=strict" in cookie
    assert "path=/" in cookie
    assert response.json()["csrf_token"]


def test_action_requires_csrf_token_even_with_a_valid_demo_session(client):
    session = client.post(
        "/api/demo/session",
        json={"user_id": "exec-07"},
        headers={"Origin": "http://testserver"},
    )
    assert session.status_code == 200

    response = client.post(
        "/api/actions/prepare",
        json={"workflow": "reschedule", "shipment_id": "SH-504", "detail": "Recipient unavailable"},
        headers={"Origin": "http://testserver"},
    )

    assert response.status_code == 403


def test_action_actor_comes_from_signed_session_not_request_body(client):
    session = client.post(
        "/api/demo/session",
        json={"user_id": "exec-07"},
        headers={"Origin": "http://testserver"},
    )
    assert session.status_code == 200

    response = client.post(
        "/api/actions/prepare",
        json={
            "workflow": "reschedule",
            "shipment_id": "SH-504",
            "detail": "Recipient unavailable",
            "user_id": "exec-03",
        },
        headers={"Origin": "http://testserver", "X-CSRF-Token": session.json()["csrf_token"]},
    )

    assert response.status_code == 422


def test_signed_demo_session_rejects_tampering_and_expiry():
    key = b"unit-test-signing-key-with-at-least-32-bytes"
    token, issued = issue_demo_session("exec-07", key, now=1000)

    assert verify_demo_session(token, key, now=1001) == issued
    payload, signature = token.split(".", 1)
    tampered_signature = ("A" if signature[0] != "A" else "B") + signature[1:]
    with pytest.raises(ValueError):
        verify_demo_session(f"{payload}.{tampered_signature}", key, now=1001)
    with pytest.raises(ValueError):
        verify_demo_session(token, key, now=issued.expires_at)


def test_voice_websocket_rejects_missing_session(client):
    with pytest.raises(WebSocketDisconnect) as disconnected:
        with client.websocket_connect("/ws/voice", headers={"Origin": "http://testserver"}):
            pass

    assert disconnected.value.code == 1008


def test_voice_websocket_rejects_cross_origin_even_with_session(client):
    session = client.post(
        "/api/demo/session",
        json={"user_id": "exec-07"},
        headers={"Origin": "http://testserver"},
    )
    assert session.status_code == 200
    client.cookies.set("dispatchos_session", session.cookies.get("dispatchos_session"))

    with pytest.raises(WebSocketDisconnect) as disconnected:
        with client.websocket_connect("/ws/voice", headers={"Origin": "https://attacker.invalid"}):
            pass

    assert disconnected.value.code == 1008


def test_successful_action_uses_session_actor_for_assignment_check(client):
    session = client.post(
        "/api/demo/session",
        json={"user_id": "exec-07"},
        headers={"Origin": "http://testserver"},
    )
    assert session.status_code == 200

    response = client.post(
        "/api/actions/prepare",
        json={"workflow": "reschedule", "shipment_id": "SH-602", "detail": "Recipient unavailable"},
        headers={"Origin": "http://testserver", "X-CSRF-Token": session.json()["csrf_token"]},
    )

    assert response.status_code == 200
    assert response.json()["ok"] is False
    assert "not assigned" in response.json()["message"]


def test_reschedule_confirmation_persists_and_is_idempotent(client):
    session = client.post(
        "/api/demo/session",
        json={"user_id": "exec-07"},
        headers={"Origin": "http://testserver"},
    )
    assert session.status_code == 200
    headers = {
        "Origin": "http://testserver",
        "X-CSRF-Token": session.json()["csrf_token"],
    }

    prepared = client.post(
        "/api/actions/prepare",
        json={
            "workflow": "reschedule",
            "shipment_id": "SH-504",
            "detail": "Recipient unavailable",
        },
        headers=headers,
    )
    assert prepared.status_code == 200
    pending_action_id = prepared.json()["pending_action_id"]

    confirmed = client.post(
        "/api/actions/confirm",
        json={"pending_action_id": pending_action_id},
        headers=headers,
    )
    assert confirmed.status_code == 200
    assert confirmed.json()["ok"] is True

    replayed = client.post(
        "/api/actions/confirm",
        json={"pending_action_id": pending_action_id},
        headers=headers,
    )
    assert replayed.status_code == 200
    assert replayed.json()["already_applied"] is True

    dashboard = client.get("/api/bootstrap")
    assert dashboard.status_code == 200
    shipment = next(item for item in dashboard.json()["shipments"] if item["id"] == "SH-504")
    assert shipment["status"] == "rescheduled"
    reschedule_events = [
        event for event in dashboard.json()["audit"]
        if event["shipment_id"] == "SH-504" and event["event_type"] == "rescheduled"
    ]
    assert len(reschedule_events) == 1


def test_damage_confirmation_persists_and_is_idempotent(client):
    session = client.post(
        "/api/demo/session",
        json={"user_id": "exec-07"},
        headers={"Origin": "http://testserver"},
    )
    assert session.status_code == 200
    headers = {
        "Origin": "http://testserver",
        "X-CSRF-Token": session.json()["csrf_token"],
    }

    prepared = client.post(
        "/api/actions/prepare",
        json={
            "workflow": "damage",
            "shipment_id": "SH-504",
            "detail": "Parcel packaging is visibly damaged",
        },
        headers=headers,
    )
    assert prepared.status_code == 200
    pending_action_id = prepared.json()["pending_action_id"]

    confirmed = client.post(
        "/api/actions/confirm",
        json={"pending_action_id": pending_action_id},
        headers=headers,
    )
    assert confirmed.status_code == 200
    assert confirmed.json()["ok"] is True

    replayed = client.post(
        "/api/actions/confirm",
        json={"pending_action_id": pending_action_id},
        headers=headers,
    )
    assert replayed.status_code == 200
    assert replayed.json()["already_applied"] is True

    dashboard = client.get("/api/bootstrap")
    assert dashboard.status_code == 200
    shipment = next(item for item in dashboard.json()["shipments"] if item["id"] == "SH-504")
    assert shipment["status"] == "on_hold"
    damage_events = [
        event for event in dashboard.json()["audit"]
        if event["shipment_id"] == "SH-504" and event["event_type"] == "damage_reported"
    ]
    assert len(damage_events) == 1


def test_pending_action_cannot_be_confirmed_by_another_demo_persona(client):
    owner_session = client.post(
        "/api/demo/session",
        json={"user_id": "exec-03"},
        headers={"Origin": "http://testserver"},
    )
    assert owner_session.status_code == 200
    prepared = client.post(
        "/api/actions/prepare",
        json={"workflow": "reschedule", "shipment_id": "SH-602", "detail": "Recipient unavailable"},
        headers={"Origin": "http://testserver", "X-CSRF-Token": owner_session.json()["csrf_token"]},
    )
    assert prepared.status_code == 200
    assert prepared.json()["ok"] is True

    other_session = client.post(
        "/api/demo/session",
        json={"user_id": "exec-07"},
        headers={"Origin": "http://testserver"},
    )
    assert other_session.status_code == 200
    response = client.post(
        "/api/actions/confirm",
        json={"pending_action_id": prepared.json()["pending_action_id"]},
        headers={"Origin": "http://testserver", "X-CSRF-Token": other_session.json()["csrf_token"]},
    )

    assert response.status_code == 200
    assert response.json()["ok"] is False
    assert "different demo user" in response.json()["message"]


def test_api_responses_include_security_headers(client):
    response = client.get("/api/health")

    assert response.headers["x-content-type-options"] == "nosniff"
    assert response.headers["x-frame-options"] == "DENY"
    assert response.headers["cache-control"] == "no-store"
    assert "frame-ancestors 'none'" in response.headers["content-security-policy"]


def test_oversized_http_request_body_is_rejected_before_json_parsing(client):
    response = client.post(
        "/api/demo/session",
        content=(b'{"user_id":"exec-07","padding":"' + b"x" * (65 * 1024) + b'"}'),
        headers={"Content-Type": "application/json", "Origin": "http://testserver"},
    )

    assert response.status_code == 413
    assert response.headers["x-content-type-options"] == "nosniff"


def test_production_configuration_accepts_explicit_secure_settings(monkeypatch):
    monkeypatch.setenv("APP_ENV", "production")
    monkeypatch.setenv("DEMO_SESSION_SECRET", "s" * 48)
    monkeypatch.setenv("APP_ORIGIN", "https://dispatch.example.com")
    monkeypatch.setenv("APP_ALLOWED_HOSTS", "dispatch.example.com")
    monkeypatch.setenv("DATABASE_URL", "postgresql+psycopg://user:pass@db.example.com/dispatchos")
    monkeypatch.setenv("AUTO_MIGRATE", "false")
    monkeypatch.setenv("SEED_DEMO_DATA", "false")

    _validate_production_config()


@pytest.mark.parametrize(
    ("name", "value"),
    [
        ("DEMO_SESSION_SECRET", ""),
        ("APP_ORIGIN", "http://dispatch.example.com"),
        ("APP_ORIGIN", "https://dispatch.example.com/path"),
        ("APP_ALLOWED_HOSTS", "*"),
        ("APP_ALLOWED_HOSTS", "other.example.com"),
        ("DATABASE_URL", "sqlite:///./dispatchos.db"),
        ("AUTO_MIGRATE", "true"),
        ("SEED_DEMO_DATA", "true"),
    ],
)
def test_production_configuration_rejects_insecure_or_missing_settings(monkeypatch, name, value):
    monkeypatch.setenv("APP_ENV", "production")
    monkeypatch.setenv("DEMO_SESSION_SECRET", "s" * 48)
    monkeypatch.setenv("APP_ORIGIN", "https://dispatch.example.com")
    monkeypatch.setenv("APP_ALLOWED_HOSTS", "dispatch.example.com")
    monkeypatch.setenv("DATABASE_URL", "postgresql+psycopg://user:pass@db.example.com/dispatchos")
    monkeypatch.setenv("AUTO_MIGRATE", "false")
    monkeypatch.setenv("SEED_DEMO_DATA", "false")
    monkeypatch.setenv(name, value)

    with pytest.raises(RuntimeError):
        _validate_production_config()
