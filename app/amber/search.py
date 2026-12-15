"""Amber's one-ask item search: where the records put an item, what a camera can prove now, and where to look next.

Read-only. The sequence is the one a person would follow: resolve the words to cartons, read their newest
sightings, then try a fresh frame from the cameras that cover those places, and finally list the next places
worth checking with the record behind each one.

What the evidence can and cannot say:
* a decoded carton code in a fresh frame proves the box is in that camera's view, not which shelf it is on;
* a frame without the code never proves the box is absent;
* a demo clip and the sightings it generates are labelled replay/sample, never live;
* a feed that is not running, not live, or older than MAX_FRAME_AGE_S is reported as unavailable, not as a
  missing box;
* a gate count and a later camera sighting can disagree, and both are kept.

Nothing here writes a sighting, a destination, an alert or a snapshot.
"""
from __future__ import annotations

import time
from typing import Any

from sqlmodel import select

from app import clock
from app.amber import actions as A
from app.db import session
from app.envelope import Envelope, env
from app.models import Carton, Sighting

MAX_FRAME_AGE_S = 5.0
DEFAULT_CAMERAS = 2
DEFAULT_BUDGET_S = 3.0
LIVE_SCHEMES = ("rtsp://", "http://", "https://")
MAX_CAMERAS = 4
MAX_BUDGET_S = 10.0
SHELF_KIND = "aisle"  # the only camera kind that looks at store shelves


# ------------------------------------------------------------------------------------------------ records
def _sightings(carton_id: int) -> list[Sighting]:
    with session() as s:
        return list(s.exec(select(Sighting).where(Sighting.carton_id == carton_id)
                           .order_by(Sighting.seen_at.desc(), Sighting.id.desc())).all())


def _camera(cam_id: str | None) -> dict[str, Any] | None:
    from app.settings import cameras_cfg

    return next((c for c in cameras_cfg() if c["id"] == cam_id), None)


def _is_sample(cam_id: str | None) -> bool:
    c = _camera(cam_id)
    return bool(c and c.get("script"))


def _where(shelf_id: str | None, level: int | None) -> str:
    if not shelf_id:
        return f"Level {level}" if level is not None else "an unknown place"
    return f"Level {level}, Shelf {shelf_id.split('-')[-1]}" if level is not None else shelf_id


def _source_label(s: Sighting | None) -> str:
    if s is None:
        return "no record"
    if s.source == "cctv":
        return "demo replay" if _is_sample(s.camera_id) else "camera record"
    if s.source in ("phone", "glasses"):
        return "phone scan"
    if s.source == "map":
        return "person on the map"
    return s.source or "record"


def _state(c: Carton, sgs: list[Sighting]) -> tuple[str, Sighting | None]:
    """(state, the sighting the state rests on)."""
    resting = next((s for s in sgs if s.resting and s.shelf_id), None)
    if not sgs:
        return "not_seen", None
    if resting is None:
        return "in_transit", sgs[0]
    if c.dest_shelf_id and resting.shelf_id == c.dest_shelf_id:
        return "on_shelf", resting
    return "wrong_shelf", resting


def _conflicts(c: Carton, state: str, resting: Sighting | None) -> list[dict[str, Any]]:
    """A short count at the gate and a later camera sighting are both kept."""
    if resting is None:
        return []
    from app.services import deliveries

    e = deliveries.status(c.delivery_id)
    short = (e.data or {}).get("missing") or []
    code = c.label_code.split(":")[-1]
    if code not in short:
        return []
    return [{"code": code, "what": "counted missing at the gate",
             "also": f"a camera recorded it on {_where(resting.shelf_id, resting.level)} at "
                     f"{clock.hhmm(resting.seen_at)} ({_source_label(resting)})"}]


# ------------------------------------------------------------------------------------------------ cameras
def _shelf_cameras(level: int | None) -> list[dict[str, Any]]:
    from app.settings import cameras_cfg

    return [c for c in cameras_cfg()
            if c.get("kind") == SHELF_KIND and (level is None or c.get("level") == level)]


def _candidate_cameras(rows: list[dict[str, Any]]) -> list[str]:
    """Where a person would look, in order: the camera that recorded it, the store cameras on the level it was
    recorded on, then the store cameras on the level it belongs to. Both levels are included, so a box recorded
    on one floor and assigned to another still gets its assigned floor checked."""
    order: list[str] = []
    for r in rows:
        cam = r["last"].get("camera")
        if cam and cam not in order and (_camera(cam) or {}).get("kind") == SHELF_KIND:
            order.append(cam)
    levels: list[int] = []
    for r in rows:
        for lv in (r["last"].get("level"), r["assigned_level"]):
            if lv is not None and lv not in levels:
                levels.append(lv)
    for lv in levels:
        for cam in _shelf_cameras(lv):
            if cam["id"] not in order:
                order.append(cam["id"])
    return order


def _coverage(level: int | None) -> str:
    if level is None:
        return "no shelf camera for that place"
    cams = _shelf_cameras(level)
    return f"covered by the {cams[0]['name']}" if cams else f"no camera on Level {level}"


def _decode(frame: Any) -> list[str] | None:
    """Carton/pass/equipment codes readable in one frame, or None when the decoder itself failed."""
    try:
        from app.vision import qr

        return [r.text for r in qr.decode(frame, qr.ANY_RE)]
    except Exception:  # noqa: BLE001  a decoder fault is not a missing box
        return None


def _frame_of(worker: Any) -> Any:
    import cv2
    import numpy as np

    if not getattr(worker, "jpeg", None):
        return None
    return cv2.imdecode(np.frombuffer(worker.jpeg, np.uint8), cv2.IMREAD_COLOR)


def _source_kind(cfg: dict[str, Any]) -> str:
    """webcam | stream | unverified_stream | file | script. A URL alone does not prove a live feed."""
    if cfg.get("script"):
        return "script"
    src = str(cfg.get("source", ""))
    if src.isdigit():
        return "webcam"
    if src.startswith(LIVE_SCHEMES):
        return "stream" if cfg.get("live") is True else "unverified_stream"
    return "file"


def _live_check(cam_id: str, codes_wanted: list[str], max_age_s: float) -> dict[str, Any]:
    """Try one fresh frame from one camera. Never guesses, never writes."""
    from app.vision.worker import MANAGER

    cfg = MANAGER.configs.get(cam_id) or _camera(cam_id) or {}
    kind = _source_kind(cfg)
    out: dict[str, Any] = {"camera_id": cam_id, "camera": cfg.get("name") or cam_id, "source_kind": kind}
    if kind == "script":
        return {**out, "result": "sample_only", "reason": "demo clip, not a live feed"}
    if kind == "unverified_stream":
        return {**out, "result": "unverified_source",
                "reason": "a stream URL alone does not prove a live feed; mark it live to allow a check"}
    if kind == "file":
        return {**out, "result": "replay_only", "reason": "this camera plays a recorded file"}
    w = MANAGER.workers.get(cam_id)
    if w is None:
        return {**out, "result": "unavailable", "reason": "camera is not running"}
    age = time.monotonic() - float(getattr(w, "frame_at", 0.0) or 0.0)
    if w.status != "live" or not w.fps or age > max_age_s:
        why = "no fresh frame" if w.fps else f"not streaming ({w.status})"
        return {**out, "result": "stale", "reason": why, "frame_age_s": round(age, 1)}
    frame = _frame_of(w)
    if frame is None:
        return {**out, "result": "unavailable", "reason": "frame could not be read"}
    codes = _decode(frame)
    if codes is None:
        return {**out, "result": "decoder_error", "reason": "the code reader failed on this frame"}
    hit = [c for c in codes_wanted if c in codes]
    return {**out, "result": "matched" if hit else "not_visible", "matched_codes": hit,
            "frame_age_s": round(age, 1), "codes_in_frame": len(codes)}


# ------------------------------------------------------------------------------------------------ answer
def _next_places(cartons: list[dict[str, Any]], hunt: bool = True) -> list[dict[str, Any]]:
    """Alternatives to where the item was last recorded, each with the record that puts it on the list."""
    out: list[dict[str, Any]] = []
    seen: set[str] = set()

    def add(place: str | None, why: str, source: str, level: int | None) -> None:
        if not place or place in seen:
            return
        seen.add(place)
        out.append({"place": place, "why": why, "source": source, "camera": _coverage(level)})

    if not hunt:  # never received, or unknown delivery: the gate is the only place worth checking
        for c in cartons:
            d = c.get("delivery") or {}
            add("gate / receiving", f"delivery {d.get('delivery_id')} is {d.get('booking') or 'unconfirmed'}",
                "delivery record", None)
        return out
    last_places = {c["last"].get("shelf") for c in cartons if c["last"].get("shelf")}
    for c in cartons:  # the shelf the order gives it, unless that is where it was last recorded
        if c["assigned_shelf"] not in last_places:
            add(c["assigned_shelf"], "assigned shelf on the order", "purchase order line", c["assigned_level"])
    for c in cartons:
        for x in c.get("conflicts") or []:
            add("receiving / gate", x["what"], "gate count", None)
    if not any(c["state"] != "not_seen" for c in cartons):
        add("receiving / gate", "no sighting since it was booked in", "delivery record", None)
    return out


def _delivery(c: Carton) -> dict[str, Any]:
    """What the delivery and receiving records say about this carton. Provenance, not a verdict."""
    from app.services import deliveries

    e = deliveries.status(c.delivery_id)
    d = e.data or {}
    return {"status": e.status, "answer": e.answer, "booking": d.get("booking_status"),
            "gate": d.get("arrived_gate") or d.get("expected_gate"), "arrived_at": d.get("arrived_at"),
            "slot": d.get("slot"), "expected": d.get("expected") or [], "seen": d.get("seen") or [],
            "missing": d.get("missing") or []}


def _phase(c: Carton, sgs: list[Sighting], deliv: dict[str, Any]) -> str:
    """not_received | unknown | short_at_gate | received_unseen | onsite. A sighting outranks a short count."""
    code = c.label_code.split(":")[-1]
    booking = deliv.get("booking")
    if booking in ("scheduled", "pending_confirm", "not_arrived"):
        return "not_received"
    if deliv.get("status") != "ok" or booking == "cannot_determine":
        return "unknown"
    if sgs:
        return "onsite"
    seen = code in (deliv.get("seen") or [])
    short = code in (deliv.get("missing") or [])
    received = seen or c.received_at is not None
    if short:  # the gate count says it was never handed over; only a sighting overturns that
        return "short_at_gate"
    if received:
        return "received_unseen"
    return "unknown"


def _receipt_step(rows: list[dict[str, Any]]) -> str:
    d = rows[0]["delivery"]
    if rows[0]["phase"] == "not_received":
        return f"Delivery {d['delivery_id']} is {d.get('booking') or 'not arrived'} for {d.get('gate') or 'a gate'}; nothing counted yet."
    if rows[0]["phase"] == "unknown":
        return f"Delivery {d['delivery_id']}: the record cannot be determined."
    short = [r["code"].split(":")[-1] for r in rows if r["code"].split(":")[-1] in (d.get("missing") or [])]
    counted = [r["code"].split(":")[-1] for r in rows if r["code"].split(":")[-1] in (d.get("seen") or [])]
    bits = [f"{len(d.get('seen') or [])} of {len(d.get('expected') or [])} counted at {d.get('gate') or 'the gate'}"]
    if counted:
        bits.append("counted in: " + ", ".join(counted))
    if short:
        bits.append("counted short: " + ", ".join(short))
    return f"Delivery {d['delivery_id']}: " + "; ".join(bits) + "."


def _sight_step(rows: list[dict[str, Any]]) -> str:
    seen = [r for r in rows if r["last"].get("place")]
    if not seen:
        return "Sightings: none recorded since it was booked in."
    return "Sightings: " + "; ".join(
        f"{r['code'].split(':')[-1]} on {r['last']['place']} at {r['last']['time']} ({r['last']['source']})" for r in seen) + "."


def _camera_step(checks: list[dict[str, Any]], rows: list[dict[str, Any]]) -> str:
    matched = [r for r in rows if (r.get("live") or {}).get("result") == "matched"]
    if matched:
        m = matched[0]["live"]
        how = "local webcam" if m["source_kind"] == "webcam" else "live stream"
        return (f"Cameras: the {m['camera']} ({how}) sees "
                + ", ".join(r["code"].split(":")[-1] for r in matched)
                + f" in its view now (frame {m['frame_age_s']} s old); that proves it is in view, not which shelf.")
    if any((r.get("live") or {}).get("result") == "not_visible" for r in rows):
        return "Cameras: the live frame does not show it; that does not prove it is gone."
    results = {c["result"] for c in checks}
    if results & {"sample_only", "replay_only"}:
        return "Cameras: that camera plays recorded footage, so no live check."
    if results & {"stale", "unavailable", "decoder_error", "skipped", "unverified_source"}:
        return "Cameras: a live camera could not be checked just now, so nothing is confirmed this minute."
    if not checks:
        return "Cameras: no camera covers that place."
    return "Cameras: nothing to check."


def _carton_phrase(c: dict[str, Any]) -> str:
    code = c["code"].split(":")[-1]
    phase = c.get("phase")
    if phase == "not_received":
        return f"{code} has not been received"
    if phase == "unknown":
        return f"{code}: the delivery record cannot be determined"
    if phase == "short_at_gate":
        return f"{code} was counted short at the gate and never recorded on site"
    if phase == "received_unseen":
        return f"{code} was received and has no sighting since"
    place = c["place"] or "an unknown place"
    if c["state"] == "wrong_shelf":
        return f"{code} on {place}, which is not its shelf (it belongs on {c['assigned_shelf']})"
    if c["state"] == "on_shelf":
        return f"{code} on {place}, its own shelf"
    return f"{code} last seen in transit near {place}"


def _answer(item: str, cartons: list[dict[str, Any]], places: list[dict[str, Any]],
            steps: list[str]) -> str:
    record = f"{item}: " + "; ".join(_carton_phrase(c) for c in cartons) + "."
    conflict = ""
    for c in cartons:
        for x in c.get("conflicts") or []:
            conflict = f" The gate counted {x['code']} missing, but a camera recorded it afterwards; both are kept."
            break
    return f"{record}{conflict} " + " ".join(steps)


def find_item(item: str, max_cameras: int = DEFAULT_CAMERAS, budget_s: float = DEFAULT_BUDGET_S,
              max_age_s: float = MAX_FRAME_AGE_S) -> Envelope:
    """Find an item: resolve the words, read the newest sightings, check the cameras that cover those places in
    order, and list the next places worth checking. Read-only: never records a sighting, a move or an alert."""
    t0 = time.perf_counter()
    item = (item or "").strip()
    cartons, equip, groups = A._resolve_item(item)
    if groups:
        return env("needs_human", f"Which {item}? " + ", ".join(g["label"] for g in groups) + ".", confidence=0.6,
                   started=t0, human_action="Pick one.", data={"query": item, "choices": A._item_choices(groups, "find")})
    if not cartons:
        if equip:
            return env("needs_human", f"{item} is equipment ({', '.join(e.tag for e in equip)}), not a carton.",
                       confidence=0.6, started=t0, human_action="Ask for its tag history.",
                       data={"query": item, "equipment": [e.tag for e in equip]})
        return env("unmatched", f"Nothing in the orders matches '{item}'.", confidence=0.0, started=t0,
                   human_action="Try the item name, part number or carton code.", data={"query": item})

    rows: list[dict[str, Any]] = []
    for c in cartons:
        sgs = _sightings(c.id)
        state, resting = _state(c, sgs)
        last = resting or (sgs[0] if sgs else None)
        deliv = _delivery(c)
        rows.append({
            "code": c.label_code, "item": c.item_name, "qty": c.qty_in_carton, "status": c.status,
            "assigned_shelf": c.dest_shelf_id, "assigned_level": c.dest_level,
            "state": state, "phase": _phase(c, sgs, deliv),
            "delivery": {"delivery_id": c.delivery_id, **deliv},
            "place": _where(last.shelf_id, last.level) if last and last.shelf_id else None,
            "last": {
                "shelf": last.shelf_id if last else None, "level": last.level if last else None,
                "place": _where(last.shelf_id, last.level) if last and last.shelf_id else None,
                "camera": last.camera_id if last else None, "at": clock.iso(last.seen_at) if last else None,
                "time": clock.hhmm(last.seen_at) if last else None,
                "source": _source_label(last) if last else None, "sample": _is_sample(last.camera_id) if last else False,
                "offset_s": last.video_offset_s if last else None, "resting": bool(last.resting) if last else False,
            },
            "conflicts": _conflicts(c, state, resting),
            "sightings": len(sgs),
        })

    # a box that was never received, or whose delivery record is unknown, is not a shelf hunt
    onsite = [r for r in rows if r["phase"] in ("onsite", "received_unseen")]
    hunt = bool(onsite)
    order = _candidate_cameras(rows) if hunt else []
    checks: list[dict[str, Any]] = []
    budget = max(0.2, min(float(budget_s or DEFAULT_BUDGET_S), MAX_BUDGET_S))
    cap = max(1, min(int(max_cameras or DEFAULT_CAMERAS), MAX_CAMERAS))
    deadline = time.perf_counter() + budget
    wanted = [r["code"] for r in rows]
    for cam_id in order[:cap]:
        if time.perf_counter() > deadline:  # checked before starting the next decode, not a hard timeout
            checks.append({"camera_id": cam_id, "camera": (_camera(cam_id) or {}).get("name") or cam_id,
                           "source_kind": _source_kind(_camera(cam_id) or {}),
                           "result": "skipped", "reason": "budget used up before this decode started"})
            continue
        checks.append(_live_check(cam_id, wanted, max_age_s))
    decoded = [c for c in checks if c["result"] in ("matched", "not_visible")]
    matched_codes = {code for c in decoded for code in (c.get("matched_codes") or [])}
    for r in rows:  # a match for one carton never stands in for another
        hit = next((c for c in decoded if r["code"] in (c.get("matched_codes") or [])), None)
        r["live"] = ({"result": "matched", "camera": hit["camera"], "camera_id": hit["camera_id"],
                      "frame_age_s": hit["frame_age_s"], "source_kind": hit["source_kind"]} if hit else
                     {"result": "not_visible", "camera": decoded[0]["camera"], "camera_id": decoded[0]["camera_id"],
                      "frame_age_s": decoded[0]["frame_age_s"], "source_kind": decoded[0]["source_kind"]}
                     if decoded else None)

    places = _next_places(rows, hunt)
    any_seen = any(r["state"] != "not_seen" for r in rows)
    results = {c["result"] for c in checks}
    live_checked = bool(decoded)  # only a frame that was actually decoded counts
    if not hunt:
        state = ("not_received" if any(r["phase"] == "not_received" for r in rows)
                 else "short_at_gate" if any(r["phase"] == "short_at_gate" for r in rows) else "unknown")
    elif matched_codes:
        state = "live_match"
    elif decoded:
        state = "live_no_match"
    elif results & {"stale", "unavailable", "decoder_error", "skipped", "unverified_source"}:
        state = "live_unavailable"
    elif not any_seen:
        state = "not_seen"
    elif not order:
        state = "no_camera"
    else:
        state = "replay_only"

    steps = [_receipt_step(rows)]
    if hunt:
        steps.append(_sight_step(rows))
        steps.append(_camera_step(checks, rows))
    else:
        steps.append("Sightings: not looked for on the shelves until it is received.")
    steps.append("Next: " + (", ".join(p["place"] for p in places[:3]) or "the gate") + ".")

    srcs: list[dict[str, Any]] = []
    from app.rules.cartons import carton_sources

    for c in cartons:
        srcs += carton_sources(c)
    for c in checks:
        if c["result"] in ("matched", "not_visible"):
            srcs.append({"type": "camera_frame", "id": c["camera_id"],
                         "timestamp": clock.iso(clock.now()), "ref": f"live frame checked now ({c['result']})"})

    ans = _answer(item, rows, places, steps)
    recorded = [{"code": r["code"], "camera": r["last"].get("camera"),
                 "camera_name": (_camera(r["last"].get("camera")) or {}).get("name"),
                 "at": r["last"].get("at"), "time": r["last"].get("time"),
                 "offset_s": r["last"].get("offset_s"), "replay": bool(r["last"].get("sample")),
                 "note": "recorded moment; replay, not a live look" if r["last"].get("sample")
                 else "recorded moment"} for r in rows if r["last"].get("camera")]
    data: dict[str, Any] = {"item": item, "state": state, "cartons": rows, "camera_checks": checks,
                            "next_places": places, "conflicts": [x for r in rows for x in r["conflicts"]],
                            "steps": steps, "live_checked": live_checked, "recorded": recorded,
                            "read_only": True,
                            "budget": {"seconds": budget, "cameras": cap,
                                       "note": "checked before each decode starts, not a hard timeout"}}
    status = "ok" if srcs and (any_seen or matched_codes or state in ("not_received", "short_at_gate")) else "needs_human"
    human = None
    if status == "needs_human":
        human = ("Wait for the delivery; nothing to look for on the shelves yet." if state == "not_received"
                 else "Check the gate and receiving for this carton." if state in ("short_at_gate", "unknown")
                 else "Check receiving for this carton." if not any_seen
                 else "Send someone to the next place on the list.")
    confidence = 0.9 if matched_codes else 0.8 if any_seen else 0.5 if state == "not_received" else 0.3
    return env(status, ans, confidence=confidence, sources=srcs, human_action=human, started=t0, data=data)
