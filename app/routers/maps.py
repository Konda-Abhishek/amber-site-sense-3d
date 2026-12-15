"""'Find it' map: pins, routes, and the map's own actions (light up, found/moved, not here)."""
from __future__ import annotations

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

from app.amber import tools as T
from app.services import bim, sitemap

router = APIRouter(prefix="/api/map")


@router.get("")
def get_map(level: int | None = None):
    if level is not None and level not in sitemap.levels():
        raise HTTPException(404, f"No map for level {level}")
    data = bim.hide_3d_only(sitemap.map_data(level))  # the 2D map shows what it always did
    if level is None:  # open on the first floor with a wrong box that this map can draw
        first = next((lv["level"] for lv in data["levels"] if lv["misplaced"]), data["levels"][0]["level"])
        if first != data["level"]:
            data = bim.hide_3d_only(sitemap.map_data(first))
    return data


@router.get("/route")
def get_route(to: str, src: str | None = None, level: int | None = None, label: str | None = None):
    """Route from a place id, a scanned label ('KYS1:L2-B1'), or the default 'you are here' of a level."""
    start = src or (sitemap.place_from_label(label) if label else None)
    if not start and level is not None:
        start = sitemap.map_data(level)["you_are_here"]
    start = start or "GATE-1"
    dst = sitemap.place_from_label(to) or to
    r = sitemap.route(start, dst)
    if not r:
        raise HTTPException(404, f"No route from {start} to {to}")
    return r


@router.get("/where")
def where_am_i(label: str):
    pid = sitemap.place_from_label(label)
    if not pid:
        raise HTTPException(404, "That label is not a place on the map")
    p = sitemap.places()[pid]
    return {"place": pid, "name": sitemap.name(pid), "level": p["level"], "x": p["x"], "y": p["y"]}


class PinAction(BaseModel):
    pin_id: str
    place: str | None = None
    role: str | None = None


@router.post("/not_here")
def not_here(body: PinAction):
    return sitemap.not_here(body.pin_id, body.place, body.role or "map-user").model_dump()


@router.post("/found")
def found(body: PinAction):
    return sitemap.found(body.pin_id, body.place or "", body.role or "map-user").model_dump()


@router.post("/light")
def light(body: PinAction):
    return T.call("locate", {"carton_code": body.pin_id}).model_dump()
