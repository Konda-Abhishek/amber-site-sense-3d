"""Goods page: which goods are in place, which are not, what needs attention and which packages nobody can identify.

Two sources, always marked on each row:
  * `site`: the tracked boxes and equipment in the database, with the same status the maps show (read only);
  * `demo`: data/goods_demo.json, made-up warehouse situations the sample project does not have.
"""
from __future__ import annotations

import json
from datetime import timedelta
from typing import Any

from sqlmodel import select

from app import clock
from app import display as dsp
from app.alerts.service import open_alerts
from app.db import session
from app.models import Carton, DeliveryIssue, Equipment, PurchaseOrder, UnknownCode
from app.services import bim
from app.settings import DATA
from app.vision import crops

GROUPS = {"problem": "Needs attention", "not_placed": "Not placed yet", "placed": "Placed", "out": "Issued or installed",
          "unknown": "Unknown packages"}
# status -> (group, plain words)
STATUS = {
    "stored": ("placed", "Placed"), "in_place": ("placed", "Placed"),
    "due": ("not_placed", "Not arrived yet"), "backorder": ("not_placed", "Back-ordered"),
    "receiving": ("not_placed", "Being received"), "inspection": ("not_placed", "Being inspected"),
    "staged": ("not_placed", "Waiting for put-away"), "moving": ("not_placed", "On the way"),
    "overflow": ("not_placed", "No space on shelf"),
    "misplaced": ("problem", "Wrong place"), "missing": ("problem", "Missing"), "damaged": ("problem", "Damaged"),
    "expired": ("problem", "Expired"), "paperwork": ("problem", "Papers missing"), "short": ("problem", "Short delivery"),
    "return": ("problem", "Going back"),
    "issued": ("out", "Issued to crew"), "installed": ("out", "Installed"),
}


def _row(id_: str, item: str, pieces: int, status: str, source: str, **kw: Any) -> dict[str, Any]:
    group, word = STATUS[status]
    return {"id": id_, "item": item, "pieces": pieces, "status": status, "status_word": kw.pop("word", None) or word,
            "group": group, "source": source, **kw}


def _site_rows() -> list[dict[str, Any]]:
    with session() as s:
        cartons = {c.label_code.split(":")[-1]: c for c in s.exec(select(Carton)).all()}
        equipment = {e.tag: e for e in s.exec(select(Equipment)).all()}
        suppliers = {p.po_number: dsp.supplier(p) for p in s.exec(select(PurchaseOrder)).all()}
        issues = list(s.exec(select(DeliveryIssue).order_by(DeliveryIssue.id)).all())
    latest = {i.delivery_id: i for i in issues if i.missing_items}  # the newest count of each delivery
    missing = {m.get("code") for i in latest.values() for m in i.missing_items}
    out = []
    for p in bim.pins():
        rec = cartons.get(p["id"]) or equipment.get(p["id"])
        if rec is None:
            continue
        goes = p.get("should_be") or ""
        where, nxt = p.get("place_name") or "", ""
        if p.get("misplaced"):
            st, nxt = "misplaced", f"Move it to {goes.replace(' (not on the map yet)', '')}."
        elif p.get("seen") and p["status"] == "ok":
            st = "stored" if isinstance(rec, Carton) else "in_place"
        elif p["id"] in missing:
            st, where, nxt = "missing", "Not found in the delivery count", "Ask the supplier or check the truck."
        elif p.get("seen") or getattr(rec, "received_at", None):
            st, nxt = "moving", f"Put it on {goes}."
            where = where or "On site, not seen on a floor yet"
        else:
            st, where, nxt = "due", "Not seen on site", "Wait for its delivery."
        word = p["status_word"] if st == "misplaced" else None
        out.append(_row(p["id"], p["title"], getattr(rec, "qty_in_carton", 1), st, "site", word=word, where=where,
                        goes_to=goes.replace(" (not on the map yet)", ""), supplier=suppliers.get(rec.po_number, ""),
                        seen_at=p.get("last_seen"), next_step=nxt, on_3d=bool(p.get("place"))))
    return out


def _site_unknown() -> list[dict[str, Any]]:
    out = []
    for a in open_alerts():
        if a.type != "unidentified_object" or ":replay:" in (a.dedup_key or ""):
            continue
        shelf = ((a.envelope or {}).get("data") or {}).get("shelf")
        out.append({"id": f"A{a.id}", "looks_like": "Box without a readable label", "size": "",
                    "where": dsp.place(shelf) if shelf else dsp.camera_place(a.camera_id or ""),
                    "seen_at": clock.iso(a.created_at), "label": "No label the camera could read",
                    "possible_match": "", "next_step": "Check the label by hand.", "source": "site",
                    "photo": crops.url(a.snapshot_path)})
    with session() as s:
        codes = list(s.exec(select(UnknownCode)).all())
    for u in codes:
        cam = u.camera_id or ""
        out.append({"id": f"C{u.id}", "looks_like": "Box with a code that is not in any order", "size": "",
                    "where": dsp.camera_place(cam) if cam else "", "seen_at": clock.iso(u.last_seen),
                    "label": f"Code {u.code.split(':')[-1]}", "possible_match": "",
                    "next_step": "Check it against the delivery paperwork.", "source": "site", "photo": None})
    return out


def _demo() -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    p = DATA / "goods_demo.json"
    if not p.exists():
        return [], []
    d, now = json.loads(p.read_text(encoding="utf-8")), clock.now()

    def at(r: dict[str, Any]) -> str | None:
        return clock.iso(now - timedelta(minutes=r["minutes_ago"])) if r["minutes_ago"] >= 0 else None

    rows = [_row(r["id"], r["item"], r["pieces"], r["status"], "demo", where=r["where"], goes_to=r["goes_to"],
                 supplier=r["supplier"], seen_at=at(r), next_step=r["next_step"], on_3d=False) for r in d["goods"]]
    unknown = [{k: r[k] for k in ("id", "looks_like", "size", "where", "label", "possible_match", "next_step")}
               | {"seen_at": at(r), "source": "demo", "photo": None} for r in d["unknown"]]
    return rows, unknown


def overview() -> dict[str, Any]:
    demo, demo_unknown = _demo()
    rows, unknown = _site_rows() + demo, _site_unknown() + demo_unknown
    order = list(GROUPS)
    rows.sort(key=lambda r: (order.index(r["group"]), r["source"] != "site", r["status_word"], r["item"], r["id"]))
    groups = []
    for g, name in GROUPS.items():
        mine = unknown if g == "unknown" else [r for r in rows if r["group"] == g]
        groups.append({"id": g, "name": name, "count": len(mine), "demo": sum(r["source"] == "demo" for r in mine)})
    return {"groups": groups, "goods": rows, "unknown": unknown, "now": clock.iso(clock.now())}
