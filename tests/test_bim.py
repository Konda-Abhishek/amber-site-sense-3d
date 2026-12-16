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
    assert bf["pos"] and bf["accuracy"] == "exact" and bf["place"] == "L2-B3"
    assert abs(bf["pos"]["y"] - 2 * bim.FLOOR_H) < 4.5  # on the Level 2 rack
    r = bim.route3d("BF1201")
    assert r["steps"][0] == "You are at Gate 1 (North)."
    assert any("hoist to Level 2" in s for s in r["steps"]) and "Shelf B3" in r["steps"][-1]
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


# ---- bigger building, more shelves and stock (the new shelves are in the 3D model only, not on the 2D map)
NEW_SHELVES = {f"L2-B{i}" for i in range(4, 10)} | {f"L3-A{i}" for i in range(3, 7)} \
    | {f"L0-G{i}" for i in range(1, 5)} | {f"L1-C{i}" for i in range(1, 6)} | {f"L4-D{i}" for i in range(1, 6)}


def test_bigger_rooms_fit_every_shelf_and_prop(site):
    m = bim.model()
    sp = {s["id"]: s for s in m["spaces"] + m["outside"]}
    assert max(p[0] for p in m["footprint"]) >= 86
    racks = {r["id"]: r for r in m["racks"] if not r["dummy"]}
    assert NEW_SHELVES <= set(racks) and not NEW_SHELVES & set(sitemap.places())
    for r in m["racks"]:
        s = sp[f"L{r['level']}-STORE"]
        assert s["x0"] < r["x0"] and r["x1"] < s["x1"] and s["z0"] < r["z0"] and r["z1"] < s["z1"], r["id"]
    for lv in range(5):
        row = sorted((r for r in m["racks"] if r["level"] == lv), key=lambda r: r["x0"])
        assert all(a["x1"] + 2 < b["x0"] for a, b in zip(row, row[1:]))  # an aisle between every two racks
    assert len(m["props"]) > 50
    for p in m["props"]:
        s = sp[p["space"]]
        assert s["x0"] <= p["x0"] and p["x1"] <= s["x1"] and s["z0"] <= p["z0"] and p["z1"] <= s["z1"], p["id"]


def test_stock_is_where_it_was_scanned(site):
    # BV2402 also belongs on a new shelf (L2-B4), but it is on today's truck, not stock already put away
    its = [i for i in bim.items() if i["should_be_place"] in NEW_SHELVES and i["id"] != "BV2402"]
    assert len(its) == 144 and all(i["accuracy"] == "exact" and i["spread"] == 0 for i in its)
    assert len({tuple(i["pos"].values()) for i in its}) == 144  # no two boxes in the same slot
    racks = {r["id"]: r for r in bim.model()["racks"]}
    for i in its:
        r = racks[i["place"]]
        assert (i["status"] == "ok") == (i["place"] == i["should_be_place"]) == (not i["misplaced"])
        assert int(i["pos"]["y"] // bim.FLOOR_H) == r["level"]  # web/bim.js picks the floor from the height like this
        assert r["x0"] < i["pos"]["x"] < r["x1"] and r["z0"] < i["pos"]["z"] < r["z1"]
    wrong = {i["id"]: i for i in its if i["misplaced"]}
    assert len(wrong) == 9 and {i["level"] for i in wrong.values()} == {0, 1, 2, 3, 4}  # some on every floor
    assert wrong["HV5122"]["status_word"] == "Wrong shelf" and wrong["FM5212"]["status_word"] == "Wrong floor"
    assert wrong["HV5122"]["should_pos"] and wrong["HV5122"]["place"] == "L0-G4"

def test_route_to_every_new_shelf(site):
    A = bim.model()["anchors"]
    for sh in NEW_SHELVES:
        r = bim.route3d(sh)
        assert r and r["metres"] > 0 and f"Shelf {sh[3:]}" in r["steps"][-1], sh
        assert r["points"][-1][0] == A[sh]["x"] and r["points"][-1][2] == A[sh]["z"]
        assert any("store door" in s for s in r["steps"])
        lv = int(sh[1])
        assert lv == 0 or any(f"hoist to Level {lv}" in s for s in r["steps"])
        assert r["points"][-1][1] == round(lv * bim.FLOOR_H + 0.25, 2)


def test_stock_is_not_a_truck_and_answers_read_well(site):
    from app.amber import tools as T
    from app.services import deliveries

    assert not any("DEL-35" in b["delivery_id"] for b in deliveries.expected_arrivals().data["bookings"])
    st = deliveries.status("DEL-3501")
    assert st.status == "ok" and "5 of 6 cartons are stored" in st.answer  # PC5012 is on the wrong shelf
    e = T.call("show_on_map", {"item": "smoke detector"})
    assert "Level 2, Shelf B8" in e.answer and "3D site view" in e.answer and len(e.data["ui_action"]["pin_ids"]) == 2


def test_every_floor_has_stock_and_the_2d_map_is_as_before(site):
    from fastapi.testclient import TestClient

    from app.amber import tools as T
    from app.main import app

    assert {i["level"] for i in bim.items() if i["place"] in NEW_SHELVES} == {0, 1, 2, 3, 4}
    c = TestClient(app)
    for lv in (0, 2, 3):
        d = c.get("/api/map", params={"level": lv}).json()
        assert d["off_map"] == [] and all(x["items"] == x["misplaced"] == 0 for x in d["levels"]) and not [p for p in d["pins"] if p["kind"] != "alert"]
    assert c.get("/api/map").json()["level"] == 0  # wrong boxes on 3D-only shelves do not move the 2D map
    e = T.call("find_material", {"query": "what's on shelf D3"})
    assert "Refrigerant cylinder" in e.answer and "Level 4, Shelf D3" in e.answer
