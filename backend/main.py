import asyncio
import base64
import binascii
import hmac
import json
import logging
import os
import time
from collections import defaultdict, deque
from contextlib import asynccontextmanager
from pathlib import Path
from threading import Lock
from typing import Any, AsyncIterator
from urllib.parse import urlsplit
from uuid import UUID

from fastapi import Depends, FastAPI, HTTPException, Request, Response, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError, TimeoutError as SQLAlchemyTimeoutError
from starlette.middleware.trustedhost import TrustedHostMiddleware

from .db import (
    SessionLocal,
    get_demo_user,
    initialize_database,
    is_transient_database_error,
)
from . import workflows
from .migrate import upgrade as upgrade_database
from .security import (
    SESSION_COOKIE_NAME,
    SESSION_TTL_SECONDS,
    DemoPrincipal,
    get_session_secret,
    is_same_origin,
    issue_demo_session,
    verify_demo_session,
)

APP_NAME = "dispatchos"
FRONTEND_DIST = Path(__file__).resolve().parent.parent / "frontend_dist"
LOGGER = logging.getLogger("dispatchos")
MAX_VOICE_SESSION_SECONDS = int(os.getenv("MAX_VOICE_SESSION_SECONDS", str(10 * 60)))
MAX_VOICE_MESSAGE_BYTES = 16 * 1024
MAX_AUDIO_CHUNK_BYTES = 6 * 1024
MAX_HTTP_REQUEST_BODY_BYTES = 64 * 1024


class RequestBodyLimitMiddleware:
    """Buffer bounded API request bodies so oversized payloads are rejected early."""

    def __init__(self, app, max_body_bytes: int) -> None:
        self.app = app
        self.max_body_bytes = max_body_bytes

    async def __call__(self, scope, receive, send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        content_length = next(
            (value for name, value in scope.get("headers", []) if name.lower() == b"content-length"),
            None,
        )
        if content_length is not None:
            try:
                declared_size = int(content_length)
            except ValueError:
                await self._reject(send, 400, "Invalid Content-Length.")
                return
            if declared_size < 0:
                await self._reject(send, 400, "Invalid Content-Length.")
                return
            if declared_size > self.max_body_bytes:
                await self._reject(send, 413, "Request body too large.")
                return

        body = bytearray()
        while True:
            message = await receive()
            if message["type"] == "http.disconnect":
                return
            body.extend(message.get("body", b""))
            if len(body) > self.max_body_bytes:
                await self._reject(send, 413, "Request body too large.")
                return
            if not message.get("more_body", False):
                break

        pending_body = bytes(body)
        body_sent = False

        async def replay_receive():
            nonlocal body_sent
            if not body_sent:
                body_sent = True
                return {"type": "http.request", "body": pending_body, "more_body": False}
            return await receive()

        await self.app(scope, replay_receive, send)

    @staticmethod
    async def _reject(send, status: int, detail: str) -> None:
        body = json.dumps({"detail": detail}).encode("utf-8")
        await send({
            "type": "http.response.start",
            "status": status,
            "headers": [(b"content-type", b"application/json"), (b"content-length", str(len(body)).encode("ascii"))],
        })
        await send({"type": "http.response.body", "body": body})


class SlidingWindowLimiter:
    """Per-process demo limiter; use an edge/shared limiter for production scale."""

    def __init__(self) -> None:
        self._events: dict[str, deque[float]] = defaultdict(deque)
        self._lock = Lock()

    def allow(self, key: str, limit: int, period_seconds: int) -> bool:
        now = time.monotonic()
        with self._lock:
            events = self._events[key]
            while events and events[0] <= now - period_seconds:
                events.popleft()
            if len(events) >= limit:
                return False
            events.append(now)
            return True


rate_limiter = SlidingWindowLimiter()


@asynccontextmanager
async def lifespan(_: FastAPI) -> AsyncIterator[None]:
    _validate_production_config()
    get_session_secret()
    if os.getenv("AUTO_MIGRATE", "false").lower() == "true":
        upgrade_database()
    if os.getenv("SEED_DEMO_DATA", "false").lower() == "true":
        initialize_database()
    yield


app = FastAPI(
    title="DispatchOS API",
    version="0.2.0",
    docs_url=None,
    redoc_url=None,
    openapi_url=None,
    lifespan=lifespan,
)
app.add_middleware(RequestBodyLimitMiddleware, max_body_bytes=MAX_HTTP_REQUEST_BODY_BYTES)
allowed_hosts = [
    host.strip()
    for host in os.getenv("APP_ALLOWED_HOSTS", "localhost,127.0.0.1,testserver").split(",")
    if host.strip()
]
app.add_middleware(TrustedHostMiddleware, allowed_hosts=allowed_hosts)


async def database_error_handler(request: Request, exc: Exception) -> JSONResponse:
    route = request.scope.get("route")
    route_name = getattr(route, "path", "unknown")
    if is_transient_database_error(exc):
        LOGGER.warning("Transient database failure on route=%s type=%s", route_name, type(exc).__name__)
        return JSONResponse(
            status_code=503,
            content={"detail": "The data service is temporarily unavailable. Refresh before retrying a change."},
            headers={"Retry-After": "2", "Cache-Control": "no-store"},
        )
    LOGGER.error("Database operation failed on route=%s type=%s", route_name, type(exc).__name__)
    return JSONResponse(
        status_code=500,
        content={"detail": "The database request could not be completed."},
        headers={"Cache-Control": "no-store"},
    )


app.add_exception_handler(DBAPIError, database_error_handler)
app.add_exception_handler(SQLAlchemyTimeoutError, database_error_handler)


def _validate_production_config() -> None:
    if os.getenv("APP_ENV", "development").lower() != "production":
        return

    get_session_secret()
    origin = os.getenv("APP_ORIGIN", "")
    parsed_origin = urlsplit(origin)
    if (
        parsed_origin.scheme.lower() != "https"
        or not parsed_origin.hostname
        or not is_same_origin(origin, origin)
    ):
        raise RuntimeError("Production APP_ORIGIN must be one exact HTTPS origin.")

    configured_hosts = [host.strip().lower() for host in os.getenv("APP_ALLOWED_HOSTS", "").split(",") if host.strip()]
    if not configured_hosts or "*" in configured_hosts:
        raise RuntimeError("Production APP_ALLOWED_HOSTS must explicitly list allowed hostnames.")
    if parsed_origin.hostname.lower() not in configured_hosts:
        raise RuntimeError("Production APP_ALLOWED_HOSTS must include the APP_ORIGIN hostname.")

    database_url = os.getenv("DATABASE_URL", "")
    if not database_url.startswith(("postgresql://", "postgresql+psycopg://")):
        raise RuntimeError("Production DATABASE_URL must use PostgreSQL with the psycopg driver.")
    if os.getenv("AUTO_MIGRATE", "false").lower() == "true":
        raise RuntimeError("Production schema migrations must run as a separate deployment task.")
    if os.getenv("SEED_DEMO_DATA", "false").lower() == "true":
        raise RuntimeError("Production demo seeding must run as a separate one-off task.")


@app.middleware("http")
async def security_headers(request: Request, call_next):
    response = await call_next(request)
    configured_origin = os.getenv("APP_ORIGIN")
    page_origin = configured_origin or str(request.base_url).rstrip("/")
    parsed_page_origin = urlsplit(page_origin)
    websocket_scheme = "wss" if parsed_page_origin.scheme.lower() == "https" else "ws"
    websocket_origin = f"{websocket_scheme}://{parsed_page_origin.netloc}"
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["X-Frame-Options"] = "DENY"
    response.headers["Referrer-Policy"] = "strict-origin-when-cross-origin"
    response.headers["Permissions-Policy"] = "microphone=(self), camera=(), geolocation=()"
    response.headers["Cross-Origin-Opener-Policy"] = "same-origin"
    response.headers["Cross-Origin-Resource-Policy"] = "same-origin"
    response.headers["Content-Security-Policy"] = (
        "default-src 'self'; base-uri 'self'; object-src 'none'; frame-ancestors 'none'; "
        f"form-action 'self'; script-src 'self'; style-src 'self'; img-src 'self' data:; "
        f"font-src 'self'; connect-src 'self' {websocket_origin}; media-src 'self' blob:"
    )
    if request.url.path.startswith("/api/"):
        response.headers["Cache-Control"] = "no-store"
    if os.getenv("APP_ENV", "development").lower() == "production":
        response.headers["Strict-Transport-Security"] = "max-age=31536000; includeSubDomains"
    return response


def _expected_origin(request: Request | WebSocket) -> str:
    configured = os.getenv("APP_ORIGIN")
    if configured:
        return configured
    if isinstance(request, WebSocket):
        scheme = "https" if request.url.scheme == "wss" else "http"
        return f"{scheme}://{request.url.netloc}"
    return str(request.base_url).rstrip("/")


def _require_same_origin(request: Request) -> None:
    if not is_same_origin(request.headers.get("origin"), _expected_origin(request)):
        raise HTTPException(status_code=403, detail="Request origin is not allowed.")


def _require_websocket_origin(websocket: WebSocket) -> bool:
    return is_same_origin(websocket.headers.get("origin"), _expected_origin(websocket))


def get_demo_principal(request: Request) -> DemoPrincipal:
    try:
        return verify_demo_session(request.cookies.get(SESSION_COOKIE_NAME), get_session_secret())
    except (ValueError, RuntimeError) as exc:
        raise HTTPException(status_code=401, detail="A valid demo session is required.") from exc


def _require_csrf(request: Request, principal: DemoPrincipal) -> None:
    _require_same_origin(request)
    received = request.headers.get("x-csrf-token", "")
    if not received or not hmac.compare_digest(received, principal.csrf_token):
        raise HTTPException(status_code=403, detail="CSRF validation failed.")


class PrepareRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    workflow: str = Field(pattern=r"^(reschedule|damage)$")
    shipment_id: str = Field(pattern=r"^SH-[0-9]{3,8}$")
    detail: str = Field(min_length=3, max_length=500)


class CommitRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    pending_action_id: UUID


class DemoSessionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    user_id: str = Field(pattern=r"^(exec-07|exec-03|exec-02)$")


@app.get("/api/health")
def health() -> dict[str, str]:
    # Liveness must not depend on Cloud SQL; a brief DB outage should not restart the app.
    return {"status": "ok", "service": "dispatchos"}


@app.get("/api/ready")
def readiness() -> dict[str, str]:
    # This is a separate dependency check for local monitoring and future probes.
    with SessionLocal() as session:
        session.execute(text("SELECT 1"))
    return {"status": "ready", "service": "dispatchos"}


@app.post("/api/demo/session")
def create_demo_session(payload: DemoSessionRequest, request: Request, response: Response) -> dict[str, Any]:
    _require_same_origin(request)
    user = get_demo_user(payload.user_id)
    if not user or user.role != "executive":
        raise HTTPException(status_code=400, detail="Choose a seeded delivery executive.")
    if not rate_limiter.allow(f"demo-session:{user.id}", limit=30, period_seconds=600):
        raise HTTPException(status_code=429, detail="Too many demo sessions. Try again shortly.", headers={"Retry-After": "600"})

    try:
        token, principal = issue_demo_session(payload.user_id, get_session_secret())
    except (ValueError, RuntimeError) as exc:
        raise HTTPException(status_code=400, detail="Could not create demo session.") from exc
    response.set_cookie(
        key=SESSION_COOKIE_NAME,
        value=token,
        max_age=SESSION_TTL_SECONDS,
        httponly=True,
        secure=os.getenv("APP_ENV", "development").lower() == "production",
        samesite="strict",
        path="/",
    )
    return {
        "user": {"id": user.id, "name": user.name},
        "csrf_token": principal.csrf_token,
        **workflows.dashboard_data(),
    }


@app.get("/api/bootstrap")
def bootstrap(principal: DemoPrincipal = Depends(get_demo_principal)) -> dict[str, Any]:
    user = get_demo_user(principal.user_id)
    if not user or user.role != "executive":
        raise HTTPException(status_code=401, detail="Demo session is no longer valid.")
    return {"user": {"id": user.id, "name": user.name}, "csrf_token": principal.csrf_token, **workflows.dashboard_data()}


@app.post("/api/actions/prepare")
def prepare_action(
    payload: PrepareRequest,
    request: Request,
    principal: DemoPrincipal = Depends(get_demo_principal),
) -> dict[str, Any]:
    _require_csrf(request, principal)
    if not rate_limiter.allow(f"action:{principal.user_id}", limit=12, period_seconds=60):
        raise HTTPException(status_code=429, detail="Too many workflow requests. Try again shortly.", headers={"Retry-After": "60"})
    if payload.workflow == "reschedule":
        return workflows.prepare_reschedule(principal.user_id, payload.shipment_id, payload.detail)
    return workflows.prepare_damage(principal.user_id, payload.shipment_id, payload.detail)


@app.post("/api/actions/confirm")
def commit_action(
    payload: CommitRequest,
    request: Request,
    principal: DemoPrincipal = Depends(get_demo_principal),
) -> dict[str, Any]:
    _require_csrf(request, principal)
    return workflows.confirm_action(principal.user_id, str(payload.pending_action_id))


async def _voice_database_tool(name: str, operation, *args) -> dict[str, Any]:
    try:
        return await asyncio.to_thread(operation, *args)
    except Exception as exc:
        if not is_transient_database_error(exc):
            raise
        LOGGER.warning("Voice database tool unavailable tool=%s type=%s", name, type(exc).__name__)
        return {
            "ok": False,
            "retryable": True,
            "message": (
                "The shipment data service is temporarily unavailable. Do not say the action succeeded. "
                "Ask the executive to check Activity before repeating a change, then retry shortly."
            ),
        }


def _agent_for_user(assigned_shipment_ids: list[str]):
    from google.adk.agents import LlmAgent
    from google.adk.tools import ToolContext

    async def lookup_shipment_tool(shipment_id: str, tool_context: ToolContext) -> dict:
        """Verify a shipment reference and its assignment to the current executive."""
        return await _voice_database_tool("lookup", workflows.lookup_shipment, tool_context.state["demo_user_id"], shipment_id)

    async def prepare_reschedule_tool(shipment_id: str, reason: str, tool_context: ToolContext) -> dict:
        """Find an available slot and prepare a failed-delivery reschedule for explicit confirmation."""
        return await _voice_database_tool("prepare_reschedule", workflows.prepare_reschedule, tool_context.state["demo_user_id"], shipment_id, reason)

    async def prepare_damage_report_tool(shipment_id: str, description: str, tool_context: ToolContext) -> dict:
        """Prepare a damage incident and parcel hold for explicit confirmation."""
        return await _voice_database_tool("prepare_damage", workflows.prepare_damage, tool_context.state["demo_user_id"], shipment_id, description)

    async def confirm_action_tool(pending_action_id: str, tool_context: ToolContext) -> dict:
        """Commit a previously prepared action only after the executive clearly confirms it."""
        return await _voice_database_tool("confirm_action", workflows.confirm_action, tool_context.state["demo_user_id"], pending_action_id)

    reference_list = ", ".join(assigned_shipment_ids) or "none"
    return LlmAgent(
        name="dispatchos_voice_agent",
        model=os.getenv("GEMINI_LIVE_MODEL", "gemini-3.8-live"),
        instruction=(
            "You are DispatchOS, a concise voice assistant for last-mile delivery executives. "
            "Speak naturally in Marathi, Hindi, English, or Hinglish, matching the executive. "
            "The user completes the whole exception workflow by speaking. Never ask them to type. "
            "Follow this sequence, while using information the user already gave instead of asking for it again. "
            "First, obtain a shipment reference. A reference has the form SH- followed by 3 to 8 digits. "
            "Recognize references spoken as separate letters and digits, including forms such as 'S H five zero four' "
            "or their Marathi/Hindi equivalents. The exact references assigned to this executive are: "
            f"{reference_list}. "
            "When the user clearly says 'shipment' followed by digits, or says the letters S H followed by digits, "
            "match those digits to one exact ID in this assigned-reference list and restore the SH- prefix. "
            "Read spoken digits individually and concatenate them (for example, 'seven five eight' means 758, "
            "not 7 plus 5 plus 8); do not treat a shipment reference as a quantity. Accept natural forms such as "
            "'S H seven five eight', 'S H 7 5 8', and 'shipment seven five eight'. "
            "Normalize only when the digits identify exactly one assigned reference. "
            "As soon as the user gives an unambiguous reference, call lookup_shipment_tool immediately; do not greet again "
            "or ask for the full reference again. Briefly repeat the normalized ID while continuing the workflow. "
            "If it is ambiguous, repeat the characters you heard and ask only for the unclear characters. "
            "If lookup fails, explain its result and ask the user to repeat or correct the reference. "
            "After a successful lookup, briefly confirm the shipment and its status. Ask what happened only if the user "
            "has not already explained the issue. For a failed delivery, use prepare_reschedule_tool; for parcel damage, "
            "use prepare_damage_report_tool. Do not ask for information already provided. Read the proposed action and "
            "delivery slot clearly, then wait for an explicit spoken confirmation. Call confirm_action_tool only after "
            "clear affirmative consent; if the user declines, do not confirm. Never claim an action is complete unless "
            "the tool returns ok=true. Never invent shipment, assignment, status, slot, or policy data. If a tool rejects "
            "an action, explain the result and ask only for information needed to continue. If a tool returns "
            "retryable=true, explain that shipment data is temporarily unavailable, do not claim success, and ask the "
            "executive to check Activity before repeating a change. After completion, summarize "
            "the result and ask whether the user wants to handle another shipment."
        ),
        tools=[lookup_shipment_tool, prepare_reschedule_tool, prepare_damage_report_tool, confirm_action_tool],
    )


@app.websocket("/ws/voice")
async def voice_socket(websocket: WebSocket) -> None:
    if "user_id" in websocket.query_params or not _require_websocket_origin(websocket):
        await websocket.close(code=1008)
        return
    try:
        principal = verify_demo_session(websocket.cookies.get(SESSION_COOKIE_NAME), get_session_secret())
    except (ValueError, RuntimeError):
        await websocket.close(code=1008)
        return
    if not rate_limiter.allow(f"voice:{principal.user_id}", limit=2, period_seconds=60):
        await websocket.close(code=1013)
        return

    await websocket.accept()
    try:
        user = get_demo_user(principal.user_id)
        if not user or user.role != "executive":
            await websocket.send_json({"type": "error", "message": "Choose a seeded delivery executive first."})
            await websocket.close(code=1008)
            return

        try:
            from google.adk.apps import App
            from google.adk.runners import InMemoryRunner
            from google.adk.agents.live_request_queue import LiveRequestQueue
            from google.adk.runners import RunConfig
            from google.genai import types
        except Exception as exc:
            await websocket.send_json({"type": "error", "message": f"Voice runtime is unavailable: {exc.__class__.__name__}. Please reconnect after the runtime is fixed."})
            await websocket.close(code=1011)
            return

        if not os.getenv("GOOGLE_CLOUD_PROJECT"):
            await websocket.send_json({"type": "error", "message": "Set GOOGLE_CLOUD_PROJECT and enable Vertex AI to use live voice."})
            await websocket.close(code=1011)
            return

        os.environ.setdefault("GOOGLE_GENAI_USE_VERTEXAI", "true")
        os.environ.setdefault("GOOGLE_CLOUD_LOCATION", "us-central1")
        agent = _agent_for_user(workflows.shipment_references(principal.user_id))
        runner = InMemoryRunner(app=App(name=APP_NAME, root_agent=agent))
        session = await runner.session_service.create_session(
            app_name=APP_NAME,
            user_id=principal.user_id,
            state={"demo_user_id": principal.user_id},
        )
        queue = LiveRequestQueue()
        run_config = RunConfig(
            response_modalities=[types.Modality.AUDIO],
            speech_config=types.SpeechConfig(
                voice_config=types.VoiceConfig(
                    prebuilt_voice_config=types.PrebuiltVoiceConfig(voice_name="Aoede")
                )
            ),
            input_audio_transcription=types.AudioTranscriptionConfig(),
            output_audio_transcription=types.AudioTranscriptionConfig(),
        )

        async def stream_events() -> None:
            async for event in runner.run_live(
                user_id=principal.user_id,
                session_id=session.id,
                live_request_queue=queue,
                run_config=run_config,
            ):
                if event.input_transcription and event.input_transcription.text:
                    await websocket.send_json({"type": "transcript", "speaker": "you", "text": event.input_transcription.text})
                if event.output_transcription and event.output_transcription.text:
                    await websocket.send_json({"type": "transcript", "speaker": "assistant", "text": event.output_transcription.text})
                if event.content:
                    for part in event.content.parts or []:
                        if part.text:
                            await websocket.send_json({"type": "text", "text": part.text})
                        if part.inline_data and part.inline_data.data:
                            raw = part.inline_data.data
                            if isinstance(raw, str):
                                encoded = raw
                            else:
                                encoded = base64.b64encode(raw).decode("ascii")
                            await websocket.send_json({
                                "type": "audio",
                                "data": encoded,
                                "mime_type": part.inline_data.mime_type or "audio/pcm;rate=24000",
                            })
                if event.turn_complete:
                    await websocket.send_json({"type": "turn_complete"})

        stream_task = asyncio.create_task(stream_events())
        await websocket.send_json({"type": "ready", "message": f"Live voice connected for {user.name}."})
        session_started = time.monotonic()
        recent_messages: deque[float] = deque()
        try:
            while True:
                remaining_seconds = MAX_VOICE_SESSION_SECONDS - (time.monotonic() - session_started)
                if remaining_seconds <= 0:
                    await websocket.send_json({"type": "error", "message": "Voice session timed out. Reconnect to continue."})
                    break
                try:
                    raw_message = await asyncio.wait_for(websocket.receive_text(), timeout=remaining_seconds)
                except asyncio.TimeoutError:
                    await websocket.send_json({"type": "error", "message": "Voice session timed out. Reconnect to continue."})
                    break
                if len(raw_message.encode("utf-8")) > MAX_VOICE_MESSAGE_BYTES:
                    await websocket.close(code=1009)
                    break
                now = time.monotonic()
                while recent_messages and recent_messages[0] <= now - 1:
                    recent_messages.popleft()
                if len(recent_messages) >= 32:
                    await websocket.close(code=1008)
                    break
                recent_messages.append(now)
                try:
                    message = json.loads(raw_message)
                except json.JSONDecodeError:
                    await websocket.send_json({"type": "error", "message": "Invalid voice message."})
                    continue
                if not isinstance(message, dict):
                    await websocket.send_json({"type": "error", "message": "Invalid voice message."})
                    continue
                kind = message.get("type")
                if kind == "audio":
                    encoded = message.get("data")
                    if not isinstance(encoded, str) or len(encoded) > 4 * MAX_AUDIO_CHUNK_BYTES:
                        await websocket.close(code=1009)
                        break
                    try:
                        chunk = base64.b64decode(encoded, validate=True)
                    except (binascii.Error, ValueError):
                        await websocket.send_json({"type": "error", "message": "Invalid audio frame."})
                        continue
                    if not chunk or len(chunk) > MAX_AUDIO_CHUNK_BYTES:
                        await websocket.close(code=1009)
                        break
                    queue.send_realtime(types.Blob(data=chunk, mime_type="audio/pcm;rate=16000"))
                elif kind == "end_audio":
                    queue.send_audio_stream_end()
                elif kind == "close":
                    break
                else:
                    await websocket.send_json({"type": "error", "message": "Unsupported voice message."})
        finally:
            queue.close()
            stream_task.cancel()
            await asyncio.gather(stream_task, return_exceptions=True)
    except WebSocketDisconnect:
        return
    except Exception as exc:
        if is_transient_database_error(exc):
            LOGGER.warning("Voice session database unavailable type=%s", type(exc).__name__)
            message = "Shipment data is temporarily unavailable. Reconnect shortly and check Activity before repeating a change."
            close_code = 1013
        else:
            LOGGER.exception("DispatchOS voice session failed")
            message = "Voice session ended unexpectedly. Please reconnect."
            close_code = 1011
        try:
            await websocket.send_json({"type": "error", "message": message})
            await websocket.close(code=close_code)
        except Exception:
            pass


if FRONTEND_DIST.exists():
    app.mount("/assets", StaticFiles(directory=FRONTEND_DIST / "assets"), name="assets")

    @app.get("/{path:path}")
    def frontend(path: str):
        if path == "api" or path.startswith("api/"):
            raise HTTPException(status_code=404, detail="API route not found.")
        candidate = FRONTEND_DIST / path
        if path and candidate.is_file() and FRONTEND_DIST in candidate.resolve().parents:
            return FileResponse(candidate)
        return FileResponse(FRONTEND_DIST / "index.html")
