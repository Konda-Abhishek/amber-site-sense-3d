"""Carton rules (§8.4-8.6): wrong floor, wrong shelf, put-away confirmed, not arrived, unknown codes,
location confidence."""
from __future__ import annotations

import logging
import math
import time
from dataclasses import dataclass
from datetime import timedelta
from typing import Any

from sqlmodel import select

from app import clock, devices
from app.alerts import routing, service as alerts
from app.db import session, write_lock
from app.envelope import Envelope, env
from app.models import Camera, Carton, Shelf, Sighting, UnknownCode
from app.settings import S
from app.vision import crops, live_positions

log = logging.getLogger("cartons")
TEXT_FACTOR = 0.85  # a shelf known from its printed name is less sure than one known from its marker
FLOOR_KINDS = {"hoist", "floor_entrance", "aisle", "room"}


@dataclass
class CartonObservation:
    code: str
    camera_id: str
    source: str = "cctv"             # cctv | phone | glasses | map (a person confirming a shelf on the map)
    shelf_id: str | None = None
    direction: str | None = None     # in | out | None (unknown)
    resting: bool = False
    read_count: int = 1
    snapshot_path: str | None = None
    video_offset_s: float | None = None
    bbox: list[float] | None = None
    track_id: int | None = None
    level: int | None = None         # phone/glasses may pass a level (e.g. from a scanned shelf marker)
    shelf_by: str = "aruco"          # aruco | text: how the camera knew the shelf
    quality: float | None = None     # confidence a camera worked out from its own pictures (app/vision/confidence.py)
    quality_factors: dict[str, Any] | None = None
    cam_kind: str | None = None      # feeds with no Camera row (Shared Perception phones) say what they are


def read_quality(resting: bool, reads: int, cam_kind: str | None, source: str | None = None) -> float:
    if source == "map" or (cam_kind == "aisle" and resting and reads >= 2):
        return 1.0
    if cam_kind in ("hoist", "floor_entrance"):
        return 0.6
    return 0.8


def location_confidence(quality: float | None, last_seen_at: Any) -> float:
    if not quality or not last_seen_at:
        return 0.0
    age_min = max(0.0, (clock.now() - last_seen_at).total_seconds() / 60)
    return round(quality * math.exp(-age_min / float(S("location.half_life_minutes", 240))), 3)


def carton_sources(c: Carton) -> list[dict[str, Any]]:
    return [{"type": "po_line", "id": f"{c.po_number}#{c.po_line}", "ref": f"{c.part_number} {c.item_name}"},
            {"type": "delivery", "id": c.delivery_id, "ref": "delivery record (mock Kaya)"},
            {"type": "carton_label", "id": c.label_code, "ref": f"dest {c.dest_shelf_id or 'L' + str(c.dest_level)}"}]


def handle(obs: CartonObservation) -> Envelope:
    e = _handle(obs)
    d = e.data or {}
    item = obs.code.split(":")[-1]
    if e.status == "unmatched":
        status = "unmatched"
    else:
        status = {"wrong_floor": "misplaced", "wrong_shelf": "misplaced"}.get(d.get("rule"), d.get("status"))
        if obs.resting and obs.shelf_id:
            live_positions.settle(item)  # it has a shelf now: the rack slot is its position
    level = d.get("seen_level")
    live_positions.sighting("carton", item, obs.camera_id,
                            obs.shelf_id or (f"L{level}" if level is not None else None), status, obs.video_offset_s)
    return e


def _handle(obs: CartonObservation) -> Envelope:
    t0 = time.perf_counter()
    now = clock.now()
    with session() as s:
        c = s.exec(select(Carton).where(Carton.label_code == obs.code)).first()
        cam = s.get(Camera, obs.camera_id)
    if c is None:
        _log_unknown(obs.code, obs.camera_id)
        return env("unmatched", f"Code {obs.code} is not in any delivery record.", confidence=0.0,
                   human_action="Check the label against the delivery paperwork; do not put it away until matched.",
                   data={"code": obs.code}, sources=[{"type": "camera_frame", "id": obs.camera_id,
                                                      "timestamp": clock.iso(now)}], started=t0)
    kind = cam.kind if cam else (obs.cam_kind or ("pov" if obs.source in ("phone", "glasses") else None))
    level = obs.level if obs.level is not None else (cam.level if cam and kind in FLOOR_KINDS else None)
    shelf_level = None
    if obs.shelf_id:
        with session() as s:
            sh = s.get(Shelf, obs.shelf_id)
            shelf_level = sh.level if sh else None
        level = shelf_level if shelf_level is not None else level
    q = obs.quality if obs.quality is not None else read_quality(obs.resting, obs.read_count, kind, obs.source)
    by_text = bool(obs.shelf_id) and obs.shelf_by == "text"
    read_q = q
    if by_text:
        q = round(q * TEXT_FACTOR, 3)
    readers = ["wechat_qrcode", "rapidocr(onnx)" if by_text else "aruco"]
    why = obs.quality_factors or {"read_quality": read_q}
    cam_src: dict[str, Any] = {"type": "camera_frame", "id": obs.camera_id, "timestamp": clock.iso(now)}
    if obs.snapshot_path:
        cam_src["snapshot_url"] = crops.url(obs.snapshot_path)
    if obs.video_offset_s is not None:
        cam_src["offset_s"] = round(obs.video_offset_s, 2)

    with write_lock, session() as s:
        prev = list(s.exec(select(Sighting).where(Sighting.carton_id == c.id, Sighting.camera_id == obs.camera_id)
                           .order_by(Sighting.id.desc())).all())
        s.add(Sighting(carton_id=c.id, camera_id=obs.camera_id, source=obs.source, level=level, shelf_id=obs.shelf_id,
                       direction=obs.direction, seen_at=now, snapshot_path=obs.snapshot_path,
                       video_offset_s=obs.video_offset_s, bbox=obs.bbox or [], track_id=obs.track_id,
                       read_count=obs.read_count, resting=obs.resting))
        cc = s.get(Carton, c.id)
        if not (obs.direction == "out"):
            cc.last_seen_at = now
            cc.last_seen_camera_id = obs.camera_id
            cc.last_seen_level = level if level is not None else cc.last_seen_level
            if obs.shelf_id:
                cc.last_seen_shelf_id = obs.shelf_id
            elif kind in ("hoist", "floor_entrance"):
                cc.last_seen_shelf_id = None
            if obs.snapshot_path:
                cc.last_snapshot = obs.snapshot_path
            cc.last_read_quality = q
            cc.location_confidence = round(q, 3)
            if cc.status in ("expected", "received") and kind in FLOOR_KINDS:
                cc.status = "in_transit"
        s.add(cc)
        s.commit()
        s.refresh(cc)
        c = cc

    base_sources = carton_sources(c) + [cam_src]
    item = f"{c.label_code.split(':')[1]} ({c.item_name})"
    data: dict[str, Any] = {"carton": c.label_code, "item": c.item_name, "dest_level": c.dest_level,
                            "dest_shelf": c.dest_shelf_id, "seen_level": level, "seen_shelf": obs.shelf_id,
                            "camera_id": obs.camera_id, "direction": obs.direction, "status": c.status}
    if obs.shelf_id and obs.source != "map":
        data["shelf_by"] = obs.shelf_by

    # ---- wrong floor -------------------------------------------------------------------------
    if kind in FLOOR_KINDS and level is not None and level != c.dest_level and obs.direction != "out":
        trigger = obs.direction == "in"
        if obs.direction is None:
            gap = float(S("cartons.wrong_floor_unknown_gap_s", 30))
            trigger = any(p.level == level and (now - p.seen_at).total_seconds() >= gap for p in prev)
        if trigger:
            msg = (f"{item} is on Level {level} ({cam.name if cam else obs.camera_id}). "
                   f"It belongs on Level {c.dest_level}{', shelf ' + c.dest_shelf_id if c.dest_shelf_id else ''}.")
            e = env("ok", msg, data={**data, "rule": "wrong_floor"}, confidence=q, sources=base_sources,
                    factors={**why, "direction": obs.direction or "unknown(2 sightings)"}, started=t0,
                    models=["wechat_qrcode", "aruco"])
            with write_lock, session() as s:
                cc = s.get(Carton, c.id)
                cc.status = "misplaced"
                s.add(cc)
                s.commit()
            alerts.raise_alert("wrong_floor", msg, envelope=e, carton_id=c.id, camera_id=obs.camera_id,
                               zone_ids=[routing.zone_for_level(level), routing.zone_for_level(c.dest_level)],
                               snapshot_path=obs.snapshot_path)
            return e

    # ---- shelf rules (aisle camera or a person confirming on the map, resting, shelf known) -------
    if (kind == "aisle" or obs.source == "map") and obs.resting and obs.shelf_id:
        if c.dest_shelf_id and obs.shelf_id != c.dest_shelf_id:
            msg = f"{item} is resting on {obs.shelf_id}. It belongs on {c.dest_shelf_id}. Move it."
            e = env("ok", msg, data={**data, "rule": "wrong_shelf"}, confidence=q, sources=base_sources,
                    factors={**({"reads": obs.read_count} | why)} | ({"shelf_text": TEXT_FACTOR} if by_text else {}),
                    started=t0, models=readers)
            with write_lock, session() as s:
                cc = s.get(Carton, c.id)
                was = cc.status
                cc.status = "misplaced"
                s.add(cc)
                s.commit()
            secs = int(S("lights.wrong_shelf_seconds", 20))
            a = alerts.raise_alert("wrong_shelf", msg, envelope=e, carton_id=c.id, camera_id=obs.camera_id,
                                   zone_ids=[routing.zone_for_level(level)], snapshot_path=obs.snapshot_path)
            if a.count == 1:
                devices.queue_for_shelf(obs.shelf_id, "blink_red", secs, reason=f"wrong shelf: {item}")
                devices.queue_for_shelf(c.dest_shelf_id, "blink", secs, reason=f"put {item} here")
            return e
        if c.dest_shelf_id and obs.shelf_id == c.dest_shelf_id:
            already = c.status == "stored"
            with write_lock, session() as s:
                cc = s.get(Carton, c.id)
                cc.status = "stored"
                s.add(cc)
                s.commit()
            note = f"auto-resolved: seen on {obs.shelf_id} at {clock.hhmm(now)}"
            resolved = alerts.auto_resolve_carton(c.id, ("wrong_floor", "wrong_shelf", "carton_not_arrived"), note)
            if not already:
                devices.queue_for_shelf(obs.shelf_id, "ack", 2, reason=f"{item} stored")
                log.info("PUT-AWAY %s on %s (resolved %s)", c.label_code, obs.shelf_id, resolved)
            return env("ok", f"{item} stored on {obs.shelf_id} (correct shelf).",
                       data={**data, "rule": "put_away_confirmed", "status": "stored", "auto_resolved": resolved},
                       confidence=q, sources=base_sources, started=t0, models=readers,
                       factors={**why} | ({"shelf_text": TEXT_FACTOR} if by_text else {}))

    if kind in FLOOR_KINDS and level == c.dest_level and obs.direction != "out":
        alerts.auto_resolve_carton(c.id, ("wrong_floor", "carton_not_arrived"),
                                   f"auto-resolved: seen on Level {level} at {clock.hhmm(now)}")
    return env("ok", f"{item} seen by {cam.name if cam else obs.camera_id}"
                     f"{' on ' + obs.shelf_id if obs.shelf_id else ''}.", data={**data, "rule": "sighting"},
               confidence=q, sources=base_sources, started=t0, models=["wechat_qrcode"], factors=why)


def _log_unknown(code: str, camera_id: str) -> None:
    now = clock.now()
    with write_lock, session() as s:
        u = s.exec(select(UnknownCode).where(UnknownCode.code == code)).first()
        if u:
            u.count += 1
            u.last_seen = now
        else:
            u = UnknownCode(code=code, camera_id=camera_id, first_seen=now, last_seen=now)
            log.info("unknown carton code %s at %s (logged, no alert)", code, camera_id)
        s.add(u)
        s.commit()


def check_not_arrived() -> list[Envelope]:
    """Received cartons with no sighting on their destination level within not_arrived_minutes."""
    now = clock.now()
    wait = timedelta(minutes=float(S("cartons.not_arrived_minutes", 240)))
    out: list[Envelope] = []
    with session() as s:
        due = [c for c in s.exec(select(Carton)).all()
               if c.status in ("received", "in_transit", "misplaced") and c.received_at and now - c.received_at > wait]
        cams = list(s.exec(select(Camera)).all())
    from app.rules.vehicles import uptime_fraction

    for c in due:
        with session() as s:
            seen_dest = s.exec(select(Sighting).where(Sighting.carton_id == c.id, Sighting.level == c.dest_level)).first()
        if seen_dest:
            continue
        level_cams = [k for k in cams if k.level == c.dest_level and k.kind in FLOOR_KINDS]
        online = [k for k in level_cams if uptime_fraction(k.id, now - timedelta(minutes=2), now) > 0]
        item = f"{c.label_code.split(':')[1]} ({c.item_name})"
        if not online:
            msg = f"Cannot determine whether {item} reached Level {c.dest_level}: no camera on that level was online."
            e = env("needs_human", msg, confidence=0.3, sources=carton_sources(c),
                    human_action=f"Level {c.dest_level} supervisor: check {c.dest_shelf_id or 'the store'} by hand.",
                    data={"carton": c.label_code, "rule": "cannot_determine"})
            alerts.raise_alert("carton_cannot_determine", msg, envelope=e, carton_id=c.id,
                               zone_ids=[routing.zone_for_level(c.dest_level)])
        else:
            last = f" Last seen {clock.hhmm(c.last_seen_at)} at Level {c.last_seen_level}." if c.last_seen_at else ""
            msg = (f"{item} was received at {clock.hhmm(c.received_at)} but has not been seen on Level "
                   f"{c.dest_level}.{last}")
            e = env("ok", msg, confidence=0.9, sources=carton_sources(c) +
                    [{"type": "camera_uptime", "id": ",".join(k.id for k in online), "ref": "level cameras online"}],
                    data={"carton": c.label_code, "rule": "carton_not_arrived"})
            alerts.raise_alert("carton_not_arrived", msg, envelope=e, carton_id=c.id,
                               zone_ids=[routing.zone_for_level(c.dest_level)])
        out.append(e)
    return out
