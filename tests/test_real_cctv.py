"""The cameras run real vision: no scripts, shelves decided by the QR's place, confidence from what was seen."""
from __future__ import annotations

import cv2
import numpy as np
import pytest

from app import labels
from app.settings import ROOT, cameras_cfg
from app.vision import confidence, markers, qr
from app.vision.pipeline import CameraPipeline
from tests.conftest import alerts_of


def run(cam_id, seconds=None, fps=5, source=None):
    """One camera's own clip through the real pipeline, at the speed the app processes it."""
    cam = next(c for c in cameras_cfg() if c["id"] == cam_id)
    cap = cv2.VideoCapture(str(ROOT / (source or cam["source"])))
    src = cap.get(cv2.CAP_PROP_FPS) or 24
    p = CameraPipeline({**cam, "_w": int(cap.get(3)), "_h": int(cap.get(4))}, detector_kind="classic")
    ev, i, t = [], 0, 0.0
    while True:
        ok, f = cap.read()
        t = i / src
        if not ok or (seconds and t > seconds):
            break
        if i % max(1, round(src / fps)) == 0:
            ev += p.process(f, t)[1]
        i += 1
    return ev + p.flush(t)


def test_no_camera_is_scripted():
    cams = cameras_cfg()
    assert len(cams) == 8 and not [c["id"] for c in cams if "script" in c]
    assert not list((ROOT / "videos").rglob("*.script.json")) and not (ROOT / "app" / "vision" / "scripted.py").exists()
    assert all((ROOT / c["source"]).exists() for c in cams)


def test_store_clip_for_real(site):
    ev = [e for e in run("CAM-AISLE-2") if e["kind"] == "sighting"]
    assert {e["code"] for e in ev} == {"KYC1:DM0401"} and not ev[0]["resting"]  # in the man's hands first
    a = alerts_of("wrong_shelf")
    assert len(a) == 1 and "L2-B3" in a[0].message and not alerts_of("unidentified_object")


def test_forklift_clip_for_real(site):
    ev = run("CAM-AISLE-2", source="videos/06_forklift_aisle_real.mp4")
    stored = {e["code"][5:]: e["shelf"] for e in ev if e["kind"] == "sighting" and e["envelope"]["data"]["rule"] == "put_away_confirmed"}
    assert stored == {"YS0601": "L2-B3", "BF1201": "L2-B3", "BV2402": "L2-B4", "DM0402": "L2-B3"}
    a = alerts_of("wrong_shelf")
    assert len(a) == 1 and "DM0401" in a[0].message and "L2-B3" in a[0].message
    assert not alerts_of("unidentified_object")  # shelf boards and beams are not boxes
    seen = {e["envelope"]["confidence"] for e in ev if e["kind"] == "sighting"}
    assert len(seen) > 5 and max(seen) < 1.0  # worked out, not a fixed number
    assert not any("scripted" in str(e) for e in ev)


def test_hoist_clip_for_real(site):
    ev = run("CAM-HOIST-3")
    a = alerts_of("wrong_floor")
    assert len(a) == 1 and "BV2401" in a[0].message
    assert {e["code"] for e in ev if e["kind"] == "sighting"} == {"KYC1:BV2401", "KYC1:CH0201"}


def _receiver(codes):
    """The receiver filming one box after another, one second each."""
    p = CameraPipeline({"id": "CAM-POV", "name": "p", "kind": "pov", "level": 0, "source": "videos/01_gate_pov.mp4"})
    for k in range(5 * len(codes)):
        f = np.full((720, 1280, 3), 125, np.uint8)
        f[200:420, 500:720] = cv2.resize(labels.qr_image(f"KYC1:{codes[k // 5]}"), (220, 220), interpolation=cv2.INTER_AREA)
        p.process(f, k / 5)
    return p


def test_receiver_clip_saves_its_count(site):
    from app.services import deliveries

    cam = next(c for c in cameras_cfg() if c["id"] == "CAM-POV")
    for _ in range(2):  # playing it again gives the same count, not a second problem
        cap = cv2.VideoCapture(str(ROOT / cam["source"]))
        src, p, i = cap.get(cv2.CAP_PROP_FPS) or 24, CameraPipeline({**cam}), 0
        while True:
            ok, f = cap.read()
            if not ok:
                break
            if i % max(1, round(src / 5)) == 0:
                p.process(f, i / src)
            i += 1
        assert len(p.finish_count()) == 1 and not p.finish_count()
    d = deliveries.status("DEL-2211").data
    assert len(d["seen"]) == 5 and d["missing"] == ["DM0402"] and len(d["issues"]) == 1
    a = alerts_of("short_delivery")
    assert len(a) == 1 and "counted 5" in a[0].message
    assert a[0].envelope["confidence"] not in (0.95, 1.0) and a[0].envelope["confidence_factors"]["code_reads"] > 1


def test_receiver_count_picks_the_right_delivery_or_none(site):
    e = _receiver(["BV2401", "BV2402", "BF1201", "CH0201"]).finish_count()[0]
    assert e["delivery"] == "DEL-2211" and e["envelope"]["data"]["not_on_delivery"] == ["CH0201"]
    n = len(alerts_of("short_delivery"))
    assert _receiver(["BV2401", "CH0201"]).finish_count() == []  # one box each: not clear whose delivery this is
    assert _receiver([]).finish_count() == [] and len(alerts_of("short_delivery")) == n


def test_a_paused_recording_is_not_counted(site, monkeypatch):
    from app.vision import worker

    done = []
    monkeypatch.setattr(worker.CameraPipeline, "finish_count", lambda self: done.append(1))
    cam = next(c for c in cameras_cfg() if c["id"] == "CAM-POV")
    w = worker.CameraWorker(dict(cam), autoplay=False)
    w.play_ev.set()
    w.stop_ev.set()  # stopped before the end
    w._run_once(str(ROOT / cam["source"]), False)
    assert done == []


def test_room_waits_for_three_readings(site):
    ev = run("CAM-ROOM-L3PR", 3)
    e = next(e for e in ev if e["kind"] == "room_check")
    assert e["t"] > 0.3 and alerts_of("wrong_room") and e["envelope"]["confidence"] not in (0.97, 1.0)
    assert e["envelope"]["confidence_factors"]["code_reads"] >= 3


@pytest.mark.parametrize("surface", [(32, 118, 226), (60, 110, 160), (85, 130, 180), (235, 235, 235)])
def test_shelf_colour_does_not_matter(site, surface):
    """Orange beam, wooden table, cardboard-coloured or white surface: the shelf comes from the QR's place."""
    f = np.full((720, 1280, 3), 125, np.uint8)
    f[440:520] = surface
    for m, x in ((2, 260), (3, 860)):
        f[530:650, x:x + 120] = cv2.resize(labels.aruco_image(m), (120, 120), interpolation=cv2.INTER_AREA)
    f[200:450, 120:490] = (85, 130, 180)
    f[235:415, 170:440] = cv2.resize(labels.carton_label("KYC1:BV2401", "2in ball valve", "L2-B2", 1200, 800), (270, 180), interpolation=cv2.INTER_AREA)
    p = CameraPipeline({"id": "SHARED-x", "name": "p", "kind": "aisle", "level": 2, "_w": 1280, "_h": 720}, detector_kind="classic")
    ev = []
    for k in range(25):
        ev += p.process(f, k / 5)[1]
    got = [e for e in ev if e["kind"] == "sighting"]
    assert {e["shelf"] for e in got} == {"L2-B2"} and got[-1]["envelope"]["data"]["rule"] == "put_away_confirmed"
    assert not alerts_of("wrong_shelf") and not alerts_of("unidentified_object")
    # a forklift hides the marker: the box has not moved, so it is still on that shelf
    g = f.copy()
    g[525:660] = 40
    for k in range(25, 90):
        ev += p.process(g, k / 5)[1]
    assert all(e["shelf"] == "L2-B2" for e in ev if e["kind"] == "sighting")


def test_nearest_marker_below_the_code():
    m = lambda i, x, y: markers.Marker(i, np.float32([[x - 30, y - 30], [x + 30, y - 30], [x + 30, y + 30], [x - 30, y + 30]]))  # noqa: E731
    code = (500, 300, 580, 380)
    assert markers.shelf_for_code(code, [m(1, 540, 470), m(2, 800, 470)]).id == 1
    assert markers.shelf_for_code(code, [m(1, 540, 250)]) is None            # above
    assert markers.shelf_for_code(code, [m(1, 540, 900)]) is None            # another shelf far below
    assert markers.shelf_for_code(code, [m(2, 540, 620), m(1, 545, 470)]).id == 1


def test_confidence_comes_from_the_readings():
    q = lambda n, miss=0, c=1.0, **k: confidence.box([(0, c)] * n + [(0, 0.0)] * miss, [(0, 1.0)] * n, True, True, **k)[0]  # noqa: E731
    assert q(1) < q(2) < q(3) < q(8) <= 0.99
    assert q(8, miss=8) < q(8) and q(8, c=0.3) < q(8) and q(0) == 0.0
    big = labels.qr_image("KYC1:BV2402")
    small = cv2.GaussianBlur(cv2.resize(big, (70, 70), interpolation=cv2.INTER_AREA), (0, 0), 1.5)
    box = lambda im: np.float32([[0, 0], [im.shape[1], 0], [im.shape[1], im.shape[0]], [0, im.shape[0]]])  # noqa: E731
    assert confidence.clarity(small, box(small)) < confidence.clarity(big, box(big)) == 1.0


def test_small_codes_in_an_hd_picture():
    f = np.full((1080, 1920, 3), 140, np.uint8)
    for i, c in enumerate(("BV2401", "CH0201", "DM0401")):
        f[300 + i * 200:396 + i * 200, 300 + i * 520:396 + i * 520] = cv2.resize(labels.qr_image(f"KYC1:{c}"), (96, 96), interpolation=cv2.INTER_AREA)
    got = qr.decode_wide(f, qr.CARTON_RE)
    assert sorted(r.text[5:] for r in got) == ["BV2401", "CH0201", "DM0401"]
    r = next(r for r in got if r.text.endswith("CH0201"))
    assert abs(r.bbox[0] - 820) < 15 and abs(r.bbox[1] - 500) < 15  # in whole-picture coordinates
