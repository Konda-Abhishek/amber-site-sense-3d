"""The runtime harness: one outcome rule for every provider, one write guard, one thin opt-in trace."""
from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from app.amber import harness as H
from app.amber import tools as T
from app.envelope import env


def _preview():
    return env("needs_human", "Send to the L3 supervisor: hoist blocked? Tap Confirm to send.", confidence=1.0,
               human_action="Confirm sending this message.",
               data={"needs_confirmation": True, "confirm_call": {"tool": "notify_role", "args": {}}})


def test_outcome_for_each_kind_of_tool_result():
    answered = env("ok", "Shelf L2-B2.", confidence=1.0, sources=[{"type": "carton", "id": "BV2401"}])
    assert H.decide([answered])[2] == "answered"
    assert H.decide([answered], has_sources=False)[0] == "needs_human"  # an answer with nothing behind it
    assert H.decide([])[2] == "failed"
    assert H.decide([env("error", "find_material failed: KeyError.", confidence=0.0)])[2] == "failed"
    assert H.decide([env("unmatched", "Not in the records.", confidence=0.0)])[2] == "needs_human"
    assert H.decide([_preview()])[2] == "confirm_pending"
    choices = [{"label": "Gate 1", "say": "gate 1"}, {"label": "Gate 2", "say": "gate 2"}]
    assert H.decide([env("unmatched", "Which gate?", confidence=0.0)], {"choices": choices})[2] == "clarify"


def test_confirm_wording_is_unchanged():
    status, human, outcome, reason = H.decide([_preview()], {"confirm": {"tool": "notify_role", "preview": "x"}})
    assert status == "needs_human"
    assert human == "Tap Confirm to do it, or ignore to cancel." == reason


def test_write_args_never_confirms_itself():
    args = H.write_args("notify_role", {"role": "SUP-L3", "message": "x", "confirm": True, "actor": "model"},
                        T.WRITE_TOOLS)
    assert args["confirm"] is False and "actor" not in args
    assert H.write_args("find_material", {"query": "BV2401"}, T.WRITE_TOOLS) == {"query": "BV2401"}


def test_reason_labels_are_a_fixed_vocabulary():
    assert H.reason_label("answered", []) is None
    assert H.reason_label("confirm_pending", []) == "write_waiting_for_confirm"
    assert H.reason_label("clarify", []) == "choice_offered"
    assert H.reason_label("failed", []) == "no_tool_result"
    assert H.reason_label("failed", [{"status": "error"}]) == "tool_error"
    assert H.reason_label("needs_human", [{"status": "unmatched"}]) == "not_in_records"
    assert H.reason_label("needs_human", [{"status": "needs_human"}]) == "person_must_check"
    assert H.reason_label("needs_human", [{"status": "ok"}]) == "no_source"
    assert set(H.REASONS) == {"write_waiting_for_confirm", "choice_offered", "no_tool_result", "tool_error",
                              "not_in_records", "person_must_check", "no_source"}


def test_trace_is_off_unless_asked(site, tmp_path, monkeypatch):
    monkeypatch.delenv("AMBER_HARNESS_LOG", raising=False)
    monkeypatch.setenv("AMBER_HARNESS_LOG_PATH", str(tmp_path / "turns.jsonl"))
    from app.amber.base import ask
    from app.amber.offline import OfflineProvider

    e = ask("where does BV2401 go", OfflineProvider(), history_id="off")
    assert e.data["outcome"] == "answered"
    assert not (tmp_path / "turns.jsonl").exists()


def test_default_trace_path_is_outside_the_repo(monkeypatch):
    monkeypatch.delenv("AMBER_HARNESS_LOG_PATH", raising=False)
    repo = Path(__file__).resolve().parents[1]  # the clone: /output under it is served by the web app
    assert repo not in H.log_path().resolve().parents


def test_trace_keeps_no_words_from_the_person(site, tmp_path, monkeypatch):
    monkeypatch.setenv("AMBER_HARNESS_LOG", "1")
    path = tmp_path / "turns.jsonl"
    monkeypatch.setenv("AMBER_HARNESS_LOG_PATH", str(path))
    from app.amber.base import ask
    from app.amber.offline import OfflineProvider

    said = "notify the L3 supervisor that the hoist is blocked and the gate code is 4417"
    e = ask(said, OfflineProvider(), role="SUP-L2", history_id="h1")
    assert e.data["outcome"] == "confirm_pending"
    raw = path.read_text(encoding="utf-8")
    for word in ("hoist", "blocked", "4417", "gate code", "Send to the"):
        assert word not in raw  # no transcript, no arguments, no preview text
    rows = [json.loads(x) for x in raw.splitlines()]
    assert len(rows) == 1
    row = rows[0]
    assert "question" not in row and "args" not in row
    assert row["status"] == "needs_human" and row["outcome"] == "confirm_pending"
    assert row["reason"] == "write_waiting_for_confirm"
    assert row["tools"] == [{"name": "notify_role", "status": "needs_human"}]
    assert row["confirm"] == {"tool": "notify_role"}
    assert row["provider"] == "offline-rules" and row["role"] == "SUP-L2"
    assert row["fallback"] is False and row["sources"] == 1


def test_trace_failure_never_breaks_a_chat_turn(site, tmp_path, monkeypatch):
    monkeypatch.setenv("AMBER_HARNESS_LOG", "1")
    blocker = tmp_path / "not-a-directory"
    blocker.write_text("x", encoding="utf-8")
    monkeypatch.setenv("AMBER_HARNESS_LOG_PATH", str(blocker / "turns.jsonl"))  # mkdir under a file fails
    from app.amber.base import ask
    from app.amber.offline import OfflineProvider

    e = ask("where does BV2401 go", OfflineProvider(), history_id="broken")
    assert e.status == "ok" and e.data["outcome"] == "answered"


def test_claude_cannot_confirm_its_own_write(site, monkeypatch):
    pytest.importorskip("anthropic")
    from app.alerts.service import open_alerts
    from app.amber import context as ctx

    try:
        from app.amber.anthropic import AnthropicProvider
    except SyntaxError as ex:  # older commits ship a broken f-string in that file; main has the fix
        pytest.skip(f"app/amber/anthropic.py does not compile on this commit: {ex.msg} (line {ex.lineno})")

    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-not-a-key")
    p = AnthropicProvider()
    rounds = []

    def fake_create(messages):
        rounds.append(messages)
        usage = SimpleNamespace(input_tokens=10, output_tokens=5)
        if len(rounds) == 1:  # the model asks to send it and tries to confirm it in the same breath
            return SimpleNamespace(usage=usage, stop_reason="tool_use",
                                   content=[SimpleNamespace(type="tool_use", id="t1", name="notify_role",
                                                            input={"role": "L3 supervisor", "message": "hoist blocked",
                                                                   "confirm": True})])
        return SimpleNamespace(usage=usage, stop_reason="end_turn",
                               content=[SimpleNamespace(type="text", text="Tap Confirm to send.")])

    monkeypatch.setattr(p, "_create", fake_create)
    reply, envs, _ = p.chat("tell the L3 supervisor the hoist is blocked", ctx.make("SUP-L2", None, "claude"), None)
    assert envs[0].data["needs_confirmation"] is True
    assert envs[0].data["confirm_call"]["args"]["confirm"] is True
    assert not [a for a in open_alerts() if a.type == "amber_message"]
    assert reply == "Tap Confirm to send."
