"""OFCI serial check at receipt + install-room check (§13). Writes verified serials back to the OFCI mock."""
from __future__ import annotations

import json
import time
from typing import Any

import numpy as np
from sqlmodel import select

from app import clock
from app.alerts import routing, service as alerts
from app.db import session, write_lock
from app.envelope import Envelope, env, gate
from app.models import Equipment, Room
from app.plates import weighted_distance
from app.seed import mock_dir


def _norm(s: str | None) -> str:
    return "".join(ch for ch in (s or "").upper() if ch.isalnum())


def find(key: str) -> Equipment | None:
    k = (key or "").strip()
    with session() as s:
        for e in s.exec(select(Equipment)).all():
            if k.upper() in (e.label_code.upper(), e.tag.upper(), e.id.upper()) or _norm(k) in (
                    _norm(e.expected_serial), _norm(e.received_serial or "-")):
                return e
    return None


def sources(e: Equipment) -> list[dict[str, Any]]:
    return [{"type": "ofci_register", "id": e.id, "ref": f"OFCI register (mock) {e.tag} serial {e.expected_serial}"},
            {"type": "po_line", "id": f"{e.po_number}#{e.po_line}", "ref": f"{e.expected_model} {e.description}"}]


def _ofci_writeback(e: Equipment) -> None:
    p = mock_dir() / "ofci_register.json"
    if not p.exists():
        return
    d = json.loads(p.read_text(encoding="utf-8"))
    for it in d.get("items", []):
        if it["id"] == e.id:
            it["received_serial"] = e.received_serial
            it["received_model"] = e.received_model
            it["status"] = e.status
            it["verified_at"] = clock.iso(clock.now())
            it["installed_room_id"] = e.installed_room_id
    p.write_text(json.dumps(d, indent=2), encoding="utf-8")


def verify_serial(key: str, serial: str | None, model: str | None = None, ocr_conf: float = 1.0,
                  photo_path: str | None = None, models: list[str] | None = None, actor: str = "phone") -> Envelope:
    t0 = time.perf_counter()
    e = find(key) or (find(serial) if serial else None)
    if e is None:
        return env("unmatched", f"'{key or serial}' is not in the OFCI register.", confidence=0.0,
                   human_action="Check the tag/serial against the OFCI register; do not accept the unit until matched.",
                   sources=[], data={"key": key, "serial": serial}, started=t0)
    src = sources(e) + ([{"type": "photo", "id": photo_path, "ref": "nameplate photo", "snapshot_url": f"/proof/{photo_path}"}]
                        if photo_path else [])
    if not serial:
        return env("needs_human", f"Serial for {e.tag} is unreadable.", confidence=0.0, sources=src,
                   human_action="Type the serial from the nameplate or retake the photo closer, square-on.",
                   data={"equipment": e.id, "expected_serial": e.expected_serial}, started=t0, models=models)
    d = weighted_distance(serial, e.expected_serial)
    md = weighted_distance(model, e.expected_model) if model else None
    match = d <= 1.0
    conf = ocr_conf * max(0.0, 1 - 0.25 * d) if match else ocr_conf
    if not match and conf < 0.6:
        return env("needs_human", f"Serial read '{serial}' for {e.tag} is uncertain and does not match.", confidence=conf,
                   sources=src, human_action="Retake the nameplate photo or type the serial.", started=t0,
                   data={"equipment": e.id, "read_serial": serial, "expected_serial": e.expected_serial}, models=models)
    with write_lock, session() as s:
        x = s.get(Equipment, e.id)
        x.received_serial, x.received_model = serial.upper(), (model or "").upper() or None
        x.status = "received" if match else "serial_mismatch"
        x.evidence = [*(x.evidence or []), {"at": clock.iso(clock.now()), "kind": "nameplate", "photo": photo_path,
                                            "serial": serial, "model": model, "by": actor}]
        s.add(x)
        s.commit()
        s.refresh(x)
    _ofci_writeback(x)
    data = {"equipment": e.id, "tag": e.tag, "expected_serial": e.expected_serial, "read_serial": serial.upper(),
            "expected_model": e.expected_model, "read_model": model, "serial_distance": d, "model_distance": md,
            "status": x.status, "install_room": e.install_room_id}
    if match:
        status = gate(conf)
        ans = (f"{e.tag} serial {serial.upper()} matches the OFCI register (PO {e.po_number}). Received; "
               f"install room {e.install_room_id}.")
        return env(status, ans, confidence=conf, sources=src, data=data, factors={"ocr": ocr_conf, "distance": d},
                   human_action=None if status == "ok" else "Confirm the serial on the nameplate by eye.",
                   started=t0, models=models)
    msg = f"{e.tag}: nameplate serial {serial.upper()} does not match the OFCI register ({e.expected_serial}). Hold receipt."
    st = gate(conf)
    ev = env("ok" if st == "ok" else "needs_human", msg, confidence=conf, sources=src, data=data,
             factors={"ocr": ocr_conf, "distance": d}, started=t0, models=models,
             human_action=None if st == "ok" else "Check the nameplate serial by eye before holding the unit.")
    alerts.raise_alert("serial_mismatch", msg, envelope=ev, equipment_id=e.id, zone_ids=["Z-GATE"])
    return ev


def room_check(key: str, room_id_or_code: str, source: dict[str, Any] | None = None, actor: str = "camera",
               confidence: float = 0.97, factors: dict[str, Any] | None = None) -> Envelope:
    from app.vision import live_positions

    ev = _room_check(key, room_id_or_code, source, confidence, factors)
    d, src = ev.data or {}, source or {}
    status = "unmatched" if ev.status == "unmatched" else "staged" if d.get("match") else "wrong_room"
    live_positions.sighting("equipment", d.get("equipment") or key, src.get("id"), d.get("seen_room"), status,
                            src.get("offset_s"))
    return ev


def _room_check(key: str, room_id_or_code: str, source: dict[str, Any] | None, confidence: float,
                factors: dict[str, Any] | None) -> Envelope:
    t0 = time.perf_counter()
    e = find(key)
    with session() as s:
        room = s.get(Room, room_id_or_code) or s.exec(select(Room).where(Room.code == room_id_or_code)).first()
        if room is None and str(room_id_or_code).isdigit():
            room = s.exec(select(Room).where(Room.marker_id == int(room_id_or_code))).first()
    if e is None or room is None:
        return env("unmatched", f"Cannot match {'equipment ' + key if e is None else 'room ' + str(room_id_or_code)}.",
                   confidence=0.0, sources=[source] if source else [],
                   human_action="Scan the equipment tag and the room marker again.", data={})
    src = sources(e) + [{"type": "room_marker", "id": room.id, "ref": f"ArUco {room.marker_id} {room.name}"}]
    if source:
        src.append(source)
    serial = e.received_serial or e.expected_serial
    data = {"equipment": e.id, "tag": e.tag, "serial": serial, "seen_room": room.id, "install_room": e.install_room_id}
    if room.id == e.install_room_id:
        with write_lock, session() as s:
            x = s.get(Equipment, e.id)
            x.installed_room_id, x.status = room.id, "staged" if x.status != "installed" else x.status
            s.add(x)
            s.commit()
        return env("ok", f"{e.tag} is in {room.id}, its scheduled install room.", confidence=confidence, factors=factors or {}, sources=src,
                   data={**data, "match": True}, started=t0, models=["wechat_qrcode", "aruco"])
    with write_lock, session() as s:
        x = s.get(Equipment, e.id)
        x.installed_room_id, x.status = room.id, "wrong_room"
        s.add(x)
        s.commit()
        target = s.get(Room, e.install_room_id)
        sx = s.get(Equipment, e.id)
    _ofci_writeback(sx)
    msg = (f"{e.tag} {e.description.replace(e.tag, '').strip() or 'unit'} (serial {serial}) is in {room.id}. "
           f"It is scheduled for {e.install_room_id}. Stop install.")
    ev = env("ok", msg, confidence=confidence, factors=factors or {}, sources=src, data={**data, "match": False}, started=t0,
             models=["wechat_qrcode", "aruco"])
    alerts.raise_alert("wrong_room", msg, envelope=ev, equipment_id=e.id, camera_id=(source or {}).get("id"),
                       zone_ids=[routing.zone_for_level(room.level), routing.zone_for_level(target.level if target else None)])
    return ev


def verify_photo(img: np.ndarray, key: str | None, photo_path: str | None, actor: str = "phone") -> Envelope:
    from app.vision import nameplate

    from app.services import photocheck

    t0 = time.perf_counter()
    unit, how = photocheck.unit_in(img)
    r = nameplate.read(img)
    if unit and not r.get("serial"):  # a QR label or just the name: we know the unit, but there is no serial to verify
        return env("needs_human", f"{how} read: {unit.description}. Its serial number is not in this photo.", confidence=0.5,
                   sources=sources(unit), human_action="Upload the nameplate with the serial number, or type the serial.", started=t0,
                   data={"equipment": unit.id, "tag": unit.tag, "expected_serial": unit.expected_serial,
                         "install_room": unit.install_room_id}, models=[r.get("model_used", "ocr")])
    key = unit.label_code if unit else key
    return verify_serial(key or r.get("serial") or "", r.get("serial") or None, r.get("model") or None,
                         float(r.get("confidence") or 0.0), photo_path, models=[r.get("model_used", "ocr")], actor=actor)


def list_all() -> list[dict[str, Any]]:
    with session() as s:
        return [e.model_dump() for e in s.exec(select(Equipment)).all()]
