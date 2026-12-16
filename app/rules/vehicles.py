"""Gate arrival rules (§7): two-factor match (gate pass QR + plate), arrival/wrong gate/early/not arrived/
cannot determine/unexpected/left without unloading/slot conflict. Never names cargo for an unmatched vehicle."""
from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any

import numpy as np
from sqlmodel import select

from app import clock
from app.alerts import routing, service as alerts
from app.db import session, write_lock
from app.envelope import Envelope, env, gate as gate_status
from app.models import (
    Camera, CameraUptime, Carton, Delivery, DeliveryBooking, Gate, LiftBooking, PurchaseOrder, VehicleRead,
)
from app.plates import best_match, normalise, plate_hash, pretty, weighted_distance
from app.services import lastmile
from app.settings import S
from app.vision import crops, live_positions

log = logging.getLogger("vehicles")
ACTIVE = ("scheduled", "pending_confirm")


@dataclass
class VehicleObservation:
    camera_id: str
    gate_id: str
    plate_text: str | None = None       # voted, normalised read
    ocr_mean: float = 0.0
    frames: int = 0
    pass_code: str | None = None
    pass_reads: int | None = None       # in how many pictures the gate pass QR was read (None: not counted)
    direction: str = "in"
    plate_crop: np.ndarray | None = None  # already cropped plate image (never a full frame)
    video_offset_s: float | None = None
    models: list[str] = field(default_factory=lambda: ["fast-alpr", "wechat_qrcode"])


def _booking_sources(b: DeliveryBooking, s: Any) -> list[dict[str, Any]]:
    src = [{"type": "booking", "id": b.delivery_id,
            "ref": f"Last Mile calendar (mock) {b.id} slot {clock.hhmm(b.slot_start)}-{clock.hhmm(b.slot_end)}"}]
    d = s.get(Delivery, b.delivery_id)
    for po_id in (d.po_ids if d else []):
        po = s.get(PurchaseOrder, po_id)
        for ln in (po.lines if po else []):
            src.append({"type": "po_line", "id": f"{po.po_number}#{ln['line']}",
                        "ref": f"{ln['part_number']} {ln['description']} x{ln['qty']}"})
    return src


def _gate_name(gate_id: str | None, s: Any) -> str:
    g = s.get(Gate, gate_id) if gate_id else None
    return g.name if g else (gate_id or "unknown gate")


def _cargo_line(b: DeliveryBooking, s: Any) -> tuple[str, int, str]:
    cartons = list(s.exec(select(Carton).where(Carton.delivery_id == b.delivery_id)).all())
    d = s.get(Delivery, b.delivery_id)
    from app.models import StorageFacility
    fac = s.get(StorageFacility, d.storage_facility_id) if d and d.storage_facility_id else None
    return b.cargo_summary, len(cartons), fac.name if fac else "laydown"


def candidates(now: datetime | None = None) -> list[DeliveryBooking]:
    now = now or clock.now()
    win = timedelta(minutes=float(S("vehicles.window_minutes", 120)))
    with session() as s:
        rows = s.exec(select(DeliveryBooking)).all()
        return [b for b in rows if b.status in ACTIVE and b.slot_start - win <= now <= b.slot_end + win]


def _publish_sighting(e: Envelope, camera_id: str, gate_id: str | None, offset_s: float | None) -> Envelope:
    d = e.data or {}  # ids only: a plate that matched no booking must not leave through the event stream
    live_positions.sighting("vehicle", d.get("delivery_id") or d.get("booking_id"), camera_id, gate_id or None,
                            d.get("status") or e.status, offset_s)
    return e


def handle_observation(obs: VehicleObservation) -> Envelope:
    return _publish_sighting(_handle_observation(obs), obs.camera_id, obs.gate_id, obs.video_offset_s)


def _handle_observation(obs: VehicleObservation) -> Envelope:
    """Decide what a finished vehicle observation at a gate means and act on it."""
    import time
    t0 = time.perf_counter()
    now = clock.now()
    plate = normalise(obs.plate_text) if obs.plate_text else None
    cam_src = {"type": "camera_frame", "id": obs.camera_id, "timestamp": clock.iso(now)}
    if obs.video_offset_s is not None:
        cam_src = {**cam_src, "offset_s": round(obs.video_offset_s, 2)}

    with session() as s:
        by_pass = None
        if obs.pass_code:
            by_pass = s.exec(select(DeliveryBooking).where(DeliveryBooking.pass_code == obs.pass_code)).first()

    if obs.direction == "out":
        return _handle_exit(obs, plate, by_pass, cam_src, t0)

    factors: dict[str, Any] = {"ocr_mean": round(obs.ocr_mean, 3), "frames_agreeing": obs.frames,
                               "pass_qr": bool(obs.pass_code)}
    booking: DeliveryBooking | None = None
    confidence = 0.0
    reason = ""
    if by_pass is not None:
        if plate:
            d = weighted_distance(plate, by_pass.expected_plate)
            factors["plate_distance"] = d
            if d <= 1.0:
                booking, confidence = by_pass, 1.0
            else:
                reason = f"gate pass {obs.pass_code} and plate read disagree"
        else:
            booking, confidence = by_pass, 0.97
        if booking and booking.status not in ACTIVE:
            # Already processed: merge as a duplicate sighting, no new alert.
            return env("ok", f"{booking.delivery_id} already recorded as {booking.status}.", confidence=confidence,
                       data={"booking_id": booking.id, "duplicate": True}, factors=factors,
                       sources=[{"type": "booking", "id": booking.delivery_id, "ref": "Last Mile calendar (mock)"},
                                cam_src], models=obs.models, started=t0)
    elif obs.pass_code:
        reason = f"gate pass {obs.pass_code} is not in any booking"
    elif plate:
        cands = {b.id: b.expected_plate for b in candidates(now)}
        bid, dist, margin = best_match(plate, cands)
        factors.update({"plate_distance": dist, "match_margin": margin})
        if bid:
            margin_factor = min(1.0, 0.5 + margin / 4.0)
            confidence = obs.ocr_mean * (1 - 0.25 * dist) * min(1.0, obs.frames / 5.0) * margin_factor
            with session() as s:
                booking = s.get(DeliveryBooking, bid)
        else:
            reason = "plate does not match any expected booking (or match is not unique)"
    else:
        reason = "no plate or gate pass could be read"

    status = gate_status(confidence) if booking else "unmatched"
    if booking and by_pass is not None and obs.pass_reads is not None:
        # The pass decides who it is; how sure we are comes from how often it was read and how clear the plate was.
        factors["pass_reads"] = obs.pass_reads
        agree = 0.9 + 0.1 * obs.ocr_mean if plate else 0.9
        confidence = round(min(0.99, (1 - 0.4 ** max(1, obs.pass_reads)) * agree), 3)
    if status == "ok" and booking:
        return _arrive(booking, obs, plate, confidence, factors, cam_src, t0)
    if status == "needs_human" and booking:
        return _needs_confirm(booking, obs, plate, confidence, factors, cam_src, t0)
    return _unexpected(obs, plate, reason or "confidence below threshold", confidence, factors, cam_src, t0)


def _save_read(obs: VehicleObservation, plate: str | None, booking_id: str | None, conf: float, match_status: str,
               keep_text: bool) -> VehicleRead:
    crop_name = None
    if keep_text and obs.plate_crop is not None and obs.plate_crop.size:
        crop_name = crops.save_image(obs.plate_crop, "plate")
    now = clock.now()
    r = VehicleRead(camera_id=obs.camera_id, gate_id=obs.gate_id,
                    plate_text=plate if keep_text else None,
                    plate_hash=plate_hash(plate) if plate else None,
                    pass_code=obs.pass_code if keep_text else None, ocr_conf=round(obs.ocr_mean, 3),
                    frames=obs.frames, direction=obs.direction, booking_id=booking_id,
                    match_confidence=round(conf, 3), match_status=match_status, seen_at=now,
                    plate_crop_path=crop_name, video_offset_s=obs.video_offset_s,
                    expires_at=None if keep_text else now + timedelta(hours=float(S("vehicles.unmatched_ttl_hours", 24))))
    with write_lock, session() as s:
        s.add(r)
        s.commit()
        s.refresh(r)
    return r


def _arrive(b: DeliveryBooking, obs: VehicleObservation, plate: str | None, conf: float, factors: dict,
            cam_src: dict, t0: float, confirmed_by: str | None = None, read: VehicleRead | None = None) -> Envelope:
    now = clock.now()
    read = read or _save_read(obs, plate, b.id, conf, "matched", keep_text=True)
    early = now < b.slot_start - timedelta(minutes=float(S("vehicles.early_minutes", 30)))
    wrong_gate = obs.gate_id != b.expected_gate_id
    with write_lock, session() as s:
        bk = s.get(DeliveryBooking, b.id)
        bk.arrived_at = now
        bk.arrived_gate_id = obs.gate_id
        bk.match_confidence = round(conf, 3)
        bk.plate_crop_path = read.plate_crop_path
        bk.status = "wrong_gate" if wrong_gate else ("early" if early else "arrived")
        d = s.get(Delivery, bk.delivery_id)
        if d:
            d.status = "arrived"
            s.add(d)
        if not wrong_gate:
            for c in s.exec(select(Carton).where(Carton.delivery_id == bk.delivery_id)).all():
                if c.status == "expected":
                    c.status = "received"
                    c.received_at = now
                    s.add(c)
        s.add(bk)
        s.commit()
        s.refresh(bk)
        sources = _booking_sources(bk, s)
        cargo, n_cartons, dest = _cargo_line(bk, s)
        gname = _gate_name(obs.gate_id, s)
        exp_gname = _gate_name(bk.expected_gate_id, s)
        d = s.get(Delivery, bk.delivery_id)
    snap = crops.url(read.plate_crop_path)
    cam = {**cam_src, "snapshot_url": snap} if snap else cam_src
    sources = sources + [cam] + ([{"type": "vehicle_read", "id": f"VR-{read.id}", "ref": f"confirmed by {confirmed_by}"}]
                                 if confirmed_by else [])
    supplier = ""
    with session() as s:
        if d and d.po_ids:
            po = s.get(PurchaseOrder, d.po_ids[0])
            supplier = po.supplier.replace(" (sample)", "") if po else ""
    data = {"booking_id": bk.id, "delivery_id": bk.delivery_id, "plate": pretty(plate or bk.expected_plate),
            "gate_id": obs.gate_id, "expected_gate_id": bk.expected_gate_id, "arrived_at": clock.iso(now),
            "status": bk.status, "cartons": n_cartons, "destination": dest, "read_id": read.id,
            "plate_crop_url": snap, "confirmed_by": confirmed_by}
    plate_s = normalise(plate or bk.expected_plate)
    if wrong_gate:
        why = " (crane access)" if bk.needs_crane else " (hoist access)" if bk.needs_hoist else ""
        msg = (f"{bk.delivery_id} ({plate_s}) is at {gname}. It is booked for {exp_gname}{why}. Redirect.")
        e = env("ok", msg, data=data, confidence=conf, factors=factors, sources=sources, models=obs.models, started=t0)
        alerts.raise_alert("vehicle_wrong_gate", msg, envelope=e, booking_id=bk.id, camera_id=obs.camera_id,
                           zone_ids=[routing.zone_for_gate(obs.gate_id), routing.zone_for_gate(bk.expected_gate_id)],
                           snapshot_path=read.plate_crop_path)
        lastmile.update_booking(bk.id, status="wrong_gate", actual_arrival=clock.iso(now), actual_gate=obs.gate_id,
                                exception=f"arrived at {gname}, booked for {exp_gname}")
        with write_lock, session() as s:
            x = s.get(DeliveryBooking, bk.id)
            x.last_mile_synced_at = clock.now()
            s.add(x)
            s.commit()
        return e
    msg = (f"Vehicle {plate_s} ({bk.delivery_id}{', ' + supplier if supplier else ''}) arrived at {gname} at "
           f"{clock.hhmm(now)} with {n_cartons} cartons: {cargo} -> {dest}.")
    e = env("ok", msg, data=data, confidence=conf, factors=factors, sources=sources, models=obs.models, started=t0)
    with session() as s:
        from app.models import StorageFacility
        fac = s.get(StorageFacility, d.storage_facility_id) if d and d.storage_facility_id else None
    dest_zone = routing.zone_for_level(fac.level) if fac else None
    alerts.raise_alert("vehicle_arrived", msg, envelope=e, booking_id=bk.id, camera_id=obs.camera_id,
                       zone_ids=[routing.zone_for_gate(obs.gate_id), dest_zone], snapshot_path=read.plate_crop_path)
    if early:
        alerts.raise_alert("vehicle_early", f"{bk.delivery_id} arrived early ({clock.hhmm(now)}, slot starts "
                                            f"{clock.hhmm(bk.slot_start)}).", envelope=e, booking_id=bk.id,
                           zone_ids=[routing.zone_for_gate(obs.gate_id)])
    # resolve any pending "confirm this plate" card for this booking
    with session() as s:
        from app.models import Alert
        pend = [a.id for a in s.exec(select(Alert).where(Alert.booking_id == bk.id,
                                                         Alert.type == "vehicle_needs_confirm",
                                                         Alert.status != "resolved")).all()]
    for aid in pend:
        alerts.resolve(aid, confirmed_by or "system",
                       f"confirmed: {'gate pass ' + obs.pass_code if obs.pass_code else 'plate'} matched {bk.delivery_id}")
    lastmile.update_booking(bk.id, status=bk.status, actual_arrival=clock.iso(now), actual_gate=obs.gate_id)
    with write_lock, session() as s:
        x = s.get(DeliveryBooking, bk.id)
        x.last_mile_synced_at = clock.now()
        s.add(x)
        s.commit()
    return e


def _needs_confirm(b: DeliveryBooking, obs: VehicleObservation, plate: str | None, conf: float, factors: dict,
                   cam_src: dict, t0: float) -> Envelope:
    read = _save_read(obs, plate, b.id, conf, "needs_human", keep_text=True)
    with write_lock, session() as s:
        bk = s.get(DeliveryBooking, b.id)
        if bk.status == "scheduled":
            bk.status = "pending_confirm"
            s.add(bk)
            s.commit()
        sources = _booking_sources(bk, s)
        gname = _gate_name(obs.gate_id, s)
    snap = crops.url(read.plate_crop_path)
    sources.append({**cam_src, **({"snapshot_url": snap} if snap else {})})
    q = f"Confirm: is this {b.expected_plate} for {b.delivery_id}? (read '{plate}' at {gname})"
    e = env("needs_human", q, confidence=conf, factors=factors, sources=sources, models=obs.models, started=t0,
            human_action=f"Gate supervisor: compare the plate crop with {b.expected_plate} or scan the driver's gate pass, then tap Confirm match.",
            data={"read_id": read.id, "booking_id": b.id, "delivery_id": b.delivery_id, "plate_read": plate,
                  "expected_plate": b.expected_plate, "gate_id": obs.gate_id, "plate_crop_url": snap})
    alerts.raise_alert("vehicle_needs_confirm", q, envelope=e, booking_id=b.id, camera_id=obs.camera_id,
                       zone_ids=[routing.zone_for_gate(obs.gate_id)], snapshot_path=read.plate_crop_path)
    return e


def _unexpected(obs: VehicleObservation, plate: str | None, reason: str, conf: float, factors: dict,
                cam_src: dict, t0: float) -> Envelope:
    # Not matched to a booking: keep only a hashed plate for 24 h for de-duplication. No text, no crop.
    read = _save_read(obs, plate, None, conf, "unmatched", keep_text=False)
    with session() as s:
        gname = _gate_name(obs.gate_id, s)
    msg = f"Unexpected vehicle at {gname}: {reason}. Not matched to any booking - check paperwork at the gate."
    e = env("unmatched", msg, confidence=min(conf, 0.59), factors=factors,
            sources=[cam_src, {"type": "vehicle_read", "id": f"VR-{read.id}", "ref": "plate stored as hash only"}],
            human_action="Gate supervisor: check the driver's delivery paperwork / gate pass before letting it in.",
            data={"read_id": read.id, "gate_id": obs.gate_id, "plate_stored": False}, models=obs.models, started=t0)
    alerts.raise_alert("unexpected_vehicle", msg, envelope=e, camera_id=obs.camera_id,
                       dedup_key=f"unexpected_vehicle:{read.plate_hash or read.id}",
                       zone_ids=[routing.zone_for_gate(obs.gate_id)])
    return e


def _handle_exit(obs: VehicleObservation, plate: str | None, by_pass: DeliveryBooking | None, cam_src: dict,
                 t0: float) -> Envelope:
    b = by_pass
    if b is None and plate:
        with session() as s:
            arrived = [x for x in s.exec(select(DeliveryBooking)).all() if x.arrived_at and not x.exited_at]
        bid, dist, margin = best_match(plate, {x.id: x.expected_plate for x in arrived})
        b = next((x for x in arrived if x.id == bid), None)
    if b is None:
        return env("unmatched", "Vehicle left; not matched to an arrived booking.", confidence=0.0,
                   sources=[cam_src], human_action="No action unless a delivery is missing.", data={})
    now = clock.now()
    with write_lock, session() as s:
        bk = s.get(DeliveryBooking, b.id)
        bk.exited_at = now
        received = bk.received_at is not None
        if not received:
            bk.status = "left_without_unloading"
        elif bk.status in ("arrived", "early", "unloading"):
            bk.status = "completed"
        s.add(bk)
        s.commit()
        s.refresh(bk)
        sources = _booking_sources(bk, s) + [cam_src]
        gname = _gate_name(obs.gate_id, s)
    dwell = (now - bk.arrived_at).total_seconds() / 60 if bk.arrived_at else None
    lastmile.update_booking(bk.id, status=bk.status, dwell_minutes=dwell)
    data = {"booking_id": bk.id, "delivery_id": bk.delivery_id, "exited_at": clock.iso(now),
            "gate_dwell_minutes": round(dwell, 1) if dwell is not None else None, "status": bk.status}
    if not received:
        msg = f"{bk.delivery_id} left {gname} at {clock.hhmm(now)} before the delivery was received/counted."
        e = env("ok", msg, data=data, confidence=0.95, sources=sources, started=t0)
        alerts.raise_alert("left_without_unloading", msg, envelope=e, booking_id=bk.id, camera_id=obs.camera_id,
                           zone_ids=[routing.zone_for_gate(obs.gate_id)], extra_roles=[routing.zones_cfg()["lead_role"]])
        return e
    return env("ok", f"{bk.delivery_id} left {gname} after {data['gate_dwell_minutes']} min.", data=data,
               confidence=0.95, sources=sources, started=t0)


def confirm_match(read_id: int, delivery_id: str, confirm: bool, actor: str) -> Envelope:
    """Second step of a needs_human plate match (tap on /s or the driver's pass scanned on the supervisor phone)."""
    with session() as s:
        r = s.get(VehicleRead, read_id)
        b = s.exec(select(DeliveryBooking).where(DeliveryBooking.delivery_id == delivery_id)).first()
    if not r or not b:
        return env("unmatched", "Read or delivery not found.", confidence=0.0,
                   human_action="Check the read id and delivery id.", sources=[])
    obs = VehicleObservation(camera_id=r.camera_id, gate_id=r.gate_id, plate_text=r.plate_text, ocr_mean=r.ocr_conf,
                             frames=r.frames)
    cam_src = {"type": "camera_frame", "id": r.camera_id, "timestamp": clock.iso(r.seen_at)}
    if not confirm:
        with write_lock, session() as s:
            rr = s.get(VehicleRead, read_id)
            rr.plate_text, rr.pass_code, rr.booking_id = None, None, None
            rr.match_status = "rejected"
            rr.expires_at = clock.now() + timedelta(hours=24)
            bk = s.get(DeliveryBooking, b.id)
            if bk.status == "pending_confirm":
                bk.status = "scheduled"
                s.add(bk)
            s.add(rr)
            s.commit()
        return env("ok", f"Marked read VR-{read_id} as NOT {delivery_id}; plate text removed.", confidence=1.0,
                   sources=[cam_src, {"type": "human", "id": actor, "ref": "rejected match"}],
                   data={"read_id": read_id, "delivery_id": delivery_id, "confirmed": False})
    if b.status not in ACTIVE:
        return env("ok", f"{delivery_id} is already {b.status}.", confidence=1.0, data={"status": b.status},
                   sources=[{"type": "booking", "id": delivery_id, "ref": "Last Mile calendar (mock)"}])
    with write_lock, session() as s:
        rr = s.get(VehicleRead, read_id)
        rr.match_status = "confirmed"
        s.add(rr)
        s.commit()
    e = _arrive(b, obs, r.plate_text, 1.0, {"human_confirmed": True, "confirmed_by": actor}, cam_src,
                __import__("time").perf_counter(), confirmed_by=actor, read=r)
    return _publish_sighting(e, r.camera_id, r.gate_id, None)


# ---- background checks ---------------------------------------------------------------------
def record_uptime(camera_id: str, at: datetime | None = None) -> None:
    minute = (at or clock.now()).replace(second=0, microsecond=0)
    with write_lock, session() as s:
        exists = s.exec(select(CameraUptime).where(CameraUptime.camera_id == camera_id,
                                                   CameraUptime.minute == minute)).first()
        if not exists:
            s.add(CameraUptime(camera_id=camera_id, minute=minute))
            s.commit()


def uptime_fraction(camera_id: str, start: datetime, end: datetime) -> float:
    start_m = start.replace(second=0, microsecond=0)
    end_m = end.replace(second=0, microsecond=0)
    total = int((end_m - start_m).total_seconds() // 60) + 1
    if total <= 0:
        return 0.0
    with session() as s:
        cam = s.get(Camera, camera_id)
        if cam is None or not cam.enabled:
            return 0.0
        rows = s.exec(select(CameraUptime).where(CameraUptime.camera_id == camera_id,
                                                 CameraUptime.minute >= start_m, CameraUptime.minute <= end_m)).all()
    return min(1.0, len(rows) / total)


def check_not_arrived() -> list[Envelope]:
    now = clock.now()
    grace = timedelta(minutes=float(S("vehicles.grace_minutes", 30)))
    out: list[Envelope] = []
    with session() as s:
        due = [b for b in s.exec(select(DeliveryBooking)).all() if b.status in ACTIVE and now > b.slot_end + grace]
    for b in due:
        with session() as s:
            g = s.get(Gate, b.expected_gate_id)
            sources = _booking_sources(b, s)
            gname = g.name if g else b.expected_gate_id
        cam_id = g.camera_id if g else None
        up = uptime_fraction(cam_id, b.slot_start, b.slot_end) if cam_id else 0.0
        sources.append({"type": "camera_uptime", "id": cam_id or "none",
                        "ref": f"{int(up * 100)}% uptime during slot {clock.hhmm(b.slot_start)}-{clock.hhmm(b.slot_end)}"})
        if up < float(S("vehicles.min_uptime", 0.5)):
            new_status, typ = "cannot_determine", "vehicle_cannot_determine"
            msg = (f"Cannot determine whether {b.delivery_id} arrived: {gname} camera was offline "
                   f"({int(up * 100)}% uptime) during its {clock.hhmm(b.slot_start)}-{clock.hhmm(b.slot_end)} slot.")
            e = env("needs_human", msg, confidence=round(up, 2), sources=sources,
                    human_action=f"Receiver: check with {gname} whether {b.delivery_id} came in.",
                    data={"booking_id": b.id, "delivery_id": b.delivery_id, "uptime": round(up, 2)})
        else:
            new_status, typ = "not_arrived", "vehicle_not_arrived"
            msg = (f"{b.delivery_id} ({b.carrier.replace(' (sample)', '')}) has not arrived. Slot "
                   f"{clock.hhmm(b.slot_start)}-{clock.hhmm(b.slot_end)} at {gname} has passed; no matching vehicle at any gate.")
            e = env("ok", msg, confidence=round(0.9 + 0.1 * up, 3), sources=sources,
                    data={"booking_id": b.id, "delivery_id": b.delivery_id, "uptime": round(up, 2)},
                    factors={"gate_uptime": round(up, 2)})
        with write_lock, session() as s:
            bk = s.get(DeliveryBooking, b.id)
            bk.status = new_status
            s.add(bk)
            s.commit()
        alerts.raise_alert(typ, msg, envelope=e, booking_id=b.id, zone_ids=[routing.zone_for_gate(b.expected_gate_id)])
        lastmile.update_booking(b.id, status=new_status, exception=msg)
        out.append(e)
    return out


def check_slot_conflicts() -> list[Envelope]:
    out: list[Envelope] = []
    with session() as s:
        lifts = list(s.exec(select(LiftBooking)).all())
        books = [b for b in s.exec(select(DeliveryBooking)).all() if b.status in ACTIVE]
    for b in books:
        for lb in lifts:
            need = (lb.resource == "crane" and b.needs_crane) or (lb.resource == "hoist" and b.needs_hoist)
            if need and b.slot_start < lb.slot_end and lb.slot_start < b.slot_end:
                msg = (f"{b.delivery_id} needs the {lb.resource} {clock.hhmm(b.slot_start)}-{clock.hhmm(b.slot_end)}, "
                       f"but it is booked for '{lb.purpose}' {clock.hhmm(lb.slot_start)}-{clock.hhmm(lb.slot_end)}.")
                e = env("ok", msg, confidence=1.0, data={"booking_id": b.id, "lift_booking": lb.id},
                        sources=[{"type": "booking", "id": b.delivery_id, "ref": "Last Mile calendar (mock)"},
                                 {"type": "lift_booking", "id": lb.id, "ref": f"{lb.resource} calendar (mock)"}])
                alerts.raise_alert("slot_conflict", msg, envelope=e, booking_id=b.id,
                                   dedup_key=f"slot_conflict:{b.id}:{lb.id}", zone_ids=["Z-GATE"])
                out.append(e)
    return out


def expire_unmatched_reads() -> int:
    now = clock.now()
    with write_lock, session() as s:
        rows = [r for r in s.exec(select(VehicleRead).where(VehicleRead.booking_id.is_(None))).all()
                if r.expires_at and r.expires_at <= now]
        for r in rows:
            s.delete(r)
        s.commit()
    return len(rows)
