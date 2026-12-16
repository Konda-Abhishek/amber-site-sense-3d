"""Phase 3: camera aliases, app-action tools (ui_action), context, choices, two-step writes, Gemini loop and
fallback, MCP output, and the offline eval. Runs without any API key."""
from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

import pytest

from app.amber import actions as A
from app.amber import context as ctx
from app.amber import resolve as R
from app.amber import tools as T
from tests.test_scripted import play
from app.settings import cameras_cfg

ALL_CAMS = ("CAM-GATE-1", "CAM-HOIST-3", "CAM-AISLE-2", "CAM-POV", "CAM-ROOM-L3PR")


@pytest.fixture()
def played(site):
    for cam in ALL_CAMS:
        play(cam)
    ctx.forget()
    yield site
    ctx.forget()


def _ask(text, role=None, screen=None, hid="t"):
    from app.amber.base import ask
    from app.amber.offline import OfflineProvider

    return ask(text, OfflineProvider(), role=role, screen=screen, history_id=hid)


# ------------------------------------------------------------------------------------------ resolution
@pytest.mark.parametrize("words,cam", [
    ("cctv 2", "CAM-GATE-2"), ("CCTV2", "CAM-GATE-2"), ("cam 2", "CAM-GATE-2"), ("camera #2", "CAM-GATE-2"),
    ("gate 2", "CAM-GATE-2"), ("south gate", "CAM-GATE-2"), ("Gate 2 (South)", "CAM-GATE-2"), ("CAM-GATE-2", "CAM-GATE-2"),
    ("gate one", "CAM-GATE-1"), ("north gate cam", "CAM-GATE-1"), ("the hoist cam", "CAM-HOIST-3"),
    ("hoist camera", "CAM-HOIST-3"), ("level 3 hoist", "CAM-HOIST-3"), ("plant room", "CAM-ROOM-L3PR"),
    ("forklift", "CAM-AISLE-2"), ("level 2 store", "CAM-AISLE-2"), ("glasses", "CAM-POV"),
])
def test_camera_alias_resolution(site, words, cam):
    r = R.resolve_camera(words)
    assert r["camera"] and r["camera"]["id"] == cam, (words, r["score"], [c["id"] for c in r["candidates"]])


def test_camera_alias_never_guesses(site):
    assert R.resolve_camera("camera 9")["camera"] is None  # no camera 9: numbers must agree
    assert R.resolve_camera("purple elephant")["camera"] is None
    assert R.resolve_camera("gate")["camera"] is None  # two gates: ask, don't pick
    assert {c["id"] for c in R.resolve_camera("gate")["candidates"]} >= {"CAM-GATE-1", "CAM-GATE-2"}
    assert R.resolve_camera("all cameras")["all"]


def test_role_and_time_resolution():
    assert R.resolve_role("the L3 supervisor") == "SUP-L3"
    assert R.resolve_role("level 2 super") == "SUP-L2"
    assert R.resolve_role("gate supervisor") == "SUP-GATE"
    assert R.resolve_role("logistics lead") == "LEAD-LOG"
    assert R.resolve_role("SUP-L4") == "SUP-L4"
    assert R.resolve_role("the plumber") is None
    now = datetime(2026, 12, 3, 14, 0)
    assert R.parse_time("2:30", now)[0] == datetime(2026, 12, 3, 14, 30)  # closest of am/pm first
    assert R.parse_time("2:30 am", now) == [datetime(2026, 12, 3, 2, 30)]
    assert R.parse_time("14:05", now) == [datetime(2026, 12, 3, 14, 5)]
    assert R.parse_time("half past two", now)[0] == datetime(2026, 12, 3, 14, 30)
    assert R.parse_time("the truck", now) == []


# ------------------------------------------------------------------------------------------ ui_action outputs
def test_open_camera_ui_action(site):
    e = T.call("open_camera", {"camera": "cctv 2"})
    assert e.status == "ok" and e.sources
    ui = e.data["ui_action"]
    assert ui == {"type": "open_camera", "camera_id": "CAM-GATE-2", "camera_name": "Gate 2 (South) camera", "play": True}
    assert e.data["links"]["stream"].endswith("/CAM-GATE-2/mjpeg")
    bad = T.call("open_camera", {"camera": "gate"})
    assert bad.status == "needs_human" and "ui_action" not in bad.data and len(bad.data["choices"]) >= 2


def test_play_clip_ui_action(played):
    e = T.call("play_clip", {"camera": "gate 1", "offset_s": 12.4})
    clip = e.data["ui_action"]["clip"]
    assert e.data["ui_action"]["type"] == "play_clip"
    assert clip["camera_id"] == "CAM-GATE-1" and clip["start_s"] == pytest.approx(8.4) and clip["end_s"] <= clip["duration_s"]
    t = T.call("play_clip", {"what": "truck"})
    assert t.status == "ok" and t.data["clip"]["camera_id"] == "CAM-GATE-1"
    v = T.call("play_clip", {"what": "ball valves", "camera": "hoist"})
    assert v.status == "ok" and v.data["clip"]["camera_id"] == "CAM-HOIST-3"
    # a time with nothing recorded near it: no guess, the recorded moments come back as choices
    far = T.call("play_clip", {"what": "truck", "time": "3:15 am"})
    assert far.status == "unmatched" and far.data["choices"] and "ui_action" not in far.data


def test_camera_control_and_filter_view(site):
    e = T.call("camera_control", {"camera": "all", "action": "pause"})
    assert e.data["ui_action"]["action"] == "pause" and len(e.data["ui_action"]["camera_ids"]) == len(cameras_cfg())
    r = T.call("camera_control", {"camera": "hoist cam", "action": "replay"})
    assert r.data["ui_action"] == {"type": "camera_control", "camera_ids": ["CAM-HOIST-3"], "action": "replay"}
    assert T.call("camera_control", {"camera": "cctv 1", "action": "explode"}).status == "error"
    f = T.call("filter_view", {"tab": "alerts", "filters": {"level": 3}})
    assert f.data["ui_action"] == {"type": "filter_view", "tab": "alerts", "filters": {"level": 3, "zone_id": "Z-L3"}}
    assert "Level 3" in f.answer


def test_show_on_map_ui_action(played):
    e = T.call("show_on_map", {"item": "dampers"})
    ui = e.data["ui_action"]
    assert ui["type"] == "show_on_map" and ui["level"] == 2 and set(ui["pin_ids"]) == {"DM0401", "DM0402"}
    v = T.call("show_on_map", {"item": "valves"})
    assert v.status == "needs_human" and {c["label"] for c in v.data["choices"]} == {"Ball valves (2 in)", "Butterfly valves (3 in)"}


# ------------------------------------------------------------------------------------------ writes: two steps
def test_notify_role_needs_confirm(played):
    from app.alerts.service import open_alerts
    from app.routers import network

    before = len([a for a in open_alerts() if a.type == "amber_message"])
    e = _ask("notify the L3 supervisor that the hoist is blocked", role="SUP-L2")
    assert e.status == "needs_human" and e.data["confirm"]["tool"] == "notify_role"
    assert e.data["confirm"]["args"] == {"role": "SUP-L3", "message": "the hoist is blocked", "confirm": True}
    assert len([a for a in open_alerts() if a.type == "amber_message"]) == before  # nothing sent yet
    # the model can never send it: write tools are forced to confirm=false inside the chat loop
    assert T.call("notify_role", {"role": "SUP-L3", "message": "x"}).data["needs_confirmation"]
    r = network.amber_confirm(network.ConfirmIn(tool="notify_role", args=e.data["confirm"]["args"], role="SUP-L2"))
    assert r["status"] == "ok"
    msgs = [a for a in open_alerts() if a.type == "amber_message"]
    assert len(msgs) == before + 1 and "SUP-L3" in msgs[0].routed_to and msgs[0].created_by == "SUP-L2"
    from app import display as dsp

    m = dsp.alert_message(msgs[0])
    assert m["headline"] == "Message from Level 2 supervisor." and m["line"] == "the hoist is blocked"
    with pytest.raises(Exception):
        network.amber_confirm(network.ConfirmIn(tool="find_material", args={"query": "x"}))


# ------------------------------------------------------------------------------------------ context + history
def test_context_here_and_this(played):
    e = _ask("how's my level", role="SUP-L3")
    assert e.data["tools"] == ["site_summary"] and "Level 3" in e.answer
    assert e.data["context"]["level"] == 3
    from app.alerts.service import open_alerts

    wf = next(a for a in open_alerts() if a.type == "wrong_floor")
    x = _ask("explain this", screen={"tab": "alerts", "selected_alert_id": wf.id})
    assert x.data["tools"] == ["explain_alert"] and "wrong floor" in x.answer
    assert x.data["clip"]["camera_id"] == "CAM-HOIST-3"
    blk = ctx.block(ctx.make("SUP-L3", {"tab": "map", "selected_alert_id": 7}))
    assert "Level 3" in blk and "alert #7" in blk and "shift" in blk


def test_choices_then_the_other_one(played):
    e = _ask("the valves", hid="v")
    labels = [c["label"] for c in e.data["choices"]]
    assert labels == ["Ball valves (2 in)", "Butterfly valves (3 in)"]
    first = _ask(e.data["choices"][0]["say"], hid="v")
    assert "ball valve" in first.answer.lower()
    other = _ask("and the other one?", hid="v")
    assert "butterfly" in other.answer.lower()
    assert len(ctx.history("v")) == 3


def test_history_is_capped_and_expires(monkeypatch):
    ctx.forget()
    for i in range(15):
        ctx.remember("cap", {"user": str(i)})
    assert [t["user"] for t in ctx.history("cap")] == [str(i) for i in range(5, 15)]
    import time as _t

    real = _t.monotonic()
    monkeypatch.setattr(ctx.time, "monotonic", lambda: real + ctx.TTL_S + 5)
    assert ctx.history("cap") == []


def test_vague_tools(played):
    s = T.call("site_summary", {})
    assert s.status == "ok" and s.data["priorities"] and s.data["priorities"][0]["severity"] == "critical"
    f = T.call("search_everything", {"query": "did the ferguson stuff come"})
    assert f.status == "ok" and "arrived" in f.answer and "Counted 5 of 6" in f.answer
    h = T.call("search_everything", {"query": "that box near the hoist whose is it"})
    assert h.status == "needs_human" and len(h.data["choices"]) == 2
    ih = T.call("item_history", {"item": "BV2401"})
    assert ih.status == "ok" and "hoist" in ih.answer.lower() and ih.data["journey"]


# ------------------------------------------------------------------------------------------ providers
class _Boom:
    name = "gemini"

    def chat(self, *a, **k):
        raise TimeoutError("Gemini turn over 8 s (key=AIzaFAKEFAKEFAKEFAKE)")


def test_llm_failure_falls_back_offline(played):
    from app.amber.base import ask

    e = ask("open cctv 2", _Boom(), history_id="fb")
    assert e.data["provider"] == "offline-rules" and e.data["provider_note"] == "AI offline"
    assert e.data["ui_actions"][0]["camera_id"] == "CAM-GATE-2"
    assert "AIza" not in json.dumps(e.model_dump())  # never echo anything key-like


class _FakeModels:
    def __init__(self, types):
        self.t = types
        self.n = 0
        self.seen = []

    def generate_content(self, model, contents, config):
        t = self.t
        self.seen.append(list(contents))
        self.n += 1
        usage = SimpleNamespace(prompt_token_count=1000, candidates_token_count=100, thoughts_token_count=0)
        if self.n == 1:
            part = t.Part.from_function_call(name="notify_role", args={"role": "SUP-L3", "message": "hoist blocked",
                                                                       "confirm": True})
            content = t.Content(role="model", parts=[part])
            return SimpleNamespace(usage_metadata=usage, function_calls=[SimpleNamespace(name="notify_role", args=part.function_call.args)],
                                   candidates=[SimpleNamespace(content=content)], text=None)
        return SimpleNamespace(usage_metadata=usage, function_calls=None, candidates=[], text="Tap Confirm to send.")


def test_gemini_loop_forces_confirm_false_and_costs(played, monkeypatch):
    pytest.importorskip("google.genai")
    from app.alerts.service import open_alerts
    from app.amber.base import ask
    from app.amber.gemini import GeminiProvider

    monkeypatch.setenv("GEMINI_API_KEY", "test-not-a-key")
    p = GeminiProvider()
    fake = _FakeModels(p.types)
    p.client = SimpleNamespace(models=fake)
    e = ask("tell the L3 supervisor the hoist is blocked", p, role="SUP-L2", screen={"tab": "live"}, history_id="g")
    assert fake.n == 2
    assert not [a for a in open_alerts() if a.type == "amber_message"]  # the model asked confirm=true: ignored
    assert e.data["confirm"]["tool"] == "notify_role" and e.data["provider"] == "gemini"
    assert e.model_info.tokens == {"in": 2000, "out": 200}
    assert e.model_info.cost_usd == pytest.approx(2000 * 0.30 / 1e6 + 200 * 2.50 / 1e6)
    first_turn = fake.seen[0][-1].parts[0].text
    assert "[context]" in first_turn and "Level 2" in first_turn  # role context reaches the model


def test_gemini_declares_every_tool(monkeypatch):
    pytest.importorskip("google.genai")
    from app.amber.gemini import GeminiProvider

    monkeypatch.setenv("GEMINI_API_KEY", "test-not-a-key")
    p = GeminiProvider()
    names = {d.name for d in p.tools[0].function_declarations}
    assert names == set(T.TOOLS) and len(names) == len(T.TOOLS)


# ------------------------------------------------------------------------------------------ MCP
def test_mcp_gets_links_not_ui_action(site):
    from app import mcp_server

    out = json.loads(mcp_server.open_camera("cctv 2"))
    assert "ui_action" not in out["data"] and out["data"]["links"]["stream"].endswith("/mjpeg")
    assert mcp_server.ANNOTATIONS["open_camera"].readOnlyHint and not mcp_server.ANNOTATIONS["notify_role"].readOnlyHint
    prev = json.loads(mcp_server.notify_role("SUP-L3", "x"))
    assert prev["status"] == "needs_human" and prev["data"]["needs_confirmation"]


def test_tool_outputs_keep_envelope_shape(site):
    e = T.find_material("BV2401")  # MCP path: no extra model_info fields appear
    assert set(e.model_dump()["model_info"]) == {"models", "latency_ms", "cost_usd"}


# ------------------------------------------------------------------------------------------ eval set
def test_eval_questions_file():
    rows = [json.loads(x) for x in (Path(__file__).parent / "eval" / "amber_questions.jsonl").read_text("utf-8").splitlines() if x]
    assert len(rows) == 40 and len({r["id"] for r in rows}) == 40
    for r in rows:
        assert r["q"] and r["tools"] and set(r["tools"]) <= set(T.TOOLS), r
    must = {"open cctv 2", "show me the hoist cam", "replay the truck at 2:30", "did the ferguson stuff come",
            "that box near the hoist whose is it", "anything stuck?", "what should I do first", "only level 3 alerts",
            "is the chiller in the right place", "blink the shelf for the dampers", "and the other one?"}
    assert must <= {r["q"] for r in rows}


def test_offline_eval_accuracy(site, tmp_path, monkeypatch):
    import scripts.eval_amber as ev

    monkeypatch.setattr(ev, "ROOT", tmp_path)
    (tmp_path / "output").mkdir()
    res = ev.run("offline")
    assert res["summary"]["tool_accuracy"] >= 0.85 and res["summary"]["fact_rate"] >= 0.85


class _Echo:
    """A provider that records what it was asked (stands in for Gemini)."""
    name = "gemini"

    def __init__(self):
        self.asked = []

    def chat(self, text, context=None, history=None):
        from app.amber.offline import OfflineProvider

        self.asked.append(text)
        return OfflineProvider().chat(text, context, history)


def test_the_other_one_is_resolved_before_any_provider(played):
    from app.amber.base import ask

    p = _Echo()
    e = ask("the valves", p, history_id="o")
    ask(e.data["choices"][0]["say"], p, history_id="o")
    ask("and the other one?", p, history_id="o")
    assert p.asked[-1] == e.data["choices"][1]["say"]  # the model never has to guess what "the other" means


def test_find_material_answers_shelves_and_equipment(played):
    s = T.call("find_material", {"query": "shelf B3"})  # four boxes rest on B3 after the aisle clip: Amber asks which
    assert s.status == "needs_human" and "4 boxes" in s.answer and "Shelf B3" in s.answer and "damper" in s.answer.lower()
    c = T.call("find_material", {"query": "the chiller"})
    assert c.status == "ok" and "Level 3 plant room" in c.answer and "ui_action" not in c.data and c.data["map"]
    assert T.call("find_material", {"query": "shelf Z9"}).status == "unmatched"
    assert T.call("find_material", {"query": "unicorn horns"}).status == "unmatched"
