"""Find, cartons, deliveries, vehicles/gates, equipment, evidence, labels, Last Mile mock. All return envelopes."""
from __future__ import annotations

import json
import time
import uuid
from pathlib import Path
from typing import Any

import cv2
import numpy as np
from fastapi import APIRouter, File, Form, HTTPException, UploadFile
from fastapi.responses import FileResponse
from pydantic import BaseModel
from sqlmodel import select

from app import clock
from app.alerts import service as alerts
from app.db import session, write_lock
from app.envelope import env
from app.models import Alert, Carton, DeliveryBooking, Shelf, Sighting, VehicleRead
from app.rules import cartons as carton_rules
from app.rules import vehicles as vehicle_rules
from app.services import deliveries, equipment, evidence, find, lastmile, vehicles
from app.settings import OUTPUT, PROOF
from app.vision import crops

router = APIRouter(prefix="/api")


def _dump(e: Any) -> dict[str, Any]:
    return e.model_dump()


# ---- find / cartons ---------------------------------------------------------------------------------
@router.get("/find")
def find_q(q: str) -> dict:
    return _dump(find.find_material(q))


class PlaceIn(BaseModel):
    code: str                      # the box: KYC1:HH5121 or HH5121
    shelf: str | None = None       # picked by hand
    marker_id: int | None = None   # ArUco marker read by the phone
    label: str | None = None       # shelf QR label, KYS1:L2-B1
    typed: bool = False            # the box code was typed, not scanned
    actor: str = "RCV-01"
    text: bool = False             # `shelf` was read from its printed name in a photo
    save: bool = False             # False only answers; True records the place


@router.get("/place/shelves")
def place_shelves() -> dict:
    from app.services import whereami

    return {"shelves": whereami.shelves()}


@router.post("/place/check")
def place_check(body: PlaceIn) -> dict:
    """'Where am I?': is this box on the right shelf? With save=true its place is recorded."""
    from app.services import scanlocate, whereami

    e = whereami.check(body.code[:40], body.shelf, body.marker_id, body.label, body.typed, body.actor, body.save,
                       text=body.text)
    if body.save and e.data.get("saved"):
        scanlocate.announce(f"KYC1:{e.data['code']}", body.actor, "placed")  # open dashboards follow along
    return _dump(e)


# ---- photo / video upload (phone) -------------------------------------------------------------------------
@router.get("/check/places")
def check_places() -> dict:
    from app.services import photocheck

    return {"places": photocheck.places()}


@router.post("/check/read")
def check_read(file: UploadFile = File(...)) -> dict:
    """What an uploaded photo or video shows: box / equipment codes or names, and shelf or room markers. Saves nothing."""
    from app.services import photocheck

    try:
        return photocheck.read(file.file.read(photocheck.MAX_VIDEO + 1), file.filename or "", file.content_type or "")
    except photocheck.BadFile as e:
        raise HTTPException(422, str(e)) from e


class CheckIn(BaseModel):
    read_id: str = ""                  # from /check/read
    item: str                          # one of its items, or a code the person typed
    place: str | None = None           # shelf or room id
    marker_id: int | None = None       # marker the phone (or an earlier upload) read at that place
    label: bool = False                # the place came from a shelf QR label
    text: bool = False                 # the place came from the shelf's printed name
    actor: str = "RCV-01"
    place_confirmed: bool = False      # the person chose between a marker in the photo and their own pick
    taken_at: str | None = None
    save: bool = False                 # False only answers; True records the place


@router.post("/check/result")
def check_result(body: CheckIn) -> dict:
    """Accepted, not accepted or needs checking, with both challans. With save=true the place is recorded."""
    from app.services import photocheck, scanlocate

    e = photocheck.result(body.read_id, body.item[:40], body.place, body.save, body.taken_at, body.place_confirmed,
                          body.marker_id, body.label, body.text, body.actor)
    if e.data.get("saved") and e.data["kind"] == "box":
        scanlocate.announce(f"KYC1:{e.data['code']}", body.actor, "placed")
    return _dump(e)


@router.get("/challans/{item_id}")
def challan_proof(item_id: str) -> dict:
    """Where an item is, with its box challan and delivery challan as proof."""
    from app.services import challans

    p = challans.proof(item_id)
    if p is None:
        raise HTTPException(404, f"No item {item_id}")
    return p


@router.get("/goods")
def goods_overview() -> dict:
    """What is placed, not placed, needs attention or is unknown (tracked items plus marked demo entries)."""
    from app.services import goods

    return goods.overview()


@router.get("/cartons")
def cartons_list() -> dict:
    t0 = time.perf_counter()
    with session() as s:
        rows = list(s.exec(select(Carton)).all())
    data = {"cartons": [find._carton_view(c) for c in rows]}
    return _dump(env("ok", f"{len(rows)} cartons.", data=data, confidence=1.0, started=t0,
                     sources=[{"type": "delivery", "id": d, "ref": "delivery records (mock Kaya)"}
                              for d in sorted({c.delivery_id for c in rows})]))


@router.get("/cartons/{code}")
def carton_detail(code: str) -> dict:
    code = code.upper() if code.upper().startswith("KYC1:") else f"KYC1:{code.upper()}"
    with session() as s:
        c = s.exec(select(Carton).where(Carton.label_code == code)).first()
        if not c:
            return _dump(env("unmatched", f"{code} not in records.", confidence=0.0, human_action="Check the code."))
        sights = list(s.exec(select(Sighting).where(Sighting.carton_id == c.id).order_by(Sighting.id)).all())
    data = find._carton_view(c) | {"sightings": [
        {"camera": x.camera_id, "source": x.source, "level": x.level, "shelf": x.shelf_id, "direction": x.direction,
         "at": clock.iso(x.seen_at), "snapshot_url": crops.url(x.snapshot_path), "offset_s": x.video_offset_s,
         "resting": x.resting} for x in sights]}
    return _dump(env("ok", f"{code.split(':')[1]}: {len(sights)} sightings.", data=data, confidence=1.0,
                     sources=carton_rules.carton_sources(c)))


@router.get("/cartons/{code}/where")
def carton_where(code: str) -> dict:
    return _dump(find.where_does_this_go(code))


@router.post("/cartons/{code}/locate")
def carton_locate(code: str) -> dict:
    return _dump(find.locate(code))


class DestIn(BaseModel):
    shelf_id: str
    actor: str


@router.post("/cartons/{code}/destination")
def carton_destination(code: str, body: DestIn) -> dict:
    """'Destination was wrong': a supervisor sets a new destination shelf (audited on related alerts)."""
    code = code.upper() if code.upper().startswith("KYC1:") else f"KYC1:{code.upper()}"
    with write_lock, session() as s:
        c = s.exec(select(Carton).where(Carton.label_code == code)).first()
        sh = s.get(Shelf, body.shelf_id)
        if not c or not sh:
            raise HTTPException(404, "carton or shelf not found")
        old = c.dest_shelf_id
        c.dest_shelf_id, c.dest_level, c.dest_facility_id = sh.id, sh.level, sh.facility_id
        s.add(c)
        s.commit()
        ids = [a.id for a in s.exec(select(Alert).where(Alert.carton_id == c.id, Alert.status != "resolved")).all()]
    for i in ids:
        alerts.resolve(i, body.actor, f"destination was wrong: {old} -> {sh.id} (set by {body.actor})")
    return _dump(env("ok", f"{code.split(':')[1]} destination changed {old} -> {sh.id} by {body.actor}.", confidence=1.0,
                     data={"carton": code, "old": old, "new": sh.id, "resolved_alerts": ids},
                     sources=[{"type": "human", "id": body.actor, "ref": "destination correction"}]))


@router.get("/shelves")
def shelves() -> dict:
    with session() as s:
        sh = list(s.exec(select(Shelf)).all())
        cs = list(s.exec(select(Carton)).all())
    grid = []
    for x in sh:
        grid.append({"id": x.id, "level": x.level, "marker": x.marker_id, "light": x.light_device_id,
                     "dest": [c.label_code.split(":")[1] for c in cs if c.dest_shelf_id == x.id],
                     "on_shelf": [{"code": c.label_code.split(":")[1], "ok": c.dest_shelf_id == x.id}
                                  for c in cs if c.last_seen_shelf_id == x.id]})
    return {"shelves": grid}


# ---- phone scan ---------------------------------------------------------------------------------------
class ScanIn(BaseModel):
    code: str
    source: str = "phone"
    actor: str = "RCV-01"
    shelf_marker: int | None = None
    room_marker: int | None = None
    room_code: str | None = None


@router.post("/scan")
def scan(body: ScanIn) -> dict:
    """A code decoded on the phone/glasses (only the code leaves the device)."""
    code = body.code.strip().upper()
    if code.startswith("KYV1:"):
        return _dump(confirm_by_pass(PassIn(pass_code=code, actor=body.actor)))
    if code.startswith("KYE1:"):
        room = body.room_code or (str(body.room_marker) if body.room_marker else None)
        if room:
            return _dump(equipment.room_check(code, room, source={"type": "phone_scan", "id": body.actor,
                                                                   "timestamp": clock.iso(clock.now())}, actor=body.actor))
        e = equipment.find(code)
        if not e:
            return _dump(env("unmatched", f"{code} not in the OFCI register.", confidence=0.0,
                             human_action="Check the tag."))
        return _dump(env("ok", f"{e.tag} · {e.description} · install room {e.install_room_id} · serial {e.expected_serial}",
                         confidence=1.0, data=e.model_dump(mode="json"), sources=equipment.sources(e)))
    if not code.startswith("KYC1:"):
        return _dump(env("unmatched", f"'{code}' is not a Kaya label.", confidence=0.0,
                         human_action="Scan the Kaya carton label (KYC1:...)."))
    shelf_id = None
    if body.shelf_marker:
        with session() as s:
            sh = s.exec(select(Shelf).where(Shelf.marker_id == body.shelf_marker)).first()
            shelf_id = sh.id if sh else None
    e = find.where_does_this_go(code)
    with session() as s:
        c = s.exec(select(Carton).where(Carton.label_code == code)).first()
    # Asking where a box goes says nothing about where it is: only a first sighting or a known shelf is recorded.
    if e.status == "ok" and (shelf_id or c.last_seen_at is None):
        carton_rules.handle(carton_rules.CartonObservation(code=code, camera_id=f"PHONE:{body.actor}", source=body.source,
                                                           shelf_id=shelf_id, resting=bool(shelf_id), read_count=1))
    return _dump(e)


# ---- deliveries ---------------------------------------------------------------------------------------
@router.get("/delivery_log")
def delivery_log(date: str = "today", status: str = "", q: str = "") -> dict:
    """First-page log: one plain-language row per item group, with journey, clip and (codes only in) details."""
    from app.services import delivery_log as dlog

    return dlog.build(date=date, status=status, q=q)


@router.get("/deliveries/{delivery_id}")
def delivery(delivery_id: str) -> dict:
    return _dump(deliveries.status(delivery_id))


@router.post("/deliveries/{delivery_id}/pod")
async def pod(delivery_id: str, codes: str = Form(...), actor: str = Form("RCV-01"), source: str = Form("phone"),
              clip: UploadFile | None = File(None)) -> dict:
    items = json.loads(codes)
    clip_name = None
    if clip is not None and clip.filename:
        ext = Path(clip.filename).suffix.lower() or ".mp4"
        clip_name = f"{delivery_id.upper()}_{int(time.time())}{ext}"
        (PROOF / clip_name).write_bytes(await clip.read())  # stored as proof, not analysed server-side
    return _dump(deliveries.pod_from_codes(delivery_id, items, clip_name, source=source, actor=actor))


class ConfirmIn(BaseModel):
    actor: str
    with_exceptions: bool = False


@router.post("/deliveries/{delivery_id}/confirm")
def delivery_confirm(delivery_id: str, body: ConfirmIn) -> dict:
    return _dump(deliveries.confirm_receipt(delivery_id, body.actor, body.with_exceptions))


@router.get("/deliveries/{delivery_id}/evidence")
def delivery_evidence(delivery_id: str, format: str = "zip"):  # noqa: A002
    if format == "json":
        return _dump(evidence.evidence_pack(delivery_id))
    path, _ = evidence.build(delivery_id)
    if path is None:
        raise HTTPException(404, "no such delivery")
    return FileResponse(path, filename=path.name, media_type="application/zip")


def _save_photo(data: bytes, prefix: str) -> str | None:
    arr = cv2.imdecode(np.frombuffer(data, np.uint8), cv2.IMREAD_COLOR)
    if arr is None:
        return None
    s = 1280 / max(arr.shape[:2])
    if s < 1:
        arr = cv2.resize(arr, None, fx=s, fy=s)
    name = f"{prefix}_{uuid.uuid4().hex[:8]}.jpg"
    (PROOF / "photos").mkdir(exist_ok=True)
    cv2.imwrite(str(PROOF / "photos" / name), arr, [cv2.IMWRITE_JPEG_QUALITY, 85])
    return f"photos/{name}"


@router.post("/damage")
async def damage(carton_code: str = Form(...), note: str = Form(...), actor: str = Form("RCV-01"),
                 photo: UploadFile | None = File(None)) -> dict:
    path = _save_photo(await photo.read(), "damage") if photo is not None and photo.filename else None
    return _dump(deliveries.report_damage(carton_code, note, path, actor, confirm=True, origin="phone"))


# ---- vehicles / gates -----------------------------------------------------------------------------------
@router.get("/bookings")
def bookings(gate_id: str | None = None) -> dict:
    return _dump(deliveries.expected_arrivals(gate_id))


@router.get("/vehicles/{key}")
def vehicle(key: str) -> dict:
    return _dump(vehicles.vehicle_status(key))


@router.get("/reads")
def reads() -> dict:
    with session() as s:
        rows = list(s.exec(select(VehicleRead).order_by(VehicleRead.id.desc())).all())
    return {"reads": [{**r.model_dump(mode="json"), "plate_crop_url": crops.url(r.plate_crop_path)} for r in rows[:50]]}


class MatchIn(BaseModel):
    read_id: int
    delivery_id: str
    confirm: bool = True
    actor: str


@router.post("/vehicles/confirm")
def vehicle_confirm(body: MatchIn) -> dict:
    return _dump(vehicle_rules.confirm_match(body.read_id, body.delivery_id, body.confirm, body.actor))


class PassIn(BaseModel):
    pass_code: str
    actor: str


@router.post("/vehicles/confirm_by_pass")
def confirm_by_pass(body: PassIn):  # type: ignore[no-untyped-def]
    """Supervisor scans the driver's printed gate pass on their phone to settle a pending match."""
    code = body.pass_code.strip().upper()
    with session() as s:
        b = s.exec(select(DeliveryBooking).where(DeliveryBooking.pass_code == code)).first()
        r = s.exec(select(VehicleRead).where(VehicleRead.booking_id == (b.id if b else ""),
                                             VehicleRead.match_status == "needs_human")
                   .order_by(VehicleRead.id.desc())).first() if b else None
    if b is None:
        return env("unmatched", f"Gate pass {code} is not in any booking. Do not admit on this pass.", confidence=0.0,
                   human_action="Check the driver's paperwork.")
    if r is None:
        return env("ok", f"Gate pass {code} = {b.delivery_id} ({b.carrier.replace(' (sample)', '')}), booked "
                         f"{clock.hhmm(b.slot_start)}-{clock.hhmm(b.slot_end)} at {b.expected_gate_id}; status {b.status}.",
                   confidence=1.0, data={"delivery_id": b.delivery_id, "status": b.status},
                   sources=[{"type": "booking", "id": b.delivery_id, "ref": "Last Mile calendar (mock)"},
                            {"type": "gate_pass", "id": code, "ref": f"scanned by {body.actor}"}])
    return vehicle_rules.confirm_match(r.id, b.delivery_id, True, f"{body.actor} (gate pass {code})")


class RedirectIn(BaseModel):
    actor: str
    note: str | None = None


@router.post("/bookings/{booking_id}/redirect")
def redirect(booking_id: str, body: RedirectIn) -> dict:
    with session() as s:
        b = s.get(DeliveryBooking, booking_id)
        al = [a.id for a in s.exec(select(Alert).where(Alert.booking_id == booking_id,
                                                       Alert.type == "vehicle_wrong_gate")).all()]
    if not b:
        raise HTTPException(404, "booking not found")
    note = body.note or f"driver redirected to {b.expected_gate_id}"
    for i in al:
        alerts.ack(i, body.actor, note)
    lastmile.update_booking(b.id, exception=f"{note} by {body.actor}")
    return _dump(env("ok", f"{b.delivery_id}: {note}.", confidence=1.0, data={"alerts": al},
                     sources=[{"type": "human", "id": body.actor, "ref": "redirect"}]))


@router.get("/lastmile")
def lastmile_view() -> dict:
    return lastmile.read()


# ---- equipment ------------------------------------------------------------------------------------------------
@router.get("/equipment")
def equipment_list() -> dict:
    return {"equipment": equipment.list_all()}


@router.post("/equipment/verify")
async def equipment_verify(key: str = Form(""), serial: str = Form(""), model: str = Form(""),
                           actor: str = Form("RCV-01"), photo: UploadFile | None = File(None)) -> dict:
    if serial:
        return _dump(equipment.verify_serial(key or serial, serial, model or None, 1.0, None, ["typed"], actor))
    if photo is None or not photo.filename:
        return _dump(env("needs_human", "No photo or serial.", confidence=0.0,
                         human_action="Take a nameplate photo or type the serial."))
    data = await photo.read()
    path = _save_photo(data, "nameplate")
    img = cv2.imdecode(np.frombuffer(data, np.uint8), cv2.IMREAD_COLOR)
    return _dump(equipment.verify_photo(img, key or None, path, actor=actor))


class RoomIn(BaseModel):
    key: str
    room: str
    actor: str = "RCV-01"


@router.post("/equipment/room_check")
def equipment_room(body: RoomIn) -> dict:
    return _dump(equipment.room_check(body.key, body.room, source={"type": "phone_scan", "id": body.actor,
                                                                    "timestamp": clock.iso(clock.now())},
                                      actor=body.actor))


# ---- labels -------------------------------------------------------------------------------------------------------
@router.get("/labels")
def labels_list() -> dict:
    d = OUTPUT / "labels"
    return {"files": [f"/output/labels/{p.name}" for p in sorted(d.glob("*.pdf"))] if d.exists() else []}
