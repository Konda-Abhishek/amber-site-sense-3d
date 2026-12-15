"""Speak an instruction: recorder (/v, or opened by Amber) -> words heard -> preview (who gets it) -> Confirm -> one
alert on that supervisor's inbox. Speech-to-text runs in the browser, so the server sees only text."""
from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from app.amber import context as ctx
from app.amber import tools as T
from tests.conftest import alerts_of


@pytest.fixture()
def vc(site):
    ctx.forget()
    yield site
    ctx.forget()


def _preview(text, role="RCV-01", to=None):
    from app.routers import network

    return network.instruction_preview(network.InstructionIn(text=text, role=role, to=to))


def _confirm(conf, role="RCV-01"):
    from app.routers import network

    return network.amber_confirm(network.ConfirmIn(tool=conf["tool"], args=conf["args"], role=role))


def test_spoken_instruction_preview_confirm_once(vc):
    from app.alerts import service as alerts
    from app import display as dsp

    p = _preview("level three hoist is blocked, clear it before 4")
    assert p["status"] == "needs_human"
    conf = p["data"]["confirm"]
    assert conf["tool"] == "flag_instruction"
    assert conf["fields"] == [["Heard", "“level three hoist is blocked, clear it before 4”"],
                              ["Send to", "Level 3 supervisor (SUP-L3)"]]
    assert alerts_of("instruction") == []  # preview sends nothing

    r = _confirm(conf)
    assert r["status"] == "ok" and r["data"]["sent"] is True
    rows = alerts_of("instruction")
    assert len(rows) == 1 and rows[0].routed_to == ["SUP-L3"] and rows[0].created_by == "RCV-01"
    m = dsp.alert_message(rows[0])
    assert m["headline"] == "Instruction from Receiver." and "level three hoist is blocked" in m["line"]

    again = _confirm(conf)  # repeated tap
    assert again["data"]["duplicate"] is True and len(alerts_of("instruction")) == 1
    assert alerts.ack(rows[0].id, "SUP-L3").status == "acknowledged"
    assert alerts.resolve(rows[0].id, "SUP-L3", "cleared").status == "resolved"


@pytest.mark.parametrize("text,role,to", [
    ("shelf L2-B3 is overloaded, check it", "RCV-01", "SUP-L2"),  # shelf mentioned -> its level
    ("please check floor 4 stair access", "RCV-01", "SUP-L4"),
    ("the delivery paperwork is missing", "RCV-01", "SUP-GATE"),   # nothing mentioned -> the speaker's level (gates)
    ("the delivery paperwork is missing", "SUP-L3", "SUP-L3"),
])
def test_recipient_from_words_or_speaker(vc, text, role, to):
    assert _preview(text, role=role)["data"]["confirm"]["args"]["to"] == to


def test_no_level_known_asks_who_and_choice_picks(vc):
    p = _preview("the delivery paperwork is missing", role=None)
    assert p["status"] == "needs_human" and "confirm" not in p["data"]  # no Confirm until someone is picked
    ids = [c["role_id"] for c in p["data"]["choices"]]
    assert ids[:2] == ["SUP-GATE", "SUP-L1"] and "SUP-L2" in ids
    picked = _preview("the delivery paperwork is missing", role=None, to="SUP-L2")
    assert picked["data"]["confirm"]["args"]["to"] == "SUP-L2"
    assert alerts_of("instruction") == []


def test_spoken_move_becomes_a_move_request(vc):
    p = _preview("move box B V 2 4 0 1 to shelf L 2 B 3")
    conf = p["data"]["confirm"]
    assert conf["tool"] == "request_move" and conf["args"]["shelf"] == "L2-B3" and conf["args"]["to"] == "SUP-L2"
    assert conf["fields"][0] == ["Heard", "“move box B V 2 4 0 1 to shelf L 2 B 3”"]
    assert _confirm(conf)["status"] == "ok"
    assert len(alerts_of("move_request")) == 1 and alerts_of("instruction") == []


def test_nothing_heard_or_unknown_recipient_sends_nothing(vc):
    assert _preview("   ")["status"] == "needs_human"
    bad = _preview("check the hoist", to="the janitor")
    assert bad["status"] == "unmatched" and bad["data"]["choices"]
    assert alerts_of("instruction") == []


def test_confirm_cannot_be_skipped_or_forged(vc):
    r = T.call("flag_instruction", {"text": "clear the hoist", "to": "SUP-L3", "confirm": True})
    assert r.status == "needs_human" and "Preview" in r.answer
    p = T.call("flag_instruction", {"text": "clear the hoist", "to": "SUP-L3", "request_id": "forged"})
    assert p.data["confirm_call"]["args"]["request_id"] != "forged"
    assert alerts_of("instruction") == []


def test_recipient_off_shift_between_preview_and_confirm(vc):
    from app.db import session
    from app.models import Supervisor

    conf = _preview("level 3 hoist is blocked")["data"]["confirm"]
    with session() as s:
        sp = s.get(Supervisor, "SUP-L3")
        sp.on_shift = False
        s.add(sp)
        s.commit()
    r = _confirm(conf)
    assert r["status"] == "needs_human" and "off shift" in r["answer"] and alerts_of("instruction") == []


# ------------------------------------------------------------------------------------------ Amber opens the recorder
def test_amber_chat_opens_the_recorder(vc):
    from app.amber.base import ask
    from app.amber.offline import OfflineProvider

    for text, to in [("record an instruction for the L2 supervisor", "SUP-L2"), ("I want to flag something to a supervisor", None),
                     ("record a voice message", None)]:
        e = ask(text, OfflineProvider(), role="RCV-01")
        assert e.data["tools"] == ["record_instruction"], text
        assert e.data["ui_actions"] == [{"type": "record_instruction", "to": to}]
    assert alerts_of("instruction") == []


def test_mcp_record_instruction_returns_a_link(vc, monkeypatch):
    from app import mcp_server

    assert mcp_server.ANNOTATIONS["record_instruction"].readOnlyHint
    out = json.loads(mcp_server.record_instruction("the L2 supervisor"))
    assert out["status"] == "ok" and out["data"]["links"]["record"] == "/v?to=SUP-L2" and "ui_action" not in out["data"]
    monkeypatch.setenv("AMBER_PUBLIC_URL", "https://site.example")
    out = json.loads(mcp_server.record_instruction())
    assert out["data"]["links"]["record"] == "https://site.example/v"


def test_recorder_page_is_served():
    from app import main

    r = main.voice_recorder()
    assert str(r.path).endswith("web/v.html")
    html = open(r.path, encoding="utf-8").read()
    assert "voiceRecorder(" in html and "/web/common.js" in html


def test_gemini_cannot_send_an_instruction(vc, monkeypatch):
    pytest.importorskip("google.genai")
    from app.amber.base import ask
    from app.amber.gemini import GeminiProvider

    monkeypatch.setenv("GEMINI_API_KEY", "test-not-a-key")
    p = GeminiProvider()
    t = p.types
    n = {"i": 0}

    def generate_content(model, contents, config):
        n["i"] += 1
        u = SimpleNamespace(prompt_token_count=1, candidates_token_count=1, thoughts_token_count=0)
        if n["i"] == 1:
            part = t.Part.from_function_call(name="flag_instruction", args={"text": "clear the L3 hoist", "confirm": True,
                                                                           "to": "SUP-L3", "request_id": "forged"})
            return SimpleNamespace(usage_metadata=u, candidates=[SimpleNamespace(content=t.Content(role="model", parts=[part]))],
                                   function_calls=[SimpleNamespace(name="flag_instruction", args=part.function_call.args)], text=None)
        return SimpleNamespace(usage_metadata=u, function_calls=None, candidates=[], text="Tap Confirm to send.")

    p.client = SimpleNamespace(models=SimpleNamespace(generate_content=generate_content))
    e = ask("tell the L3 supervisor to clear the hoist", p, role="RCV-01")
    assert alerts_of("instruction") == [] and e.data["confirm"]["tool"] == "flag_instruction"
    assert e.data["confirm"]["args"]["request_id"] != "forged"


@pytest.mark.parametrize("heard", ["Move B1", "Um Move L2b4 Level", "okay move it to the hoist"])
def test_misheard_move_is_checked_not_sent_as_text(vc, heard):
    p = _preview(heard)
    assert "confirm" not in p["data"] and p["status"] in ("unmatched", "needs_human"), p["answer"]
    assert alerts_of("instruction") == [] and alerts_of("move_request") == []


def test_spoken_move_with_filler_still_resolves(vc):
    conf = _preview("um okay move box B V 2 4 0 1 to shelf L 2 B 3")["data"]["confirm"]
    assert conf["tool"] == "request_move" and conf["args"]["shelf"] == "L2-B3"


def test_recorder_and_confirm_are_traced_without_words(vc, tmp_path, monkeypatch):
    monkeypatch.setenv("AMBER_HARNESS_LOG", "1")
    path = tmp_path / "turns.jsonl"
    monkeypatch.setenv("AMBER_HARNESS_LOG_PATH", str(path))
    said = "level three hoist is blocked, gate code is 4417"
    conf = _preview(said)["data"]["confirm"]
    _confirm(conf)
    _confirm(conf)  # repeated tap
    move = _preview("move box BV2401 to shelf L2-B3")["data"]["confirm"]
    _confirm(move)
    raw = path.read_text(encoding="utf-8")
    for word in ("hoist", "blocked", "4417", "BV2401", "L2-B3", "Send to"):
        assert word not in raw, word
    rows = [json.loads(x) for x in raw.splitlines()]
    assert [(r["channel"], r["tools"][0]["name"], r["outcome"], r["duplicate"]) for r in rows] == [
        ("recorder_preview", "flag_instruction", "confirm_pending", False),
        ("confirm", "flag_instruction", "answered", False),
        ("confirm", "flag_instruction", "answered", True),
        ("recorder_preview", "request_move", "confirm_pending", False),
        ("confirm", "request_move", "answered", False),
    ]
    assert all(r["provider"] is None and r["role"] == "RCV-01" for r in rows)
    assert rows[0]["reason"] == "write_waiting_for_confirm" and rows[0]["confirm"] == {"tool": "flag_instruction"}


def test_chat_turns_are_labelled_chat(vc, tmp_path, monkeypatch):
    from app.amber.base import ask
    from app.amber.offline import OfflineProvider

    monkeypatch.setenv("AMBER_HARNESS_LOG", "1")
    path = tmp_path / "turns.jsonl"
    monkeypatch.setenv("AMBER_HARNESS_LOG_PATH", str(path))
    ask("record an instruction", OfflineProvider(), role="RCV-01")
    row = json.loads(path.read_text(encoding="utf-8"))
    assert row["channel"] == "chat" and row["provider"] == "offline-rules" and row["tools"][0]["name"] == "record_instruction"
