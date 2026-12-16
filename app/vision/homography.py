"""4-point floor homography: a point on the floor in a camera image -> (x, z) metres in the 3D model.

A camera opts in with a `homography` block in config/cameras.yaml:
  src: 4 normalised [u, v] image points on the floor plane (far-left, far-right, near-right, near-left)
  dst: the same 4 points as [x, z] world metres, in the coordinates of app/services/bim.py
"""
from __future__ import annotations

from typing import Any, Sequence

import cv2
import numpy as np

LIFT = 0.35  # an item's origin sits this far above its floor slab


def matrix(cal: dict[str, Any]) -> np.ndarray:
    src, dst = np.asarray(cal["src"], np.float32), np.asarray(cal["dst"], np.float32)
    if src.shape != (4, 2) or dst.shape != (4, 2):
        raise ValueError("homography needs 4 [u, v] src points and 4 [x, z] dst points")
    return cv2.getPerspectiveTransform(src, dst)


def to_floor(cal: dict[str, Any], u: float, v: float) -> tuple[float, float]:
    """Image point (normalised) -> (x, z), kept inside the calibrated area: outside it the mapping is a guess,
    and above the horizon it flips to the far side of the camera."""
    src = np.asarray(cal["src"], np.float32)
    v = min(max(v, float(src[:, 1].min())), float(src[:, 1].max()))
    x, z = cv2.perspectiveTransform(np.array([[[u, v]]], np.float32), matrix(cal))[0, 0]
    dst = np.asarray(cal["dst"], float)
    lo, hi = dst.min(axis=0), dst.max(axis=0)
    return float(min(max(x, lo[0]), hi[0])), float(min(max(z, lo[1]), hi[1]))


def project(cam: dict[str, Any], box: Sequence[float] | None) -> dict[str, float] | None:
    """Bottom-centre of a normalised [x1, y1, x2, y2] box -> {x, y, z}. None if the camera is not calibrated."""
    from app.services.bim import FLOOR_H

    cal = cam.get("homography")
    if not cal or not box:
        return None
    x1, _, x2, y2 = box
    x, z = to_floor(cal, (x1 + x2) / 2, y2)
    return {"x": round(x, 2), "y": round(int(cam.get("level") or 0) * FLOOR_H + LIFT, 2), "z": round(z, 2)}
