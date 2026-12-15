"""Deliveries log for the first page: one readable row per item group, with its journey and a clip to watch.

A row is one PO line of one delivery ("Ball valves (2 in)"), split by state: if one of two boxes is on the
wrong floor and the other is stored, that is two rows ("1 of 2 boxes" each). Missing items (from the
proof-of-delivery count) and bookings that never arrived get their own rows the same way.

Everything a supervisor reads (`title`, `status_word`, `place`, `time`, journey `text`) is plain language from
app/display.py. Codes (delivery id, carton codes, PO line, confidence, sources) live only in `details`.
"""
from __future__ import annotations

from collections import defaultdict
from datetime import datetime
from typing import Any

from sqlmodel import select

from app import clock
from app import display as dsp
from app.db import session
from app.models import (
    Alert, Carton, Delivery, DeliveryBooking, DeliveryIssue, Equipment, Gate, PurchaseOrder, Sighting, VehicleRead,
)

LEVEL = {"Missing": "crit", "Wrong floor": "crit", "Wrong room": "crit", "Not arrived": "crit",
         "Wrong shelf": "warn", "Wrong gate": "warn", "Wrong serial": "warn",
         "Waiting": "info", "Received": "ok", "Stored": "ok"}
RANK = {"crit": 0, "warn": 1, "info": 2, "ok": 3}
ARRIVED = ("arrived", "early", "unloading", "completed")
SEV = {"critical": "crit", "warning": "warn", "info": "info"}
# where an alert sits in a journey when several things happen in the same second (stage order)
ALERT_STAGE = {"vehicle_wrong_gate": 0.5, "vehicle_not_arrived": 0.5, "vehicle_cannot_determine": 0.5,
               "short_delivery": 1.6, "damaged": 1.7, "serial_mismatch": 1.8, "wrong_floor": 2.5,
               "carton_not_arrived": 2.6, "carton_cannot_determine": 2.6, "wrong_shelf": 3.5, "wrong_room": 4.5,
               "left_without_unloading": 9.5}


# ------------------------------------------------------------------------------------------------ status
def carton_word(c: Carton, b: DeliveryBooking | None, missing: set[str], open_types: set[str]) -> str:
    code = c.label_code.split(":")[-1]
    if c.status != "stored" and code in missing:
        return "Missing"
    if "wrong_floor" in open_types or (c.status == "misplaced" and c.last_seen_level not in (None, c.dest_level)
                                       and not c.last_seen_shelf_id):
        return "Wrong floor"
    if "wrong_shelf" in open_types or c.status == "misplaced":
        return "Wrong shelf"
    if c.status == "stored":
        return "Stored"
    if c.status in ("received", "in_transit"):
        return "Received"
    return booking_word(b)


def booking_word(b: DeliveryBooking | None) -> str:
    st = b.status if b else "scheduled"
    if st == "wrong_gate":
        return "Wrong gate"
    if st in ("not_arrived", "cannot_determine"):
        return "Not arrived"
    if st == "left_without_unloading":
        return "Missing"
    if st in ARRIVED:
        return "Received"
    return "Waiting"


def equipment_word(e: Equipment, b: DeliveryBooking | None) -> str:
    if e.status == "wrong_room":
        return "Wrong room"
    if e.status == "serial_mismatch":
        return "Wrong serial"
    if e.status in ("staged", "installed"):
        return "Stored"
    if e.status == "received":
        return "Received"
    return booking_word(b)


# ------------------------------------------------------------------------------------------------ build
class _Ctx:
    """Everything the log needs, loaded once per request."""

    def __init__(self) -> None:
        self.n = dsp.names()
        with session() as s:
            self.deliveries = list(s.exec(select(Delivery)).all())
            self.bookings = {b.delivery_id: b for b in s.exec(select(DeliveryBooking)).all()}
            self.cartons = list(s.exec(select(Carton)).all())
            self.equipment = list(s.exec(select(Equipment)).all())
            self.pos = {p.id: p for p in s.exec(select(PurchaseOrder)).all()}
            self.pos.update({p.po_number: p for p in self.pos.values()})
            self.sightings = list(s.exec(select(Sighting).order_by(Sighting.id)).all())
            self.reads = list(s.exec(select(VehicleRead).order_by(VehicleRead.id)).all())
            self.issues = list(s.exec(select(DeliveryIssue).order_by(DeliveryIssue.id)).all())
            self.gates = {g.id: g for g in s.exec(select(Gate)).all()}
            # alerts retired by a scenario replay are history of an earlier run: leave them out
            self.alerts = [a for a in s.exec(select(Alert).order_by(Alert.id)).all()
                           if ":replay:" not in (a.dedup_key or "")]
        self.pov = dsp.pov_camera_id(self.n)
        self.by_carton: dict[int, list[Sighting]] = defaultdict(list)
        for x in self.sightings:
            self.by_carton[x.carton_id].append(x)
        from app.vision.clips import CLIPS

        self.clips = CLIPS

    def cam_id(self, cid: str | None) -> str | None:
        return self.pov if cid == "POV" else cid

    def kind(self, cid: str | None) -> str | None:
        if cid == "POV":
            return "pov"
        return (self.n.cam_cfg.get(cid or "") or {}).get("kind")


def _ev(at: datetime | None, rank: float, text: str, place: str = "", camera_id: str | None = None,
        offset_s: float | None = None, level: str = "info", kind: str = "") -> dict[str, Any]:
    return {"at": clock.iso(at), "_dt": at, "_rank": rank, "time": dsp.time12(at), "text": text, "place": place,
            "camera_id": camera_id, "offset_s": round(offset_s, 2) if offset_s is not None else None,
            "level": level, "kind": kind}


def _offset(a: Alert) -> float | None:
    for s in (a.envelope or {}).get("sources") or []:
        if s.get("type") == "camera_frame" and s.get("offset_s") is not None:
            return float(s["offset_s"])
    return None


def _delivery_events(x: _Ctx, d: Delivery, b: DeliveryBooking | None) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    if not b:
        return out
    n = x.n
    out.append(_ev(b.slot_start, -10, f"Booked for {dsp.span12(b.slot_start, b.slot_end)} at {dsp.place(b.expected_gate_id, n)}",
                   dsp.place(b.expected_gate_id, n), kind="booking"))
    reads = [r for r in x.reads if r.booking_id == b.id and r.direction == "in"]
    for r in reads:
        if r.match_status == "needs_human":
            out.append(_ev(r.seen_at, 0.1, "Plate not read clearly; the gate was asked to confirm",
                           dsp.place(r.gate_id, n), x.cam_id(r.camera_id), r.video_offset_s, "warn", "vehicle"))
    matched = [r for r in reads if r.match_status != "needs_human"]
    if b.arrived_at:
        r = matched[-1] if matched else None
        gate = b.arrived_gate_id or (r.gate_id if r else b.expected_gate_id)
        cam = r.camera_id if r else (x.gates[gate].camera_id if gate in x.gates else None)
        wrong = b.status == "wrong_gate" or (gate and gate != b.expected_gate_id)
        out.append(_ev(b.arrived_at, 0.2, f"Truck arrived at {dsp.place(gate, n)}" + (" (wrong gate)" if wrong else ""),
                       dsp.place(gate, n), x.cam_id(cam), r.video_offset_s if r else None,
                       "warn" if wrong else "ok", "vehicle"))
    if b.exited_at:
        out.append(_ev(b.exited_at, 9, "Truck left the site", dsp.place(b.arrived_gate_id, n), kind="vehicle"))
    return out


def _sighting_events(x: _Ctx, cartons: list[Carton]) -> list[dict[str, Any]]:
    n = x.n
    latest: dict[tuple, Sighting] = {}
    for c in cartons:
        for s in x.by_carton.get(c.id, []):
            # replays and the POD count log the same moment more than once: keep the newest of each
            latest[(x.cam_id(s.camera_id), s.shelf_id, s.direction, s.resting)] = s
    out = []
    for s in sorted(latest.values(), key=lambda z: z.id):
        kind = x.kind(s.camera_id)
        cam = x.cam_id(s.camera_id)
        cplace = dsp.camera_place(cam, n) if cam else ""
        if kind == "pov":
            text, rank, place = "Counted at receiving", 1.0, cplace
        elif (s.camera_id or "").startswith("PHONE:"):
            text, rank, place = "Scanned on a phone", 1.0, dsp.place(s.shelf_id, n) if s.shelf_id else "Phone scan"
        elif kind == "gate":
            text, rank, place = f"Seen at {cplace}", 1.0, cplace
        elif kind == "hoist":
            lvl = dsp.level(s.level)
            text = f"Left {lvl} on the hoist" if s.direction == "out" else f"Went up to {lvl} on the hoist"
            rank, place = 2.0, cplace
        elif kind == "aisle":
            if s.resting and s.shelf_id:
                text, rank, place = f"Put on {dsp.place(s.shelf_id, n)}", 3.1, dsp.place(s.shelf_id, n)
            else:
                text, rank, place = f"Seen in the {cplace}", 3.0, cplace
        elif kind == "room":
            text, rank, place = f"Seen in {cplace}", 4.0, cplace
        else:
            text, rank, place = f"Seen at {cplace or 'a camera'}", 2.0, cplace
        out.append(_ev(s.seen_at, rank, text, place, cam, s.video_offset_s, "info", "sighting"))
    return out


def _issue_events(x: _Ctx, d: Delivery, codes: set[str]) -> list[dict[str, Any]]:
    out = []
    for i in x.issues:
        if i.delivery_id != d.id:
            continue
        if any(m.get("code") in codes for m in i.missing_items or []):
            out.append(_ev(i.created_at, 1.5, "Not found in the delivery count", dsp.camera_place(x.pov, x.n) if x.pov else "",
                           x.pov, None, "crit", "issue"))
        for dm in i.damaged_items or []:
            if dm.get("code") in codes:
                out.append(_ev(i.created_at, 1.7, f"Reported damaged: {dm.get('note', '')}".strip(), "", None, None,
                               "warn", "issue"))
    return out


def _alert_events(x: _Ctx, alerts: list[Alert]) -> list[dict[str, Any]]:
    out = []
    for a in alerts:
        m = dsp.alert_message(a, x.n)
        text = m["headline"].rstrip(".") + (" (resolved)" if a.status == "resolved" else "")
        out.append(_ev(a.created_at, ALERT_STAGE.get(a.type, 5), text,
                       dsp.camera_place(a.camera_id, x.n) if a.camera_id else dsp.place(a.zone_id, x.n),
                       x.cam_id(a.camera_id), _offset(a), "ok" if a.status == "resolved" else SEV.get(a.severity, "info"),
                       "alert"))
    return out


def _order(events: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Journey order: booking first, then by stage (gate, receiving, hoist, shelf, room, exit), time order inside a stage."""
    if not events:
        return []
    real = [e["_dt"] for e in events if e["_dt"] and e["kind"] != "booking"]
    first = min(real) if real else None
    for e in events:
        if e["kind"] == "booking" and first and e["_dt"] and e["_dt"] > first:
            e["_dt"] = first  # the booking is context: always first
    # Stage first (booking -> gate -> receiving -> hoist -> shelf -> room -> exit), time within a stage: tiles
    # replayed side by side can log the hoist before the truck "arrives", but a box can't travel that way.
    events.sort(key=lambda e: (e["_rank"] if e["_rank"] < 0 else int(e["_rank"]), e["_dt"] or datetime.max, e["_rank"]))
    return [{k: v for k, v in e.items() if not k.startswith("_")} for e in events]


def _clip(x: _Ctx, journey: list[dict[str, Any]], level: str = "ok") -> dict[str, Any] | None:
    """Clip of the latest event that has a recording. For a problem row (crit/warn), the latest event of that
    severity first (the hoist frame for 'wrong floor', not a later routine count)."""
    if level in ("crit", "warn"):
        problem = ("crit", "warn")
        for pick in (lambda e: e.get("kind") == "alert" and e.get("level") == level,
                     lambda e: e.get("kind") == "alert" and e.get("level") in problem,
                     lambda e: e.get("level") in problem):
            bad = [e for e in journey if pick(e)]
            hit = _clip(x, bad) if bad else None
            if hit:
                return hit
    for e in reversed(journey):
        cid = e.get("camera_id")
        if not cid or e.get("offset_s") is None:
            continue
        info = x.clips.info(cid)
        if not info:
            continue
        off = float(e["offset_s"])
        return {"camera_id": cid, "camera_name": dsp.camera_name(cid, x.n), "source": info["source"],
                "offset_s": off, "start_s": max(0.0, off - 4), "end_s": min(info["duration_s"], off + 8),
                "duration_s": info["duration_s"], "at": e["at"], "text": e["text"], "level": e["level"]}
    return None


_REPORT_TYPE = {"Missing": "material missing", "Wrong gate": "logistics issue", "Not arrived": "logistics issue",
                "Waiting": "logistics issue", "Wrong serial": "wrong delivery", "Wrong room": "wrong delivery",
                "Wrong floor": "wrong delivery", "Wrong shelf": "wrong delivery"}


def _report(row: dict[str, Any], cartons: list[Carton], cam_cfg: dict[str, Any] | None = None) -> dict[str, Any]:
    """Prefill for the supervisor app's "Report a problem" form (zone of the camera that saw it, else the destination)."""
    cfg = cam_cfg or {}
    clip = row.get("clip") or {}
    zone = (cfg.get(clip.get("camera_id") or "") or {}).get("zone_id")
    if not zone and cartons and cartons[0].dest_level:
        zone = f"Z-L{cartons[0].dest_level}"
    note = f"{row['title']}: {row['status_word'].lower()}, {row['place']} ({row['time']})." if row.get("place") else         f"{row['title']}: {row['status_word'].lower()}."
    return {"zone_id": zone or "Z-GATE", "type": _REPORT_TYPE.get(row["status_word"], "other"), "note": note,
            "carton": cartons[0].label_code.split(":")[-1] if cartons else ""}


def _place(x: _Ctx, word: str, items: list[Any], b: DeliveryBooking | None) -> str:
    n = x.n
    if word in ("Waiting", "Not arrived"):
        return dsp.place(b.expected_gate_id, n) if b else ""
    if word == "Wrong gate":
        return dsp.place(b.arrived_gate_id, n) if b and b.arrived_gate_id else ""
    if word == "Missing":
        return "Not on the truck"
    if word == "Wrong floor":
        a = next((a for a in reversed(x.alerts) if a.type == "wrong_floor" and a.carton_id in {getattr(i, "id", None) for i in items}
                  and a.camera_id), None)
        if a:
            return dsp.camera_place(a.camera_id, n)
    if word not in ("Stored", "Wrong shelf"):
        # the last floor camera that saw it (a phone/glasses count at receiving is not a location)
        sights = [s for i in items if isinstance(i, Carton) for s in x.by_carton.get(i.id, [])
                  if x.kind(s.camera_id) not in ("pov", None)]
        if sights:
            s = max(sights, key=lambda z: z.id)
            return dsp.place(s.shelf_id, n) if s.shelf_id else dsp.camera_place(x.cam_id(s.camera_id), n)
    last = max(items, key=lambda c: getattr(c, "last_seen_at", None) or datetime.min)
    if isinstance(last, Equipment):
        if last.installed_room_id:
            return dsp.place(last.installed_room_id, n)
        return dsp.place(b.arrived_gate_id, n) if b and b.arrived_gate_id else ""
    if last.last_seen_shelf_id:
        return dsp.place(last.last_seen_shelf_id, n)
    if last.last_seen_camera_id:
        return dsp.camera_place(x.cam_id(last.last_seen_camera_id), n)
    if b and b.arrived_gate_id:
        return dsp.place(b.arrived_gate_id, n)
    return ""


def _sources(d: Delivery, b: DeliveryBooking | None, po: PurchaseOrder | None, line: int, codes: list[str], alerts: list[Alert]) -> list[dict]:
    src = [{"type": "booking", "id": d.id, "ref": "Last Mile calendar (mock)"} if b else
           {"type": "delivery", "id": d.id, "ref": "delivery record (mock Kaya)"}]
    if po:
        ln = next((l for l in po.lines if l["line"] == line), {})
        src.append({"type": "po_line", "id": f"{po.po_number}#{line}",
                    "ref": f"{ln.get('part_number', '')} {ln.get('description', '')} x{ln.get('qty', '')}".strip()})
    src += [{"type": "label", "id": c, "ref": "Kaya label"} for c in codes]
    src += [{"type": "alert", "id": f"ALERT-{a.id}", "ref": a.type} for a in alerts]
    return src


def build(date: str = "today", status: str = "", q: str = "") -> dict[str, Any]:
    x = _Ctx()
    n = x.n
    today = clock.now().date()
    rows: list[dict[str, Any]] = []
    for d in x.deliveries:
        b = x.bookings.get(d.id)
        po_map = {p: x.pos.get(p) for p in d.po_ids}
        latest_missing = next((i for i in reversed(x.issues) if i.delivery_id == d.id and i.missing_items), None)
        missing = {m.get("code") for m in (latest_missing.missing_items if latest_missing else [])}
        d_alerts = [a for a in x.alerts if b and a.booking_id == b.id
                    and a.type not in ("vehicle_arrived", "vehicle_early", "vehicle_needs_confirm", "slot_conflict")]
        d_events = _delivery_events(x, d, b)
        groups: dict[tuple[str, int], dict[str, list]] = defaultdict(lambda: {"cartons": [], "equipment": []})
        for c in x.cartons:
            if c.delivery_id == d.id:
                groups[(c.po_number, c.po_line)]["cartons"].append(c)
        for e in x.equipment:
            if e.delivery_id == d.id:
                groups[(e.po_number, e.po_line)]["equipment"].append(e)
        for (po_no, line), grp in groups.items():
            po = x.pos.get(po_no) or next((p for p in po_map.values() if p), None)
            parts: dict[str, list] = defaultdict(list)
            for c in grp["cartons"]:
                ot = {a.type for a in x.alerts if a.carton_id == c.id and a.status != "resolved"}
                parts[carton_word(c, b, missing, ot)].append(c)
            for e in grp["equipment"]:
                parts[equipment_word(e, b)].append(e)
            total_boxes = len(grp["cartons"]) or len(grp["equipment"])
            for word, items in parts.items():
                cartons = [i for i in items if isinstance(i, Carton)]
                equip = [i for i in items if isinstance(i, Equipment)]
                desc = cartons[0].item_name if cartons else equip[0].description
                pieces = sum(c.qty_in_carton for c in cartons) or len(equip)
                title = dsp.group_title(desc, pieces, len(items), total_boxes) if cartons else \
                    f"{dsp.item_name(desc)} — {dsp.qty(len(equip))}"
                codes = [c.label_code.split(":")[-1] for c in cartons] + [e.label_code for e in equip]
                ids = {c.id for c in cartons}
                eids = {e.id for e in equip}
                own_alerts = [a for a in x.alerts if a.carton_id in ids or a.equipment_id in eids]
                rel_alerts = own_alerts + [a for a in d_alerts if a.type != "short_delivery" or word == "Missing"]
                journey = _order(list(d_events) + _sighting_events(x, cartons)
                                 + _issue_events(x, d, set(codes)) + _alert_events(x, rel_alerts))
                latest = next((e for e in reversed(journey) if e.get("kind") != "booking"), None) or \
                    (journey[-1] if journey else None)
                conf = [c.location_confidence for c in cartons if c.location_confidence is not None]
                if not conf and b and b.match_confidence is not None:
                    conf = [b.match_confidence]
                row = {
                    "key": f"{d.id}|{po_no}#{line}|{word}",
                    "title": title, "item": dsp.item_name(desc, plural=pieces > 1),
                    "status_word": word, "status_level": LEVEL.get(word, "info"),
                    "place": _place(x, word, items, b),
                    "time": latest["time"] if latest else "", "at": latest["at"] if latest else None,
                    "delivery": dsp.delivery_name(d),
                    "clip": _clip(x, journey, LEVEL.get(word, "info")), "journey": journey,
                    "details": {
                        "delivery_id": d.id, "booking_id": b.id if b else None,
                        "carrier": dsp.plain(b.carrier) if b else None,
                        "supplier": dsp.supplier(po) if po else None, "po": po_no, "po_line": line,
                        "part_number": (cartons[0].part_number if cartons else None),
                        "description": desc, "cartons": [c.label_code for c in cartons],
                        "equipment": [{"tag": e.tag, "label": e.label_code, "serial": e.received_serial or e.expected_serial,
                                       "install_room": e.install_room_id} for e in equip],
                        "statuses": {c.label_code.split(":")[-1]: c.status for c in cartons} | {e.tag: e.status for e in equip},
                        "destination": sorted({c.dest_shelf_id or f"L{c.dest_level}" for c in cartons} |
                                              {e.install_room_id for e in equip}),
                        "booking_status": b.status if b else None,
                        "confidence": round(min(conf), 3) if conf else None,
                        "alerts": [{"id": a.id, "type": a.type, "status": a.status, "message": a.message} for a in rel_alerts],
                        "sources": _sources(d, b, po, line, codes, rel_alerts),
                    },
                }
                row["report"] = _report(row, cartons, x.n.cam_cfg)
                row["_day"] = (b.slot_start.date() if b else None,
                               {datetime.fromisoformat(e["at"]).date() for e in journey if e.get("at")})
                rows.append(row)
    if date == "today":
        rows = [r for r in rows if r["_day"][0] == today or today in r["_day"][1]]
    if status:
        st = status.strip().lower()
        rows = [r for r in rows if r["status_word"].lower() == st or r["status_level"] == st]
    if q:
        ql = q.strip().lower()
        rows = [r for r in rows if ql in r["title"].lower() or ql in r["item"].lower() or ql in r["delivery"].lower()]
    rows.sort(key=lambda r: (RANK[r["status_level"]], -(datetime.fromisoformat(r["at"]).timestamp() if r["at"] else 0)))
    counts: dict[str, int] = defaultdict(int)
    for r in rows:
        r.pop("_day", None)
        counts[r["status_word"]] += 1
    return {"rows": rows, "counts": dict(counts), "now": clock.iso(clock.now()), "date": date,
            "status_words": list(LEVEL)}
