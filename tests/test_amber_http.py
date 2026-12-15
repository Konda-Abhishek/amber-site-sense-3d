"""The write path over HTTP, exactly what the phone calls: chat previews, a person confirms, an alert.

"Exactly once" here means one submitted confirmation produces one alert. The shared write path has no
replay protection: posting the same confirmation again raises a second alert, and a test below pins
that so nobody mistakes this for dedupe. These tests start where the transcript arrives, so they prove
the transcript-to-alert path and say nothing about microphone accuracy.
"""
from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from tests.conftest import alerts_of

WRITE_TEXT = "notify the L3 supervisor that the hoist is blocked"


@pytest.fixture()
def client(site, monkeypatch):
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.setenv("AMBER_PROVIDER", "offline")
    from app.main import app

    return TestClient(app)  # no `with`: the lifespan (camera threads) does not start


def _preview(client, text=WRITE_TEXT):
    r = client.post("/api/amber/chat", json={"text": text, "role": "SUP-L2", "history_id": "http-1"})
    assert r.status_code == 200
    body = r.json()
    assert body["status"] == "needs_human"
    return body["data"]["confirm"]


def test_chat_previews_a_write_and_sends_nothing(client):
    confirm = _preview(client)
    assert confirm["tool"] == "notify_role"
    assert confirm["args"]["confirm"] is True  # the confirm call itself is what sends
    assert alerts_of("amber_message") == []


def test_one_submission_sends_one_alert_the_supervisor_can_read(client):
    confirm = _preview(client)
    r = client.post("/api/amber/confirm", json={"tool": confirm["tool"], "args": confirm["args"], "role": "SUP-L2"})
    assert r.status_code == 200 and r.json()["status"] == "ok"
    assert len(alerts_of("amber_message")) == 1
    listed = client.get("/api/alerts", params={"role": confirm["args"]["role"]}).json()["alerts"]
    assert [a["type"] for a in listed].count("amber_message") == 1


def test_replaying_the_same_confirm_sends_a_second_alert(client):
    """Documents the current limit: the shared path does not dedupe a repeated confirmation."""
    confirm = _preview(client)
    payload = {"tool": confirm["tool"], "args": confirm["args"], "role": "SUP-L2"}
    for _ in range(2):
        assert client.post("/api/amber/confirm", json=payload).status_code == 200
    assert len(alerts_of("amber_message")) == 2


def test_confirm_rejects_a_tool_that_is_not_a_write(client):
    r = client.post("/api/amber/confirm", json={"tool": "find_material", "args": {"query": "BV2401"}})
    assert r.status_code == 400


def test_unknown_role_offers_choices_and_sends_nothing(client):
    r = client.post("/api/amber/chat", json={"text": "notify the king of nowhere that the hoist is blocked"})
    body = r.json()
    assert body["status"] != "ok"
    assert not body["data"].get("confirm")
    assert alerts_of("amber_message") == []


def test_a_question_never_changes_the_carton(client):
    from sqlmodel import select

    from app.db import session
    from app.models import Carton

    r = client.post("/api/amber/chat", json={"text": "where does BV2401 go", "role": "SUP-L2"})
    assert r.json()["status"] == "ok"
    with session() as s:
        c = s.exec(select(Carton).where(Carton.label_code.like("%BV2401"))).first()
        assert c is not None
        assert c.dest_shelf_id == "L2-B2"
