"""QR-only cameras (hoist / floor entrance): a box is followed between QR reads, but only while its label is there,
and a box seen on a floor the 2D plan does not draw still gets a place in the 3D view."""
from __future__ import annotations

import numpy as np
import pytest

from app.settings import ROOT, cameras_cfg
from app.vision.pipeline import CameraPipeline

CODE = "KYC1:DR5131"  # cordless drill, belongs on the ground floor (L0-G3)


def _scene(qr_at: tuple[int, int] | None, label: np.ndarray | None, blank_at: tuple[int, int] | None = None):
    """A textured background with a carton; the QR label on it (qr_at), or the carton turned so no label shows."""
    rng = np.random.default_rng(7)
    f = (rng.integers(60, 120, (576, 1024, 3))).astype(np.uint8)
    if qr_at:
        x, y = qr_at
        f[y - 20:y + label.shape[0] + 20, x - 20:x + label.shape[1] + 20] = (60, 120, 180)  # cardboard
        f[y:y + label.shape[0], x:x + label.shape[1]] = label
    if blank_at:
        x, y = blank_at
        f[y - 20:y + 140, x - 20:x + 140] = (60, 120, 180)  # same carton, label facing away
    return f


@pytest.fixture()
def label():
    qrcode = pytest.importorskip("qrcode")
    return np.array(qrcode.make(CODE, box_size=4, border=2).convert("RGB").resize((120, 120)))[:, :, ::-1].copy()


def _hoist1():
    return next(c for c in cameras_cfg() if c["id"] == "CAM-HOIST-1")


def test_box_is_followed_across_the_line_then_dropped_when_label_turns_away(site, label, monkeypatch):
    from app.vision import qr

    cam = _hoist1()
    p = CameraPipeline({**cam, "_w": 1024, "_h": 576})
    p.process(_scene((420, 300), label), 0.0)  # read, left of the line (x = 0.65 * 1024 = 666)
    assert p.code_tracks[CODE].tracker is not None

    real = qr.decode
    full_frame_blind = lambda img, rx=None: [] if img.shape[:2] == (576, 1024) else real(img, rx)  # noqa: E731
    monkeypatch.setattr(qr, "decode", full_frame_blind)  # the full-frame scan misses it, as it mostly does live
    ev = []
    for i, x in enumerate(range(480, 780, 60)):
        _, out = p.process(_scene((x, 300), label), 0.2 * (i + 1))
        ev += out
    ct = p.code_tracks[CODE]
    assert ct.tracker is not None and ct.direction == "in" and ct.last[1] > 666  # followed to the far side
    sight = [e for e in ev if e["kind"] == "sighting"]
    assert [e["direction"] for e in sight] == ["in"] and sight[0]["envelope"]["data"]["rule"] == "wrong_floor"

    p.process(_scene(None, None, blank_at=(800, 300)), 1.4)  # label faces away: no QR at the tracked spot
    assert p.code_tracks[CODE].tracker is None  # stops, instead of drawing a box on whatever is there


def test_tracker_gives_up_after_hold(site, label, monkeypatch):
    from app.vision import qr

    p = CameraPipeline({**_hoist1(), "_w": 1024, "_h": 576})
    p.process(_scene((300, 300), label), 0.0)
    monkeypatch.setattr(qr, "decode", lambda img, rx=None: [])  # never read again, but the shape stays
    p.process(_scene((300, 300), label), 1.0)
    assert p.code_tracks[CODE].tracker is not None
    p.process(_scene((300, 300), label), 10.0)  # past cartons.track_hold_s
    assert p.code_tracks[CODE].tracker is None


def test_box_seen_off_the_2d_plan_has_a_3d_place(site):
    from app.rules.cartons import CartonObservation, handle
    from app.services import bim

    e = handle(CartonObservation(code=CODE, camera_id="CAM-HOIST-1", direction="in", read_count=3))
    assert e.data["rule"] == "wrong_floor"
    it = next(i for i in bim.items() if i["id"] == "DR5131")
    a = bim.model()["anchors"]["HOIST-L1"]
    assert it["place"] == "HOIST-L1" and it["place_name"] == a["label"] and it["on_map"] is False
    assert it["pos"] and int(it["pos"]["y"] // bim.FLOOR_H) == 1 and it["status_word"] == "Wrong floor"
    assert bim.route3d("DR5131")["to"] == "HOIST-L1"


CLIP = ROOT / "videos" / "08_tapo_hoist_live.mp4"


@pytest.mark.skipif(not CLIP.exists(), reason="demo clip not in this checkout")
def test_tapo_clip_end_to_end(site):
    import cv2

    from tests.conftest import alerts_of

    cam = _hoist1()
    cap = cv2.VideoCapture(str(CLIP))
    fps, w, h = cap.get(cv2.CAP_PROP_FPS), int(cap.get(3)), int(cap.get(4))
    p = CameraPipeline({**cam, "_w": w, "_h": h})
    i, nxt, ev = 0, 0.0, []
    while True:
        ok, f = cap.read()
        if not ok:
            break
        t, i = i / fps, i + 1
        if t + 1e-9 >= nxt:
            nxt += 1 / 3.3  # the rate the live server keeps up with on this clip
            ev += p.process(f, t)[1]
    assert [e["direction"] for e in ev if e["kind"] == "sighting"] == ["in"]
    a = alerts_of("wrong_floor")
    assert len(a) == 1 and "DR5131" in a[0].message
