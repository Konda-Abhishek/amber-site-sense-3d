"""How sure a camera is about a box, worked out from what it actually saw (never a fixed number).

    confidence = reads x steady x clear x place

reads   more readings of the same code: 1 -> 0.60, 2 -> 0.84, 3 -> 0.94, 5 -> 0.99
steady  the share of recent pictures in which the code could be read (0.80 when rarely, 1.00 when always)
clear   how large and how contrasted the code is in the picture (0.80 to 1.00)
place   what is known about where: on a shelf whose marker is seen every time 1.00, no shelf 0.80, passing a line 0.85"""
from __future__ import annotations

from typing import Any

import cv2
import numpy as np

WINDOW_S = 5.0
CLEAR_PX = 110.0      # a code this wide is as clear as it needs to be


def clarity(frame: np.ndarray, poly: np.ndarray) -> float:
    """0.05 to 1: the code's size in the picture and its black/white contrast."""
    p = np.asarray(poly, np.float32).reshape(-1, 2)
    side = float(np.mean([np.linalg.norm(p[i] - p[(i + 1) % len(p)]) for i in range(len(p))]))
    x1, y1 = np.maximum(p.min(axis=0).astype(int), 0)
    x2, y2 = p.max(axis=0).astype(int)
    c = frame[y1:y2, x1:x2]
    if c.size == 0:
        return 0.05
    g = cv2.cvtColor(c, cv2.COLOR_BGR2GRAY) if c.ndim == 3 else c
    lo, hi = np.percentile(g, (5, 95))
    return float(np.clip(0.6 * min(1.0, side / CLEAR_PX) + 0.4 * min(1.0, (hi - lo) / 170), 0.05, 1.0))


def box(looks: list[tuple[float, float]], shelf_looks: list[tuple[float, float]] | None, on_shelf: bool, resting: bool,
        crossed: bool = False) -> tuple[float, dict[str, Any]]:
    """(confidence, its factors). `looks` = one (time, clarity) per picture, clarity 0 where the code was missed."""
    good = [c for _, c in looks if c > 0]
    n = len(good)
    if not n:
        return 0.0, {"reads": 0}
    reads = 1 - 0.4 ** n
    steady = 0.8 + 0.2 * n / len(looks)
    clear = 0.8 + 0.2 * float(np.mean(good))
    if on_shelf:
        seen = float(np.mean([v for _, v in shelf_looks])) if shelf_looks else 1.0
        place = (0.9 + 0.1 * seen) * (1.0 if resting else 0.95)
    else:
        place = 0.85 if crossed else 0.8
    q = round(min(0.99, reads * steady * clear * place), 3)
    return q, {"code_reads": n, "reads": round(reads, 3), "steady": round(steady, 3), "clear": round(clear, 3), "place": round(place, 3)}
