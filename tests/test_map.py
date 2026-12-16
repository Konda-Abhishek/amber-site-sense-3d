"""Phase 4: the 'Find it' map. Pins (last seen vs should be, honest accuracy), routes and the map's actions."""
from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from tests.test_scripted import play

ALL_CAMS = ("CAM-GATE-1", "CAM-HOIST-3", "CAM-AISLE-2", "CAM-POV", "CAM-ROOM-L3PR")


@pytest.fixture()
def client(site):
    for cam in ALL_CAMS:
        play(cam)
    from app.main import app

    return TestClient(app)  # no `with`: the lifespan (camera threads) does not start


def _pins(client, level):
    return {p["id"]: p for p in client.get("/api/map", params={"level": level}).json()["pins"]}


def test_site_map_config_is_consistent():
    from app.services import sitemap

    pl = sitemap.places()
    assert set(sitemap.levels()) == {0, 2, 3}
    for e in sitemap.cfg()["graph"]:
        assert e[0] in pl and e[1] in pl, e
    for cam in ("CAM-GATE-1", "CAM-GATE-2", "CAM-HOIST-3", "CAM-AISLE-2", "CAM-ROOM-L3PR"):
        assert cam in pl
    for shelf in ("L2-B1", "L2-B2", "L2-B3", "L3-A1", "L3-A2"):
        assert pl[shelf]["kind"] == "shelf"
    for a in pl:  # every graph node can reach the gate
        if a in sitemap._graph():
            assert sitemap.route("GATE-1", a), a


def test_map_levels_and_counts(client):
    m = client.get("/api/map").json()
    assert m["level"] == 2  # first level with something misplaced
    counts = {x["level"]: x for x in m["levels"]}
    assert counts[2]["misplaced"] == 1 and counts[3]["misplaced"] == 2 and counts[0]["misplaced"] == 0
    assert m["you_are_here"] == "HOIST-L2" and m["view"] and m["plan"]["shapes"]
    assert {p["id"] for p in m["unseen"]} == {"CH0202", "SWGR-A"}  # never placed on the map: no guessing
    assert client.get("/api/map", params={"level": 7}).status_code == 404


def test_map_pins_last_seen_vs_should_be(client):
    l2 = _pins(client, 2)
    dm = l2["DM0401"]
    assert dm["status_word"] == "Wrong shelf" and dm["place"] == "L2-B3" and dm["should_be_place"] == "L2-B2"
    assert dm["accuracy"] == "exact" and dm["radius"] == 0  # seen on a shelf: sharp pin
    assert dm["source"] == "Level 2 store camera" and dm["last_seen_time"] == "2:00 pm"
    assert dm["clip"]["camera_id"] == "CAM-AISLE-2" and 0 < dm["confidence"] <= 1
    assert l2["BV2402"]["status_word"] == "Stored" and l2["BV2402"]["status"] == "ok"
    assert "KYC1" not in str({k: v["title"] for k, v in l2.items()})
    l3 = _pins(client, 3)
    bv = l3["BV2401"]
    assert bv["status_word"] == "Wrong floor" and bv["place"] == "HOIST-L3" and bv["should_be_place"] == "L2-B2"
    assert bv["accuracy"] == "hoist" and bv["radius"] > 0  # seen only near the hoist: shaded circle
    assert bv["clip"]["camera_id"] == "CAM-HOIST-3"
    ch = l3["CH-2"]
    assert ch["kind"] == "equipment" and ch["status_word"] == "Wrong room" and ch["place"] == "L3-PR-01"
    l0 = _pins(client, 0)
    assert all(p["kind"] == "alert" for p in l0.values()) and any(p["place"] == "GATE-1" for p in l0.values())


def test_route_steps_across_levels(client):
    r = client.get("/api/map/route", params={"src": "GATE-1", "to": "L3-PR-01"}).json()
    assert r["path"][0] == "GATE-1" and r["path"][-1] == "L3-PR-01" and r["levels"] == [0, 3]
    assert r["steps"][0] == "You are at Gate 1 (North)."
    assert "Take the hoist to Level 3." in r["steps"]
    assert r["steps"][-1].startswith("Level 3 plant room is") and r["metres"] > 0
    assert set(r["lines"]) == {"0", "3"} and all(len(v) >= 2 for v in r["lines"].values())
    assert not any(".." in s or "L3-" in s for s in r["steps"])  # plain words, no codes
    # 'you are here' from a scanned shelf label
    s = client.get("/api/map/route", params={"label": "KYS1:L2-B3", "to": "L2-B1"}).json()
    assert s["path"][0] == "L2-B3" and s["levels"] == [2] and "Shelf B1" in s["steps"][-1]
    # default start for a level is its hoist landing
    d = client.get("/api/map/route", params={"level": 3, "to": "L2-B2"}).json()
    assert d["path"][0] == "HOIST-L3" and "Take the hoist to Level 2." in d["steps"]
    assert client.get("/api/map/route", params={"src": "GATE-1", "to": "MOON"}).status_code == 404
    assert client.get("/api/map/where", params={"label": "KYR1:L3-PR-01"}).json()["level"] == 3


def test_not_here_lowers_confidence_and_logs(client):
    from tests.conftest import alerts_of

    before = _pins(client, 2)["DM0401"]["confidence"]
    r = client.post("/api/map/not_here", json={"pin_id": "DM0401", "place": "L2-B1", "role": "SUP-L2"}).json()
    assert r["status"] == "ok" and "Level 2, Shelf B1" in r["answer"]
    after = _pins(client, 2)["DM0401"]["confidence"]
    assert after < before
    notes = alerts_of("item_not_here")
    assert len(notes) == 1 and notes[0].severity == "info" and notes[0].created_by == "SUP-L2"
    from app import display as dsp

    assert "couldn't find" in dsp.alert_message(notes[0])["line"]
    assert client.post("/api/map/not_here", json={"pin_id": "NOPE99"}).json()["status"] == "unmatched"


def test_found_moves_the_pin(client):
    r = client.post("/api/map/found", json={"pin_id": "DM0401", "place": "L2-B2", "role": "SUP-L2"}).json()
    assert r["status"] == "ok" and r["data"]["rule"] == "put_away_confirmed"
    from tests.conftest import alerts_of

    assert all(a.status == "resolved" for a in alerts_of("wrong_shelf"))
    dm = _pins(client, 2)["DM0401"]
    assert dm["place"] == "L2-B2" and dm["status_word"] == "Stored" and dm["source"] == "phone scan"
    assert client.post("/api/map/found", json={"pin_id": "DM0401", "place": "YARD"}).json()["status"] == "needs_human"


def test_light_up_uses_locate(client):
    r = client.post("/api/map/light", json={"pin_id": "DM0401"}).json()
    assert r["status"] == "ok" and r["sources"]


def test_show_on_map_tool_matches_map(client):
    from app.amber import tools as T

    e = T.call("show_on_map", {"item": "BV2401"})
    assert e.data["ui_action"] == {"type": "show_on_map", "level": 3, "pin_ids": ["BV2401"]}
    assert e.data["links"]["map"] == "/api/map?level=3"
    lvl = T.call("show_on_map", {"item": "level 2"})
    assert lvl.status == "ok" and lvl.data["ui_action"]["level"] == 2
    none = T.call("show_on_map", {"item": "unicorn horns"})
    assert none.status == "unmatched" and "ui_action" not in none.data
