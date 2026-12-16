"""Photo / video upload on the phone page: read what an uploaded photo or video shows, then say whether that item is accepted at
the place it was taken.

1. `read` finds box / equipment codes (QR, printed ID, nameplate, item name) and place markers (ArUco, shelf label).
   The file is not kept; what was read stays in memory under a read id, so a result cannot claim a better reading.
2. `result` joins one item with a place. Nothing is recorded unless save=True."""
from __future__ import annotations

import base64
import os
import re
import tempfile
import threading
import time
import uuid
from collections import OrderedDict
from datetime import datetime, timedelta
from io import BytesIO
from typing import Any

import cv2
import numpy as np
from sqlmodel import select

from app import clock
from app import display as dsp
from app.db import session
from app.envelope import Envelope, env, gate
from app.models import Carton, Equipment, Room, Shelf
from app.plates import normalise, weighted_distance
from app.services import challans, equipment, whereami
from app.vision import markers, nameplate, qr, shelftext

MAX_IMAGE, MAX_VIDEO = 25 * 2**20, 200 * 2**20
VIDEO_STEP_S, VIDEO_MAX_FRAMES = 0.25, 240
CODE_RE = re.compile(r"^(?:KYC1:)?([A-Z]{2}\d{4})$")
EQUIP_RE = re.compile(r"^KYE1:[A-Z0-9]{6}$")
SHELF_RE = re.compile(r"^KYS1:(L\d+-[A-Z]\d+)$")
LETTER = str.maketrans("0158264", "OISBZGA")
DIGIT = str.maketrans("OISBZGAQD", "015826400")
# how the item was identified -> name of the factor in the JSON
BY = {"qr": "box_qr", "equipment_qr": "equipment_qr", "label_text": "label_text", "nameplate": "nameplate_text",
      "name": "item_name", "typed": "box_typed"}

_reads: OrderedDict[str, dict[str, Any]] = OrderedDict()
_lock = threading.Lock()


class BadFile(ValueError):
    """The upload cannot be used; the message is shown to the person."""


# ---- places -----------------------------------------------------------------------------------------
def places() -> list[dict[str, Any]]:
    """Every place a photo can be taken at: the shelves and the install rooms."""
    with session() as s:
        rooms = list(s.exec(select(Room).order_by(Room.level, Room.id)).all())
    out = [{**x, "kind": "shelf"} for x in whereami.shelves()]
    out += [{"id": r.id, "level": r.level, "level_name": dsp.level(r.level) if r.level else "Ground floor",
             "name": dsp.place(r.id), "marker_id": r.marker_id, "kind": "room"} for r in rooms]
    return sorted(out, key=lambda p: (p["level"], p["kind"] != "shelf", p["id"]))


# ---- reading ----------------------------------------------------------------------------------------
def _looks(img: np.ndarray):
    """The picture at a few sizes, then with stretched contrast: small, huge, dim and shaky codes."""
    side = max(img.shape[:2])
    yield img
    for target in (1280, 960, 640, 2 * side if side < 900 else 0):
        if target and abs(target - side) > 0.2 * side:
            k = target / side
            yield cv2.resize(img, None, fx=k, fy=k, interpolation=cv2.INTER_AREA if k < 1 else cv2.INTER_CUBIC)
    g = cv2.normalize(cv2.cvtColor(img, cv2.COLOR_BGR2GRAY), None, 0, 255, cv2.NORM_MINMAX)
    yield cv2.cvtColor(cv2.GaussianBlur(g, (0, 0), 1.2), cv2.COLOR_GRAY2BGR)


def _pad(img: np.ndarray) -> np.ndarray:
    """A white edge: a code saved as a picture often has no quiet zone left."""
    b = max(20, max(img.shape[:2]) // 12)
    return cv2.copyMakeBorder(img, b, b, b, b, cv2.BORDER_CONSTANT, value=(255, 255, 255))


def _codes(img: np.ndarray, thorough: bool) -> tuple[list[str], list[int]]:
    texts: list[str] = []
    ids: list[int] = []
    for v in ([*_looks(img), _pad(img)] if thorough else [img]):
        texts = texts or [r.text for r in qr.decode(v, None)]
        if thorough and not texts:  # OpenCV's own reader copes with some tilted codes the first one misses
            ok, got, _, _ = cv2.QRCodeDetectorAruco().detectAndDecodeMulti(v)
            texts = [t.strip() for t in got if t] if ok else []
        ids = ids or [m.id for m in sorted(markers.detect(v), key=lambda m: -m.side)]
        if texts and ids:
            break
    return list(dict.fromkeys(texts)), list(dict.fromkeys(ids))


def _thumb(img: np.ndarray) -> str:
    k = min(1.0, 720 / max(img.shape[:2]))
    ok, buf = cv2.imencode(".jpg", cv2.resize(img, None, fx=k, fy=k, interpolation=cv2.INTER_AREA), [cv2.IMWRITE_JPEG_QUALITY, 80])
    return "data:image/jpeg;base64," + base64.b64encode(buf.tobytes()).decode() if ok else ""


def _carton(code: str) -> Carton | None:
    with session() as s:
        return s.exec(select(Carton).where(Carton.label_code == f"KYC1:{code}")).first()


def _box_item(c: Carton, by: str, conf: float, text: str, offset: float | None) -> dict[str, Any]:
    code = c.label_code.split(":")[1]
    return {"id": code, "kind": "box", "title": c.item_name[0].upper() + c.item_name[1:], "read_from": by,
            "read_confidence": round(conf, 3), "read_text": text, "offset_s": offset}


def _equip_item(e: Equipment, by: str, conf: float, text: str, offset: float | None, serial: str | None = None) -> dict[str, Any]:
    return {"id": e.tag, "kind": "equipment", "title": e.description, "read_from": by, "read_confidence": round(conf, 3),
            "read_text": text, "offset_s": offset, "serial": serial}


def _from_qr(text: str, offset: float | None) -> dict[str, Any] | None:
    t = text.strip().upper()
    m = CODE_RE.match(t)
    if m or qr.CARTON_RE.match(t):
        code = m[1] if m else t[5:]
        c = _carton(code)
        return _box_item(c, "qr", 1.0, text, offset) if c else {
            "id": code, "kind": "unknown", "title": "Unknown box", "read_from": "qr", "read_confidence": 1.0,
            "read_text": text, "offset_s": offset}
    if EQUIP_RE.match(t):
        e = equipment.find(t)
        return _equip_item(e, "equipment_qr", 1.0, text, offset) if e else {
            "id": t[5:], "kind": "unknown", "title": "Unknown equipment", "read_from": "equipment_qr",
            "read_confidence": 1.0, "read_text": text, "offset_s": offset}
    return None


def _words(text: str) -> str:
    """Letters and digits only, plurals dropped: 'Safety Vests' and 'SAFETY VEST' are the same name."""
    return "".join(re.sub(r"s$", "", w) if len(w) > 3 else w for w in re.findall(r"[a-z0-9]+", text.lower()))


def _from_text(lines: list[tuple[str, float]], offset: float | None) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """(items, candidates). Items: a printed box ID or an equipment nameplate. Candidates: boxes that share a printed name."""
    with session() as s:
        cartons = list(s.exec(select(Carton)).all())
        units = list(s.exec(select(Equipment)).all())
    by_code = {c.label_code.split(":")[1]: c for c in cartons}
    page = _words(" ".join(t for t, _ in lines))
    items: dict[str, dict[str, Any]] = {}

    # equipment first: "SERIAL: CH2-SN-77801" must not be mistaken for anything else
    serial = model = None
    for i, (t, p) in enumerate(lines):
        for key in ("serial", "model"):
            m = re.search({"serial": r"(?:SERIAL|S/N|\bSN\b)\s*(?:NO\.?|NUMBER)?\s*[:#.]?\s*([A-Z0-9][A-Z0-9\-/.]{3,})?\s*$",
                           "model": r"MODEL\s*(?:NO\.?|NUMBER)?\s*[:#.]?\s*([A-Z0-9][A-Z0-9\-/.]{2,})?\s*$"}[key], t, re.I)
            if m:
                nxt = lines[i + 1] if i + 1 < len(lines) else ("", 0.0)
                val = (m[1].upper(), p) if m[1] else (nxt[0].upper(), min(p, nxt[1])) if nxt[0] else None
                if key == "serial":
                    serial = serial or val
                else:
                    model = model or val
    for e in units:
        sd = weighted_distance(serial[0], e.expected_serial) if serial else 99.0
        md = weighted_distance(model[0], e.expected_model) if model else 99.0
        tag = next((p for t, p in lines if normalise(t) in (normalise(e.tag), normalise(e.description))), None)
        bare = next((p for t, p in lines if normalise(t) == normalise(e.expected_serial)), None)
        if sd < 1 or bare is not None:
            items[e.tag] = _equip_item(e, "nameplate", (serial[1] if sd < 1 else bare) * (1 - 0.25 * min(sd, 1 if sd < 1 else 0)),
                                       serial[0] if sd < 1 else e.expected_serial, offset, serial[0] if sd < 1 else e.expected_serial)
        elif md < 1 or tag is not None:  # the right machine by model or name; its serial is checked in the result
            items[e.tag] = _equip_item(e, "nameplate", model[1] if md < 1 else tag, model[0] if md < 1 else e.tag, offset,
                                       serial[0] if serial else None)
    if items:
        return list(items.values()), []

    for t, p in lines:
        for w in re.findall(r"[A-Z0-9]{6}", re.sub(r"[^A-Z0-9 ]", " ", t.upper().replace("KYC1", " "))):
            for code in dict.fromkeys((w, w[:2].translate(LETTER) + w[2:].translate(DIGIT))):
                c = by_code.get(code)
                if c:
                    agrees = _words(c.item_name) in page  # the printed name backs up the printed ID
                    conf = (1 - (1 - p) / 2 if agrees else 0.9 * p) * (1.0 if code == w else 0.9)
                    items.setdefault(code, _box_item(c, "label_text", conf, t, offset))
                    break
            else:
                if re.fullmatch(r"[A-Z]{2}\d{4}", w):
                    items.setdefault(w, {"id": w, "kind": "unknown", "title": "Unknown box", "read_from": "label_text",
                                         "read_confidence": round(0.9 * p, 3), "read_text": t, "offset_s": offset})
    if items:
        return list(items.values()), []

    # name only: the longest item name printed on the label; several boxes can share it
    names = sorted({c.item_name for c in cartons if len(_words(c.item_name)) > 5 and _words(c.item_name) in page}, key=lambda n: -len(_words(n)))
    if not names:
        return [], []
    p = max((q for t, q in lines if set(re.findall(r"[a-z]{4,}", t.lower())) & set(re.findall(r"[a-z]{4,}", names[0].lower()))), default=0.6)
    same = [c for c in cartons if c.item_name == names[0]]
    return [], [{**_box_item(c, "name", 0.9 * p, names[0], offset), "place": dsp.place(c.dest_shelf_id or c.dest_level),
                 "order": c.po_number} for c in same]


def _exif_time(data: bytes) -> datetime | None:
    try:
        from PIL import Image

        x = Image.open(BytesIO(data)).getexif()
        raw = x.get_ifd(0x8769).get(36867) or x.get(306)
        t = datetime.strptime(str(raw)[:19], "%Y:%m:%d %H:%M:%S") if raw else None
        return t if t and t <= clock.now() else None
    except Exception:  # noqa: BLE001  (no date in the file is normal)
        return None


def _video_frames(data: bytes, suffix: str):
    """(seconds, frame) about every quarter second. The file only exists while it is being read."""
    fd, path = tempfile.mkstemp(suffix=suffix)
    cap = None
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
        cap = cv2.VideoCapture(path)
        fps = cap.get(cv2.CAP_PROP_FPS) or 25.0
        fps = fps if 1 <= fps <= 240 else 25.0
        total = cap.get(cv2.CAP_PROP_FRAME_COUNT) or 0
        step = max(1, round(VIDEO_STEP_S * fps), int(total // VIDEO_MAX_FRAMES) if total > 0 else 1)
        i = n = 0
        while n < VIDEO_MAX_FRAMES and cap.grab():
            if i % step == 0:
                ok, f = cap.retrieve()
                if ok:
                    n += 1
                    yield i / fps, f
            i += 1
    finally:
        if cap is not None:
            cap.release()
        os.unlink(path)


def read(data: bytes, filename: str, content_type: str = "") -> dict[str, Any]:
    t0 = time.perf_counter()
    name = os.path.basename(filename or "file")[:80]
    ext = os.path.splitext(name)[1].lower()
    if not data:
        raise BadFile("The file is empty.")
    video = content_type.startswith("video/") or ext in (".mp4", ".mov", ".webm", ".avi", ".mkv", ".m4v")
    if len(data) > (MAX_VIDEO if video else MAX_IMAGE):
        raise BadFile(f"The file is too big. The limit is {(MAX_VIDEO if video else MAX_IMAGE) // 2**20} MB.")
    items: dict[str, dict[str, Any]] = {}
    seen_markers: dict[int, int] = {}
    labels: list[str] = []
    foreign: list[str] = []
    sharp: list[tuple[float, float, np.ndarray]] = []

    def take(img: np.ndarray, at: float | None, thorough: bool) -> None:
        texts, ids = _codes(img, thorough)
        for t in texts:
            m = SHELF_RE.match(t.strip().upper())
            if m:
                labels.append(m[1])
                continue
            it = _from_qr(t, at)
            if it is None:
                foreign.append(t[:80])
            elif it["id"] not in items:
                items[it["id"]] = {**it, "picture": _thumb(img)}
        for i in ids:
            seen_markers[i] = seen_markers.get(i, 0) + 1

    n = 0
    if video:
        for at, f in _video_frames(data, ext if re.fullmatch(r"\.[a-z0-9]{2,4}", ext) else ".mp4"):
            n += 1
            at = round(at, 2)
            take(f, at, False)
            s = cv2.Laplacian(cv2.resize(cv2.cvtColor(f, cv2.COLOR_BGR2GRAY), (640, 360)), cv2.CV_64F).var()
            sharp = sorted([*sharp, (s, at, f)], key=lambda x: -x[0])[:3]
        if not n:
            raise BadFile("This video could not be opened. Save it as MP4 and try again.")
        for _, at, f in sharp:  # a closer look at the three sharpest frames
            if not items or not (seen_markers or labels):
                take(f, at, True)
    else:
        img = cv2.imdecode(np.frombuffer(data, np.uint8), cv2.IMREAD_COLOR)
        if img is None:
            raise BadFile("This picture could not be opened. Use a JPG or PNG" + (" (iPhone HEIC photos need converting first)." if ext in (".heic", ".heif") else "."))
        k = 2560 / max(img.shape[:2])
        img = cv2.resize(img, None, fx=k, fy=k, interpolation=cv2.INTER_AREA) if k < 1 else img
        take(img, None, True)
        sharp = [(0.0, None, img)]

    # text only when no code was readable: slower and less sure
    candidates: list[dict[str, Any]] = []
    reader, lines = None, []
    if not items and not (len(seen_markers) and not video and _only_marker(sharp[0][2])):
        for _, at, f in sharp:
            lines, reader = nameplate.read_text(f)
            found, candidates = _from_text(lines, at)
            if found or candidates:
                pic = _thumb(f)
                items = {x["id"]: {**x, "picture": pic} for x in found}
                break

    # a photo of the shelf's printed name. Never when a box is in it: its label prints where the box is GOING.
    named: list[str] = []
    if reader and not items and not candidates and not seen_markers and not labels:
        named = _shelf_names(lines)
        if not named and not video:  # a sign that fills the picture reads better with space around it
            b = max(sharp[0][2].shape[:2]) // 2
            wide, _ = nameplate.read_text(cv2.copyMakeBorder(sharp[0][2], b, b, b, b, cv2.BORDER_REPLICATE))
            if not any(_from_text(wide, None)):
                named = _shelf_names(wide)
    known = {p["marker_id"]: p for p in places()}
    ids = {p["id"]: p for p in places()}
    found_places = [{**known[i], "by": "aruco"} for i, c in sorted(seen_markers.items(), key=lambda x: -x[1])
                    if i in known and (not video or c >= 2)]  # one odd video frame never counts as a place
    found_places += [{**ids[x], "by": "shelf_qr"} for x in dict.fromkeys(labels) if x in ids and all(p["id"] != x for p in found_places)]
    found_places += [{**ids[x], "by": "shelf_text"} for x in named]
    taken = None if video else _exif_time(data)
    rid = uuid.uuid4().hex[:12]
    out = {"read_id": rid, "file_name": name, "kind": "video" if video else "photo", "frames": n or 1,
           "items": list(items.values()), "candidates": candidates, "places": found_places,
           "unknown_markers": sorted(i for i in seen_markers if i not in known), "other_codes": list(dict.fromkeys(foreign))[:5],
           "text_lines": [t for t, _ in lines][:20], "text_reader": reader,
           "taken_at": clock.iso(taken or clock.now()), "taken_at_from": "file" if taken else "now",
           "latency_ms": round((time.perf_counter() - t0) * 1000, 1)}
    with _lock:
        _reads[rid] = {k: v for k, v in out.items() if k != "items"} | {
            "items": [{k: v for k, v in x.items() if k != "picture"} for x in out["items"]]}
        while len(_reads) > 100:
            _reads.popitem(last=False)
    return out


def unit_in(img: np.ndarray | None) -> tuple[Equipment | None, str]:
    """The equipment a photo shows, by its QR label or its printed name / serial / model, and which one it was."""
    if img is None:
        return None, ""
    for t in _codes(img, True)[0]:
        e = equipment.find(t.strip().upper()) if EQUIP_RE.match(t.strip().upper()) else None
        if e:
            return e, "QR code"
    items, _ = _from_text(nameplate.read_text(img)[0], None)
    x = next((x for x in items if x["kind"] == "equipment"), None)
    return (equipment.find(x["id"]), "Equipment name") if x else (None, "")


def _shelf_names(lines: list[tuple[str, float]]) -> list[str]:
    known = {p["id"] for p in places() if p["kind"] == "shelf"}
    good = [t for t, c in lines if c >= shelftext.MIN_CONF]
    out = list(dict.fromkeys(x for t in good if (x := shelftext.parse(t, known))))
    if not out and len(lines) <= 6 and len(good) == len(lines):  # one sign read in pieces: "L2", "B3"
        whole = shelftext.parse(" ".join(good), known)
        out = [whole] if whole else []
    return out


def _only_marker(img: np.ndarray) -> bool:
    """The picture is the marker itself (the place upload): no point in looking for text."""
    ms = markers.detect(img) or markers.detect(_pad(img))
    return bool(ms) and max(m.side for m in ms) > 0.45 * min(img.shape[:2])


# ---- result -----------------------------------------------------------------------------------------
def _get(rid: str | None) -> dict[str, Any] | None:
    with _lock:
        return _reads.get(rid or "")


def _place(rd: dict[str, Any], place: str | None, marker_id: int | None, label: bool,
           text: bool) -> tuple[dict[str, Any] | None, str | None]:
    """(place, how): seen in the upload, read by the phone (marker number or shelf label), or picked by hand."""
    if not place:
        return None, None
    hit = next((p for p in rd["places"] if p["id"] == place), None)
    if hit:
        return hit, hit["by"]
    p = next((p for p in places() if p["id"] == place), None)
    return p, "aruco" if p and marker_id is not None and p["marker_id"] == marker_id else "shelf_qr" if p and label else "shelf_text" if p and text else "manual"


def result(read_id: str, item_id: str, place: str | None = None, save: bool = False, taken_at: str | None = None,
           place_confirmed: bool = False, marker_id: int | None = None, label: bool = False, text: bool = False,
           actor: str = "RCV-01") -> Envelope:
    t0 = time.perf_counter()
    rd = _get(read_id) or {"items": [], "candidates": [], "places": [], "file_name": None, "text_reader": None}
    item_id = item_id.strip().upper().removeprefix("KYC1:")
    it = next((x for x in [*rd["items"], *rd["candidates"]] if x["id"] == item_id), None)
    if it is None:  # typed by the person
        c, e = _carton(item_id), equipment.find(item_id)
        it = (_box_item(c, "typed", whereami.BOX["box_typed"], item_id, None) if c else
              _equip_item(e, "typed", whereami.BOX["box_typed"], item_id, None) if e else
              {"id": item_id, "kind": "unknown", "title": "Unknown box", "read_from": "typed", "read_confidence": 0.98,
               "read_text": item_id, "offset_s": None})
    at, by = _place(rd, place, marker_id, label, text)
    when = None
    if taken_at:
        try:
            when = datetime.fromisoformat(taken_at)
        except ValueError:
            when = None
        if when is not None and when.tzinfo:
            when = when.astimezone(clock.TZ).replace(tzinfo=None)
        if when is not None and when > clock.now() + timedelta(minutes=2):
            return _finish(env("needs_human", "The time the photo was taken is in the future.", confidence=0.0, started=t0,
                               human_action="Correct the date and time."), it, rd, at, by, when, "bad_time")
    seen = next((p for p in rd["places"]), None)
    if at and seen and all(p["id"] != at["id"] for p in rd["places"]) and not place_confirmed:
        return _finish(env("needs_human", f"The place is set to {at['name']}, but the marker in the photo is {seen['name']}.", confidence=0.5,
                           started=t0, human_action="Choose which place is right.", data={"marker_place": seen["id"], "chosen_place": at["id"]},
                           sources=[{"type": "shelf_marker", "id": str(seen["marker_id"]), "ref": f"seen in {rd['file_name']}"}]),
                       it, rd, at, by, when, "place_conflict")
    if it["kind"] == "equipment":
        e = _equipment(it, at, by, save, when, actor, t0)
    elif at and at["kind"] == "room" and it["kind"] == "box":
        e = _box_in_room(it, at, by, t0)
    else:
        marker = at["marker_id"] if at and by == "aruco" else None
        e = whereami.check(it["id"], shelf=at["id"] if at and by in ("manual", "shelf_text") else None, marker_id=marker,
                           label=at["id"] if at and by == "shelf_qr" else None, actor=actor, save=False,
                           box=(BY[it["read_from"]], it["read_confidence"]), taken_at=when, text=by == "shelf_text")
        if save and e.data.get("result") in ("correct", "wrong_shelf", "wrong_floor") and e.confidence >= 0.6:
            e = whereami.check(it["id"], shelf=at["id"] if by in ("manual", "shelf_text") else None, marker_id=marker,
                               label=at["id"] if by == "shelf_qr" else None, actor=actor, save=True,
                               box=(BY[it["read_from"]], it["read_confidence"]), taken_at=when, text=by == "shelf_text")
    return _finish(e, it, rd, at, by, when, e.data.get("result"))


def _finish(e: Envelope, it: dict[str, Any], rd: dict[str, Any], at: dict[str, Any] | None, by: str | None,
            when: datetime | None, reason: str | None) -> Envelope:
    """Put the decision, what was read and the challans on top of the standard response."""
    if reason == "correct":
        decision = "accepted"
    elif reason in ("wrong_shelf", "wrong_floor", "wrong_room", "wrong_place", "serial_mismatch", "unknown_box"):
        decision = "not_accepted"
    else:
        decision = "needs_checking"
    read_conf = it["read_confidence"]
    if decision != "needs_checking" and (e.confidence < 0.6 if reason != "unknown_box" else read_conf < 0.6):
        decision, reason = "needs_checking", "unclear_reading"
        e.answer = "The reading is not clear enough to decide. " + e.answer
        e.human_action = f"Check that the label says {it['id']}, or upload a closer, sharper photo."
        e.status, e.needs_human = "needs_human", True
    w = challans.written(it["id"]) if it["kind"] == "box" else None
    rest = {k: v for k, v in e.data.items() if k not in ("result", "found_by", "code", "you_are_at", "you_are_at_name")}
    e.data = {"decision": decision, "reason": reason, "code": it["id"], "item": it["title"], "kind": it["kind"],
              "read_from": it["read_from"], "read_text": it["read_text"], "read_confidence": read_conf,
              "file_name": rd.get("file_name"), "seen_at_s": it.get("offset_s"), "taken_at": clock.iso(when),
              "you_are_at": at["id"] if at else None, "you_are_at_name": at["name"] if at else None, "place_from": by, **rest,
              "challans": {"main": {"no": w["main"]["challan_no"], "line": w["box"]["serial"], "of": w["main"]["boxes"],
                                    "image": f"/challans/{w['main']['image']}"},
                           "box": {"no": w["box"]["challan_no"], "place": w["box"]["place_at"],
                                   "image": f"/challans/boxes/{it['id']}.jpg"}} if w else None}
    e.data.setdefault("saved", False)
    if rd.get("text_reader") and it["read_from"] in ("label_text", "nameplate", "name"):
        e.model_info.models = [*e.model_info.models, rd["text_reader"]]
    elif it["read_from"] in ("qr", "equipment_qr"):
        e.model_info.models = [*e.model_info.models, qr.BACKEND]
    return e


def _photo_source(by: str, at: dict[str, Any]) -> dict[str, Any]:
    return {"type": {"aruco": "room_marker" if at["kind"] == "room" else "shelf_marker", "shelf_qr": "shelf_label", "shelf_text": "shelf_text"}.get(by, "person"),
            "id": str(at["marker_id"]) if by == "aruco" else at["id"], "ref": f"{whereami.HOW[by]}: {at['id']}",
            "timestamp": clock.iso(clock.now())}


def _box_in_room(it: dict[str, Any], at: dict[str, Any], by: str, t0: float) -> Envelope:
    base = whereami.check(it["id"], box=(BY[it["read_from"]], it["read_confidence"]))
    goes = dsp.place(base.data["dest_shelf"]) if base.data["dest_shelf"] else dsp.level(base.data["dest_level"])
    conf = round(whereami.PLACE[by] * it["read_confidence"], 3)
    keep = {k: v for k, v in base.data.items() if k not in ("last_seen_at",)}
    return env("needs_human", f"{it['title']} {it['id']} is in {at['name']}. It belongs on {goes}.", confidence=conf, started=t0,
               factors={BY[it["read_from"]]: it["read_confidence"], f"place_{by}": whereami.PLACE[by]},
               human_action=f"Take it to {goes}.", sources=[*base.sources, _photo_source(by, at)],
               models=["rules"] + (["aruco"] if by == "aruco" else []), data={**keep, "result": "wrong_place"})


def _equipment(it: dict[str, Any], at: dict[str, Any] | None, by: str | None, save: bool, when: datetime | None,
               actor: str, t0: float) -> Envelope:
    e = equipment.find(it["id"])
    src = equipment.sources(e)
    goes, read_as = dsp.place(e.install_room_id), BY[it["read_from"]]
    data: dict[str, Any] = {"equipment": e.id, "dest_room": e.install_room_id, "expected_serial": e.expected_serial,
                            "read_serial": it.get("serial"), "expected_model": e.expected_model}
    factors: dict[str, Any] = {read_as: it["read_confidence"]}
    models = ["rules"] + (["aruco"] if by == "aruco" else [])
    if it.get("serial") and weighted_distance(it["serial"], e.expected_serial) >= 1:
        return env("needs_human", f"This looks like {e.description}, but the nameplate serial {it['serial']} does not match the "
                   f"equipment register ({e.expected_serial}).", confidence=it["read_confidence"], factors=factors, sources=src,
                   human_action="Hold it and check the serial by eye.", data={**data, "result": "serial_mismatch"}, started=t0, models=models)
    if at is None:
        return env("needs_human", f"{e.description} belongs in {goes}.", confidence=min(0.59, it["read_confidence"]), factors=factors,
                   sources=src, human_action="Say where the photo was taken.", data={**data, "result": "place_needed"}, started=t0, models=models)
    right = at["id"] == e.install_room_id
    conf = round(whereami.PLACE[by] * it["read_confidence"], 3)
    factors[f"place_{by}"] = whereami.PLACE[by]
    src = [*src, _photo_source(by, at)]
    data["result"] = "correct" if right else "wrong_room" if at["kind"] == "room" else "wrong_place"
    saved = False
    if save and at["kind"] == "room" and conf >= 0.6:
        equipment.room_check(e.tag, at["id"], source={"type": "photo", "id": actor, "timestamp": clock.iso(when or clock.now())}, actor=actor)
        saved = True
        data.update(saved=True, saved_by=actor, saved_at=clock.iso(clock.now()), alert=None if right else "wrong_room")
    ans = f"{e.description} is in {at['name']}. " if at["kind"] == "room" else f"{e.description} is at {at['name']}. "
    ans += "That is the right room." if right else f"It belongs in {goes}."
    ans += " Location saved." if saved else ""
    status = gate(conf) if right else "needs_human"
    status = "needs_human" if status == "unmatched" else status
    return env(status, ans, confidence=conf, factors=factors, sources=src, started=t0, models=models, data=data,
               human_action=None if status == "ok" else "Check the name on the room, then press Save location." if right and not saved else
               "Check the name on the room." if right else f"Take it to {goes}.")
