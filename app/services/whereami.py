"""'Where am I?': a box and the shelf it is at (marker, shelf label or picked by hand) -> is it in the right place?

`check` only answers. Nothing is written unless save=True (the phone's Save location button); then the normal carton
rules run, so a box on the wrong shelf raises the usual alert and a box on the right one closes it."""
from __future__ import annotations

import re
import time
from datetime import datetime
from typing import Any

from sqlmodel import select

from app import clock
from app import display as dsp
from app.db import session, write_lock
from app.envelope import Envelope, env, gate
from app.models import Carton, Shelf, Sighting
from app.rules import cartons as rules
from app.services import bim, challans

# How sure we are of the place, by how it was given. Multiplied by how the box code was given.
PLACE = {"aruco": 0.95, "shelf_qr": 0.95, "manual": 0.8, "shelf_text": 0.8}
BOX = {"box_qr": 1.0, "box_typed": 0.98}
HOW = {"aruco": "shelf marker scanned", "shelf_qr": "shelf label scanned", "manual": "picked by hand", "shelf_text": "shelf name read"}


def shelves() -> list[dict[str, Any]]:
    with session() as s:
        rows = s.exec(select(Shelf).order_by(Shelf.level, Shelf.id)).all()
    return [{"id": x.id, "level": x.level, "level_name": dsp.level(x.level) if x.level else "Ground floor",
             "name": dsp.place(x.id), "marker_id": x.marker_id} for x in rows]


def _shelf(shelf: str | None, marker_id: int | None, label: str | None, text: bool = False) -> tuple[Shelf | None, str | None]:
    """The shelf and how it was given. The caller cannot claim a better source than the one it sent."""
    with session() as s:
        if marker_id is not None:
            return s.exec(select(Shelf).where(Shelf.marker_id == marker_id)).first(), "aruco"
        if label:
            return s.get(Shelf, label.strip().upper().removeprefix("KYS1:")), "shelf_qr"
        if shelf:
            return s.get(Shelf, shelf.strip().upper()), "shelf_text" if text else "manual"
    return None, None


def _directions(dest: str, level: int) -> list[str]:
    """From any floor: the hoist, the store door, the aisle."""
    r = bim.route3d(dest, "HOIST-L0")
    to = dsp.level(level) if level else "the ground floor"
    return [f"Take the hoist to {to}."] + [re.sub(r" \(about [^)]*\)", "", x) for x in r["steps"][-2:]] if r else []


def check(code: str, shelf: str | None = None, marker_id: int | None = None, label: str | None = None,
          typed: bool = False, actor: str = "RCV-01", save: bool = False, box: tuple[str, float] | None = None,
          taken_at: datetime | None = None, text: bool = False) -> Envelope:
    """`box` = how the box was identified and how sure that is (an uploaded photo); `taken_at` = when the photo was
    taken: an older photo never replaces a newer place. `text` = `shelf` was read from its printed name."""
    t0 = time.perf_counter()
    short = code.strip().upper().removeprefix("KYC1:")
    here, found_by = _shelf(shelf, marker_id, label, text)
    models = ["rules"] + (["aruco"] if found_by == "aruco" else [])
    box_by, box_conf = box or (("box_typed", BOX["box_typed"]) if typed else ("box_qr", BOX["box_qr"]))
    with session() as s:
        c = s.exec(select(Carton).where(Carton.label_code == f"KYC1:{short}")).first()
    if c is None:
        return env("unmatched", f"{short} is not in any order.", confidence=0.0, started=t0, models=models,
                   human_action="Do not put it away. Ask a supervisor to check the paperwork.",
                   data={"code": short, "result": "unknown_box", "saved": False})
    dest = c.dest_shelf_id
    item = f"{c.item_name[0].upper() + c.item_name[1:]} {short}"
    sources = rules.carton_sources(c)
    data: dict[str, Any] = {"code": short, "item": c.item_name, "you_are_at": None, "found_by": found_by,
                            "marker_id": marker_id, "dest_level": c.dest_level, "dest_shelf": dest}
    w = challans.written(short)
    if w:
        data.update(box_challan_no=w["box"]["challan_no"], main_challan_no=w["main"]["challan_no"],
                    challan_place=w["box"]["place_at"])
        sources.append({"type": "box_challan", "id": w["box"]["challan_no"], "ref": f"place at {w['box']['place_at']}"})
    goes = dsp.place(dest) if dest else dsp.level(c.dest_level)

    if here is None:
        if found_by:
            given = f"Marker {marker_id}" if found_by == "aruco" else (label or shelf or "")
            return env("unmatched", f"{given} is not a shelf on this site.", confidence=0.0, started=t0, models=models,
                       human_action="Scan the marker on the shelf, or pick the shelf from the list.", sources=sources,
                       data={**data, "result": "unknown_place", "saved": False})
        pin = next((p for p in bim.pins() if p["id"] == short), {})
        last = pin.get("place_name") if pin.get("seen") else None
        conf = min(0.59, float(pin.get("confidence") or 0.0)) if last else 0.0  # an old place is never "confirmed"
        ans = f"{item} belongs on {goes}. " + (f"Last seen at {last} at {pin['last_seen_time']}." if last else
                                               "It has not been seen on a floor yet.")
        return env("needs_human", ans, confidence=conf, started=t0, models=models, sources=sources,
                   factors={"last_seen": round(conf, 3)}, human_action="Say where you are: scan the shelf marker or pick the shelf.",
                   data={**data, "last_seen_at": last, "result": "place_needed", "saved": False})

    at = dsp.place(here.id)
    right = here.id == dest
    result = "correct" if right else "wrong_shelf" if here.level == c.dest_level else "wrong_floor"
    conf = round(PLACE[found_by] * box_conf, 3)
    sources.append({"type": {"aruco": "shelf_marker", "shelf_qr": "shelf_label", "manual": "person", "shelf_text": "shelf_text"}[found_by],
                    "id": str(marker_id) if found_by == "aruco" else here.id if found_by == "shelf_qr" else actor,
                    "ref": f"{HOW[found_by]}: {here.id}", "timestamp": clock.iso(clock.now())})
    data.update(you_are_at=here.id, you_are_at_name=at, marker_id=here.marker_id, result=result, saved=False,
                suggestion="Leave it here." if right else f"{'Move' if result == 'wrong_shelf' else 'Take'} it to {goes}.")
    if result == "wrong_floor" and dest:
        data["directions"] = _directions(dest, c.dest_level)
    if save and taken_at and c.last_seen_at and taken_at < c.last_seen_at:
        save = False
        data["not_saved"] = f"A newer place is on record ({dsp.time12(c.last_seen_at)}). Nothing was changed."
    if save:
        data.update(saved=True, saved_by=actor, saved_at=clock.iso(clock.now()), alert=_save(c, here, conf, f"PHONE:{actor}", taken_at))
    factors = {box_by: round(box_conf, 3), f"place_{found_by}": PLACE[found_by]}

    if right:
        status = "ok" if save else gate(conf)
        ans = f"{item} is on {at}. That is the right shelf." + (" Location saved." if save else "")
        act = None if status == "ok" else "Check the name on the shelf, then press Save location."
    else:
        status = "needs_human"
        ans = f"{item} is on {at}. It belongs on {goes}." + (" Location saved." if save else "")
        act = data["suggestion"] + (" Then scan it again there." if save else
                                    f" If it has to stay on {at}, press Save location.")
    return env(status, ans, confidence=conf, factors=factors, human_action=act, data=data, sources=sources,
               models=models, started=t0)


def _save(c: Carton, here: Shelf, conf: float, camera_id: str, taken_at: datetime | None) -> str | None:
    """Record the place through the normal rules; returns the rule that fired when it is the wrong place."""
    e = rules.handle(rules.CartonObservation(code=c.label_code, camera_id=camera_id, source="map",
                                             shelf_id=here.id, resting=True, read_count=2, level=here.level))
    with write_lock, session() as s:  # keep the confidence of how the place was given, not a flat 1.0
        cc = s.get(Carton, c.id)
        cc.last_read_quality = cc.location_confidence = conf
        if taken_at:
            cc.last_seen_at = taken_at
            last = s.exec(select(Sighting).where(Sighting.carton_id == c.id).order_by(Sighting.id.desc())).first()
            last.seen_at = taken_at
            s.add(last)
        s.add(cc)
        s.commit()
    return "wrong_shelf" if e.data.get("rule") == "wrong_shelf" else None
