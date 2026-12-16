"""Shelf names printed as text ("L2-B3", "Level 2 Shelf B3"): the backup when no ArUco marker is in view.

The trap: a carton label also prints a shelf, the one the box is GOING to. So only text below the box counts, never
text on any label or box, and the box's QR must be readable in the same frame so we know where its label is.
Runs on this machine only (RapidOCR); frames are never sent to a cloud reader."""
from __future__ import annotations

import re

import cv2
import numpy as np

from app.vision import nameplate

MIN_CONF = 0.6           # 1,740 test readings: no wrong name at any cut-off; below this the text is too poor to trust
Box = tuple[float, float, float, float]

_LEVEL = r"(?:L|LEVEL|LVL|FLOOR)\s*[-.]?\s*([0-4O])"
_BAY = r"([A-G8])\s*[-.]?\s*([0-9ILOSZ]{1,2})"
FULL = re.compile(rf"(?<![A-Z0-9]){_LEVEL}\s*[-–—_.,/:]?\s*(?:SHELF|BAY|RACK)?\s*[-:]?\s*{_BAY}(?![A-Z0-9])")
GROUND = re.compile(rf"GROUND\s*FLOOR\s*[-,:]?\s*(?:SHELF|BAY|RACK)?\s*[-:]?\s*{_BAY}(?![A-Z0-9])")
SHORT = re.compile(rf"^(?:SHELF|BAY|RACK)?\s*[-:]?\s*{_BAY}$")  # "B3" / "Shelf B3": the level comes from the camera
_DIGIT = str.maketrans("ILOSZ", "11052")


def parse(text: str, known: set[str], level: int | None = None) -> str | None:
    """The shelf id a line of text names, only if that shelf exists on this site."""
    t = " ".join(text.upper().split())
    if "KYC" in t:
        return None
    m = FULL.search(t)
    if m:
        lv, bay, n = m.groups()
    elif m := GROUND.search(t):
        lv, (bay, n) = "0", m.groups()
    elif level is not None and (m := SHORT.match(t)):
        lv, (bay, n) = str(level), m.groups()
    else:
        return None
    sid = f"L{lv.replace('O', '0')}-{bay.replace('8', 'B')}{n.translate(_DIGIT)}"
    return sid if sid in known else None


def join(lines: list[tuple[list, str, float]]) -> list[tuple[np.ndarray, str, float]]:
    """The lines, plus neighbours on the same row put together: big signs are often read as "L2" and "B3"."""
    out = [(np.asarray(p, np.float32), t, c) for p, t, c in lines]
    for a, ta, ca in list(out):
        for b, tb, cb in list(out[:len(lines)]):
            h = min(np.ptp(a[:, 1]), np.ptp(b[:, 1]))
            gap = b[:, 0].min() - a[:, 0].max()
            if a is not b and abs(a[:, 1].mean() - b[:, 1].mean()) < 0.5 * h and -0.3 * h < gap < 1.2 * h:
                out.append((np.concatenate([a, b]), f"{ta} {tb}", min(ca, cb)))
    return out


def label_zone(q: Box) -> Box:
    """Where the carton label around a QR code reaches (text right of the code and a margin), generously."""
    x1, y1, x2, y2 = q
    w, h = x2 - x1, y2 - y1
    return x1 - 0.3 * w, y1 - 0.3 * h, x2 + 1.1 * w, y2 + 0.6 * h


def _inside(x: float, y: float, b: Box) -> bool:
    return b[0] <= x <= b[2] and b[1] <= y <= b[3]


def below(frame: np.ndarray, box: Box, blocked: list[Box], known: set[str], level: int | None = None,
          spare: float = 0.0) -> str | None:
    """The shelf named right below `box`. None when nothing is readable or two names are equally near."""
    H, W = frame.shape[:2]
    x1, y1, x2, y2 = box
    bw, bh = x2 - x1, y2 - y1
    out = 0.3 + 2 * spare  # `spare`: how far (in box widths) the real box may reach past `box` on each side
    cx1, cx2 = int(max(0, x1 - out * bw)), int(min(W, x2 + out * bw))
    cy1, cy2 = int(max(0, y2 - 0.05 * bh)), int(min(H, y2 + max(1.0 * bh, 0.15 * H)))
    crop = frame[cy1:cy2, cx1:cx2]
    if crop.shape[0] < 12 or crop.shape[1] < 24:
        return None
    k = float(np.clip(900 / crop.shape[1], 1.0, 3.0))
    if k > 1:
        crop = cv2.resize(crop, None, fx=k, fy=k, interpolation=cv2.INTER_CUBIC)
    near: list[tuple[float, str]] = []
    for poly, text, conf in join(nameplate.read_lines(crop)):
        sid = parse(text, known, level) if conf >= MIN_CONF else None
        if not sid:
            continue
        if (poly[:, 0].min() <= 3 and cx1 > 0) or (poly[:, 0].max() >= crop.shape[1] - 4 and cx2 < W):
            continue  # cut off at the side: half a name is not a name
        p = poly / k + (cx1, cy1)
        tx, ty = (p.min(axis=0) + p.max(axis=0)) / 2
        if ty <= y2 or not x1 - spare * bw <= tx <= x2 + spare * bw or any(_inside(tx, ty, b) for b in blocked):
            continue  # not directly below this box, or printed on a label or another box
        near.append((abs(tx - (x1 + x2) / 2) / bw + (ty - y2) / bh, sid))
    near.sort()
    if not near or any(sid != near[0][1] and d - near[0][0] < 0.15 for d, sid in near[1:]):
        return None
    return near[0][1]
