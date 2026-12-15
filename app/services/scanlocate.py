"""A code scanned by a phone camera (or a shared-camera stream) -> where it is, pushed live to the dashboards.

Read-only: nothing here writes to the site records (the phone's own tabs do their own, confirmed, writes)."""
from __future__ import annotations

import re
import threading
import time
from collections import deque
from typing import Any

from app.alerts import sse
from app import display as dsp
from app.db import session
from app.models import Shelf
from app.services import bim, equipment, sitemap

CODE_RE = re.compile(r"^KY[CVESR]1:[A-Z0-9-]{2,20}$")
RECENT: deque[dict[str, Any]] = deque(maxlen=20)
_lock = threading.Lock()


def _clean_actor(actor: str | None) -> str:
    return re.sub(r"[^A-Za-z0-9 _-]", "", actor or "")[:24] or "phone"


def locate(code: str) -> dict[str, Any]:
    """Resolve a decoded code: a shelf/room label is a place; a carton or equipment label is an item."""
    c = code.strip().upper()
    out: dict[str, Any] = {"code": c, "kind": "unknown", "pin_id": None, "title": None, "level": None, "place": None,
                           "place_name": None, "status": "info", "answer": f"{c} is not a known site label."}
    if c.startswith(("KYS1:", "KYR1:")):
        pid = sitemap.place_from_label(c)
        if pid:
            p = sitemap.places()[pid]
            out.update(kind="place", place=pid, place_name=sitemap.name(pid), level=p["level"], status="ok",
                       answer=f"You are at {sitemap.name(pid)} (level {p['level']}).")
            return out
        with session() as s:  # a shelf only the 3D model draws
            sh = s.get(Shelf, c.split(":")[1]) if c.startswith("KYS1:") else None
        if sh:
            out.update(kind="place", place=sh.id, place_name=dsp.place(sh.id), level=sh.level, status="ok", on_plan=False,
                       answer=f"You are at {dsp.place(sh.id)}.")
        return out
    if c.startswith("KYV1:"):
        return {**out, "kind": "pass", "level": 0, "answer": f"Gate pass {c.split(':')[1]} scanned."}
    pin_id = None
    if c.startswith("KYC1:"):
        pin_id = c.split(":")[1]
    elif c.startswith("KYE1:"):
        e = equipment.find(c)
        pin_id = e.tag if e else None
    pin = next((p for p in bim.pins() if p["id"] == pin_id), None) if pin_id else None
    if not pin:
        return out
    pl = sitemap.places()
    level = pin.get("level")
    if level is None:
        level = pin.get("should_be_level")
    if level is None and pin.get("should_be_place") in pl:
        level = pl[pin["should_be_place"]]["level"]
    where = pin.get("place_name") if pin.get("seen") else None  # seen only by a phone scan = no spot on the map
    should = pin.get("should_be") or "its destination"
    if where:
        answer = f"{pin['title']}: last seen at {where}."
    elif pin.get("seen"):
        answer = f"{pin['title']}: scanned, but its spot on site isn't known yet. It should be at {should}."
    else:
        answer = f"{pin['title']}: not seen on site yet. It should be at {should}."
    out.update(kind="equipment" if c.startswith("KYE1:") else "item", pin_id=pin_id, title=pin["title"], level=level,
               place=pin.get("place") if where else pin.get("should_be_place"), place_name=where or pin.get("should_be"),
               status=pin.get("status", "info"), answer=answer, seen=bool(where))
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
    with _lock:
        return list(RECENT)
