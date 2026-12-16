"""Phone upload: an uploaded box / nameplate + a place -> accepted or not, with challans, in the standard envelope."""
from __future__ import annotations

from datetime import timedelta
from io import BytesIO

import cv2
import numpy as np
import pytest
from fastapi.testclient import TestClient

from app import clock, labels
from app.main import app
from app.services import bim, photocheck
from app.settings import ROOT
from app.vision import nameplate


def item(i):
    return next(x for x in bim.items() if x["id"] == i)


@pytest.fixture()
def client(site, monkeypatch):
    for k in ("GEMINI_API_KEY", "ANTHROPIC_API_KEY"):
        monkeypatch.delenv(k, raising=False)
    return TestClient(app)


def ocr(monkeypatch, *lines, conf=0.9):
    """Text reading with a known answer, so these tests need no OCR model."""
    monkeypatch.setattr(nameplate, "read_text", lambda img: ([(t, conf) for t in lines], "test"))


def scene(img, size=(1280, 720), w=520):
    im = np.array(img)
    im = cv2.cvtColor(im, cv2.COLOR_GRAY2BGR) if im.ndim == 2 else im
    h = int(w * im.shape[0] / im.shape[1])
    bg = np.full((size[1], size[0], 3), (90, 120, 150), np.uint8)
    y, x = (size[1] - h) // 2, (size[0] - w) // 2
    bg[y:y + h, x:x + w] = cv2.resize(im, (w, h), interpolation=cv2.INTER_AREA)
    return bg


def box(code, name="Safety vest", dest="L0-G2"):
    return scene(labels.carton_label(f"KYC1:{code}", name, dest, 1200, 800))


def marker(i, w=420):
    return scene(labels.aruco_image(i, side_px=600, quiet_px=120), w=w)


def send(client, img, name="photo.jpg", status=200):
    data = img if isinstance(img, bytes) else cv2.imencode(".png" if name.endswith("png") else ".jpg", img)[1].tobytes()
    r = client.post("/api/check/read", files={"file": (name, data)})
    assert r.status_code == status, r.text
    return r.json()


def check(client, rd, code=None, **kw):
    r = client.post("/api/check/result", json={"read_id": rd.get("read_id", ""), "item": code or rd["items"][0]["id"], **kw})
    assert r.status_code == 200
    return r.json()


def test_qr_photo_with_marker_photo_wrong_shelf(client):
    rd, pl = send(client, box("HV5122")), send(client, marker(29))
    assert [x["id"] for x in rd["items"]] == ["HV5122"] and rd["items"][0]["read_from"] == "qr"
    assert pl["items"] == [] and pl["places"][0]["id"] == "L0-G4" and pl["places"][0]["by"] == "aruco"
    e = check(client, rd, place="L0-G4", marker_id=pl["places"][0]["marker_id"])
    d = e["data"]
    assert set(e) == {"status", "answer", "data", "confidence", "confidence_factors", "needs_human", "human_action",
                      "sources", "model_info", "generated_at"}
    assert (d["decision"], d["reason"], d["place_from"], e["confidence"]) == ("not_accepted", "wrong_shelf", "aruco", 0.95)
    assert d["challans"]["main"]["no"] == "DC-7752" and d["challans"]["main"]["line"] == 28
    assert d["challans"]["box"]["no"] == "DC-7752 / 28" and d["file_name"] == "photo.jpg"
    assert client.get(d["challans"]["main"]["image"]).status_code == client.get(d["challans"]["box"]["image"]).status_code == 200
    assert "Shelf G2" in e["human_action"]


def test_bare_code_pictures_work(client):
    """Only the QR image, or only the marker image, saved as a file with no margin."""
    q = cv2.cvtColor(np.array(labels.qr_image("KYC1:HH5121", border=0)), cv2.COLOR_GRAY2BGR) if np.array(labels.qr_image("KYC1:HH5121")).ndim == 2 \
        else np.array(labels.qr_image("KYC1:HH5121", border=0))
    rd = send(client, q, "qr.png")
    assert [x["id"] for x in rd["items"]] == ["HH5121"]
    m = cv2.cvtColor(cv2.aruco.generateImageMarker(cv2.aruco.getPredefinedDictionary(cv2.aruco.DICT_4X4_50), 27, 300), cv2.COLOR_GRAY2BGR)
    pl = send(client, m, "marker.png")
    assert [p["id"] for p in pl["places"]] == ["L0-G2"]
    e = check(client, rd, place="L0-G2", marker_id=pl["places"][0]["marker_id"])
    assert (e["status"], e["data"]["decision"], e["confidence"]) == ("ok", "accepted", 0.95)


def test_place_picked_by_hand_and_no_place(client):
    rd = send(client, box("HH5121"))
    e = check(client, rd, place="L0-G2")
    assert (e["data"]["decision"], e["confidence"], e["data"]["place_from"]) == ("accepted", 0.8, "manual")
    e = check(client, rd)
    assert (e["data"]["decision"], e["data"]["reason"]) == ("needs_checking", "place_needed") and e["confidence"] < 0.6


def test_a_marker_of_another_shelf_does_not_count(client):
    rd, other = send(client, box("HH5121")), send(client, marker(29))
    e = check(client, rd, place="L0-G2", marker_id=other["places"][0]["marker_id"])
    assert e["data"]["place_from"] == "manual" and e["confidence"] == 0.8


def test_marker_in_the_photo_disagrees_with_the_pick(client):
    img = box("HV5122")
    img[40:240, 40:240] = cv2.resize(cv2.cvtColor(np.array(labels.aruco_image(29, side_px=600, quiet_px=120)), cv2.COLOR_GRAY2BGR)
                                     if np.array(labels.aruco_image(29)).ndim == 2 else np.array(labels.aruco_image(29, side_px=600, quiet_px=120)), (200, 200))
    rd = send(client, img)
    assert rd["places"][0]["id"] == "L0-G4" and rd["items"][0]["id"] == "HV5122"
    assert check(client, rd, place="L0-G2")["data"]["reason"] == "place_conflict"
    assert check(client, rd, place="L0-G2", place_confirmed=True)["data"]["decision"] == "accepted"
    assert check(client, rd, place="L0-G4")["data"]["place_from"] == "aruco"


def test_printed_id_without_a_qr(client, monkeypatch):
    ocr(monkeypatch, "HV5I22", "Safety vest", "L0-G2")  # an I read for a 1
    rd = send(client, scene(np.full((200, 300, 3), 255, np.uint8)))
    it = rd["items"][0]
    assert (it["id"], it["read_from"]) == ("HV5122", "label_text") and 0.6 < it["read_confidence"] < 0.95
    e = check(client, rd, place="L0-G4")
    assert e["data"]["decision"] == "not_accepted" and "label_text" in e["confidence_factors"] and "test" in e["model_info"]["models"]
    ocr(monkeypatch, "HV5122", conf=0.5)
    rd = send(client, scene(np.full((200, 300, 3), 255, np.uint8)))
    assert check(client, rd, place="L0-G4")["data"]["reason"] == "unclear_reading"


def test_name_only_lists_the_boxes_that_share_it(client, monkeypatch):
    ocr(monkeypatch, "SAFETY VESTS", "10 pcs")
    rd = send(client, scene(np.full((200, 300, 3), 255, np.uint8)))
    assert rd["items"] == [] and {"HV5121", "HV5122"} <= {c["id"] for c in rd["candidates"]}
    e = check(client, rd, "HV5122", place="L0-G2")
    assert e["data"]["read_from"] == "name" and e["confidence"] < 0.8


def test_nameplates(client, monkeypatch):
    ocr(monkeypatch, "TRANE", "MODEL:CVHF-0500", "SERIAL: CH2-SN-77801")
    rd = send(client, scene(np.full((200, 300, 3), 255, np.uint8)))
    assert (rd["items"][0]["id"], rd["items"][0]["kind"]) == ("CH-2", "equipment")
    good = check(client, rd, place="L4-PR-01")
    assert good["data"]["decision"] == "accepted" and good["data"]["challans"] is None
    assert check(client, rd, place="L3-PR-01")["data"]["reason"] == "wrong_room"
    assert check(client, rd, place="L0-G2")["data"]["reason"] == "wrong_place"
    assert check(client, rd)["data"]["reason"] == "place_needed"
    ocr(monkeypatch, "MODEL: CVHF-0500", "SERIAL: CH2-SN-77810")
    rd = send(client, scene(np.full((200, 300, 3), 255, np.uint8)))
    bad = check(client, rd, place="L4-PR-01")
    assert (bad["data"]["decision"], bad["data"]["reason"]) == ("not_accepted", "serial_mismatch")
    # only checked: the register still waits for this unit
    assert next(x for x in client.get("/api/equipment").json()["equipment"] if x["tag"] == "CH-2")["status"] == "expected"


def test_chiller_accessory_box_is_not_the_chiller(client, monkeypatch):
    ocr(monkeypatch, "CH-2 accessory kit")
    rd = send(client, scene(np.full((200, 300, 3), 255, np.uint8)))
    assert rd["items"] == [] and rd["candidates"] and all("accessory" in c["title"] for c in rd["candidates"])


def test_unknown_box_room_and_typed_code(client):
    e = check(client, send(client, box("ZZ9999", "Goods", "?")), place="L0-G2")
    assert (e["data"]["decision"], e["data"]["reason"]) == ("not_accepted", "unknown_box")
    e = check(client, send(client, box("HH5121")), place="L3-PR-01", save=True)
    assert e["data"]["reason"] == "wrong_place" and e["data"]["saved"] is False
    e = check(client, {}, "hh5121", place="L0-G2")
    assert e["data"]["decision"] == "accepted" and e["data"]["read_from"] == "typed"


def test_checking_changes_nothing_and_save_records(client):
    before = item("HV5122")
    rd = send(client, box("HV5122"))
    check(client, rd, place="L0-G2")
    assert item("HV5122")["place"] == before["place"] == "L0-G4"
    e = check(client, rd, place="L0-G2", save=True)
    assert e["data"]["saved"] and item("HV5122")["place"] == "L0-G2" and item("HV5122")["status_word"] == "Stored"


def test_an_old_photo_never_replaces_a_newer_place(client):
    rd = send(client, box("HV5122"))
    old = clock.iso(clock.now() - timedelta(days=30))
    e = check(client, rd, place="L0-G2", save=True, taken_at=old)
    assert e["data"]["saved"] is False and "newer place" in e["data"]["not_saved"] and item("HV5122")["place"] == "L0-G4"
    assert check(client, rd, place="L0-G2", taken_at=clock.iso(clock.now() + timedelta(days=1)))["data"]["reason"] == "bad_time"
    when = clock.now() - timedelta(minutes=1)
    assert check(client, rd, place="L0-G2", save=True, taken_at=when.isoformat())["data"]["saved"]


def test_photo_date_comes_from_the_file(client):
    from PIL import Image

    im = Image.fromarray(cv2.cvtColor(box("HH5121"), cv2.COLOR_BGR2RGB))
    ex = Image.Exif()
    ex[306] = "2026:12:01 09:30:00"
    b = BytesIO()
    im.save(b, "JPEG", exif=ex)
    rd = send(client, b.getvalue())
    assert rd["taken_at_from"] == "file" and rd["taken_at"].startswith("2026-12-01T09:30")


def test_video_with_two_boxes_and_a_marker(client, tmp_path):
    p = tmp_path / "v.mp4"
    out = cv2.VideoWriter(str(p), cv2.VideoWriter_fourcc(*"mp4v"), 10, (1280, 720))
    for im, n in ((np.full((720, 1280, 3), 120, np.uint8), 10), (marker(27), 10), (box("HH5121"), 10), (box("HV5122"), 10)):
        for _ in range(n):
            out.write(im)
    out.release()
    rd = send(client, p.read_bytes(), "v.mp4")
    assert rd["kind"] == "video" and [x["id"] for x in rd["items"]] == ["HH5121", "HV5122"]
    assert [x["id"] for x in rd["places"]] == ["L0-G2"]
    assert 1.8 <= rd["items"][0]["offset_s"] <= 2.6 and rd["items"][0]["picture"].startswith("data:image/jpeg")
    assert check(client, rd, "HV5122", place="L0-G2")["data"]["seen_at_s"] >= 2.8


def test_files_that_cannot_be_used(client, monkeypatch):
    ocr(monkeypatch)
    assert "JPG or PNG" in send(client, b"not a picture", "x.jpg", 422)["detail"]
    assert "MP4" in send(client, b"not a video", "x.mp4", 422)["detail"]
    assert "empty" in send(client, b"", "x.jpg", 422)["detail"]
    rd = send(client, np.full((400, 600, 3), 200, np.uint8))
    assert rd["items"] == rd["candidates"] == rd["places"] == []
    assert photocheck.places()[0]["id"] == "L0-G1" and len(photocheck.places()) == 32


def test_sample_nameplates_with_the_real_reader(client):
    pytest.importorskip("rapidocr_onnxruntime")
    for name, reason in (("nameplate_ok.jpg", "correct"), ("nameplate_wrong.jpg", "serial_mismatch")):
        rd = send(client, (ROOT / "data/samples" / name).read_bytes(), name)
        assert check(client, rd, "CH-2", place="L4-PR-01")["data"]["reason"] == reason


def test_equipment_tab_takes_a_qr_or_a_name_too(client, monkeypatch):
    def up(img, key="KYE1:CH2EQP"):
        r = client.post("/api/equipment/verify", data={"key": key}, files={"photo": ("p.jpg", cv2.imencode(".jpg", img)[1].tobytes())})
        return r.json()

    monkeypatch.setattr(nameplate, "read", lambda img: {"serial": "", "model": "", "confidence": 0.0, "model_used": "test"})
    ocr(monkeypatch)
    e = up(scene(labels.carton_label("KYE1:SWGRA1", "SWGR-A", "L1-ELEC-01", 1200, 800)))  # the QR wins over the list
    assert e["data"]["equipment"] == "EQ-SWGRA" and "QR code" in e["answer"] and e["needs_human"]
    ocr(monkeypatch, "Centrifugal chiller CH-2")
    e = up(scene(np.full((200, 300, 3), 255, np.uint8)), key="KYE1:SWGRA1")
    assert e["data"]["equipment"] == "EQ-CH2" and "name" in e["answer"]
    assert all(x["status"] == "expected" for x in client.get("/api/equipment").json()["equipment"])


def test_the_old_place_is_questioned_when_a_new_photo_shows_another(client):
    img = np.hstack([box("HV5122"), marker(29)])
    rd = send(client, img)
    e = check(client, rd, place="L0-G2", marker_id=27)  # place still set from the shelf before
    assert e["data"]["reason"] == "place_conflict" and e["data"]["marker_place"] == "L0-G4"
