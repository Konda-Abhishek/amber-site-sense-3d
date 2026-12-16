"""QR decoding: WeChat CNN detector (with model files) -> WeChat no-arg -> OpenCV ArUco-based QR detector."""
from __future__ import annotations

import logging
import re
import threading
from dataclasses import dataclass

import cv2
import numpy as np

from app.settings import MODELS

log = logging.getLogger("qr")
CARTON_RE = re.compile(r"^KYC1:[A-Z0-9]{6}$")
PASS_RE = re.compile(r"^KYV1:[A-Z0-9]{6}$")
EQUIP_RE = re.compile(r"^KYE1:[A-Z0-9]{6}$")
ANY_RE = re.compile(r"^KY[CVE]1:[A-Z0-9]{6}$")

_local = threading.local()
BACKEND = "none"


@dataclass
class QRRead:
    text: str
    poly: np.ndarray  # 4x2 float32 in frame coords

    @property
    def bbox(self) -> tuple[float, float, float, float]:
        xs, ys = self.poly[:, 0], self.poly[:, 1]
        return float(xs.min()), float(ys.min()), float(xs.max()), float(ys.max())

    @property
    def kind(self) -> str:
        return {"C": "carton", "V": "pass", "E": "equipment"}.get(self.text[2:3], "other")


def _make():
    global BACKEND
    d = MODELS / "wechat"
    files = [d / n for n in ("detect.prototxt", "detect.caffemodel", "sr.prototxt", "sr.caffemodel")]
    if hasattr(cv2, "wechat_qrcode_WeChatQRCode"):
        if all(f.exists() for f in files):
            try:
                BACKEND = "wechat_qrcode(cnn)"
                return ("wechat", cv2.wechat_qrcode_WeChatQRCode(*(str(f) for f in files)))
            except cv2.error as e:  # pragma: no cover
                log.warning("WeChat QR with models failed (%s); trying no-arg", e)
        try:
            BACKEND = "wechat_qrcode(no-model)"
            return ("wechat", cv2.wechat_qrcode_WeChatQRCode())
        except cv2.error:  # pragma: no cover
            pass
    BACKEND = "opencv_qr_aruco"
    return ("aruco", cv2.QRCodeDetectorAruco())


def _det():
    if not hasattr(_local, "det"):
        _local.det = _make()
    return _local.det


def decode(img: np.ndarray, pattern: re.Pattern[str] | None = ANY_RE) -> list[QRRead]:
    """Decode all QR codes in `img`. Only payloads matching `pattern` are returned (others are ignored)."""
    if img is None or img.size == 0:
        return []
    kind, det = _det()
    out: list[QRRead] = []
    try:
        if kind == "wechat":
            texts, points = det.detectAndDecode(img)
            for t, p in zip(texts, points):
                out.append(QRRead(t.strip(), np.asarray(p, np.float32).reshape(-1, 2)[:4]))
        else:
            ok, texts, points, _ = det.detectAndDecodeMulti(img)
            if ok:
                for t, p in zip(texts, points):
                    if t:
                        out.append(QRRead(t.strip(), np.asarray(p, np.float32).reshape(-1, 2)[:4]))
    except cv2.error as e:  # pragma: no cover
        log.debug("qr decode error: %s", e)
    return [r for r in out if r.text and (pattern is None or pattern.match(r.text))]


def decode_crop(frame: np.ndarray, box: tuple[int, int, int, int], pattern: re.Pattern[str] = CARTON_RE) -> list[QRRead]:
    """Decode inside a crop; upscale 2x if the short side < 300 px. Returns polygons in frame coords."""
    x1, y1, x2, y2 = box
    c = frame[y1:y2, x1:x2]
    if c.size == 0:
        return []
    scale = 1.0
    if min(c.shape[:2]) < 300:
        scale = 2.0
        c = cv2.resize(c, None, fx=2, fy=2, interpolation=cv2.INTER_CUBIC)
    reads = decode(c, pattern)
    for r in reads:
        r.poly = r.poly / scale + np.array([x1, y1], np.float32)
    return reads


def decode_wide(frame: np.ndarray, pattern: re.Pattern[str] | None = ANY_RE) -> list[QRRead]:
    """Decode a whole camera picture. The reader shrinks what it is given, so small codes get lost in an HD picture:
    also look at six overlapping parts of it. One result per code (the largest)."""
    out = decode(frame, pattern)
    h, w = frame.shape[:2]
    if w >= 1600:
        tw, th = int(w / 2.5), int(h / 1.75)  # 3 x 2 parts, a quarter overlap
        for j in range(2):
            for i in range(3):
                x, y = int(i * tw * 0.75), int(j * th * 0.75)
                for r in decode(frame[y:y + th, x:x + tw], pattern):
                    r.poly = r.poly + np.array([x, y], np.float32)
                    out.append(r)
    best: dict[str, QRRead] = {}
    for r in out:
        size = lambda q: (q.bbox[2] - q.bbox[0]) * (q.bbox[3] - q.bbox[1])  # noqa: E731
        if r.text not in best or size(r) > size(best[r.text]):
            best[r.text] = r
    return list(best.values())
