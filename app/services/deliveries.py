"""Delivery status, proof-of-delivery count from phone/glasses codes, damage reports (§10)."""
from __future__ import annotations

import time
from typing import Any

from sqlmodel import select

from app import clock
from app.alerts import service as alerts
from app.db import session, write_lock
from app.envelope import Envelope, env
from app.models import Carton, Delivery, DeliveryBooking, DeliveryIssue, ProofClip, PurchaseOrder, Sighting
from app.rules.cartons import carton_sources
from app.services import lastmile


def _short(code: str) -> str:
    return code.split(":")[-1]


def _norm_code(c: str) -> str:
    c = c.strip().upper()
    return c if c.startswith("KYC1:") else f"KYC1:{c}"


def get_delivery(delivery_id: str) -> tuple[Delivery | None, DeliveryBooking | None, list[Carton]]:
    with session() as s:
        d = s.get(Delivery, delivery_id)
        b = s.exec(select(DeliveryBooking).where(DeliveryBooking.delivery_id == delivery_id)).first()
        cs = list(s.exec(select(Carton).where(Carton.delivery_id == delivery_id)).all())
    return d, b, cs


def _po_sources(d: Delivery) -> list[dict[str, Any]]:
    out = []
    with session() as s:
        for po_id in d.po_ids:
            po = s.get(PurchaseOrder, po_id)
            for ln in (po.lines if po else []):
                out.append({"type": "po_line", "id": f"{po.po_number}#{ln['line']}",
                            "ref": f"{ln['part_number']} {ln['description']} x{ln['qty']}"})
    return out


def status(delivery_id: str) -> Envelope:
    t0 = time.perf_counter()
    d, b, cs = get_delivery(delivery_id.upper())
    if d is None:
        return env("unmatched", f"No delivery {delivery_id} in the records.", confidence=0.0,
                   human_action="Check the delivery id (e.g. DEL-2211).", data={}, started=t0)
    with session() as s:
        clips = list(s.exec(select(ProofClip).where(ProofClip.delivery_id == d.id)).all())
        issues = list(s.exec(select(DeliveryIssue).where(DeliveryIssue.delivery_id == d.id)).all())
    pod = {}
    for clip in clips:
        for item in clip.codes:
            pod.setdefault(item["code"], {"offset_s": item.get("offset_s"), "clip": clip.path, "clip_id": clip.id})
    expected = [c.label_code for c in cs]
    seen = [c for c in expected if c in pod]
    missing = [c for c in expected if c not in pod] if clips else []
    srcs = [{"type": "booking", "id": d.id, "ref": f"Last Mile calendar (mock) {b.id}"} if b else
            {"type": "delivery", "id": d.id, "ref": "delivery record (mock Kaya)"}] + _po_sources(d)
    for code in seen:
        srcs.append({"type": "video", "id": pod[code]["clip"] or f"clip-{pod[code]['clip_id']}",
                     "offset_s": pod[code]["offset_s"], "ref": f"{_short(code)} seen"})
    bst = b.status if b else d.status if d.status == "in_stock" else "unknown"
    data = {"delivery_id": d.id, "event": d.event_name, "booking_status": bst,
            "slot": f"{clock.hhmm(b.slot_start)}-{clock.hhmm(b.slot_end)}" if b else None,
            "expected_gate": b.expected_gate_id if b else None, "arrived_at": clock.iso(b.arrived_at) if b else None,
            "arrived_gate": b.arrived_gate_id if b else None, "match_confidence": b.match_confidence if b else None,
            "expected": [_short(c) for c in expected], "seen": [_short(c) for c in seen],
            "missing": [_short(c) for c in missing],
            "seen_offsets": {_short(c): pod[c]["offset_s"] for c in seen},
            "cartons": [{"code": _short(c.label_code), "item": c.item_name, "status": c.status,
                         "dest": c.dest_shelf_id, "last_seen": clock.iso(c.last_seen_at)} for c in cs],
            "issues": [i.model_dump(mode="json") for i in issues]}
    if bst in ("scheduled", "pending_confirm"):
        ans = f"{d.id} has not arrived yet; slot {data['slot']} at {b.expected_gate_id}."
    elif bst == "in_stock":
        stored = sum(c.status == "stored" for c in cs)
        ans = f"{d.id} was received before today; {stored} of {len(cs)} cartons are stored on their shelf."
    elif bst == "not_arrived":
        ans = f"{d.id} has not arrived. Its slot {data['slot']} at {b.expected_gate_id} has passed."
    elif bst == "cannot_determine":
        return env("needs_human", f"Cannot determine whether {d.id} arrived: the gate camera was offline.",
                   confidence=0.3, data=data, sources=srcs, started=t0,
                   human_action=f"Receiver: ask the {b.expected_gate_id} gate whether {d.id} came in.")
    else:
        ans = f"{d.id} {bst.replace('_', ' ')} at {clock.hhmm(b.arrived_at) if b and b.arrived_at else '--:--'}"
        if clips:
            ans += f"; POD counted {len(seen)} of {len(expected)}"
            ans += f", missing {', '.join(_short(c) for c in missing)}." if missing else "."
        else:
            ans += f" with {len(expected)} cartons expected; not counted yet."
    return env("ok", ans, data=data, confidence=0.95 if not b or b.match_confidence is None else b.match_confidence,
               sources=srcs, started=t0)


def pod_from_codes(delivery_id: str, codes: list[dict[str, Any]], clip_path: str | None = None,
                   source: str = "phone", actor: str = "RCV-01", confidence: float = 0.95,
                   factors: dict[str, Any] | None = None, models: list[str] | None = None) -> Envelope:
    """codes: [{code, offset_s}] decoded on the phone (or by the offline harness for POV clips)."""
    t0 = time.perf_counter()
    d, b, cs = get_delivery(delivery_id.upper())
    if d is None:
        return env("unmatched", f"No delivery {delivery_id}.", confidence=0.0, human_action="Pick the right booking.")
    uniq: dict[str, float | None] = {}
    for item in codes:
        code = _norm_code(item["code"])
        uniq.setdefault(code, item.get("offset_s"))
    with write_lock, session() as s:
        clip = ProofClip(delivery_id=d.id, path=clip_path, source=source,
                         codes=[{"code": k, "offset_s": v} for k, v in uniq.items()], created_at=clock.now())
        s.add(clip)
        s.commit()
        s.refresh(clip)
    expected = {c.label_code: c for c in cs}
    seen = [c for c in expected if c in uniq]
    missing = [c for c in expected if c not in uniq]
    wrong = [c for c in uniq if c not in expected]
    # sightings for seen cartons (source phone/glasses), pointing at the clip offset
    with write_lock, session() as s:
        for code in seen:
            c = expected[code]
            s.add(Sighting(carton_id=c.id, camera_id="POV", source=source, level=0, seen_at=clock.now(),
                           video_offset_s=uniq[code], read_count=1))
        s.commit()
    clip_id = clip_path or f"proof-clip-{clip.id}"
    srcs = [{"type": "booking", "id": d.id, "ref": "Last Mile calendar (mock)"}] + _po_sources(d)
    srcs += [{"type": "video", "id": clip_id, "offset_s": uniq[c], "ref": f"{_short(c)} seen"} for c in seen]
    data = {"delivery_id": d.id, "expected": len(expected), "seen": [_short(c) for c in seen],
            "missing": [_short(c) for c in missing], "not_on_delivery": [_short(c) for c in wrong],
            "offsets": {_short(c): uniq[c] for c in seen}, "clip": clip_id}
    ans = f"Expected {len(expected)}, seen {len(seen)}" + (f", missing {', '.join(_short(c) for c in missing)}" if missing else "")
    ans += (f"; not on this delivery: {', '.join(_short(c) for c in wrong)}" if wrong else "") + "."
    e = env("ok", ans, data=data, confidence=confidence if len(seen) else 0.6, factors=factors, sources=srcs, started=t0,
            models=models or ["BarcodeDetector/jsQR (on phone)" if source != "harness" else "wechat_qrcode"])
    if missing or wrong:
        miss_items = [{"code": _short(c), "item": expected[c].item_name, "po_line": f"{expected[c].po_number}#{expected[c].po_line}"}
                      for c in missing]
        with write_lock, session() as s:
            last = s.exec(select(DeliveryIssue).where(DeliveryIssue.delivery_id == d.id).order_by(DeliveryIssue.id.desc())).first()
            same = last and last.source == "system" and last.missing_items == miss_items and [w["code"] for w in last.wrong_items] == [_short(c) for c in wrong]
            if not same:  # counting again with the same result is not a second problem
                s.add(DeliveryIssue(delivery_id=d.id, missing_items=miss_items,
                                    wrong_items=[{"code": _short(c)} for c in wrong],
                                    evidence=[{"type": "video", "clip": clip_id, "codes": data["offsets"]}],
                                    created_at=clock.now(), source="system"))
            s.commit()
        if missing:
            msg = f"{d.id} short: expected {len(expected)}, counted {len(seen)}. Missing " + ", ".join(
                f"{i['code']} ({i['item']})" for i in miss_items) + "."
            alerts.raise_alert("short_delivery", msg, envelope=e, booking_id=b.id if b else None,
                               dedup_key=f"short_delivery:{d.id}", zone_ids=["Z-GATE"])
            lastmile.update_booking(b.id, exception=msg) if b else None
    with write_lock, session() as s:
        if b:
            bk = s.get(DeliveryBooking, b.id)
            bk.status = "unloading" if bk.status in ("arrived", "early") else bk.status
            s.add(bk)
        for code in seen:
            c = s.get(Carton, expected[code].id)
            if c.status == "expected":
                c.status, c.received_at = "received", clock.now()
            s.add(c)
        s.commit()
    return e


def confirm_receipt(delivery_id: str, actor: str, with_exceptions: bool) -> Envelope:
    d, b, cs = get_delivery(delivery_id.upper())
    if not d or not b:
        return env("unmatched", f"No booking for {delivery_id}.", confidence=0.0, human_action="Pick the right booking.")
    with write_lock, session() as s:
        bk = s.get(DeliveryBooking, b.id)
        bk.received_at = clock.now()
        bk.status = "completed" if bk.exited_at else "unloading"
        dd = s.get(Delivery, d.id)
        dd.status = "received_with_exceptions" if with_exceptions else "received"
        s.add(bk)
        s.add(dd)
        s.commit()
    lastmile.update_booking(b.id, status=dd.status)
    return env("ok", f"{d.id} receipt confirmed by {actor}{' with exceptions' if with_exceptions else ''}.",
               confidence=1.0, data={"delivery_id": d.id, "status": dd.status},
               sources=[{"type": "booking", "id": d.id, "ref": "Last Mile calendar (mock)"},
                        {"type": "human", "id": actor, "ref": "receipt confirmation"}])


def report_damage(carton_code: str, note: str, photo_path: str | None, actor: str, confirm: bool,
                  origin: str = "phone") -> Envelope:
    code = _norm_code(carton_code)
    with session() as s:
        c = s.exec(select(Carton).where(Carton.label_code == code)).first()
    if c is None:
        return env("unmatched", f"Carton {carton_code} is not in any delivery.", confidence=0.0,
                   human_action="Scan the carton label again or pick it from the list.", data={})
    srcs = carton_sources(c) + ([{"type": "photo", "id": photo_path, "ref": "damage photo (box only)",
                                  "snapshot_url": f"/proof/{photo_path}"}] if photo_path else [])
    if not confirm:
        return env("needs_human", f"Report {_short(code)} ({c.item_name}) as damaged: '{note}'? Call again with confirm=true.",
                   confidence=1.0, data={"needs_confirmation": True, "carton": _short(code)}, sources=srcs,
                   human_action="Confirm the damage report.")
    with write_lock, session() as s:
        issue = DeliveryIssue(delivery_id=c.delivery_id, damaged_items=[{"code": _short(code), "item": c.item_name,
                                                                         "note": note, "photo": photo_path}],
                              evidence=[{"type": "photo", "path": photo_path, "by": actor}],
                              created_at=clock.now(), source="supervisor" if origin == "supervisor" else "system")
        s.add(issue)
        s.commit()
        s.refresh(issue)
    msg = f"{_short(code)} ({c.item_name}, {c.delivery_id}) reported damaged: {note}"
    e = env("ok", msg, confidence=1.0, data={"issue_id": issue.id, "carton": _short(code), "delivery_id": c.delivery_id},
            sources=srcs + [{"type": "delivery_issue", "id": f"ISSUE-{issue.id}", "ref": "delivery_issues"}])
    alerts.raise_alert("damaged", msg, envelope=e, carton_id=c.id, zone_ids=["Z-GATE"], created_by=actor,
                       origin=origin if origin in ("phone", "supervisor") else "phone",
                       snapshot_path=None)
    return e


def expected_arrivals(gate_id: str | None = None) -> Envelope:
    t0 = time.perf_counter()
    with session() as s:
        rows = list(s.exec(select(DeliveryBooking).order_by(DeliveryBooking.slot_start)).all())
    if gate_id:
        g = gate_id.upper().replace(" ", "-")
        if not g.startswith("GATE-"):
            g = f"GATE-{g}"
        rows = [b for b in rows if b.expected_gate_id == g or b.arrived_gate_id == g]
    data = {"bookings": [{"booking_id": b.id, "delivery_id": b.delivery_id, "carrier": b.carrier,
                          "slot_start": clock.iso(b.slot_start), "slot_end": clock.iso(b.slot_end),
                          "gate": b.expected_gate_id, "status": b.status, "cargo": b.cargo_summary,
                          "needs_crane": b.needs_crane, "needs_hoist": b.needs_hoist,
                          "arrived_at": clock.iso(b.arrived_at), "arrived_gate": b.arrived_gate_id,
                          "match_confidence": b.match_confidence,
                          "plate_crop_url": f"/snapshots/{b.plate_crop_path}" if b.plate_crop_path else None}
                         for b in rows]}
    srcs = [{"type": "booking", "id": b.delivery_id, "ref": f"Last Mile calendar (mock) {clock.hhmm(b.slot_start)}-"
                                                            f"{clock.hhmm(b.slot_end)} {b.expected_gate_id}"} for b in rows]
    ans = "; ".join(f"{b.delivery_id} {clock.hhmm(b.slot_start)} {b.expected_gate_id} ({b.status})" for b in rows) or "No bookings."
    return env("ok" if rows else "unmatched", ans, data=data, confidence=1.0 if rows else 0.0, sources=srcs, started=t0,
               human_action=None if rows else "No bookings found for that gate/date.")
