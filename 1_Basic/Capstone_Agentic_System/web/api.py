"""FastAPI app: the analyst's web experience.

    GET  /                               the page (web/static/index.html)
    GET  /api/runtime                    models, session backend, whether the specialist is reachable
    POST /api/identify                   training identity -> analyst ID, signed token, their sessions
    POST /api/sessions                   a new investigation session
    GET  /api/sessions                   the analyst's sessions
    GET  /api/sessions/{sid}             one session: its transcript (answers with their saved warnings)
    POST /api/chat                       one analyst message -> answer, warnings, trace summary
    POST /api/confirm                    confirm or decline a pending escalation draft
    GET  /api/traces/{correlation_id}    the trace inspector: one run's full trace row

Every endpoint after /api/identify needs the X-Analyst-Token header and takes the analyst from that
signed token, never from the body or the URL. Sessions and traces are looked up in that analyst's
scope only: another analyst's session or trace answers 404, never its content.
"""

from __future__ import annotations

import json
import logging
from pathlib import Path

from fastapi import Depends, FastAPI, Header, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse
from pydantic import BaseModel, Field

from common import config
from orchestrator.identity import build_user_id, issue_token, normalize_email, verify_token
from orchestrator.runtime import SessionBusy

LOGGER = logging.getLogger(__name__)
STATIC_DIR = Path(__file__).parent / "static"

api = FastAPI(title="Order Exception Control Tower", version=config.APP_VERSION)
_runtime = None


def runtime():
    """Built on first use, so importing the API (tests, tooling) needs no cloud."""
    global _runtime
    if _runtime is None:
        from orchestrator.runtime import Runtime

        _runtime = Runtime()
    return _runtime


def set_runtime(value) -> None:
    """Tests swap in a runtime with a scripted model and in-memory sessions."""
    global _runtime
    _runtime = value


class IdentityRequest(BaseModel):
    full_name: str = Field(min_length=2, max_length=100)
    email: str = Field(min_length=5, max_length=200)


class ChatRequest(BaseModel):
    session_id: str = Field(min_length=1, max_length=100)
    message: str = Field(min_length=1, max_length=2000)


class ConfirmRequest(BaseModel):
    session_id: str = Field(min_length=1, max_length=100)
    confirmation_id: str = Field(min_length=1, max_length=200)
    approved: bool


@api.exception_handler(RequestValidationError)
async def validation_error(request: Request, exc: RequestValidationError) -> JSONResponse:
    fields = [".".join(str(p) for p in e.get("loc", [])[1:]) or "request" for e in exc.errors()]
    return JSONResponse(status_code=422, content={"detail": "Invalid " + ", ".join(fields) + "."})


@api.exception_handler(SessionBusy)
async def busy(request: Request, exc: SessionBusy) -> JSONResponse:
    return JSONResponse(status_code=409, content={"detail": "This investigation is still answering your previous "
                                                            "message. Wait for it, then ask again."})


@api.exception_handler(Exception)
async def unhandled(request: Request, exc: Exception) -> JSONResponse:
    LOGGER.exception("Unhandled request failure")
    return JSONResponse(status_code=500, content={"detail": f"Server error ({type(exc).__name__}). "
                                                            "Check the terminal running the web app."})


def analyst(x_analyst_token: str | None = Header(default=None)) -> str:
    """The calling analyst, from the signed token. Missing, forged or expired -> 401."""
    user_id = verify_token(x_analyst_token)
    if user_id is None:
        raise HTTPException(status_code=401, detail="Sign in again: missing or expired analyst token.")
    return user_id


async def own_session(user_id: str, session_id: str):
    session = await runtime().get_session(user_id, session_id)
    if session is None:
        raise HTTPException(status_code=404, detail="Session not found for this analyst.")
    return session


def session_view(session) -> dict:
    # From session state: list_sessions returns sessions without their events.
    return {"session_id": session.id, "title": (session.state or {}).get("title") or "New investigation",
            "current_order": (session.state or {}).get("current_order_id"),
            "updated": session.last_update_time}


def trace_summary(trace: dict | None) -> dict | None:
    if not trace:
        return None
    return {k: trace.get(k) for k in ("correlation_id", "termination", "latency_s", "model_calls", "tool_calls",
                                      "failures", "tokens", "budgets", "tools", "cited_ids", "invalid_citations")}


@api.get("/")
async def index():
    return FileResponse(STATIC_DIR / "index.html")


@api.get("/api/runtime")
async def runtime_info():
    import httpx

    try:
        async with httpx.AsyncClient(timeout=2) as http:
            reachable = (await http.get(config.FULFILMENT_AGENT_CARD_URL)).status_code == 200
    except httpx.HTTPError:
        reachable = False
    return {"app_version": config.APP_VERSION, "orchestrator_model": config.ORCHESTRATOR_MODEL,
            "specialist_model": config.SPECIALIST_MODEL, "session_backend": config.SESSION_BACKEND,
            "specialist_reachable": reachable, "environment": config.LAB_ENVIRONMENT,
            "identity": "Training identity: the email is not verified."}


@api.post("/api/identify")
async def identify(payload: IdentityRequest):
    try:
        user_id = build_user_id(normalize_email(payload.email))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    sessions = await runtime().list_sessions(user_id)
    # The name is only shown back in the page; it is never stored, logged or sent to the model.
    return {"user_id": user_id, "token": issue_token(user_id), "display_name": payload.full_name.strip().split()[0],
            "sessions": [session_view(s) for s in sessions]}


@api.post("/api/sessions")
async def new_session(user_id: str = Depends(analyst)):
    return session_view(await runtime().create_session(user_id))


@api.get("/api/sessions")
async def my_sessions(user_id: str = Depends(analyst)):
    return {"sessions": [session_view(s) for s in await runtime().list_sessions(user_id)]}


@api.get("/api/sessions/{session_id}")
async def open_session(session_id: str, user_id: str = Depends(analyst)):
    session = await own_session(user_id, session_id)
    return {**session_view(session), "transcript": runtime().transcript(session)}


@api.post("/api/chat")
async def chat(payload: ChatRequest, user_id: str = Depends(analyst)):
    await own_session(user_id, payload.session_id)
    result = await runtime().run_turn(user_id, payload.session_id, payload.message.strip())
    out = result.to_dict()
    out["trace"] = trace_summary(result.trace)
    return out


@api.post("/api/confirm")
async def confirm(payload: ConfirmRequest, user_id: str = Depends(analyst)):
    await own_session(user_id, payload.session_id)
    result = await runtime().confirm(user_id, payload.session_id, payload.confirmation_id, payload.approved)
    out = result.to_dict()
    out["trace"] = trace_summary(result.trace)
    return out


@api.get("/api/traces/{correlation_id}")
async def trace(correlation_id: str, user_id: str = Depends(analyst)):
    """One run's trace row, only if this analyst made the request. From memory, else from the trace file."""
    row = runtime().harness.finished_trace(correlation_id)
    if row is None:
        path = config.TRACES_DIR / "orchestrator.jsonl"
        if path.exists():
            for line in reversed(path.read_text(encoding="utf-8").splitlines()):
                if f'"{correlation_id}"' in line:
                    row = json.loads(line)
                    break
    if row is None or row.get("user") != user_id:
        raise HTTPException(status_code=404, detail="Trace not found for this analyst.")
    return row
