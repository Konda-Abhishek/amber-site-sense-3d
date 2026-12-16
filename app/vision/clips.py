"""Event clips: show a supervisor the few seconds of CCTV around an event.

    ClipSource.get(camera_id, at_datetime, before_s, after_s) -> Clip | None

`FileClipSource` (used now) serves frames from the camera's video file: the event's `offset_s` (the video time
the rule fired at) is the anchor, so a clip is `[offset_s - before_s, offset_s + after_s]` of that file.
Reading frames here never touches the camera worker, so watching a clip cannot change any record.

Real cameras (RTSP) have no file to seek in. TODO, pick one when cameras go live:
  * NVR/VMS playback: ask the recorder for `[at - before_s, at + after_s]` (ONVIF Profile G
    `GetReplayUri`, or the vendor's export API) and serve frames from that stream;
  * or a rolling event-clip buffer: each worker keeps the last ~30 s of frames in RAM and, when a rule
    fires, writes only that window (`before_s` + `after_s`) to an encrypted clip store.

Privacy rule (applies to every implementation):
  * clips exist only around events (an alert, a sighting, a gate read), never continuous recording;
  * limited retention: event clips are deleted after `clips.retention_days` (default 30), unmatched-plate
    clips follow the 24 h vehicle-read rule;
  * only supervisor roles may open clips; every open is an audit event; no person detection or tracking.
"""
from __future__ import annotations

import threading
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Protocol

import cv2
import numpy as np

from app.settings import ROOT, cameras_cfg


@dataclass
class Clip:
    camera_id: str
    source: str
    start_s: float
    end_s: float
    anchor_s: float
    fps: float
    width: int
    height: int


class ClipSource(Protocol):
    def get(self, camera_id: str, at_datetime: datetime | None, before_s: float = 4, after_s: float = 8,
            offset_s: float | None = None) -> Clip | None: ...

    def frame(self, camera_id: str, t: float) -> np.ndarray | None: ...


class FileClipSource:
    """Frames from the camera's video file (demo clips). One shared reader per camera, read forward when it can."""

    def __init__(self) -> None:
        self._r: dict[str, dict[str, Any]] = {}
        self._lock = threading.Lock()

    @staticmethod
    def path(camera_id: str) -> Path | None:
        cam = next((c for c in cameras_cfg() if c["id"] == camera_id), None)
        src = str((cam or {}).get("source") or "")
        if not src or src.isdigit() or "://" in src:
            return None  # webcam / RTSP: needs NVR playback or a clip buffer (see module doc)
        p = Path(src) if Path(src).is_absolute() else ROOT / src
        return p if p.exists() else None

    def _reader(self, camera_id: str) -> dict[str, Any] | None:
        with self._lock:
            r = self._r.get(camera_id)
            if r is None:
                p = self.path(camera_id)
                if p is None:
                    return None
                cap = cv2.VideoCapture(str(p))
                if not cap.isOpened():
                    return None
                fps = cap.get(cv2.CAP_PROP_FPS) or 25.0
                n = int(cap.get(cv2.CAP_PROP_FRAME_COUNT) or 0)
                r = {"cap": cap, "lock": threading.Lock(), "pos": 0, "fps": fps, "n": n, "path": p,
                     "w": int(cap.get(cv2.CAP_PROP_FRAME_WIDTH)), "h": int(cap.get(cv2.CAP_PROP_FRAME_HEIGHT))}
                self._r[camera_id] = r
            return r

    def info(self, camera_id: str) -> dict[str, Any] | None:
        r = self._reader(camera_id)
        if not r:
            return None
        return {"source": str(r["path"].relative_to(ROOT)).replace("\\", "/") if r["path"].is_relative_to(ROOT)
                else str(r["path"]), "fps": r["fps"], "duration_s": round(r["n"] / r["fps"], 2) if r["n"] else 0.0,
                "width": r["w"], "height": r["h"]}

    def get(self, camera_id: str, at_datetime: datetime | None, before_s: float = 4, after_s: float = 8,
            offset_s: float | None = None) -> Clip | None:
        """A file has no wall clock: the event's video offset is the anchor (`at_datetime` is kept for the
        NVR implementation, which would use it instead)."""
        info = self.info(camera_id)
        if not info or offset_s is None:
            return None
        return Clip(camera_id, info["source"], max(0.0, offset_s - before_s), min(info["duration_s"], offset_s + after_s),
                    offset_s, info["fps"], info["width"], info["height"])

    def frame(self, camera_id: str, t: float) -> np.ndarray | None:
        r = self._reader(camera_id)
        if not r:
            return None
        target = max(0, min(int(round(t * r["fps"])), max(r["n"] - 1, 0)))
        with r["lock"]:
            cap = r["cap"]
            if not (r["pos"] <= target <= r["pos"] + int(r["fps"] * 2)):
                cap.set(cv2.CAP_PROP_POS_FRAMES, target)
                r["pos"] = target
            while r["pos"] < target:  # step forward (cheaper than seeking for a player at ~10 fps)
                cap.grab()
                r["pos"] += 1
            ok, img = cap.read()
            if not ok:
                cap.set(cv2.CAP_PROP_POS_FRAMES, 0)
                r["pos"] = 0
                return None
            r["pos"] += 1
            return img


class NvrClipSource:
    """TODO: playback from the site NVR/VMS for RTSP cameras (see module doc). Not wired yet."""

    def get(self, camera_id: str, at_datetime: datetime | None, before_s: float = 4, after_s: float = 8,
            offset_s: float | None = None) -> Clip | None:
        raise NotImplementedError("NVR/VMS playback is not wired yet; see app/vision/clips.py")

    def frame(self, camera_id: str, t: float) -> np.ndarray | None:
        raise NotImplementedError


CLIPS = FileClipSource()


def render(camera_id: str, t: float, highlight: list[float] | None = None, width: int = 960) -> bytes | None:
    """One clip frame as JPEG, with the event's box marked when it is known (read-only)."""
    img = CLIPS.frame(camera_id, t)
    if img is None:
        return None
    if highlight:
        h, wd = img.shape[:2]
        x1, y1, x2, y2 = (int(highlight[0] * wd), int(highlight[1] * h), int(highlight[2] * wd), int(highlight[3] * h))
        cv2.rectangle(img, (x1, y1), (x2, y2), (0, 200, 255), max(3, wd // 400))
    s = width / img.shape[1]
    if s < 1:
        img = cv2.resize(img, (width, int(img.shape[0] * s)), interpolation=cv2.INTER_AREA)
    return cv2.imencode(".jpg", img, [cv2.IMWRITE_JPEG_QUALITY, 80])[1].tobytes()
