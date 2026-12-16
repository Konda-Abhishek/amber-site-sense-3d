"""The Investigation Pack's AI agents, with a fake Gemini that behaves like the real one (calls its tools, then
answers). Checks: agents really drive the work, facts come from tool results, bad output falls back, events stream."""
from __future__ import annotations

from types import SimpleNamespace

import numpy as np
import pytest

from app.amber.packs import agents as AG
from app.amber.packs import investigations as P


class FakeGemini:
    """generate_content: an agent with tools first calls each tool (with `args_for`), then answers `finding`;
    the coordinator (no tools) answers `coordinator`."""

    def __init__(self, coordinator="", finding="Checked.", call_tools=True, fail=False, args_for=None):
        self.coordinator, self.finding, self.call_tools, self.fail = coordinator, finding, call_tools, fail
        self.args_for = args_for or (lambda name: {})
        self.calls = []
        self.models = SimpleNamespace(generate_content=self.generate_content)

    def generate_content(self, model, contents, config):
        self.calls.append(config.system_instruction)
        if self.fail:
            raise ConnectionError("network down")
        tools = [d.name for t in (config.tools or []) for d in t.function_declarations]
        usage = SimpleNamespace(prompt_token_count=100, candidates_token_count=20, thoughts_token_count=0)
        if tools and self.call_tools and len(contents) == 1:
            fcs = [SimpleNamespace(name=n, args=self.args_for(n)) for n in tools]
            return SimpleNamespace(function_calls=fcs, text="", candidates=[SimpleNamespace(content="model turn")],
                                   usage_metadata=usage)
        text = self.coordinator if not tools else self.finding
        return SimpleNamespace(function_calls=[], text=text, candidates=[], usage_metadata=usage)


@pytest.fixture()
def played(site):
    from app import display
    from app.settings import cameras_cfg
    from app.vision.scripted import ScriptedPipeline, load

    display.forget()
    frame = np.zeros((720, 1280, 3), np.uint8)
    for cam in cameras_cfg():
        if cam.get("script"):
            p = ScriptedPipeline(cam, load(cam["script"]))
            p.start()
            t, end = 0.0, max([e["t"] for e in p.events] + [0]) + 1
            while t <= end:
                p.process(frame, t)
                t += 0.2
    return site


@pytest.fixture()
def gemini(monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "test-key")
    monkeypatch.delenv("AMBER_PACK_AGENTS", raising=False)

    def use(fake):
        monkeypatch.setattr(AG, "client", lambda: fake)
        return fake

    return use


def _modes(e):
    return {w["worker"]: w["mode"] for w in e.data["workers"]}


def test_no_key_means_code_workers(played, monkeypatch):
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    e = P.investigate_lost_box("DM0401")
    assert set(_modes(e).values()) == {"code"} and e.data["ai"]["mode"] == "code"


def test_agents_investigate_and_the_coordinator_answers(played, gemini):
    fake = gemini(FakeGemini(coordinator="DM0401 was last confirmed on L2-B1, not its shelf; move it back to L2-B2.",
                             args_for=lambda n: {"box_codes": ["DM0401"]}))
    e = P.investigate_lost_box("DM0401")
    assert set(_modes(e).values()) == {"agent"}  # every camera worker and the scans worker was an agent
    assert e.answer.startswith("DM0401 was last confirmed on L2-B1")  # the coordinator's words
    assert e.data["journeys"][0]["last"]["shelf_id"] == "L2-B1"      # facts from the tools
    ai = e.data["ai"]
    assert ai["mode"] == "agents" and ai["agents"] == 6 and ai["tokens"]["in"] > 0 and ai["cost_usd"] > 0
    agent_steps = [s for s in e.data["steps"] if s.startswith("🤖 Agent ")]
    assert [s.split(" · ")[0] for s in agent_steps] == [f"🤖 Agent {n}" for n in range(1, 7)]  # numbered, in order
    assert any(" · Floor 2 Store aisle (" in s and "scan_camera_footage(['DM0401'])" in s for s in agent_steps)
    assert e.data["steps"][-1].startswith("🤖 Agent 6 · coordinator")
    assert not any("gemini" in s.lower() for s in e.data["steps"])  # no model names shown
    assert sum("camera agent for" in c for c in fake.calls) == 8  # 4 cameras x (call tools, then answer)


def test_an_agent_cannot_move_a_box_with_words(played, gemini):
    gemini(FakeGemini(finding="DM0401 is on shelf L4-D9.", coordinator="DM0401 is on L4-D9.",
                      args_for=lambda n: {"box_codes": ["DM0401"]}))
    e = P.investigate_lost_box("DM0401")
    assert e.data["journeys"][0]["last"]["shelf_id"] == "L2-B1"  # positions come from tool results
    assert "L4-D9" not in e.answer and e.answer.startswith(e.data["checked_answer"][:30])
    assert e.data["ai"]["coordinator"]["rejected"] == ["L4-D9"]
    assert any("not in the evidence" in s for s in e.data["steps"])


def test_an_agent_that_does_not_look_is_replaced(played, gemini):
    gemini(FakeGemini(call_tools=False, finding="Probably fine.", coordinator=""))
    e = P.investigate_lost_box("DM0401")
    assert set(_modes(e).values()) == {"code_fallback"}
    assert e.data["journeys"][0]["last"]["shelf_id"] == "L2-B1"
    assert any(s.startswith("⚙") and "AI agent was unavailable" in s for s in e.data["steps"])


def test_network_failure_falls_back_and_still_answers(played, gemini):
    gemini(FakeGemini(fail=True))
    e = P.investigate_lost_box("DM0401")
    assert e.status == "ok" and set(_modes(e).values()) == {"code_fallback"}
    assert e.data["ai"]["fallbacks"] == 5 and "Shelf B1" in e.answer
    assert all("network down" in (w["fallback_reason"] or "") for w in e.data["workers"])


def test_switch_off(played, gemini, monkeypatch):
    gemini(FakeGemini())
    monkeypatch.setenv("AMBER_PACK_AGENTS", "off")
    assert set(_modes(P.investigate_lost_box("DM0401")).values()) == {"code"}


def test_floor_agents(played, gemini):
    gemini(FakeGemini(coordinator="Level 2 has three boxes on the wrong shelf: DM0401, OS5032 and PC5012.",
                      args_for=lambda n: {"level": 2}))
    e = P.floor_stock_check(level=2)
    assert e.data["workers"][0]["mode"] == "agent"
    assert e.answer.startswith("Level 2 has three boxes")
    assert {p["code"] for p in e.data["floors"][0]["problems"] if p["group"] == "wrong_shelf"} == {"DM0401", "OS5032", "PC5012"}


def test_a_floor_agent_asking_for_another_floor_gets_nothing(played, gemini):
    gemini(FakeGemini(args_for=lambda n: {"level": 3}))
    e = P.floor_stock_check(level=2)
    assert e.data["workers"][0]["mode"] == "code_fallback"  # its only tool result was an error: the code worker ran
    assert e.data["floors"][0]["counts"]["wrong_shelf"] == 3


def test_dispute_agents(played, gemini):
    gemini(FakeGemini(coordinator="The supplier claims 6 but the gate counted 5; DM0402 was later seen on L2-B3, so the claim is supported.",
                      args_for=lambda n: {"delivery_id": "DEL-2211"}))
    e = P.delivery_dispute("DEL-2211", claimed_count=6)
    assert [w["mode"] for w in e.data["workers"]] == ["agent", "agent", "agent"]
    assert "DM0402 was later seen on L2-B3" in e.answer and e.data["short"] == ["DM0402"]


def test_live_events_stream_every_move(played, gemini):
    gemini(FakeGemini(coordinator="DM0401 is on L2-B1.", args_for=lambda n: {"box_codes": ["DM0401"]}))
    seen = []
    AG.LISTENERS.append(seen.append)
    try:
        P.investigate_lost_box("DM0401")
    finally:
        AG.LISTENERS.remove(seen.append)
    kinds = [ev["event"] for ev in seen]
    assert kinds[0] == "plan" and kinds.count("start") == 6 and kinds.count("finding") == 6
    starts = [ev["text"] for ev in seen if ev["event"] == "start"]
    assert {t.split(" started")[0] for t in starts} == {f"Agent {n}" for n in range(1, 7)}
    assert not any("gemini" in ev["text"].lower() for ev in seen)
    assert any(ev["event"] == "tool" and "scan_camera_footage" in ev["text"] for ev in seen)
    assert len({ev["run"] for ev in seen}) == 1


def test_the_agents_change_nothing(played, gemini):
    from sqlmodel import func, select

    from app.db import session
    from app.models import Alert, Sighting

    def counts():
        with session() as s:
            return [s.exec(select(func.count()).select_from(m)).one() for m in (Alert, Sighting)]

    before = counts()
    gemini(FakeGemini(coordinator="Done.", args_for=lambda n: {"box_codes": ["DM0401"], "level": 2, "delivery_id": "DEL-2211"}))
    P.investigate_lost_box("DM0401")
    P.floor_stock_check(level=2)
    P.delivery_dispute("DEL-2211", claimed_count=6)
    assert counts() == before


def test_rate_limit_is_retried_then_falls_back_with_a_short_reason(played, gemini, monkeypatch):
    class Busy(Exception):
        code = 429

    fake = gemini(FakeGemini(coordinator="Done.", args_for=lambda n: {"level": 2}))
    real, hits = fake.generate_content, {"n": 0}

    def flaky(**kw):
        hits["n"] += 1
        if hits["n"] == 1:
            raise Busy("429 RESOURCE_EXHAUSTED")
        return real(**kw)

    fake.models.generate_content = flaky
    monkeypatch.setattr(AG, "RATE_LIMIT_WAIT_S", 0.01)
    e = P.floor_stock_check(level=2)
    assert e.data["workers"][0]["mode"] == "agent"  # retried once, then worked

    fake.models.generate_content = lambda **kw: (_ for _ in ()).throw(Busy("429 RESOURCE_EXHAUSTED"))
    monkeypatch.setattr(AG, "RATE_LIMIT_WAIT_S", 5.0)
    e = P.floor_stock_check(level=2, budget_s=3)
    w = e.data["workers"][0]
    assert w["mode"] == "code_fallback" and w["fallback_reason"].startswith("RuntimeError: Gemini rate limit (429)")
    assert e.data["floors"][0]["counts"]["wrong_shelf"] == 3  # the answer is still there
