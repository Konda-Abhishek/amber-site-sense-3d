"""Alerts, supervisors (inbox SSE, actions, human reports), devices (shelf lights), cameras, Amber chat, demo."""
from __future__ import annotations

import asyncio
import os
import time
from typing import Any

from fastapi import APIRouter, File, Form, Header, HTTPException, Request, UploadFile
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field
from sse_starlette.sse import EventSourceResponse
from sqlmodel import select

from app import clock, devices
from app.alerts import service as alerts
from app.alerts import sse
from app.amber.base import ask
from app.db import session, write_lock
from app.models import Supervisor
from app.services import supervisors
from app.vision.worker import MANAGER

router = APIRouter(prefix="/api")


# ---- alerts ----------------------------------------------------------------------------------------------
@router.get("/alerts")
def alerts_list(zone_id: str | None = None, type: str | None = None, role: str | None = None,  # noqa: A002
                all: bool = False) -> dict:  # noqa: A002
    rows = alerts.open_alerts(zone_id, type, role, include_resolved=all)
    out = []
    for a in rows[:200]:
        _, ev = alerts.get(a.id)
        out.append(alerts.to_dict(a, ev, display=True))
    return {"alerts": out, "now": clock.iso(clock.now())}


@router.get("/alerts/{alert_id}")
def alert_one(alert_id: int) -> dict:
    a, ev = alerts.get(alert_id)
    if not a:
        raise HTTPException(404)
    return alerts.to_dict(a, ev, display=True)


class ActIn(BaseModel):
    actor: str
    note: str | None = None


@router.post("/alerts/{alert_id}/ack")
def alert_ack(alert_id: int, body: ActIn) -> dict:
    a = alerts.ack(alert_id, body.actor, body.note)
    if not a:
        raise HTTPException(404)
    return alerts.to_dict(a, alerts.get(alert_id)[1], display=True)


@router.post("/alerts/{alert_id}/resolve")
def alert_resolve(alert_id: int, body: ActIn) -> dict:
    a = alerts.resolve(alert_id, body.actor, body.note)
    if not a:
        raise HTTPException(404)
    return alerts.to_dict(a, alerts.get(alert_id)[1], display=True)


@router.post("/alerts/{alert_id}/moved")
def alert_moved(alert_id: int, body: ActIn) -> dict:
    """'Done, box moved' on a move request: records the box on the requested shelf, then resolves the alert."""
    from app.amber import actions as A

    return A.move_done(alert_id, body.actor, body.note).model_dump()


@router.post("/alerts/{alert_id}/comment")
def alert_comment(alert_id: int, body: ActIn) -> dict:
    alerts.comment(alert_id, body.actor, body.note or "")
    a, ev = alerts.get(alert_id)
    return alerts.to_dict(a, ev, display=True)  # type: ignore[arg-type]


# ---- supervisors -------------------------------------------------------------------------------------------
@router.get("/supervisors")
def sup_list() -> dict:
    from app import display as dsp

    out = supervisors.network()
    for s in out.get("supervisors", []):
        s.setdefault("name", dsp.role(s["id"]))  # plain role name for pickers
    return out


class ShiftIn(BaseModel):
    on_shift: bool


@router.post("/supervisors/{role_id}/shift")
def sup_shift(role_id: str, body: ShiftIn) -> dict:
    with write_lock, session() as s:
        sp = s.get(Supervisor, role_id)
        if not sp:
            raise HTTPException(404)
        sp.on_shift = body.on_shift
        s.add(sp)
        s.commit()
    return {"id": role_id, "on_shift": body.on_shift}


@router.post("/supervisors/{role_id}/report")
async def sup_report(role_id: str, zone_id: str = Form(...), type: str = Form(...), note: str = Form(...),  # noqa: A002
                     carton_code: str = Form(""), photo: UploadFile | None = File(None)) -> dict:
    from app.routers.core import _save_photo

    path = _save_photo(await photo.read(), "report") if photo is not None and photo.filename else None
    return supervisors.post(role_id, zone_id, type, note, carton_code or None, path, confirm=True).model_dump()


async def _stream(request: Request, role: str | None) -> Any:
    q = sse.subscribe(None)
    try:
        yield {"event": "hello", "data": f'{{"role": "{role or "dashboard"}", "now": "{clock.iso(clock.now())}"}}'}
        while True:
            if await request.is_disconnected():
                break
            try:
                msg = await asyncio.wait_for(q.get(), timeout=15)
                yield msg
            except asyncio.TimeoutError:
                yield {"event": "ping", "data": "{}"}
    finally:
        sse.unsubscribe(q)


@router.get("/supervisors/{role_id}/stream")
async def sup_stream(role_id: str, request: Request) -> EventSourceResponse:
    # every event is sent; the client keeps those routed/escalated to its role (and zone feed for the floor view)
    return EventSourceResponse(_stream(request, role_id))


@router.get("/stream")
async def dash_stream(request: Request) -> EventSourceResponse:
    return EventSourceResponse(_stream(request, None))


# ---- devices (shelf lights) -----------------------------------------------------------------------------------
@router.get("/devices/{device_id}/commands")
async def device_commands(device_id: str, wait: int = 20, battery: float | None = None, rssi: int | None = None,
                          x_device_key: str | None = Header(None), key: str | None = None) -> dict:
    if not devices.check_key(device_id, x_device_key or key):
        raise HTTPException(401, "bad device key")
    devices.heartbeat(device_id, battery, rssi)
    deadline = time.monotonic() + min(max(wait, 0), 25)
    while True:
        cmds = devices.take_pending(device_id)
        if cmds or time.monotonic() >= deadline:
            return {"device_id": device_id, "commands": cmds, "now": clock.iso(clock.now())}
        await asyncio.sleep(0.5)


@router.post("/devices/{device_id}/heartbeat")
def device_heartbeat(device_id: str, battery: float | None = None, rssi: int | None = None,
                     x_device_key: str | None = Header(None), key: str | None = None) -> dict:
    if not devices.check_key(device_id, x_device_key or key):
        raise HTTPException(401, "bad device key")
    devices.heartbeat(device_id, battery, rssi)
    return {"ok": True}


# ---- cameras --------------------------------------------------------------------------------------------------
@router.get("/cameras")
def cams() -> dict:
    return {"cameras": MANAGER.info()}


@router.get("/cameras/sources")
def cam_sources() -> dict:
    return {"sources": MANAGER.available_sources()}


@router.post("/cameras/{cam_id}/source")
def cam_set_source(cam_id: str, body: dict) -> dict:
    src = str(body.get("source") or "").strip()
    if not src:
        raise HTTPException(400, "source is required")
    cam = MANAGER.set_source(cam_id, src, autoplay=bool(body.get("autoplay", True)))
    if not cam:
        raise HTTPException(404, f"unknown camera: {cam_id}")
    return {"ok": True, "camera": cam}


@router.post("/cameras/{cam_id}/play")
def cam_play(cam_id: str) -> dict:
    return {"ok": MANAGER.play(cam_id)}


@router.post("/cameras/{cam_id}/pause")
def cam_pause(cam_id: str) -> dict:
    return {"ok": MANAGER.pause(cam_id)}


@router.get("/cameras/{cam_id}/frame.jpg")
def cam_frame(cam_id: str):  # type: ignore[no-untyped-def]
    """Latest annotated frame. The dashboard polls this (short requests) instead of holding one MJPEG
    connection per tile, which exhausted the browser's 6-connections-per-host limit and blocked Play."""
    from fastapi.responses import Response

    w = MANAGER.workers.get(cam_id)
    if w is None:
        import cv2

        from app.vision import annotate

        jpg = cv2.imencode(".jpg", annotate.no_signal(name=cam_id))[1].tobytes()
    else:
        jpg = w.jpeg
    return Response(jpg, media_type="image/jpeg", headers={"Cache-Control": "no-store"})


@router.get("/cameras/{cam_id}/clip")
def cam_clip(cam_id: str, offset_s: float, before_s: float = 4, after_s: float = 8) -> dict:
    """Clip window around an event (file cameras: anchored on the video offset). Read-only."""
    from app import display
    from app.vision.clips import CLIPS

    c = CLIPS.get(cam_id, None, before_s, after_s, offset_s=offset_s)
    if c is None:
        raise HTTPException(404, "no recorded clip for this camera")
    return {"camera_id": cam_id, "camera_name": display.camera_name(cam_id), "start_s": c.start_s, "end_s": c.end_s,
            "anchor_s": c.anchor_s, "fps": c.fps, "width": c.width, "height": c.height}


@router.get("/cameras/{cam_id}/clip.jpg")
def cam_clip_frame(cam_id: str, t: float, hl: str | None = None):  # type: ignore[no-untyped-def]
    """One frame of the camera's recording at video time t, read-only: it never talks to the camera worker.

    `hl=x1,y1,x2,y2` (0..1) highlights a box."""
    from fastapi.responses import Response

    from app.vision import clips

    try:
        box = [float(v) for v in hl.split(",")] if hl else None
    except ValueError:
        raise HTTPException(400, "bad hl") from None
    jpg = clips.render(cam_id, max(0.0, t), box)
    if jpg is None:
        raise HTTPException(404, "no recorded clip for this camera")
    return Response(jpg, media_type="image/jpeg", headers={"Cache-Control": "private, max-age=300"})


@router.get("/cameras/{cam_id}/mjpeg")
async def cam_mjpeg(cam_id: str, request: Request) -> StreamingResponse:
    w = MANAGER.workers.get(cam_id)

    async def gen():  # type: ignore[no-untyped-def]
        from app.vision import annotate

        blank = None
        while not await request.is_disconnected():
            if w is None:
                if blank is None:
                    import cv2

                    blank = cv2.imencode(".jpg", annotate.no_signal(name=cam_id))[1].tobytes()
                jpg = blank
            else:
                jpg = w.jpeg
            yield b"--frame\r\nContent-Type: image/jpeg\r\n\r\n" + jpg + b"\r\n"
            await asyncio.sleep(0.2)

    return StreamingResponse(gen(), media_type="multipart/x-mixed-replace; boundary=frame")


# ---- Amber --------------------------------------------------------------------------------------------------------
class SharedScan(BaseModel):
    """The latest Shared Perception photo result, sent by the phone so Amber knows what "this" is."""
    kind: str | None = None
    level: int | None = None
    gate: str | None = None
    item_code: str | None = None
    detected_place: str | None = None
    expected_place: str | None = None
    status: str | None = None
    answer: str | None = None
    human_action: str | None = None
    needs_human: bool | None = None
    camera_id: str | None = None


class Screen(BaseModel):
    shared_scan: SharedScan | None = None
    tab: str | None = None
    selected_alert_id: int | None = None
    selected_camera: str | None = None


class ChatIn(BaseModel):
    text: str
    role: str | None = None
    screen: Screen | None = None
    history_id: str | None = None


@router.post("/amber/chat")
def amber_chat(body: ChatIn) -> dict:
    """Ask Amber. `role` and `screen` give context ("here" = the role's level, "this" = the selection);
    `history_id` keeps the last 10 turns (in memory, 30 min). Write tools only ever come back as a preview."""
    e = ask(body.text, role=body.role, screen=body.screen.model_dump() if body.screen else None,
            history_id=body.history_id)
    sse.publish("amber", {"q": body.text, "answer": e.answer, "status": e.status, "confidence": e.confidence})
    return e.model_dump()


class ConfirmIn(BaseModel):
    tool: str
    args: dict[str, Any] = {}
    role: str | None = None
    history_id: str | None = None


@router.post("/amber/confirm")
def amber_confirm(body: ConfirmIn) -> dict:
    """The second step of a write: a person tapped Confirm on Amber's preview. Only write tools are accepted."""
    from app.amber import context as actx
    from app.amber import tools as T

    if body.tool not in T.WRITE_TOOLS:
        raise HTTPException(400, "only write tools need confirming")
    args = {k: v for k, v in body.args.items() if k != "actor"}
    args["confirm"] = True
    if body.tool in ("notify_role", "report_damage", "confirm_vehicle_match", "request_move", "flag_instruction"):
        args["actor"] = body.role or "DASHBOARD"
    token = actx.set_current(actx.make(body.role, None, body.history_id))
    try:
        e = T.call(body.tool, args)
    finally:
        actx.reset(token)
    actx.remember(body.history_id, {"user": f"(confirmed {body.tool})", "reply": e.answer, "tools": [body.tool],
                                    "status": e.status})
    return e.model_dump()


class ToolIn(BaseModel):
    tool: str
    args: dict[str, Any] = {}
    role: str | None = None
    history_id: str | None = None


@router.get("/amber/tools")
def amber_tools() -> dict:
    """Every Amber tool with its parameters (for the terminal client): name, params {name: [type, hint]}, write."""
    from app.amber import tools as T

    return {"tools": [{"name": n, "params": {k: list(v) for k, v in T.PARAMS[n].items() if k not in ("confirm", "actor")},
                       "write": n in T.WRITE_TOOLS, "pack": n in T.PACK_TOOLS} for n in T.TOOLS]}


@router.post("/amber/tool")
def amber_tool(body: ToolIn) -> dict:
    """Run one Amber tool with exact arguments (the terminal's commands). A write tool only ever returns its
    preview here (confirm is forced off); sending it is POST /api/amber/confirm, after a person says yes."""
    from app.amber import context as actx
    from app.amber import tools as T

    if body.tool not in T.TOOLS:
        raise HTTPException(404, f"no tool {body.tool}")
    args = {k: v for k, v in body.args.items() if k != "actor"}
    if body.tool in T.WRITE_TOOLS:
        args["confirm"] = False  # a preview only; sending is POST /api/amber/confirm after a yes
    token = actx.set_current(actx.make(body.role, None, body.history_id))
    try:
        e = T.call(body.tool, args)
    finally:
        actx.reset(token)
    actx.remember(body.history_id, {"user": f"({body.tool})", "reply": e.answer, "tools": [body.tool], "status": e.status})
    out = e.model_dump()
    d = out.setdefault("data", {})
    d.setdefault("_tool", body.tool)
    if d.get("needs_confirmation") and d.get("confirm_call") and not d.get("confirm"):
        d["confirm"] = {**d["confirm_call"], "preview": e.answer}
    return out


class InstructionIn(BaseModel):
    text: str
    role: str | None = None
    to: str | None = None


@router.post("/instructions/preview")
def instruction_preview(body: InstructionIn) -> dict:
    """The recorder's first step: the words heard (speech-to-text runs on the device) -> who gets them. Sends
    nothing: the preview carries a confirm_call for POST /api/amber/confirm."""
    from app.amber import actions as A
    from app.amber import context as actx

    token = actx.set_current(actx.make(body.role, None, None))
    try:
        e = A.flag_instruction(body.text, to=body.to)
    finally:
        actx.reset(token)
    d = e.data
    if d.get("needs_confirmation"):
        d["confirm"] = {**d["confirm_call"], "preview": e.answer, "fields": d.get("preview_fields")}
    return e.model_dump()


# ---- demo ---------------------------------------------------------------------------------------------------------
@router.post("/demo/reset")
def demo_reset() -> dict:
    from app.seed import seed

    MANAGER.stop()
    r = seed()
    from app import display
    from app.vision import live_positions

    live_positions.clear()

    display.forget()
    MANAGER.workers.clear()
    MANAGER.start(autoplay=os.getenv("AMBER_AUTOPLAY", "0") == "1")
    sse.publish("reset", {"at": r.get("at")})
    return r
