"""find_material / where_does_this_go / locate (§11, §12). Fuzzy matches are never silently picked."""
from __future__ import annotations

import difflib
import re
import time
from typing import Any

from sqlmodel import select

from app import clock, devices
from app.db import session
from app.envelope import Envelope, env
from app.models import Carton, Shelf, Sighting, StorageFacility
from app.rules.cartons import carton_sources, location_confidence
from app.settings import S
from app.vision import crops

STOP = {"the", "a", "an", "where", "is", "are", "my", "of", "for", "find", "me", "box", "boxes", "carton", "cartons",
        "please", "whats", "what", "light", "up", "it", "show"}


def _norm(s: str) -> str:
    return re.sub(r"[^a-z0-9 ]", " ", s.lower()).strip()


def _code(q: str) -> str | None:
    m = re.search(r"(KYC1:)?([A-Z]{2}[0-9]{4})\b", q.upper())
    return f"KYC1:{m.group(2)}" if m else None


def _fields(c: Carton) -> list[str]:
    return [c.label_code.lower(), c.label_code.split(":")[1].lower(), c.part_number.lower(), c.item_name.lower(),
            c.po_number.lower()]


def score(query: str, c: Carton) -> float:
    q = _norm(query)
    toks = [t for t in q.split() if t not in STOP]
    if not toks:
        return 0.0
    qq = " ".join(toks)
    best = 0.0
    for f in _fields(c):
        fn = _norm(f)
        if qq == fn or qq.replace(" ", "") == fn.replace(" ", ""):
            return 1.0
        best = max(best, difflib.SequenceMatcher(None, qq, fn).ratio())
        if qq in fn and len(qq) >= 3:
            best = max(best, 0.9)
    words = set(_norm(" ".join(_fields(c))).replace("-", " ").split())
    hits = sum(1 for t in toks if t in words or any(difflib.SequenceMatcher(None, t, w).ratio() >= 0.85 for w in words))
    best = max(best, hits / len(toks) * (0.95 if hits == len(toks) else 0.8))
    return round(best, 3)


def _carton_view(c: Carton) -> dict[str, Any]:
    with session() as s:
        last = s.exec(select(Sighting).where(Sighting.carton_id == c.id).order_by(Sighting.id.desc())).first()
        fac = s.get(StorageFacility, c.dest_facility_id)
    lc = location_confidence(c.last_read_quality, c.last_seen_at)
    return {"code": c.label_code.split(":")[1], "label_code": c.label_code, "item": c.item_name,
            "part_number": c.part_number, "po": f"{c.po_number}#{c.po_line}", "delivery_id": c.delivery_id,
            "status": c.status, "dest_level": c.dest_level, "dest_shelf": c.dest_shelf_id,
            "dest_facility": fac.name if fac else c.dest_facility_id, "last_seen_at": clock.iso(c.last_seen_at),
            "last_seen_level": c.last_seen_level, "last_seen_shelf": c.last_seen_shelf_id,
            "last_seen_camera": c.last_seen_camera_id, "snapshot_url": crops.url(c.last_snapshot),
            "location_confidence": lc, "last_sighting_offset_s": last.video_offset_s if last else None}


def find_material(query: str) -> Envelope:
    t0 = time.perf_counter()
    with session() as s:
        cartons = list(s.exec(select(Carton)).all())
    code = _code(query)
    if code:
        exact = [c for c in cartons if c.label_code == code]
        scored = [(1.0, c) for c in exact]
        if not exact:
            return env("unmatched", f"No carton {code.split(':')[1]} in the records.", confidence=0.0,
                       human_action="Check the label code; it is not in any delivery.", data={"query": query})
    else:
        scored = sorted(((score(query, c), c) for c in cartons), key=lambda x: -x[0])
    hi = float(S("find.match", 0.75))
    lo = float(S("find.did_you_mean", 0.6))
    matches = [(sc, c) for sc, c in scored if sc >= hi]
    if matches:
        top = matches[0][0]
        matches = [(sc, c) for sc, c in matches if sc >= top - 0.05]
    if not matches:
        maybe = [(sc, c) for sc, c in scored if lo <= sc < hi][:3]
        if maybe:
            names = sorted({c.item_name for _, c in maybe})
            return env("needs_human", f"Not sure what '{query}' is. Did you mean: {', '.join(names)}?",
                       confidence=maybe[0][0], human_action="Pick one of the suggestions or give the carton code.",
                       data={"query": query, "did_you_mean": [_carton_view(c) | {"score": sc} for sc, c in maybe]},
                       factors={"best_ratio": maybe[0][0]}, started=t0, models=["difflib"])
        return env("unmatched", f"Nothing matches '{query}' in the orders or deliveries.", confidence=0.0,
                   human_action="Try the part number, PO or carton code.", data={"query": query}, started=t0)
    views = [_carton_view(c) | {"score": sc} for sc, c in matches]
    srcs: list[dict[str, Any]] = []
    for sc, c in matches:
        srcs += carton_sources(c)
        if c.last_seen_at:
            srcs.append({"type": "camera_frame", "id": c.last_seen_camera_id or "?", "timestamp": clock.iso(c.last_seen_at),
                         "snapshot_url": crops.url(c.last_snapshot)})
    parts = []
    min_lc = 1.0
    for v in views:
        if v["last_seen_at"]:
            where = v["last_seen_shelf"] or f"Level {v['last_seen_level']}"
            parts.append(f"{v['code']} on {where}, last seen {clock.hhmm(clock.now().fromisoformat(v['last_seen_at'][:19]))}"
                         f" (confidence {v['location_confidence']:.2f})")
            min_lc = min(min_lc, v["location_confidence"])
        else:
            parts.append(f"{v['code']} not seen on site yet (status {v['status']}); destination {v['dest_shelf']}")
            min_lc = min(min_lc, 0.0)
    item = views[0]["item"]
    ans = f"{item}: " + "; ".join(parts) + "."
    conf = matches[0][0] * (min_lc if min_lc > 0 else 1.0)
    data = {"query": query, "matches": views}
    if min_lc < float(S("thresholds.ask_human", 0.6)):
        sup = "the zone supervisor"
        lvl = views[0]["last_seen_level"] or views[0]["dest_level"]
        sup = {2: "SUP-L2", 3: "SUP-L3", 4: "SUP-L4", 1: "SUP-L1", 0: "SUP-GATE"}.get(lvl, sup)
        why = "never seen on site" if min_lc == 0 else "last sighting is old or weak"
        return env("needs_human", ans + f" Location uncertain ({why}).", confidence=max(0.0, min(conf, 0.59)),
                   data=data, sources=srcs, human_action=f"Ask {sup} to confirm where it is.", started=t0,
                   factors={"match": matches[0][0], "location_confidence": min_lc}, models=["difflib"])
    return env("ok", ans, data=data, confidence=conf, sources=srcs, started=t0,
               factors={"match": matches[0][0], "location_confidence": min_lc}, models=["difflib"])


def where_does_this_go(carton_code: str) -> Envelope:
    t0 = time.perf_counter()
    code = _code(carton_code) or carton_code.upper()
    with session() as s:
        c = s.exec(select(Carton).where(Carton.label_code == code)).first()
        shelf = s.get(Shelf, c.dest_shelf_id) if c and c.dest_shelf_id else None
        fac = s.get(StorageFacility, c.dest_facility_id) if c else None
    if c is None:
        return env("unmatched", f"{carton_code} is not in any delivery record. Do not put it away.", confidence=0.0,
                   human_action="Hand it to the gate supervisor to match against paperwork.", data={"code": carton_code},
                   started=t0)
    fl = ("GROUND FLOOR" if c.dest_shelf_id else "LAYDOWN") if c.dest_level == 0 else f"FLOOR {c.dest_level}"
    ans = f"{code.split(':')[1]} · {c.item_name} · {fl} · SHELF {c.dest_shelf_id}"
    return env("ok", ans, confidence=1.0, sources=carton_sources(c), started=t0,
               data={"code": code.split(":")[1], "item": c.item_name, "dest_level": c.dest_level,
                     "dest_shelf": c.dest_shelf_id, "dest_facility": fac.name if fac else None,
                     "marker_id": shelf.marker_id if shelf else None, "status": c.status})


def locate(carton_code: str) -> Envelope:
    t0 = time.perf_counter()
    code = _code(carton_code)
    if not code:
        f = find_material(carton_code)
        if f.status != "ok" or not f.data.get("matches"):
            return f
        code = f.data["matches"][0]["label_code"]
    with session() as s:
        c = s.exec(select(Carton).where(Carton.label_code == code)).first()
    if c is None:
        return env("unmatched", f"{carton_code} is not in the records.", confidence=0.0,
                   human_action="Check the code.", started=t0)
    shelf = c.last_seen_shelf_id or c.dest_shelf_id
    basis = "last seen" if c.last_seen_shelf_id else "destination (not seen on a shelf yet)"
    r = devices.queue_for_shelf(shelf, "blink", int(S("lights.locate_seconds", 30)), "blue",
                                reason=f"locate {code.split(':')[1]}")
    ans = (f"Blinking {shelf} for {code.split(':')[1]} ({basis})." if r["queued"]
           else f"{shelf} has no shelf light; highlighted on the virtual grid ({basis}).")
    return env("ok", ans, confidence=1.0, data={"code": code.split(":")[1], "shelf": shelf, "basis": basis, **r},
               sources=carton_sources(c) + [{"type": "device", "id": r["device_id"] or "virtual-grid", "ref": "blink 30 s"}],
               started=t0)
