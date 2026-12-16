"""Per-camera, per-frame pipeline (§8.1 for cartons, §7.2 for gates).

    p = CameraPipeline(camera_dict)
    annotated, events = p.process(frame, t_s)      # t_s = seconds since start of the source

`events` is a list of dicts (reads, sightings, rule envelopes) for logs / the offline harness.
People are never detected: the detector has no person class, and nothing is stored except crops."""
from __future__ import annotations

import logging
import time
from collections import Counter
from dataclasses import dataclass, field
from typing import Any

import cv2
import numpy as np
from sqlmodel import select

from app import clock
from app.alerts import routing, service as alerts
from app.db import session
from app.envelope import env
from app.models import Carton, Room, Shelf
from app.rules import cartons as carton_rules
from app.rules import vehicles as vehicle_rules
from app.settings import S
from app.vision import annotate, anpr, confidence, crops, detector as det_mod, linecross, live_positions, markers, qr, shelftext

log = logging.getLogger("pipeline")


@dataclass
class TrackState:
    track_id: int
    bbox: tuple[float, float, float, float]
    history: list[tuple[float, float, float]] = field(default_factory=list)  # (t, cx, cy)
    reads: list[str] = field(default_factory=list)
    code: str | None = None
    last_seen_t: float = 0.0
    qr_tries: int = 0
    resting_tries: int = 0
    unidentified_flagged: bool = False
    last_emit_t: float = -1e9
    last_emit_key: tuple[Any, ...] | None = None
    shelf_id: str | None = None
    resting: bool = False
    shelf_by: str = "aruco"          # aruco | text (the printed shelf name, when no marker is in view)
    text_reads: list[tuple[float, str, float, float]] = field(default_factory=list)  # (t, shelf, box cx, box cy)
    text_try_t: float = -1e9
    looks: list[tuple[float, float]] = field(default_factory=list)        # (t, how clearly the code was read; 0 = missed)
    shelf_looks: list[tuple[float, float]] = field(default_factory=list)  # (t, 1 = the shelf marker was seen too)


@dataclass
class CodeTrack:
    """QR-only 'track' keyed by the code itself (hoist / floor-entrance / room / pov cameras)."""
    code: str
    first: tuple[float, float, float]
    last: tuple[float, float, float]
    bbox: tuple[float, float, float, float]
    reads: int = 1
    direction: str | None = None
    emitted: bool = False
    snapshot: str | None = None
    looks: list[tuple[float, float]] = field(default_factory=list)  # (t, how clearly it was read; 0 = missed)
    tracker: Any = None              # CSRT box tracker, re-anchored on every QR read, between reads
    t_qr: float = 0.0                # video time of the last QR read


@dataclass
class VehicleAgg:
    start_t: float
    last_t: float
    plates: list[tuple[str, float, tuple[int, int, int, int], np.ndarray]] = field(default_factory=list)
    passes: list[str] = field(default_factory=list)
    centers: list[tuple[float, float, float]] = field(default_factory=list)


def _plain_box(b: tuple[float, float, float, float], labelled: list[tuple[float, float, float, float]], mk: list[markers.Marker],
               w: int, h: int) -> bool:
    """A box-coloured shape that can be one unlabelled box: not a shelf beam, and nothing with a code or marker on it."""
    x1, y1, x2, y2 = b
    if not 0.4 < (x2 - x1) / max(1.0, y2 - y1) < 2.6 or x1 <= 2 or y1 <= 2 or x2 >= w - 2 or y2 >= h - 2:
        return False  # too long or too thin, or cut off by the edge of the picture
    if any(x1 <= m.center[0] <= x2 and y1 <= m.center[1] <= y2 for m in mk):
        return False
    # on or right beside a labelled box at the same height: part of that load, which its label covers
    return not any(min(x2, q[2]) - max(x1, q[0]) > -0.5 * (q[2] - q[0]) and min(y2, q[3]) > max(y1, q[1]) for q in labelled)


class CameraPipeline:
    def __init__(self, cam: dict[str, Any], detector_kind: str | None = None) -> None:
        self.cam = cam
        self.id: str = cam["id"]
        self.kind: str = cam["kind"]
        self.level = cam.get("level")
        self.line = cam.get("line") or []
        self.in_dir = cam.get("in_direction")
        self.frame_i = 0
        self.detector = det_mod.make(detector_kind) if self.kind == "aisle" else det_mod.Detector()
        self.tracks: dict[int, TrackState] = {}
        self.code_tracks: dict[str, CodeTrack] = {}
        self.vehicle: VehicleAgg | None = None
        self.count_strikes: dict[str, int] = {}
        self.last_count_t = 0.0
        self.room_seen: dict[int, float] = {}
        self.equip_seen: dict[str, float] = {}
        self.pov_codes: dict[str, float] = {}
        self.pov_looks: dict[str, list[tuple[float, float]]] = {}
        self.pov_counted = False
        self.room_done: set[str] = set()
        self.equip_looks: dict[str, list[tuple[float, float]]] = {}
        self.code_ids: dict[str, int] = {}  # box code -> track id
        self.latency_ms: list[float] = []
        self.qr_attempts = 0
        self.qr_reads = 0
        self._qr_shape: Any = None  # QR shape check for the box tracker (see _follow)
        self.stats: Counter[str] = Counter()
        with session() as s:
            self.shelf_by_marker = {sh.marker_id: sh.id for sh in s.exec(select(Shelf)).all()}
            self.room_by_marker = {r.marker_id: r.id for r in s.exec(select(Room)).all()}
        self.shelf_ids = {x for x in self.shelf_by_marker.values()}
        self.text_t = -1e9
        self.models = ["wechat_qrcode", "aruco"]
        if self.kind == "aisle":
            self.models.append(self.detector.name)
        if self.kind == "gate":
            self.models += anpr.models() or ["anpr-off"]

    # ------------------------------------------------------------------------------------------
    def process(self, frame: np.ndarray, t: float) -> tuple[np.ndarray, list[dict[str, Any]]]:
        t0 = time.perf_counter()
        self.frame_i += 1
        events: list[dict[str, Any]] = []
        vis = frame.copy()
        if self.kind == "gate":
            events += self._gate(frame, vis, t)
        elif self.kind == "aisle":
            events += self._aisle(frame, vis, t)
        else:
            events += self._qr_only(frame, vis, t)
        if self.line:
            annotate.line(vis, self.line)
        dt = (time.perf_counter() - t0) * 1000
        self.latency_ms.append(dt)
        annotate.header(vis, f"{self.id}  L{self.level}  {self.kind}  {dt:.0f} ms  {clock.hhmm(clock.now())}")
        return vis, events

    def _feed_ctx(self) -> dict[str, Any]:
        """Shared Perception phones have no Camera row, so hand the rules their kind and level directly."""
        return {"cam_kind": self.kind, "level": self.level} if self.id.startswith("SHARED-") else {}

    def flush(self, t: float) -> list[dict[str, Any]]:
        """End of stream: finalise any open vehicle and unfinished code tracks."""
        ev: list[dict[str, Any]] = []
        if self.vehicle:
            ev += self._finish_vehicle(t)
        for ct in list(self.code_tracks.values()):
            ev += self._finish_code_track(ct, t)
        self.code_tracks.clear()
        return ev

    def finish_count(self) -> list[dict[str, Any]]:
        """The receiver's recording is over: save which boxes of the delivery it showed. The delivery is the one most of
        the boxes belong to; when that is not clear, nothing is saved. Only call this after a whole recording: half of
        one would report boxes as missing that were simply not filmed yet."""
        if self.kind != "pov" or self.pov_counted or not self.pov_codes:
            return []
        from app.services import deliveries

        with session() as s:
            rows = s.exec(select(Carton).where(Carton.label_code.in_(list(self.pov_codes)))).all()
        top = Counter(c.delivery_id for c in rows if c.delivery_id).most_common(2)
        if not top or (len(top) == 2 and top[0][1] == top[1][1]):
            return []
        self.pov_counted = True
        # as sure as the box that was read worst
        q, why = min((confidence.box(self.pov_looks[c], None, True, True) for c in self.pov_codes), key=lambda x: x[0])
        src = str(self.cam.get("source") or "")
        e = deliveries.pod_from_codes(top[0][0], [{"code": c, "offset_s": t} for c, t in self.pov_codes.items()],
                                      clip_path=f"../../{src}" if src.startswith("videos/") else None, source="glasses",
                                      confidence=q, factors=why, models=["wechat_qrcode"])
        return [{"kind": "delivery_count", "delivery": top[0][0], "t": max(self.pov_codes.values()), "envelope": e.model_dump()}]

    # ---- gate -----------------------------------------------------------------------------------
    def _gate(self, frame: np.ndarray, vis: np.ndarray, t: float) -> list[dict[str, Any]]:
        ev: list[dict[str, Any]] = []
        self.qr_attempts += 1
        passes = qr.decode(frame, qr.PASS_RE)
        if passes:
            self.qr_reads += 1
        plates = anpr.read(frame)
        for p in passes:
            annotate.box(vis, p.bbox, annotate.BLUE, p.text)
        for pr in plates:
            annotate.box(vis, pr.bbox, annotate.AMBER, f"{pr.text} {pr.conf:.2f}")
        if passes or plates:
            if self.vehicle is None:
                self.vehicle = VehicleAgg(start_t=t, last_t=t)
            v = self.vehicle
            v.last_t = t
            v.passes += [p.text for p in passes]
            for pr in plates:
                v.plates.append((pr.text, pr.conf, pr.bbox, pr.crop))
                x1, y1, x2, y2 = pr.bbox
                v.centers.append((t, (x1 + x2) / 2, (y1 + y2) / 2))
            ev.append({"kind": "gate_read", "t": round(t, 2), "plates": [(p.text, round(p.conf, 3)) for p in plates],
                       "passes": [p.text for p in passes]})
        elif self.vehicle and t - self.vehicle.last_t >= 1.5:
            ev += self._finish_vehicle(t)
        if self.vehicle and t - self.vehicle.start_t >= 20:
            ev += self._finish_vehicle(t)
        return ev

    def _finish_vehicle(self, t: float) -> list[dict[str, Any]]:
        v, self.vehicle = self.vehicle, None
        if v is None:
            return []
        from app.plates import valid_format

        texts = [p[0] for p in v.plates]
        valid = [x for x in texts if valid_format(x)] or texts
        plate_text, frames, conf, crop = None, 0, 0.0, None
        if valid:
            plate_text, frames = Counter(valid).most_common(1)[0]
            agreeing = [p for p in v.plates if p[0] == plate_text]
            conf = float(np.mean([p[1] for p in agreeing]))
            crop = max(agreeing, key=lambda p: p[1])[3]
        pass_code = Counter(v.passes).most_common(1)[0][0] if v.passes else None
        direction = "in"
        if self.in_dir and len(v.centers) >= 2 and frames:
            w = self.cam.get("_w", 1280)
            dx = v.centers[-1][1] - v.centers[0][1]
            dy = v.centers[-1][2] - v.centers[0][2]
            if abs(dx) > 0.15 * w or abs(dy) > 0.15 * self.cam.get("_h", 720):
                fwd = {"left_to_right": dx > 0, "right_to_left": dx < 0, "top_to_bottom": dy > 0,
                       "bottom_to_top": dy < 0}.get(self.in_dir, True)
                direction = "in" if fwd else "out"
        obs = vehicle_rules.VehicleObservation(
            camera_id=self.id, gate_id=self.cam.get("gate_id") or "", plate_text=plate_text, ocr_mean=conf,
            frames=frames, pass_code=pass_code, pass_reads=len(v.passes), direction=direction, plate_crop=crop,
            video_offset_s=round(v.start_t, 2), models=list(self.models))
        e = vehicle_rules.handle_observation(obs)
        self.stats["vehicles"] += 1
        self.stats[f"vehicle_{e.status}"] += 1
        log.info("[%s] vehicle plate=%s pass=%s frames=%d conf=%.2f -> %s: %s", self.id, plate_text, pass_code,
                 frames, conf, e.status, e.answer)
        return [{"kind": "vehicle", "t": round(t, 2), "plate_voted": plate_text if e.status != "unmatched" else None,
                 "pass": pass_code, "frames": frames, "ocr_mean": round(conf, 3), "envelope": e.model_dump()}]

    # ---- aisle (detector + tracks + shelves) ------------------------------------------------------
    def _aisle(self, frame: np.ndarray, vis: np.ndarray, t: float) -> list[dict[str, Any]]:
        ev: list[dict[str, Any]] = []
        h, w = frame.shape[:2]
        mk = markers.detect(frame)
        for m in mk:
            cv2.polylines(vis, [m.corners.astype(int)], True, annotate.BLUE, 2)
        bind_ttl = float(S("cartons.bind_ttl_s", 10))
        seen_ids: set[int] = set()
        # 1. Labelled boxes: followed by their QR code. Where the code is decides the shelf, never the box's colour, so an
        #    orange beam or a wooden table behind the box cannot pull it to another shelf.
        self.qr_attempts += 1
        reads = {r.text: r for r in qr.decode_wide(frame, qr.CARTON_RE)}
        for code, tid in self.code_ids.items():  # a closer look where a known code was missed in the full picture
            ts = self.tracks.get(tid)
            if code not in reads and ts and t - ts.last_seen_t < 2.0:
                near = [r for r in qr.decode_crop(frame, crops.pad_box(ts.bbox, frame.shape, 0.4), qr.CARTON_RE) if r.text == code]
                if near:
                    reads[code] = near[0]
        self.qr_reads += bool(reads)
        for code, r in reads.items():
            tid = self.code_ids.setdefault(code, 100000 + len(self.code_ids) + 1)
            ts = self.tracks.get(tid) or TrackState(tid, r.bbox)
            self.tracks[tid] = ts
            x1, y1, x2, y2 = r.bbox
            qw, qh = x2 - x1, y2 - y1
            ts.bbox = (max(0.0, x1 - 0.3 * qw), max(0.0, y1 - 0.3 * qh), min(w, x2 + 0.3 * qw), min(h, y2 + 0.4 * qh))
            ts.last_seen_t = t
            ts.looks.append((t, confidence.clarity(frame, r.poly)))
            ts.reads = (ts.reads + [code])[-50:]
            self._maybe_bind(ts)
            self._move(ts, (x1 + x2) / 2, (y1 + y2) / 2, t, w)
            sm = markers.shelf_for_code(r.bbox, mk)
            ts.shelf_looks.append((t, 1.0 if sm else 0.0))
            self._shelf_from_marker(ts, sm)
            seen_ids.add(tid)
        for code, tid in self.code_ids.items():  # in view a moment ago but not read in this picture
            ts = self.tracks.get(tid)
            if ts and code not in reads and t - ts.last_seen_t < 1.0:
                ts.looks.append((t, 0.0))
                seen_ids.add(tid)
        for tid in self.code_ids.values():
            if ts := self.tracks.get(tid):
                ts.looks = [x for x in ts.looks if t - x[0] <= confidence.WINDOW_S]
                ts.shelf_looks = [x for x in ts.shelf_looks if t - x[0] <= confidence.WINDOW_S]
        # 2. Boxes without a label: the colour detector, but only for shapes that hold no code and no shelf marker.
        known = [self.tracks[i].bbox for i in seen_ids]
        for d in self.detector.detect(frame):
            if d.track_id is None or d.fill < 0.75 or not _plain_box(d.bbox, known, mk, w, h):
                continue
            seen_ids.add(d.track_id)
            ts = self.tracks.get(d.track_id) or TrackState(d.track_id, d.bbox)
            self.tracks[d.track_id] = ts
            ts.bbox, ts.last_seen_t = d.bbox, t
            self._move(ts, (d.bbox[0] + d.bbox[2]) / 2, (d.bbox[1] + d.bbox[3]) / 2, t, w)
            self._shelf_from_marker(ts, markers.shelf_for_box(d.bbox, mk))
            ts.qr_tries += 1
        self._shelf_from_text(frame, seen_ids, t)
        # emit sightings / unidentified
        for tid in list(self.tracks):
            ts = self.tracks[tid]
            if tid not in seen_ids:
                if t - ts.last_seen_t > bind_ttl:
                    del self.tracks[tid]
                continue
            color, label = annotate.GREY, ""
            box = [ts.bbox[0] / w, ts.bbox[1] / h, ts.bbox[2] / w, ts.bbox[3] / h]
            if ts.code:
                if not (ts.resting and ts.shelf_id):
                    live_positions.track(self.cam, ts.code.split(":")[-1], box, t)
                ev += self._emit_aisle(ts, frame, t)
                with session() as s:
                    c = s.exec(select(Carton).where(Carton.label_code == ts.code)).first()
                ok = c is not None and ts.shelf_id is not None and c.dest_shelf_id == ts.shelf_id
                bad = c is not None and ts.shelf_id is not None and c.dest_shelf_id != ts.shelf_id
                color = annotate.GREEN if ok else annotate.RED if bad else annotate.GREY
                label = f"{ts.code.split(':')[1]} {ts.shelf_id or '?'}{' (text)' if ts.shelf_id and ts.shelf_by == 'text' else ''}{' rest' if ts.resting else ''}"
            else:
                if ts.resting:
                    ts.resting_tries += 1
                color, label = annotate.AMBER, f"unidentified{' rest' if ts.resting else ''}"
                if (ts.resting and ts.resting_tries >= int(S("cartons.unidentified_tries", 6))
                        and not ts.unidentified_flagged and ts.shelf_id):
                    ev += self._unidentified(ts, frame, t)
                if ts.unidentified_flagged:
                    live_positions.track(self.cam, f"unlabelled:{self.id}:{tid}", box, t, place=ts.shelf_id,
                                         unlabelled=True)
            annotate.box(vis, ts.bbox, color, label)
        if t - self.last_count_t >= 15:
            self.last_count_t = t
            ev += self._count_check(t)
        return ev

    def _move(self, ts: TrackState, cx: float, cy: float, t: float, w: int) -> None:
        """Where the box is, and whether it has stayed there for `rest_seconds`."""
        rest_s = float(S("cartons.rest_seconds", 120))
        ts.history = [x for x in [*ts.history, (t, cx, cy)] if t - x[0] <= rest_s + 2]
        ts.resting = any(t - x[0] >= rest_s for x in ts.history) and max(
            np.hypot(x[1] - cx, x[2] - cy) for x in ts.history if t - x[0] <= rest_s + 0.01) < float(S("cartons.rest_move_frac", 0.04)) * w

    def _shelf_from_marker(self, ts: TrackState, m: markers.Marker | None) -> None:
        """A marker below the box always wins. Without one, a shelf read as text stays until `_shelf_from_text` says."""
        sid = self.shelf_by_marker.get(m.id) if m else None
        if sid:
            ts.shelf_id, ts.shelf_by, ts.text_reads = sid, "aruco", []
        elif ts.shelf_by == "aruco" and not ts.resting:
            ts.shelf_id = None  # a box that has not moved is still on its shelf when a forklift hides the marker

    def _shelf_from_text(self, frame: np.ndarray, seen_ids: set[int], t: float) -> None:
        """Boxes with a known code but no marker below them: read the printed shelf name instead. One box per second at
        most (text is slow), and the same name must be read twice before it counts."""
        w = frame.shape[1]
        todo = []
        for tid in seen_ids:
            ts = self.tracks[tid]
            if ts.shelf_id and ts.shelf_by == "aruco":
                continue
            cx, cy = (ts.bbox[0] + ts.bbox[2]) / 2, (ts.bbox[1] + ts.bbox[3]) / 2
            # a box that moved is somewhere else: what was read below it no longer counts
            ts.text_reads = [r for r in ts.text_reads if t - r[0] <= 8 and np.hypot(r[2] - cx, r[3] - cy) < 0.06 * w][-3:]
            if ts.code:
                todo.append(ts)
        if todo and t - self.text_t >= 1.0:
            ts = min(todo, key=lambda x: x.text_try_t)
            self.text_t = ts.text_try_t = t
            qrs = qr.decode_wide(frame, qr.CARTON_RE)
            if any(r.text == ts.code for r in qrs):
                blocked = [shelftext.label_zone(r.bbox) for r in qrs]
                blocked += [o.bbox for i, o in self.tracks.items() if i in seen_ids and o is not ts and i < 100000]
                sid = shelftext.below(frame, ts.bbox, blocked, self.shelf_ids, self.level, spare=0.3)
                if sid:
                    ts.text_reads.append((t, sid, (ts.bbox[0] + ts.bbox[2]) / 2, (ts.bbox[1] + ts.bbox[3]) / 2))
        for ts in todo:
            last = [r[1] for r in ts.text_reads[-2:]]
            ts.shelf_id, ts.shelf_by = (last[0], "text") if len(last) == 2 and last[0] == last[1] else (None, "aruco")

    def _maybe_bind(self, ts: TrackState) -> None:
        need = int(S("cartons.bind_reads", 2))
        if len(ts.reads) < need:
            return
        tail = ts.reads[-need:]
        if len(set(tail)) == 1 and tail[0] != ts.code:
            if ts.code:
                log.info("[%s] track %s re-bound %s -> %s", self.id, ts.track_id, ts.code, tail[0])
            ts.code = tail[0]
            ts.last_emit_key = None

    def _emit_aisle(self, ts: TrackState, frame: np.ndarray, t: float) -> list[dict[str, Any]]:
        key = (ts.code, ts.shelf_id, ts.resting)
        every = float(S("cartons.sighting_every_s", 10))
        if key == ts.last_emit_key and t - ts.last_emit_t < every:
            return []
        if not ts.resting and ts.last_emit_key is not None and ts.last_emit_key[0] == ts.code \
                and t - ts.last_emit_t < every:
            return []  # moving: don't spam
        ts.last_emit_key, ts.last_emit_t = key, t
        snap = crops.save_crop(frame, ts.bbox, f"carton_{ts.code.split(':')[1]}")
        q, why = confidence.box(ts.looks, ts.shelf_looks if ts.shelf_by == "aruco" else None, bool(ts.shelf_id), ts.resting)
        obs = carton_rules.CartonObservation(code=ts.code, camera_id=self.id, shelf_id=ts.shelf_id, direction=None,
                                             quality=q, quality_factors=why,
                                             resting=ts.resting, read_count=len(ts.reads), snapshot_path=snap,
                                             shelf_by=ts.shelf_by,
                                             video_offset_s=round(t, 2), bbox=[round(v, 1) for v in ts.bbox],
                                             track_id=ts.track_id, **self._feed_ctx())
        e = carton_rules.handle(obs)
        self.stats["sightings"] += 1
        return [{"kind": "sighting", "t": round(t, 2), "code": ts.code, "shelf": ts.shelf_id, "resting": ts.resting,
                 "track": ts.track_id, "envelope": e.model_dump()}]

    def _unidentified(self, ts: TrackState, frame: np.ndarray, t: float) -> list[dict[str, Any]]:
        ts.unidentified_flagged = True
        snap = crops.save_crop(frame, ts.bbox, "unidentified")
        msg = f"Unlabelled box on {ts.shelf_id}, not in any record. Scan it or label it."
        e = env("needs_human", msg, confidence=0.5, data={"shelf": ts.shelf_id, "track": ts.track_id,
                                                          "qr_tries": ts.qr_tries},
                human_action=f"Zone supervisor: scan or label the box on {ts.shelf_id}.",
                sources=[{"type": "camera_frame", "id": self.id, "timestamp": clock.iso(clock.now()),
                          "snapshot_url": crops.url(snap), "offset_s": round(t, 2)}],
                models=[self.detector.name, "wechat_qrcode", "aruco"])
        with session() as s:
            sh = s.get(Shelf, ts.shelf_id)
        alerts.raise_alert("unidentified_object", msg, envelope=e, camera_id=self.id, snapshot_path=snap,
                           dedup_key=f"unidentified:{self.id}:{ts.shelf_id}:{ts.track_id}",
                           zone_ids=[routing.zone_for_level(sh.level if sh else self.level)])
        live_positions.sighting("unidentified", None, self.id, ts.shelf_id, e.status, t)
        self.stats["unidentified"] += 1
        return [{"kind": "unidentified_object", "t": round(t, 2), "shelf": ts.shelf_id, "envelope": e.model_dump()}]

    def _count_check(self, t: float) -> list[dict[str, Any]]:
        seen: Counter[str] = Counter(ts.shelf_id for ts in self.tracks.values()
                                     if ts.resting and ts.shelf_id and not ts.unidentified_flagged)
        with session() as s:
            recorded: Counter[str] = Counter(
                c.last_seen_shelf_id for c in s.exec(select(Carton)).all()
                if c.last_seen_camera_id == self.id and c.last_seen_shelf_id and c.status in ("stored", "misplaced"))
        ev = []
        for shelf in set(seen) | set(recorded):
            if seen[shelf] != recorded[shelf]:
                self.count_strikes[shelf] = self.count_strikes.get(shelf, 0) + 1
                if self.count_strikes[shelf] == int(S("cartons.count_checks", 2)):
                    msg = (f"Shelf {shelf}: camera sees {seen[shelf]} resting box(es), records say {recorded[shelf]}. "
                           f"Count it.")
                    e = env("needs_human", msg, confidence=0.7, data={"shelf": shelf, "seen": seen[shelf],
                                                                       "recorded": recorded[shelf]},
                            human_action=f"Zone supervisor: count shelf {shelf}.",
                            sources=[{"type": "camera_frame", "id": self.id, "timestamp": clock.iso(clock.now()),
                                      "offset_s": round(t, 2)}])
                    alerts.raise_alert("count_mismatch", msg, envelope=e, camera_id=self.id,
                                       dedup_key=f"count_mismatch:{shelf}", zone_ids=[routing.zone_for_level(self.level)])
                    ev.append({"kind": "count_mismatch", "t": round(t, 2), "shelf": shelf})
            else:
                self.count_strikes[shelf] = 0
        return ev

    # ---- QR-only cameras: hoist / floor_entrance / room / pov --------------------------------------
    def _qr_only(self, frame: np.ndarray, vis: np.ndarray, t: float) -> list[dict[str, Any]]:
        ev: list[dict[str, Any]] = []
        h, w = frame.shape[:2]
        self.qr_attempts += 1
        reads = qr.decode_wide(frame, qr.ANY_RE)
        if reads:
            self.qr_reads += 1
        mk = markers.detect(frame) if self.kind in ("room", "pov") else []
        for m in mk:
            cv2.polylines(vis, [m.corners.astype(int)], True, annotate.BLUE, 3)
            if m.kind == "room":
                self.room_seen[m.id] = t
        read_now = {r.text for r in reads}
        for r in reads:
            cx, cy = (r.bbox[0] + r.bbox[2]) / 2, (r.bbox[1] + r.bbox[3]) / 2
            if r.kind == "equipment":
                self.equip_seen[r.text] = t
                self.equip_looks.setdefault(r.text, []).append((t, confidence.clarity(frame, r.poly)))
                annotate.box(vis, r.bbox, annotate.AMBER, r.text.split(":")[1])
                continue
            if r.kind != "carton":
                continue
            if self.kind == "pov":
                if r.text not in self.pov_codes:
                    self.pov_codes[r.text] = round(t, 2)
                    ev.append({"kind": "pov_code", "t": round(t, 2), "code": r.text})
                self.pov_looks.setdefault(r.text, []).append((t, confidence.clarity(frame, r.poly)))
                annotate.box(vis, r.bbox, annotate.GREEN, r.text.split(":")[1])
                continue
            live_positions.track(self.cam, r.text.split(":")[-1],
                                 [r.bbox[0] / w, r.bbox[1] / h, r.bbox[2] / w, r.bbox[3] / h], t)
            ct = self.code_tracks.get(r.text)
            if ct is None:
                ct = CodeTrack(r.text, (t, cx, cy), (t, cx, cy), r.bbox)
                self.code_tracks[r.text] = ct
                ct.looks.append((t, confidence.clarity(frame, r.poly)))
                big = crops.pad_box(r.bbox, frame.shape, pad=0.6)
                ct.snapshot = crops.save_crop(frame, big, f"carton_{r.text.split(':')[1]}", pad=0.0)
            else:
                ct.looks.append((t, confidence.clarity(frame, r.poly)))
                d = linecross.crossing((ct.last[1], ct.last[2]), (cx, cy), self.line, w, h, self.in_dir)
                if d and ct.direction is None:
                    ct.direction = d
                    ev += self._emit_code_track(ct, t)
                ct.last = (t, cx, cy)
                ct.reads += 1
                ct.bbox = r.bbox
            self._anchor(ct, frame, r.bbox, t)
            annotate.box(vis, r.bbox, annotate.RED if ct.direction == "in" else annotate.GREY,
                         f"{r.text.split(':')[1]} {ct.direction or ''}")
        for code, looks in self.pov_looks.items():
            if code not in read_now and t - max(x for x, c in looks if c > 0) < 1.0:
                looks.append((t, 0.0))  # in view a moment ago, missed in this picture
        ev += self._follow(frame, vis, t, read_now)
        for code, ct in list(self.code_tracks.items()):
            if code not in read_now and t - ct.last[0] < 1.0:
                ct.looks.append((t, 0.0))  # in view a moment ago, missed in this picture
            if t - ct.last[0] > float(S("cartons.bind_ttl_s", 10)):
                ev += self._finish_code_track(ct, t)
                del self.code_tracks[code]
        if self.kind in ("room", "pov"):
            ev += self._room_check(t)
        return ev

    def _anchor(self, ct: CodeTrack, frame: np.ndarray, bbox: tuple[float, float, float, float], t: float) -> None:
        """(Re)start the box tracker on the label just read. The QR is only readable while it faces the camera, so
        between reads the tracker keeps the box (and its line crossing) followed."""
        x1, y1, x2, y2 = crops.pad_box(bbox, frame.shape, pad=0.3)
        if x2 - x1 < 8 or y2 - y1 < 8:
            return
        try:
            tr = cv2.TrackerCSRT_create()
            tr.init(frame, (x1, y1, x2 - x1, y2 - y1))
        except cv2.error:  # pragma: no cover
            log.exception("[%s] tracker init failed", self.id)
            return
        ct.tracker, ct.t_qr = tr, t

    def _follow(self, frame: np.ndarray, vis: np.ndarray, t: float, read_now: set[str]) -> list[dict[str, Any]]:
        """Follow boxes whose QR was not readable in the full frame. The tracker is only trusted while its patch
        still holds that QR: an enlarged crop is decoded first (a read the full-frame scan missed), else the QR's
        shape must still be detectable there. A panning camera (PTZ) makes the tracker slide onto the background,
        and this check drops it on the next frame instead of drawing a box on a wall."""
        ev: list[dict[str, Any]] = []
        h, w = frame.shape[:2]
        hold = float(S("cartons.track_hold_s", 4))
        for code, ct in self.code_tracks.items():
            if code in read_now or ct.tracker is None:
                continue
            if t - ct.t_qr > hold:
                ct.tracker = None
                continue
            try:
                ok, (x, y, bw, bh) = ct.tracker.update(frame)
            except cv2.error:  # pragma: no cover
                ok = False
            if not ok or bw <= 0 or bh <= 0:
                ct.tracker = None
                continue
            x1, y1, x2, y2 = crops.pad_box((x, y, x + bw, y + bh), frame.shape, pad=0.6)
            if x2 - x1 < 8 or y2 - y1 < 8:
                ct.tracker = None
                continue
            big = cv2.resize(frame[y1:y2, x1:x2], None, fx=2, fy=2, interpolation=cv2.INTER_CUBIC)
            self.qr_attempts += 1
            hit = next((r for r in qr.decode(big, qr.ANY_RE) if r.text == code), None)
            if hit:
                self.qr_reads += 1
                ct.reads += 1
                ct.looks.append((t, confidence.clarity(big, hit.poly) if hit.poly is not None else 0.5))
                read_now.add(code)
                box = tuple(float(v) for v in (x1 + hit.bbox[0] / 2, y1 + hit.bbox[1] / 2,
                                               x1 + hit.bbox[2] / 2, y1 + hit.bbox[3] / 2))
                self._anchor(ct, frame, box, t)
                tag = ""
            else:
                if self._qr_shape is None:
                    self._qr_shape = cv2.QRCodeDetector()
                try:
                    found, pts = self._qr_shape.detect(big)
                except cv2.error:  # pragma: no cover
                    found, pts = False, None
                if not found or pts is None:
                    ct.tracker = None  # the label is no longer where the tracker is: stop showing it
                    continue
                q = pts.reshape(-1, 2) / 2
                box = (x1 + float(q[:, 0].min()), y1 + float(q[:, 1].min()), x1 + float(q[:, 0].max()),
                       y1 + float(q[:, 1].max()))
                tag = " (tracking)"
            cx, cy = (box[0] + box[2]) / 2, (box[1] + box[3]) / 2
            d = linecross.crossing((ct.last[1], ct.last[2]), (cx, cy), self.line, w, h, self.in_dir)
            if d and ct.direction is None:
                ct.direction = d
                ev += self._emit_code_track(ct, t)
            ct.last, ct.bbox = (t, cx, cy), box
            if self.kind != "pov":
                live_positions.track(self.cam, code.split(":")[-1], [box[0] / w, box[1] / h, box[2] / w, box[3] / h], t)
            annotate.box(vis, box, annotate.RED if ct.direction == "in" else annotate.GREY,
                         f"{code.split(':')[1]} {ct.direction or ''}{tag}")
        return ev

    def _emit_code_track(self, ct: CodeTrack, t: float) -> list[dict[str, Any]]:
        ct.emitted = True
        q, why = confidence.box(ct.looks, None, False, False, crossed=ct.direction is not None)
        obs = carton_rules.CartonObservation(code=ct.code, camera_id=self.id, direction=ct.direction,
                                             quality=q, quality_factors=why,
                                             read_count=ct.reads, snapshot_path=ct.snapshot,
                                             video_offset_s=round(ct.first[0], 2),
                                             bbox=[round(v, 1) for v in ct.bbox], **self._feed_ctx())
        e = carton_rules.handle(obs)
        self.stats["sightings"] += 1
        return [{"kind": "sighting", "t": round(t, 2), "code": ct.code, "direction": ct.direction,
                 "envelope": e.model_dump()}]

    def _finish_code_track(self, ct: CodeTrack, t: float) -> list[dict[str, Any]]:
        if ct.emitted:
            return []
        return self._emit_code_track(ct, t)  # direction unknown -> rules need 2 sightings 30 s apart

    def _room_check(self, t: float) -> list[dict[str, Any]]:
        from app.services import equipment

        ev = []
        rooms = [m for m, ts in self.room_seen.items() if t - ts <= 5]
        for code, ts in list(self.equip_seen.items()):
            if t - ts > 5 or not rooms:
                continue
            room_id = self.room_by_marker.get(rooms[0])
            if not room_id:
                continue
            key = f"{code}@{room_id}"
            looks = [x for x in self.equip_looks.get(code, []) if t - x[0] <= confidence.WINDOW_S]
            if key in self.room_done or len(looks) < 3:  # one odd picture never stops an installation
                continue
            q, why = confidence.box(looks, None, True, True)
            self.room_done.add(key)
            e = equipment.room_check(code, room_id, confidence=q, factors=why, source={"type": "camera_frame", "id": self.id,
                                                            "timestamp": clock.iso(clock.now()),
                                                            "offset_s": round(t, 2),
                                                            "ref": f"room marker {rooms[0]} + equipment tag"})
            ev.append({"kind": "room_check", "t": round(t, 2), "code": code, "room": room_id,
                       "envelope": e.model_dump()})
        return ev

    # ---- summary ------------------------------------------------------------------------------------
    def summary(self) -> dict[str, Any]:
        lat = self.latency_ms or [0.0]
        return {"camera": self.id, "frames": self.frame_i, "mean_latency_ms": round(float(np.mean(lat)), 1),
                "p95_latency_ms": round(float(np.percentile(lat, 95)), 1),
                "fps_capacity": round(1000 / max(1e-3, float(np.mean(lat))), 1),
                "qr_attempts": self.qr_attempts, "qr_frames_with_read": self.qr_reads,
                "detector": self.detector.name if self.kind == "aisle" else None, **dict(self.stats)}

