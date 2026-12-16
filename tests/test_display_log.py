"""Plain-language names (app/display.py), the deliveries log and read-only clip playback."""
from __future__ import annotations

import re
from datetime import datetime
from types import SimpleNamespace

import pytest
from sqlmodel import select

from app import display as dsp
from tests.test_scripted import play

# Codes that must never reach the first-page wording (they belong in "Details").
CODES = re.compile(r"KYC1|DEL-\d|BK-|\bL\d-[A-Z]|Z-(GATE|L\d)|GATE-\d|CAM-|SUP-|PO-\d|RCV-")


# ------------------------------------------------------------------------------------------ helpers
def test_time12():
    assert dsp.time12(datetime(2026, 12, 3, 14, 52)) == "2:52 pm"
    assert dsp.time12(datetime(2026, 12, 3, 0, 5)) == "12:05 am"
    assert dsp.time12(datetime(2026, 12, 3, 12, 0)) == "12:00 pm"
    assert dsp.time12("2026-12-03T09:07:00") == "9:07 am"
    assert dsp.time12(None) == ""
    assert dsp.span12(datetime(2026, 12, 3, 15, 0), datetime(2026, 12, 3, 15, 30)) == "3:00–3:30 pm"
    assert dsp.span12(datetime(2026, 12, 3, 11, 30), datetime(2026, 12, 3, 12, 30)) == "11:30 am–12:30 pm"


def test_item_and_qty():
    assert dsp.item_name("2in ball valve (sample)") == "Ball valve (2 in)"
    assert dsp.item_name("2in ball valve (sample)", plural=True) == "Ball valves (2 in)"
    assert "(sample)" not in dsp.item_name("Y strainer (sample)", plural=True)
    assert dsp.item_name("Centrifugal chiller CH-2", plural=True) == "Centrifugal chiller CH-2"  # tags never pluralised
    assert dsp.qty(1) == "1 pc" and dsp.qty(12) == "12 pcs" and dsp.qty(2, "box") == "2 boxes"
    assert dsp.item(SimpleNamespace(item_name="2in ball valve (sample)", qty_in_carton=12)) == "Ball valves (2 in)"


def test_group_titles():
    assert dsp.group_title("2in ball valve", 12, 1, 1) == "Ball valves (2 in) — 12 pcs"
    assert dsp.group_title("2in ball valve", 24, 2, 2) == "Ball valves (2 in) — 24 pcs in 2 boxes"
    assert dsp.group_title("AHU-3 damper kit (sample)", 1, 1, 2) == "AHU-3 damper kit — 1 of 2 boxes"


def test_place_names(site):
    n = dsp.names()
    assert dsp.place("L2-B1", n) == "Level 2, Shelf B1"
    assert dsp.place("GATE-1", n) == "Gate 1 (North)"
    assert dsp.place("Z-L3", n) == "Level 3"
    assert dsp.place(2, n) == "Level 2"
    assert dsp.camera_place("CAM-HOIST-3", n) == "Level 3 hoist"
    assert dsp.camera_place("CAM-AISLE-2", n) == "Level 2 store"
    # fallback generator for ids without a seeded display_name
    assert dsp.shelf_fallback("L4-C7") == "Level 4, Shelf C7"
    assert dsp.zone_fallback("Z-L9") == "Level 9"


def test_display_name_column_is_seeded(site):
    from app.db import session
    from app.models import Gate, Room, Shelf, Zone

    with session() as s:
        for model in (Gate, Shelf, Room, Zone):
            rows = s.exec(select(model)).all()
            assert rows and all(r.display_name for r in rows), model.__name__


# ------------------------------------------------------------------------------------------ alert wording
def _records():
    from app.db import session
    from app.models import Carton, DeliveryBooking, Equipment

    with session() as s:
        c = s.exec(select(Carton).where(Carton.dest_shelf_id.is_not(None))).first()
        bks = s.exec(select(DeliveryBooking)).all()
        b = next((x for x in bks if x.needs_crane), bks[0])
        e = s.exec(select(Equipment)).first()
    return c, b, e


ALL_TYPES = ["wrong_floor", "wrong_shelf", "carton_not_arrived", "carton_cannot_determine", "put_away_confirmed",
             "vehicle_arrived", "vehicle_early", "vehicle_wrong_gate", "vehicle_needs_confirm", "unexpected_vehicle",
             "left_without_unloading", "vehicle_not_arrived", "vehicle_cannot_determine", "slot_conflict",
             "short_delivery", "damaged", "count_mismatch", "unidentified_object", "serial_mismatch", "wrong_room",
             "supervisor_report"]


@pytest.mark.parametrize("type_", ALL_TYPES)
def test_display_message_each_alert_type(site, type_):
    from app import clock
    from app.alerts import service as alerts
    from app.models import Alert

    c, b, e = _records()
    code = c.label_code.split(":")[-1]
    data = {"gate_id": "GATE-1", "booking_id": b.id, "delivery_id": b.delivery_id, "seen_shelf": "L2-B3",
            "shelf": "L2-B1", "seen": [code], "expected": 2, "missing": [code], "recorded": 3, "seen_room": "L4-PR-01",
            "cartons": 2}
    msg = {"damaged": f"Carton {code} reported damaged: corner crushed",
           "supervisor_report": "[human-reported by SUP-L2] blocked access: pallet in the corridor"}.get(type_, f"{type_} code-ish text")
    a = Alert(id=1, type=type_, severity="warning", message=msg, carton_id=c.id, booking_id=b.id, equipment_id=e.id,
              camera_id="CAM-HOIST-3", zone_id="Z-L2", created_by="SUP-L2", envelope={"data": data},
              created_at=clock.now())
    m = dsp.alert_message(a)
    assert m["headline"] and m["line"], m
    assert not m["headline"].lower().startswith(type_.replace("_", " ")), f"generic fallback used: {m}"
    assert not CODES.search(m["headline"] + " " + m["line"]), m
    assert "(sample)" not in m["headline"] + m["line"]
    d = alerts.to_dict(a, [], display=True)
    assert d["message"] == msg  # the original message is untouched
    assert d["display_message"] == f"{m['headline']} {m['line']}"
    assert "display_message" not in alerts.to_dict(a, [])  # MCP / default shape unchanged


def test_wrong_floor_wording(site):
    from app.alerts import service as alerts

    play("CAM-HOIST-3")
    a = next(x for x in alerts.open_alerts(include_resolved=True) if x.type == "wrong_floor")
    m = dsp.alert_message(a)
    assert m["headline"] == "Ball valves (2 in) are on the wrong floor."
    assert "Level 3 hoist" in m["line"] and "Level 2, Shelf B2" in m["line"] and "pm" in m["line"]


# ------------------------------------------------------------------------------------------ deliveries log
def _row(log, word, title_part):
    return next(r for r in log["rows"] if r["status_word"] == word and title_part in r["title"])


def test_delivery_log_rows_and_journey(site):
    from app.services import delivery_log

    for cam in ("CAM-GATE-1", "CAM-HOIST-3", "CAM-AISLE-2"):
        play(cam)
    log = delivery_log.build(date="today")
    rows = log["rows"]
    assert rows
    for r in rows:  # first-page fields: plain words only
        for k in ("title", "status_word", "place", "time"):
            assert not CODES.search(r[k] or ""), (k, r[k])
        assert re.fullmatch(r"\d{1,2}:\d\d [ap]m", r["time"]) or r["time"] == ""
        assert r["status_level"] in ("crit", "warn", "ok", "info")
        assert {"delivery_id", "po", "cartons"} <= set(r["details"])  # codes live in details

    wf = _row(log, "Wrong floor", "Ball valve")
    assert wf["title"] == "Ball valve (2 in) — 1 of 2 boxes"
    assert wf["place"] == "Level 3 hoist" and wf["status_level"] == "crit"
    assert wf["clip"]["camera_id"] == "CAM-HOIST-3"
    assert wf["clip"]["start_s"] == max(0.0, wf["clip"]["offset_s"] - 4)
    texts = [e["text"] for e in wf["journey"]]
    assert wf["journey"][0]["kind"] == "booking"
    i_arr = next(i for i, t in enumerate(texts) if t.startswith("Truck arrived"))
    i_hoist = next(i for i, t in enumerate(texts) if t.startswith("Went up to Level 3"))
    i_alert = next(i for i, t in enumerate(texts) if "wrong floor" in t)
    assert i_arr < i_hoist < i_alert
    assert all(not CODES.search(t) for t in texts)

    ws = _row(log, "Wrong shelf", "damper")
    assert ws["title"] == "AHU-3 damper kit — 1 of 2 boxes" and ws["place"] == "Level 2, Shelf B3"
    assert ws["clip"]["camera_id"] == "CAM-AISLE-2"

    stored = [r for r in rows if r["status_word"] == "Stored"]
    assert any(r["place"] == "Level 2, Shelf B4" and "Ball valve" in r["title"] for r in stored)
    assert any(r["status_word"] == "Wrong gate" for r in rows)

    # severity first, then newest
    ranks = [delivery_log.RANK[r["status_level"]] for r in rows]
    assert ranks == sorted(ranks)

    # filters
    assert {r["status_word"] for r in delivery_log.build(date="all", status="Stored")["rows"]} == {"Stored"}
    assert all(r["status_level"] == "crit" for r in delivery_log.build(date="all", status="crit")["rows"])
    q = delivery_log.build(date="all", q="damper")["rows"]
    assert q and all("damper" in (r["title"] + r["item"] + r["delivery"]).lower() for r in q)
    assert not delivery_log.build(date="all", q="no-such-thing")["rows"]

    # report prefill for /s
    assert wf["report"]["zone_id"] == "Z-L3" and wf["report"]["carton"]


def test_journey_keeps_path_order_when_tiles_play_out_of_order(site):
    """Demo tiles play side by side: the hoist can log its sighting before the gate 'sees' the truck arrive."""
    from app import clock
    from app.services import delivery_log

    clock.freeze(datetime(2026, 12, 3, 14, 0, 0))
    play("CAM-HOIST-3")
    clock.freeze(datetime(2026, 12, 3, 14, 1, 0))
    play("CAM-GATE-1")
    wf = _row(delivery_log.build(date="today"), "Wrong floor", "Ball valve")
    texts = [e["text"] for e in wf["journey"]]
    i_arr = next(i for i, t in enumerate(texts) if t.startswith("Truck arrived"))
    i_hoist = next(i for i, t in enumerate(texts) if t.startswith("Went up to Level 3"))
    assert wf["journey"][0]["kind"] == "booking" and i_arr < i_hoist
    assert wf["clip"]["camera_id"] == "CAM-HOIST-3"  # the problem moment, not the later gate arrival
    assert wf["time"] == wf["journey"][-1]["time"]


def test_delivery_log_missing_and_not_arrived(site):
    from app.db import session
    from app.models import DeliveryBooking
    from app.services import delivery_log
    from tests.conftest import booking

    play("CAM-POV")  # the receiver's count finds a box missing
    log = delivery_log.build(date="all")
    miss = [r for r in log["rows"] if r["status_word"] == "Missing"]
    assert miss and all(r["place"] == "Not on the truck" and r["status_level"] == "crit" for r in miss)

    waiting = next(r for r in log["rows"] if r["status_word"] == "Waiting")
    with session() as s:
        b = s.get(DeliveryBooking, booking(waiting["details"]["delivery_id"]).id)
        b.status = "not_arrived"
        s.add(b)
        s.commit()
    log = delivery_log.build(date="all")
    na = [r for r in log["rows"] if r["status_word"] == "Not arrived"]
    assert na and na[0]["details"]["delivery_id"] == waiting["details"]["delivery_id"]
    assert na[0]["clip"] is None and na[0]["journey"][0]["kind"] == "booking"


def test_delivery_log_api(site):
    from fastapi.testclient import TestClient

    from app.main import app

    play("CAM-HOIST-3")
    r = TestClient(app).get("/api/delivery_log", params={"date": "today"})
    assert r.status_code == 200
    body = r.json()
    assert body["rows"] and "status_words" in body
    row = body["rows"][0]
    assert {"title", "status_word", "status_level", "place", "time", "clip", "journey", "details"} <= set(row)
    assert set(row["clip"]) >= {"camera_id", "camera_name", "source", "offset_s"}


# ------------------------------------------------------------------------------------------ clips are read-only
def test_clip_frames_never_fire_or_reset(site, monkeypatch):
    from fastapi.testclient import TestClient

    from app.db import session
    from app.main import app
    from app.models import Alert, Carton, Sighting
    from app.vision import scripted
    from app.vision.worker import MANAGER

    p = play("CAM-HOIST-3")
    monkeypatch.setitem(MANAGER.workers, "CAM-HOIST-3", SimpleNamespace(pipeline=p))
    calls = []
    monkeypatch.setattr(scripted, "reset", lambda *a, **k: calls.append("reset"))
    monkeypatch.setattr(scripted.ScriptedPipeline, "start", lambda self: calls.append("start"))

    def snapshot():
        with session() as s:
            return (sorted((a.id, a.type, a.status, a.count) for a in s.exec(select(Alert)).all()),
                    len(s.exec(select(Sighting)).all()),
                    sorted((c.id, c.status, c.last_seen_shelf_id) for c in s.exec(select(Carton)).all()))

    before, n_results = snapshot(), len(p.results)
    off = next(r for r in p.results if r.get("alert")) if any(r.get("alert") for r in p.results) else {"t": 2.0}
    client = TestClient(app)  # no context manager: no lifespan, no camera workers
    info = client.get("/api/cameras/CAM-HOIST-3/clip", params={"offset_s": 2.2})
    assert info.status_code == 200 and info.json()["start_s"] == 0.0
    for t in (0.0, 0.1, 2.2, 6.0, 1.0, 10.0, 0.5):  # forward, seek back, jump ahead
        r = client.get("/api/cameras/CAM-HOIST-3/clip.jpg",
                       params={"t": t, "at": "2026-12-03T14:00:00", "at_t": off.get("t", 2.0)})
        assert r.status_code == 200 and r.headers["content-type"] == "image/jpeg" and r.content[:2] == b"\xff\xd8"
    assert snapshot() == before
    assert len(p.results) == n_results
    assert calls == []
