"""Security helpers for the sample-data demo surface.

Demo sessions bind requests to one seeded persona. They are not identity
verification and must not be used for real customer or operator accounts.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import secrets
import time
from dataclasses import dataclass
from urllib.parse import urlsplit

DEMO_USER_IDS = frozenset({"exec-07", "exec-03", "exec-02"})
SESSION_COOKIE_NAME = "dispatchos_session"
SESSION_TTL_SECONDS = 4 * 60 * 60
_LOCAL_SESSION_SECRET = secrets.token_bytes(48)


@dataclass(frozen=True)
class DemoPrincipal:
    user_id: str
    csrf_token: str
    expires_at: int


def get_session_secret() -> bytes:
    configured = os.getenv("DEMO_SESSION_SECRET")
    if configured:
        secret = configured.encode("utf-8")
        if len(secret) < 32:
            raise RuntimeError("DEMO_SESSION_SECRET must contain at least 32 bytes.")
        return secret
    if os.getenv("APP_ENV", "development").lower() == "production":
        raise RuntimeError("DEMO_SESSION_SECRET must be configured in production.")
    return _LOCAL_SESSION_SECRET


def _encode(value: bytes) -> str:
    return base64.urlsafe_b64encode(value).rstrip(b"=").decode("ascii")


def _decode(value: str) -> bytes:
    return base64.urlsafe_b64decode(value + "=" * (-len(value) % 4))


def issue_demo_session(user_id: str, secret: bytes, now: int | None = None) -> tuple[str, DemoPrincipal]:
    if user_id not in DEMO_USER_IDS:
        raise ValueError("Unknown demo persona.")
    issued_at = int(time.time() if now is None else now)
    principal = DemoPrincipal(
        user_id=user_id,
        csrf_token=secrets.token_urlsafe(32),
        expires_at=issued_at + SESSION_TTL_SECONDS,
    )
    payload = json.dumps(
        {"sub": principal.user_id, "csrf": principal.csrf_token, "exp": principal.expires_at},
        separators=(",", ":"),
        sort_keys=True,
    ).encode("utf-8")
    encoded_payload = _encode(payload)
    signature = hmac.new(secret, encoded_payload.encode("ascii"), hashlib.sha256).digest()
    return f"{encoded_payload}.{_encode(signature)}", principal


def verify_demo_session(token: str | None, secret: bytes, now: int | None = None) -> DemoPrincipal:
    if not token or len(token) > 2048:
        raise ValueError("Invalid demo session.")
    try:
        encoded_payload, encoded_signature = token.split(".", 1)
        expected_signature = hmac.new(secret, encoded_payload.encode("ascii"), hashlib.sha256).digest()
        received_signature = _decode(encoded_signature)
        if not hmac.compare_digest(expected_signature, received_signature):
            raise ValueError("Invalid demo session.")
        payload = json.loads(_decode(encoded_payload))
        user_id = payload["sub"]
        csrf_token = payload["csrf"]
        expires_at = payload["exp"]
        if not isinstance(user_id, str) or user_id not in DEMO_USER_IDS:
            raise ValueError("Invalid demo session.")
        if not isinstance(csrf_token, str) or len(csrf_token) < 32:
            raise ValueError("Invalid demo session.")
        if not isinstance(expires_at, int):
            raise ValueError("Invalid demo session.")
        current_time = int(time.time() if now is None else now)
        if expires_at <= current_time:
            raise ValueError("Demo session expired.")
        return DemoPrincipal(user_id=user_id, csrf_token=csrf_token, expires_at=expires_at)
    except (KeyError, TypeError, UnicodeDecodeError, json.JSONDecodeError, ValueError) as exc:
        raise ValueError("Invalid demo session.") from exc


def _normalized_origin(value: str) -> tuple[str, str, int] | None:
    try:
        parsed = urlsplit(value)
        scheme = parsed.scheme.lower()
        host = (parsed.hostname or "").lower()
        if scheme not in {"http", "https"} or not host or parsed.username or parsed.password:
            return None
        if parsed.path not in {"", "/"} or parsed.query or parsed.fragment:
            return None
        port = parsed.port or (443 if scheme == "https" else 80)
        return scheme, host, port
    except ValueError:
        return None


def is_same_origin(origin: str | None, expected_origin: str) -> bool:
    if origin is None:
        return False
    received = _normalized_origin(origin)
    expected = _normalized_origin(expected_origin)
    return received is not None and received == expected
