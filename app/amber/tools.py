"""The tool layer shared by the MCP server, the REST API and Amber's LLM providers.
Every tool returns an Envelope (§2)."""
from __future__ import annotations

import re
import time
from typing import Any, Callable

from app.envelope import Envelope, env
from app.rules import vehicles as vehicle_rules
from app.services import deliveries, equipment, evidence, find, supervisors, vehicles


def expected_arrivals(date: str | None = None, gate_id: str | None = None) -> Envelope:
    """Today's delivery bookings (optionally for one gate) with slot, gate, status and cargo."""
    return deliveries.expected_arrivals(gate_id)


def vehicle_status(delivery_id_or_plate: str) -> Envelope:
    """Has a delivery / plate arrived? Status, gate, arrival time and match evidence."""
    return vehicles.vehicle_status(delivery_id_or_plate)


def confirm_vehicle_match(read_id: int, delivery_id: str, confirm: bool = False, actor: str = "amber") -> Envelope:
    """Confirm (or reject) a needs_human plate match. Two-step: call first without confirm=true."""
    if not confirm:
        return env("needs_human", f"Confirm that vehicle read VR-{read_id} is {delivery_id}? Call again with confirm=true.",
                   confidence=1.0, data={"needs_confirmation": True, "read_id": read_id, "delivery_id": delivery_id},
                   human_action="A person must confirm the plate/pass match.",
                   sources=[{"type": "vehicle_read", "id": f"VR-{read_id}"}])
    return vehicle_rules.confirm_match(int(read_id), delivery_id.upper(), True, actor)


SHELF_Q = re.compile(r"\b(shelf|rack|bay)\s*[a-dg]\d\b|\bl\d-[a-dg]\d\b|^\s*[a-dg]\d\s*$", re.I)


def find_material(query: str) -> Envelope:
    """Find material by carton code, part number, item name or PO: destination, last seen, location confidence.
    Also answers 'what's on shelf B3' (shelf contents) and equipment names like 'the chiller' (where it was seen)."""
    e = find.find_material(query)
    if e.status != "unmatched":
        return e
    from app.amber import actions as A

    m = SHELF_Q.search(query or "") and re.search(r"([a-dg]\d)\b", query, re.I)
    if m:  # a shelf, not an item: say what was last seen there
        s = A.search_everything(f"what's on shelf {m.group(1).upper()}")
        if s.status != "unmatched":
            return s
    _, equip, _ = A._resolve_item(query)
    if equip:  # OFCI equipment is not a carton: report where its tag was seen (map button, no screen change)
        from app.services import sitemap

        s = sitemap.show(query)
        if s.status != "unmatched":
            s.data.pop("ui_action", None)
            return s
    return e


def where_does_this_go(carton_code: str) -> Envelope:
    """Destination floor/shelf for a carton code (e.g. BV2401 or KYC1:BV2401)."""
    return find.where_does_this_go(carton_code)


def locate(carton_code: str) -> Envelope:
    """Blink the shelf light where a carton is (or should be) and pulse the virtual shelf grid."""
    return find.locate(carton_code)


def delivery_status(delivery_id: str) -> Envelope:
    """Expected vs seen vs missing cartons for a delivery, with proof-of-delivery video offsets."""
    return deliveries.status(delivery_id)


def report_damage(carton_code: str, note: str, confirm: bool = False, actor: str = "amber") -> Envelope:
    """Report a damaged carton (creates a delivery issue). Two-step: call first without confirm=true."""
    return deliveries.report_damage(carton_code, note, None, actor, confirm, origin="phone")


def verify_equipment(serial_or_tag: str, room_code: str | None = None, serial: str | None = None,
                     image_path: str | None = None) -> Envelope:
    """OFCI check: match a serial (or tag + read serial) to the register; with room_code, check the install room."""
    if image_path:
        import cv2

        img = cv2.imread(image_path)
        if img is None:
            return env("error", f"Cannot open image {image_path}.", confidence=0.0)
        return equipment.verify_photo(img, serial_or_tag, None, actor="amber")
    if room_code:
        return equipment.room_check(serial_or_tag, room_code, actor="amber")
    e = equipment.find(serial_or_tag)
    if e and serial:
        return equipment.verify_serial(serial_or_tag, serial, actor="amber")
    if e:  # read-only lookup: never records a receipt from a question
        is_serial = serial_or_tag.replace("-", "").upper() == e.expected_serial.replace("-", "").upper()
        recv = (f" Received serial {e.received_serial} ({'matches' if e.status != 'serial_mismatch' else 'MISMATCH'})."
                if e.received_serial else " Not verified at receipt yet.")
        lead = f"{serial_or_tag} is the registered serial of {e.tag}." if is_serial else f"{e.tag}:"
        return env("ok", f"{lead} Expected serial {e.expected_serial}, model {e.expected_model}, install room "
                         f"{e.install_room_id}; status {e.status}.{recv}", confidence=1.0,
                   data=e.model_dump(mode="json"), sources=equipment.sources(e))
    return env("unmatched", f"'{serial_or_tag}' is not in the OFCI register.", confidence=0.0,
               human_action="Check the serial/tag against the nameplate and the OFCI register.",
               data={"key": serial_or_tag})


def list_open_alerts(zone_id: str | None = None, type: str | None = None) -> Envelope:
    """Open alerts (optionally for a zone like Z-L2 or a type like wrong_floor) with routing and ack state."""
    return supervisors.list_open(zone_id, type)


def post_supervisor_alert(role_id: str, zone_id: str, type: str, note: str, confirm: bool = False) -> Envelope:
    """Post an alert on behalf of a supervisor role (marked human-reported). Two-step: confirm=true to post."""
    return supervisors.post(role_id, zone_id, type, note, confirm=confirm, via="amber")


def evidence_pack(delivery_id: str) -> Envelope:
    """Build a delivery evidence bundle (ZIP + PDF) and return its URL."""
    return evidence.evidence_pack(delivery_id)


from app.amber import actions as A  # noqa: E402
from app.amber import search as S  # noqa: E402
from app.amber.packs import investigations as INV  # noqa: E402

# the 12 original tools (MCP contract) + app actions and vague-question tools (Phase 3)
CORE = (expected_arrivals, vehicle_status, confirm_vehicle_match, find_material, where_does_this_go, locate,
        delivery_status, report_damage, verify_equipment, list_open_alerts, post_supervisor_alert, evidence_pack)
EXTRA = (A.open_camera, A.play_clip, A.camera_control, A.filter_view, A.show_on_map, A.notify_role, A.request_move,
         A.flag_instruction, A.record_instruction,
         A.search_everything, A.site_summary, A.explain_alert, A.item_history, S.find_item,
         # Investigation Pack (docs/prd_investigation_pack.md): read-only, parallel workers
         INV.investigate_lost_box, INV.floor_stock_check, INV.delivery_dispute)
PACK_TOOLS = ("investigate_lost_box", "floor_stock_check", "delivery_dispute")
TOOLS: dict[str, Callable[..., Envelope]] = {f.__name__: f for f in (*CORE, *EXTRA)}
WRITE_TOOLS = ("report_damage", "post_supervisor_alert", "confirm_vehicle_match", "notify_role", "request_move",
               "flag_instruction")
UI_ONLY = ("camera_control", "filter_view")  # need a screen: not offered over MCP

# Parameter specs: type ("string" | "integer" | "number" | "boolean" | "object"), "?" = optional, then a hint.
PARAMS: dict[str, dict[str, tuple[str, str]]] = {
    "expected_arrivals": {"date": ("string?", "Day, default today"), "gate_id": ("string?", "GATE-1 or GATE-2")},
    "vehicle_status": {"delivery_id_or_plate": ("string", "Delivery id (DEL-2211) or plate (KY01AB1234)")},
    "confirm_vehicle_match": {"read_id": ("integer", "Vehicle read id"), "delivery_id": ("string", "DEL-xxxx"),
                              "confirm": ("boolean?", "Always false from chat")},
    "find_material": {"query": ("string", "Carton code, part number, item name or PO, e.g. 'AHU-3 dampers'")},
    "where_does_this_go": {"carton_code": ("string", "Carton code, e.g. BV2401")},
    "locate": {"carton_code": ("string", "Carton code or item words; blinks that shelf's light")},
    "delivery_status": {"delivery_id": ("string", "DEL-xxxx")},
    "report_damage": {"carton_code": ("string", "Carton code"), "note": ("string", "What is damaged"),
                      "confirm": ("boolean?", "Always false from chat")},
    "verify_equipment": {"serial_or_tag": ("string", "Equipment tag (CH-2, SWGR-A) or serial"),
                         "room_code": ("string?", "Only when a person reports where it is installed"),
                         "serial": ("string?", "Serial read off the nameplate"), "image_path": ("string?", "Server file")},
    "list_open_alerts": {"zone_id": ("string?", "Z-GATE, Z-L1..Z-L4"), "type": ("string?", "e.g. wrong_floor")},
    "post_supervisor_alert": {"role_id": ("string", "SUP-L2 etc."), "zone_id": ("string", "Z-L2 etc."),
                              "type": ("string", "Report type"), "note": ("string", "What was seen"),
                              "confirm": ("boolean?", "Always false from chat")},
    "evidence_pack": {"delivery_id": ("string", "DEL-xxxx")},
    "open_camera": {"camera": ("string", "Camera words as said: 'cctv 2', 'hoist cam', 'south gate', or 'this'")},
    "play_clip": {"camera": ("string?", "Camera words, if said"), "time": ("string?", "Site time as said, e.g. '2:30'"),
                  "offset_s": ("number?", "Seconds into that camera's clip"),
                  "what": ("string?", "What to replay: 'truck', 'ball valves'")},
    "camera_control": {"camera": ("string", "Camera words or 'all'"), "action": ("string", "play | pause | replay")},
    "filter_view": {"tab": ("string", "alerts | deliveries | map | live | gates | cartons | equipment | find"),
                    "filters": ("object?", "{level: 3, type: 'wrong_floor', status: 'Wrong floor', query: 'valves'}")},
    "show_on_map": {"item": ("string", "Item words, carton code or place")},
    "notify_role": {"role": ("string", "Who: 'L3 supervisor', 'gate supervisor', 'logistics lead'"),
                    "message": ("string", "The message, in the person's words"),
                    "confirm": ("boolean?", "Always false from chat; the person taps Confirm")},
    "request_move": {"carton": ("string", "Box code as said, e.g. BV2401 or 'B V 2 4 0 1'"),
                     "shelf": ("string", "Target shelf as said, e.g. L2-B3 or 'L 2 B 3'"),
                     "confirm": ("boolean?", "Always false from chat; the person taps Confirm")},
    "flag_instruction": {"text": ("string", "The instruction, in the person's words"),
                         "to": ("string?", "Who, only if said: 'L3 supervisor', 'SUP-L2'"),
                         "confirm": ("boolean?", "Always false from chat; the person taps Confirm")},
    "record_instruction": {"to": ("string?", "Who it is for, only if said: 'L2 supervisor'")},
    "search_everything": {"query": ("string", "The person's words")},
    "site_summary": {"level": ("integer?", "0 = gates, 1-4 = level; omit for the whole site")},
    "explain_alert": {"id": ("string?", "Alert number; omit for the alert selected on screen")},
    "item_history": {"item": ("string", "Item words or carton code")},
    "find_item": {"item": ("string", "Item words or carton code, e.g. 'AHU-3 damper kit'"),
                  "max_cameras": ("integer?", "Cameras to check live (default 2)"),
                  "budget_s": ("number?", "Seconds allowed for live checks (default 3)")},
    "investigate_lost_box": {"item": ("string", "Box code or item words, e.g. DM0401 or 'AHU-3 damper kit'"),
                             "since": ("string?", "Start of the window if said, e.g. '10:00'"),
                             "until": ("string?", "End of the window if said"),
                             "max_cameras": ("integer?", "Cameras to scan (default 4, max 8)"),
                             "budget_s": ("number?", "Seconds allowed (default 20, max 60)")},
    "floor_stock_check": {"level": ("integer?", "0 = ground, 1-4 = level; omit for every floor"),
                          "stale_hours": ("number?", "Hours unseen before a box counts as 'not seen lately' (default 24)")},
    "delivery_dispute": {"delivery_id": ("string", "DEL-xxxx"),
                         "claimed_count": ("integer?", "How many boxes the supplier says it delivered"),
                         "claimed_codes": ("string?", "Box codes the supplier lists, comma separated")},
}
SCHEMAS: dict[str, dict[str, Any]] = {n: {k: v[0] for k, v in p.items()} for n, p in PARAMS.items()}
ENUMS = {("camera_control", "action"): ["play", "pause", "replay"],
         ("filter_view", "tab"): ["alerts", "deliveries", "map", "live", "gates", "cartons", "equipment", "find"]}


def call(name: str, args: dict[str, Any]) -> Envelope:
    t0 = time.perf_counter()
    fn = TOOLS.get(name)
    if fn is None:
        return env("error", f"Unknown tool {name}.", confidence=0.0)
    try:
        e = fn(**args)
    except TypeError as ex:
        return env("error", f"Bad arguments for {name}: {ex}", confidence=0.0)
    except Exception as ex:  # noqa: BLE001  (a tool bug must not kill the chat turn)
        import logging

        logging.getLogger("amber").exception("tool %s failed", name)
        return env("error", f"{name} failed: {type(ex).__name__}.", confidence=0.0)
    if not e.model_info.latency_ms:
        e.model_info.latency_ms = round((time.perf_counter() - t0) * 1000, 2)
    e.data.setdefault("_tool", name)  # chat bookkeeping (MCP tools call the functions directly, not call())
    if name in WRITE_TOOLS and e.data.get("needs_confirmation") and "confirm_call" not in e.data:
        e.data["confirm_call"] = {"tool": name, "args": {**{k: v for k, v in args.items() if k != "actor"}, "confirm": True}}
    return e


def json_schema(name: str, hints: bool = False) -> dict[str, Any]:
    props, req = {}, []
    for k, (v, hint) in PARAMS[name].items():
        t = v.rstrip("?")
        props[k] = {"type": t}
        if hints:
            props[k]["description"] = hint
            if (name, k) in ENUMS:
                props[k]["enum"] = ENUMS[(name, k)]
        if not v.endswith("?"):
            req.append(k)
    return {"type": "object", "properties": props, "required": req}
