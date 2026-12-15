"""Shared Perception: phones on the LAN stream their camera in as extra, non-destructive scan feeds.

Each phone gets its own CameraPipeline with a synthetic id `SHARED-<session>`; nothing here touches
MANAGER.workers or the CAM-* entries in config/cameras.yaml. Same privacy rules as the CCTV pipeline
(no person class, capped crops, source-backed envelopes, writes under the DB write lock)."""
from __future__ import annotations

import logging
import threading
import time
import uuid
from collections import deque
from dataclasses import dataclass, field
from typing import Any

import cv2
import numpy as np

from app.alerts import routing
from app.settings import zones_cfg
from app.vision.pipeline import CameraPipeline

log = logging.getLogger("shared")

KINDS = ("pov", "gate", "hoist", "aisle", "room")
KIND_LABELS = {"pov": "General / Receiving", "gate": "Gate / Plate", "hoist": "Hoist / Floor",
               "aisle": "Aisle / Shelf", "room": "Room / Equipment"}
MAX_SESSIONS = 8
MAX_FRAME_BYTES = 2_000_000
MAX_WIDTH = 960
MAX_LEVEL = 4
RESULT_HISTORY = 12


def _clean_name(raw: str | None, fallback: str) -> str:
    s = "".join(ch for ch in (raw or "") if ch.isprintable()).strip()[:40]
    return s or fallback


def summarize(ev: dict[str, Any]) -> dict[str, Any]:
    """One compact feedback item for the phone HUD / dashboard from a pipeline event."""
    e = ev.get("envelope")
    if isinstance(e, dict):
        srcs = [f"{s.get('type')}:{s.get('id')}" for s in (e.get("sources") or [])[:3]]
        return {"kind": ev.get("kind"), "code": ev.get("code"), "status": e.get("status", "error"),
                "answer": e.get("answer", ""), "confidence": e.get("confidence", 0.0), "sources": srcs,
                "needs_human": bool(e.get("needs_human")), "human_action": e.get("human_action")}
    kind = ev.get("kind")
    if kind == "gate_read":
        plates = ", ".join(p[0] for p in ev.get("plates", [])[:3])
        text = f"Plate read: {plates}" if plates else "Gate read"
    elif kind == "pov_code":
        text = f"Code seen: {ev.get('code')}"
    else:
        text = str(kind or "detection").replace("_", " ")
    return {"kind": kind, "code": ev.get("code"), "status": "info", "answer": text, "confidence": None,
            "sources": [], "needs_human": False, "human_action": None}


@dataclass
class SharedSession:
    id: str
    name: str
    kind: str
    level: int
    gate_id: str | None
    zone_id: str | None
    pipeline: CameraPipeline
    connected_at: float = field(default_factory=time.time)
    started: float = field(default_factory=time.monotonic)
    fps: float = 0.0
    latency_ms: float = 0.0
    frames: int = 0
    latest_jpeg: bytes = b""
    last_results: deque[dict[str, Any]] = field(default_factory=lambda: deque(maxlen=RESULT_HISTORY))
    lock: threading.Lock = field(default_factory=threading.Lock)  # process() vs flush() on disconnect
    _n: int = 0
    _t_fps: float = field(default_factory=time.monotonic)

    @property
    def camera_id(self) -> str:
        return f"SHARED-{self.id}"

    def info(self) -> dict[str, Any]:
        return {"id": self.id, "camera_id": self.camera_id, "name": self.name, "kind": self.kind,
                "kind_label": KIND_LABELS[self.kind], "level": self.level, "gate_id": self.gate_id,
                "zone_id": self.zone_id, "fps": self.fps, "latency_ms": round(self.latency_ms, 1),
                "frames": self.frames, "connected_s": round(time.time() - self.connected_at, 1),
                "has_frame": bool(self.latest_jpeg), "results": list(self.last_results)}


class SharedPerceptionManager:
    def __init__(self) -> None:
        self.sessions: dict[str, SharedSession] = {}
        self._lock = threading.Lock()

    # ---- lifecycle ----------------------------------------------------------------------------
    def register(self, kind: str, level: int | None = None, gate_id: str | None = None, name: str | None = None,
                 width: int | None = None, height: int | None = None) -> SharedSession:
        if kind not in KINDS:
            raise ValueError(f"kind must be one of {', '.join(KINDS)}")
        lvl = min(MAX_LEVEL, max(0, int(level or 0)))
        if kind == "gate":
            lvl = 0
            gates = list((zones_cfg().get("gate_zone") or {}).keys())
            gate = gate_id if gate_id in gates else (gates[0] if gates else "GATE-1")
            zone = routing.zone_for_gate(gate) or "Z-GATE"
        else:
            gate, zone = None, routing.zone_for_level(lvl)
        w = min(MAX_WIDTH, max(160, int(width or MAX_WIDTH)))
        h = max(90, int(height or w * 9 // 16))
        with self._lock:
            if len(self.sessions) >= MAX_SESSIONS:
                raise RuntimeError("too many shared phones connected")
            sid = uuid.uuid4().hex[:8]
            label = _clean_name(name, f"Phone {sid[:4]}")
            cam = {"id": f"SHARED-{sid}", "name": label, "kind": kind, "level": lvl, "gate_id": gate,
                   "zone_id": zone, "_w": w, "_h": h}
            s = SharedSession(sid, label, kind, lvl, gate, zone, CameraPipeline(cam))
            self.sessions[sid] = s
        log.info("[%s] phone connected: %s (%s, L%s)", s.camera_id, label, kind, lvl)
        return s

    def detach(self, sid: str) -> SharedSession | None:
        """Drop the session from the live list at once (synchronous: safe even if the caller is cancelled)."""
        with self._lock:
            return self.sessions.pop(sid, None)

    def finish(self, s: SharedSession) -> None:
        """Flush the pipeline (finalise any open vehicle / code track) and release the last frame."""
        with s.lock:
            try:
                s.pipeline.flush(time.monotonic() - s.started)
            except Exception:  # noqa: BLE001
                log.exception("[%s] flush failed", s.camera_id)
        s.latest_jpeg = b""
        log.info("[%s] phone disconnected", s.camera_id)

    def remove(self, sid: str) -> None:
        s = self.detach(sid)
        if s:
            self.finish(s)

    def get(self, sid: str) -> SharedSession | None:
        return self.sessions.get(sid)

    def list(self) -> list[dict[str, Any]]:
        return [s.info() for s in list(self.sessions.values())]

    # ---- frames (blocking: call from a worker thread) -----------------------------------------
    def process(self, s: SharedSession, data: bytes) -> list[dict[str, Any]]:
        """Decode one JPEG, run the pipeline, keep the annotated frame; returns compact feedback items."""
        if len(data) > MAX_FRAME_BYTES:
            return []
        with s.lock:
            return self._process(s, data)

    def _process(self, s: SharedSession, data: bytes) -> list[dict[str, Any]]:
        frame = cv2.imdecode(np.frombuffer(data, np.uint8), cv2.IMREAD_COLOR)
        if frame is None:
            return []
        h, w = frame.shape[:2]
        if w > MAX_WIDTH:
            frame = cv2.resize(frame, (MAX_WIDTH, int(h * MAX_WIDTH / w)), interpolation=cv2.INTER_AREA)
            h, w = frame.shape[:2]
        s.pipeline.cam["_w"], s.pipeline.cam["_h"] = w, h
        t = time.monotonic() - s.started
        try:
            vis, events = s.pipeline.process(frame, t)
        except Exception:  # noqa: BLE001
            log.exception("[%s] pipeline error", s.camera_id)
            vis, events = frame, []
        ok, buf = cv2.imencode(".jpg", vis, [cv2.IMWRITE_JPEG_QUALITY, 70])
        if ok:
            s.latest_jpeg = buf.tobytes()
        s.frames += 1
        s.latency_ms = s.pipeline.latency_ms[-1] if s.pipeline.latency_ms else 0.0
        s.pipeline.latency_ms = s.pipeline.latency_ms[-100:]  # long sessions: keep memory flat
        s._n += 1
        now = time.monotonic()
        if now - s._t_fps >= 2:
            s.fps = round(s._n / (now - s._t_fps), 1)
            s._n, s._t_fps = 0, now
        for ev in events:  # a carton code seen by a shared camera also shows up in the dashboard's phone-scan feed
            if ev.get("kind") == "pov_code" and ev.get("code"):
                try:
                    from app.services import scanlocate

                    scanlocate.announce(ev["code"], s.name, f"shared:{s.kind}")
                except Exception:  # noqa: BLE001
                    log.exception("[%s] scan announce failed", s.camera_id)
        items = [summarize(ev) for ev in events]
        for it in items:
            s.last_results.appendleft({**it, "at": round(time.time(), 1)})
        return items


SHARED = SharedPerceptionManager()
