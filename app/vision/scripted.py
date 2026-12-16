"""Scripted (hard-coded) camera playback.

For a demo clip, `cameras.yaml` can point a camera at a script (`script: videos/<clip>.script.json`).
The video is still played and shown, but **the vision models are bypassed**: the events listed in the script
are sent to Amber's real rules/services at the given video times. Every play gives the same outputs, and each
Play/replay first resets the entities the script touches so the alerts happen again.

Script format (all times are seconds into the video; boxes are optional, normalised 0..1 [x1,y1,x2,y2]):

{
  "camera": "CAM-GATE-1",
  "reset": {"deliveries": ["DEL-2211"], "cartons": ["BV2401"], "equipment": ["EQ-CH2"],
            "alert_keys": ["short_delivery:DEL-2211"]},
  "events": [
    {"t": 5.2,  "type": "vehicle", "plate": "KYO1AB1234", "ocr": 0.83, "frames": 10, "pass": null, "box": [..]},
    {"t": 2.0,  "type": "carton", "code": "KYC1:BV2401", "direction": "in", "shelf_id": null, "resting": false, "reads": 2},
    {"t": 4.0,  "type": "unidentified", "shelf_id": "L2-B1"},
    {"t": 12.0, "type": "pod", "delivery_id": "DEL-2211", "codes": [{"code": "KYC1:BV2401", "offset_s": 0.6}]},
    {"t": 1.0,  "type": "room", "key": "KYE1:CH2EQP", "room": "L3-PR-01"}
  ]
}

Optional extras:
  "tracks": [                                         # bounding boxes drawn on every frame
    {"id": "BF1201", "label": "carton", "box": [x1,y1,x2,y2], "t0": 0, "t1": 10},      # static box
    {"id": "DM0401", "label": "carton", "keys": [[t, x1,y1,x2,y2], ...]},              # moving box, interpolated
    {"id": "YS0601", "box": [..], "tag": "below"}                                       # label under the box
  ],                                                  # (`python -m scripts.track_box` makes "keys" for a clip)
  "osd_mask": [x1,y1,x2,y2]                           # cover a time stamp burned into the clip with ours
An event with `"track": "<id>"` takes its box from that track at the event time (for the snapshot) and
recolours/relabels the track with its result from then on.
"""
from __future__ import annotations

import json
import logging
import time
from datetime import timedelta
from pathlib import Path
from typing import Any

import cv2
import numpy as np
from sqlmodel import select

from app import clock
from app.alerts import routing
from app.alerts import service as alerts
from app.db import session, write_lock
from app.envelope import Envelope, env
from app.models import Alert, Carton, Delivery, DeliveryBooking, Shelf
from app.settings import ROOT
from app.vision import crops, live_positions

log = logging.getLogger("scripted")

COLORS = {"ok": (90, 200, 90), "needs_human": (40, 180, 250), "unmatched": (60, 60, 235), "error": (60, 60, 235),
          "alert": (60, 60, 235), "pending": (200, 200, 200)}


def track_box(track: dict[str, Any], t: float) -> list[float] | None:
    """Normalised box of a script track at video time t (None when the object is not in view)."""
    if track.get("box"):
        return list(track["box"]) if track.get("t0", 0) <= t <= track.get("t1", float("inf")) else None
    keys = track.get("keys") or []
    if not keys or t < keys[0][0] or t > keys[-1][0]:
        return None
    for a, b in zip(keys, keys[1:]):
        if a[0] <= t <= b[0]:
            f = 0.0 if b[0] == a[0] else (t - a[0]) / (b[0] - a[0])
            return [a[i] + (b[i] - a[i]) * f for i in range(1, 5)]
    return list(keys[-1][1:5])


def load(path: str | Path) -> dict[str, Any]:
    p = Path(path) if Path(path).is_absolute() else ROOT / path
    return json.loads(p.read_text(encoding="utf-8"))


# ---------------------------------------------------------------------------------------------- reset
def reset(spec: dict[str, Any]) -> dict[str, Any]:
    """Put the entities a script touches back to their seeded state (slots re-timed to now)."""
    from app.services import lastmile

    seed = json.loads((ROOT / "data" / "seed.json").read_text(encoding="utf-8"))
    offsets = {d["id"]: d["booking"] for d in seed["deliveries"]}
    now = clock.now().replace(microsecond=0)
    dels = list(spec.get("deliveries", []))
    codes = [c if c.startswith("KYC1:") else f"KYC1:{c}" for c in spec.get("cartons", [])]
    equipment = list(spec.get("equipment", []))
    touched: dict[str, list] = {"bookings": [], "cartons": [], "alerts": []}
    with write_lock, session() as s:
        bk_ids, carton_ids = [], []
        for did in dels:
            b = s.exec(select(DeliveryBooking).where(DeliveryBooking.delivery_id == did)).first()
            if not b:
                continue
            o = offsets.get(did, {})
            b.status = "scheduled"
            b.arrived_at = b.arrived_gate_id = b.exited_at = b.received_at = None
            b.match_confidence = None
            b.plate_crop_path = None
            if o:
                b.slot_start = now + timedelta(minutes=o["slot_start_min"])
                b.slot_end = now + timedelta(minutes=o["slot_end_min"])
            s.add(b)
            d = s.get(Delivery, did)
            if d:
                d.status = "scheduled"
                s.add(d)
            bk_ids.append(b.id)
            touched["bookings"].append(b.id)
        for code in codes:
            c = s.exec(select(Carton).where(Carton.label_code == code)).first()
            if not c:
                continue
            c.status = "expected"
            c.received_at = c.last_seen_at = c.last_seen_level = c.last_seen_shelf_id = None
            c.last_seen_camera_id = c.last_snapshot = None
            c.last_read_quality = c.location_confidence = None
            s.add(c)
            carton_ids.append(c.id)
            touched["cartons"].append(code)
        rows = list(s.exec(select(Alert)).all())
        keys = tuple(spec.get("alert_keys", []))
        job_owned = ("slot_conflict", "vehicle_not_arrived", "vehicle_cannot_determine")  # raised by background jobs
        stale = [a for a in rows if a.type not in job_owned and (a.booking_id in bk_ids or a.carton_id in carton_ids or a.equipment_id in equipment
                                     or (spec.get("camera") and a.camera_id == spec.get("camera"))
                                     or (keys and (a.dedup_key or "").startswith(keys)))]
        for a in stale:
            # retire the dedup key so the replay raises fresh alerts instead of merging into old ones
            if a.dedup_key and ":replay:" not in a.dedup_key:
                a.dedup_key = f"{a.dedup_key}:replay:{a.id}"
            s.add(a)
        s.commit()
    for a in stale:
        if a.status != "resolved":
            alerts.resolve(a.id, "scenario", "replay reset")
            touched["alerts"].append(a.id)
    for bid in touched["bookings"]:
        lastmile.update_booking(bid, status="scheduled")
    log.info("scenario reset %s", touched)
    return touched


# ---------------------------------------------------------------------------------------------- pipeline
class ScriptedPipeline:
    """Same interface as CameraPipeline (process / flush / latency_ms / summary)."""

    def __init__(self, cam: dict[str, Any], script: dict[str, Any] | None = None) -> None:
        self.cam = cam
        self.id = cam["id"]
        self.script = script or load(cam["script"])
        self.events = sorted(self.script.get("events", []), key=lambda e: e["t"])
        self.next = 0
        self.shown: list[dict[str, Any]] = []
        self.latency_ms: list[float] = []
        self.results: list[dict[str, Any]] = []
        self.pov_codes: dict[str, float] = {}
        self.tracks: dict[str, dict[str, Any]] = {tr["id"]: tr for tr in self.script.get("tracks", [])}
        self.track_state: dict[str, dict[str, str]] = {}
        self.live: dict[str, dict[str, Any]] = {}  # track id -> what it is on the 3D floor, while it is not on a shelf
        self.osd_time = None  # clip playback: the camera clock at that moment instead of "now"

    def start(self) -> dict[str, Any]:
        spec = {**self.script.get("reset", {}), "camera": self.id}
        live_positions.clear(self.id)
        self.live.clear()
        return reset(spec)

    # ---- per frame
    def process(self, frame: np.ndarray, t: float) -> tuple[np.ndarray, list[dict[str, Any]]]:
        t0 = time.perf_counter()
        out: list[dict[str, Any]] = []
        while self.next < len(self.events) and self.events[self.next]["t"] <= t:
            ev = self.events[self.next]
            self.next += 1
            try:
                out.append(self._fire(ev, frame, t))
            except Exception as e:  # noqa: BLE001
                log.exception("[%s] scripted event failed: %s", self.id, ev)
                out.append({"kind": "error", "t": t, "event": ev, "error": str(e)})
        for tid, info in self.live.items():  # every frame: tracked boxes move across the 3D floor
            b = track_box(self.tracks[tid], t)
            if b:
                live_positions.track(self.cam, box=b, offset_s=t, **info)
        vis = self._draw(frame.copy(), t)
        self.latency_ms.append((time.perf_counter() - t0) * 1000)
        self.results += out
        return vis, out

    def flush(self, t: float) -> list[dict[str, Any]]:
        return []

    def summary(self) -> dict[str, Any]:
        return {"mode": "scripted", "events_fired": self.next, "events_total": len(self.events),
                "results": [{k: v for k, v in r.items() if k != "envelope"} for r in self.results]}

    # ---- events
    def _crop(self, frame: np.ndarray, ev: dict[str, Any], prefix: str) -> tuple[str | None, list[float] | None]:
        box = ev.get("box")
        if not box:
            return None, None
        h, w = frame.shape[:2]
        bb = [box[0] * w, box[1] * h, box[2] * w, box[3] * h]
        return crops.save_crop(frame, bb, prefix), bb

    def _locate(self, ev: dict[str, Any], t: float) -> None:
        """Start (or stop) projecting the box behind a carton / unidentified event onto the 3D floor. Runs before
        the rules, so the position is already there when their sighting event makes the dashboard refetch."""
        tid = ev.get("track")
        unlabelled = ev["type"] == "unidentified"
        shelf = ev.get("shelf_id")
        id_ = f"unlabelled:{self.id}:{tid or shelf}" if unlabelled else ev["code"].split(":")[-1]
        if not unlabelled and ev.get("resting") and shelf:
            self.live.pop(tid, None)
            live_positions.settle(id_)
            return
        info = {"id_": id_, "place": shelf, "unlabelled": unlabelled}
        if live_positions.track(self.cam, box=ev.get("box"), offset_s=t, **info) and tid in self.tracks:
            self.live[tid] = info

    def _fire(self, ev: dict[str, Any], frame: np.ndarray, t: float) -> dict[str, Any]:
        tid = ev.get("track")
        if tid and not ev.get("box") and tid in self.tracks:
            ev = {**ev, "box": track_box(self.tracks[tid], t)}
        typ = ev["type"]
        if typ in ("carton", "unidentified"):
            self._locate(ev, t)
        e: Envelope | None = None
        if typ == "vehicle":
            from app.rules.vehicles import VehicleObservation, handle_observation

            plate_crop = None
            if ev.get("box"):
                h, w = frame.shape[:2]
                b = ev["box"]
                plate_crop = crops.crop(frame, [b[0] * w, b[1] * h, b[2] * w, b[3] * h], pad=0.05)
            e = handle_observation(VehicleObservation(
                camera_id=self.id, gate_id=self.cam.get("gate_id", ""), plate_text=ev.get("plate"),
                ocr_mean=float(ev.get("ocr", 0.95)), frames=int(ev.get("frames", 6)), pass_code=ev.get("pass"),
                direction=ev.get("direction", "in"), plate_crop=plate_crop, video_offset_s=t,
                models=["scripted"]))
            text = ev.get("label") or f"{ev.get('plate') or 'no plate'}{' + ' + ev['pass'] if ev.get('pass') else ''}"
        elif typ == "carton":
            from app.rules.cartons import CartonObservation, handle

            snap, bb = self._crop(frame, ev, f"carton_{ev['code'].split(':')[-1]}")
            e = handle(CartonObservation(code=ev["code"], camera_id=self.id, source=ev.get("source", "cctv"),
                                         shelf_id=ev.get("shelf_id"), direction=ev.get("direction"),
                                         resting=bool(ev.get("resting", False)), read_count=int(ev.get("reads", 2)),
                                         snapshot_path=snap, video_offset_s=t, bbox=bb))
            text = ev.get("label") or ev["code"].split(":")[-1] + (f" · {ev['shelf_id']}" if ev.get("shelf_id") else "")
        elif typ == "unidentified":
            snap, _ = self._crop(frame, ev, "unidentified")
            shelf = ev.get("shelf_id")
            msg = f"Unlabelled box on {shelf}, not in any record. Scan it or label it."
            e = env("needs_human", msg, confidence=0.5, data={"shelf": shelf},
                    human_action=f"Zone supervisor: scan or label the box on {shelf}.",
                    sources=[{"type": "camera_frame", "id": self.id, "timestamp": clock.iso(clock.now()),
                              "snapshot_url": crops.url(snap), "offset_s": round(t, 2)}], models=["scripted"])
            with session() as s:
                sh = s.get(Shelf, shelf) if shelf else None
            alerts.raise_alert("unidentified_object", msg, envelope=e, camera_id=self.id, snapshot_path=snap,
                               dedup_key=f"unidentified:{self.id}:{shelf}:{time.time():.0f}",
                               zone_ids=[routing.zone_for_level(sh.level if sh else self.cam.get("level"))])
            live_positions.sighting("unidentified", None, self.id, shelf, e.status, t)
            text = ev.get("label") or f"unlabelled box · {shelf}"
        elif typ == "pod":
            from app.services import deliveries

            codes = ev.get("codes", [])
            for c in codes:
                self.pov_codes[c["code"]] = c["offset_s"]
            src = str(self.cam.get("source", ""))
            e = deliveries.pod_from_codes(ev["delivery_id"], codes, clip_path=f"../../{src}" if src else None,
                                          source=ev.get("source", "glasses"), actor=ev.get("actor", "RCV-01"))
            text = ev.get("label") or f"{ev['delivery_id']}: counted {len(codes)}"
        elif typ == "room":
            from app.services import equipment

            e = equipment.room_check(ev["key"], ev["room"], source={
                "type": "camera_frame", "id": self.id, "timestamp": clock.iso(clock.now()), "offset_s": round(t, 2),
                "ref": "room marker + equipment tag (scripted)"})
            text = ev.get("label") or f"{ev['key']} in {ev['room']}"
        else:
            raise ValueError(f"unknown scripted event type {typ}")
        color = "alert" if e and _raised_alert(e) else (e.status if e else "ok")
        if tid in self.tracks:
            self.track_state[tid] = {"color": color, "text": text}
        self.shown.append({"until": t + float(ev.get("show_s", 5)), "text": text, "answer": e.answer if e else "",
                           "color": color, "box": None if tid in self.tracks else ev.get("box")})
        log.info("[%s] t=%.1f %s -> %s", self.id, t, typ, e.answer if e else "")
        return {"kind": f"scripted_{typ}", "t": round(t, 2), "event": ev, "status": e.status if e else None,
                "answer": e.answer if e else None, "envelope": e.model_dump() if e else None,
                "color": color, "text": text}

    # ---- overlay
    def _draw(self, img: np.ndarray, t: float) -> np.ndarray:
        h, w = img.shape[:2]
        s = w / 1280
        mask = self.script.get("osd_mask")
        if mask:  # the clip has its own burned-in camera name/time: cover it with ours
            x1, y1, x2, y2 = int(mask[0] * w), int(mask[1] * h), int(mask[2] * w), int(mask[3] * h)
            cv2.rectangle(img, (x1, y1), (x2, y2), (28, 28, 28), -1)
            lines = [self.cam.get("name", self.id), (self.osd_time or clock.now()).strftime("%Y-%m-%d %H:%M:%S")]
            for i, ln in enumerate(lines):
                cv2.putText(img, ln, (x1 + int(10 * s), y1 + int((28 + 30 * i) * s)), cv2.FONT_HERSHEY_SIMPLEX,
                            0.75 * s, (255, 255, 255), max(1, int(1.5 * s)), cv2.LINE_AA)
        else:
            osd = f"{self.cam.get('name', self.id)}  {(self.osd_time or clock.now()).strftime('%Y-%m-%d %H:%M:%S')}"
            for col, th in (((0, 0, 0), 4), ((255, 255, 255), 1)):
                cv2.putText(img, osd, (int(14 * s), int(30 * s)), cv2.FONT_HERSHEY_SIMPLEX, 0.7 * s, col,
                            max(1, int(th * s)), cv2.LINE_AA)
        for tid, tr in self.tracks.items():
            b = track_box(tr, t)
            if not b:
                continue
            st = self.track_state.get(tid, {"color": "pending", "text": tr.get("label", "")})
            _box_tag(img, b, st["text"], COLORS.get(st["color"], COLORS["pending"]), s, below=tr.get("tag") == "below")
        self.shown = [x for x in self.shown if x["until"] >= t]
        y = h - int(16 * s)
        for x in reversed(self.shown[-3:]):
            c = COLORS.get(x["color"], (200, 200, 200))
            if x.get("box"):
                b = x["box"]
                cv2.rectangle(img, (int(b[0] * w), int(b[1] * h)), (int(b[2] * w), int(b[3] * h)), c, max(2, int(2 * s)))
                cv2.putText(img, x["text"], (int(b[0] * w), max(14, int(b[1] * h) - 6)), cv2.FONT_HERSHEY_SIMPLEX,
                            0.6 * s, c, max(1, int(2 * s)), cv2.LINE_AA)
            msg = x["answer"][:110]
            (tw, th_), _ = cv2.getTextSize(msg, cv2.FONT_HERSHEY_SIMPLEX, 0.6 * s, max(1, int(s)))
            cv2.rectangle(img, (int(10 * s), y - th_ - int(10 * s)), (int(10 * s) + tw + int(16 * s), y + int(6 * s)),
                          (20, 20, 20), -1)
            cv2.rectangle(img, (int(10 * s), y - th_ - int(10 * s)), (int(16 * s), y + int(6 * s)), c, -1)
            cv2.putText(img, msg, (int(22 * s), y), cv2.FONT_HERSHEY_SIMPLEX, 0.6 * s, (240, 240, 240),
                        max(1, int(s)), cv2.LINE_AA)
            y -= th_ + int(22 * s)
        return img


def render_at(cam: dict[str, Any], frame: np.ndarray, t: float, results: list[dict[str, Any]],
              osd_time: Any = None) -> np.ndarray:
    """Overlay for clip playback: what the live tile showed at video time t, rebuilt from a finished run's
    results. Read-only: nothing is fired, nothing is reset (the clip player must never change records)."""
    p = ScriptedPipeline(cam)
    p.osd_time = osd_time
    for r in sorted(results, key=lambda r: r.get("t", 0)):
        if r.get("t", 0) > t or "event" not in r:
            continue
        ev = r["event"]
        tid = ev.get("track")
        color = r.get("color") or ("alert" if r.get("status") in ("needs_human", "unmatched") else "ok")
        text = r.get("text") or ev.get("label") or ""
        if tid in p.tracks:
            p.track_state[tid] = {"color": color, "text": text}
        p.shown.append({"until": r["t"] + float(ev.get("show_s", 5)), "text": text, "answer": r.get("answer") or "",
                        "color": color, "box": None if tid in p.tracks else ev.get("box")})
    return p._draw(frame.copy(), t)


def _box_tag(img: np.ndarray, b: list[float], text: str, c: tuple[int, int, int], s: float, below: bool = False) -> None:
    """Detection-style box: outline plus a filled tag with the label above it (or below, for crowded shelves)."""
    h, w = img.shape[:2]
    x1, y1, x2, y2 = int(b[0] * w), int(b[1] * h), int(b[2] * w), int(b[3] * h)
    th = max(2, int(2.5 * s))
    cv2.rectangle(img, (x1, y1), (x2, y2), c, th, cv2.LINE_AA)
    if not text:
        return
    fs, ft = 0.55 * s, max(1, int(1.4 * s))
    (tw, tht), base = cv2.getTextSize(text, cv2.FONT_HERSHEY_SIMPLEX, fs, ft)
    pad = int(5 * s)
    ty = y1 - tht - 2 * pad if y1 - tht - 2 * pad >= 0 else y1
    if below:
        ty = min(y2, h - tht - 2 * pad)
    tx = min(max(0, x1 - th // 2), w - tw - 2 * pad)
    cv2.rectangle(img, (tx, ty), (tx + tw + 2 * pad, ty + tht + 2 * pad), c, -1)
    ink = (20, 20, 20) if sum(c) > 450 else (255, 255, 255)
    cv2.putText(img, text, (tx + pad, ty + tht + pad - 1), cv2.FONT_HERSHEY_SIMPLEX, fs, ink, ft, cv2.LINE_AA)


def _raised_alert(e: Envelope) -> bool:
    d = e.data or {}
    return d.get("rule") in ("wrong_floor", "wrong_shelf") or e.status in ("needs_human", "unmatched") or \
        any(k in (e.answer or "") for k in ("wrong", "short", "Stop install", "Redirect", "Unexpected", "does not match"))
