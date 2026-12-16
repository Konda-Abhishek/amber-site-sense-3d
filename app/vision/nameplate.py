"""Nameplate OCR -> {model, serial, manufacturer, confidence}.

Primary: a vision LLM (Gemini or Claude, if a key is set) with a strict JSON schema; it may only transcribe
text that is visible. Offline fallback: RapidOCR (ONNX) + regex. Empty fields if unreadable."""
from __future__ import annotations

import base64
import json
import logging
import os
import re
import time
from functools import lru_cache
from typing import Any

import cv2
import numpy as np

log = logging.getLogger("nameplate")
PROMPT = ("Transcribe the equipment nameplate in this photo. Return ONLY JSON: "
          '{"model": str, "serial": str, "manufacturer": str, "confidence": number 0-1}. '
          "Copy characters exactly as printed. If a field is not clearly visible, return an empty string for it. "
          "Never guess or infer values that are not printed.")


def _parse(text: str) -> dict[str, Any]:
    m = re.search(r"\{.*\}", text, re.S)
    d = json.loads(m.group(0)) if m else {}
    return {"model": str(d.get("model") or "").strip(), "serial": str(d.get("serial") or "").strip(),
            "manufacturer": str(d.get("manufacturer") or "").strip(),
            "confidence": float(d.get("confidence") or 0.0)}


@lru_cache(maxsize=1)
def _rapid():
    from rapidocr_onnxruntime import RapidOCR

    return RapidOCR()


def read_lines(img: np.ndarray) -> list[tuple[list, str, float]]:
    """(corners, text, confidence) of every printed line, read on this machine only. [] when no reader is installed."""
    try:
        res, _ = _rapid()(img)
    except ImportError:
        return []
    return [(r[0], str(r[1]).strip(), float(r[2])) for r in (res or [])]


TEXT_PROMPT = ("Transcribe all text printed on the label or nameplate in this photo. Return ONLY JSON: "
               '{"lines": [str], "confidence": number 0-1}. Copy characters exactly as printed, one entry per line of '
               "text. Leave out anything you cannot read. Never guess.")


def read_text(img: np.ndarray) -> tuple[list[tuple[str, float]], str]:
    """Every printed line as (text, confidence), and the reader used. Same readers and order as `read`."""
    ok, buf = cv2.imencode(".jpg", img, [cv2.IMWRITE_JPEG_QUALITY, 90])
    for fn in (_gemini, _claude):
        try:
            r = fn(buf.tobytes() if ok else b"", TEXT_PROMPT)
            if r:
                d = r["json"]
                c = max(0.0, min(1.0, float(d.get("confidence") or 0.0)))
                return [(str(x).strip(), c) for x in d.get("lines") or [] if str(x).strip()], r["model_used"]
        except Exception as e:  # noqa: BLE001
            log.warning("VLM text read failed (%s); falling back", e)
    try:
        res, _ = _rapid()(img)
    except ImportError:
        return [], "none"
    return [(r[1].strip(), float(r[2])) for r in (res or [])], "rapidocr(onnx)"  # reading order: top to bottom


def _json(text: str) -> dict[str, Any]:
    m = re.search(r"\{.*\}", text, re.S)
    return json.loads(m.group(0)) if m else {}


def _gemini(jpg: bytes, prompt: str = PROMPT) -> dict[str, Any] | None:
    key = os.getenv("GEMINI_API_KEY")
    if not key:
        return None
    from google import genai
    from google.genai import types

    client = genai.Client(api_key=key)
    r = client.models.generate_content(
        model=os.getenv("GEMINI_MODEL", "gemini-2.5-flash"),
        contents=[types.Part.from_bytes(data=jpg, mime_type="image/jpeg"), prompt],
        config=types.GenerateContentConfig(response_mime_type="application/json", temperature=0))
    return {**_parse(r.text or "{}"), "json": _json(r.text or "{}"), "model_used": os.getenv("GEMINI_MODEL", "gemini-2.5-flash")}


def _claude(jpg: bytes, prompt: str = PROMPT) -> dict[str, Any] | None:
    key = os.getenv("ANTHROPIC_API_KEY")
    if not key:
        return None
    import anthropic

    model = os.getenv("ANTHROPIC_MODEL", "claude-sonnet-5-5")
    c = anthropic.Anthropic(api_key=key)
    r = c.messages.create(model=model, max_tokens=300, messages=[{"role": "user", "content": [
        {"type": "image", "source": {"type": "base64", "media_type": "image/jpeg",
                                     "data": base64.b64encode(jpg).decode()}},
        {"type": "text", "text": prompt}]}])
    text = "".join(b.text for b in r.content if b.type == "text")
    return {**_parse(text), "json": _json(text), "model_used": model}


def _offline(img: np.ndarray) -> dict[str, Any]:
    from rapidocr_onnxruntime import RapidOCR

    res, _ = RapidOCR()(img)
    lines = [(r[1], float(r[2])) for r in (res or [])]
    text = "\n".join(t for t, _ in lines)
    out = {"model": "", "serial": "", "manufacturer": "", "confidence": 0.0, "model_used": "rapidocr(onnx)+regex",
           "raw_text": text}
    m = re.search(r"MODEL\s*(?:NO\.?)?\s*[:#]?\s*([A-Z0-9][A-Z0-9\-/\.]{2,})", text, re.I)
    s = re.search(r"(?:SERIAL|S/N|SN)\s*(?:NO\.?)?\s*[:#]?\s*([A-Z0-9][A-Z0-9\-/\.]{3,})", text, re.I)
    if m:
        out["model"] = m.group(1).upper()
    if s:
        out["serial"] = s.group(1).upper()
    if lines:
        out["manufacturer"] = lines[0][0].strip()
        out["confidence"] = round(float(np.mean([c for _, c in lines])), 3) if (m or s) else 0.0
    return out


def read(img: np.ndarray) -> dict[str, Any]:
    t0 = time.perf_counter()
    ok, buf = cv2.imencode(".jpg", img, [cv2.IMWRITE_JPEG_QUALITY, 90])
    jpg = buf.tobytes() if ok else b""
    out: dict[str, Any] | None = None
    for fn in (_gemini, _claude):
        try:
            out = fn(jpg)
        except Exception as e:  # noqa: BLE001
            log.warning("VLM nameplate read failed (%s); falling back", e)
            out = None
        if out:
            break
    if not out:
        out = _offline(img)
    out["latency_ms"] = round((time.perf_counter() - t0) * 1000, 1)
    return out
