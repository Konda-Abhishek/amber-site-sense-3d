"""Challan proof: every box has both challans, they agree with the records, and the place check follows the box."""
from __future__ import annotations

from fastapi.testclient import TestClient
from PIL import Image
from sqlmodel import select

from app.db import session
from app.main import app
from app.models import Carton
from app.services import challans
from tests.test_scripted import play


def test_every_box_has_matching_challans(site):
    with session() as s:
        codes = {c.label_code.split(":")[-1]: c for c in s.exec(select(Carton)).all()}
    w = challans._written()
    assert set(w["boxes"]) == set(codes) and len(codes) == 152
    for d in w["delivery_challans"]:
        mine = [b for b in w["boxes"].values() if b["delivery_challan"] == d["id"]]
        assert len(mine) == d["boxes"] and sum(b["quantity"] for b in mine) == d["quantity"]
        assert sorted(b["serial"] for b in mine) == list(range(1, d["boxes"] + 1))
    for code, b in w["boxes"].items():
        c = codes[code]
        assert (b["item"], b["part_no"], b["quantity"], b["po"], b["delivery_id"], b["place_at"]) == (
            c.item_name, c.part_number, c.qty_in_carton, c.po_number, c.delivery_id, c.dest_shelf_id), code
        with Image.open(challans.FOLDER / "boxes" / f"{code}.jpg") as im:
            assert im.width > 1000


def test_proof_says_if_the_box_is_where_the_challan_says(site):
    ok, wrong, unseen = challans.proof("CE5011"), challans.proof("FM5212"), challans.proof("BV2401")
    assert ok["status"] == "ok" and ok["where"] == "It is on Level 2, Shelf B4, where the challan says."
    assert wrong["status"] == "crit" and wrong["where"] == "It is at Level 3, Shelf A5, but the challan says Level 4, Shelf D2."
    assert [c["name"] for c in wrong["checks"] if not c["ok"]] == ["Place"]
    assert unseen["status"] == "info" and "Level 2, Shelf B2" in unseen["where"]
    play("CAM-HOIST-3")
    assert challans.proof("BV2401")["status"] == "crit"


def test_challan_api(site):
    c = TestClient(app)
    p = c.get("/api/challans/HH5121").json()
    for k in ("box_challan", "delivery_challan"):
        r = c.get(p[k]["image"])
        assert r.status_code == 200 and r.headers["content-type"] == "image/jpeg"
    assert p["delivery_challan"]["no"] == "DC-7752" and p["box_challan"]["no"] == "DC-7752 / 25"
    assert c.get("/api/challans/CH-2").json()["box_challan"] is None  # equipment: nothing on file
    assert c.get("/api/challans/NOPE").status_code == 404
