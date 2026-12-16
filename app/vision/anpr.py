"""Number-plate reading, CPU only, no torch.

1. Plate detector: fast-alpr's ONNX YOLOv9 plate detector; if it finds nothing, a classic contour finder
   (bright rectangle, aspect 2.5-6.5, dark text inside).
2. Plate OCR: RapidOCR (ONNX PaddleOCR) on the crop, fast-alpr's plate OCR as second opinion; the read that
   matches an Indian plate format wins.
3. If nothing can load: plate reading is off and the gate relies on the pass QR.

Only plate crops are ever returned/stored. Plates are synthetic (KY series) in all demo material."""
from __future__ import annotations

import logging
import threading
from dataclasses import dataclass

import cv2
import numpy as np

from app.plates import normalise, valid_format

log = logging.getLogger("anpr")
_lock = threading.Lock()
_alpr = None
_rapid = None
BACKEND = "off"
_loaded = False
MIN_PLATE_PX = 50.0


@dataclass
class PlateRead:
    text: str
    conf: float
    bbox: tuple[int, int, int, int]
    crop: np.ndarray


def _load() -> None:
    global _alpr, _rapid, BACKEND, _loaded
    if _loaded:
        return
    _loaded = True
    parts = []
    try:
        from fast_alpr import ALPR

        _alpr = ALPR(detector_model="yolo-v9-t-384-license-plate-end2end", ocr_model="cct-xs-v1-global-model",
                     detector_conf_thresh=0.25)
        parts.append("fast-alpr")
    except Exception as e:  # noqa: BLE001
        log.warning("fast-alpr unavailable: %s", e)
    try:
        from rapidocr_onnxruntime import RapidOCR

        _rapid = RapidOCR()
        parts.append("rapidocr")
    except Exception as e:  # noqa: BLE001  # pragma: no cover
        log.warning("RapidOCR unavailable: %s", e)
    BACKEND = "+".join(parts) if parts else "off"


def warmup() -> bool:
    with _lock:
        _load()
    return BACKEND != "off"


def models() -> list[str]:
    return [p for p in BACKEND.split("+") if p and p != "off"]


def _rapid_text(crop: np.ndarray) -> tuple[str, float]:
    if _rapid is None or crop.size == 0:
        return "", 0.0
    if crop.shape[0] < 48:
        crop = cv2.resize(crop, None, fx=48 / crop.shape[0], fy=48 / crop.shape[0], interpolation=cv2.INTER_CUBIC)
    # recognition only (no text detection): plate crops are already one line of text -> ~10x faster
    # (rapidocr 1.2 ignores those switches and searches the crop first, 0.6 s a plate: ask its recogniser directly)
    only_rec = getattr(_rapid, "text_recognizer", None)
    res, _ = only_rec([crop]) if only_rec else _rapid(crop, use_det=False, use_cls=False, use_rec=True)
    if not res:
        return "", 0.0
    # rapidocr 1.2 answers [box, text, score], later versions [text, score]
    txt = normalise("".join(str(r[-2]) for r in res))
    conf = float(np.mean([float(r[-1]) for r in res]))
    return txt, conf


def _contour_plates(frame: np.ndarray) -> list[tuple[int, int, int, int]]:
    gray = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)
    _, th = cv2.threshold(gray, 0, 255, cv2.THRESH_BINARY + cv2.THRESH_OTSU)
    cnts, _ = cv2.findContours(th, cv2.RETR_LIST, cv2.CHAIN_APPROX_SIMPLE)
    h, w = gray.shape
    out = []
    for c in cnts:
        x, y, cw, ch = cv2.boundingRect(c)
        if ch < 14 or cw < 50 or cw * ch > 0.05 * w * h:
            continue
        ar = cw / ch
        if not 2.5 <= ar <= 6.5:
            continue
        roi = gray[y:y + ch, x:x + cw]
        dark = float((roi < 90).mean())
        if 0.08 <= dark <= 0.5 and cv2.contourArea(c) > 0.6 * cw * ch:
            out.append((x, y, x + cw, y + ch))
    # drop boxes nested inside a bigger candidate (plate border inner/outer edges)
    out.sort(key=lambda b: -(b[2] - b[0]) * (b[3] - b[1]))
    keep: list[tuple[int, int, int, int]] = []
    for b in out:
        if not any(k[0] <= b[0] + 4 and k[1] <= b[1] + 4 and k[2] >= b[2] - 4 and k[3] >= b[3] - 4 for k in keep):
            keep.append(b)
    return keep[:2]


def read(frame: np.ndarray) -> list[PlateRead]:
    with _lock:
        _load()
        if BACKEND == "off":
            return []
        h, w = frame.shape[:2]
        boxes: list[tuple[tuple[int, int, int, int], str, float]] = []
        if _alpr is not None:
            try:
                for r in _alpr.predict(frame):
                    bb = r.detection.bounding_box
                    t = normalise(r.ocr.text) if r.ocr and r.ocr.text else ""
                    c = r.ocr.confidence if r.ocr else 0.0
                    c = float(np.mean(c)) if isinstance(c, (list, tuple, np.ndarray)) else float(c or 0.0)
                    boxes.append(((max(0, bb.x1), max(0, bb.y1), min(w, bb.x2), min(h, bb.y2)), t, c))
            except Exception as e:  # noqa: BLE001
                log.debug("alpr error: %s", e)
        if not boxes:
            boxes = [(b, "", 0.0) for b in _contour_plates(frame)]
        out: list[PlateRead] = []
        for (x1, y1, x2, y2), t_alpr, c_alpr in boxes:
            if x2 <= x1 or y2 <= y1:
                continue
            crop = frame[y1:y2, x1:x2].copy()
            t_r, c_r = _rapid_text(crop)
            choices = [(t_r, c_r), (t_alpr, c_alpr)]
            good = [c for c in choices if c[0] and valid_format(c[0])]
            text, conf = (good[0] if good else max(choices, key=lambda c: len(c[0])))
            if len(text) >= 6:
                # small plates are read less reliably: scale the OCR score by min(1, plate height / 50 px)
                conf = conf * min(1.0, (y2 - y1) / MIN_PLATE_PX)
                out.append(PlateRead(text, conf, (x1, y1, x2, y2), crop))
        return out
