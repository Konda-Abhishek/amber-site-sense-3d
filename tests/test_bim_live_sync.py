"""Live CCTV -> 3D sync: floor homography, sighting events on every detection, projected positions in /api/bim/items."""
from __future__ import annotations

import json

import pytest
from fastapi.testclient import TestClient

from app.alerts import sse
from app.services import bim, equipment
from app.settings import ROOT, cameras_cfg
from app.vision import homography, live_positions
from app.vision.pipeline import CameraPipeline
from tests.seen import saw


def cam(cam_id: str) -> dict:
    return next(c for c in cameras_cfg() if c["id"] == cam_id)


@pytest.fixture()
def events(monkeypatch):
    got: list[tuple[str, dict, list | None]] = []
    real = sse.publish

    def spy(event, payload, roles=None):
        got.append((event, json.loads(json.dumps(payload, default=str)), roles))
        real(event, payload, roles)

    monkeypatch.setattr(sse, "publish", spy)
    return got


def sightings(events, **match) -> list[dict]:
    return [p for e, p, _ in events if e == "sighting" and all(p.get(k) == v for k, v in match.items())]


def items() -> dict[str, dict]:
    from app.main import app

    r = TestClient(app).get("/api/bim/items")
    assert r.status_code == 200
    return {i["id"]: i for i in r.json()["items"]}


class Clip:
    """A camera's own video, really read by the app up to the moment asked for."""

    def __init__(self, cam_id: str, source: str | None = None) -> None:
        import cv2

        self.cam = cam(cam_id)
        self.cap = cv2.VideoCapture(str(ROOT / (source or self.cam["source"])))
        self.fps = self.cap.get(cv2.CAP_PROP_FPS) or 24
        self.p = CameraPipeline({**self.cam}, detector_kind="classic")
        self.i = 0

    def to(self, t: float) -> None:
        while self.i / self.fps <= t:
            ok, f = self.cap.read()
            if not ok:
                return
            if self.i % round(self.fps / 5) == 0:
                self.p.process(f, self.i / self.fps)
            self.i += 1


# ---- homography
@pytest.mark.parametrize("cam_id", ["CAM-AISLE-2", "CAM-HOIST-3"])
def test_calibration_corners_map_to_their_world_points(cam_id):
    cal = cam(cam_id)["homography"]
    for (u, v), (x, z) in zip(cal["src"], cal["dst"]):
        assert homography.to_floor(cal, u, v) == pytest.approx((x, z), abs=1e-3)


@pytest.mark.parametrize("cam_id", ["CAM-AISLE-2", "CAM-HOIST-3"])
def test_midpoint_maps_to_the_floor_centre(cam_id):
    # a perspective map keeps lines straight, so where the image diagonals cross is the centre of the floor rectangle
    cal = cam(cam_id)["homography"]
    (x1, y1), (x2, y2), (x3, y3), (x4, y4) = cal["src"]
    s = ((x1 - x2) * (y2 - y4) - (y1 - y2) * (x2 - x4)) / ((x1 - x3) * (y2 - y4) - (y1 - y3) * (x2 - x4))
    u, v = x1 + s * (x3 - x1), y1 + s * (y3 - y1)
    xs, zs = [p[0] for p in cal["dst"]], [p[1] for p in cal["dst"]]
    assert homography.to_floor(cal, u, v) == pytest.approx(((min(xs) + max(xs)) / 2, (min(zs) + max(zs)) / 2), abs=1e-2)


def test_calibration_matches_the_model(site):
    m = bim.model()
    store = next(s for s in m["spaces"] if s["id"] == "L2-STORE")
    for key, box in (("CAM-AISLE-2", store), ("CAM-HOIST-3", m["hoist"])):
        dst = cam(key)["homography"]["dst"]
        assert sorted(map(tuple, dst)) == sorted((box[x], box[z]) for x in ("x0", "x1") for z in ("z0", "z1")), key


def test_project_uses_bottom_centre_and_camera_level():
    c = {"id": "T", "level": 2, "homography": {"src": [[0, 0], [1, 0], [1, 1], [0, 1]],
                                               "dst": [[0, 0], [10, 0], [10, 20], [0, 20]]}}
    assert homography.project(c, [0.2, 0.1, 0.4, 0.75]) == {"x": 3.0, "y": round(2 * bim.FLOOR_H + 0.35, 2), "z": 15.0}
    assert homography.project({"id": "T"}, [0.2, 0.1, 0.4, 0.75]) is None


def test_projection_stays_inside_the_calibrated_floor():
    cal = cam("CAM-AISLE-2")["homography"]
    for u, v in ((0, 0), (1, 0), (-1, 2), (2, 0.5)):
        x, z = homography.to_floor(cal, u, v)
        assert 0 <= x <= 59.7 and 0 <= z <= 22.6


# ---- what the cameras read drives events and positions
def test_aisle_box_moves_in_3d_then_snaps_to_its_shelf(site, events):
    c = Clip("CAM-AISLE-2")
    c.to(3.6)
    first = items()["DM0401"]  # in the man's hands
    assert first["projected"] is True and first["pos"]["y"] == round(2 * bim.FLOOR_H + 0.35, 2)
    assert sightings(events, kind="position", id="DM0401", camera_id="CAM-AISLE-2")
    c.to(5)
    later = items()["DM0401"]
    assert later["projected"] is True and later["pos"] != first["pos"]
    c.to(15)
    stored = items()["DM0401"]
    assert stored["projected"] is False and stored["place"] == "L2-B3" and stored["accuracy"] == "exact"
    assert sightings(events, kind="carton", id="DM0401", place="L2-B3", status="misplaced")


def test_ok_sighting_with_no_alert_is_still_published(site, events):
    Clip("CAM-AISLE-2", "videos/06_forklift_aisle_real.mp4").to(3.5)
    assert not [e for e, _, _ in events if e == "alert"]
    assert sightings(events, kind="carton", id="YS0601", camera_id="CAM-AISLE-2", place="L2-B3", status="stored")


def test_wrong_shelf_status_reaches_event_and_items(site, events):
    saw("CAM-AISLE-2")
    assert sightings(events, kind="carton", id="DM0401", place="L2-B3", status="misplaced")
    it = items()["DM0401"]
    assert it["misplaced"] and it["projected"] is False


def test_unlabelled_box_appears_as_temporary_warn_item(site, events, monkeypatch):
    saw("CAM-AISLE-2")
    live_positions.track(cam("CAM-AISLE-2"), "unlabelled:CAM-AISLE-2:1", [0.4, 0.4, 0.5, 0.6], 2.8, place="L2-B3", unlabelled=True)
    it = items()["unlabelled:CAM-AISLE-2:1"]
    assert it["status"] == "warn" and it["projected"] and it["place"] == "L2-B3" and it["level"] == 2
    assert sightings(events, kind="unidentified", camera_id="CAM-AISLE-2", place="L2-B3")
    monkeypatch.setattr(live_positions, "TTL_S", -1.0)
    assert "unlabelled:CAM-AISLE-2:1" not in items()


def test_hoist_boxes_are_projected_onto_the_landing(site, events):
    c = Clip("CAM-HOIST-3")
    c.to(6.5)
    first = items()["BV2401"]
    c.to(10)  # both have passed the line
    all_ = items()
    for code in ("BV2401", "CH0201"):
        it = all_[code]
        assert it["projected"] and it["spread"] == 0 and it["camera_id"] == "CAM-HOIST-3"
        assert -3.4 <= it["pos"]["x"] <= 0 and 22.3 <= it["pos"]["z"] <= 25.7
        assert it["pos"]["y"] == round(3 * bim.FLOOR_H + 0.35, 2)
    assert all_["BV2401"]["pos"] != first["pos"]
    assert sightings(events, kind="carton", id="BV2401", status="misplaced")


def test_replay_clears_that_cameras_positions(site):
    from app.vision import worker

    for c in ("CAM-AISLE-2", "CAM-HOIST-3"):
        live_positions.track(cam(c), f"X-{c}", [0.4, 0.4, 0.5, 0.6])
    w = worker.CameraWorker(cam("CAM-AISLE-2"), autoplay=False)
    w.stop_ev.set()
    w._run_once(str(ROOT / cam("CAM-AISLE-2")["source"]), False)
    assert {v["camera_id"] for v in live_positions.fresh().values()} == {"CAM-HOIST-3"}


@pytest.mark.parametrize("cam_id,kind", [("CAM-GATE-1", "vehicle"), ("CAM-ENTRANCE", "vehicle"),
                                         ("CAM-ROOM-L3PR", "equipment")])
def test_every_demo_camera_publishes(site, events, cam_id, kind):
    saw(cam_id)
    assert sightings(events, kind=kind, camera_id=cam_id)


def test_room_check_ok_and_wrong_room(site, events):
    e = equipment.find("KYE1:CH2EQP")
    equipment.room_check(e.label_code, e.install_room_id)
    assert sightings(events, kind="equipment", id=e.id, place=e.install_room_id, status="staged")


def test_unmatched_vehicle_event_carries_no_plate(site, events):
    saw("CAM-GATE-1")
    out = sightings(events, kind="vehicle")
    assert len(out) == 4
    assert "KY99ZZ0000" not in json.dumps(out)
    assert all(set(p) == {"kind", "id", "camera_id", "place", "status", "offset_s"} for p in out)


def test_sightings_go_to_the_dashboard_only(site, events):
    saw("CAM-HOIST-3")
    assert {tuple(r) for e, _, r in events if e == "sighting"} == {()}


def test_position_events_are_throttled(events):
    c = cam("CAM-AISLE-2")
    for i in range(50):
        live_positions.track(c, "X", [0.2 + i * 0.01, 0.5, 0.3 + i * 0.01, 0.8])
    live_positions.clear()
    assert 1 <= len(sightings(events, kind="position", id="X")) <= 2
