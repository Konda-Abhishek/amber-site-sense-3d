"""Test input: tell the app's real rules what a camera saw. The cameras' own reading is tested in test_real_cctv.py."""
from __future__ import annotations

from app import clock
from app.rules.cartons import CartonObservation, handle
from app.rules.vehicles import VehicleObservation, handle_observation


def _truck(cam: str, gate: str, plate: str, ocr: float, frames: int, code: str | None, t: float) -> None:
    handle_observation(VehicleObservation(camera_id=cam, gate_id=gate, plate_text=plate, ocr_mean=ocr, frames=frames,
                                          pass_code=code, video_offset_s=t))


def _box(cam: str, code: str, t: float, reads: int = 3, **kw) -> None:  # type: ignore[no-untyped-def]
    handle(CartonObservation(code=f"KYC1:{code}", camera_id=cam, read_count=reads, video_offset_s=t, **kw))


def _unlabelled(cam: str, shelf: str, t: float) -> None:
    import numpy as np

    from app.settings import cameras_cfg
    from app.vision.pipeline import CameraPipeline, TrackState

    p = CameraPipeline(next(c for c in cameras_cfg() if c["id"] == cam), detector_kind="classic")
    p._unidentified(TrackState(1, (100, 100, 200, 200), shelf_id=shelf), np.zeros((720, 1280, 3), np.uint8), t)


def saw(cam: str) -> None:
    """One usual moment for this camera in the sample project."""
    if cam == "CAM-GATE-1":
        _truck(cam, "GATE-1", "KYO1AB1234", 0.83, 10, None, 5.2)              # dirty plate
        _truck(cam, "GATE-1", "KY01AB1234", 0.99, 22, "KYV1:P2211A", 12.4)    # the right truck
        _truck(cam, "GATE-1", "KY02CD5678", 0.99, 22, "KYV1:P2190B", 19.8)    # booked at the other gate
        _truck(cam, "GATE-1", "KY99ZZ0000", 0.95, 8, None, 27.2)              # nobody knows it
    elif cam == "CAM-ENTRANCE":
        _truck(cam, "", "93H07560", 0.99, 15, None, 8.0)
    elif cam == "CAM-HOIST-3":
        _box(cam, "BV2401", 3.2, direction="in")
        _box(cam, "CH0201", 3.6, direction="in")
    elif cam == "CAM-AISLE-2":
        for i, (code, shelf) in enumerate((("YS0601", "L2-B3"), ("BF1201", "L2-B3"), ("BV2402", "L2-B4"), ("DM0402", "L2-B3"))):
            _box(cam, code, 0.5 + 0.3 * i, shelf_id=shelf, resting=True)
        _unlabelled(cam, "L2-B3", 2.8)
        _box(cam, "DM0401", 4.8, shelf_id="L2-B3", resting=True)
    elif cam == "CAM-ROOM-L3PR":
        from app.services import equipment

        equipment.room_check("KYE1:CH2EQP", "L3-PR-01", source={
            "type": "camera_frame", "id": cam, "timestamp": clock.iso(clock.now()), "offset_s": 1.0})
    elif cam == "CAM-POV":
        from app.services import deliveries

        codes = ("BV2401", "BV2402", "BF1201", "YS0601", "DM0401")  # DM0402 is missing
        for i, code in enumerate(codes):
            _box(cam, code, 0.6 + 2.6 * i, reads=2, source="glasses")
        deliveries.pod_from_codes("DEL-2211", [{"code": f"KYC1:{c}", "offset_s": 0.6 + 2.6 * i} for i, c in enumerate(codes)],
                                  source="glasses")
    elif cam != "CAM-GATE-2":
        raise ValueError(cam)
