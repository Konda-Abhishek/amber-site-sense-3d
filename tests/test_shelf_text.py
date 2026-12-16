"""A shelf known from its printed name: the backup when no ArUco marker is in view."""
from __future__ import annotations

import json

import cv2
import numpy as np
import pytest
from fastapi.testclient import TestClient

from app import labels
from app.main import app
from app.rules import cartons as C
from app.services import bim
from app.settings import ROOT
from app.vision import anpr, nameplate, shelftext
from app.vision.pipeline import CameraPipeline
from tests.conftest import alerts_of

KNOWN = {s["code"] for s in json.loads((ROOT / "data/seed.json").read_text(encoding="utf-8"))["shelves"]}


@pytest.mark.parametrize("text,level,want", [
    ("L2-B3", None, "L2-B3"), ("L2 B3", None, "L2-B3"), ("Level 2, Shelf B3", None, "L2-B3"), ("SHELF L2-B2 (correct)", None, "L2-B2"),
    ("LO-G4", None, "L0-G4"), ("Ground floor, Shelf G2", None, "L0-G2"), ("Shelf B3", 2, "L2-B3"), ("B3", 2, "L2-B3"),
    ("B3", None, None), ("B3", 4, None), ("L2-B99", None, None), ("KYC1:BV2402", 2, None), ("AB3", 2, None), ("MODEL L2-B31", None, None),
    ("2in ball valve", 2, None)])
def test_parse(text, level, want):
    assert shelftext.parse(text, KNOWN, level) == want


# The box on camera (DM0401) belongs on L2-B2, so the tests can put it on the right and the wrong shelf.
def frame(x=700, marker=None):
    f = np.full((720, 1280, 3), 125, np.uint8)
    f[200:450, x:x + 370] = (85, 130, 180)
    f[235:415, x + 50:x + 320] = cv2.resize(labels.carton_label("KYC1:DM0401", "AHU-3 damper kit", "L2-B2", 1200, 800), (270, 180), interpolation=cv2.INTER_AREA)
    if marker:
        f[500:620, x + 125:x + 245] = cv2.resize(labels.aruco_image(marker), (120, 120), interpolation=cv2.INTER_AREA)
    return f


def at(x, y, text, conf=0.95, w=120, h=30):
    """A text line centred at frame position (x, y), as the reader reports it inside the crop it was given."""
    return x, y, text, conf, w, h


@pytest.fixture()
def reader(monkeypatch):
    """Replace the OCR with known text at known places in the frame."""
    signs: list = []

    def fake(crop):
        x0, y0, k = reader_state["x0"], reader_state["y0"], reader_state["k"]
        out = []
        for x, y, t, c, w, h in signs:
            cx, cy = (x - x0) * k, (y - y0) * k
            if 0 <= cx <= crop.shape[1] and 0 <= cy <= crop.shape[0]:
                out.append(([[cx - w / 2, cy - h / 2], [cx + w / 2, cy - h / 2], [cx + w / 2, cy + h / 2], [cx - w / 2, cy + h / 2]], t, c))
        return out

    reader_state = {"x0": 0, "y0": 0, "k": 1.0}
    real = shelftext.below

    def below(f, box, blocked, known, level=None, spare=0.0):
        x1, y1, x2, y2 = box
        bw, bh = x2 - x1, y2 - y1
        cx1, cx2 = int(max(0, x1 - (0.3 + 2 * spare) * bw)), int(min(f.shape[1], x2 + (0.3 + 2 * spare) * bw))
        reader_state.update(x0=cx1, y0=int(max(0, y2 - 0.05 * bh)), k=float(np.clip(900 / (cx2 - cx1), 1, 3)))
        return real(f, box, blocked, known, level, spare)

    monkeypatch.setattr(nameplate, "read_lines", fake)
    monkeypatch.setattr(shelftext, "below", below)
    return signs


def play(secs, fn=lambda t: frame()):
    p = CameraPipeline({"id": "SHARED-t", "name": "p", "kind": "aisle", "level": 2, "_w": 1280, "_h": 720})
    ev = []
    for k in range(int(secs * 5)):
        ev += p.process(fn(k / 5), k / 5)[1]
    return [e for e in ev if e["kind"] == "sighting"]


def test_wrong_then_right_shelf_from_text(site, reader):
    reader += [at(885, 520, "L2-B3"), at(285, 520, "L2-B2")]
    ev = play(16, lambda t: frame(700 if t < 8 else 100))
    rules = [e["envelope"]["data"]["rule"] for e in ev]
    assert "wrong_shelf" in rules and rules[-1] == "put_away_confirmed"
    e = next(e["envelope"] for e in ev if e["envelope"]["data"]["rule"] == "wrong_shelf")
    assert 0.75 < e["confidence"] <= 0.85 and e["data"]["shelf_by"] == "text" and e["confidence_factors"]["shelf_text"] == 0.85
    assert not alerts_of("wrong_shelf") or alerts_of("wrong_shelf")[0].status == "resolved"


def test_the_destination_on_the_box_label_is_never_the_shelf(site, reader):
    reader += [at(930, 400, "L2-B2"), at(960, 452, "L2-B2")]  # on the label, and just past the box edge
    assert all(e["shelf"] is None for e in play(6))


def test_marker_wins_and_unclear_text_is_ignored(site, reader):
    reader += [at(885, 660, "L2-B2")]
    assert {e["shelf"] for e in play(5, lambda t: frame(marker=3))} == {"L2-B3"}
    reader[:] = [at(885, 520, "L2-B3", conf=0.5)]
    assert all(e["shelf"] is None for e in play(5))
    reader[:] = [at(775, 520, "L2-B2"), at(905, 520, "L2-B3")]  # two names equally near
    assert all(e["shelf"] is None for e in play(5))


def test_only_a_name_directly_below_counts(site, reader):
    reader += [at(640, 520, "L2-B2"), at(1130, 520, "L2-B3")]  # beside the box on both sides (box is 700-1070)
    assert all(e["shelf"] is None for e in play(5))
    reader[:] = [at(850, 520, "L2", w=60, h=40), at(905, 520, "B3", w=40, h=40)]  # below, read in two pieces
    assert play(5)[-1]["shelf"] == "L2-B3"


def test_one_odd_reading_is_not_enough(site, reader, monkeypatch):
    names = iter(["L2-B3", "L2-B1", "L2-B3", "L2-B1", "L2-B3", "L2-B1", "L2-B3", "L2-B1"])
    monkeypatch.setattr(shelftext, "below", lambda *a, **k: next(names, None))
    assert all(e["shelf"] is None for e in play(5))


def test_camera_puts_the_box_on_its_shelf_in_3d(site):
    """A shelf only the 3D model has (L2-B5), seen by a camera: the box is on that shelf, not at the camera."""
    C.handle(C.CartonObservation(code="KYC1:BV2402", camera_id="CAM-AISLE-2", shelf_id="L2-B5", resting=True, read_count=2))
    x = next(i for i in bim.items() if i["id"] == "BV2402")
    assert (x["place"], x["status_word"]) == ("L2-B5", "Wrong shelf")


def test_plate_text_from_either_rapidocr_version(monkeypatch):
    for answer in ([["KY01AB1234", 0.9]], [[[[0, 0], [1, 0], [1, 1], [0, 1]], "KY01AB1234", "0.9"]]):
        monkeypatch.setattr(anpr, "_rapid", lambda crop, _a=answer, **k: (_a, None))
        assert anpr._rapid_text(np.zeros((50, 200, 3), np.uint8)) == ("KY01AB1234", 0.9)


def test_photo_of_the_shelf_name(site, monkeypatch):
    client = TestClient(app)

    def up(*lines):
        monkeypatch.setattr(nameplate, "read_text", lambda img: ([(t, 0.9) for t in lines], "test"))
        return client.post("/api/check/read", files={"file": ("s.jpg", cv2.imencode(".jpg", np.full((300, 500, 3), 250, np.uint8))[1].tobytes())}).json()

    d = up("SHELF", "L2-B3")
    assert [(p["id"], p["by"]) for p in d["places"]] == [("L2-B3", "shelf_text")]
    e = client.post("/api/place/check", json={"code": "BV2402", "shelf": "L2-B3", "text": True}).json()
    assert (e["data"]["result"], e["confidence"], e["data"]["found_by"]) == ("wrong_shelf", 0.8, "shelf_text")
    e = client.post("/api/check/result", json={"item": "BV2402", "place": "L2-B3", "text": True}).json()
    assert e["data"]["place_from"] == "shelf_text" and e["data"]["decision"] == "not_accepted"
    assert [p["id"] for p in up("L2", "B3")["places"]] == ["L2-B3"]  # a big sign read in two pieces
    assert up("BV2402", "2in ball valve", "L2-B2")["places"] == []  # a box label: L2-B2 is where it is going
    assert up("2in ball valve", "L2-B2")["places"] == []
