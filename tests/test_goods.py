"""Goods page: every tracked item has exactly one place status; demo entries are marked and stay out of everything else."""
from __future__ import annotations

from fastapi.testclient import TestClient

from app.services import goods
from tests.test_scripted import play


def test_counts_cover_every_item_once(site):
    d = goods.overview()
    ours = [r for r in d["goods"] if r["source"] == "site"]
    assert len(ours) == 154 and len({r["id"] for r in ours}) == 154
    assert sum(r["group"] == "placed" for r in ours) == 135 and sum(r["status"] == "misplaced" for r in ours) == 9 and sum(r["status"] == "due" for r in ours) == 10
    assert sum(g["count"] for g in d["groups"]) == len(d["goods"]) + len(d["unknown"])
    assert all(r["item"] and r["where"] and r["goes_to"] for r in d["goods"])


def test_statuses_follow_the_cameras(site):
    for cam in ("CAM-GATE-1", "CAM-HOIST-3", "CAM-AISLE-2", "CAM-POV", "CAM-ROOM-L3PR"):
        play(cam)
    d = goods.overview()
    r = {x["id"]: x for x in d["goods"]}
    assert r["DM0401"]["status_word"] == "Wrong shelf" and r["DM0401"]["next_step"] == "Move it to Level 2, Shelf B2."
    assert r["BV2401"]["status_word"] == "Wrong floor" and r["CH-2"]["status_word"] == "Wrong room"
    assert r["BV2402"]["group"] == "placed"
    seen = [u for u in d["unknown"] if u["source"] == "site"]
    assert any(u["where"] == "Level 2, Shelf B3" for u in seen)  # the unlabelled stack in the aisle clip


def test_demo_entries_stay_on_this_page(site):
    from app.amber import tools as T
    from app.main import app

    c = TestClient(app)
    d = c.get("/api/goods").json()
    demo = [r for r in d["goods"] + d["unknown"] if r["source"] == "demo"]
    assert len(demo) == 25 and {g["id"] for g in d["groups"]} == set(goods.GROUPS)
    codes = {x["code"] for x in c.get("/api/cartons").json()["data"]["cartons"]}
    assert not codes & {r["id"] for r in demo} and len(codes) == 152
    assert T.call("find_material", {"query": "fire-rated ceiling tiles"}).status != "ok"
