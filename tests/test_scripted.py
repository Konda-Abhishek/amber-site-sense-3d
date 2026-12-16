"""Hard-coded demo scripts: each clip gives the same alerts on every play, including replays."""
from __future__ import annotations

import numpy as np
import pytest

from app.settings import cameras_cfg
from app.vision.scripted import ScriptedPipeline, load
from tests.conftest import alerts_of, booking

FRAME = np.zeros((720, 1280, 3), np.uint8)

EXPECTED = {
    "CAM-GATE-1": {"vehicle_needs_confirm", "vehicle_arrived", "vehicle_wrong_gate", "unexpected_vehicle"},
    "CAM-HOIST-3": {"wrong_floor"},
    "CAM-AISLE-2": {"wrong_shelf", "unidentified_object"},
    "CAM-ROOM-L3PR": {"wrong_room"},
    "CAM-POV": {"short_delivery"},
}


def play(cam_id: str) -> ScriptedPipeline:
    cam = next(c for c in cameras_cfg() if c["id"] == cam_id)
    p = ScriptedPipeline(cam, load(cam["script"]))
    p.start()
    end = max([e["t"] for e in p.events] + [0]) + 1
    t = 0.0
    while t <= end:
        p.process(FRAME, t)
        t += 0.2
    return p


@pytest.mark.parametrize("cam_id", list(EXPECTED))
def test_script_outputs(site, cam_id):
    p = play(cam_id)
    assert p.next == len(p.events)
    assert not [r for r in p.results if r["kind"] == "error"]
    for typ in EXPECTED[cam_id]:
        assert alerts_of(typ), f"{cam_id}: expected a {typ} alert"
    if cam_id == "CAM-HOIST-3":
        a = alerts_of("wrong_floor")
        assert len(a) == 1 and "BV2401" in a[0].message  # inbound CH0201 (right floor) and outbound BV2402: no alert
    if cam_id == "CAM-AISLE-2":
        # aisle clip (signs L2-B3 / L2-B4): DM0401 rests on L2-B3 (belongs on L2-B2); the unlabelled box is on L2-B3 too
        ws = alerts_of("wrong_shelf")
        assert len(ws) == 1 and "DM0401" in ws[0].message and "L2-B3" in ws[0].message and ws[0].status != "resolved"
        assert "L2-B3" in alerts_of("unidentified_object")[0].message
        from sqlmodel import select

        from app.db import session
        from app.models import Carton
        with session() as s:
            st = {c.label_code[5:]: c.status for c in s.exec(select(Carton)).all()}
        assert all(st[k] == "stored" for k in ("YS0601", "BF1201", "BV2402", "DM0402"))  # right shelves: no alerts
        assert p.track_state["DM0401"]["color"] == "alert" and p.track_state["BF1201"]["color"] == "ok"
    if cam_id == "CAM-GATE-1":
        assert booking("DEL-2211").status == "arrived"
        assert booking("DEL-2190").status == "wrong_gate"
        assert alerts_of("vehicle_needs_confirm")[0].status == "resolved"


def test_replay_raises_alerts_again(site):
    play("CAM-GATE-1")
    play("CAM-GATE-1")
    arrived = alerts_of("vehicle_arrived")
    assert len(arrived) == 2
    assert sum(a.status != "resolved" for a in arrived) == 1  # the first run's alert is retired by the reset
    assert booking("DEL-2211").status == "arrived"
    play("CAM-HOIST-3")
    play("CAM-HOIST-3")
    assert len(alerts_of("wrong_floor")) == 2
