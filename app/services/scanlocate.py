"""A code scanned by a phone camera (or a shared-camera stream) -> where it is, pushed live to the dashboards.

Read-only: nothing here writes to the site records (the phone's own tabs do their own, confirmed, writes).

Locations come from the same data the 3D site uses (database shelves/rooms + bim.items()), not only the 2D plan:
the 2D plan covers a few levels and shelves, the 3D model and the dataset cover every level (0-4) and all shelves.
`has_map` says whether the 2D plan can show the result; when it can't, clients fall back to the 3D view."""
from __future__ import annotations

import re
import threading
import time
from collections import deque
from typing import Any

from sqlmodel import select

from app.alerts import sse
from app import display as dsp
from app.db import session
from app.models import Carton, DeliveryBooking, Equipment, Room, Shelf
from app.services import bim, equipment, sitemap

CODE_RE = re.compile(r"^KY[CVESR]1:[A-Z0-9-]{2,20}$")
RECENT: deque[dict[str, Any]] = deque(maxlen=20)
UNKNOWN_DEMO = "KYC1:ZZ9999"
_lock = threading.Lock()


def _clean_actor(actor: str | None) -> str:
    return re.sub(r"[^A-Za-z0-9 _-]", "", actor or "")[:24] or "phone"


def _place_row(label: str) -> dict[str, Any] | None:
    """A shelf (KYS1:) or room (KYR1:) label -> place, from the 2D plan first, else the database."""
    pid = sitemap.place_from_label(label)
    if pid:
        p = sitemap.places()[pid]
        return {"place": pid, "name": sitemap.name(pid), "level": p["level"], "has_map": True}
    code = label.split(":", 1)[1]
    with session() as s:
        row = (s.exec(select(Shelf).where(Shelf.code == code)).first() if label.startswith("KYS1:")
               else s.exec(select(Room).where(Room.code == code)).first())
    if not row:
        return None
    return {"place": row.id, "name": row.display_name or getattr(row, "name", None) or row.code, "level": row.level,
            "has_map": row.id in sitemap.places()}


def locate(code: str) -> dict[str, Any]:
    """Resolve a decoded code: a shelf/room label is a place; a carton or equipment label is an item."""
    c = code.strip().upper()
    out: dict[str, Any] = {"code": c, "kind": "unknown", "pin_id": None, "title": None, "level": None, "place": None,
                           "place_name": None, "status": "info", "has_map": False,
                           "answer": f"{c} is not a known site label."}
    if c.startswith(("KYS1:", "KYR1:")):
        pl = _place_row(c)
        if pl:
            out.update(kind="place", place=pl["place"], place_name=pl["name"], level=pl["level"], status="ok",
                       has_map=pl["has_map"], on_plan=pl["has_map"], answer=f"You are at {pl['name']}.")
        return out
    if c.startswith("KYV1:"):
        with session() as s:
            b = s.exec(select(DeliveryBooking).where(DeliveryBooking.pass_code == c)).first()
        return {**out, "kind": "pass", "level": 0, "has_map": True,
                "answer": f"Gate pass {c.split(':')[1]}" + (f" for {b.delivery_id}." if b else " scanned (not in the bookings).")}
    pin_id = None
    if c.startswith("KYC1:"):
        pin_id = c.split(":")[1]
    elif c.startswith("KYE1:"):
        e = equipment.find(c)
        pin_id = e.tag if e else None
    it = next((x for x in bim.items() if x["id"] == pin_id), None) if pin_id else None
    if not it:
        return out
    pin = next((p for p in sitemap.item_pins() if p["id"] == pin_id), {})
    level = it.get("level")
    if level is None:
        level = pin.get("should_be_level")
    if level is None and it.get("should_be_place"):
        row = _place_row(f"KYS1:{it['should_be_place']}") if "-" in it["should_be_place"] else None
        level = row["level"] if row else None
    where = it.get("place_name") if it.get("pos") else None  # seen somewhere the 3D model can place
    should = it.get("should_be") or "its destination"
    if where:
        answer = f"{it['title']}: last seen at {where}."
    elif pin.get("seen"):
        answer = f"{it['title']}: scanned, but its spot on site isn't known yet. It should be at {should}."
    else:
        answer = f"{it['title']}: not seen on site yet. It should be at {should}."
    out.update(kind="equipment" if c.startswith("KYE1:") else "item", pin_id=pin_id, title=it["title"], level=level,
               place=it.get("place") if where else it.get("should_be_place"), place_name=where or should,
               status=it.get("status", "info"), answer=answer, seen=bool(where),
               has_map=level in sitemap.levels())
    return out


def announce(code: str, actor: str | None = None, mode: str | None = None) -> dict[str, Any]:
    """Resolve a scan, remember it, and tell every open dashboard (SSE event `phone_scan`)."""
    info = locate(code)
    info.update(actor=_clean_actor(actor), mode=re.sub(r"[^a-z0-9:_-]", "", (mode or "").lower())[:24],
                at=round(time.time(), 1))
    with _lock:
        RECENT.appendleft(info)
    sse.publish("phone_scan", info)
    return info


def recent() -> list[dict[str, Any]]:
    """The last scans, newest first. Each row's answer says what was true when it was scanned; its status is the
    box's status now, so a box moved back to its shelf (or a resolved alert) is no longer shown red."""
    with _lock:
        rows = [dict(r) for r in RECENT]
    ids = {r["pin_id"] for r in rows if r.get("pin_id") and r.get("kind") in ("item", "equipment")}
    if ids:
        now = {it["id"]: it.get("status", "info") for it in bim.items() if it["id"] in ids}
        for r in rows:
            if r.get("pin_id") in now:
                r["status_at_scan"] = r.get("status")
                r["status"] = now[r["pin_id"]]
    return rows


# ---------------------------------------------------------------------------------------- demo QR codes
def _placement_demos(cartons: list[Carton], shelves: list[Shelf]) -> list[dict[str, Any]]:
    """Box + rack-sign cards for the OCR test: per level, one box on its correct rack and boxes on wrong racks
    (same level other rack, and another level). The wrong ones should be flagged; the correct one should confirm."""
    by_level: dict[int, list[str]] = {}
    for sh in shelves:
        by_level.setdefault(sh.level, []).append(sh.code)
    codes = [sh.code for sh in shelves]
    out: list[dict[str, Any]] = []
    done: set[int] = set()
    for c in cartons:
        if not c.dest_shelf_id or c.dest_level in done or c.dest_shelf_id not in codes:
            continue
        done.add(c.dest_level)
        same = [x for x in by_level.get(c.dest_level, []) if x != c.dest_shelf_id]
        other = next((x for x in codes if x[1] != str(c.dest_level)), None)
        name = c.label_code.split(":")[1]
        for rack, ok, why in ((c.dest_shelf_id, True, "correct rack"), (same[0] if same else None, False, "wrong rack, same level"),
                              (other, False, "wrong rack, other level")):
            if rack:
                out.append({"code": c.label_code, "rack": rack, "kind": "placement", "ok": ok, "level": c.dest_level,
                            "title": f"{name} on rack {rack} ({why})",
                            "hint": (f"Should say: stored on {rack} (correct shelf)." if ok else
                                     f"Should flag: belongs on {c.dest_shelf_id}, not {rack}. Move it.")})
    return out


def placement_card(code: str, rack: str) -> bytes:
    """PNG: yellow rack sign with the rack number in large print, then the box label QR."""
    import io

    import qrcode
    from PIL import Image, ImageDraw, ImageFont

    def font(size: int):
        for f in ("arialbd.ttf", "DejaVuSans-Bold.ttf", "arial.ttf"):
            try:
                return ImageFont.truetype(f, size)
            except OSError:
                continue
        return ImageFont.load_default(size=size)

    qr = qrcode.make(code, box_size=7, border=3).convert("RGB")
    w = max(640, qr.width + 40)
    img = Image.new("RGB", (w, 250 + qr.height + 60), "white")
    d = ImageDraw.Draw(img)
    d.rectangle([10, 10, w - 10, 230], fill="#facc15", outline="black", width=6)
    d.text((w // 2, 52), "RACK", font=font(44), fill="black", anchor="mm")
    d.text((w // 2, 140), rack, font=font(120), fill="black", anchor="mm")
    img.paste(qr, ((w - qr.width) // 2, 250))
    d.text((w // 2, 250 + qr.height + 25), code, font=font(30), fill="black", anchor="mm")
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def demo_codes() -> dict[str, Any]:
    """Every label in the current dataset, grouped, plus a short 'quick test' set. Built from the live database,
    so the demo QR sheet always matches the seeded project (new shelves, boxes and levels included)."""
    titles = {x["id"]: x["title"] for x in bim.items()}
    with session() as s:
        cartons = list(s.exec(select(Carton).order_by(Carton.dest_level, Carton.label_code)).all())
        shelves = list(s.exec(select(Shelf).order_by(Shelf.level, Shelf.code)).all())
        rooms = list(s.exec(select(Room).order_by(Room.level, Room.code)).all())
        eqs = list(s.exec(select(Equipment).order_by(Equipment.tag)).all())
        books = list(s.exec(select(DeliveryBooking).order_by(DeliveryBooking.delivery_id)).all())

    def carton(c: Carton) -> dict[str, Any]:
        sid = c.label_code.split(":")[1]
        dest = f"Level {c.dest_level}" + (f", shelf {c.dest_shelf_id.split('-', 1)[1]}" if c.dest_shelf_id else "")
        return {"code": c.label_code, "kind": "item", "title": titles.get(sid, c.item_name), "level": c.dest_level,
                "hint": f"Belongs on {dest}. In the hoist view of another level it is a wrong-floor alert."}

    groups = {
        "cartons": [carton(c) for c in cartons],
        "shelves": [{"code": f"KYS1:{x.code}", "kind": "place", "title": x.display_name or x.code, "level": x.level,
                     "hint": "Shelf label: sets 'you are here', or is the shelf for the aisle camera."} for x in shelves],
        "rooms": [{"code": f"KYR1:{x.code}", "kind": "place", "title": x.display_name or x.name, "level": x.level,
                   "hint": "Room label: with an equipment tag in view it checks the install room."} for x in rooms],
        "equipment": [{"code": e.label_code, "kind": "equipment", "title": f"{e.tag} · {e.description}",
                       "level": int(e.install_room_id[1]) if e.install_room_id[:1] == "L" and e.install_room_id[1:2].isdigit() else None,
                       "hint": f"Installs in {e.install_room_id}."} for e in eqs],
        "passes": [{"code": b.pass_code, "kind": "pass", "title": f"Gate pass {b.delivery_id}", "level": 0,
                    "hint": "Gate mode: reads the pass and matches the booking."} for b in books if b.pass_code],
    }
    groups["placement"] = _placement_demos(cartons, shelves)
    quick: list[dict[str, Any]] = []
    seen_levels: set[int] = set()
    for c in groups["cartons"]:
        if c["level"] not in seen_levels:
            seen_levels.add(c["level"])
            quick.append(c)
    first_shelf: dict[int, dict[str, Any]] = {}
    for sh in groups["shelves"]:
        first_shelf.setdefault(sh["level"], sh)
    quick += list(first_shelf.values()) + groups["rooms"] + groups["equipment"] + groups["passes"]
    quick.append({"code": UNKNOWN_DEMO, "kind": "unknown", "title": "Unknown box", "level": None,
                  "hint": "Not in any delivery record: shows as unmatched."})
    return {"quick": quick, "groups": groups,
            "levels": sorted({x["level"] for g in groups.values() for x in g if x["level"] is not None}),
            "counts": {k: len(v) for k, v in groups.items()}}
