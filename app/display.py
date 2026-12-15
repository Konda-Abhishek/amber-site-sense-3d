"""Plain-language display layer for supervisors.

Supervisors should never have to read codes like `BV2401`, `L2-B2` or `Z-L3`. Everything a person reads on
the dashboard or the supervisor app goes through here:

    place("L2-B2")    -> "Level 2, Shelf B2"        place("L3-PR-01") -> "Level 3 plant room"
    place("GATE-1")   -> "Gate 1 (North)"           place("Z-L3")     -> "Level 3"        place(2) -> "Level 2"
    item(carton)      -> "Ball valves (2 in)"       qty(12) -> "12 pcs"                   time12(dt) -> "2:52 pm"
    alert_message(a)  -> {"headline": "Ball valves are on the wrong floor.",
                          "line": "Seen at the Level 3 hoist at 2:41 pm. They go to Level 2, Shelf B2."}

Names come from the `display_name` columns (seeded) with a fallback generator for rows that have none.
Codes stay in the records, the MCP tools and the alert `message`; the UI shows them only under "Details".
"""
from __future__ import annotations

import re
import time
from datetime import datetime
from typing import Any

from sqlmodel import select

from app import clock

# ------------------------------------------------------------------------------------------------ names cache
_CACHE: dict[str, Any] = {"at": 0.0, "key": None, "names": None}


class Names:
    """Snapshot of the small lookup tables (shelves, rooms, gates, zones, cameras)."""

    def __init__(self) -> None:
        from app.db import session
        from app.models import Camera, Gate, Room, Shelf, Zone
        from app.settings import cameras_cfg

        with session() as s:
            self.shelves = {x.id: x for x in s.exec(select(Shelf)).all()}
            self.rooms = {x.id: x for x in s.exec(select(Room)).all()}
            self.gates = {x.id: x for x in s.exec(select(Gate)).all()}
            self.zones = {x.id: x for x in s.exec(select(Zone)).all()}
            self.cameras = {x.id: x for x in s.exec(select(Camera)).all()}
        self.cam_cfg = {c["id"]: c for c in cameras_cfg()}


def names() -> Names:
    from app.db import engine

    key = id(engine())
    if _CACHE["names"] is None or _CACHE["key"] != key or time.monotonic() - _CACHE["at"] > 5:
        _CACHE.update(names=Names(), key=key, at=time.monotonic())
    return _CACHE["names"]


def forget() -> None:
    """Drop the cache (after a re-seed)."""
    _CACHE["names"] = None


# ------------------------------------------------------------------------------------------------ places
def level(n: int | str | None) -> str:
    if n is None or n == "":
        return "Unknown level"
    n = int(n)
    return "Gates" if n == 0 else f"Level {n}"


def shelf_fallback(shelf_id: str) -> str:
    m = re.match(r"^L(\d+)-([A-Z]+\d+)$", shelf_id or "")
    return f"Level {m.group(1)}, Shelf {m.group(2)}" if m else shelf_id


def gate_fallback(gate_id: str, name: str | None = None) -> str:
    m = re.match(r"^(Gate \d+)\s+(\w+)$", name or "")
    if m:
        return f"{m.group(1)} ({m.group(2)})"
    m = re.match(r"^GATE-(\d+)$", gate_id or "")
    return f"Gate {m.group(1)}" if m else (name or gate_id)


def room_fallback(room_id: str, name: str | None = None) -> str:
    if name:
        return name
    m = re.match(r"^L(\d+)-([A-Z]+)-\d+$", room_id or "")
    kinds = {"PR": "plant room", "ELEC": "electrical room"}
    return f"Level {m.group(1)} {kinds.get(m.group(2), 'room')}" if m else room_id


def zone_fallback(zone_id: str) -> str:
    m = re.match(r"^Z-L(\d+)$", zone_id or "")
    return f"Level {m.group(1)}" if m else ("Gates" if zone_id == "Z-GATE" else zone_id)


def place(x: str | int | None, n: Names | None = None) -> str:
    """Any location key (shelf, room, gate, zone, camera id or level number) in plain words."""
    if x is None or x == "":
        return ""
    if isinstance(x, int) or (isinstance(x, str) and x.isdigit()):
        return level(int(x))
    n = n or names()
    if x in n.shelves:
        return n.shelves[x].display_name or shelf_fallback(x)
    if x in n.rooms:
        r = n.rooms[x]
        return r.display_name or room_fallback(x, r.name)
    if x in n.gates:
        g = n.gates[x]
        return g.display_name or gate_fallback(x, g.name)
    if x in n.zones:
        return n.zones[x].display_name or zone_fallback(x)
    if x in n.cameras or x in n.cam_cfg or x == "POV":
        return camera_place(x, n)
    if re.match(r"^L\d+-[A-Z]+\d+$", x):
        return shelf_fallback(x)
    if re.match(r"^L\d+-[A-Z]+-\d+$", x):
        return room_fallback(x)
    if x.startswith("GATE-"):
        return gate_fallback(x)
    if x.startswith("Z-"):
        return zone_fallback(x)
    return x


def camera_place(cam_id: str, n: Names | None = None) -> str:
    """Where a camera looks, e.g. 'Level 3 hoist', 'Gate 1 (North)', 'Level 2 store'."""
    n = n or names()
    c = n.cam_cfg.get(cam_id) or {}
    kind, lvl = c.get("kind"), c.get("level")
    if cam_id == "POV" or kind == "pov":
        return "Receiving (phone/glasses)"
    if cam_id.startswith("PHONE:"):
        return "Phone scan"
    if kind == "gate" and c.get("gate_id"):
        return place(c["gate_id"], n)
    if kind == "hoist":
        return f"Level {lvl} hoist"
    if kind == "aisle":
        return f"Level {lvl} store"
    if kind == "room":
        rooms = [r for r in n.rooms.values() if r.level == lvl]
        return place(rooms[0].id, n) if len(rooms) == 1 else f"Level {lvl} room"
    return c.get("name") or cam_id


def camera_name(cam_id: str, n: Names | None = None) -> str:
    p = camera_place(cam_id, n)
    return f"{p} camera" if not p.endswith(")") else f"{p} camera".replace(" (phone/glasses) camera", " camera (phone/glasses)")


def pov_camera_id(n: Names | None = None) -> str | None:
    n = n or names()
    return next((cid for cid, c in n.cam_cfg.items() if c.get("kind") == "pov"), None)


# ------------------------------------------------------------------------------------------------ items
_SIZE = re.compile(r"^(\d+(?:\.\d+)?)\s*(in|mm|v|kv|a)\b\s*(.*)$", re.I)
_UNITS = {"in": "in", "mm": "mm", "v": "V", "kv": "kV", "a": "A"}


def _plural_word(w: str) -> str:
    if re.search(r"(s|x|ch|sh)$", w):
        return w + "es"
    if re.search(r"[^aeiou]y$", w):
        return w[:-1] + "ies"
    return w + "s"


def item_name(description: str, plural: bool = False) -> str:
    """PO line description in plain words: '2in ball valve' -> 'Ball valve (2 in)' / 'Ball valves (2 in)'."""
    d = re.sub(r"\s*\(sample\)", "", description or "").strip()
    size = None
    m = _SIZE.match(d)
    if m and m.group(3):
        size, d = f"{m.group(1)} {_UNITS[m.group(2).lower()]}", m.group(3)
    words = d.split()
    # equipment names end in a tag (CH-2, SWGR-A): never pluralised
    if plural and words and not re.search(r"[-\d]", words[-1]) and words[-1].isalpha():
        words[-1] = _plural_word(words[-1])
    d = " ".join(words)
    d = d[:1].upper() + d[1:]
    return f"{d} ({size})" if size else d


def item(carton: Any, plural: bool | None = None) -> str:
    """A carton's item name; plural when the box holds more than one piece."""
    p = (getattr(carton, "qty_in_carton", 1) or 1) > 1 if plural is None else plural
    return item_name(getattr(carton, "item_name", "") or "", plural=p)


def qty(n: int, unit: str = "pc") -> str:
    plural = {"pc": "pcs", "box": "boxes", "unit": "units"}.get(unit, unit + "s")
    return f"{n} {unit if n == 1 else plural}"


def group_title(description: str, pieces: int, boxes_here: int, boxes_in_group: int) -> str:
    """Title for a row of cartons of one PO line in one delivery.

    'Ball valves (2 in) — 12 pcs' (one box) · 'Ball valves (2 in) — 24 pcs in 2 boxes' (all boxes, same state)
    'AHU-3 damper kit — 1 of 2 boxes' (only some of the boxes are in this state)
    """
    if boxes_here < boxes_in_group:
        return f"{item_name(description)} — {boxes_here} of {qty(boxes_in_group, 'box')}"
    name = item_name(description, plural=pieces > 1)
    if boxes_here > 1:
        return f"{name} — {qty(pieces)} in {qty(boxes_here, 'box')}"
    return f"{name} — {qty(pieces)}"


def delivery_name(d: Any) -> str:
    """'Ferguson valves + dampers' (the delivery's event name without '(sample)')."""
    name = getattr(d, "event_name", None) or str(d or "")
    return re.sub(r"\s*\(sample\)", "", name).strip()


def dest_of(d: Any) -> str:
    """Where a delivery is going, in words: 'the Level 2 store' / 'the laydown area'."""
    from app.db import session
    from app.models import StorageFacility

    with session() as s:
        fac = s.get(StorageFacility, d.storage_facility_id) if getattr(d, "storage_facility_id", None) else None
    if not fac or not fac.level:
        return "the laydown area"
    return f"the {level(fac.level)} store"


_PLACE_CODE = re.compile(r"\b(L\d-[A-Z]+-\d{2}|L\d-[A-Z]+\d+|GATE-\d|Z-L\d|Z-GATE)\b")
_HHMM = re.compile(r"\b([01]?\d|2[0-3]):([0-5]\d)\b(?!\s*(?:am|pm|a\.m|p\.m))", re.I)


def plain_codes(text: str | None) -> str:
    """Chat wording: place codes -> names, 24 h times -> 12 h, no label prefixes. Tool answers keep their codes
    (MCP contract); this is only applied to what a person reads in Amber's chat."""
    s = text or ""
    s = s.replace("KYC1:", "")
    s = re.sub(r"\bSHELF\s+(?=L\d-)", "", s)
    s = re.sub(r"\bFLOOR (\d)\b", lambda m: level(int(m.group(1))), s)
    s = re.sub(r"\bLAYDOWN\b", "Laydown", s)
    s = _PLACE_CODE.sub(lambda m: place(m.group(1)) or m.group(1), s)
    s = re.sub(r"\bon (Gate \d \(\w+\))", r"at \1", s)
    s = _HHMM.sub(lambda m: time12(datetime(2000, 1, 1, int(m.group(1)), int(m.group(2)))), s)
    s = re.sub(r"\bstatus (\w+_\w+)\b", lambda m: "status " + m.group(1).replace("_", " "), s)
    return s


def plain(text: str | None) -> str:
    """Drop the '(sample)' marker from synthetic names."""
    return re.sub(r"\s*\(sample\)", "", text or "").strip()


def supplier(po: Any) -> str:
    return plain(getattr(po, "supplier", ""))


def role(role_id: str | None) -> str:
    """'SUP-L2' -> 'Level 2 supervisor', 'RCV-01' -> 'Receiver'."""
    if not role_id:
        return "someone"
    if role_id.startswith("SUP-GATE"):
        return "Gate supervisor" + (" (backup)" if role_id.endswith("-B") else "")
    m = re.match(r"^SUP-L(\d+)$", role_id)
    if m:
        return f"Level {m.group(1)} supervisor"
    return {"RCV-01": "Receiver", "LEAD-LOG": "Logistics lead", "PM-01": "Project manager",
            "DASHBOARD": "Dashboard", "system": "Amber"}.get(role_id, role_id)


# ------------------------------------------------------------------------------------------------ time
def time12(dt: datetime | str | None) -> str:
    """'2:52 pm'."""
    if dt is None or dt == "":
        return ""
    if isinstance(dt, str):
        try:
            dt = datetime.fromisoformat(dt)
        except ValueError:
            return dt
    h = dt.hour % 12 or 12
    return f"{h}:{dt.minute:02d} {'am' if dt.hour < 12 else 'pm'}"


def span12(a: datetime | None, b: datetime | None) -> str:
    """'3:00–3:30 pm' (am/pm said once when both ends share it)."""
    if not a or not b:
        return time12(a or b)
    x, y = time12(a), time12(b)
    return f"{x[:-3]}–{y}" if x[-2:] == y[-2:] else f"{x}–{y}"


# ------------------------------------------------------------------------------------------------ alerts
def _verb(name: str) -> str:
    return "are" if name.split(" (")[0].endswith("s") else "is"


def _pron(name: str) -> str:
    return "They" if _verb(name) == "are" else "It"


def _offset(env: dict) -> float | None:
    for s in env.get("sources") or []:
        if s.get("type") == "camera_frame" and s.get("offset_s") is not None:
            return float(s["offset_s"])
    return None


def alert_message(a: Any, n: Names | None = None) -> dict[str, str]:
    """Short headline + one line for an alert, from its type, envelope data and the linked records."""
    from app.db import session
    from app.models import Carton, Delivery, DeliveryBooking, Equipment, PurchaseOrder

    n = n or names()
    env: dict = a.envelope or {}
    data: dict = env.get("data") or {}
    at = time12(a.created_at)
    with session() as s:
        c = s.get(Carton, a.carton_id) if a.carton_id else None
        b = s.get(DeliveryBooking, a.booking_id) if a.booking_id else None
        if b is None and data.get("booking_id"):
            b = s.get(DeliveryBooking, data["booking_id"])
        did = (b.delivery_id if b else None) or data.get("delivery_id") or (c.delivery_id if c else None)
        d = s.get(Delivery, did) if did else None
        eq = s.get(Equipment, a.equipment_id) if a.equipment_id else None
        po = s.get(PurchaseOrder, d.po_ids[0]) if d and d.po_ids else None
    things = item(c, plural=True) if c else ""
    deliv = delivery_name(d) if d else "A delivery"
    cam = camera_place(a.camera_id, n) if a.camera_id else ""
    t = a.type
    h, line = "", ""
    if t == "wrong_floor" and c:
        h = f"{things} {_verb(things)} on the wrong floor."
        line = (f"Seen at the {cam} at {at}. {_pron(things)} go to "
                f"{place(c.dest_shelf_id, n) if c.dest_shelf_id else level(c.dest_level)}.")
    elif t == "wrong_shelf" and c:
        h = f"{things} {_verb(things)} on the wrong shelf."
        line = (f"Seen on {place(data.get('seen_shelf') or c.last_seen_shelf_id, n)} at {at}. "
                f"{_pron(things)} go on {place(c.dest_shelf_id, n)}.")
    elif t == "carton_not_arrived" and c:
        h = f"{things} haven't reached {level(c.dest_level)}."
        line = f"Received at {time12(c.received_at)}, but not seen on {level(c.dest_level)} since."
    elif t == "carton_cannot_determine" and c:
        h = f"Can't tell if {things.lower()} reached {level(c.dest_level)}."
        line = f"No camera on {level(c.dest_level)} was online. Check {place(c.dest_shelf_id, n) or 'the store'} by hand."
    elif t == "put_away_confirmed" and c:
        h = f"{things} put away."
        line = f"On {place(c.dest_shelf_id, n)} at {at}."
    elif t == "vehicle_arrived":
        g = place(data.get("gate_id") or (b.arrived_gate_id if b else ""), n)
        h = f"{deliv} arrived at {g}."
        boxes = data.get("cartons")
        line = f"At {at}" + (f", {qty(boxes, 'box')}" if boxes else "") + (f" for {dest_of(d)}" if d else "") + "."
    elif t == "vehicle_early" and b:
        h = f"{deliv} arrived early."
        line = f"Arrived at {at}; its slot starts at {time12(b.slot_start)}."
    elif t == "vehicle_wrong_gate" and b:
        why = " (crane access)" if b.needs_crane else " (hoist access)" if b.needs_hoist else ""
        h = f"{deliv} is at the wrong gate."
        line = (f"It's at {place(data.get('gate_id') or b.arrived_gate_id, n)}, but booked for "
                f"{place(b.expected_gate_id, n)}{why}. Redirect the driver.")
    elif t == "vehicle_needs_confirm":
        g = place(data.get("gate_id"), n) or cam
        h = "Check this truck's plate."
        line = f"The plate at {g} wasn't read clearly. Is it the {deliv} delivery? Compare the photo or scan the gate pass."
    elif t == "unexpected_vehicle":
        g = place(data.get("gate_id"), n) or cam or "the gate"
        h = f"Unexpected truck at {g}."
        line = "It doesn't match any booking. Check the driver's paperwork before letting it in."
    elif t == "left_without_unloading" and b:
        h = f"{deliv} left before unloading."
        line = f"The truck left at {time12(b.exited_at) or at} before the delivery was received."
    elif t == "vehicle_not_arrived" and b:
        h = f"{deliv} hasn't arrived."
        line = f"It was due {span12(b.slot_start, b.slot_end)} at {place(b.expected_gate_id, n)}. No matching truck at any gate."
    elif t == "vehicle_cannot_determine" and b:
        h = f"Can't tell if {deliv} arrived."
        line = f"The {place(b.expected_gate_id, n)} camera was offline during its slot. Ask the gate."
    elif t == "slot_conflict" and b:
        lift = "crane" if b.needs_crane else "hoist"
        m = re.search(r"booked for '([^']+)'", a.message or "")
        h = f"{deliv} clashes with a {lift} booking."
        line = f"It needs the {lift} {span12(b.slot_start, b.slot_end)}, but the {lift} is booked" + (
            f" for {m.group(1).replace(' (sample)', '')}." if m else " then.")
    elif t == "short_delivery":
        missing = [x for x in (data.get("missing") or [])]
        with session() as s:
            rows = [s.exec(select(Carton).where(Carton.label_code == f"KYC1:{m}")).first() for m in missing]
        what = sorted({item_name(r.item_name) for r in rows if r})
        h = f"{deliv} is short."
        line = (f"Counted {len(data.get('seen') or [])} of {data.get('expected', '?')} boxes. "
                f"Missing: {', '.join(what) or qty(len(missing), 'box')}.")
    elif t == "damaged":
        note = (a.message or "").split("reported damaged:", 1)[-1].strip()
        h = f"{item(c) if c else 'A box'} reported damaged."
        line = f"“{note}” — {role(a.created_by)}, {at}."
    elif t == "count_mismatch":
        sh = data.get("shelf")
        h = f"Box count doesn't match on {place(sh, n)}."
        line = f"The camera sees {data.get('seen', '?')}, the records say {data.get('recorded', '?')}. Count the shelf."
    elif t == "unidentified_object":
        sh = data.get("shelf")
        h = f"Unlabelled box on {place(sh, n) if sh else cam or 'a shelf'}."
        line = "It isn't in any delivery record. Scan it or label it."
    elif t == "serial_mismatch" and eq:
        h = f"{item_name(eq.description)}: serial doesn't match the order."
        line = "The nameplate shows a different serial from the equipment register. Hold the receipt."
    elif t == "wrong_room" and eq:
        h = f"{item_name(eq.description)} is in the wrong room."
        line = (f"Seen in {place(data.get('seen_room') or eq.installed_room_id, n)} at {at}. "
                f"It goes in {place(eq.install_room_id, n)}. Stop the install.")
    elif t == "supervisor_report":
        m = re.match(r"\[human-reported by ([^\]]+)\]\s*([^:]+):\s*(.*)$", a.message or "", re.S)
        who, kind, note = (m.group(1), m.group(2), m.group(3)) if m else (a.created_by, "report", a.message)
        h = f"{role(who)} reported: {kind.replace('_', ' ')}."
        line = (note or "").strip() + (f" ({place(a.zone_id, n)})" if a.zone_id else "")
    elif t == "amber_message":
        m = re.match(r"\[message via Amber from ([^\]]+)\]\s*(.*)$", a.message or "", re.S)
        who, note = (m.group(1), m.group(2)) if m else (a.created_by, a.message)
        h = f"Message from {role(who) if who != 'amber' else 'Amber'}."
        line = (note or "").strip()
    elif t == "move_request":
        h = f"Move request: box {data.get('carton', '?')} to {place(data.get('shelf'), n) or data.get('shelf', '?')}."
        line = (f"{data.get('item') or 'Box'}. Asked by {role(a.created_by)} via Amber at {at}. "
                "Not confirmed moved yet: move it, then resolve.")
    elif t == "instruction":
        h = f"Instruction from {role(a.created_by)}."
        line = f"“{data.get('heard') or a.message}” (via Amber at {at}). Not done yet: do it, then resolve."
    elif t == "item_not_here" and c:
        h = f"{things} not where the map shows."
        line = f"{role(a.created_by)} looked at {time12(a.created_at)} and couldn't find {_pron(things).lower() if _pron(things) == 'It' else 'them'}. Check {place(c.last_seen_shelf_id, n) if c.last_seen_shelf_id else level(c.last_seen_level if c.last_seen_level is not None else c.dest_level)}."
    if not h:  # generic fallback: type in words, original message as the line
        h = (t or "alert").replace("_", " ").capitalize() + "."
        line = a.message or ""
    return {"headline": h, "line": line}


def alert_dict_extra(a: Any, n: Names | None = None) -> dict[str, Any]:
    """Display fields the web UI adds to an alert dict (never sent through MCP)."""
    m = alert_message(a, n)
    off = _offset(a.envelope or {})
    return {"display_message": f"{m['headline']} {m['line']}".strip(), "display": {
        **m, "time": time12(a.created_at), "place": place(a.zone_id, n) if a.zone_id else "",
        "camera_id": a.camera_id, "offset_s": off}}
