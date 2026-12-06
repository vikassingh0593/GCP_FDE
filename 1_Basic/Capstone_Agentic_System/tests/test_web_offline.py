"""Step 7 offline: identity tokens, the API's isolation between analysts, one message at a time per
session, sessions that survive a restart WITH their warnings, the deadline answer saved, and masked
answer text. Scripted model, in-memory or temporary SQLite sessions, no cloud."""

from __future__ import annotations

import asyncio
import time

import pytest
from fastapi.testclient import TestClient
from google.adk.sessions import DatabaseSessionService, InMemorySessionService

from common import config, results
from orchestrator import identity
from orchestrator.tools import query
from tests.test_harness_offline import ScriptedLlm

ORDER_ROW = {"order_id": "ORD-78421", "order_type": "B2C", "shipping_city": "Bengaluru", "sku": "SKU-74512",
             "quantity": 40, "warehouse_id": "WH-BLR-01", "status": "SHIPPED", "status_reason_code": None,
             "carrier": "Blue Dart", "tracking_number": "BD1", "placed_at": None, "promised_delivery_at": None,
             "last_updated_at": None, "extracted_at": None, "payment_hold": False}
REAL_ID = results.evidence_id("ORD", "ORD-78421")


@pytest.fixture(autouse=True)
def offline(monkeypatch, tmp_path):
    monkeypatch.setattr(config, "LOGS_DIR", tmp_path / "logs")
    monkeypatch.setattr(config, "TRACES_DIR", tmp_path / "traces")
    monkeypatch.setattr(query, "run_query", lambda sql, params, source: [ORDER_ROW])


def make_runtime(session_service=None, script=None):
    from orchestrator.runtime import Runtime

    rt = Runtime(session_service=session_service or InMemorySessionService())
    rt.app.root_agent.model = ScriptedLlm(model="scripted", script=script or [
        {"name": "get_order", "args": {"order_id": "ORD-78421"}},
        f"OUTCOME: check_next\nCAUSE: none\nFULFILABLE: not_applicable\nANSWER: Shipped [{REAL_ID}] "
        "[EV-ORD-ORD-00000-ffffff]. Call +91 98000 78401."])
    return rt


# --- identity ------------------------------------------------------------------------------------

def test_the_user_id_is_stable_and_never_the_email():
    uid = identity.build_user_id(" Analyst@Example.com ")
    assert uid == identity.build_user_id("analyst@example.com") and "example" not in uid


def test_tokens_are_signed_and_expire():
    token = identity.issue_token("analyst-abc", now=1000)
    assert identity.verify_token(token, now=1001) == "analyst-abc"
    assert identity.verify_token(token, now=1000 + identity.TOKEN_TTL_SECONDS + 1) is None       # expired
    user, expires, sig = token.rsplit(".", 2)
    assert identity.verify_token(f"analyst-other.{expires}.{sig}", now=1001) is None            # forged
    assert identity.verify_token("garbage", now=1001) is None and identity.verify_token(None) is None


# --- the API -------------------------------------------------------------------------------------

@pytest.fixture
def client():
    from web import api

    api.set_runtime(make_runtime())
    yield TestClient(api.api)
    api.set_runtime(None)


def sign_in(client, email):
    r = client.post("/api/identify", json={"full_name": "Test Analyst", "email": email})
    assert r.status_code == 200
    return {"X-Analyst-Token": r.json()["token"]}


def test_every_endpoint_needs_a_valid_token(client):
    assert client.post("/api/sessions").status_code == 401
    assert client.get("/api/sessions", headers={"X-Analyst-Token": "analyst-x.9999999999.forged"}).status_code == 401


def test_a_turn_through_the_api_returns_the_answer_warnings_and_trace(client):
    me = sign_in(client, "a@example.com")
    sid = client.post("/api/sessions", headers=me).json()["session_id"]
    r = client.post("/api/chat", headers=me, json={"session_id": sid, "message": "Why is ORD-78421 late?"}).json()
    assert r["header"]["outcome"] == "check_next" and r["trace"]["tool_calls"] == 1
    assert any("Unverified evidence IDs" in w for w in r["warnings"])
    assert "[phone]" in r["answer"] and "98000" not in r["answer"]                    # masked
    assert client.get(f"/api/traces/{r['correlation_id']}", headers=me).status_code == 200


def test_another_analyst_sees_nothing(client):
    me, other = sign_in(client, "a@example.com"), sign_in(client, "b@example.com")
    sid = client.post("/api/sessions", headers=me).json()["session_id"]
    cid = client.post("/api/chat", headers=me, json={"session_id": sid, "message": "ORD-78421?"}).json()["correlation_id"]
    assert client.get(f"/api/sessions/{sid}", headers=other).status_code == 404
    assert client.post("/api/chat", headers=other, json={"session_id": sid, "message": "hi"}).status_code == 404
    assert client.get(f"/api/traces/{cid}", headers=other).status_code == 404
    assert client.get("/api/sessions", headers=other).json()["sessions"] == []


def test_a_second_message_on_a_busy_session_is_refused(client):
    from web import api

    me = sign_in(client, "a@example.com")
    sid = client.post("/api/sessions", headers=me).json()["session_id"]
    api.runtime()._busy.add(sid)                        # the first message is still being answered
    assert client.post("/api/chat", headers=me, json={"session_id": sid, "message": "again"}).status_code == 409


# --- sessions survive a restart, with their warnings ----------------------------------------------

def test_a_reopened_session_keeps_its_answers_and_warnings(tmp_path):
    db = f"sqlite+aiosqlite:///{tmp_path / 'sessions.db'}"

    async def first_process():
        rt = make_runtime(DatabaseSessionService(db_url=db))
        session = await rt.create_session("analyst-a")
        await rt.run_turn("analyst-a", session.id, "Why is ORD-78421 late?")
        return session.id

    async def second_process(sid):
        rt = make_runtime(DatabaseSessionService(db_url=db))          # a fresh process, same database
        return rt.transcript(await rt.get_session("analyst-a", sid)), await rt.get_session("analyst-b", sid)

    sid = asyncio.run(first_process())
    transcript, other = asyncio.run(second_process(sid))
    answer = [t for t in transcript if t["role"] == "agent"][-1]
    assert any("Unverified evidence IDs" in w for w in answer["warnings"]) and answer["correlation_id"]
    assert "98000" not in answer["text"]                                # masked before it was saved
    assert other is None                                                # another analyst's key finds nothing


def test_a_deadline_answer_is_saved_in_the_session(monkeypatch):
    from orchestrator import runtime as runtime_module

    def slow(sql, params, source):
        time.sleep(3)
        return [ORDER_ROW]

    rt = make_runtime()                    # built first: the policy refuses a deadline below its 90 s budget
    monkeypatch.setattr(query, "run_query", slow)
    monkeypatch.setattr(runtime_module.config, "REQUEST_DEADLINE_SECONDS", 1)

    async def go():
        session = await rt.create_session("analyst-a")
        await rt.run_turn("analyst-a", session.id, "Why is ORD-78421 late?")
        return rt.transcript(await rt.get_session("analyst-a", session.id))

    transcript = asyncio.run(go())
    agent = [t for t in transcript if t["role"] == "agent"]
    assert agent and agent[-1]["text"].startswith("OUTCOME: partial") and agent[-1]["warnings"]
