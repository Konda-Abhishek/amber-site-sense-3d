"""Amber tools that drive the app (open a camera, play a clip, filter a view, show on the map, notify a role) and
tools for vague questions (search everything, site summary, explain an alert, item history).

App-action tools return `data.ui_action`; the dashboard and phone run it and show a toast. They also return
`data.links` (clip/stream URLs) so MCP clients, which have no screen, get something they can open instead.
Every answer is an envelope built only from records; when several records fit, `data.choices` lists them and
nothing is picked.
"""
from __future__ import annotations

import re
import time
from datetime import datetime, timedelta
from typing import Any

from sqlmodel import select

from app import clock
from app import display as dsp
from app.amber import context as ctx
from app.amber import resolve as R
from app.db import session
from app.envelope import Envelope, env
from app.models import Alert, Carton, Delivery, DeliveryBooking, Equipment, PurchaseOrder, Sighting, VehicleRead

CAMERA_TABS = ("live", "deliveries", "gates", "alerts", "cartons", "equipment", "receive", "find", "map", "supervisors")


# ------------------------------------------------------------------------------------------------ helpers
def _cam_source(cam: dict[str, Any]) -> dict[str, Any]:
    return {"type": "camera", "id": cam["id"], "ref": f"{dsp.camera_name(cam['id'])} (config/cameras.yaml)"}


def _links(cam_id: str, offset_s: float | None = None) -> dict[str, str]:
    out = {"stream": f"/api/cameras/{cam_id}/mjpeg", "frame": f"/api/cameras/{cam_id}/frame.jpg"}
    if offset_s is not None:
        start = max(0.0, offset_s - 4)
        out["clip"] = f"/api/cameras/{cam_id}/clip?offset_s={offset_s:g}"
        out["clip_frame"] = f"/api/cameras/{cam_id}/clip.jpg?t={start:g}"
    return out


def _camera_choices(cands: list[dict[str, Any]], verb: str) -> list[dict[str, Any]]:
    return [R.choice(dsp.camera_name(c["id"]), f"{verb} {c['aliases'][0] if c.get('aliases') else c['id']}",
                     camera_id=c["id"]) for c in cands]


def _no_camera(text: str, res: dict[str, Any], verb: str, t0: float) -> Envelope:
    from app.settings import cameras_cfg

    cands = res["candidates"] or cameras_cfg()
    which = "Which camera?" if res["candidates"] else f"No camera called '{text}'."
    return env("needs_human" if res["candidates"] else "unmatched", f"{which} Pick one.", confidence=res["score"],
               human_action="Pick a camera.", started=t0,
               data={"query": text, "choices": _camera_choices(cands, verb)})


def clip_payload(cam_id: str, offset_s: float, at: datetime | str | None, text: str, level: str = "info") -> dict[str, Any] | None:
    """Same shape as a deliveries-log clip, so the dashboard's clip player can play it."""
    from app.vision.clips import CLIPS

    info = CLIPS.info(cam_id)
    if not info:
        return None
    return {"camera_id": cam_id, "camera_name": dsp.camera_name(cam_id), "source": info["source"], "offset_s": round(offset_s, 2),
            "start_s": max(0.0, offset_s - 4), "end_s": min(info["duration_s"], offset_s + 8),
            "duration_s": info["duration_s"], "at": at if isinstance(at, str) or at is None else clock.iso(at),
            "text": text, "level": level}


def _pov(cid: str | None) -> str | None:
    return dsp.pov_camera_id() if cid == "POV" else cid


def recorded_events(camera_id: str | None = None) -> list[dict[str, Any]]:
    """Every moment with a recording: gate reads, carton sightings, alerts with a frame offset."""
    from app.alerts.service import open_alerts

    out: list[dict[str, Any]] = []
    with session() as s:
        reads = list(s.exec(select(VehicleRead).where(VehicleRead.video_offset_s.is_not(None))).all())
        sights = list(s.exec(select(Sighting).where(Sighting.video_offset_s.is_not(None))).all())
        cartons = {c.id: c for c in s.exec(select(Carton)).all()}
        books = {b.id: b for b in s.exec(select(DeliveryBooking)).all()}
        dels = {d.id: d for d in s.exec(select(Delivery)).all()}
    for r in reads:
        b = books.get(r.booking_id or "")
        who = dsp.delivery_name(dels.get(b.delivery_id)) if b and b.delivery_id in dels else "Unbooked truck"
        out.append({"camera_id": r.camera_id, "offset_s": r.video_offset_s, "at": r.seen_at, "kind": "vehicle",
                    "text": f"Truck at {dsp.place(r.gate_id)}: {who}", "words": f"truck lorry vehicle van {who} {r.gate_id}",
                    "level": "warn" if r.match_status != "matched" else "info"})
    for x in sights:
        c = cartons.get(x.carton_id)
        if not c:
            continue
        cid = _pov(x.camera_id)
        out.append({"camera_id": cid, "offset_s": x.video_offset_s, "at": x.seen_at, "kind": "carton",
                    "text": f"{dsp.item(c)} at {dsp.place(x.shelf_id) if x.shelf_id else dsp.camera_place(cid or '')}",
                    "words": f"box carton {c.item_name} {c.part_number} {c.label_code}", "level": "info"})
    for a in open_alerts(include_resolved=True):
        off = dsp._offset(a.envelope or {})
        if off is None or not a.camera_id or ":replay:" in (a.dedup_key or ""):
            continue
        m = dsp.alert_message(a)
        out.append({"camera_id": a.camera_id, "offset_s": off, "at": a.created_at, "kind": "alert",
                    "text": m["headline"].rstrip("."), "words": f"{a.type} {m['headline']} alert problem",
                    "level": {"critical": "crit", "warning": "warn"}.get(a.severity, "info")})
    if camera_id:
        out = [e for e in out if e["camera_id"] == camera_id]
    return sorted(out, key=lambda e: e["at"] or datetime.min)


def _resolve_item(item: str) -> tuple[list[Carton], list[Equipment], list[dict[str, Any]]]:
    """Cartons (one kind of item) or equipment for a phrase; choices when several kinds of item fit."""
    from app.services import equipment as eqs
    from app.services import find

    q = (item or "").strip()
    e = eqs.find(q) or eqs.find(q.replace(" ", "-"))
    if e is None:
        words = set(re.findall(r"[a-z0-9-]+", q.lower()))
        with session() as s:
            allq = list(s.exec(select(Equipment)).all())
        hits = [x for x in allq if words & set(re.findall(r"[a-z0-9-]+", f"{x.tag} {x.description}".lower())) - find.STOP]
        if len(hits) == 1:
            e = hits[0]
    if e is not None:
        return [], [e], []
    with session() as s:
        cartons = list(s.exec(select(Carton)).all())
    code = find._code(q)
    if code:
        m = [c for c in cartons if c.label_code == code]
        return m, [], []
    scored = sorted(((find.score(q, c), c) for c in cartons), key=lambda x: -x[0])
    top = scored[0][0] if scored else 0.0
    if top < 0.6:
        return [], [], []
    hits = [c for sc, c in scored if sc >= max(0.75, top - 0.05)] or [c for sc, c in scored if sc >= top - 0.05]
    groups = R.item_groups(hits)
    if len(groups) > 1:
        return [], [], [dict(g, cartons=None) for g in groups]
    return groups[0]["cartons"], [], []


def _item_choices(groups: list[dict[str, Any]], verb: str) -> list[dict[str, Any]]:
    return [R.choice(g["label"], f"{verb} {g['part_number']}", codes=g["codes"]) for g in groups]


# ------------------------------------------------------------------------------------------------ app actions
def open_camera(camera: str) -> Envelope:
    """Open one camera on the dashboard: enlarge its tile and play it."""
    t0 = time.perf_counter()
    if camera.strip().lower() in ("this", "this one", "it", "this camera") and ctx.current().get("selected_camera"):
        camera = ctx.current()["selected_camera"]
    res = R.resolve_camera(camera)
    cam = res["camera"]
    if cam is None:
        return _no_camera(camera, res, "open", t0)
    name = dsp.camera_name(cam["id"])
    return env("ok", f"Opening the {name}.", confidence=res["score"], started=t0, sources=[_cam_source(cam)],
               data={"camera_id": cam["id"], "camera_name": name,
                     "ui_action": {"type": "open_camera", "camera_id": cam["id"], "camera_name": name, "play": True},
                     "links": _links(cam["id"])})


def play_clip(camera: str | None = None, time: str | None = None, offset_s: float | None = None,  # noqa: A002
              what: str | None = None) -> Envelope:
    """Play the recording around a moment: by camera and video offset, or by site time ('2:30') and/or what was
    seen ('the truck', 'ball valves'). Uses the clip player (4 s before to 8 s after)."""
    import time as _t

    t0 = _t.perf_counter()
    cam = None
    if camera:
        res = R.resolve_camera(camera)
        cam = res["camera"]
        if cam is None and not res["all"]:
            return _no_camera(camera, res, "replay", t0)
    cam_id = cam["id"] if cam else None
    if cam_id and offset_s is not None:
        clip = clip_payload(cam_id, float(offset_s), None, f"{dsp.camera_name(cam_id)} at {float(offset_s):.1f} s")
        if not clip:
            return env("unmatched", f"No recording for the {dsp.camera_name(cam_id)}.", confidence=0.0, started=t0,
                       human_action="Pick a camera that has a recording.")
        return env("ok", f"Playing the {dsp.camera_name(cam_id)} from {clip['start_s']:.0f} s.", confidence=1.0, started=t0,
                   sources=[_cam_source(cam)], data={"clip": clip, "ui_action": {"type": "play_clip", "clip": clip},
                                                     "links": _links(cam_id, float(offset_s))})
    events = recorded_events(cam_id)
    if what:
        w = set(re.findall(r"[a-z0-9]+", what.lower())) - {"the", "a", "an", "at", "of", "clip", "video", "replay", "show"}
        trucky = w & {"truck", "lorry", "vehicle", "van", "trucks", "delivery"}
        f = [e for e in events if (trucky and e["kind"] == "vehicle") or
             (not trucky and w and all(any(x in y or y.startswith(x[:4]) for y in e["words"].lower().split()) for x in w))]
        events = f
    if not events:
        where = f" on the {dsp.camera_name(cam_id)}" if cam_id else ""
        return env("unmatched", f"No recorded event{where}{' for ' + what if what else ''}.", confidence=0.0, started=t0,
                   human_action="Say which camera or what happened.", data={"camera": camera, "what": what})
    wanted = R.parse_time(time) if time else []
    if wanted:
        best = min(((abs((e["at"] - w).total_seconds()), e) for e in events for w in wanted if e["at"]),
                   key=lambda x: x[0], default=(None, None))
        gap, ev = best
        if ev is None or gap > 20 * 60:
            near = events[-4:]
            return env("unmatched", f"Nothing was recorded near {time}. The closest recorded moments are listed.",
                       confidence=0.0, started=t0, human_action="Pick one of the recorded moments.",
                       data={"time": time, "choices": [R.choice(f"{e['text']} · {dsp.time12(e['at'])}",
                                                                f"replay {dsp.camera_place(e['camera_id'])} camera at {e['offset_s']:g} seconds",
                                                                camera_id=e["camera_id"], offset_s=e["offset_s"]) for e in near]})
        chosen = [ev]
    elif len({(e["camera_id"], e["text"]) for e in events}) > 1 and not cam_id and not what:
        near = events[-4:]
        return env("needs_human", "Which moment? Here are the latest recorded ones.", confidence=0.5, started=t0,
                   human_action="Pick a moment.", data={"choices": [R.choice(f"{e['text']} · {dsp.time12(e['at'])}",
                                                                             f"replay {dsp.camera_place(e['camera_id'])} camera at {e['offset_s']:g} seconds",
                                                                             camera_id=e["camera_id"], offset_s=e["offset_s"]) for e in near]})
    else:
        chosen = [events[-1]]
    e = chosen[0]
    clip = clip_payload(e["camera_id"], float(e["offset_s"]), e["at"], e["text"], e["level"])
    if not clip:
        return env("unmatched", f"{e['text']} has no recording to play.", confidence=0.0, started=t0,
                   human_action="Open the live camera instead.")
    from app.settings import cameras_cfg

    c = next((x for x in cameras_cfg() if x["id"] == e["camera_id"]), {"id": e["camera_id"]})
    gap_note = ""
    if wanted:
        gap_m = round(min(abs((e["at"] - w).total_seconds()) for w in wanted) / 60)
        gap_note = f" ({gap_m} min from {time})" if gap_m >= 2 else ""
    return env("ok", f"Playing {e['text']} at {dsp.time12(e['at'])}{gap_note}.", confidence=1.0 if not gap_note else 0.9,
               started=t0, sources=[_cam_source(c), {"type": "camera_frame", "id": e["camera_id"],
                                                    "timestamp": clock.iso(e["at"]), "offset_s": e["offset_s"]}],
               data={"clip": clip, "ui_action": {"type": "play_clip", "clip": clip}, "links": _links(e["camera_id"], e["offset_s"])})


def camera_control(camera: str, action: str) -> Envelope:
    """Play, pause or replay one camera tile (or 'all'). Replay reads the camera's video again from the start."""
    t0 = time.perf_counter()
    act = (action or "").lower().strip()
    if act not in ("play", "pause", "replay"):
        return env("error", f"Unknown camera action '{action}'. Use play, pause or replay.", confidence=0.0)
    res = R.resolve_camera(camera)
    if res["all"]:
        from app.settings import cameras_cfg

        cams = cameras_cfg()
        ids = [c["id"] for c in cams]
        return env("ok", f"{act.capitalize()} all {len(ids)} cameras.", confidence=1.0, started=t0,
                   sources=[{"type": "camera", "id": "all", "ref": "config/cameras.yaml"}],
                   data={"ui_action": {"type": "camera_control", "camera_ids": ids, "action": act}})
    cam = res["camera"]
    if cam is None:
        return _no_camera(camera, res, act, t0)
    name = dsp.camera_name(cam["id"])
    note = " Its events will fire again." if act == "replay" else ""
    return env("ok", f"{act.capitalize()} the {name}.{note}", confidence=res["score"], started=t0, sources=[_cam_source(cam)],
               data={"camera_id": cam["id"], "ui_action": {"type": "camera_control", "camera_ids": [cam["id"]], "action": act},
                     "links": _links(cam["id"])})


def filter_view(tab: str, filters: dict[str, Any] | None = None, level: int | None = None, type: str | None = None,  # noqa: A002
                status: str | None = None, query: str | None = None) -> Envelope:
    """Switch the dashboard to a tab and filter it, e.g. tab=alerts filters={level: 3}; tab=deliveries
    filters={status: 'Wrong floor'}; tab=map filters={level: 2}."""
    t0 = time.perf_counter()
    f = {**(filters or {})}
    for k, v in (("level", level), ("type", type), ("status", status), ("query", query)):
        if v not in (None, ""):
            f.setdefault(k, v)
    tab = (tab or "").lower().strip()
    if tab in ("overview", "home", "cameras"):
        tab = "live"
    if tab not in CAMERA_TABS:
        return env("error", f"Unknown screen '{tab}'.", confidence=0.0)
    lvl = f.get("level")
    if isinstance(lvl, str):
        lvl = ctx.current().get("level") if lvl.lower() in ("here", "my level", "mine") else (
            int(re.sub(r"\D", "", lvl)) if re.search(r"\d", lvl) else None)
    if lvl is not None:
        f["level"] = int(lvl)
        f["zone_id"] = "Z-GATE" if int(lvl) == 0 else f"Z-L{int(lvl)}"
    words = []
    data: dict[str, Any] = {}
    srcs: list[dict[str, Any]] = [{"type": "screen", "id": tab, "ref": "dashboard view"}]
    if tab == "alerts":
        from app.services import supervisors

        e = supervisors.list_open(f.get("zone_id"), f.get("type"))
        rows = e.data.get("alerts", [])
        data["count"] = len(rows)
        srcs = e.sources or srcs
        what = dsp.level(f["level"]) if "level" in f else "the whole site"
        words.append(f"Showing {len(rows)} open alert{'s' if len(rows) != 1 else ''} for {what}"
                     + (f" ({str(f['type']).replace('_', ' ')})" if f.get("type") else "") + ".")
    else:
        bits = [dsp.level(f["level"])] if "level" in f else []
        bits += [str(f[k]) for k in ("status", "type", "query") if f.get(k)]
        words.append(f"Showing {tab}" + (f": {', '.join(bits)}" if bits else "") + ".")
    data["ui_action"] = {"type": "filter_view", "tab": tab, "filters": f}
    data["filters"] = f
    return env("ok", " ".join(words), confidence=1.0, started=t0, sources=srcs, data=data)


def show_on_map(item: str) -> Envelope:
    """Show an item (or a place) on the 'Find it' map: its pin, where it should go and how sure we are."""
    t0 = time.perf_counter()
    from app.services import bim, sitemap

    return bim.tell_3d_only(sitemap.show(item, t0))


def notify_role(role: str, message: str, confirm: bool = False, actor: str | None = None) -> Envelope:
    """Send a message to a supervisor role ('the L3 supervisor', 'gate supervisor'). Two-step: the first call only
    previews it; nothing is sent until a second call with confirm=true after the person says yes."""
    from app.alerts import service as alerts

    t0 = time.perf_counter()
    rid = R.resolve_role(role)
    if rid is None:
        from app.settings import zones_cfg

        return env("unmatched", f"No role called '{role}'.", confidence=0.0, human_action="Pick a role.", started=t0,
                   data={"choices": [R.choice(dsp.role(s["id"]), f"notify {dsp.role(s['id']).lower()}: {message}")
                                     for s in zones_cfg()["supervisors"] if s["id"].startswith("SUP-L")]})
    who = actor or ctx.actor()
    msg = (message or "").strip()
    if not msg:
        return env("needs_human", "What should the message say?", confidence=0.0, human_action="Say the message.",
                   started=t0)
    info = ctx.role_info(rid)
    srcs = [{"type": "role", "id": rid, "ref": f"{dsp.role(rid)} (config/zones.yaml)"}]
    if not confirm:
        return env("needs_human", f"Send to the {dsp.role(rid)}: “{msg}”? Tap Confirm to send.", confidence=1.0,
                   started=t0, sources=srcs, human_action="Confirm sending this message.",
                   data={"needs_confirmation": True, "role_id": rid, "role": dsp.role(rid), "message": msg,
                         "confirm_call": {"tool": "notify_role", "args": {"role": rid, "message": msg, "confirm": True}}})
    a = alerts.raise_alert("amber_message", f"[message via Amber from {who}] {msg}", zone_ids=[info.get("zone")],
                           extra_roles=[rid], origin="amber", created_by=who, severity="warning",
                           dedup_key=f"amber_message:{rid}:{int(time.time() * 1000)}")
    srcs.append({"type": "alert", "id": f"ALERT-{a.id}", "ref": f"amber_message -> {', '.join(a.routed_to)}"})
    return env("ok", f"Sent to the {dsp.role(rid)}.", confidence=1.0, started=t0, sources=srcs,
               data={"alert_id": a.id, "routed_to": a.routed_to, "role_id": rid, "sent": True})


# ------------------------------------------------------------------------------------------------ move request
_SPOKEN_DIGITS = {"zero": "0", "oh": "0", "one": "1", "two": "2", "three": "3", "four": "4", "five": "5", "six": "6",
                  "seven": "7", "eight": "8", "nine": "9"}


def _spoken(text: str | None) -> str:
    """Transcript words -> compact upper-case code: 'B V 2 4 0 1' -> 'BV2401', 'level two b three' -> 'L2B3'."""
    s = (text or "").lower()
    for w, d in _SPOKEN_DIGITS.items():
        s = re.sub(rf"\b{w}\b", d, s)
    s = re.sub(r"\b(?:level|floor)\b", "l", s)
    s = re.sub(r"\b(?:the|box|carton|code|label|number|shelf|bay|rack)\b", " ", s)  # not 'a': shelves A1, A2
    return re.sub(r"[^a-z0-9]", "", s).upper()


def _move_carton(text: str | None) -> tuple[Carton | None, str]:
    code = _spoken(text)
    if code.startswith("KYC1"):
        code = code[4:]
    if not code:
        return None, ""
    with session() as s:
        return s.exec(select(Carton).where(Carton.label_code == f"KYC1:{code}")).first(), code


def _move_shelves(text: str | None) -> tuple[list[Any], str]:
    """Shelves matching the words. Exact id first; 'B3' matches any level's B3; 'L2 B' or 'A' every shelf that fits.
    More than one result means the caller must ask, never pick."""
    from app.models import Shelf

    q = _spoken(text)
    if not q:
        return [], ""
    with session() as s:
        shelves = list(s.exec(select(Shelf).order_by(Shelf.id)).all())
    key = {sh.id: re.sub(r"[^A-Z0-9]", "", sh.id.upper()) for sh in shelves}
    hits = [sh for sh in shelves if key[sh.id] == q]
    if not hits:
        leveled = re.match(r"L\d", q) is not None  # 'L2B' vs a bare 'B3' / 'A' (any level)
        part = {i: (k if leveled else re.sub(r"^L\d+", "", k)) for i, k in key.items()}
        hits = [sh for sh in shelves if part[sh.id] == q] or [sh for sh in shelves if part[sh.id].startswith(q)]
    return hits, q


MOVE = re.compile(r"^(?:please\s+|can you\s+|could you\s+)?(?:move|shift|relocate)\s+(.*?)[\s.!?]*$")


FILLER = re.compile(r"^(?:(?:um+|uh+|erm|so|ok(?:ay)?|hey|amber)[\s,]+)+")


def parse_move(text: str, loose: bool = False) -> tuple[str, str] | None:
    """'move box BV2401 to shelf L2-B3' -> ('box bv2401', 'shelf l2-b3'); None if it is not a move. Either part may
    be '' (the tool then asks for it). `loose` (spoken instructions): leading 'um/uh/okay' is ignored and any
    sentence starting with 'move' counts, so a mis-heard box or shelf is checked and rejected, never sent as-is."""
    low = FILLER.sub("", (text or "").strip().lower())
    m = MOVE.match(low)
    if not m or not loose and not (re.search(r"(?:KYC1:)?[A-Z]{2}\d{4}", low.upper()) or re.search(r"\b(box|carton|shelf)\b", low)):
        return None
    parts = re.split(r"(?:^|\s+)(?:to|onto|into)\s+", m.group(1), maxsplit=1)
    return parts[0], (parts[1] if len(parts) > 1 else "")


def _sent_alert(key: str) -> Any:
    """The alert already raised for this confirmation (repeat taps must not send twice), else None."""
    from app.models import Alert as AlertRow

    with session() as s:
        return s.exec(select(AlertRow).where(AlertRow.dedup_key == key)).first()


def request_move(carton: str = "", shelf: str = "", confirm: bool = False, request_id: str | None = None,
                 to: str | None = None, actor: str | None = None) -> Envelope:
    """Ask the target shelf's supervisor to move a box ('move box BV2401 to shelf L2-B3'). A request only: it never
    changes the box's records. Two-step: the first call previews box, shelf and supervisor; nothing is sent until a
    second call with confirm=true after the person taps Confirm."""
    import uuid

    from app.alerts import routing
    from app.alerts import service as alerts

    t0 = time.perf_counter()
    c, code = _move_carton(carton)
    hits, q = _move_shelves(shelf)
    say_box = "Say the box code, e.g. 'move box BV2401 to shelf L2-B3'."
    if not code:
        return env("needs_human", "Which box should be moved?", confidence=0.0, started=t0, human_action=say_box,
                   data={"shelf": hits[0].id if len(hits) == 1 else None})
    if c is None:
        return env("unmatched", f"Box {code} is not in Kaya's records. Nothing was sent.", confidence=0.0, started=t0,
                   human_action="Check the code on the box label.", data={"carton": code})
    box = c.label_code.split(":", 1)[1]
    if not q:
        return env("needs_human", f"Which shelf should {box} go to?", confidence=0.0, started=t0,
                   human_action="Say the shelf, e.g. 'shelf L2-B3'.", data={"carton": box})
    if not hits:
        return env("unmatched", f"There is no shelf {re.sub(r'^(?:the )?shelf ', '', shelf.strip(), flags=re.I).upper() or q}. Nothing was sent.", confidence=0.0, started=t0,
                   human_action="Say a shelf on the map, e.g. L2-B3.", data={"carton": box, "shelf_query": q})
    if len(hits) > 1:
        return env("needs_human", f"Which shelf? {'; '.join(h.id for h in hits)}.", confidence=0.0, started=t0,
                   human_action="Pick one shelf.",
                   data={"carton": box, "choices": [R.choice(f"{h.id} ({h.display_name or h.id})",
                                                             f"move box {box} to shelf {h.id}")
                                                    for h in hits]})
    sh = hits[0]
    zone = routing.zone_for_level(sh.level)
    rid = routing.primary_for_zone(zone)
    if not rid:
        return env("needs_human", f"No supervisor is set up for {dsp.level(sh.level)}. Nothing was sent.", confidence=0.0,
                   started=t0, human_action="Message the logistics lead instead.", data={"carton": box, "shelf": sh.id})
    srcs = [{"type": "carton_label", "id": c.label_code, "ref": c.item_name},
            {"type": "shelf", "id": sh.id, "ref": sh.display_name or sh.id},
            {"type": "role", "id": rid, "ref": f"{dsp.role(rid)} (supervisor for {zone}, config/zones.yaml)"}]
    view = {"carton": box, "item": dsp.item(c), "shelf": sh.id, "shelf_name": sh.display_name or sh.id,
            "role_id": rid, "role": dsp.role(rid), "zone_id": zone}
    if not confirm:
        rq = uuid.uuid4().hex[:12]  # always fresh: a preview can never reuse (or skip) another one's confirmation
        return env("needs_human", f"Ask the {dsp.role(rid)} to move box {box} ({dsp.item(c)}) to {view['shelf_name']}? "
                                  f"This is a request, not proof it moved. Tap Confirm to send.",
                   confidence=1.0, started=t0, sources=srcs, human_action="Confirm sending this move request.",
                   data={**view, "needs_confirmation": True,
                         "preview_fields": [["Box", f"{box} · {dsp.item(c)}"],
                                            ["To shelf", f"{sh.id} ({view['shelf_name']})"],
                                            ["Send to", f"{dsp.role(rid)} ({rid})"]],
                         "confirm_call": {"tool": "request_move", "args": {"carton": box, "shelf": sh.id, "to": rid,
                                                                           "request_id": rq, "confirm": True}}})
    if not request_id:
        return env("needs_human", "Preview the move request first; nothing was sent.", confidence=0.0, started=t0,
                   human_action="Ask Amber again and tap Confirm on the preview.", data=view)
    if to and to != rid:
        return env("needs_human", f"The supervisor for {view['shelf_name']} is now the {dsp.role(rid)}, not the "
                                  f"{dsp.role(to)}. Nothing was sent.", confidence=1.0, started=t0, sources=srcs,
                   human_action="Ask again to preview the new recipient.", data=view)
    key = f"move_request:{request_id}"
    from app.db import write_lock

    who = actor or ctx.actor()
    with write_lock:  # re-entrant: raise_alert takes it too; makes check-then-create one step
        dup = _sent_alert(key)
        if dup:
            return env("ok", f"Already sent to the {dsp.role(rid)} (alert #{dup.id}); not sent again.", confidence=1.0,
                       started=t0, sources=[*srcs, {"type": "alert", "id": f"ALERT-{dup.id}", "ref": "move_request"}],
                       data={**view, "alert_id": dup.id, "routed_to": dup.routed_to, "sent": False, "duplicate": True})
        body = env("needs_human", f"Move request: box {box} to {sh.id}. Requested by {dsp.role(who)} via Amber; "
                                  f"not confirmed moved.", confidence=1.0, sources=srcs,
                   human_action="Move the box (or reply why not), then resolve.",
                   data={**view, "requested_by": who, "request_id": request_id})
        a = alerts.raise_alert("move_request", f"[move request via Amber from {who}] Move {box} to {sh.id}",
                               envelope=body, dedup_key=key, zone_ids=[zone], origin="amber", created_by=who,
                               severity="warning")
    srcs.append({"type": "alert", "id": f"ALERT-{a.id}", "ref": f"move_request -> {', '.join(a.routed_to)}"})
    return env("ok", f"Move request sent to the {dsp.role(rid)}: box {box} to {view['shelf_name']}.", confidence=1.0,
               started=t0, sources=srcs, data={**view, "alert_id": a.id, "routed_to": a.routed_to, "sent": True})


MOVABLE_ALERTS = ("move_request", "wrong_shelf", "wrong_floor")


def move_done(alert_id: int, actor: str, note: str | None = None) -> Envelope:
    """A supervisor says the box was moved ('Done, box moved'): record the box on the shelf it should be on as a
    person-confirmed sighting (same as 'found it / moved it here' on the map, so the normal carton rules run) and
    resolve the alert. For a move request that is the requested shelf; for a wrong shelf or wrong floor alert it is
    the box's own destination shelf. The box's planned destination is not changed. Plain 'Resolve' never touches the
    box, so a box resolved that way stays where it was last recorded."""
    from app.alerts import service as alerts
    from app.db import write_lock
    from app.services import sitemap

    t0 = time.perf_counter()
    with write_lock:  # one tap at a time: a second tap finds it resolved and changes nothing
        a, _ = alerts.get(alert_id)
        if a is None or a.type not in MOVABLE_ALERTS:
            return env("unmatched", f"Alert #{alert_id} is not about a box in the wrong place.", confidence=0.0,
                       started=t0, human_action="Use Resolve for other alerts.")
        d = (a.envelope or {}).get("data") or {}
        if a.type == "move_request":
            box, shelf = d.get("carton"), d.get("shelf")
        else:
            with session() as s:
                c = s.get(Carton, a.carton_id) if a.carton_id else None
            box = c.label_code.split(":")[-1] if c else None
            shelf = c.dest_shelf_id if c else None
            if not box or not shelf:
                return env("needs_human", f"Alert #{alert_id}: the box has no destination shelf to record it on.",
                           confidence=0.0, started=t0, human_action="Use 'Destination was wrong' or Resolve with a note.",
                           data={"alert_id": a.id, "carton": box, "shelf": shelf, "updated": False})
        if a.status == "resolved":
            return env("ok", f"Already resolved; box {box} was not changed again.", confidence=1.0, started=t0,
                       sources=[{"type": "alert", "id": f"ALERT-{a.id}", "ref": f"resolved: {a.resolved_note or ''}"}],
                       data={"alert_id": a.id, "carton": box, "shelf": shelf, "updated": False})
        e = sitemap.found(box or "", shelf or "", actor)
        if e.status in ("unmatched", "error") or (e.status == "needs_human" and not e.data.get("carton")):
            return env(e.status, f"Couldn't record box {box} on {shelf}: {e.answer} The request is still open.",
                       confidence=0.0, started=t0, human_action="Check the box and shelf, or use Resolve with a note.",
                       data={"alert_id": a.id, "carton": box, "shelf": shelf, "updated": False})
        msg = f"Done: box {box} moved to {shelf} (confirmed by {actor})" + (f". {note.strip()}" if (note or "").strip() else "")
        now, _ = alerts.get(a.id)
        if now is not None and now.status != "resolved":  # a box back on its shelf already closed a wrong-shelf alert
            alerts.resolve(a.id, actor, msg)
    what = a.type.replace("_", " ")
    return env("ok", f"Box {box} is now recorded on {shelf}; {what} alert resolved.", confidence=1.0, started=t0,
               sources=[*e.sources, {"type": "alert", "id": f"ALERT-{a.id}", "ref": f"{a.type} resolved"}],
               data={"alert_id": a.id, "carton": box, "shelf": shelf, "updated": True, "carton_check": e.answer})


# ------------------------------------------------------------------------------------------------ spoken instructions
MAX_INSTRUCTION = 500


def _instruction_level(text: str) -> int | None:
    """The level an instruction is about: a shelf ('L2-B3'), 'level 2' / 'floor two' / 'L2', or the gates."""
    low = (text or "").lower()
    for w, d in _SPOKEN_DIGITS.items():
        low = re.sub(rf"\b{w}\b", d, low)
    m = re.search(r"\bl\s*(\d)\s*-?\s*[ab]\s*\d\b", low) or re.search(r"\b(?:level|floor)\s*(\d)\b", low) \
        or re.search(r"\bl(\d)\b", low)
    if m:
        return int(m.group(1))
    if re.search(r"\b(gate|gates|yard|laydown)\b", low):
        return 0
    return None


def _supervisor_choices(text: str) -> list[dict[str, Any]]:
    from app.alerts import routing
    from app.settings import zones_cfg

    out = []
    for z in zones_cfg()["zones"]:
        rid = routing.primary_for_zone(z)
        if rid and rid not in [c["role_id"] for c in out]:
            out.append(R.choice(f"{dsp.role(rid)} ({rid})", f"tell the {dsp.role(rid).lower()}: {text}", role_id=rid))
    return out


def flag_instruction(text: str = "", to: str | None = None, confirm: bool = False, request_id: str | None = None,
                     actor: str | None = None) -> Envelope:
    """Flag a spoken (or typed) instruction to a supervisor, e.g. from the hold-to-talk recorder. A move ('move box
    BV2401 to shelf L2-B3') becomes a move request; anything else goes as an instruction to the supervisor of the
    level it mentions (or the asker's level, or `to`). Two-step: the first call previews the words heard and the
    recipient; nothing is sent until a second call with confirm=true after the person taps Confirm."""
    import uuid

    from app.alerts import routing
    from app.alerts import service as alerts

    t0 = time.perf_counter()
    words = " ".join((text or "").split())[:MAX_INSTRUCTION]
    if not words:
        return env("needs_human", "I didn't catch anything. Nothing was sent.", confidence=0.0, started=t0,
                   human_action="Hold the button and speak again, or type the instruction.")
    mv = parse_move(words, loose=True)
    if mv and not confirm:  # a move keeps its own checks (real box, real shelf, that shelf's supervisor)
        e = request_move(carton=mv[0], shelf=mv[1])
        e.data["heard"] = words
        if e.data.get("preview_fields"):
            e.data["preview_fields"] = [["Heard", f"“{words}”"], *e.data["preview_fields"]]
        return e
    if to:
        rid = R.resolve_role(to)
        if rid is None:
            return env("unmatched", f"No supervisor called '{to}'. Nothing was sent.", confidence=0.0, started=t0,
                       human_action="Pick who should get it.", data={"heard": words, "choices": _supervisor_choices(words)})
        how = "chosen"
    else:
        lv = _instruction_level(words)
        how = "level mentioned"
        if lv is None:
            lv, how = ctx.current().get("level"), "your level"
        rid = routing.primary_for_zone(routing.zone_for_level(lv)) if lv is not None else None
        if rid is None:
            return env("needs_human", f"Who should get this: “{words}”?", confidence=0.0, started=t0,
                       human_action="Pick a supervisor, or say the level or shelf.",
                       data={"heard": words, "choices": _supervisor_choices(words)})
    now_rid = routing.on_shift_or_backup(rid)
    srcs = [{"type": "role", "id": now_rid, "ref": f"{dsp.role(now_rid)} ({how}; config/zones.yaml)"}]
    view = {"heard": words, "role_id": now_rid, "role": dsp.role(now_rid)}
    if not confirm:
        rq = uuid.uuid4().hex[:12]  # always fresh: a preview can never reuse (or skip) another one's confirmation
        return env("needs_human", f"Send to the {dsp.role(now_rid)}: “{words}”? Tap Confirm to send.", confidence=1.0,
                   started=t0, sources=srcs, human_action="Check the words, then confirm sending.",
                   data={**view, "needs_confirmation": True,
                         "preview_fields": [["Heard", f"“{words}”"], ["Send to", f"{dsp.role(now_rid)} ({now_rid})"]],
                         "confirm_call": {"tool": "flag_instruction", "args": {"text": words, "to": now_rid,
                                                                               "request_id": rq, "confirm": True}}})
    if not request_id or not to:
        return env("needs_human", "Preview the instruction first; nothing was sent.", confidence=0.0, started=t0,
                   human_action="Speak it again and tap Confirm on the preview.", data=view)
    if now_rid != rid:
        return env("needs_human", f"The {dsp.role(rid)} is off shift; it would go to the {dsp.role(now_rid)}. "
                                  f"Nothing was sent.", confidence=1.0, started=t0, sources=srcs,
                   human_action="Preview again to send it to the new recipient.", data=view)
    from app.db import write_lock

    key, who = f"instruction:{request_id}", actor or ctx.actor()
    zone = ctx.role_info(rid).get("zone")
    with write_lock:
        dup = _sent_alert(key)
        if dup:
            return env("ok", f"Already sent to the {dsp.role(rid)} (alert #{dup.id}); not sent again.", confidence=1.0,
                       started=t0, sources=srcs, data={**view, "alert_id": dup.id, "routed_to": dup.routed_to,
                                                         "sent": False, "duplicate": True})
        body = env("needs_human", f"Instruction from {dsp.role(who)}: {words}", confidence=1.0, sources=srcs,
                   human_action="Do it (or reply why not), then resolve.",
                   data={**view, "requested_by": who, "request_id": request_id})
        a = alerts.raise_alert("instruction", f"[instruction via Amber from {who}] {words}", envelope=body,
                               dedup_key=key, zone_ids=[zone], extra_roles=[rid], origin="amber", created_by=who,
                               severity="warning")
    srcs.append({"type": "alert", "id": f"ALERT-{a.id}", "ref": f"instruction -> {', '.join(a.routed_to)}"})
    return env("ok", f"Sent to the {dsp.role(rid)}.", confidence=1.0, started=t0, sources=srcs,
               data={**view, "alert_id": a.id, "routed_to": a.routed_to, "sent": True})


def record_instruction(to: str | None = None) -> Envelope:
    """Open the hold-to-talk recorder so a person can speak an instruction for a supervisor. Speech is turned into
    text on their device; they see the words and the recipient and tap Confirm before anything is sent. MCP clients
    get data.links.record, a page to open on a phone or laptop."""
    t0 = time.perf_counter()
    rid = R.resolve_role(to) if to else None
    if to and rid is None:
        return env("unmatched", f"No supervisor called '{to}'.", confidence=0.0, started=t0,
                   human_action="Pick who should get it.", data={"choices": _supervisor_choices("")})
    link = "/v" + (f"?to={rid}" if rid else "")
    who = f" for the {dsp.role(rid)}" if rid else ""
    return env("ok", f"Recorder open{who}: hold the button and speak. You'll see the words before anything is sent.",
               confidence=1.0, started=t0, sources=[{"type": "page", "id": "recorder", "ref": link}],
               data={"to": rid, "ui_action": {"type": "record_instruction", "to": rid}, "links": {"record": link}})


# ------------------------------------------------------------------------------------------------ vague questions
PLACE_WORDS = [(r"\bhoist|lift\b", "hoist"), (r"\bgate ?1|north gate\b", "GATE-1"), (r"\bgate ?2|south gate\b", "GATE-2"),
               (r"\bplant room\b", "room"), (r"\bshelf ?[a-dg]\d\b", "shelf"), (r"\b(store|aisle|racking)\b", "aisle")]


def location_sighting(c: Carton, sightings: list[Sighting] | None = None) -> Sighting | None:
    """The latest sighting that says where a box *is*: a floor camera or a phone scan. The receiving count
    (phone/glasses POV) proves it arrived, not where it is now."""
    from app.settings import cameras_cfg

    kinds = {x["id"]: x.get("kind") for x in cameras_cfg()}
    if sightings is None:
        with session() as s:
            sightings = list(s.exec(select(Sighting).where(Sighting.carton_id == c.id).order_by(Sighting.id)).all())
    good = [x for x in sightings if x.direction != "out" and x.camera_id != "POV" and kinds.get(x.camera_id) != "pov"]
    return good[-1] if good else None


def _items_at(place_key: str, text: str) -> list[Carton]:
    from app.settings import cameras_cfg

    cams = {c["id"]: c for c in cameras_cfg()}
    with session() as s:
        cartons = list(s.exec(select(Carton)).all())
    out = []
    for c in cartons:
        loc = location_sighting(c)
        if loc is None:
            continue
        cam = cams.get(loc.camera_id or "")
        if place_key == "hoist" and cam and cam.get("kind") == "hoist" and not loc.shelf_id:
            out.append(c)
        elif place_key in ("GATE-1", "GATE-2") and cam and cam.get("gate_id") == place_key:
            out.append(c)
        elif place_key == "aisle" and cam and cam.get("kind") == "aisle":
            out.append(c)
        elif place_key == "shelf":
            m = re.search(r"shelf ?([a-dg]\d)", text.lower())
            if m and (loc.shelf_id or "").lower().endswith(m.group(1)):
                out.append(c)
    return out


def _dname(did: str) -> str:
    with session() as s:
        d = s.get(Delivery, did)
    return dsp.delivery_name(d) if d else "unknown"


def _owner_line(c: Carton) -> str:
    with session() as s:
        d = s.get(Delivery, c.delivery_id)
        po = s.exec(select(PurchaseOrder).where(PurchaseOrder.po_number == c.po_number)).first()
    sup = dsp.supplier(po) if po else ""
    dest = dsp.place(c.dest_shelf_id) if c.dest_shelf_id else dsp.level(c.dest_level)
    return f"{dsp.item(c)} from {sup or dsp.delivery_name(d)}, for {dest}"


def search_everything(query: str) -> Envelope:
    """Search items, deliveries, suppliers, equipment, cameras, places and alerts at once. Use it for vague
    questions ('did the ferguson stuff come', 'that box near the hoist'). Returns choices when several fit."""
    from app.services import find

    t0 = time.perf_counter()
    q = (query or "").strip()
    ql = q.lower()
    hits: list[dict[str, Any]] = []
    srcs: list[dict[str, Any]] = []
    # 1. a place ("near the hoist", "on shelf B1"): what was last seen there
    for pat, key in PLACE_WORDS:
        if re.search(pat, ql) and re.search(r"\b(box|boxes|carton|thing|stuff|item|that|whose|what)\b", ql):
            cs = _items_at(key, ql)
            if cs:
                for c in cs:
                    loc = location_sighting(c)
                    srcs += find.carton_sources(c) + [{"type": "camera_frame", "id": loc.camera_id,
                                                       "timestamp": clock.iso(loc.seen_at), "offset_s": loc.video_offset_s}]
                loc0 = location_sighting(cs[0])
                where = dsp.camera_place(loc0.camera_id) if key != "shelf" else dsp.place(loc0.shelf_id)
                if len(cs) == 1:
                    c = cs[0]
                    return env("ok", f"Last seen at {where}: {_owner_line(c)}. Delivery: {_dname(c.delivery_id)}.",
                               confidence=1.0, started=t0, sources=srcs,
                               data={"query": q, "results": [{"kind": "item", "code": c.label_code, "owner": _owner_line(c)}]})
                return env("needs_human", f"{len(cs)} boxes were last seen at {where}: "
                           + "; ".join(_owner_line(c) for c in cs) + ". Which one?", confidence=0.7, started=t0,
                           sources=srcs, human_action="Pick the box (or read its label).",
                           data={"query": q, "results": [{"kind": "item", "code": c.label_code, "owner": _owner_line(c)} for c in cs],
                                 "choices": [R.choice(dsp.item(c), f"history of {c.label_code.split(':')[-1]}",
                                                      codes=[c.label_code.split(':')[-1]]) for c in cs]})
    words = set(re.findall(r"[a-z0-9-]+", ql)) - find.STOP - {"did", "come", "came", "stuff", "things", "arrive",
                                                                "arrived", "yet", "has", "have", "any", "about", "tell",
                                                                "status", "whose", "near", "that", "this", "get", "here",
                                                                "delivery", "deliveries", "order"}
    # 2. deliveries by supplier / carrier / name / id
    with session() as s:
        dels = list(s.exec(select(Delivery)).all())
        books = {b.delivery_id: b for b in s.exec(select(DeliveryBooking)).all()}
        pos = {p.id: p for p in s.exec(select(PurchaseOrder)).all()}
        eqs = list(s.exec(select(Equipment)).all())
    for d in dels:
        b = books.get(d.id)
        strong = set(re.findall(r"[a-z0-9-]+", " ".join([d.id, b.carrier if b else "",
                                                          *[pos[p].supplier for p in d.po_ids if p in pos]]).lower()))
        weak = set(re.findall(r"[a-z0-9-]+", d.event_name.lower())) - strong
        if words and (words & (strong | weak) or d.id.lower() in ql):
            # supplier / carrier / id is a strong match; a word of the delivery's name ("valves") is weak
            sc = (len(words & strong) + 0.7 * len(words & weak)) / len(words) + (1 if d.id.lower() in ql else 0)
            hits.append({"kind": "delivery", "id": d.id, "score": sc, "label": dsp.delivery_name(d), "booking": b})
    # 3. equipment
    for e in eqs:
        hw = set(re.findall(r"[a-z0-9-]+", f"{e.tag} {e.description} {e.expected_serial}".lower()))
        if words & hw:
            hits.append({"kind": "equipment", "id": e.id, "score": len(words & hw) / len(words), "label": dsp.item_name(e.description),
                         "eq": e})
    # 4. items
    cartons, _, groups = _resolve_item(q) if words else ([], [], [])
    for g in groups:
        hits.append({"kind": "item", "id": g["part_number"], "score": 0.8, "label": g["label"], "codes": g["codes"]})
    if cartons:
        g = R.item_groups(cartons)[0]
        hits.append({"kind": "item", "id": g["part_number"], "score": 0.85, "label": g["label"], "codes": g["codes"],
                     "cartons": cartons})
    # 5. cameras
    res = R.resolve_camera(q)
    if res["camera"] and res["score"] >= 0.9:
        hits.append({"kind": "camera", "id": res["camera"]["id"], "score": res["score"] - 0.1,
                     "label": dsp.camera_name(res["camera"]["id"])})
    if not hits:
        return env("unmatched", f"Nothing on site matches '{q}'.", confidence=0.0, started=t0, data={"query": q},
                   human_action="Try the supplier, the item name or a carton code.")
    hits.sort(key=lambda h: -h["score"])
    top = hits[0]
    rivals = [h for h in hits if h["score"] >= top["score"] - 0.05 and (h["kind"], h["id"]) != (top["kind"], top["id"])]
    results = [{k: v for k, v in h.items() if k in ("kind", "id", "label", "score", "codes")} for h in hits[:6]]
    if rivals and not (top["kind"] == "delivery" and all(r["kind"] != "delivery" for r in rivals)):
        verb = {"delivery": "has {id} arrived", "item": "where are {id}", "equipment": "check {id}", "camera": "open {id}"}
        ch = [R.choice(h["label"], verb[h["kind"]].format(id=h["eq"].tag if h["kind"] == "equipment" else h["id"]))
              for h in [top, *rivals][:4]]
        return env("needs_human", f"Several things match '{q}': " + ", ".join(c["label"] for c in ch) + ". Which one?",
                   confidence=0.6, started=t0, human_action="Pick one.", data={"query": q, "results": results, "choices": ch})
    if top["kind"] == "delivery":
        from app.services import deliveries

        st = deliveries.status(top["id"])
        b = top["booking"]
        if b and b.arrived_at:
            arr = f"Yes — {top['label']} arrived at {dsp.place(b.arrived_gate_id)} at {dsp.time12(b.arrived_at)}" + (
                " (wrong gate)" if b.status == "wrong_gate" else "") + "."
        elif b and b.status in ("not_arrived", "cannot_determine"):
            arr = f"No — {top['label']} was due {dsp.span12(b.slot_start, b.slot_end)} and has not been seen at any gate."
        elif b:
            arr = f"Not yet — {top['label']} is booked {dsp.span12(b.slot_start, b.slot_end)} at {dsp.place(b.expected_gate_id)}."
        else:
            arr = f"{top['label']} has no gate booking."
        extra = ""
        if st.data.get("expected"):
            seen, exp = len(st.data.get("seen") or []), st.data.get("expected")
            exp = len(exp) if isinstance(exp, (list, tuple)) else exp
            if seen:
                extra = f" Counted {seen} of {exp} boxes" + (f"; missing {len(st.data.get('missing') or [])}." if st.data.get("missing") else ".")
        srcs = [{"type": "booking", "id": top["id"], "ref": "Last Mile calendar (mock)"}, *st.sources]
        return env("ok", arr + extra, confidence=1.0 if b else 0.8, started=t0, sources=srcs[:10],
                   data={"query": q, "results": results, "delivery_id": top["id"], "booking_status": b.status if b else None})
    if top["kind"] == "item":
        e = find.find_material(top["codes"][0] if len(top["codes"]) == 1 else top["id"])
        e.data.update({"query": q, "results": results})
        return e
    if top["kind"] == "equipment":
        from app.amber import tools as T

        e = T.verify_equipment(top["eq"].tag)
        e.data.update({"query": q, "results": results})
        return e
    return open_camera(top["id"])


def _age_min(dt: datetime | None) -> float:
    return (clock.now() - dt).total_seconds() / 60 if dt else 0.0


def site_summary(level: int | None = None) -> Envelope:
    """What needs attention now (optionally one level, 0 = gates): unacknowledged alerts older than 10 min, trucks
    waiting at the gate, items not put away 2 h after arriving, plus a ranked 'do this first' list."""
    t0 = time.perf_counter()
    from app.alerts.service import open_alerts

    if isinstance(level, str):
        level = ctx.current().get("level") if level.lower() in ("here", "my level") else (
            int(re.sub(r"\D", "", level)) if re.search(r"\d", level) else None)
    zone = None if level is None else ("Z-GATE" if int(level) == 0 else f"Z-L{int(level)}")
    alerts = [a for a in open_alerts() if not a.digest and ":replay:" not in (a.dedup_key or "")
              and (zone is None or a.zone_id == zone)]
    unacked_old = [a for a in alerts if a.status == "open" and _age_min(a.created_at) >= 10]
    with session() as s:
        books = list(s.exec(select(DeliveryBooking)).all())
        cartons = list(s.exec(select(Carton)).all())
        dels = {d.id: d for d in s.exec(select(Delivery)).all()}
    waiting = [b for b in books if b.arrived_at and not b.received_at and not b.exited_at
               and b.status in ("arrived", "early", "wrong_gate", "unloading")] if level in (None, 0) else []
    not_away = [c for c in cartons if c.status not in ("stored", "expected") and (level is None or c.dest_level == level)]
    stale_away = [c for c in not_away if _age_min(c.received_at or c.last_seen_at) >= 120]
    pri: list[dict[str, Any]] = []
    for a in sorted(alerts, key=lambda a: ({"critical": 0, "warning": 1}.get(a.severity, 2), a.status != "open", a.created_at)):
        m = dsp.alert_message(a)
        age = round(_age_min(a.created_at))
        pri.append({"text": m["headline"], "line": m["line"], "alert_id": a.id, "severity": a.severity,
                    "age_min": age, "acked": a.status != "open", "place": dsp.place(a.zone_id) if a.zone_id else ""})
    for b in waiting:
        pri.append({"text": f"{dsp.delivery_name(dels.get(b.delivery_id)) if b.delivery_id in dels else 'A truck'} is waiting at "
                            f"{dsp.place(b.arrived_gate_id)} ({round(_age_min(b.arrived_at))} min)", "severity": "warning",
                    "age_min": round(_age_min(b.arrived_at))})
    for c in stale_away:
        pri.append({"text": f"{dsp.item(c)} not put away after {round(_age_min(c.received_at or c.last_seen_at) / 60, 1)} h",
                    "severity": "warning", "age_min": round(_age_min(c.received_at or c.last_seen_at))})
    where = "the whole site" if level is None else dsp.level(level)
    stuck = []
    if unacked_old:
        stuck.append(f"{len(unacked_old)} alert{'s' if len(unacked_old) > 1 else ''} unacknowledged for over 10 min")
    if waiting:
        stuck.append(f"{len(waiting)} truck{'s' if len(waiting) > 1 else ''} waiting to be received")
    if stale_away:
        stuck.append(f"{len(stale_away)} item{'s' if len(stale_away) > 1 else ''} not put away after 2 h")
    if stuck:
        ans = f"Stuck on {where}: " + "; ".join(stuck) + "."
    else:
        ans = f"Nothing stuck on {where}: no alert is unacknowledged over 10 min, no truck waiting, nothing left over 2 h."
    if pri:
        ans += f" Do first: {pri[0]['text'].rstrip('.')}" + (f" ({pri[0]['place']})" if pri[0].get("place") else "") + "."
        if len(alerts) > 1:
            ans += f" {len(alerts)} open alerts in all."
    srcs = [{"type": "alert", "id": f"ALERT-{a.id}", "ref": a.type} for a in alerts[:8]] + \
           [{"type": "booking", "id": b.delivery_id, "ref": f"arrived {dsp.time12(b.arrived_at)}, not received"} for b in waiting] + \
           [{"type": "carton_label", "id": c.label_code, "ref": c.status} for c in stale_away[:5]]
    srcs = srcs or [{"type": "alert_table", "id": "alerts", "ref": "queried just now"},
                    {"type": "booking_table", "id": "bookings", "ref": "Last Mile calendar (mock)"}]
    data = {"level": level, "open_alerts": len(alerts), "unacked_over_10_min": [a.id for a in unacked_old],
            "trucks_waiting": [b.delivery_id for b in waiting], "not_put_away": len(not_away),
            "not_put_away_over_2h": [c.label_code for c in stale_away], "priorities": pri[:8],
            "known_limits": "Only what cameras and records saw: items moved by hand off-camera are not known."}
    if pri and pri[0].get("alert_id"):
        data["selected_alert_id"] = pri[0]["alert_id"]
    return env("ok", ans, confidence=1.0, started=t0, sources=srcs, data=data)


WHY = {
    "wrong_floor": "A camera at a floor's hoist saw the box arrive on a level it is not ordered for.",
    "wrong_shelf": "The store camera saw the box set down on a shelf that is not its destination.",
    "wrong_room": "The room camera saw this equipment's tag in a room the equipment register does not assign it to.",
    "short_delivery": "The receiving count found fewer boxes than the delivery record lists.",
    "vehicle_wrong_gate": "The truck's plate or pass matched a booking for a different gate.",
    "vehicle_needs_confirm": "The plate read was not clear enough to match a booking on its own.",
    "unexpected_vehicle": "A plate that matches no booking was read at the gate.",
    "vehicle_not_arrived": "The booking slot ended and no matching truck was seen at any gate.",
    "slot_conflict": "The delivery needs the crane or hoist at a time it is already booked.",
    "unidentified_object": "A box without a readable label was seen on a shelf.",
    "serial_mismatch": "The nameplate serial does not match the equipment register.",
    "damaged": "Someone reported the box as damaged.",
    "supervisor_report": "A supervisor posted this by hand.",
    "amber_message": "A message sent through Amber.",
}


def explain_alert(id: str | int | None = None) -> Envelope:  # noqa: A002
    """Explain one alert in plain words: what happened, why Amber raised it, who has it and what to do.
    Without an id, explains the alert selected on screen ("this")."""
    from app.alerts import service as alerts

    t0 = time.perf_counter()
    raw = id if id not in (None, "", "this") else ctx.current().get("selected_alert_id")
    m = re.search(r"\d+", str(raw)) if raw is not None else None
    if not m:
        rows = [a for a in alerts.open_alerts() if not a.digest][:4]
        return env("needs_human", "Which alert? Pick one.", confidence=0.0, started=t0, human_action="Pick an alert.",
                   data={"choices": [R.choice(dsp.alert_message(a)["headline"], f"explain alert {a.id}", alert_id=a.id)
                                     for a in rows]})
    a, ev = alerts.get(int(m.group()))
    if not a:
        return env("unmatched", f"There is no alert #{m.group()}.", confidence=0.0, started=t0,
                   human_action="Check the alert number.")
    msg = dsp.alert_message(a)
    e = a.envelope or {}
    who = ", ".join(dsp.role(r) for r in (a.routed_to or [])) or "nobody"
    state = {"open": "not acknowledged yet", "acknowledged": f"seen by {dsp.role(a.acked_by)}",
             "resolved": f"resolved ({a.resolved_note or 'no note'})"}.get(a.status, a.status)
    todo = e.get("human_action") or ""
    ans = f"{msg['headline']} {msg['line']} Why: {WHY.get(a.type, 'raised by a site rule.')} Sent to {who}; {state}."
    if todo and a.status != "resolved":
        ans += f" To do: {todo}"
    off = dsp._offset(e)
    clip = clip_payload(a.camera_id, off, a.created_at, msg["headline"].rstrip("."),
                        {"critical": "crit", "warning": "warn"}.get(a.severity, "info")) if a.camera_id and off is not None else None
    srcs = [{"type": "alert", "id": f"ALERT-{a.id}", "ref": a.type}, *(e.get("sources") or [])][:10]
    conf = float(e.get("confidence", 1.0) or 1.0)
    return env("ok", ans, confidence=conf if conf > 0 else 1.0, started=t0, sources=srcs,
               data={"alert_id": a.id, "type": a.type, "status": a.status, "headline": msg["headline"], "line": msg["line"],
                     "routed_to": a.routed_to, "escalated_to": a.escalated_to, "why": WHY.get(a.type),
                     "trail": [{"kind": x.kind, "actor": x.actor, "at": clock.iso(x.at), "note": x.note} for x in ev][-6:],
                     **({"clip": clip} if clip else {})})


def item_history(item: str) -> Envelope:
    """Everything that happened to an item, in order: booking, gate, receiving count, hoist, shelf, alerts. With a
    clip of the latest recorded moment. Choices when the words fit several items."""
    t0 = time.perf_counter()
    from app.services import delivery_log

    cartons, equip, groups = _resolve_item(item)
    if groups:
        return env("needs_human", f"Which {item.strip()}? " + ", ".join(g["label"] for g in groups) + ".", confidence=0.6,
                   started=t0, human_action="Pick one.", data={"query": item, "choices": _item_choices(groups, "history of")})
    if not cartons and not equip:
        return env("unmatched", f"Nothing in the orders matches '{item}'.", confidence=0.0, started=t0,
                   human_action="Try the item name, part number or carton code.", data={"query": item})
    codes = {c.label_code for c in cartons} | {e.label_code for e in equip}
    rows = [r for r in delivery_log.build(date="all")["rows"]
            if codes & (set(r["details"].get("cartons") or []) | {x["label"] for x in r["details"].get("equipment") or []})]
    if not rows:
        return env("unmatched", f"No record of {item} yet.", confidence=0.0, started=t0, human_action="Check the delivery.")
    journey: list[dict[str, Any]] = []
    seen = set()
    for r in rows:
        for e in r["journey"]:
            k = (e["text"], e["at"])
            if k not in seen:
                seen.add(k)
                journey.append(e)
    rank = {"booking": 0, "vehicle": 1, "issue": 2, "sighting": 3, "alert": 4}
    journey.sort(key=lambda e: (e.get("kind") != "booking", e.get("at") or "", rank.get(e.get("kind"), 5)))
    title = rows[0]["item"]
    status = ", ".join(f"{r['status_word'].lower()} ({r['title'].split(' — ')[-1]})" if len(rows) > 1 else r["status_word"].lower()
                       for r in rows)
    steps = [f"{e['time']} {e['text']}" for e in journey if e.get("kind") != "booking"][-4:]
    ans = f"{title}: now {status}. " + ("; ".join(steps) + "." if steps else "Not seen on site yet.")
    clip = next((r["clip"] for r in rows if r.get("clip") and r["status_level"] in ("crit", "warn")), None) or \
        next((r["clip"] for r in rows if r.get("clip")), None)
    srcs = [s for r in rows for s in r["details"].get("sources", [])][:10]
    return env("ok", ans, confidence=min((r["details"].get("confidence") or 1.0) for r in rows) or 1.0, started=t0,
               sources=srcs, data={"item": title, "codes": sorted(codes), "rows": [{k: r[k] for k in ("title", "status_word", "place", "time")} for r in rows],
                                   "journey": journey, **({"clip": clip} if clip else {})})
