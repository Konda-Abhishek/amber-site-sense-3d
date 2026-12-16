"""Investigation Pack (docs/prd_investigation_pack.md): lost-box investigation, floor stock check, delivery dispute."""
from __future__ import annotations

import time
from datetime import timedelta

import numpy as np
import pytest
from fastapi.testclient import TestClient
from sqlmodel import func, select

from app import clock
from app.amber import offline
from app.amber import tools as T
from app.amber.packs import investigations as P
from app.db import session, write_lock
from app.models import Alert, Carton, DeliveryIssue, Sighting, UnknownCode


def _play(kinds: tuple[str, ...] | None = None) -> None:
    """Play scripted demo clips through the real rules, like the dashboard does."""
    from app import display
    from app.settings import cameras_cfg
    from app.vision.scripted import ScriptedPipeline, load

    display.forget()
    frame = np.zeros((720, 1280, 3), np.uint8)
    for cam in cameras_cfg():
        if not cam.get("script") or (kinds and cam.get("kind") not in kinds):
            continue
        p = ScriptedPipeline(cam, load(cam["script"]))
        p.start()
        end = max([e["t"] for e in p.events] + [0]) + 1
        t = 0.0
        while t <= end:
            p.process(frame, t)
            t += 0.2


@pytest.fixture()
def played(site):
    _play()
    return site


@pytest.fixture()
def offline_amber(monkeypatch):
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.setenv("AMBER_PROVIDER", "offline")
    from app.main import app

    return TestClient(app)


def _worker(e, name):
    return next(w for w in e.data["workers"] if w["worker"] == name)


# -------------------------------------------------------------------------------------------- lost box
def test_lost_box_rebuilds_the_journey_from_several_cameras(played):
    e = P.investigate_lost_box("DM0401")
    j = e.data["journeys"][0]
    assert e.status == "ok"
    assert [s["camera_id"] for s in j["stops"]] == ["CAM-POV", "CAM-AISLE-2"]  # receiving, then the L2 store aisle
    assert j["last"]["shelf_id"] == "L2-B1" and "not its shelf" in e.answer and "L2-B2" in e.answer
    assert {"CAM-POV", "CAM-AISLE-2"} <= {s.id for s in e.sources if s.type == "camera_frame"}
    assert "Hoist landing L3" in j["not_seen_by"]
    assert e.data["offers"] == [{"label": "Ask to move DM0401 to L2-B2", "say": "move box DM0401 to shelf L2-B2"}]
    assert e.data["read_only"] is True


def test_lost_box_on_the_wrong_floor_offers_that_floors_supervisor(played):
    e = P.investigate_lost_box("BV2401")
    j = e.data["journeys"][0]
    assert j["last"]["camera"] == "Hoist landing L3" and "not its floor" in j["summary"]
    assert e.data["offers"][0]["say"] == "tell SUP-L3 to look for box BV2401 near Hoist landing L3"


def test_one_step_per_worker_plus_plan_and_merge(played):
    e = P.investigate_lost_box("DM0401")
    steps = e.data["steps"]
    assert steps[0].startswith("Plan:") and steps[-1].startswith("Merge:")
    assert len(steps) == len(e.data["workers"]) + 2
    assert len(e.data["workers"]) == 5  # 4 cameras (the default limit) + phone/map scans


def test_demo_footage_counts_before_the_clips_are_recorded(site):
    _play(("pov",))  # only receiving has been recorded; the aisle clip is read as demo footage
    e = P.investigate_lost_box("DM0401")
    aisle = next(s for s in e.data["journeys"][0]["stops"] if s["camera_id"] == "CAM-AISLE-2")
    assert {h["kind"] for h in aisle["hits"]} == {"footage"}
    assert any(s.type == "video" and s.offset_s == 4.8 for s in e.sources)
    assert "not site times" in e.answer and e.confidence < 0.8  # a replay alone is weaker evidence


def test_not_received_has_nothing_to_trace(site):
    e = P.investigate_lost_box("DM0401")
    assert e.status == "needs_human" and "has not been received" in e.answer and "workers" not in e.data


def test_several_items_ask_which_and_scan_nothing(site, monkeypatch):
    called = []
    monkeypatch.setattr(P, "run_workers", lambda *a, **k: called.append(1) or [])
    e = P.investigate_lost_box("the valves")
    assert e.status == "needs_human" and e.data["choices"] and not called


def test_unknown_item_is_unmatched(site):
    assert P.investigate_lost_box("unicorn crate").status == "unmatched"


def test_a_slow_worker_times_out_and_the_rest_still_count(played, monkeypatch):
    real = P.scan_camera

    def slow(cam, *a, **k):
        if cam["id"] == "CAM-HOIST-3":
            time.sleep(2.5)
        return real(cam, *a, **k)

    monkeypatch.setattr(P, "scan_camera", slow)
    t0 = time.perf_counter()
    e = P.investigate_lost_box("DM0401", budget_s=1)
    assert time.perf_counter() - t0 < 2.4  # the answer does not wait for the slow worker
    assert _worker(e, "CAM-HOIST-3")["status"] == "timeout"
    assert e.status == "ok" and e.data["journeys"][0]["last"]["shelf_id"] == "L2-B1"
    assert "Hoist landing L3" in e.data["journeys"][0]["unchecked"]


def test_a_failing_worker_is_reported_not_fatal(played, monkeypatch):
    real = P.scan_camera

    def broken(cam, *a, **k):
        if cam["id"] == "CAM-POV":
            raise RuntimeError("decoder crashed")
        return real(cam, *a, **k)

    monkeypatch.setattr(P, "scan_camera", broken)
    e = P.investigate_lost_box("DM0401")
    assert _worker(e, "CAM-POV")["status"] == "error"
    assert e.status == "ok" and e.data["journeys"][0]["last"]["shelf_id"] == "L2-B1"


def test_camera_limit_is_applied_and_reported(played):
    e = P.investigate_lost_box("DM0401", max_cameras=1)
    assert len([w for w in e.data["workers"] if w["worker"] != P.SCANS]) == 1
    assert e.data["skipped_cameras"] and "camera limit" in e.data["steps"][0]
    assert P.investigate_lost_box("DM0401", max_cameras=99).data["budget"]["cameras"] == P.MAX_CAMERAS


def test_a_live_feed_has_no_earlier_footage(site):
    r = P.scan_camera({"id": "CAM-X", "name": "Test webcam", "kind": "aisle", "level": 2, "source": "0"},
                      {"DM0401": 1}, None, None, time.perf_counter() + 5)
    assert r["status"] == "no_footage" and "no recording" in r["note"]


def test_a_recorded_file_is_sampled_and_decoded(site, tmp_path, monkeypatch):
    import cv2

    from app.amber import search as S

    path = tmp_path / "aisle.mp4"
    vw = cv2.VideoWriter(str(path), cv2.VideoWriter_fourcc(*"mp4v"), 10, (64, 48))
    for i in range(30):
        vw.write(np.full((48, 64, 3), i * 8, np.uint8))
    vw.release()
    frames = iter(range(1000))
    monkeypatch.setattr(S, "_decode", lambda f: ["KYC1:DM0401"] if next(frames) >= 2 else [])
    r = P.scan_camera({"id": "CAM-F", "name": "Recorded aisle", "kind": "aisle", "level": 2, "source": str(path)},
                      {"DM0401": 1}, None, None, time.perf_counter() + 5)
    assert r["footage"] == "recorded clip" and r["status"] == "found"
    assert r["hits"][0]["code"] == "DM0401" and r["hits"][0]["offset_s"] == 1.0  # third sample, every 0.5 s


def test_window_is_capped(played):
    e = P.investigate_lost_box("DM0401", since="2026-11-20T00:00:00")
    assert e.data["window"]["capped"] is True


def test_phone_scans_count_as_a_place(site):
    from app.rules import cartons as rules

    with write_lock, session() as s:
        c = s.exec(select(Carton).where(Carton.label_code == "KYC1:DM0401")).first()
        c.received_at = clock.now() - timedelta(minutes=30)
        c.status = "received"
        s.add(c)
        s.commit()
    rules.handle(rules.CartonObservation(code="KYC1:DM0401", camera_id="PHONE:RCV-01", source="phone",
                                         shelf_id="L2-B2", resting=True))
    e = P.investigate_lost_box("DM0401")
    last = e.data["journeys"][0]["last"]
    assert last["shelf_id"] == "L2-B2" and last["label"] == "phone scan" and "its own shelf" in e.answer
    assert e.data["offers"] == []


# -------------------------------------------------------------------------------------------- stock check
def test_stock_check_level_2_lists_wrong_shelves(played):
    e = P.floor_stock_check(level=2)
    floor = e.data["floors"][0]
    wrong = {p["code"] for p in floor["problems"] if p["group"] == "wrong_shelf"}
    assert e.status == "ok" and floor["role"] == "SUP-L2"
    assert wrong == {"DM0401", "OS5032", "PC5012"}
    assert {"label": "Ask to move DM0401 to L2-B2", "say": "move box DM0401 to shelf L2-B2"} in e.data["offers"]


def test_stock_check_all_floors_one_worker_each(played):
    e = P.floor_stock_check()
    assert [w["worker"] for w in e.data["workers"]] == ["L0", "L1", "L2", "L3", "L4"]
    groups = {(p["code"], p["group"]) for f in e.data["floors"] for p in f["problems"]}
    assert ("GR5132", "wrong_floor") in groups      # seeded: L0 box on an L1 shelf
    assert ("BV2401", "wrong_floor") in groups      # the hoist took it to L3; it belongs on L2
    l3 = next(f for f in e.data["floors"] if f["level"] == 3)
    assert any(p["code"] == "BV2401" for p in l3["problems"])  # reported to the floor it is on


def test_received_box_never_seen_is_missing(site):
    with write_lock, session() as s:
        c = s.exec(select(Carton).where(Carton.label_code == "KYC1:DM0402")).first()
        c.received_at = clock.now()
        c.status = "received"
        s.add(c)
        s.commit()
    e = P.floor_stock_check(level=2)
    miss = [p for p in e.data["floors"][0]["problems"] if p["group"] == "missing"]
    assert [p["code"] for p in miss] == ["DM0402"] and "never recorded" in miss[0]["why"]


def test_unknown_labels_and_stale_boxes(site):
    with write_lock, session() as s:
        s.add(UnknownCode(code="KYC1:ZZ9999", camera_id="CAM-AISLE-2", first_seen=clock.now(), last_seen=clock.now()))
        s.commit()
    e = P.floor_stock_check(level=2)
    assert any(p["group"] == "unknown" and p["code"] == "KYC1:ZZ9999" for p in e.data["floors"][0]["problems"])
    clock.advance(hours=30)
    stale = [p for p in P.floor_stock_check(level=2).data["floors"][0]["problems"] if p["group"] == "stale"]
    assert stale and P.floor_stock_check(level=2, stale_hours=48).data["floors"][0]["counts"].get("stale") is None


def test_stock_check_unknown_floor(site):
    e = P.floor_stock_check(level=9)
    assert e.status == "unmatched" and e.data["levels"] == [0, 1, 2, 3, 4]


# -------------------------------------------------------------------------------------------- dispute
def test_dispute_compares_claim_count_and_later_sightings(played):
    e = P.delivery_dispute("DEL-2211", claimed_count=6)
    assert e.status == "ok"
    assert e.data["counted"] and len(e.data["counted"]) == 5 and e.data["short"] == ["DM0402"]
    assert "DM0402" in e.data["seen_after"]  # the aisle camera recorded it on L2-B3 after the gate count
    assert "support the supplier" in e.data["verdict"]
    assert e.data["offers"] == [{"label": "Build the evidence pack for DEL-2211", "say": "evidence pack for DEL-2211"}]
    assert [w["worker"] for w in e.data["workers"]] == ["records", "gate_count", "after_receipt"]


def test_dispute_flags_codes_not_on_the_order(played):
    e = P.delivery_dispute("del2211", claimed_codes="BV2401, QQ1234")
    assert e.data["delivery_id"] == "DEL-2211" and e.data["claimed_codes"] == ["BV2401", "QQ1234"]
    assert "Not on this order: QQ1234" in e.answer


def test_dispute_before_arrival_needs_a_person(site):
    e = P.delivery_dispute("DEL-2211", claimed_count=6)
    assert e.status == "needs_human" and "has not arrived" in e.answer


def test_dispute_unknown_delivery(site):
    assert P.delivery_dispute("DEL-0000").status == "unmatched"


# -------------------------------------------------------------------------------------------- read-only
def _counts() -> tuple[int, ...]:
    with session() as s:
        return tuple(s.exec(select(func.count()).select_from(m)).one()
                     for m in (Alert, Sighting, DeliveryIssue, UnknownCode))


def test_the_pack_changes_nothing(played, tmp_path):
    from app.settings import ROOT

    out = ROOT / "output"
    files = set(out.iterdir()) if out.exists() else set()
    before = _counts()
    with session() as s:
        cartons = [(c.label_code, c.status, c.last_seen_shelf_id, c.dest_shelf_id) for c in s.exec(select(Carton)).all()]
    P.investigate_lost_box("DM0401")
    P.investigate_lost_box("BV2401")
    P.floor_stock_check()
    P.delivery_dispute("DEL-2211", claimed_count=6)
    assert _counts() == before
    with session() as s:
        assert [(c.label_code, c.status, c.last_seen_shelf_id, c.dest_shelf_id) for c in s.exec(select(Carton)).all()] == cartons
    assert (set(out.iterdir()) if out.exists() else set()) == files  # no evidence pack built behind your back


# -------------------------------------------------------------------------------------------- wiring
def test_registered_as_read_only_tools():
    for name in T.PACK_TOOLS:
        assert name in T.TOOLS and name not in T.WRITE_TOOLS
        assert T.json_schema(name)["type"] == "object"


@pytest.mark.parametrize("text,tool,args", [
    ("Investigate where DM0401 went", "investigate_lost_box", {"item": "DM0401"}),
    ("trace BV2401 from the gate", "investigate_lost_box", {"item": "BV2401"}),
    ("where did DM0401 go?", "investigate_lost_box", {"item": "DM0401"}),
    ("investigate the AHU-3 damper kit", "investigate_lost_box", {"item": "AHU-3 damper kit"}),
    ("Run the end-of-day stock check", "floor_stock_check", {"level": None}),
    ("stock check level 2", "floor_stock_check", {"level": 2}),
    ("stock-check --level 2", "floor_stock_check", {"level": 2}),
    ("stocktake for the ground floor", "floor_stock_check", {"level": 0}),
    ("Supplier says DEL-2211 had 6 boxes", "delivery_dispute", {"delivery_id": "DEL-2211", "claimed_count": 6}),
    ("dispute DEL-2211", "delivery_dispute", {"delivery_id": "DEL-2211", "claimed_count": None}),
])
def test_offline_phrases(text, tool, args):
    assert offline.OfflineProvider().route(text) == [(tool, args)]


def test_existing_phrases_still_route_as_before():
    r = offline.OfflineProvider().route
    assert r("where is DM0401")[0][0] == "find_material"
    assert r("I can't find box DM0401")[0][0] == "find_item"
    assert r("has DEL-2211 arrived?")[0][0] == "vehicle_status"
    assert r("evidence pack for DEL-2211")[0][0] == "evidence_pack"


def test_chat_shows_steps_and_offers(played, offline_amber):
    body = offline_amber.post("/api/amber/chat", json={"text": "investigate where DM0401 went", "role": "SUP-L2"}).json()
    assert body["data"]["tools"] == ["investigate_lost_box"]
    assert body["data"]["offers"][0]["say"] == "move box DM0401 to shelf L2-B2"
    assert body["data"]["tool_calls"][0]["data"]["steps"][0].startswith("Plan:")


def test_an_offer_only_opens_a_preview(played, offline_amber):
    before = _counts()
    move = offline_amber.post("/api/amber/chat", json={"text": "move box DM0401 to shelf L2-B2", "role": "SUP-L2"}).json()
    assert move["data"]["confirm"]["tool"] == "request_move"
    tell = offline_amber.post("/api/amber/chat", json={
        "text": "tell SUP-L3 to look for box BV2401 near Hoist landing L3", "role": "SUP-L2"}).json()
    assert tell["data"]["confirm"]["tool"] == "notify_role"
    assert _counts() == before  # nothing sent until Confirm
