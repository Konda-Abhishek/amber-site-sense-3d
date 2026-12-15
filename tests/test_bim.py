"""3D site view (dummy BIM): generated building, anchors for every map place, camera coverage, item markers, routes."""
from __future__ import annotations

from app.services import bim, sitemap
from app.settings import cameras_cfg
from tests.test_scripted import play


def test_model_is_irregular_and_stable(site):
    bim.forget()
    m = bim.model()
    assert [lv["level"] for lv in m["levels"]] == [0, 1, 2, 3, 4]
    assert len(m["footprint"]) > 4  # not a plain rectangle (wing + stair bump)
    widths = {round(s["x1"] - s["x0"], 1) for s in m["spaces"] if s["kind"] != "corridor"}
    assert len(widths) > 8  # spaces of many different sizes, not a uniform grid
    racks = m["racks"]
    assert len({r["z1"] - r["z0"] for r in racks}) > 3 and len({r["h"] for r in racks}) > 1
    seed = {"L2-B1", "L2-B2", "L2-B3", "L3-A1", "L3-A2"}
    assert seed <= {r["id"] for r in racks if not r["dummy"]}
    assert any(r["dummy"] for r in racks)
    assert {"L1-ELEC-01", "L3-PR-01", "L4-PR-01"} <= {s["id"] for s in m["spaces"]}
    bim.forget()
    assert bim.model() == m  # fixed seed: same building every load


def test_every_map_place_has_a_3d_anchor(site):
    m = bim.model()
    missing = [p for p, v in sitemap.places().items() if v["kind"] != "camera" and p not in m["anchors"]]
    assert missing == []


def test_each_camera_covers_a_place(site):
    m = bim.model()
    assert {c["id"] for c in m["cameras"]} == {c["id"] for c in cameras_cfg()}
    for c in cameras_cfg():
        f = bim.focus_for_camera(c["id"])
        assert f and f["anchor"], c["id"]
    assert bim.focus_for_camera("CAM-AISLE-2")["camera"]["covers"] == "L2-STORE"
    assert bim.focus_for_camera("CAM-ROOM-L3PR")["camera"]["covers"] == "L3-PR-01"
    assert bim.focus_for_camera("CAM-GATE-2")["camera"]["covers"] == "GATE-2"
    assert bim.focus_for_camera("NOPE") is None


def test_items_and_route_to_a_box(site):
    play("CAM-AISLE-2")
    its = {i["id"]: i for i in bim.items()}
    bf = its["BF1201"]
    assert bf["pos"] and bf["accuracy"] == "exact" and bf["place"] == "L2-B1"
    assert abs(bf["pos"]["y"] - 2 * bim.FLOOR_H) < 4.5  # on the Level 2 rack
    r = bim.route3d("BF1201")
    assert r["steps"][0] == "You are at Gate 1 (North)."
    assert any("hoist to Level 2" in s for s in r["steps"]) and "Shelf B1" in r["steps"][-1]
    ys = [p[1] for p in r["points"]]
    assert ys[0] < 1 and max(ys) > 2 * bim.FLOOR_H - 0.5  # starts on the ground, rides the hoist up
    # unseen items route to where they should be
    unseen = next(i for i in its.values() if not i["pos"] and i["should_be_place"])
    assert bim.route3d(unseen["id"])["to"] == unseen["should_be_place"]


def test_bim_api(site):
    from fastapi.testclient import TestClient

    from app.main import app

    c = TestClient(app)
    d = c.get("/api/bim").json()
    assert d["model"]["spaces"] and isinstance(d["items"], list)
    assert c.get("/api/bim/focus", params={"camera": "CAM-HOIST-3"}).json()["camera"]["covers"] == "HOIST-L3"
    assert c.get("/api/bim/focus", params={"camera": "CAM-GATE-1"}).json()["camera"]["video"] == "/videos/gate1_entrance.mp4"
    assert next(g for g in d["model"]["gates"] if g["id"] == "GATE-1")["video"] == "/videos/gate1_entrance.mp4"
    v = c.get("/videos/gate1_entrance.mp4")
    assert v.status_code == 200 and v.headers["content-type"].startswith("video/mp4")
    assert c.get("/api/bim/route", params={"to": "L3-PR-01"}).json()["steps"][-1].startswith("Level 3 plant room")
    assert c.get("/api/bim/route", params={"to": "NOWHERE"}).status_code == 404
