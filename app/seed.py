"""Builds the sample project DB from data/seed.json (all synthetic). Times are relative to 'now'.

Run: python -m app.seed
"""
from __future__ import annotations

import hashlib
import json
import os
from datetime import timedelta
from pathlib import Path

from sqlmodel import select

from app import clock
from app.db import drop_all, init_db, session
from app.models import (
    Camera, CameraUptime, Carton, Delivery, DeliveryBooking, Equipment, Gate, LiftBooking, Project, PurchaseOrder,
    Room, Shelf, ShelfLight, Sighting, StorageFacility, Supervisor, Zone,
)
from app.plates import plate_hash
from app.settings import DATA, cameras_cfg, zones_cfg


def mock_dir() -> Path:
    p = Path(os.getenv("AMBER_MOCK_DIR", str(DATA / "kaya_mock")))
    p.mkdir(parents=True, exist_ok=True)
    return p


def _ofci_template() -> dict:
    return json.loads((DATA / "kaya_mock" / "ofci_register.json").read_text(encoding="utf-8"))


def key_hash(key: str) -> str:
    return hashlib.sha256(key.encode()).hexdigest()


def _add_stock(s, stock: dict, now) -> None:
    """Boxes that were on the shelves before today: records plus one phone scan each, and no truck booking."""
    pos = {p["id"]: p for p in stock["purchase_orders"]}
    for p in stock["purchase_orders"]:
        s.add(PurchaseOrder(**p))
    for d in stock["deliveries"]:
        s.add(Delivery(**d, date=now - timedelta(days=1), status="in_stock"))
    for c in stock["cartons"]:
        line = next(ln for ln in pos[c["po"]]["lines"] if ln["line"] == c["line"])
        seen = now + timedelta(minutes=c["seen_min"])
        on = c.get("seen_shelf") or c["dest_shelf"]  # seen_shelf: somebody put it on the wrong shelf or floor
        on_level = int(on[1])
        who = f"PHONE:SUP-L{on_level}"
        row = Carton(label_code=f"KYC1:{c['label']}", delivery_id=c["delivery_id"], po_number=c["po"],
                     po_line=c["line"], part_number=line["part_number"], item_name=line["description"],
                     qty_in_carton=c["qty"], dest_facility_id=c["dest_facility"], dest_level=c["dest_level"],
                     dest_shelf_id=c["dest_shelf"], status="stored" if on == c["dest_shelf"] else "misplaced", last_seen_at=seen,
                     last_seen_level=on_level, last_seen_shelf_id=on, last_seen_camera_id=who,
                     last_read_quality=1.0, location_confidence=1.0)
        s.add(row)
        s.flush()  # the sighting needs the carton's id
        s.add(Sighting(carton_id=row.id, camera_id=who, source="phone", level=on_level,
                       shelf_id=on, seen_at=seen, read_count=2, resting=True))


def seed(reset: bool = True) -> dict:
    data = json.loads((DATA / "seed.json").read_text(encoding="utf-8"))
    now = clock.now().replace(microsecond=0)
    ofci = _ofci_template()
    if reset:
        drop_all()
    init_db()
    with session() as s:
        if s.exec(select(Project)).first():
            return {"seeded": False}
        s.add(Project(id=data["project"]["id"], name=data["project"]["name"]))
        for f in data["facilities"]:
            s.add(StorageFacility(project_id=data["project"]["id"], **f))
        for g in data["gates"]:
            s.add(Gate(**g))
        for sh in data["shelves"]:
            s.add(Shelf(**sh))
            if sh["light_device_id"]:
                env_key = os.getenv(f"DEVICE_KEY_{sh['light_device_id']}", f"dev-key-{sh['light_device_id'][-2:]}")
                s.add(ShelfLight(device_id=sh["light_device_id"], shelf_id=sh["id"], key_hash=key_hash(env_key)))
        for r in data["rooms"]:
            s.add(Room(**r))
        pos = {p["id"]: p for p in data["purchase_orders"]}
        for p in data["purchase_orders"]:
            s.add(PurchaseOrder(**p))
        calendar = []
        for d in data["deliveries"]:
            b = d["booking"]
            s.add(Delivery(id=d["id"], event_name=d["event_name"], po_ids=d["po_ids"],
                           storage_facility_id=d["storage_facility_id"], date=now, status="scheduled"))
            cargo = []
            for po_id in d["po_ids"]:
                cargo += [f"{ln['description']} x{ln['qty']}" for ln in pos[po_id]["lines"]]
            bk = DeliveryBooking(
                id=b["id"], delivery_id=d["id"], carrier=b["carrier"], expected_plate=b["expected_plate"],
                plate_hash=plate_hash(b["expected_plate"]), driver_id=b["driver_id"], pass_code=b["pass_code"],
                expected_gate_id=b["expected_gate_id"],
                slot_start=now + timedelta(minutes=b["slot_start_min"]),
                slot_end=now + timedelta(minutes=b["slot_end_min"]),
                cargo_summary="; ".join(cargo), needs_hoist=b["needs_hoist"], needs_crane=b["needs_crane"],
            )
            s.add(bk)
            calendar.append({
                "booking_id": bk.id, "delivery_id": d["id"], "carrier": bk.carrier, "gate": bk.expected_gate_id,
                "slot_start": clock.iso(bk.slot_start), "slot_end": clock.iso(bk.slot_end),
                "status": "scheduled", "actual_arrival": None, "actual_gate": None, "exceptions": [],
            })
        for c in data["cartons"]:
            line = next(ln for ln in pos[c["po"]]["lines"] if ln["line"] == c["line"])
            s.add(Carton(label_code=f"KYC1:{c['label']}", delivery_id=c["delivery_id"], po_number=c["po"],
                         po_line=c["line"], part_number=line["part_number"], item_name=line["description"],
                         qty_in_carton=c["qty"], dest_facility_id=c["dest_facility"], dest_level=c["dest_level"],
                         dest_shelf_id=c["dest_shelf"]))
        if data.get("stock"):
            _add_stock(s, data["stock"], now)
        for it in ofci["items"]:
            s.add(Equipment(id=it["id"], tag=it["tag"], label_code=it["label_code"], ofci=True,
                            po_number=it["po_number"], po_line=it["po_line"], delivery_id=it["delivery_id"],
                            description=it["description"], expected_model=it["expected_model"],
                            expected_serial=it["expected_serial"], install_room_id=it["install_room_id"]))
            it["received_serial"] = None
            it["received_model"] = None
            it["verified_at"] = None
        for lb in data.get("lift_bookings", []):
            s.add(LiftBooking(id=lb["id"], resource=lb["resource"], purpose=lb["purpose"],
                              slot_start=now + timedelta(minutes=lb["slot_start_min"]),
                              slot_end=now + timedelta(minutes=lb["slot_end_min"])))
        z = zones_cfg()
        for zid, zz in z["zones"].items():
            s.add(Zone(id=zid, name=zz["name"], kind=zz["kind"], level=zz.get("level"), display_name=zz.get("display_name")))
        for sup in z["supervisors"]:
            s.add(Supervisor(id=sup["id"], role_name=sup["id"], zone_ids=sup["zones"], backup_id=sup.get("backup"),
                             on_shift=sup.get("on_shift", True), device_id=sup["device_id"],
                             escalation_level=sup.get("level", "supervisor")))
        disabled = {c.strip() for c in os.getenv("AMBER_DISABLE_CAMERAS", "").split(",") if c.strip()}
        for cam in cameras_cfg():
            enabled = bool(cam.get("enabled", True)) and cam["id"] not in disabled
            cam = {**cam, "enabled": enabled}
            if enabled and cam["kind"] == "gate":
                # SYNTHETIC camera-uptime history for the 2 h before seeding (the sample site "was running").
                for m in range(120, 0, -1):
                    s.add(CameraUptime(camera_id=cam["id"], minute=(now - timedelta(minutes=m)).replace(second=0)))
            s.add(Camera(id=cam["id"], name=cam["name"], kind=cam["kind"], level=cam.get("level"),
                         facility_id=cam.get("facility_id"), gate_id=cam.get("gate_id"), zone_id=cam.get("zone_id"),
                         source=str(cam.get("source", "")), enabled=bool(cam.get("enabled", True)),
                         in_direction=cam.get("in_direction"), line=cam.get("line") or []))
        s.commit()
    md = mock_dir()
    (md / "last_mile_calendar.json").write_text(json.dumps(
        {"_MOCK": "MOCK Last Mile calendar. Kaya's real API is not public; Amber writes arrivals here.",
         "generated_at": clock.iso(now), "bookings": calendar}, indent=2), encoding="utf-8")
    ofci["_MOCK"] = "MOCK OFCI register. Kaya's real API is not public; this file stands in for it. Synthetic data only."
    (md / "ofci_register.json").write_text(json.dumps(ofci, indent=2), encoding="utf-8")
    return {"seeded": True, "at": clock.iso(now)}


def ensure_seeded() -> None:
    init_db()
    with session() as s:
        empty = s.exec(select(Project)).first() is None
    if empty:
        seed(reset=False)


if __name__ == "__main__":
    print(seed())
