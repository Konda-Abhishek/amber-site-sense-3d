"""Ask Amber inside Shared Perception: the latest photo scan rides along in `screen.shared_scan`, lands in Amber's
context block, and "this / it / its shelf" resolve to the scanned item without the person typing a code."""
from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from app.amber import context as ctx

CODE = "KYC1:DR5131"  # belongs on L0-G3


@pytest.fixture()
def client(site, monkeypatch):
    from app.main import app

    for k in ("ANTHROPIC_API_KEY", "GEMINI_API_KEY"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("AMBER_PROVIDER", "offline")
    ctx.forget()
    yield TestClient(app)
    ctx.forget()


def _scan(**over):
    base = {"kind": "aisle", "level": 0, "item_code": CODE, "detected_place": "Rack L0-G1", "expected_place": "L0-G3",
            "status": "ok", "answer": "DR5131 is resting on L0-G1. It belongs on L0-G3. Move it.",
            "human_action": "Move it to Level 0, shelf L0-G3.", "needs_human": True, "camera_id": "SHARED-ab12cd34"}
    return {**base, **over}


def _chat(client, text, scan=None, hid="share-test", **screen):
    body = {"text": text, "role": "RCV-01", "history_id": hid,
            "screen": {"tab": "share", **({"shared_scan": scan} if scan else {}), **screen}}
    r = client.post("/api/amber/chat", json=body)
    assert r.status_code == 200, r.text
    return r.json()


def test_scan_is_in_the_context_block_and_sanitised():
    c = ctx.make("RCV-01", {"tab": "share", "shared_scan": {**_scan(), "evil": "x", "answer": "a\nb" * 200}}, "h")
    assert c["shared_scan"]["item_code"] == CODE and "evil" not in c["shared_scan"]
    assert len(c["shared_scan"]["answer"]) <= 200 and "\n" not in c["shared_scan"]["answer"]
    blk = ctx.block(c)
    assert "Shared Perception" in blk and CODE in blk and "Rack L0-G1" in blk and "L0-G3" in blk
    assert ctx.scan_code(c) == CODE
    assert "Shared Perception" not in ctx.block(ctx.make("RCV-01", {"tab": "ask"}, "h"))  # no scan, no line
    assert ctx.clean_scan("nonsense") is None and ctx.scan_code(ctx.make(None, {"tab": "share"})) is None


def test_is_this_in_the_right_place_uses_the_scanned_item(client):
    e = _chat(client, "Is this in the right place?", _scan())
    a = e["answer"]  # Amber's display layer writes L0-G1 as "Ground floor, Shelf G1"
    assert a.lower().startswith("no") and "Shelf G1" in a and "Shelf G3" in a and "DR5131" in a
    assert e["data"]["context"]["tab"] == "share"
    ok = _chat(client, "is this in the right place?", _scan(detected_place="Rack L0-G3"))
    assert ok["answer"].lower().startswith("yes")


def test_where_does_this_go_resolves_without_typing_a_code(client):
    e = _chat(client, "Where does this go?", _scan())
    assert e["status"] == "ok" and "Shelf G3" in e["answer"] and "DR5131" in e["answer"]
    # without a scan the same words resolve to nothing in particular
    assert "DR5131" not in _chat(client, "Where does this go?", None, hid="share-none")["answer"]


def test_what_next_blink_and_damage_follow_the_scan(client):
    nxt = _chat(client, "What should I do next?", _scan())
    assert "Move it to" in nxt["answer"] and "Shelf G3" in nxt["answer"]
    blink = _chat(client, "blink its shelf", _scan())
    assert "locate" in blink["data"].get("tools", []) or blink["data"].get("_tool") == "locate"
    dmg = _chat(client, "report damage on this: crushed corner", _scan())
    assert dmg["data"].get("confirm", {}).get("tool") == "report_damage"
    assert dmg["data"]["confirm"]["args"]["carton_code"].endswith("DR5131")


def test_notify_the_supervisor_previews_a_message_about_the_scan(client):
    e = _chat(client, "Notify the supervisor", _scan(level=3, detected_place="Level 3"))
    c = e["data"]["confirm"]
    assert c["tool"] == "notify_role" and c["args"]["role"] == "SUP-L3" and "DR5131" in c["args"]["message"]
    assert e["status"] == "needs_human"  # a write: nothing is sent until the person confirms


def test_confirm_keeps_history_id(client):
    e = _chat(client, "Notify the supervisor", _scan(), hid="share-confirm")
    c = e["data"]["confirm"]
    r = client.post("/api/amber/confirm", json={"tool": c["tool"], "args": c["args"], "role": "RCV-01",
                                                "history_id": "share-confirm"})
    assert r.status_code == 200
    assert any("confirmed notify_role" in t["user"] for t in ctx.history("share-confirm"))
