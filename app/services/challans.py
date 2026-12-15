"""Delivery challans as proof: the scanned slip of each box, the delivery challan it came on, and whether the box is
where its challan says. Read only. What is written on the slips is in data/challans/challans.json."""
from __future__ import annotations

import json
from functools import lru_cache
from typing import Any

from sqlmodel import select

from app import display as dsp
from app.db import session
from app.models import Carton
from app.services import bim
from app.settings import DATA

FOLDER = DATA / "challans"


@lru_cache(maxsize=1)
def _written() -> dict[str, Any]:
    p = FOLDER / "challans.json"
    return json.loads(p.read_text(encoding="utf-8")) if p.exists() else {"delivery_challans": [], "boxes": {}}


def written(code: str) -> dict[str, Any] | None:
    """What the box challan and the main challan of one box say, or None."""
    w = _written()
    b = w["boxes"].get(code)
    return {"box": b, "main": next(d for d in w["delivery_challans"] if d["id"] == b["delivery_challan"])} if b else None


def _check(name: str, challan: Any, record: Any) -> dict[str, Any]:
    return {"name": name, "challan": challan, "record": record, "ok": str(challan) == str(record)}


def _verdict(pin: dict[str, Any], place_at: str | None) -> tuple[str, str]:
    """(status, sentence): where the box is, against where its challan says to put it."""
    says = dsp.place(place_at) if place_at else ""
    if not pin.get("seen"):
        return "info", "Not seen on a floor yet." + (f" The challan says {says}." if says else "")
    at = pin.get("place_name") or "an unknown place"
    if not place_at:
        return pin["status"], f"Last seen at {at}."
    if pin.get("place") == place_at:
        return "ok", f"It is on {says}, where the challan says."
    if pin.get("misplaced"):
        return "crit", f"It is at {at}, but the challan says {says}."
    return "info", f"Last seen at {at}. The challan says {says}."


def proof(item_id: str) -> dict[str, Any] | None:
    """Where the item is, its box challan and its delivery challan. None when there is no such item."""
    code = item_id.split(":")[-1].strip().upper()
    pin = next((p for p in bim.pins() if p["id"].upper() == code), None)
    if pin is None:
        return None
    w = _written()
    b = w["boxes"].get(code)
    status, text = _verdict(pin, b["place_at"] if b else None)
    out = {"id": pin["id"], "title": pin["title"], "status": status, "where": text,
           "place_name": pin.get("place_name") if pin.get("seen") else None, "last_seen_time": pin.get("last_seen_time"),
           "seen_by": pin.get("source"), "box_challan": None, "delivery_challan": None, "checks": []}
    if not b:
        return out
    with session() as s:
        c = s.exec(select(Carton).where(Carton.label_code == f"KYC1:{code}")).first()
    d = next(x for x in w["delivery_challans"] if x["id"] == b["delivery_challan"])
    out["box_challan"] = {"no": b["challan_no"], "image": f"/challans/boxes/{code}.jpg"}
    out["delivery_challan"] = {"no": d["challan_no"], "image": f"/challans/{d['image']}", "row": b["row"],
                               "serial": b["serial"], "boxes": d["boxes"], "sender": d["sender"], "date": d["date"],
                               "vehicle": d["vehicle"], "lr_no": d["lr_no"]}
    if c is not None:
        out["checks"] = [_check("Item", b["item"], c.item_name), _check("Part no", b["part_no"], c.part_number),
                         _check("Quantity", b["quantity"], c.qty_in_carton), _check("Order", b["po"], c.po_number),
                         _check("Delivery", b["delivery_id"], c.delivery_id),
                         _check("Place", dsp.place(b["place_at"]), out["place_name"] or "Not seen yet")]
    return out
