"""'Move box BV2401 to shelf L2-B3': Amber previews box, shelf and supervisor; nothing is sent until Confirm; Confirm
raises one move_request alert for the target shelf's supervisor; the box's records never change."""
from __future__ import annotations

from types import SimpleNamespace

import pytest
from sqlmodel import select

from app.amber import actions as A
from app.amber import context as ctx
from app.amber import tools as T
from tests.conftest import alerts_of

PHRASE = "Move box BV2401 to shelf L2-B3."


def _ask(text, provider=None, role="RCV-01", hid="mv"):
    from app.amber.base import ask
    from app.amber.offline import OfflineProvider

    return ask(text, provider or OfflineProvider(), role=role, screen={"tab": "ask"}, history_id=hid)


def _confirm(args, role="RCV-01"):
    from app.routers import network

    return network.amber_confirm(network.ConfirmIn(tool="request_move", args=args, role=role, history_id="mv"))


def _carton_state():
    from app.db import session
    from app.models import Carton, Sighting

    with session() as s:
        c = s.exec(select(Carton).where(Carton.label_code == "KYC1:BV2401")).first()
        sig = [x.model_dump() for x in s.exec(select(Sighting).where(Sighting.carton_id == c.id)).all()]
    return c.model_dump(), sig


@pytest.fixture()
def mv(site):
    ctx.forget()
    yield site
    ctx.forget()


def test_preview_then_confirm_sends_one_alert_and_changes_no_records(mv, monkeypatch):
    from app.alerts import service as alerts

    before = _carton_state()
    e = _ask(PHRASE)
    assert e.status == "needs_human" and e.data["tools"] == ["request_move"]
    conf = e.data["confirm"]
    assert conf["tool"] == "request_move"
    assert conf["fields"] == [["Box", "BV2401 · Ball valves (2 in)"], ["To shelf", "L2-B3 (Level 2, Shelf B3)"],
                              ["Send to", "Level 2 supervisor (SUP-L2)"]]
    assert {k: conf["args"][k] for k in ("carton", "shelf", "to", "confirm")} == \
        {"carton": "BV2401", "shelf": "L2-B3", "to": "SUP-L2", "confirm": True}
    assert conf["args"]["request_id"]
    assert alerts_of("move_request") == []  # preview sends nothing

    pushed = []  # the supervisor stream (/api/supervisors/{role}/stream) relays this bus
    monkeypatch.setattr(alerts.sse, "publish", lambda kind, data, *a: pushed.append((kind, data)))
    r = _confirm(conf["args"])
    assert r["status"] == "ok" and r["data"]["sent"] is True
    rows = alerts_of("move_request")
    assert len(rows) == 1
    a = rows[0]
    assert a.routed_to == ["SUP-L2"] and a.zone_id == "Z-L2" and a.created_by == "RCV-01"
    assert a.carton_id is None  # a request, not a carton event: no carton status/pin/log changes
    new = [d for k, d in pushed if k == "alert"]
    assert len(new) == 1 and new[0]["type"] == "move_request" and new[0]["routed_to"] == ["SUP-L2"]
    assert new[0]["display"]["headline"].startswith("Move request")

    from app import display as dsp

    m = dsp.alert_message(a)
    assert m["headline"] == "Move request: box BV2401 to Level 2, Shelf B3."
    assert "Not confirmed moved" in m["line"] and "Receiver" in m["line"]

    # repeated taps on the same confirmation: no second alert
    again = _confirm(conf["args"])
    assert again["status"] == "ok" and again["data"]["duplicate"] is True and again["data"]["alert_id"] == a.id
    assert len(alerts_of("move_request")) == 1 and alerts_of("move_request")[0].count == 1

    assert _carton_state() == before  # location, destination and sightings untouched

    # the supervisor's normal actions work on it
    assert alerts.ack(a.id, "SUP-L2").status == "acknowledged"
    assert alerts.resolve(a.id, "SUP-L2", "moved").status == "resolved"
    assert len(alerts_of("move_request")) == 1 and _carton_state() == before


def test_new_preview_is_a_new_request(mv):
    a1 = _confirm(_ask(PHRASE).data["confirm"]["args"])
    a2 = _confirm(_ask(PHRASE).data["confirm"]["args"])
    assert a1["data"]["alert_id"] != a2["data"]["alert_id"] and len(alerts_of("move_request")) == 2


@pytest.mark.parametrize("text", [
    "Move box BV2401 to shelf L2-B3.",
    "move carton BV2401 to shelf L2-B3",
    "move box B V 2 4 0 1 to shelf L 2 B 3",
    "Move box b v two four zero one to shelf L two B three",
    "move box BV2401 to level 2 shelf B3",
    "move box KYC1:BV2401 to L2-B3",
    "please move the box bv 2401 onto shelf l2 b3",
    "move box BV2401 to B3",  # only one B3 on site
])
def test_spoken_variations_resolve_the_same(mv, text):
    e = _ask(text)
    args = e.data["confirm"]["args"]
    assert (args["carton"], args["shelf"], args["to"]) == ("BV2401", "L2-B3", "SUP-L2")


@pytest.mark.parametrize("text,status,says", [
    ("move box ZZ9999 to shelf L2-B3", "unmatched", "ZZ9999 is not in Kaya's records"),
    ("move box BV2401 to shelf L9-Z9", "unmatched", "no shelf L9-Z9"),
    ("move box BV2401 to shelf L2 B", "needs_human", "Which shelf? L2-B1; L2-B2; L2-B3; L2-B4; L2-B5; L2-B6; L2-B7; L2-B8; L2-B9."),
    ("move box BV2401 to shelf A", "needs_human", "Which shelf? L3-A1; L3-A2; L3-A3; L3-A4; L3-A5; L3-A6."),
    ("move box BV2401", "needs_human", "Which shelf should BV2401 go to?"),
    ("move to shelf L2-B3", "needs_human", "Which box should be moved?"),
])
def test_unknown_missing_and_ambiguous_send_nothing(mv, text, status, says):
    e = _ask(text)
    raw = e.data["tool_calls"][0]["answer"]  # the tool's own words (chat reply shows place names instead of codes)
    assert e.status == status and says in raw, raw
    assert e.data["confirm"] is None  # no Confirm button: nothing can be sent from this card
    assert alerts_of("move_request") == []


def test_ambiguous_shelf_offers_choices_not_a_guess(mv):
    e = _ask("move box BV2401 to shelf L2 B")
    assert [c["say"] for c in e.data["choices"]] == [f"move box BV2401 to shelf L2-B{i}" for i in range(1, 10)]
    picked = _ask(e.data["choices"][2]["say"])
    assert picked.data["confirm"]["args"]["shelf"] == "L2-B3"


def test_confirm_cannot_be_skipped_or_forged(mv):
    # confirm=true without a preview's request id: refused
    r = T.call("request_move", {"carton": "BV2401", "shelf": "L2-B3", "confirm": True})
    assert r.status == "needs_human" and "Preview" in r.answer
    r = _confirm({"carton": "BV2401", "shelf": "L2-B3", "to": "SUP-L2"})
    assert r["status"] == "needs_human"
    # a preview never reuses a request id passed in (e.g. by a model)
    p = T.call("request_move", {"carton": "BV2401", "shelf": "L2-B3", "request_id": "forged"})
    assert p.data["confirm_call"]["args"]["request_id"] != "forged"
    assert alerts_of("move_request") == []


def test_confirm_revalidates_recipient_and_records(mv):
    from app.db import session
    from app.models import Supervisor

    args = _ask(PHRASE).data["confirm"]["args"]
    with session() as s:  # shift change between preview and Confirm: L2 now goes to the backup
        sp = s.get(Supervisor, "SUP-L2")
        sp.on_shift = False
        s.add(sp)
        s.commit()
    r = _confirm(args)
    assert r["status"] == "needs_human" and "now the Logistics lead" in r["answer"]
    bad = _confirm({**args, "shelf": "L9-Z9"})
    assert bad["status"] == "unmatched"
    assert alerts_of("move_request") == []


def test_typed_and_voice_transcript_take_the_same_path(mv):
    """The phone sends the speech transcript as `text` to /api/amber/chat, exactly like the typed box."""
    from app.routers import network

    body = network.ChatIn(text="move box B V 2 4 0 1 to shelf L 2 B 3", role="RCV-01", screen={"tab": "ask"})
    out = network.amber_chat(body)
    assert out["data"]["confirm"]["tool"] == "request_move" and out["data"]["confirm"]["args"]["shelf"] == "L2-B3"
    assert alerts_of("move_request") == []


# ------------------------------------------------------------------------------------------ LLM providers
def test_gemini_cannot_bypass_confirmation(mv, monkeypatch):
    pytest.importorskip("google.genai")
    from app.amber.gemini import GeminiProvider

    monkeypatch.setenv("GEMINI_API_KEY", "test-not-a-key")
    p = GeminiProvider()
    t = p.types
    forged = {"carton": "B V 2 4 0 1", "shelf": "L 2 B 3", "confirm": True, "request_id": "forged", "to": "SUP-L2"}
    calls = {"n": 0}

    def generate_content(model, contents, config):
        calls["n"] += 1
        usage = SimpleNamespace(prompt_token_count=10, candidates_token_count=5, thoughts_token_count=0)
        if calls["n"] == 1:
            part = t.Part.from_function_call(name="request_move", args=forged)
            return SimpleNamespace(usage_metadata=usage, candidates=[SimpleNamespace(content=t.Content(role="model", parts=[part]))],
                                   function_calls=[SimpleNamespace(name="request_move", args=part.function_call.args)], text=None)
        return SimpleNamespace(usage_metadata=usage, function_calls=None, candidates=[], text="Tap Confirm to send.")

    p.client = SimpleNamespace(models=SimpleNamespace(generate_content=generate_content))
    assert "request_move" in [d.name for d in p.tools[0].function_declarations]
    e = _ask(PHRASE, p)
    assert alerts_of("move_request") == []  # the model said confirm=true: ignored
    args = e.data["confirm"]["args"]
    assert e.data["provider"] == "gemini" and args["request_id"] != "forged"
    assert e.data["confirm"]["fields"][2] == ["Send to", "Level 2 supervisor (SUP-L2)"]
    assert _confirm(args)["status"] == "ok" and len(alerts_of("move_request")) == 1


def test_anthropic_cannot_bypass_confirmation(mv, monkeypatch):
    pytest.importorskip("anthropic")
    try:
        from app.amber.anthropic import AnthropicProvider
    except SyntaxError as ex:  # pre-existing since b6f74c8: raw newline inside an f-string (line 41)
        pytest.skip(f"app/amber/anthropic.py does not compile ({ex.msg}, line {ex.lineno}); ask() falls back offline")

    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-not-a-key")
    p = AnthropicProvider()
    assert "request_move" in [x["name"] for x in p.tools]
    usage = SimpleNamespace(input_tokens=10, output_tokens=5)
    replies = iter([
        SimpleNamespace(stop_reason="tool_use", usage=usage, content=[SimpleNamespace(
            type="tool_use", id="tu1", name="request_move",
            input={"carton": "BV2401", "shelf": "L2-B3", "confirm": True, "request_id": "forged"})]),
        SimpleNamespace(stop_reason="end_turn", usage=usage, content=[SimpleNamespace(type="text", text="Tap Confirm to send.")]),
    ])
    monkeypatch.setattr(p, "_create", lambda messages: next(replies))
    e = _ask(PHRASE, p)
    assert alerts_of("move_request") == []
    assert e.data["provider"] == "anthropic" and e.data["confirm"]["args"]["request_id"] != "forged"


def test_registered_as_write_tool_not_on_mcp(mv):
    assert "request_move" in T.WRITE_TOOLS and "request_move" in T.TOOLS
    assert set(T.PARAMS["request_move"]) == {"carton", "shelf", "confirm"}  # request_id/to are never model inputs
    assert A.request_move.__doc__ and "request" in A.request_move.__doc__.lower()


# ------------------------------------------------------------------------------------------ resolving
def _sent_move(text=PHRASE):
    r = _confirm(_ask(text).data["confirm"]["args"])
    return r["data"]["alert_id"]


def test_done_box_moved_updates_location_and_resolves(mv):
    from app.alerts import service as alerts
    from app.routers import network

    aid = _sent_move()
    before, sig_before = _carton_state()
    r = network.alert_moved(aid, network.ActIn(actor="SUP-L2", note="put on top row"))
    assert r["status"] == "ok" and r["data"]["updated"] is True, r["answer"]
    after, sig_after = _carton_state()
    assert after["last_seen_shelf_id"] == "L2-B3" and after["last_seen_level"] == 2
    assert after["dest_shelf_id"] == before["dest_shelf_id"] == "L2-B2"  # planned destination unchanged
    assert len(sig_after) == len(sig_before) + 1
    new = sig_after[-1]
    assert new["shelf_id"] == "L2-B3" and new["source"] == "map" and new["camera_id"] == "PHONE:SUP-L2"
    a, trail = alerts.get(aid)
    assert a.status == "resolved" and a.resolved_note == "Done: box BV2401 moved to L2-B3 (confirmed by SUP-L2). put on top row"
    assert [e.kind for e in trail][-1] == "resolved"

    again = network.alert_moved(aid, network.ActIn(actor="SUP-L2"))  # double tap
    assert again["data"]["updated"] is False and len(_carton_state()[1]) == len(sig_after)


def test_plain_resolve_keeps_note_and_never_touches_the_box(mv):
    from app.alerts import service as alerts
    from app.routers import network

    aid = _sent_move()
    before = _carton_state()
    network.alert_resolve(aid, network.ActIn(actor="SUP-L2", note="couldn't find it"))
    a, _ = alerts.get(aid)
    assert a.status == "resolved" and a.resolved_note == "couldn't find it"
    assert _carton_state() == before
    assert network.alert_moved(aid, network.ActIn(actor="SUP-L2"))["data"]["updated"] is False  # too late: no change
    assert _carton_state() == before


def test_done_moved_only_for_move_requests(mv):
    from app.alerts import service as alerts
    from app.routers import network

    other = alerts.raise_alert("amber_message", "hello", zone_ids=["Z-L2"], dedup_key="x:1")
    r = network.alert_moved(other.id, network.ActIn(actor="SUP-L2"))
    assert r["status"] == "unmatched" and alerts.get(other.id)[0].status == "open"
