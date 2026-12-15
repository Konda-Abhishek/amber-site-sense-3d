"""Who gets which alert (§9.1). Roles only — never people."""
from __future__ import annotations

from sqlmodel import select

from app.db import session
from app.models import Supervisor
from app.settings import zones_cfg

SEVERITY = {
    "vehicle_arrived": "info", "vehicle_wrong_gate": "warning", "vehicle_early": "info",
    "vehicle_not_arrived": "warning", "vehicle_cannot_determine": "warning", "unexpected_vehicle": "warning",
    "vehicle_needs_confirm": "warning", "left_without_unloading": "warning", "wrong_floor": "warning",
    "wrong_shelf": "warning", "carton_not_arrived": "warning", "short_delivery": "warning", "damaged": "warning",
    "count_mismatch": "info", "unidentified_object": "info", "serial_mismatch": "warning",
    "wrong_room": "critical", "slot_conflict": "warning", "supervisor_report": "warning",
    "put_away_confirmed": "info", "carton_cannot_determine": "info",
    "amber_message": "warning", "item_not_here": "info", "move_request": "warning", "instruction": "warning",
}


def zone_for_level(level: int | None) -> str | None:
    if level is None:
        return None
    return zones_cfg()["level_zone"].get(level) or zones_cfg()["level_zone"].get(str(level))


def zone_for_gate(gate_id: str | None) -> str | None:
    return zones_cfg()["gate_zone"].get(gate_id) if gate_id else None


def _sups() -> list[Supervisor]:
    with session() as s:
        return list(s.exec(select(Supervisor)).all())


def primary_for_zone(zone_id: str | None) -> str | None:
    if not zone_id:
        return None
    sups = _sups()
    by_id = {x.id: x for x in sups}
    for sup in sups:
        if zone_id in (sup.zone_ids or []) and sup.escalation_level == "supervisor" and not sup.id.startswith("RCV"):
            return on_shift_or_backup(sup.id, by_id)
    return None


def on_shift_or_backup(role_id: str, by_id: dict[str, Supervisor] | None = None) -> str:
    by_id = by_id or {x.id: x for x in _sups()}
    seen: set[str] = set()
    cur = role_id
    while cur and cur not in seen:
        seen.add(cur)
        sup = by_id.get(cur)
        if sup is None or sup.on_shift:
            return cur
        cur = sup.backup_id or ""
    return zones_cfg()["lead_role"]


def route(alert_type: str, *, zone_ids: list[str | None] = (), extra_roles: list[str] = ()) -> list[str]:
    z = zones_cfg()
    lead, pm, rcv = z["lead_role"], z["pm_role"], z["receiver_role"]
    roles: list[str | None] = []
    gate_sup = primary_for_zone("Z-GATE")
    if alert_type in ("vehicle_not_arrived", "vehicle_cannot_determine"):
        roles += [lead, rcv]
    elif alert_type in ("short_delivery", "damaged", "serial_mismatch"):
        roles += [gate_sup, lead, pm]
    elif alert_type == "wrong_room":
        roles += [primary_for_zone(zid) for zid in zone_ids] + [pm]
    elif alert_type == "slot_conflict":
        roles += [gate_sup, lead]
    else:
        roles += [primary_for_zone(zid) for zid in zone_ids]
    roles += list(extra_roles)
    out: list[str] = []
    for r in roles:
        if r and r not in out:
            out.append(on_shift_or_backup(r))
    if not out:
        out = [lead]
    return list(dict.fromkeys(out))
