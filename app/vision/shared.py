"""Shared Perception: phones on the LAN stream their camera in as extra, non-destructive scan feeds.

Each phone gets its own CameraPipeline with a synthetic id `SHARED-<session>`; nothing here touches
MANAGER.workers or the CAM-* entries in config/cameras.yaml. Same privacy rules as the CCTV pipeline
(no person class, capped crops, source-backed envelopes, writes under the DB write lock)."""
from __future__ import annotations

import base64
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
SNAP_WIDTH = 1600  # a single photo can afford more pixels than a 5 fps stream
MAX_SNAP_BYTES = 12_000_000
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

    # ---- single photo (no session stays open) ---------------------------------------------------------
    def snap(self, data: bytes, kind: str = "pov", level: int | None = 0, gate_id: str | None = None,
             name: str | None = None, actor: str | None = None) -> dict[str, Any]:
        """Scan ONE captured photo: a throw-away session runs the same pipeline (QR + ArUco + ANPR + room/equipment
        check by kind), is flushed so a single sighting is finalised, then dropped. Blocking: call from a thread.
        Raises ValueError when the bytes are not a decodable image."""
        frame = cv2.imdecode(np.frombuffer(data, np.uint8), cv2.IMREAD_COLOR) if data else None
        if frame is None:
            raise ValueError("That file is not a readable photo.")
        h, w = frame.shape[:2]
        if w > SNAP_WIDTH:
            frame = cv2.resize(frame, (SNAP_WIDTH, int(h * SNAP_WIDTH / w)), interpolation=cv2.INTER_AREA)
            h, w = frame.shape[:2]
        s = self.register(kind if kind in KINDS else "pov", level, gate_id, name or "Phone photo", w, h)
        try:
            with s.lock:
                s.pipeline.cam["_w"], s.pipeline.cam["_h"] = w, h
                try:
                    vis, events = s.pipeline.process(frame, 0.0)
                    if s.kind == "hoist":  # a photo has no motion: showing a box at a hoist/floor = it is here now
                        for ct in s.pipeline.code_tracks.values():
                            ct.direction = ct.direction or "in"
                    events += s.pipeline.flush(0.5)  # one frame can't confirm a track: finalise it now
                except Exception:  # noqa: BLE001
                    log.exception("[%s] snap pipeline error", s.camera_id)
                    vis, events = frame, []
            racks, rack_events = ([], []) if s.kind == "gate" else self._rack_check(s, frame, vis, events)
            events += rack_events
            ok, buf = cv2.imencode(".jpg", vis, [cv2.IMWRITE_JPEG_QUALITY, 80])
            items = []
            for ev in events:
                it = summarize(ev)
                d = ((ev.get("envelope") or {}).get("data")) or {}
                if str(d.get("rule", "")).startswith("wrong_") and not it["needs_human"]:  # misplaced: a person must move it
                    dest = f"Level {d.get('dest_level')}" + (f", shelf {d['dest_shelf']}" if d.get("dest_shelf") else "")
                    it.update(needs_human=True, human_action=f"Move it to {dest}.")
                items.append(it)
            meta =self._snap_meta(s, events, actor)
            if not items:
                items = [{"kind": "no_read", "code": None, "status": "unmatched", "confidence": None, "sources": [],
                          "answer": "No site label, gate pass or plate was readable in this photo.",
                          "needs_human": True,
                          "human_action": "Retake the photo closer and steady, with the whole label in view and good light."}]
            if racks and not meta.get("item_code"):
                meta["item_code"] = racks[0]["code"]
            if any(r["known"] for r in racks):
                meta["detected_place"] = f"Rack {next(r for r in racks if r['known'])['code']}"
            return {"ok": True, "session_kind": s.kind, "level": s.level, "gate": s.gate_id, "camera_id": s.camera_id,
                    "items": items, "racks": racks, **meta,
                    "image": ("data:image/jpeg;base64," + base64.b64encode(buf.tobytes()).decode()) if ok else None,
                    "needs_human": any(i["needs_human"] for i in items)}
        finally:
            self.remove(s.id)

    @staticmethod
    def _rack_check(s: SharedSession, frame: np.ndarray, vis: np.ndarray,
                    events: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        """OCR the rack number in the photo; if a box label is in view too, compare the rack with the box's shelf.
        A person photographing box + rack sign is confirming where it sits, so the shelf rules run (source 'map')."""
        from app.rules import cartons as carton_rules
        from app.vision import annotate, rack

        from app.vision import qr

        for q in qr.decode(frame, qr.ANY_RE):  # outline every site label in view, whatever the mode
            annotate.box(vis, q.bbox, annotate.GREEN if q.kind == "carton" else annotate.BLUE, q.text)
        reads = rack.read(frame)
        for r in reads:
            annotate.box(vis, r.bbox, annotate.AMBER if r.known else annotate.GREY, f"rack {r.code}")
        out = [{"code": r.code, "confidence": r.conf, "known": r.known} for r in reads]
        known = [r for r in reads if r.known]
        codes = [ev["code"] for ev in events if str(ev.get("code", "")).startswith("KYC1:")]
        if known and not codes:  # aisle mode needs a detected box; a photo of a label alone has none: read the QR itself
            from app.vision import qr

            codes = [r.text for r in qr.decode(frame, qr.CARTON_RE)]
        ev_out: list[dict[str, Any]] = []
        if reads and not known:
            ev_out.append({"kind": "rack_read", "code": None, "envelope": {
                "status": "needs_human", "answer": f"Read “{reads[0].code}”, but that is not a rack on this site.",
                "confidence": reads[0].conf, "sources": [], "needs_human": True,
                "human_action": "Check the rack number on the sign and retake the photo."}})
        if known and codes:
            shelf = f"{known[0].code}"
            for code in dict.fromkeys(codes):
                e = carton_rules.handle(carton_rules.CartonObservation(
                    code=code, camera_id=s.camera_id, source="map", shelf_id=shelf, resting=True,
                    cam_kind=s.kind, level=int(shelf[1])))  # the box is physically on the rack's level
                ev_out.append({"kind": "rack_check", "code": code, "envelope": e.model_dump()})
        elif known:
            ev_out.append({"kind": "rack_read", "code": None, "envelope": {
                "status": "ok", "answer": f"Rack {known[0].code} read from the sign. Put a box label in the photo to check where it belongs.",
                "confidence": known[0].conf, "sources": [{"type": "shelf", "id": known[0].code}],
                "needs_human": False, "human_action": None}})
        return out, ev_out

    @staticmethod
    def _snap_meta(s: SharedSession, events: list[dict[str, Any]], actor: str | None) -> dict[str, Any]:
        from app.services import bim, scanlocate

        code = next((ev["code"] for ev in events if ev.get("code")), None)
        plate = next((p[0] for ev in events for p in (ev.get("plates") or [])[:1]), None)
        detected = f"Level {s.level}" if s.kind != "gate" else (s.gate_id or "Gate")
        expected = None
        if code and scanlocate.CODE_RE.match(code.upper()):
            info = scanlocate.announce(code, actor or s.name, f"snap:{s.kind}")  # dashboards see it live
            it = next((x for x in bim.items() if x["id"] == info.get("pin_id")), None)
            expected = (it or {}).get("should_be")
            if info["kind"] == "place":
                detected = info["place_name"]
            elif info.get("seen") and info.get("place_name"):
                detected = info["place_name"]
            expected = expected or (info["place_name"] if info["kind"] == "place" else None)
        return {"item_code": code or plate, "detected_place": detected, "expected_place": expected}


SHARED = SharedPerceptionManager()
