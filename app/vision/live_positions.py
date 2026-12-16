"""Where tracked boxes are right now, projected from camera frames onto the floor (see homography.py).

In memory only: a position is a few seconds of "it is moving there", not a record. Sightings and shelves stay in
the database; once a box rests on a shelf its entry is dropped and the 3D view goes back to the rack slot.
"""
from __future__ import annotations

import math
import threading
import time
from typing import Any, Sequence

from app.alerts import sse
from app.vision import homography

TTL_S = 15.0         # an entry not refreshed by a frame for this long is gone
PUBLISH_EVERY_S = 0.3
PUBLISH_MOVE_M = 0.2

_lock = threading.Lock()
LIVE_POSITIONS: dict[str, dict[str, Any]] = {}


def sighting(kind: str, id_: Any, camera_id: str | None, place: str | None, status: str | None,
             offset_s: float | None) -> None:
    """Tell open dashboards something was seen. roles=[] keeps it off the supervisors' phone streams."""
    sse.publish("sighting", {"kind": kind, "id": id_, "camera_id": camera_id, "place": place, "status": status,
                             "offset_s": round(offset_s, 2) if offset_s is not None else None}, roles=[])


def track(cam: dict[str, Any], id_: str, box: Sequence[float] | None, offset_s: float | None = None,
          place: str | None = None, unlabelled: bool = False) -> dict[str, float] | None:
    """Record where `id_` is in this frame (normalised box). Publishes a sighting when it has moved enough."""
    pos = homography.project(cam, box)
    if pos is None:
        return None
    now = time.monotonic()
    with _lock:
        old = LIVE_POSITIONS.get(id_)
        sent, sent_at = (old["sent"], old["sent_at"]) if old else (None, 0.0)
        tell = sent is None or (now - sent_at >= PUBLISH_EVERY_S
                                and math.hypot(pos["x"] - sent["x"], pos["z"] - sent["z"]) >= PUBLISH_MOVE_M)
        if tell:
            sent, sent_at = pos, now
        LIVE_POSITIONS[id_] = {"pos": pos, "camera_id": cam["id"], "level": int(cam.get("level") or 0),
                               "place": place, "unlabelled": unlabelled, "ts": now, "sent": sent, "sent_at": sent_at}
    if tell:
        sighting("unidentified" if unlabelled else "position", id_, cam["id"], place,
                 "warn" if unlabelled else "moving", offset_s)
    return pos


def settle(id_: str) -> None:
    with _lock:
        LIVE_POSITIONS.pop(id_, None)


def clear(camera_id: str | None = None) -> None:
    with _lock:
        for k in [k for k, v in LIVE_POSITIONS.items() if camera_id is None or v["camera_id"] == camera_id]:
            del LIVE_POSITIONS[k]


def fresh() -> dict[str, dict[str, Any]]:
    now = time.monotonic()
    with _lock:
        for k in [k for k, v in LIVE_POSITIONS.items() if now - v["ts"] > TTL_S]:
            del LIVE_POSITIONS[k]
        return {k: {**v, "pos": dict(v["pos"])} for k, v in LIVE_POSITIONS.items()}
