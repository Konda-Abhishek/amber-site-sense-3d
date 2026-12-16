"""Rack / shelf number OCR: read the printed rack sign (for example `L2-B2`) in a photo.

Only numbers that match a real shelf in the database are returned as `known`; anything rack-shaped that does not is
returned with known=False so the caller can say "unreadable / unknown rack" instead of guessing. Reuses the RapidOCR
engine the plate reader already loads (offline, no API key)."""
from __future__ import annotations

import logging
import re
from dataclasses import dataclass

import cv2
import numpy as np
from sqlmodel import select

from app.db import session
from app.models import Shelf
from app.vision import anpr

log = logging.getLogger("rack")
RACK_RE = re.compile(r"L\s*([0-4])\s*[-–—_.]?\s*([A-Z])\s*(\d{1,2})")
MIN_CONF = 0.5


@dataclass
class RackRead:
    code: str
    conf: float
    bbox: tuple[int, int, int, int]
    known: bool


def parse(text: str) -> str | None:
    """'rack l2 - b2' -> 'L2-B2' (None when it is not rack-shaped)."""
    m = RACK_RE.search(text.upper().replace("RACK", " "))
    return f"L{m.group(1)}-{m.group(2)}{m.group(3)}" if m else None


def read(frame: np.ndarray) -> list[RackRead]:
    with anpr._lock:  # noqa: SLF001  (one OCR engine, shared with the plate reader)
        anpr._load()  # noqa: SLF001
        engine = anpr._rapid  # noqa: SLF001
        if engine is None or frame is None or frame.size == 0:
            return []
        try:
            res, _ = engine(frame, use_det=True, use_cls=False, use_rec=True)
        except Exception:  # noqa: BLE001
            log.exception("rack OCR failed")
            return []
    with session() as s:
        known = {x.code for x in s.exec(select(Shelf)).all()}
    out: dict[str, RackRead] = {}
    for box, text, conf in res or []:
        code, conf = parse(str(text)), float(conf)
        if not code or conf < MIN_CONF:
            continue
        xs, ys = [p[0] for p in box], [p[1] for p in box]
        r = RackRead(code, round(conf, 3), (int(min(xs)), int(min(ys)), int(max(xs)), int(max(ys))), code in known)
        if code not in out or r.conf > out[code].conf:
            out[code] = r
    return sorted(out.values(), key=lambda r: -r.conf)
