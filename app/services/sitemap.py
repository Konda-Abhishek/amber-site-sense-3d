"""'Find it' map: floor plans (config/site_map.yaml), item and alert pins, and walking routes.

Pins are honest about how well we know a location:
  * a **sharp pin** when the item was last seen resting on a known shelf (aisle camera or a phone scan there);
  * a **shaded circle** when it was only seen passing a hoist, a gate, receiving or somewhere in a store, with a
    radius that shows how big the area is.
Confidence is the stored location confidence (read quality decayed with age), lowered when someone reports
"Not here". Items never seen on site have no pin; their destination is listed instead.
"""
from __future__ import annotations

import heapq
import math
import re
import time
from functools import lru_cache
from typing import Any

import yaml
from sqlmodel import select

from app import clock
from app import display as dsp
from app.db import session, write_lock
from app.envelope import Envelope, env
from app.models import Alert, Carton, Equipment, Shelf, Sighting
from app.settings import ROOT, cameras_cfg

M_PER_UNIT = 0.05  # 1000 map units across a floor ~ 50 m
RADIUS = {"exact": 0, "room": 45, "gate": 55, "receiving": 55, "hoist": 60, "store": 110}


@lru_cache
def cfg() -> dict[str, Any]:
    with open(ROOT / "config" / "site_map.yaml", encoding="utf-8") as f:
        return yaml.safe_load(f)


def levels() -> list[int]:
    return [lv["level"] for lv in cfg()["levels"]]


def places() -> dict[str, dict[str, Any]]:
    return cfg()["places"]


def name(pid: str) -> str:
    p = places().get(pid, {})
    if p.get("label"):
        return p["label"]
    return dsp.place(pid) or pid


def _cams() -> dict[str, dict[str, Any]]:
    return {c["id"]: c for c in cameras_cfg()}


# ------------------------------------------------------------------------------------------------ where things are
def seen_place(cam_id: str | None, shelf_id: str | None, level: int | None) -> tuple[str | None, str]:
    """(place id, accuracy) for a sighting: exact on a known shelf, an area otherwise."""
    pl = places()
    if shelf_id and shelf_id in pl:
        return shelf_id, "exact"
    cam = _cams().get(cam_id or "") or {}
    kind = "pov" if cam_id == "POV" else cam.get("kind")
    if kind == "hoist":
        pid = f"HOIST-L{cam.get('level', level)}"
        return (pid if pid in pl else None), "hoist"
    if kind == "gate":
        return cam.get("gate_id"), "gate"
    if kind == "pov":
        return "RECEIVING", "receiving"
    if kind == "aisle":
        pid = f"L{cam.get('level', level)}-STORE"
        return (pid if pid in pl else None), "store"
    if kind == "room":
        rooms = [k for k, v in pl.items() if v.get("kind") == "room" and v.get("level") == cam.get("level")]
        return (rooms[0] if rooms else None), "room"
    return None, "unknown"


def _carton_pin(c: Carton, open_types: set[str], last: Sighting | None) -> dict[str, Any] | None:
    from app.amber.actions import clip_payload
    from app.rules.cartons import location_confidence

    pl = places()
    dest = c.dest_shelf_id if c.dest_shelf_id in pl else None
    base = {"id": c.label_code.split(":")[-1], "kind": "item", "title": dsp.item(c),
            "should_be": dsp.place(c.dest_shelf_id) if c.dest_shelf_id else dsp.level(c.dest_level),
            "should_be_place": dest, "should_be_level": c.dest_level}
    if not c.last_seen_at or last is None:
        return {**base, "seen": False, "status": "info",
                "status_word": "Arrived, not seen on a floor yet" if c.last_seen_at else "Not seen yet"}
    pid, acc = seen_place(last.camera_id, last.shelf_id, last.level)
    wrong_level = last.level is not None and last.level != c.dest_level
    if "wrong_floor" in open_types or wrong_level:
        status, word = "crit", "Wrong floor"
    elif "wrong_shelf" in open_types or c.status == "misplaced":
        status, word = "crit", "Wrong shelf"
    elif last.shelf_id and last.shelf_id == c.dest_shelf_id and c.status in ("stored", "received", "in_transit"):
        status, word = "ok", "Stored"
    else:
        status, word = "info", "On the way"
    conf = location_confidence(c.last_read_quality, last.seen_at)
    cam = last.camera_id or ""
    how = ("phone scan" if cam.startswith("PHONE:") else
           f"{dsp.camera_name(dsp.pov_camera_id() if cam == 'POV' else cam)}" if cam else "record")
    clip = None
    if last and last.video_offset_s is not None:
        cid = dsp.pov_camera_id() if last.camera_id == "POV" else last.camera_id
        clip = clip_payload(cid, last.video_offset_s, last.seen_at, f"{dsp.item(c)} last seen", status)
    p = pl.get(pid or "")
    return {**base, "seen": True, "status": status, "status_word": word, "place": pid,
            "place_name": name(pid) if pid else "", "level": p["level"] if p else c.last_seen_level,
            "x": p["x"] if p else None, "y": p["y"] if p else None, "accuracy": acc, "radius": RADIUS.get(acc, 0),
            "last_seen": clock.iso(last.seen_at), "last_seen_time": dsp.time12(last.seen_at), "source": how,
            "confidence": conf, "clip": clip, "misplaced": status == "crit"}


def _equipment_pin(e: Equipment, open_types: set[str], seen_at: Any = None) -> dict[str, Any] | None:
    pl = places()
    base = {"id": e.tag, "kind": "equipment", "title": dsp.item_name(e.description),
            "should_be": dsp.place(e.install_room_id) + ("" if e.install_room_id in pl else " (not on the map yet)"),
            "should_be_place": e.install_room_id if e.install_room_id in pl else None,
            "should_be_level": int(e.install_room_id[1]) if e.install_room_id[:1] == "L" else None}
    if not e.installed_room_id:
        return {**base, "seen": False, "status": "info", "status_word": "Not seen yet"}
    p = pl.get(e.installed_room_id)
    wrong = e.installed_room_id != e.install_room_id or "wrong_room" in open_types
    return {**base, "seen": True, "status": "crit" if wrong else "ok", "status_word": "Wrong room" if wrong else "In place",
            "place": e.installed_room_id, "place_name": dsp.place(e.installed_room_id), "level": p["level"] if p else None,
            "x": p["x"] if p else None, "y": p["y"] if p else None, "accuracy": "room", "radius": RADIUS["room"],
            "last_seen": clock.iso(seen_at), "last_seen_time": dsp.time12(seen_at), "source": "room camera tag check",
            "confidence": 1.0, "clip": None,
            "misplaced": wrong}


def item_pins() -> list[dict[str, Any]]:
    with session() as s:
        cartons = list(s.exec(select(Carton)).all())
        eqs = list(s.exec(select(Equipment)).all())
        alerts = [a for a in s.exec(select(Alert).where(Alert.status != "resolved")).all()]
        allsig: dict[int, list[Sighting]] = {}
        for x in s.exec(select(Sighting).order_by(Sighting.id)).all():
            allsig.setdefault(x.carton_id, []).append(x)
    from app.amber.actions import location_sighting

    last = {c.id: location_sighting(c, allsig.get(c.id, [])) for c in cartons}
    ot_c: dict[int, set[str]] = {}
    ot_e: dict[str, set[str]] = {}
    seen_e: dict[str, Any] = {}
    for a in alerts:
        if a.carton_id:
            ot_c.setdefault(a.carton_id, set()).add(a.type)
        if a.equipment_id:
            ot_e.setdefault(a.equipment_id, set()).add(a.type)
            seen_e[a.equipment_id] = max(seen_e.get(a.equipment_id) or a.created_at, a.created_at)
    out = [p for c in cartons if (p := _carton_pin(c, ot_c.get(c.id, set()), last.get(c.id)))]
    out += [p for e in eqs if (p := _equipment_pin(e, ot_e.get(e.id, set()), seen_e.get(e.id)))]
    return out


def alert_pins() -> list[dict[str, Any]]:
    """Open alerts that are not about an item already pinned (trucks at gates, unlabelled boxes, reports)."""
    from app.alerts.service import open_alerts

    pl = places()
    out = []
    for a in open_alerts():
        if a.carton_id or a.equipment_id or a.digest or ":replay:" in (a.dedup_key or ""):
            continue
        data = (a.envelope or {}).get("data") or {}
        pid = data.get("shelf") or data.get("gate_id")
        if not pid and a.camera_id:
            pid, _ = seen_place(a.camera_id, None, None)
        if not pid and a.zone_id:
            lv = 0 if a.zone_id == "Z-GATE" else int(a.zone_id[-1]) if a.zone_id[-1].isdigit() else None
            pid = {0: "YARD", 2: "L2-CORR", 3: "L3-CORR"}.get(lv)
        p = pl.get(pid or "")
        if not p:
            continue
        m = dsp.alert_message(a)
        out.append({"id": f"A{a.id}", "alert_id": a.id, "kind": "alert", "title": m["headline"], "line": m["line"],
                    "status": {"critical": "crit", "warning": "warn"}.get(a.severity, "info"), "level": p["level"],
                    "place": pid, "place_name": name(pid), "x": p["x"], "y": p["y"]})
    return out


def level_info(lv: int) -> dict[str, Any] | None:
    return next((dict(x) for x in cfg()["levels"] if x["level"] == lv), None)


def map_data(level: int | None = None) -> dict[str, Any]:
    pins = item_pins()
    apins = alert_pins()
    lvls = levels()
    counts = {}
    for lv in lvls:
        here = [p for p in pins if p.get("seen") and p.get("level") == lv]
        counts[lv] = {"misplaced": sum(1 for p in here if p["misplaced"]), "items": len(here),
                      "alerts": sum(1 for p in apins if p["level"] == lv)}
    if level is None:
        level = next((lv for lv in lvls if counts[lv]["misplaced"]), lvls[0])
    pl = places()
    shown = [p for p in pins if p.get("seen") and p.get("level") == level]
    off_map = [p for p in pins if p.get("seen") and p.get("level") not in lvls]
    unseen = [p for p in pins if not p.get("seen")]
    labels = [{"id": k, "name": name(k), "kind": v["kind"], "x": v["x"], "y": v["y"]}
              for k, v in pl.items() if v["level"] == level and v["kind"] in ("shelf", "room", "gate", "hoist", "camera")]
    here = {0: "GATE-1"}.get(level, f"HOIST-L{level}")
    return {"level": level, "levels": [{"level": lv, "name": level_info(lv)["name"], **counts[lv]} for lv in lvls],
            "view": cfg()["view"], "plan": level_info(level), "places": labels,
            "pins": shown + [p for p in apins if p["level"] == level], "off_map": off_map, "unseen": unseen,
            "you_are_here": here if here in pl else None, "now": clock.iso(clock.now()),
            "legend": {"sharp": "seen on that shelf", "circle": "seen only near there (hoist, gate, receiving, store)"}}


# ------------------------------------------------------------------------------------------------ routing
def _graph() -> dict[str, list[tuple[str, float]]]:
    pl = places()
    g: dict[str, list[tuple[str, float]]] = {}
    for e in cfg()["graph"]:
        a, b = e[0], e[1]
        w = float(e[2]) if len(e) > 2 else math.dist((pl[a]["x"], pl[a]["y"]), (pl[b]["x"], pl[b]["y"]))
        g.setdefault(a, []).append((b, w))
        g.setdefault(b, []).append((a, w))
    return g


def _entry(pid: str) -> str | None:
    """Routing node for a place: itself, or the nearest graph node on its level (cameras)."""
    g = _graph()
    if pid in g:
        return pid
    p = places().get(pid)
    if not p:
        return None
    same = [k for k in g if places()[k]["level"] == p["level"]]
    return min(same, key=lambda k: math.dist((p["x"], p["y"]), (places()[k]["x"], places()[k]["y"])), default=None)


def route(src: str, dst: str) -> dict[str, Any] | None:
    pl, g = places(), _graph()
    a, b = _entry(src), _entry(dst)
    if not a or not b:
        return None
    dist = {a: 0.0}
    prev: dict[str, str] = {}
    q = [(0.0, a)]
    while q:
        d, u = heapq.heappop(q)
        if u == b:
            break
        if d > dist.get(u, 1e18):
            continue
        for v, w in g.get(u, []):
            nd = d + w
            if nd < dist.get(v, 1e18):
                dist[v], prev[v] = nd, u
                heapq.heappush(q, (nd, v))
    if b not in dist:
        return None
    path = [b]
    while path[-1] != a:
        path.append(prev[path[-1]])
    path.reverse()
    lines: dict[int, list[list[float]]] = {}
    for pid in path:
        lines.setdefault(pl[pid]["level"], []).append([pl[pid]["x"], pl[pid]["y"]])
    steps: list[str] = [f"You are at {name(path[0])}."]
    walk = 0.0
    for u, v in zip(path, path[1:]):
        pu, pv = pl[u], pl[v]
        if pu["kind"] == "hoist" and pv["kind"] == "hoist":
            if walk:
                steps[-1] = steps[-1].rstrip(".") + f" (about {round(walk * M_PER_UNIT)} m)."
                walk = 0.0
            steps.append(f"Take the hoist to {dsp.level(pv['level'])}.")
            continue
        walk += math.dist((pu["x"], pu["y"]), (pv["x"], pv["y"]))
        if pv["kind"] != "waypoint" or pv.get("label"):
            if v == path[-1]:
                break
            steps.append(f"Walk to {name(v)}.")
    last = pl[path[-1]]
    if len(path) == 1:
        return {"from": src, "to": dst, "path": path, "steps": [f"You are at {name(path[0])}."],
                "lines": {str(last["level"]): [[last["x"], last["y"]]]}, "levels": [last["level"]], "metres": 0}
    side = "on your right" if last["x"] > pl[path[-2]]["x"] else "ahead"
    end = f"{name(path[-1])[0].upper()}{name(path[-1])[1:]} is {side}"
    steps.append(end + (f" (about {round(walk * M_PER_UNIT)} m)." if walk else "."))
    return {"from": src, "to": dst, "path": path, "steps": steps, "lines": {str(k): v for k, v in lines.items()},
            "levels": list(dict.fromkeys(pl[p]["level"] for p in path)), "metres": round(dist[b] * M_PER_UNIT)}


def place_from_label(code: str) -> str | None:
    """'KYS1:L2-B1' (shelf label) / 'KYR1:L3-PR-01' (room label) / a plain place id -> place id."""
    c = (code or "").strip().upper()
    for pre in ("KYS1:", "KYR1:"):
        if c.startswith(pre):
            c = c[len(pre):]
    return c if c in places() else None


# ------------------------------------------------------------------------------------------------ amber + actions
def show(item: str, t0: float | None = None) -> Envelope:
    """Envelope for Amber's show_on_map: the item's pin, plus a ui_action that opens the map at it."""
    from app.amber import actions as A
    from app.amber import resolve as R
    from app.rules.cartons import carton_sources
    from app.services import equipment as eqs

    t0 = t0 or time.perf_counter()
    m = re.fullmatch(r"\s*(?:the\s+)?(?:level|floor|l)\s*(\d)\s*", item or "", re.I)
    if m and int(m.group(1)) in levels():
        lv = int(m.group(1))
        return env("ok", f"Showing the {level_info(lv)['name']} plan.", confidence=1.0, started=t0,
                   sources=[{"type": "site_map", "id": f"level-{lv}", "ref": "config/site_map.yaml"}],
                   data={"map": {"level": lv}, "ui_action": {"type": "show_on_map", "level": lv},
                         "links": {"map": f"/api/map?level={lv}"}})
    pid = place_from_label(item) or next((k for k in places() if dsp.place(k).lower() == (item or "").strip().lower()), None)
    cartons, equip, groups = A._resolve_item(item)
    if groups:
        return env("needs_human", f"Which {item.strip()}? " + ", ".join(g["label"] for g in groups) + ".", confidence=0.6,
                   started=t0, human_action="Pick one.", data={"query": item, "choices": A._item_choices(groups, "show on the map")})
    if not cartons and not equip and pid:
        p = places()[pid]
        return env("ok", f"{name(pid)[:1].upper()}{name(pid)[1:]} is on {dsp.level(p['level'])}.", confidence=1.0, started=t0,
                   sources=[{"type": "site_map", "id": pid, "ref": "config/site_map.yaml"}],
                   data={"map": {"level": p["level"], "place": pid},
                         "ui_action": {"type": "show_on_map", "level": p["level"], "place": pid},
                         "links": {"map": f"/api/map?level={p['level']}"}})
    if not cartons and not equip:
        return env("unmatched", f"Nothing in the orders matches '{item}'.", confidence=0.0, started=t0,
                   human_action="Try the item name, part number or carton code.", data={"query": item})
    pins = {p["id"]: p for p in item_pins()}
    mine = [pins[c.label_code.split(":")[-1]] for c in cartons if c.label_code.split(":")[-1] in pins] + \
           [pins[e.tag] for e in equip if e.tag in pins]
    srcs: list[dict[str, Any]] = []
    for c in cartons:
        srcs += carton_sources(c)
    for e in equip:
        srcs += eqs.sources(e)
    seen = [p for p in mine if p.get("seen")]
    parts = []
    for p in seen:
        how = {"exact": "on", "room": "in"}.get(p["accuracy"], "near")
        parts.append(f"{how} {p['place_name']} at {p['last_seen_time'] or 'an earlier check'} ({p['source']}"
                     + (f", confidence {p['confidence']:.2f}" if p["confidence"] < 0.9 else "") + ")")
        srcs.append({"type": "camera_frame" if p["source"] != "phone scan" else "phone_scan", "id": p["source"],
                     "timestamp": p["last_seen"], "offset_s": (p.get("clip") or {}).get("offset_s")})
    title = mine[0]["title"] if mine else item
    should = mine[0]["should_be"] if mine else ""
    if seen:
        ans = f"{title}: last seen " + "; ".join(parts) + f". Should be on {should}."
        if any(p["accuracy"] != "exact" for p in seen):
            ans += " The shaded circle means it was only seen passing there, not on a shelf."
    else:
        ans = f"{title} has not been seen on site yet. It should go to {should}."
    lv = next((p["level"] for p in seen if p.get("level") in levels()), mine[0].get("should_be_level") if mine else None)
    ids = [p["id"] for p in mine]
    clip = next((p["clip"] for p in seen if p.get("clip")), None)
    conf = min((p["confidence"] for p in seen), default=1.0)
    return env("ok", ans, confidence=conf if seen else 1.0, started=t0, sources=srcs[:10],
               data={"map": {"level": lv, "pin_ids": ids}, "pins": mine, **({"clip": clip} if clip else {}),
                     "ui_action": {"type": "show_on_map", "level": lv, "pin_ids": ids},
                     "links": {"map": f"/api/map?level={lv}" if lv is not None else "/api/map"}})


def not_here(pin_id: str, place: str | None, actor: str) -> Envelope:
    """Someone looked and the item is not where the map says: lower confidence and log a supervisor note."""
    from app.alerts import service as alerts
    from app.alerts.routing import zone_for_level

    code = f"KYC1:{pin_id.upper()}" if not pin_id.upper().startswith("KYC1:") else pin_id.upper()
    with write_lock, session() as s:
        c = s.exec(select(Carton).where(Carton.label_code == code)).first()
        if not c:
            return env("unmatched", f"{pin_id} is not a carton on the map.", confidence=0.0, human_action="Check the item.")
        old = c.last_read_quality or 0.0
        c.last_read_quality = round(old * 0.4, 3)
        s.add(c)
        s.commit()
        s.refresh(c)
    from app.rules.cartons import location_confidence

    where = name(place) if place else (dsp.place(c.last_seen_shelf_id) if c.last_seen_shelf_id else "where the map shows")
    note = f"{dsp.item(c)} was not at {where} (checked by {dsp.role(actor)} from the map)."
    lvl = c.last_seen_level if c.last_seen_level is not None else c.dest_level
    a = alerts.raise_alert("item_not_here", f"[not here] {code} not at {place or c.last_seen_shelf_id or '?'} per {actor}",
                           zone_ids=[zone_for_level(lvl)], carton_id=c.id, origin="supervisor", created_by=actor,
                           severity="info", dedup_key=f"item_not_here:{c.id}:{int(time.time() * 1000)}")
    conf = location_confidence(c.last_read_quality, c.last_seen_at)
    return env("ok", f"Noted. {note} Location confidence is now {conf:.2f}.", confidence=1.0,
               data={"code": code, "confidence": conf, "alert_id": a.id},
               sources=[{"type": "human", "id": actor, "ref": "map: not here"}, {"type": "alert", "id": f"ALERT-{a.id}", "ref": "item_not_here"}])


def found(pin_id: str, place: str, actor: str) -> Envelope:
    """'Found it / moved it here': record a phone sighting at a shelf (runs the normal carton rules)."""
    from app.rules import cartons as carton_rules

    code = f"KYC1:{pin_id.upper()}" if not pin_id.upper().startswith("KYC1:") else pin_id.upper()
    p = places().get(place or "")
    if p and p["kind"] == "shelf":
        level = p["level"]
    else:  # a shelf only the 3D site draws (e.g. L2-B5) is still a real shelf in the database
        with session() as s:
            sh = s.get(Shelf, place) if place else None
        if sh is None:
            return env("needs_human", "Pick the shelf where it is now.", confidence=0.0, human_action="Pick a shelf.")
        level = sh.level
    e = carton_rules.handle(carton_rules.CartonObservation(code=code, camera_id=f"PHONE:{actor}", source="map",
                                                           shelf_id=place, resting=True, read_count=2, level=level))
    return e
