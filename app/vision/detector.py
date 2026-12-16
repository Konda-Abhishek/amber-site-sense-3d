"""Object detector interface (Â§3). No 'person' class anywhere: people are never detected, tracked or counted.

Backends (config `detector`):
  existing  -> models/warehouse/detector.py exposing `load() -> obj with .detect(frame) -> [(x1,y1,x2,y2,cls,conf)]`
  yoloworld -> ultralytics YOLO-World v2 (needs PyTorch)
  classic   -> ONNX/torch-free colour+contour carton detector with an IoU tracker (CPU, very fast)
  none      -> no detector; QR on the full frame only
If the configured backend cannot load, it falls back: existing -> yoloworld -> classic."""
from __future__ import annotations

import importlib.util
import logging
from dataclasses import dataclass, field

import cv2
import numpy as np

from app.settings import MODELS, S

log = logging.getLogger("detector")
BANNED = {"person", "people", "human", "man", "woman", "face", "head", "worker", "pedestrian"}
YW_CLASSES = ["cardboard box", "pallet", "wooden crate", "electrical cabinet"]


@dataclass
class Detection:
    bbox: tuple[float, float, float, float]
    cls: str
    conf: float
    track_id: int | None = None
    fill: float = 1.0  # share of the box that really is box-coloured (colour detector only)


class Detector:
    name = "none"

    def detect(self, frame: np.ndarray) -> list[Detection]:
        return []


# ---- simple IoU tracker (ByteTrack-lite) -----------------------------------------------------
@dataclass
class _Trk:
    id: int
    bbox: tuple[float, float, float, float]
    cls: str
    misses: int = 0


@dataclass
class IoUTracker:
    iou_thresh: float = 0.3
    max_misses: int = 8
    _next: int = 1
    _tracks: list[_Trk] = field(default_factory=list)

    @staticmethod
    def iou(a: tuple[float, ...], b: tuple[float, ...]) -> float:
        ix1, iy1, ix2, iy2 = max(a[0], b[0]), max(a[1], b[1]), min(a[2], b[2]), min(a[3], b[3])
        inter = max(0.0, ix2 - ix1) * max(0.0, iy2 - iy1)
        ua = (a[2] - a[0]) * (a[3] - a[1]) + (b[2] - b[0]) * (b[3] - b[1]) - inter
        return inter / ua if ua > 0 else 0.0

    def update(self, dets: list[Detection]) -> list[Detection]:
        used: set[int] = set()
        for t in self._tracks:
            best, bi = 0.0, -1
            for i, d in enumerate(dets):
                if i in used:
                    continue
                v = self.iou(t.bbox, d.bbox)
                if v > best:
                    best, bi = v, i
            if bi >= 0 and best >= self.iou_thresh:
                used.add(bi)
                t.bbox, t.misses = dets[bi].bbox, 0
                dets[bi].track_id = t.id
            else:
                t.misses += 1
        for i, d in enumerate(dets):
            if i not in used:
                t = _Trk(self._next, d.bbox, d.cls)
                self._next += 1
                self._tracks.append(t)
                d.track_id = t.id
        self._tracks = [t for t in self._tracks if t.misses <= self.max_misses]
        return dets


class ClassicDetector(Detector):
    """Kraft-cardboard colour segmentation + contours. Good enough for cartons on shelves / trolleys."""
    name = "classic(hsv-contour)+iou-tracker"

    def __init__(self) -> None:
        self.tracker = IoUTracker()

    def detect(self, frame: np.ndarray) -> list[Detection]:
        h, w = frame.shape[:2]
        scale = 640 / max(h, w) if max(h, w) > 640 else 1.0
        small = cv2.resize(frame, None, fx=scale, fy=scale) if scale != 1.0 else frame
        hsv = cv2.cvtColor(small, cv2.COLOR_BGR2HSV)
        mask = cv2.inRange(hsv, (6, 70, 70), (24, 210, 235))
        k = cv2.getStructuringElement(cv2.MORPH_RECT, (9, 9))
        mask = cv2.morphologyEx(mask, cv2.MORPH_CLOSE, k, iterations=2)
        mask = cv2.morphologyEx(mask, cv2.MORPH_OPEN, cv2.getStructuringElement(cv2.MORPH_RECT, (5, 5)))
        cnts, _ = cv2.findContours(mask, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
        area_min = 0.004 * small.shape[0] * small.shape[1]
        dets = []
        for c in cnts:
            if cv2.contourArea(c) < area_min:
                continue
            x, y, cw, ch = cv2.boundingRect(c)
            fill = cv2.contourArea(cv2.convexHull(c)) / float(cw * ch)  # hull: labels make U-shaped masks
            if fill < 0.55 or not 0.25 < cw / ch < 4.0:
                continue
            bb = (x / scale, y / scale, (x + cw) / scale, (y + ch) / scale)
            dets.append(Detection(bb, "cardboard box", round(min(0.99, 0.5 + fill / 2), 2),
                                  fill=cv2.contourArea(c) / float(cw * ch)))
        return self.tracker.update(dets)


class YoloWorldDetector(Detector):
    name = "yolov8s-worldv2"

    def __init__(self) -> None:
        from ultralytics import YOLO  # needs torch

        p = MODELS / "yolo" / "yolov8s-worldv2.pt"
        self.model = YOLO(str(p) if p.exists() else "yolov8s-worldv2.pt")
        self.model.set_classes(YW_CLASSES)

    def detect(self, frame: np.ndarray) -> list[Detection]:
        r = self.model.track(frame, persist=True, tracker="bytetrack.yaml", imgsz=int(S("detector_imgsz", 640)),
                             conf=float(S("detector_conf", 0.25)), verbose=False)[0]
        out = []
        if r.boxes is None:
            return out
        ids = r.boxes.id.int().tolist() if r.boxes.id is not None else [None] * len(r.boxes)
        for b, c, cf, tid in zip(r.boxes.xyxy.tolist(), r.boxes.cls.int().tolist(), r.boxes.conf.tolist(), ids):
            out.append(Detection(tuple(b), YW_CLASSES[c], float(cf), tid))
        return out


class ExistingDetector(Detector):
    """Wraps the team's warehouse detector in models/warehouse/detector.py (person class dropped)."""
    name = "existing(warehouse)"

    def __init__(self) -> None:
        p = MODELS / "warehouse" / "detector.py"
        spec = importlib.util.spec_from_file_location("warehouse_detector", p)
        if spec is None or spec.loader is None or not p.exists():
            raise FileNotFoundError(p)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        self.impl = mod.load()
        self.tracker = IoUTracker()

    def detect(self, frame: np.ndarray) -> list[Detection]:
        dets = [Detection((x1, y1, x2, y2), str(cls), float(cf)) for x1, y1, x2, y2, cls, cf in self.impl.detect(frame)
                if str(cls).lower() not in BANNED]
        return self.tracker.update(dets)


def make(kind: str | None = None) -> Detector:
    kind = kind or str(S("detector", "yoloworld"))
    order = {"existing": ["existing", "yoloworld", "classic"], "yoloworld": ["yoloworld", "classic"],
             "classic": ["classic"], "none": ["none"]}.get(kind, ["classic"])
    for k in order:
        try:
            if k == "existing":
                return ExistingDetector()
            if k == "yoloworld":
                return YoloWorldDetector()
            if k == "classic":
                return ClassicDetector()
            return Detector()
        except Exception as e:  # noqa: BLE001
            log.warning("detector %s unavailable (%s); falling back", k, str(e).splitlines()[0][:160])
    return Detector()
