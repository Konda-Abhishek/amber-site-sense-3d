"""ArUco DICT_4X4_50 markers: ids 1-29 shelves, 30-49 install rooms."""
from __future__ import annotations

import threading
from dataclasses import dataclass

import cv2
import numpy as np

_local = threading.local()


@dataclass
class Marker:
    id: int
    corners: np.ndarray  # 4x2

    @property
    def center(self) -> tuple[float, float]:
        c = self.corners.mean(axis=0)
        return float(c[0]), float(c[1])

    @property
    def side(self) -> float:
        return float(np.mean([np.linalg.norm(self.corners[i] - self.corners[(i + 1) % 4]) for i in range(4)]))

    @property
    def kind(self) -> str:
        return "shelf" if 1 <= self.id <= 29 else "room" if 30 <= self.id <= 49 else "other"


def _det() -> cv2.aruco.ArucoDetector:
    if not hasattr(_local, "det"):
        params = cv2.aruco.DetectorParameters()
        params.cornerRefinementMethod = cv2.aruco.CORNER_REFINE_SUBPIX
        _local.det = cv2.aruco.ArucoDetector(cv2.aruco.getPredefinedDictionary(cv2.aruco.DICT_4X4_50), params)
    return _local.det


def detect(frame: np.ndarray) -> list[Marker]:
    if frame is None or frame.size == 0:
        return []
    gray = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY) if frame.ndim == 3 else frame
    corners, ids, _ = _det().detectMarkers(gray)
    if ids is None:
        return []
    return [Marker(int(i), c.reshape(4, 2)) for c, i in zip(corners, ids.flatten()) if 1 <= int(i) <= 49]


def shelf_for_box(box: tuple[float, float, float, float], markers: list[Marker]) -> Marker | None:
    """Shelf marker whose centre is within 3x marker side vertically of the box bottom edge and below the
    box centre; nearest horizontally. Else None (shelf unknown)."""
    x1, y1, x2, y2 = box
    cx, cy = (x1 + x2) / 2, (y1 + y2) / 2
    best, best_dx = None, 1e9
    for m in markers:
        if m.kind != "shelf":
            continue
        mx, my = m.center
        if my <= cy or abs(my - y2) > 3 * m.side:
            continue
        dx = abs(mx - cx)
        if dx < best_dx:
            best, best_dx = m, dx
    return best


def shelf_for_code(code: tuple[float, float, float, float], markers: list[Marker]) -> Marker | None:
    """The shelf marker under a QR code. The box reaches further down than its label, so a marker up to 3 marker sides
    plus 1.2 code heights below still belongs to it; the nearest one wins, sideways first."""
    x1, y1, x2, y2 = code
    cx, qh = (x1 + x2) / 2, max(1.0, y2 - y1)
    best, best_d = None, 1e9
    for m in markers:
        mx, my = m.center
        if m.kind != "shelf" or my <= y2 or my - y2 > 3 * m.side + 1.2 * qh:
            continue
        d = abs(mx - cx) + 0.5 * (my - y2)
        if abs(mx - cx) <= 2.5 * max(x2 - x1, m.side) and d < best_d:
            best, best_d = m, d
    return best
