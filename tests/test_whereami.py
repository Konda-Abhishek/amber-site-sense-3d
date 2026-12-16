"""'Where am I?': box + shelf -> right or wrong place, in the standard envelope; a scan alone never moves a box."""
from __future__ import annotations

import cv2
import pytest
from fastapi.testclient import TestClient

from app.main import app
from app.services import bim, scanlocate, whereami


def item(i):
    return next(x for x in bim.items() if x["id"] == i)


@pytest.fixture()
def client(site):
    return TestClient(app)


def ask(client, code, **kw):
    r = client.post("/api/place/check", json={"code": code, **kw})
    assert r.status_code == 200
    return r.json()


def test_full_response_for_a_box_on_the_wrong_shelf(client):
    e = ask(client, "KYC1:HV5122", marker_id=29)
    assert set(e) == {"status", "answer", "data", "confidence", "confidence_factors", "needs_human", "human_action",
                      "sources", "model_info", "generated_at"}
    assert e["status"] == "needs_human" and e["confidence"] == 0.95
    assert e["confidence_factors"] == {"box_qr": 1.0, "place_aruco": 0.95}
    d = e["data"]
    assert (d["you_are_at"], d["dest_shelf"], d["result"], d["found_by"], d["saved"]) == (
        "L0-G4", "L0-G2", "wrong_shelf", "aruco", False)
    assert d["box_challan_no"] == "DC-7752 / 28" and d["challan_place"] == "L0-G2"
    assert {"shelf_marker", "box_challan", "po_line"} <= {s["type"] for s in e["sources"]}
    assert "Move it to Ground floor, Shelf G2" in e["human_action"] and "aruco" in e["model_info"]["models"]


def test_confidence_follows_how_the_place_was_given(client):
    marker, label, hand = (ask(client, "HH5121", **k) for k in ({"marker_id": 27}, {"label": "KYS1:L0-G2"}, {"shelf": "L0-G2"}))
    assert [x["status"] for x in (marker, label, hand)] == ["ok", "ok", "needs_human"]
    assert [x["confidence"] for x in (marker, label, hand)] == [0.95, 0.95, 0.8]
    assert all(x["data"]["result"] == "correct" for x in (marker, label, hand))
    none = ask(client, "HH5121")
    assert none["data"]["result"] == "place_needed" and none["confidence"] < 0.6 and "Shelf G2" in none["answer"]


def test_wrong_floor_unknown_box_and_unknown_marker(client):
    e = ask(client, "FM5212", shelf="L3-A5")
    assert e["data"]["result"] == "wrong_floor" and e["data"]["directions"] == [
        "Take the hoist to Level 4.", "Walk to the Level 4 store door.", "Level 4, Shelf D2 is in aisle 2."]
    assert ask(client, "ZZ9999", shelf="L3-A5")["status"] == "unmatched"
    assert ask(client, "HH5121", marker_id=31)["data"]["result"] == "unknown_place"  # 30-49 are rooms
    assert ask(client, "HH5121", shelf="L9-Z9")["status"] == "unmatched"


def test_nothing_moves_until_saved(client):
    before = item("HV5122")
    ask(client, "HV5122", marker_id=27)
    assert item("HV5122")["place"] == before["place"] == "L0-G4"
    e = ask(client, "HV5122", marker_id=27, save=True)
    assert e["status"] == "ok" and e["data"]["saved"] and e["data"]["saved_by"] == "RCV-01"
    after = item("HV5122")
    assert after["place"] == "L0-G2" and after["status_word"] == "Stored" and after["confidence"] == pytest.approx(0.95, abs=0.01)


def test_saving_the_wrong_place_raises_the_usual_alert(client):
    e = ask(client, "HH5121", shelf="L1-C3", save=True)
    assert e["data"]["alert"] == "wrong_shelf" and item("HH5121")["place"] == "L1-C3"
    assert item("HH5121")["status_word"] == "Wrong floor"
    alerts = client.get("/api/alerts").json()["alerts"]
    assert any(a["type"] == "wrong_shelf" and "HH5121" in str(a) for a in alerts)


def test_asking_where_a_box_goes_keeps_its_place(client):
    for code in ("HH5121", "FM5212"):
        was = item(code)
        client.post("/api/scan", json={"code": f"KYC1:{code}"})
        now = item(code)
        assert (was["place"], was["status_word"]) == (now["place"], now["status_word"])


def test_phone_scan_knows_every_shelf(client):
    assert "Ground floor, Shelf G2" in scanlocate.locate("KYC1:HH5121")["answer"]
    assert "isn't known" not in scanlocate.locate("KYC1:HH5121")["answer"]
    rows = whereami.shelves()
    assert len(rows) == 29 and len({r["marker_id"] for r in rows}) == 29
    for r in rows:
        assert scanlocate.locate(f"KYS1:{r['id']}")["kind"] == "place", r["id"]


def test_phone_marker_list_is_the_printed_one():
    import json
    import re

    from app.settings import ROOT

    js = (ROOT / "web/vendor/aruco-4x4-50.js").read_text()
    codes = json.loads(re.search(r"codeList: (\[\[.*\]\])", js)[1])
    d = cv2.aruco.getPredefinedDictionary(cv2.aruco.DICT_4X4_50)
    for i, (a, b) in enumerate(codes):
        bits = "".join(str(int(v > 127)) for v in cv2.aruco.generateImageMarker(d, i, 6)[1:5, 1:5].ravel())
        assert bits == f"{a:08b}{b:08b}"
    assert len(codes) == 50
