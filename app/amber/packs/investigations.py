"""Investigation Pack: three read-only tools that split a slow job across parallel workers (docs/prd_investigation_pack.md).

* investigate_lost_box: one worker per camera on the box's route (plus one for phone and map scans) scans that
  camera's footage and records for the box; the coordinator merges the hits into a journey.
* floor_stock_check: one worker per floor compares where boxes belong with where they were last recorded.
* delivery_dispute: records, gate count and after-receipt workers; the coordinator compares them with the claim.

How the evidence is read:
* "footage" is what a camera's clip shows. For a demo camera that is its script (the same events the dashboard
  replays), labelled demo replay; for a recorded file the frames are sampled and QR-decoded; a live feed keeps no
  recording, so it has no earlier footage to check.
* "records" are sightings already in the database (camera, phone or map), with real site times.
* Clip seconds are not site times: a footage hit has an offset, never a time of day.
* A worker that is out of time, has no footage or fails reports that, and the others still count.

With GEMINI_API_KEY set, every worker is an AI agent (app/amber/packs/agents.py): a Gemini model with its own role
and its own read-only tools wrapping the checks below, deciding what to call and writing its own finding; a coordinator
agent writes the answer. Positions always come from what the tools returned, never from an agent's prose, and any
agent that fails or answers without looking is replaced by the code worker, labelled. Without a key, the code
workers run alone.

Nothing here writes a sighting, an alert, a record or a file. A problem is offered as a button that starts an
existing write tool's preview; the person still taps Confirm.
"""
from __future__ import annotations

import json
import logging
import re
import time
from concurrent.futures import ThreadPoolExecutor, wait
from datetime import datetime, timedelta
from typing import Any, Callable

from sqlmodel import select

from app import clock
from app.amber import actions as A
from app.amber import search as S
from app.amber.packs import agents as AG
from app.db import session
from app.envelope import Envelope, env
from app.models import Carton, Sighting, UnknownCode

log = logging.getLogger("amber.packs")

DEFAULT_CAMERAS = 4
MAX_CAMERAS = 8
DEFAULT_BUDGET_S = 20.0
MAX_BUDGET_S = 60.0
DEFAULT_WINDOW_H = 8
MAX_WINDOW_H = 24
DEFAULT_STALE_H = 24
MAX_BOXES = 6
SAMPLE_EVERY_S = 0.5  # frame step when a recorded file (no script) is scanned
SAME_MOMENT_S = 0.3   # a record and a footage hit this close in clip time are the same moment
ROUTE_RANK = {"pov": 0, "gate": 0, "hoist": 1, "aisle": 2, "room": 3}
SCANS = "PHONE-MAP"   # the worker for phone and map scans (sightings with no CCTV camera)
GROUPS = ("wrong_floor", "missing", "wrong_shelf", "unknown", "stale")  # most urgent first
GROUP_WORDS = {"wrong_floor": "wrong floor", "missing": "missing", "wrong_shelf": "wrong shelf",
               "unknown": "unknown label", "stale": "not seen lately"}


# ------------------------------------------------------------------------------------------------ workers
def run_workers(tasks: list[tuple[str, Callable[[float], dict[str, Any]]]], budget_s: float) -> list[dict[str, Any]]:
    """Run each (name, fn(deadline)) in its own thread. A worker still running when the budget ends is reported as
    timed out; its thread is left to finish on its own and its result is ignored."""
    if not tasks:
        return []
    deadline = time.perf_counter() + budget_s
    ex = ThreadPoolExecutor(max_workers=len(tasks), thread_name_prefix="amber-pack")
    futs = [(name, ex.submit(_guard, name, fn, deadline)) for name, fn in tasks]
    wait([f for _, f in futs], timeout=budget_s)
    out = []
    for name, f in futs:
        if f.done():
            out.append(f.result())
        else:
            out.append({"worker": name, "status": "timeout", "hits": [], "ms": round(budget_s * 1000),
                        "note": "the time budget ran out before this worker finished"})
    ex.shutdown(wait=False, cancel_futures=True)
    return out


def _guard(name: str, fn: Callable[[float], dict[str, Any]], deadline: float) -> dict[str, Any]:
    t0 = time.perf_counter()
    try:
        r = fn(deadline)
    except Exception as ex:  # noqa: BLE001  one broken worker must not sink the investigation
        log.exception("pack worker %s failed", name)
        r = {"status": "error", "hits": [], "note": f"this worker failed ({type(ex).__name__})"}
    r.setdefault("worker", name)
    r["ms"] = round((time.perf_counter() - t0) * 1000, 1)
    return r


# ------------------------------------------------------------------------------------------------ helpers
def _short(code: str) -> str:
    return code.split(":")[-1]


def _cams() -> dict[str, dict[str, Any]]:
    from app.settings import cameras_cfg

    return {c["id"]: c for c in cameras_cfg()}


def _cam_of(cam_id: str | None) -> dict[str, Any] | None:
    """Camera config for an id; "POV" is the receiver's glasses/phone at receiving (the pov camera)."""
    cams = _cams()
    if cam_id == "POV":
        return next((c for c in cams.values() if c.get("kind") == "pov"), None)
    return cams.get(cam_id or "")


def _at_receiving(cam_id: str | None) -> bool:
    return ((_cam_of(cam_id) or {}).get("kind") or "") in ("pov", "gate")


def _level_of_camera(cam_id: str | None) -> int | None:
    c = _cam_of(cam_id)
    if c and c.get("level") is not None:
        return int(c["level"])
    m = re.search(r"L(\d)\b", cam_id or "")
    return int(m.group(1)) if m else None


def _level_word(lv: int | None) -> str:
    return "an unknown level" if lv is None else "Ground" if lv == 0 else f"Level {lv}"


def _role_for(level: int | None) -> str | None:
    from app.alerts import routing

    return routing.primary_for_zone(routing.zone_for_level(level)) if level is not None else None


def _when(text: str | None, now: datetime) -> datetime | None:
    """'10:30', '2:15 pm' (today, site time) or an ISO time; None when absent or unreadable."""
    if not text:
        return None
    try:
        dt = datetime.fromisoformat(str(text))
        return dt if dt.tzinfo else dt.replace(tzinfo=now.tzinfo)
    except ValueError:
        pass
    m = re.match(r"^\s*(\d{1,2})[:.](\d{2})\s*(am|pm)?\s*$", str(text).lower())
    if not m:
        return None
    h, mi = int(m.group(1)), int(m.group(2))
    if m.group(3) == "pm" and h < 12:
        h += 12
    if m.group(3) == "am" and h == 12:
        h = 0
    if h > 23 or mi > 59:
        return None
    return now.replace(hour=h, minute=mi, second=0, microsecond=0)


def _aware(dt: datetime | None, tz: Any) -> datetime | None:
    return dt.replace(tzinfo=tz) if dt is not None and dt.tzinfo is None else dt


def _place(hit: dict[str, Any], cam_name: str) -> str:
    if hit.get("shelf_id"):
        return S._where(hit["shelf_id"], hit.get("level"))
    if hit.get("kind") == "record" and hit.get("camera_id") and not _cam_of(hit["camera_id"]):
        return f"{_level_word(hit.get('level'))} ({hit['camera_id']})"  # a phone or map scan
    return cam_name


def _hit_words(h: dict[str, Any]) -> str:
    when = h["time"] if h.get("time") else f"+{h['offset_s']:.1f} s" if h.get("offset_s") is not None else "?"
    if h.get("event") == "counted":
        what = "counted at receipt"
    elif h.get("resting") and h.get("shelf_id"):
        what = f"resting on {S._where(h['shelf_id'], h.get('level'))}"
    elif h.get("direction") == "in":
        what = "coming in"
    elif h.get("direction") == "out":
        what = "going out"
    else:
        what = "moving"
    return f"{when} {what}"


# ------------------------------------------------------------------------------------------------ one camera
def _footage_label(cam: dict[str, Any]) -> str:
    kind = S._source_kind(cam)
    return "demo replay" if kind == "script" else "recorded clip" if kind == "file" else "none"


def scan_camera(cam: dict[str, Any], boxes: dict[str, int], since: datetime | None, until: datetime | None,
                deadline: float, parts: tuple[str, ...] = ("records", "footage")) -> dict[str, Any]:
    """What one camera has on these boxes: its records in the window and/or its footage. boxes: code -> id."""
    hits = _records(cam["id"], boxes, since, until) if "records" in parts else []
    kind = S._source_kind(cam)
    note = None
    if "footage" not in parts:
        footage = _footage_label(cam)
    elif kind == "script":
        from app.vision.scripted import load

        footage = "demo replay"
        clip = str(cam.get("source") or cam["script"])
        for ev in load(cam["script"]).get("events", []):
            if ev.get("type") == "carton" and _short(ev.get("code", "")) in boxes:
                hits.append({"code": _short(ev["code"]), "kind": "footage", "offset_s": float(ev["t"]),
                             "shelf_id": ev.get("shelf_id"), "resting": bool(ev.get("resting")),
                             "direction": ev.get("direction"), "level": cam.get("level"), "clip": clip,
                             "label": "demo replay"})
            elif ev.get("type") == "pod":
                for x in ev.get("codes") or []:
                    if _short(x.get("code", "")) in boxes:
                        hits.append({"code": _short(x["code"]), "kind": "footage", "event": "counted",
                                     "offset_s": float(x.get("offset_s") or ev["t"]), "delivery_id": ev.get("delivery_id"),
                                     "level": cam.get("level"), "clip": clip, "label": "demo replay"})
    elif kind == "file":
        footage = "recorded clip"
        found, note = _scan_file(cam, set(boxes), deadline)
        hits += found
    else:
        footage = "none"
        note = "live feed: no recording is kept, so earlier footage cannot be checked"
    hits = _dedupe(hits)
    status = "found" if hits else "no_footage" if footage == "none" else "not_seen"
    if note and "stopped" in note and not hits:
        status = "timeout"
    return {"worker": cam["id"], "camera_id": cam["id"], "camera": cam.get("name") or cam["id"],
            "kind": cam.get("kind"), "level": cam.get("level"), "footage": footage, "status": status,
            "hits": hits, "note": note}


def _records(cam_id: str | None, boxes: dict[str, int], since: datetime | None, until: datetime | None,
             only_other: bool = False) -> list[dict[str, Any]]:
    """Sightings of these boxes in the window, from one camera (or, only_other, from no CCTV camera)."""
    if not boxes:
        return []
    by_id = {v: k for k, v in boxes.items()}
    cams = _cams()
    with session() as s:
        q = select(Sighting).where(Sighting.carton_id.in_(list(by_id)))
        if not only_other:
            ids = [cam_id, "POV"] if (_cam_of(cam_id) or {}).get("kind") == "pov" else [cam_id]
            q = q.where(Sighting.camera_id.in_(ids))
        rows = list(s.exec(q.order_by(Sighting.seen_at, Sighting.id)).all())
    out = []
    for r in rows:
        if only_other and (r.camera_id in cams or r.camera_id == "POV"):
            continue
        at = _aware(r.seen_at, (since or until or clock.now()).tzinfo)
        if (since and at < since) or (until and at > until):
            continue
        out.append({"code": by_id[r.carton_id], "kind": "record", "at": clock.iso(r.seen_at),
                    "time": clock.hhmm(r.seen_at), "offset_s": r.video_offset_s, "shelf_id": r.shelf_id,
                    "level": r.level, "resting": bool(r.resting), "direction": r.direction,
                    "camera_id": r.camera_id, "label": S._source_label(r)})
    return out


def _dedupe(hits: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """A played demo clip leaves a record at the same clip second as its footage: keep the record (it has a time)."""
    recs = [h for h in hits if h["kind"] == "record" and h.get("offset_s") is not None]
    keep = []
    for h in hits:
        if h["kind"] == "footage" and any(r["code"] == h["code"] and abs(r["offset_s"] - h["offset_s"]) <= SAME_MOMENT_S
                                          for r in recs):
            continue
        keep.append(h)
    return keep


def _scan_file(cam: dict[str, Any], wanted: set[str], deadline: float) -> tuple[list[dict[str, Any]], str | None]:
    """Sample a recorded clip and QR-decode each sampled frame. Stops at the deadline and says how far it got."""
    import cv2

    from app.settings import ROOT

    path = ROOT / str(cam.get("source"))
    cap = cv2.VideoCapture(str(path))
    if not cap.isOpened():
        return [], "the recorded clip could not be opened"
    fps = cap.get(cv2.CAP_PROP_FPS) or 15.0
    total = cap.get(cv2.CAP_PROP_FRAME_COUNT) / fps if fps else 0.0
    step = max(1, int(round(fps * SAMPLE_EVERY_S)))
    hits: list[dict[str, Any]] = []
    seen: set[str] = set()
    i, t, failed = 0, 0.0, 0
    try:
        while True:
            if time.perf_counter() > deadline:
                return hits, f"stopped at {t:.0f} s of {total:.0f} s: time budget used up"
            ok = cap.grab()
            if not ok:
                break
            if i % step == 0:
                ok, frame = cap.retrieve()
                t = i / fps
                codes = S._decode(frame) if ok else None
                if codes is None:
                    failed += 1
                for code in codes or []:
                    c = _short(code)
                    if c in wanted and c not in seen:  # first moment it is in view
                        seen.add(c)
                        hits.append({"code": c, "kind": "footage", "offset_s": round(t, 1), "shelf_id": None,
                                     "resting": False, "direction": None, "level": cam.get("level"),
                                     "clip": str(cam.get("source")), "label": "recorded clip"})
            i += 1
    finally:
        cap.release()
    return hits, (f"{failed} sampled frames could not be decoded" if failed else None)


# ------------------------------------------------------------------------------------------------ tool 1
def _route(cartons: list[Carton], max_cameras: int) -> tuple[list[dict[str, Any]], list[str]]:
    """Cameras worth scanning, most useful first: those that already recorded the boxes, receiving, hoists, the
    store aisles on the assigned and recorded floors, then the arrival gates. Returns (chosen, skipped ids)."""
    cams = _cams()
    order: list[str] = []

    def add(cid: str | None) -> None:
        if cid and cid in cams and cid not in order:
            order.append(cid)

    with session() as s:
        recorded = s.exec(select(Sighting.camera_id, Sighting.level)
                          .where(Sighting.carton_id.in_([c.id for c in cartons]))).all()
    for cid, _ in recorded:
        add((_cam_of(cid) or {}).get("id"))
    for c in cams.values():
        if c.get("kind") == "pov":
            add(c["id"])
    for c in cams.values():
        if c.get("kind") == "hoist":
            add(c["id"])
    levels = {c.dest_level for c in cartons} | {lv for _, lv in recorded if lv is not None}
    for c in cams.values():
        if c.get("kind") == "aisle" and c.get("level") in levels:
            add(c["id"])
    gates = set()
    for c in cartons:
        d = S._delivery(c)
        if d.get("gate"):
            gates.add(d["gate"])
    for c in cams.values():
        if c.get("kind") == "gate" and c.get("gate_id") in gates:
            add(c["id"])
    return [cams[i] for i in order[:max_cameras]], order[max_cameras:]


def investigate_lost_box(item: str, since: str | None = None, until: str | None = None,
                         max_cameras: int = DEFAULT_CAMERAS, budget_s: float = DEFAULT_BUDGET_S) -> Envelope:
    """Rebuild where a box went: one worker per camera on its route scans that camera's footage and records, one
    more reads phone and map scans, and the journey is merged with the last confirmed place. Read-only."""
    t0 = time.perf_counter()
    item = (item or "").strip()
    cartons, equip, groups = A._resolve_item(item)
    if groups:
        return env("needs_human", f"Which {item}? " + ", ".join(g["label"] for g in groups) + ".", confidence=0.6,
                   started=t0, human_action="Pick one.",
                   data={"query": item, "choices": A._item_choices(groups, "investigate")})
    if not cartons:
        if equip:
            return env("needs_human", f"{item} is equipment ({', '.join(e.tag for e in equip)}), not a box.",
                       confidence=0.6, started=t0, human_action="Ask for its tag history.",
                       data={"query": item, "equipment": [e.tag for e in equip]})
        return env("unmatched", f"Nothing in the orders matches '{item}'.", confidence=0.0, started=t0,
                   human_action="Try the item name, part number or box code.", data={"query": item})
    more = max(0, len(cartons) - MAX_BOXES)
    cartons = cartons[:MAX_BOXES]
    phases = {_short(c.label_code): S._phase(c, S._sightings(c.id), S._delivery(c)) for c in cartons}
    srcs: list[dict[str, Any]] = []
    from app.rules.cartons import carton_sources

    for c in cartons:
        srcs += carton_sources(c)
    has_sightings = any(S._sightings(c.id) for c in cartons)
    if all(p == "not_received" for p in phases.values()) and not has_sightings:
        d = S._delivery(cartons[0])
        return env("needs_human", f"{item}: delivery {cartons[0].delivery_id} has not been received "
                   f"({d.get('booking') or 'not arrived'}), so there is no journey to trace yet.",
                   confidence=0.5, started=t0, sources=srcs, human_action="Wait for the delivery, then ask again.",
                   data={"item": item, "phases": phases, "read_only": True, "steps": ["Plan: not received yet; nothing scanned."]})

    now = clock.now()
    until_dt = _when(until, now) or now
    since_dt = _when(since, now)
    if since_dt is None:
        starts = [_aware(c.received_at, now.tzinfo) for c in cartons if c.received_at]
        since_dt = min(starts) - timedelta(minutes=30) if starts else until_dt - timedelta(hours=DEFAULT_WINDOW_H)
    capped = until_dt - since_dt > timedelta(hours=MAX_WINDOW_H)
    if capped:
        since_dt = until_dt - timedelta(hours=MAX_WINDOW_H)
    cap = max(1, min(int(max_cameras or DEFAULT_CAMERAS), MAX_CAMERAS))
    budget = max(1.0, min(float(budget_s or DEFAULT_BUDGET_S), MAX_BUDGET_S))
    chosen, skipped = _route(cartons, cap)
    boxes = {_short(c.label_code): c.id for c in cartons}

    run, use_ai = AG.new_run(), AG.available()
    work_deadline = time.perf_counter() + budget
    AG.emit(run, "investigate_lost_box", "Plan", "plan",
            f"Investigating {', '.join(boxes)}: {len(chosen) + 1} {'agents' if use_ai else 'workers'} in parallel "
            f"({', '.join(c.get('name') or c['id'] for c in chosen)}, phone/map scans).")

    def scans_code(dl: float) -> dict[str, Any]:
        h = _records(None, boxes, since_dt, until_dt, only_other=True)
        return {"worker": SCANS, "camera_id": SCANS, "camera": "Phone and map scans", "kind": "scan",
                "footage": "records only", "hits": h, "status": "found" if h else "not_seen", "note": None}

    tasks: list[tuple[str, Callable[[float], dict[str, Any]]]] = []
    for cam in chosen:
        agent = _camera_agent(cam, boxes, since_dt, until_dt, run, work_deadline) if use_ai else None
        tasks.append((cam["id"], lambda dl, cam=cam, agent=agent: AG.run_agent_or_code(
            agent, lambda d: scan_camera(cam, boxes, since_dt, until_dt, d), lambda out: _merge_camera(cam, out), dl)))
    sagent = _scans_agent(boxes, since_dt, until_dt, run) if use_ai else None
    tasks.append((SCANS, lambda dl: AG.run_agent_or_code(sagent, scans_code, _merge_scans, dl)))
    results = run_workers(tasks, budget)
    for r in results:  # timed-out workers only know their name
        if r["worker"] != SCANS and "camera" not in r:
            cam = _cams().get(r["worker"], {})
            r.update({"camera_id": r["worker"], "camera": cam.get("name") or r["worker"], "kind": cam.get("kind"),
                      "level": cam.get("level"), "footage": "unknown"})

    journeys = [_journey(c, results) for c in cartons]
    plan = (f"Plan: {len(cartons)} box{'es' if len(cartons) > 1 else ''} ({', '.join(boxes)}), "
            f"records from {clock.hhmm(since_dt)} to {clock.hhmm(until_dt)}, {len(chosen)} camera{'s' if len(chosen) != 1 else ''}"
            + (f" (skipped {', '.join(skipped)}: camera limit)" if skipped else "") + " and phone/map scans, in parallel.")
    steps = [plan] + [_ai_step(r, _worker_step(r, boxes)) for r in results]
    steps.append("Merge: " + " ".join(j["summary"] for j in journeys))
    checked_answer = " ".join(j["summary"] for j in journeys)
    coord = None
    if use_ai:
        findings = "\n".join(f"- {r.get('camera') or r['worker']}: {r['agent']['finding']}" for r in results if r.get("agent"))
        coord = _coordinate(run, "investigate_lost_box", ROLE_COORD_INVESTIGATE,
                            f"Box journeys checked against the tools:\n{checked_answer}\n\nCamera agents reported:\n{findings}",
                            checked_answer + json.dumps([r["hits"] for r in results], default=str)
                            + " ".join(str(c.dest_shelf_id) for c in cartons), budget)
        steps.append(_coord_step(coord))

    for r in results:
        for h in r["hits"]:
            srcs.append(_hit_source(h, r))
    offers = [o for j in journeys for o in j["offers"]][:4]
    found = [j for j in journeys if j["last"]]
    answer = coord["finding"] if coord and coord.get("ok") else checked_answer
    if any(h.get("kind") == "footage" for r in results for h in r["hits"]):
        answer += " Clip seconds are positions in each camera's clip, not site times."
    if found and any(p == "not_received" for p in phases.values()):
        answer += (f" The delivery record still says {cartons[0].delivery_id} has not arrived, but the box was seen;"
                   " ask the receiver to confirm the arrival.")
    if more:
        answer += f" {more} more box{'es' if more > 1 else ''} not traced (limit {MAX_BOXES})."
    status = "ok" if found else "needs_human"
    human = None if found else "Nothing on the route shows it: check receiving and ask the floor supervisor."
    replay_only = found and all(j["last"]["kind"] == "footage" for j in found)
    confidence = 0.2 if not found else 0.55 if replay_only else 0.8 if all(j["last"].get("resting") for j in found) else 0.6
    data = {"item": item, "boxes": list(boxes), "journeys": journeys, "workers": [_worker_row(r) for r in results],
            "window": {"since": clock.iso(since_dt), "until": clock.iso(until_dt), "capped": capped},
            "skipped_cameras": skipped, "offers": offers, "steps": steps, "read_only": True,
            "budget": {"seconds": budget, "cameras": cap}, "checked_answer": checked_answer,
            "ai": _ai_summary(results, coord, use_ai, run)}
    return env(status, answer, confidence=confidence, sources=srcs, human_action=human, started=t0, data=data)


def _journey(c: Carton, results: list[dict[str, Any]]) -> dict[str, Any]:
    code = _short(c.label_code)
    stops = []
    for r in results:
        hs = [h for h in r["hits"] if h["code"] == code]
        if not hs:
            continue
        hs.sort(key=lambda h: (h.get("at") or "", h.get("offset_s") or 0.0))
        rank = (3 if any(h.get("resting") and h.get("shelf_id") for h in hs) else 0 if all(h.get("level") == 0 for h in hs)
                else 2) if r["worker"] == SCANS else ROUTE_RANK.get(r.get("kind") or "", 2)
        first_at = next((h["at"] for h in hs if h.get("at")), None)
        stops.append({"camera_id": r["camera_id"], "camera": r["camera"], "rank": rank, "hits": hs, "first_at": first_at})
    stops.sort(key=lambda s: (s["rank"], s["first_at"] or ""))
    not_seen = [r["camera"] for r in results if r["status"] == "not_seen" and r["worker"] != SCANS]
    gaps = [r["camera"] for r in results if r["status"] in ("timeout", "error", "no_footage")]
    if not stops:
        return {"code": code, "item": c.item_name, "stops": [], "last": None, "not_seen_by": not_seen,
                "unchecked": gaps, "offers": [],
                "summary": f"{code}: no camera, phone or map scan shows it in this window"
                           + (f" (checked {', '.join(not_seen)})" if not_seen else "") + "."}
    last_stop = stops[-1]
    last = dict(last_stop["hits"][-1])
    last["place"] = _place(last, last_stop["camera"])
    last["camera"] = last_stop["camera"]
    path = " → ".join(f"{s['camera']} (" + ", ".join(_hit_words(h) for h in s["hits"]) + ")" for s in stops)
    lv = last.get("level")
    verdict = ""
    if last.get("resting") and last.get("shelf_id"):
        if c.dest_shelf_id and last["shelf_id"] != c.dest_shelf_id:
            verdict = f", not its shelf (it belongs on {c.dest_shelf_id})"
        elif c.dest_shelf_id:
            verdict = ", its own shelf"
    elif last_stop["rank"] == 0:
        verdict = ", still at receiving, not put away"
    elif lv is not None and c.dest_level is not None and lv != c.dest_level:
        verdict = f", not its floor (it belongs on {_level_word(c.dest_level)}, {c.dest_shelf_id or 'any shelf'})"
    elif not last.get("resting"):
        verdict = ", not on a shelf yet"
    how = last.get("label") or last["kind"]
    summary = f"{code}: {path}. Last confirmed: {last['place']}{verdict} ({how})."
    if len(stops) == 1 and stops[0]["rank"] == 0:
        summary += " Nothing after receipt."
    offers = []
    if last.get("resting") and last.get("shelf_id") and c.dest_shelf_id and last["shelf_id"] != c.dest_shelf_id:
        offers.append({"label": f"Ask to move {code} to {c.dest_shelf_id}",
                       "say": f"move box {code} to shelf {c.dest_shelf_id}"})
    elif not last.get("resting") or (lv is not None and lv != c.dest_level):
        role = _role_for(lv)
        if role:
            offers.append({"label": f"Ask {role} to look for {code}",
                           "say": f"tell {role} to look for box {code} near {last['place']}"})
    return {"code": code, "item": c.item_name, "assigned_shelf": c.dest_shelf_id, "assigned_level": c.dest_level,
            "stops": stops, "last": last, "not_seen_by": not_seen, "unchecked": gaps, "offers": offers,
            "summary": summary}


def _worker_step(r: dict[str, Any], boxes: dict[str, int]) -> str:
    name = r.get("camera") or r["worker"]
    if r["status"] == "timeout":
        return f"{name}: not finished, the time budget ran out."
    if r["status"] == "error":
        return f"{name}: {r.get('note') or 'failed'}."
    if r["status"] == "no_footage":
        return f"{name}: {r.get('note') or 'no footage'}."
    src = r.get("footage")
    if not r["hits"]:
        return f"{name} ({src}): none of {', '.join(boxes)} seen." + (f" {r['note']}." if r.get("note") else "")
    by: dict[str, list[str]] = {}
    for h in r["hits"]:
        by.setdefault(h["code"], []).append(_hit_words(h))
    return f"{name} ({src}): " + "; ".join(f"{k} {', '.join(v)}" for k, v in by.items()) + "."


def _worker_row(r: dict[str, Any]) -> dict[str, Any]:
    return {"worker": r["worker"], "camera": r.get("camera"), "status": r["status"], "footage": r.get("footage"),
            "hits": len(r["hits"]), "ms": r.get("ms"), "note": r.get("note"), "mode": r.get("mode", "code"),
            "model": (r.get("agent") or {}).get("model"), "finding": (r.get("agent") or {}).get("finding"),
            "fallback_reason": r.get("fallback_reason")}


def _hit_source(h: dict[str, Any], r: dict[str, Any]) -> dict[str, Any]:
    what = _hit_words(h)
    if h["kind"] == "footage":
        return {"type": "video", "id": h.get("clip") or r["camera_id"], "offset_s": h.get("offset_s"),
                "ref": f"{r.get('camera')}: {h['code']} {what} ({h.get('label')})"}
    return {"type": "camera_frame" if r["worker"] != SCANS else "scan", "id": h.get("camera_id") or r["camera_id"],
            "timestamp": h.get("at"), "offset_s": h.get("offset_s"), "ref": f"{h['code']} {what} ({h.get('label')})"}


# ------------------------------------------------------------------------------------------------ tool 2
def _latest_sightings() -> tuple[dict[int, Sighting], dict[int, Sighting]]:
    """(newest sighting, newest resting-on-a-shelf sighting) per carton. Receiving (the gate count, the receiver's
    glasses) is where a journey starts: it is the newest only when nothing later in the journey was recorded."""
    last: dict[int, Sighting] = {}
    first: dict[int, Sighting] = {}
    rest: dict[int, Sighting] = {}
    with session() as s:
        rows = list(s.exec(select(Sighting).order_by(Sighting.seen_at.desc(), Sighting.id.desc())).all())
    for g in rows:
        (first if _at_receiving(g.camera_id) and not g.resting else last).setdefault(g.carton_id, g)
        if g.resting and g.shelf_id:
            rest.setdefault(g.carton_id, g)
    for cid, g in first.items():
        last.setdefault(cid, g)
    return last, rest


def _floor_worker(level: int, stale_h: float) -> dict[str, Any]:
    now = clock.now()
    with session() as s:
        cartons = list(s.exec(select(Carton)).all())
        unknown = list(s.exec(select(UnknownCode)).all())
    last, rest = _latest_sightings()
    problems: list[dict[str, Any]] = []
    checked = 0
    not_received = 0
    for c in cartons:
        lg = last.get(c.id)
        received = bool(c.received_at) or c.status not in ("expected",) or lg is not None
        if c.dest_level == level and not received:
            not_received += 1
            continue
        if not received:
            continue
        code = _short(c.label_code)
        base = {"code": code, "item": c.item_name, "assigned": c.dest_shelf_id or _level_word(c.dest_level),
                "delivery_id": c.delivery_id}
        if lg is None:
            if c.dest_level == level:
                checked += 1
                problems.append({**base, "group": "missing", "place": None, "seen": None, "source": "no record",
                                 "why": "received, never recorded on a floor"})
            continue
        lv = lg.level if lg.level is not None else (int(lg.shelf_id[1]) if lg.shelf_id and lg.shelf_id[1:2].isdigit() else None)
        kind = (_cam_of(lg.camera_id) or {}).get("kind")
        r = rest.get(c.id)
        moved_wrong = lv is not None and lv != c.dest_level and (lg.resting or kind == "hoist")
        seen = {"place": S._where(lg.shelf_id, lv) if lg.shelf_id else (_cam_of(lg.camera_id) or {}).get("name") or lg.camera_id,
                "seen": clock.hhmm(lg.seen_at), "source": S._source_label(lg)}
        if moved_wrong:
            if lv == level:
                checked += 1
                problems.append({**base, **seen, "group": "wrong_floor",
                                 "why": f"belongs on {_level_word(c.dest_level)} ({c.dest_shelf_id or 'any shelf'})"})
            continue
        if c.dest_level != level:
            continue
        checked += 1
        if not lg.resting:
            where = "at receiving" if _at_receiving(lg.camera_id) else f"near {seen['place']}"
            problems.append({**base, **seen, "group": "missing", "why": f"last recorded moving {where}, not on a shelf"})
        elif r is lg and c.dest_shelf_id and r.shelf_id != c.dest_shelf_id:
            problems.append({**base, **seen, "group": "wrong_shelf", "why": f"belongs on {c.dest_shelf_id}"})
        elif _aware(lg.seen_at, now.tzinfo) < now - timedelta(hours=stale_h):
            problems.append({**base, **seen, "group": "stale", "why": f"not recorded for over {stale_h:g} h"})
    for u in unknown:
        if _level_of_camera(u.camera_id) == level:
            problems.append({"code": u.code, "item": None, "assigned": None, "delivery_id": None, "group": "unknown",
                             "place": (S._camera(u.camera_id) or {}).get("name") or u.camera_id,
                             "seen": clock.hhmm(u.last_seen), "source": "camera record",
                             "why": f"label read {u.count} time{'s' if u.count != 1 else ''}, not in any order"})
    problems.sort(key=lambda p: (GROUPS.index(p["group"]), p["code"]))
    return {"worker": f"L{level}", "level": level, "role": _role_for(level), "status": "found" if problems else "clear",
            "hits": problems, "checked": checked, "not_received": not_received, "note": None}


def floor_stock_check(level: int | None = None, stale_hours: float | None = None,
                      budget_s: float = DEFAULT_BUDGET_S) -> Envelope:
    """End-of-day stock check: one worker per floor lists boxes that are missing, on the wrong shelf or floor, not
    recorded lately, or carry an unknown label, grouped per floor supervisor. Records and sightings only; read-only."""
    t0 = time.perf_counter()
    with session() as s:
        known = sorted({c.dest_level for c in s.exec(select(Carton)).all() if c.dest_level is not None})
    if level is not None:
        try:
            level = int(level)
        except (TypeError, ValueError):
            level = -1
        if level not in known:
            return env("unmatched", f"There is no floor {level} with boxes in the records "
                       f"(floors: {', '.join(_level_word(x) for x in known)}).", confidence=0.0, started=t0,
                       human_action="Pick one of those floors.", data={"levels": known})
    levels = [level] if level is not None else known
    stale_h = max(1.0, float(stale_hours or DEFAULT_STALE_H))
    budget = max(1.0, min(float(budget_s or DEFAULT_BUDGET_S), MAX_BUDGET_S))
    run, use_ai = AG.new_run(), AG.available()
    AG.emit(run, "floor_stock_check", "Plan", "plan",
            f"Stock check: {len(levels)} floor {'agent' if use_ai else 'worker'}{'s' if len(levels) != 1 else ''} in parallel.")

    def floor_task(lv: int) -> Callable[[float], dict[str, Any]]:
        agent = _floor_agent(lv, stale_h, run) if use_ai else None
        return lambda dl: AG.run_agent_or_code(agent, lambda d: _floor_worker(lv, stale_h), _merge_last, dl)

    results = run_workers([(f"L{lv}", floor_task(lv)) for lv in levels], budget)
    floors = []
    srcs: list[dict[str, Any]] = []
    for r in results:
        lv = r.get("level", int(r["worker"][1:]))
        counts = {g: sum(1 for p in r["hits"] if p["group"] == g) for g in GROUPS}
        floors.append({"level": lv, "name": _level_word(lv), "role": r.get("role") or _role_for(lv),
                       "status": r["status"], "checked": r.get("checked", 0), "not_received": r.get("not_received", 0),
                       "counts": {k: v for k, v in counts.items() if v}, "problems": r["hits"], "ms": r.get("ms"),
                       "note": r.get("note")})
        for p in r["hits"][:15]:
            srcs.append({"type": "carton_label" if p["group"] != "unknown" else "unknown_label",
                         "id": p["code"], "ref": f"{GROUP_WORDS[p['group']]}: {p.get('place') or 'no record'}"
                                                 + (f" at {p['seen']}" if p.get("seen") else "") + f"; {p['why']}"})
    total = sum(len(f["problems"]) for f in floors)
    checked = sum(f["checked"] for f in floors)
    srcs.append({"type": "records", "id": "cartons+sightings", "ref": f"{checked} boxes checked on {len(floors)} floor(s)"})

    def floor_line(f: dict[str, Any]) -> str:
        if f["status"] in ("timeout", "error"):
            return f"{f['name']}: not checked ({f['note'] or f['status']})."
        if not f["problems"]:
            return f"{f['name']}: no problems ({f['checked']} boxes)."
        parts = ", ".join(f"{n} {GROUP_WORDS[g]}" for g, n in f["counts"].items())
        return f"{f['name']} ({f['role'] or 'no supervisor set'}): {parts}."

    steps = [f"Plan: {len(levels)} floor{'s' if len(levels) != 1 else ''} in parallel; 'not seen lately' = over {stale_h:g} h."]
    steps += [_ai_step(r, floor_line(f)) for r, f in zip(results, floors)]
    worst = [p for f in floors for p in f["problems"]]
    worst.sort(key=lambda p: GROUPS.index(p["group"]))
    top = "; ".join(f"{p['code']} {GROUP_WORDS[p['group']]} ({p.get('place') or 'no record'}, {p['why']})" for p in worst[:5])
    scope = "all floors" if level is None else _level_word(level)
    answer = (f"Stock check, {scope}: {total} problem{'s' if total != 1 else ''} in {checked} boxes. "
              + " ".join(floor_line(f) for f in floors if f["problems"] or f["status"] in ("timeout", "error"))
              + (f" Most urgent: {top}." if top else ""))
    checked_answer = answer
    coord = None
    if use_ai:
        findings = "\n".join(f"- {_level_word(r.get('level'))}: {r['agent']['finding']}" for r in results if r.get("agent"))
        facts = checked_answer + " " + json.dumps([{k: p.get(k) for k in ("code", "group", "place", "why", "assigned")}
                                                   for p in worst], default=str)
        coord = _coordinate(run, "floor_stock_check", ROLE_COORD_STOCK,
                            f"Stock check checked against the records:\n{checked_answer}\n\nFloor agents reported:\n{findings}",
                            facts, budget)
        steps.append(_coord_step(coord))
        if coord.get("ok"):
            answer = coord["finding"]
    offers = [{"label": f"Ask to move {p['code']} to {p['assigned']}", "say": f"move box {p['code']} to shelf {p['assigned']}"}
              for p in worst if p["group"] == "wrong_shelf"][:3]
    failed = [f for f in floors if f["status"] in ("timeout", "error")]
    status = "needs_human" if failed and len(failed) == len(floors) else "ok"
    data = {"scope": scope, "floors": floors, "problems": total, "checked": checked, "stale_hours": stale_h,
            "offers": offers, "steps": steps, "read_only": True,
            "workers": [{"worker": r["worker"], "status": r["status"], "hits": len(r["hits"]), "ms": r.get("ms"),
                         "note": r.get("note"), "mode": r.get("mode", "code"), "model": (r.get("agent") or {}).get("model"),
                         "finding": (r.get("agent") or {}).get("finding"), "fallback_reason": r.get("fallback_reason")}
                        for r in results],
            "checked_answer": checked_answer, "ai": _ai_summary(results, coord, use_ai, run)}
    return env(status, answer, confidence=0.85 if not failed else 0.5, sources=srcs, started=t0, data=data,
               human_action="Some floors were not checked; run it again." if failed else None)


# ------------------------------------------------------------------------------------------------ tool 3
def delivery_dispute(delivery_id: str, claimed_count: int | None = None, claimed_codes: str | list[str] | None = None,
                     budget_s: float = DEFAULT_BUDGET_S) -> Envelope:
    """A supplier's claim about a delivery against the evidence: what the records expect, what the gate counted, and
    where each box was seen after receipt. Three workers in parallel; read-only (the evidence pack is offered)."""
    t0 = time.perf_counter()
    from app.services import deliveries

    did = re.sub(r"^DEL-?", "DEL-", (delivery_id or "").strip().upper())
    d, b, cs = deliveries.get_delivery(did)
    if d is None:
        return env("unmatched", f"No delivery {did} in the records.", confidence=0.0, started=t0,
                   human_action="Check the delivery id (e.g. DEL-2211).", data={"delivery_id": did})
    expected = [_short(c.label_code) for c in cs]
    boxes = {_short(c.label_code): c.id for c in cs}
    if isinstance(claimed_codes, str):
        claimed_codes = re.split(r"[,\s]+", claimed_codes)
    claimed = [_short(x).upper() for x in (claimed_codes or []) if x]
    budget = max(1.0, min(float(budget_s or DEFAULT_BUDGET_S), MAX_BUDGET_S))

    def records(_: float) -> dict[str, Any]:
        st = deliveries.status(did)
        return {"status": "found", "hits": [], "data": st.data, "answer": st.answer, "sources": [s.model_dump() for s in st.sources]}

    def gate(dl: float) -> dict[str, Any]:
        st = deliveries.status(did).data or {}
        if st.get("seen") or st.get("missing"):
            return {"status": "found", "hits": [], "counted": st.get("seen") or [], "short": st.get("missing") or [],
                    "how": "proof-of-delivery clip", "offsets": st.get("seen_offsets") or {}}
        counted: dict[str, float] = {}
        for cam in _cams().values():
            if cam.get("kind") != "pov":
                continue
            r = scan_camera(cam, boxes, None, None, dl)
            for h in r["hits"]:
                if h.get("event") == "counted" and h.get("delivery_id") in (None, did):
                    counted.setdefault(h["code"], h["offset_s"])
        if not counted:
            return {"status": "not_seen", "hits": [], "counted": [], "short": [], "how": "no receipt count recorded"}
        return {"status": "found", "hits": [], "counted": list(counted), "short": [c for c in expected if c not in counted],
                "how": "demo replay of the receiving clip, not yet recorded", "offsets": counted}

    def after(dl: float) -> dict[str, Any]:
        since = _aware(b.arrived_at, clock.now().tzinfo) if b and b.arrived_at else None
        found: dict[str, list[dict[str, Any]]] = {}
        for h in _records(None, boxes, since, None, only_other=True):  # phone and map scans
            found.setdefault(h["code"], []).append({**h, "camera": h.get("camera_id")})
        for cam in _cams().values():  # store, hoist and room cameras: records and footage (receiving is the gate count)
            if cam.get("kind") in ("pov", "gate") or time.perf_counter() > dl:
                continue
            for h in scan_camera(cam, boxes, since, None, dl)["hits"]:
                found.setdefault(h["code"], []).append({**h, "camera": cam.get("name") or cam["id"]})
        # per box: where it came to rest if anywhere, else the last thing seen; a record outranks a replay
        best = {code: max(hs, key=lambda h: (bool(h.get("resting") and h.get("shelf_id")), h["kind"] == "record",
                                             h.get("at") or "", h.get("offset_s") or 0.0))
                for code, hs in found.items()}
        return {"status": "found" if best else "not_seen", "hits": list(best.values())}

    run, use_ai = AG.new_run(), AG.available()
    AG.emit(run, "delivery_dispute", "Plan", "plan",
            f"Checking the claim on {did}: 3 {'agents' if use_ai else 'workers'} in parallel (records, gate count, after receipt).")
    specs = [("records", records, "read_delivery_records", ROLE_RECORDS,
              "the delivery record: booking, arrival, expected boxes, proof-of-delivery count"),
             ("gate_count", gate, "read_gate_count", ROLE_GATE, "how many boxes were counted at receipt and which were short"),
             ("after_receipt", after, "find_boxes_after_receipt", ROLE_AFTER,
              "where each box of the delivery was seen after receipt (cameras, phone and map scans)")]
    tasks = []
    for name, fn, tool_name, role, what in specs:
        agent = _dispute_agent(name, did, fn, tool_name, role, what, run) if use_ai else None
        tasks.append((name, lambda dl, agent=agent, fn=fn: AG.run_agent_or_code(agent, fn, _merge_last, dl)))
    results = run_workers(tasks, budget)
    rec, gt, aft = (next(r for r in results if r["worker"] == w) for w in ("records", "gate_count", "after_receipt"))
    rd = rec.get("data") or {}
    booking = rd.get("booking_status") or (b.status if b else "unknown")
    counted = gt.get("counted") or []
    short = gt.get("short") or []
    later = {h["code"]: h for h in aft["hits"]}

    lines = [f"The order expects {len(expected)} box{'es' if len(expected) != 1 else ''} ({', '.join(expected)})."]
    if claimed_count is not None:
        lines.insert(0, f"Supplier claims {claimed_count}.")
    if booking in ("scheduled", "pending_confirm", "not_arrived"):
        lines.append(f"Records: {did} has not arrived ({booking}).")
    elif booking == "cannot_determine":
        lines.append(f"Records: whether {did} arrived cannot be determined (gate camera offline).")
    if gt["status"] == "found":
        lines.append(f"Gate count ({gt['how']}): {len(counted)} of {len(expected)}"
                     + (f", short {', '.join(short)}." if short else "."))
    elif gt["status"] in ("timeout", "error"):
        lines.append(f"Gate count: not checked ({gt.get('note')}).")
    else:
        lines.append("Gate count: none recorded.")
    for code in short:
        h = later.get(code)
        if h:
            lines.append(f"{code} was not counted at the gate but was seen afterwards ({h.get('camera')}, "
                         f"{_hit_words(h)}, {h.get('label')}): the gate count may be wrong.")
        else:
            lines.append(f"{code} was not counted at the gate and has not been seen anywhere since.")
    bad = [c for c in claimed if c not in expected]
    if bad:
        lines.append(f"Not on this order: {', '.join(bad)}.")
    if aft["status"] in ("timeout", "error"):
        lines.append(f"After receipt: not checked ({aft.get('note')}).")
    verdict = None
    if claimed_count is not None and gt["status"] == "found":
        if claimed_count > len(counted):
            backed = [c for c in short if c in later]
            verdict = (f"The claim of {claimed_count} is above the gate count of {len(counted)}"
                       + (f"; later sightings of {', '.join(backed)} support the supplier." if backed
                          else "; nothing seen on site supports the extra boxes."))
        elif claimed_count == len(counted):
            verdict = f"The claim matches the gate count ({len(counted)})."
        else:
            verdict = f"The gate counted more ({len(counted)}) than the supplier claims ({claimed_count})."
    answer = " ".join(lines) + (f" {verdict}" if verdict else "")
    checked_answer = answer

    srcs = list(rec.get("sources") or [])
    for code, off in (gt.get("offsets") or {}).items():
        srcs.append({"type": "video", "id": "receiving clip", "offset_s": off, "ref": f"{code} counted ({gt['how']})"})
    for h in aft["hits"]:
        srcs.append({"type": "video" if h["kind"] == "footage" else "camera_frame", "id": h.get("clip") or h.get("camera") or "?",
                     "offset_s": h.get("offset_s"), "timestamp": h.get("at"),
                     "ref": f"{h['code']} {_hit_words(h)} ({h.get('label')})"})
    steps = [f"Plan: three checks in parallel for {did}.",
             f"Records: {rec.get('answer') or rec.get('note')}",
             "Gate count: " + (f"{len(counted)} of {len(expected)} ({gt['how']})" if gt["status"] == "found"
                               else gt.get("note") or "none recorded") + ".",
             "After receipt: " + ("; ".join(f"{k} {_hit_words(v)} ({v.get('camera')})" for k, v in later.items())
                                  if later else aft.get("note") or "no box seen") + "."]
    steps = [steps[0]] + [_ai_step(r, x) for r, x in zip(results, steps[1:])]
    coord = None
    if use_ai:
        findings = "\n".join(f"- {r['worker']}: {r['agent']['finding']}" for r in results if r.get("agent"))
        coord = _coordinate(run, "delivery_dispute", ROLE_COORD_DISPUTE,
                            f"Claim checked against the evidence:\n{checked_answer}\n\nAgents reported:\n{findings}",
                            checked_answer + json.dumps(aft["hits"], default=str), budget)
        steps.append(_coord_step(coord))
        if coord.get("ok"):
            answer = coord["finding"]
    offers = [{"label": f"Build the evidence pack for {did}", "say": f"evidence pack for {did}"}]
    unsure = booking in ("scheduled", "pending_confirm", "not_arrived", "cannot_determine") or gt["status"] != "found"
    status = "needs_human" if unsure else "ok"
    data = {"delivery_id": did, "booking": booking, "expected": expected, "claimed_count": claimed_count,
            "claimed_codes": claimed, "counted": counted, "short": short,
            "seen_after": {k: {"camera": v.get("camera"), "what": _hit_words(v), "label": v.get("label")} for k, v in later.items()},
            "verdict": verdict, "offers": offers, "steps": steps, "read_only": True, "checked_answer": checked_answer,
            "workers": [{"worker": r["worker"], "status": r["status"], "ms": r.get("ms"), "note": r.get("note"),
                         "mode": r.get("mode", "code"), "model": (r.get("agent") or {}).get("model"),
                         "finding": (r.get("agent") or {}).get("finding")} for r in results],
            "ai": _ai_summary(results, coord, use_ai, run)}
    return env(status, answer, confidence=0.85 if not unsure else 0.5, sources=srcs, started=t0, data=data,
               human_action="Confirm the arrival and count with the receiver before answering the supplier." if unsure else None)


# ------------------------------------------------------------------------------------------------ AI agents
GROUND = (" You only know what your tools return: call them before answering. Never guess, and never mention a box,"
          " shelf, camera or time your tools did not return. Clip seconds (+4.8 s) are positions in a demo clip, not"
          " site times. Answer in one or two plain sentences.")
ROLE_CAMERA = ("You are the camera agent for {name} on a construction site ({kind} camera, {level}). Your job: find"
               " out whether these boxes passed or rest in front of your camera. Check this camera's recorded"
               " sightings and its footage, then say which boxes it saw, where and when, or that it saw none." + GROUND)
ROLE_SCANS = ("You are the scans agent on a construction site. Your job: read phone and map scans (people scanning a"
              " box's QR label or marking it on the map) for these boxes and say where each was last scanned." + GROUND)
ROLE_FLOOR = ("You are the stock-check agent for {level} on a construction site (floor supervisor {role}). Call"
              " list_floor_problems for your floor, then tell the supervisor how many problems there are and the most"
              " urgent first (wrong floor, missing, wrong shelf, unknown label, not seen lately), with what to do. The"
              " problems are exactly the items in 'hits'; boxes counted in 'not_received' have not been delivered"
              " yet and are not problems." + GROUND)
ROLE_RECORDS = "You are the records agent settling a supplier's claim about a delivery. Read the delivery record and" \
               " say what it shows: booking status, arrival, expected boxes, and any proof-of-delivery count." + GROUND
ROLE_GATE = "You are the gate-count agent settling a supplier's claim about a delivery. Read the receipt count and say" \
            " how many boxes were counted and which were short, and how the count was made." + GROUND
ROLE_AFTER = "You are the after-receipt agent settling a supplier's claim about a delivery. Find where each box was seen" \
             " after it was received, especially any box the gate count missed." + GROUND
COORD = (" Use only the facts given above the agents' reports; if an agent's report disagrees with the checked facts,"
         " the checked facts win. Do not add any box code, shelf, camera or time that is not in them. Write two or three"
         " short plain sentences, no lists. Keep every caution in the checked facts (for example a delivery the"
         " records say has not arrived, or a count from a demo replay). Recommend only checking with a person or the"
         " follow-ups offered; never recommend changing records or stock yourself.")
ROLE_COORD_INVESTIGATE = ("You coordinate camera agents investigating where a box went on a construction site. Tell the"
                          " site supervisor the box's path, where it was last confirmed, whether that is its assigned"
                          " shelf or floor, and what to do next." + COORD)
ROLE_COORD_STOCK = ("You coordinate floor agents running the end-of-day stock check. Tell the logistics lead the total,"
                    " the floors with problems, and the most urgent boxes to deal with first." + COORD)
ROLE_COORD_DISPUTE = ("You coordinate agents settling a supplier's claim about a delivery. Say what the supplier claims,"
                      " what the gate counted, whether later sightings support the claim, and what to do next." + COORD)


def _pick(codes: Any, boxes: dict[str, int]) -> dict[str, int]:
    want = {_short(str(x)).upper() for x in (codes or [])}
    return {c: i for c, i in boxes.items() if c in want} or dict(boxes)


def _hits_summary(r: Any) -> str:
    hits = (r or {}).get("hits") if isinstance(r, dict) else None
    if hits is None:
        return (r or {}).get("error", "done") if isinstance(r, dict) else "done"
    if not hits:
        return "no sightings" + (f" ({r['note']})" if r.get("note") else "")
    codes = sorted({h["code"] for h in hits})
    return f"{len(hits)} sighting{'s' if len(hits) != 1 else ''} of {', '.join(codes)}"


def _camera_agent(cam: dict[str, Any], boxes: dict[str, int], since: datetime, until: datetime, run: str,
                  deadline: float) -> AG.Agent:
    name = cam.get("name") or cam["id"]

    def records(box_codes: list[str] | None = None) -> dict[str, Any]:
        r = scan_camera(cam, _pick(box_codes, boxes), since, until, deadline, parts=("records",))
        return {"hits": r["hits"], "note": None}

    def footage(box_codes: list[str] | None = None) -> dict[str, Any]:
        r = scan_camera(cam, _pick(box_codes, boxes), since, until, deadline, parts=("footage",))
        return {"hits": r["hits"], "footage": r["footage"], "note": r["note"]}

    codes = {"box_codes": ("string[]", "Box codes to look for, e.g. DM0401")}
    tools = [AG.Tool("read_camera_records", f"Sightings {name} recorded for these boxes, with site times.", codes,
                     records, _hits_summary),
             AG.Tool("scan_camera_footage", f"Scan {name}'s footage for these boxes' QR labels (clip seconds).", codes,
                     footage, _hits_summary)]
    role = ROLE_CAMERA.format(name=name, kind=cam.get("kind") or "site", level=_level_word(cam.get("level")))
    task = (f"Boxes to look for: {', '.join(boxes)}. Records window: {clock.hhmm(since)} to {clock.hhmm(until)} site "
            "time. Check both the records and the footage.")
    return AG.Agent(name, role, task, tools, run=run, tool_name="investigate_lost_box")


def _scans_agent(boxes: dict[str, int], since: datetime, until: datetime, run: str) -> AG.Agent:
    def scans(box_codes: list[str] | None = None) -> dict[str, Any]:
        return {"hits": _records(None, _pick(box_codes, boxes), since, until, only_other=True), "note": None}

    tools = [AG.Tool("read_phone_and_map_scans", "Phone and map scans of these boxes, with site times and shelves.",
                     {"box_codes": ("string[]", "Box codes, e.g. DM0401")}, scans, _hits_summary)]
    return AG.Agent("Phone and map scans", ROLE_SCANS, f"Boxes: {', '.join(boxes)}.", tools, run=run,
                    tool_name="investigate_lost_box")


def _gathered(out: dict[str, Any]) -> list[dict[str, Any]]:
    """Every sighting the agent's tools returned (each once). These, not the agent's words, are the facts."""
    seen, hits = set(), []
    for c in out["calls"]:
        res = c["result"]
        for h in (res.get("hits") or []) if isinstance(res, dict) else []:
            k = json.dumps(h, sort_keys=True, default=str)
            if k not in seen:
                seen.add(k)
                hits.append(h)
    return hits


def _merge_camera(cam: dict[str, Any], out: dict[str, Any]) -> dict[str, Any] | None:
    if not out["calls"]:
        return None
    hits = _dedupe(_gathered(out))
    looked_footage = any(c["tool"] == "scan_camera_footage" for c in out["calls"])
    notes = [c["result"].get("note") for c in out["calls"] if isinstance(c["result"], dict) and c["result"].get("note")]
    footage = _footage_label(cam)
    status = "found" if hits else "no_footage" if footage == "none" and not looked_footage else "not_seen"
    return {"worker": cam["id"], "camera_id": cam["id"], "camera": cam.get("name") or cam["id"], "kind": cam.get("kind"),
            "level": cam.get("level"), "footage": footage if looked_footage else "records only", "status": status,
            "hits": hits, "note": "; ".join(notes) or None}


def _merge_scans(out: dict[str, Any]) -> dict[str, Any] | None:
    if not out["calls"]:
        return None
    hits = _gathered(out)
    return {"worker": SCANS, "camera_id": SCANS, "camera": "Phone and map scans", "kind": "scan",
            "footage": "records only", "hits": hits, "status": "found" if hits else "not_seen", "note": None}


def _merge_last(out: dict[str, Any]) -> dict[str, Any] | None:
    """The last good tool result is the worker's result (floor problems, delivery record, gate count...)."""
    good = [c["result"] for c in out["calls"] if isinstance(c["result"], dict) and "status" in c["result"]]
    return dict(good[-1]) if good else None


def _floor_agent(level: int, stale_h: float, run: str) -> AG.Agent:
    def problems(level_: int | None = None, **_: Any) -> dict[str, Any]:
        lv = level_ if level_ is not None else level
        if int(lv) != level:
            return {"error": f"you check {_level_word(level)} only"}
        return _floor_worker(level, stale_h)

    def summary(r: Any) -> str:
        if not isinstance(r, dict) or "hits" not in r:
            return (r or {}).get("error", "done") if isinstance(r, dict) else "done"
        return f"{len(r['hits'])} problem{'s' if len(r['hits']) != 1 else ''} in {r.get('checked', 0)} boxes"

    tool = AG.Tool("list_floor_problems", "Boxes on this floor that are missing, on the wrong shelf or floor, not "
                   "recorded lately, or carry an unknown label.", {"level": ("integer", "Floor: 0 = ground, 1-4")},
                   lambda level=None, **kw: problems(level), summary)
    role = ROLE_FLOOR.format(level=_level_word(level), role=_role_for(level) or "not set")
    return AG.Agent(f"{_level_word(level)} floor", role, f"Check {_level_word(level)} (level {level}).", [tool], run=run,
                    tool_name="floor_stock_check")


def _dispute_agent(name: str, did: str, fn: Callable[[float], dict[str, Any]], tool_name: str, role: str, what: str,
                   run: str) -> AG.Agent:
    def call(delivery_id: str = did) -> dict[str, Any]:
        if re.sub(r"^DEL-?", "DEL-", str(delivery_id).upper()) != did:
            return {"error": f"you only check {did}"}
        return fn(time.perf_counter() + 10)

    def summary(r: Any) -> str:
        if not isinstance(r, dict):
            return "done"
        if "error" in r:
            return r["error"]
        if "counted" in r:
            return f"{len(r['counted'])} counted, short {', '.join(r['short']) or 'none'}"
        if r.get("hits"):
            return _hits_summary(r)
        return (r.get("answer") or r.get("status") or "done")[:120]

    tool = AG.Tool(tool_name, f"For delivery {did}: {what}.", {"delivery_id": ("string", "The delivery id, e.g. DEL-2211")},
                   call, summary)
    label = {"records": "Records", "gate_count": "Gate count", "after_receipt": "After receipt"}[name]
    return AG.Agent(label, role, f"Delivery {did}.", [tool], run=run, tool_name="delivery_dispute")


def _coordinate(run: str, tool: str, role: str, task: str, facts: str, budget: float) -> dict[str, Any]:
    try:
        return AG.coordinate(run, tool, role, task, facts, time.perf_counter() + min(15.0, budget))
    except Exception as ex:  # noqa: BLE001  the checked answer stands
        from app.amber.base import scrub

        reason = scrub(f"{type(ex).__name__}: {ex}")
        AG.emit(run, tool, "coordinator", "fallback", f"The coordinator was unavailable ({reason}); checked answer used.")
        return {"ok": False, "finding": "", "error": reason, "model": AG.coordinator_model(), "tokens": {"in": 0, "out": 0},
                "cost_usd": 0.0, "ms": 0.0, "rejected": []}


def _ai_step(r: dict[str, Any], code_text: str) -> str:
    mode = r.get("mode", "code")
    if mode == "agent":
        a = r["agent"]
        calls = "; ".join(f"{c['tool']}({', '.join(str(v) for v in c['args'].values())}) → {c['summary']}" for c in a["calls"])
        return f"🤖 {a['name']} · {a['job']} ({a['ms'] / 1000:.1f} s): {calls.rstrip('.')}. Finding: {a['finding'] or '(none)'}"
    if mode == "code_fallback":
        return f"⚙ {code_text} (code worker: the AI agent was unavailable)"
    return code_text


def _coord_step(coord: dict[str, Any]) -> str:
    if coord.get("ok"):
        return f"🤖 {coord['name']} · coordinator ({coord['ms'] / 1000:.1f} s) wrote the answer from the agents' findings."
    if coord.get("rejected"):
        return f"⚙ {coord.get('name') or 'The coordinator'} (coordinator) named {', '.join(coord['rejected'])}, not in the evidence; the checked answer was used."
    return f"⚙ The coordinator was unavailable ({coord.get('error') or 'no answer'}); the checked answer was used."


def _ai_summary(results: list[dict[str, Any]], coord: dict[str, Any] | None, use_ai: bool, run: str) -> dict[str, Any]:
    agents = [r["agent"] for r in results if r.get("agent")] + ([coord] if coord and coord.get("model") else [])
    tin = sum(a["tokens"]["in"] for a in agents)
    tout = sum(a["tokens"]["out"] for a in agents)
    return {"mode": "agents" if use_ai else "code", "run": run,
            "agents": len([r for r in results if r.get("mode") == "agent"]) + (1 if coord and coord.get("ok") else 0),
            "fallbacks": len([r for r in results if r.get("mode") == "code_fallback"]),
            "models": sorted({a["model"] for a in agents if a.get("model")}),
            "tokens": {"in": tin, "out": tout}, "cost_usd": round(sum(a.get("cost_usd", 0.0) for a in agents), 6),
            "coordinator": None if not coord else {"ok": coord.get("ok"), "rejected": coord.get("rejected"),
                                                    "error": coord.get("error")}}
