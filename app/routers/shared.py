"""Shared Perception: phone camera streams over WebSocket (/ws/shared) + REST to list and view them."""
from __future__ import annotations

import asyncio
import io
import json
import logging
import re
import socket
import threading
from urllib.parse import urlparse

from fastapi import APIRouter, File, Form, HTTPException, Query, Request, UploadFile, WebSocket, WebSocketDisconnect
from fastapi.responses import RedirectResponse, Response
from pydantic import BaseModel

from app.services import scanlocate
from app.vision import annotate
from app.vision.shared import KINDS, KIND_LABELS, MAX_FRAME_BYTES, MAX_SNAP_BYTES, SHARED

log = logging.getLogger("shared")
router = APIRouter()
api = APIRouter(prefix="/api/shared")


def _origin_ok(ws: WebSocket) -> bool:
    """Browsers always send Origin; refuse pages from another host (cross-site WebSocket hijacking)."""
    origin = ws.headers.get("origin")
    if not origin:
        return True  # non-browser client (tests, scripts)
    return urlparse(origin).netloc == ws.headers.get("host", "")


@router.get("/share", include_in_schema=False)
def share_page() -> RedirectResponse:
    return RedirectResponse("/m#share")


@router.websocket("/ws/shared")
async def ws_shared(ws: WebSocket, kind: str = "pov", level: int = 0, gate: str | None = None,
                    name: str | None = None, w: int | None = None, h: int | None = None) -> None:
    if not _origin_ok(ws):
        await ws.close(code=1008)
        return
    await ws.accept()
    try:
        sess = SHARED.register(kind if kind in KINDS else "pov", level, gate, name, w, h)
    except (ValueError, RuntimeError) as e:
        await ws.send_json({"type": "error", "message": str(e)})
        await ws.close(code=1013)
        return
    await ws.send_json({"type": "hello", "session_id": sess.id, "camera_id": sess.camera_id, "kind": sess.kind,
                        "level": sess.level, "name": sess.name})
    latest: dict[str, bytes | None] = {"jpeg": None}
    wake = asyncio.Event()
    done = asyncio.Event()

    async def worker() -> None:
        """Process only the newest frame; frames that arrive while one is processing are dropped."""
        last_stat = 0.0
        loop = asyncio.get_running_loop()
        while not done.is_set():
            await wake.wait()
            wake.clear()
            data, latest["jpeg"] = latest["jpeg"], None
            if data is None:
                continue
            items = await asyncio.to_thread(SHARED.process, sess, data)
            now = loop.time()
            if items or now - last_stat >= 2:
                last_stat = now
                await ws.send_json({"type": "result" if items else "stats", "items": items, "fps": sess.fps,
                                    "latency_ms": round(sess.latency_ms, 1), "frames": sess.frames})

    task = asyncio.create_task(worker())
    try:
        while True:
            msg = await ws.receive()
            if msg["type"] == "websocket.disconnect":
                break
            data = msg.get("bytes")
            if data is not None:
                if len(data) <= MAX_FRAME_BYTES:
                    latest["jpeg"] = data
                    wake.set()
            elif msg.get("text"):
                try:
                    if json.loads(msg["text"]).get("type") == "ping":
                        await ws.send_json({"type": "pong"})
                except ValueError:
                    pass
    except WebSocketDisconnect:
        pass
    finally:
        done.set()
        wake.set()
        task.cancel()
        # No await before the session is dropped: if this handler is cancelled mid-cleanup (server or test
        # client shutting down) the phone must still vanish from the list. The flush runs in its own thread.
        gone = SHARED.detach(sess.id)
        if gone:
            threading.Thread(target=SHARED.finish, args=(gone,), daemon=True, name=f"flush-{gone.id}").start()
        await asyncio.gather(task, return_exceptions=True)


# ---- REST -------------------------------------------------------------------------------------------------
@api.get("/sessions")
def sessions() -> dict:
    return {"sessions": SHARED.list(), "kinds": {k: KIND_LABELS[k] for k in KINDS}}


class ScanIn(BaseModel):
    code: str
    actor: str | None = None
    mode: str | None = None


@api.post("/scan")
def phone_scan(body: ScanIn) -> dict:
    """A code decoded on a phone (any tab): resolve its location and push it to every open dashboard."""
    code = body.code.strip().upper()
    if not scanlocate.CODE_RE.match(code):
        raise HTTPException(400, "not a Kaya label (KYC1/KYV1/KYE1/KYS1/KYR1)")
    return scanlocate.announce(code, body.actor, body.mode)


@api.post("/snap")
async def snap(photo: UploadFile = File(...), kind: str = Form("pov"), level: int = Form(0),
               gate: str | None = Form(None), name: str | None = Form(None), actor: str | None = Form(None)) -> dict:
    """Scan one captured photo (no streaming session stays open). Returns the annotated image and the results."""
    data = await photo.read(MAX_SNAP_BYTES + 1)
    if len(data) > MAX_SNAP_BYTES:
        raise HTTPException(413, "photo is too large")
    try:
        return await asyncio.to_thread(SHARED.snap, data, kind, level, gate, name, actor)
    except ValueError as e:
        raise HTTPException(422, str(e)) from e
    except RuntimeError as e:  # too many concurrent scans
        raise HTTPException(503, str(e)) from e


@api.get("/scans")
def recent_scans() -> dict:
    return {"scans": scanlocate.recent()}


@api.get("/pair")
def pair(request: Request) -> dict:
    """URL a phone on the same Wi-Fi should open. localhost is swapped for this machine's LAN address."""
    host = request.url.hostname or "localhost"
    if host in ("localhost", "127.0.0.1", "::1"):
        host = _lan_ip() or host
    port = request.url.port
    scheme = request.url.scheme
    netloc = f"{host}:{port}" if port else host
    return {"url": f"{scheme}://{netloc}/m#share", "https": scheme == "https", "host": host}


@api.get("/qr.png")
def qr_png(url: str = Query(..., max_length=300)) -> Response:
    import qrcode

    if urlparse(url).scheme not in ("http", "https"):
        raise HTTPException(400, "url must be http(s)")
    buf = io.BytesIO()
    qrcode.make(url, box_size=8, border=2).save(buf, format="PNG")
    return Response(buf.getvalue(), media_type="image/png", headers={"Cache-Control": "no-store"})


@api.get("/code.png")
def code_png(code: str = Query(..., max_length=40)) -> Response:
    """QR image of one Kaya label (for the demo QR sheet): only well-formed site labels are drawn."""
    import qrcode

    c = code.strip().upper()
    if not scanlocate.CODE_RE.match(c):
        raise HTTPException(400, "not a Kaya label")
    buf = io.BytesIO()
    qrcode.make(c, box_size=8, border=3).save(buf, format="PNG")
    return Response(buf.getvalue(), media_type="image/png", headers={"Cache-Control": "public, max-age=3600"})


@api.get("/placement.png")
def placement_png(code: str = Query(..., max_length=40), rack: str = Query(..., max_length=8)) -> Response:
    """A demo card: a printed rack sign (big text for OCR) with a box QR under it. Pair a box with a wrong rack to
    test the wrong-shelf flag."""
    c, r = code.strip().upper(), rack.strip().upper()
    if not scanlocate.CODE_RE.match(c) or not c.startswith("KYC1:") or not re.fullmatch(r"L[0-4]-[A-Z]\d{1,2}", r):
        raise HTTPException(400, "need a KYC1 box label and a rack number like L2-B2")
    return Response(scanlocate.placement_card(c, r), media_type="image/png",
                    headers={"Cache-Control": "public, max-age=3600"})


@api.get("/demo_codes")
def demo_codes() -> dict:
    """Every label in the current dataset, grouped, plus a quick-test set (drives the demo QR page and phone pickers)."""
    return scanlocate.demo_codes()


@api.get("/{session_id}/frame.jpg")
def frame(session_id: str) -> Response:
    import cv2

    s = SHARED.get(session_id)
    if s is None:
        raise HTTPException(404, "no such shared session")
    jpg = s.latest_jpeg or cv2.imencode(".jpg", annotate.no_signal(name=s.name))[1].tobytes()
    return Response(jpg, media_type="image/jpeg", headers={"Cache-Control": "no-store"})


def _lan_ip() -> str | None:
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sk:
            sk.connect(("10.255.255.255", 1))  # no packet is sent; picks the outbound interface
            return sk.getsockname()[0]
    except OSError:
        return None
