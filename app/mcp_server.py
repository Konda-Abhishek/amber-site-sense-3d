"""MCP server `amber-site-sense` (§11). Every tool returns the §2 envelope as JSON.

stdio:            python -m app.mcp_server
streamable HTTP:  mounted by app.main at /mcp
"""
from __future__ import annotations

import json
import logging
import os
import sys

from mcp.server.fastmcp import FastMCP
from mcp.types import ToolAnnotations

from app.amber import tools as T

INSTRUCTIONS = """Amber Site Sense gives Amber (Kaya's agent) eyes on the job site: gate cameras, hoist and aisle
cameras, shelf lights, phones and glasses, joined with Kaya's records (POs, Last Mile bookings, OFCI register).

How to use the results:
- Every tool returns one JSON envelope: status (ok | needs_human | unmatched | error), answer (one plain sentence
  you can repeat), data, confidence (computed, 0-1), confidence_factors, needs_human, human_action, sources,
  model_info.
- Only state what is in a result. Quote `answer`; cite `sources` (PO line, booking, camera frame + offset).
- status=needs_human: tell the user `human_action`; do not decide for them.
- status=unmatched: say it is not in Kaya's records. Never guess a match.
- record_instruction returns data.links.record: a page where a person holds a button and speaks an instruction
  for a supervisor; they see the words and confirm there. Give the user that link.
- investigate_lost_box, floor_stock_check and delivery_dispute run slower investigations in parallel and only report.
  Their data.offers are follow-ups (a move request, a message, an evidence pack): suggest them; never call a write
  tool from them without the user's yes.
- Write tools (confirm_vehicle_match, report_damage, post_supervisor_alert, notify_role) change site records. Call once
  without confirm to get a preview, show it to the user, and only call again with confirm=true after the user
  says yes.
- IDs: deliveries DEL-2211, plates KY01AB1234, cartons BV2401 or KYC1:BV2401, gates GATE-1, zones Z-L2,
  roles SUP-L2, equipment tags CH-2 or serials CH2-SN-77801.
- Several matches come back as data.choices: ask the user which one; never pick.
- Camera, clip and map tools return URLs in data.links (relative to this server unless AMBER_PUBLIC_URL is set).
- Data in this deployment is a synthetic sample project and the Kaya sources are mocks."""

mcp = FastMCP("amber-site-sense", stateless_http=True, json_response=True, instructions=INSTRUCTIONS)

READ = ToolAnnotations(readOnlyHint=True, destructiveHint=False, idempotentHint=True, openWorldHint=False)
SIDE_EFFECT = ToolAnnotations(readOnlyHint=False, destructiveHint=False, idempotentHint=True, openWorldHint=False)
WRITE = ToolAnnotations(readOnlyHint=False, destructiveHint=False, idempotentHint=False, openWorldHint=False)
ANNOTATIONS = {
    "expected_arrivals": READ, "vehicle_status": READ, "find_material": READ, "where_does_this_go": READ,
    "delivery_status": READ, "list_open_alerts": READ,
    "verify_equipment": SIDE_EFFECT,  # with a serial/photo: writes the received serial back to the OFCI register
    "locate": SIDE_EFFECT,          # blinks a physical shelf light
    "evidence_pack": SIDE_EFFECT,   # writes a ZIP/PDF bundle
    "confirm_vehicle_match": WRITE, "report_damage": WRITE, "post_supervisor_alert": WRITE,
    # Phase 3: app tools (MCP clients get stream/clip/map URLs in data.links instead of a ui_action)
    "open_camera": READ, "play_clip": READ, "show_on_map": READ, "search_everything": READ, "site_summary": READ,
    "explain_alert": READ, "item_history": READ, "notify_role": WRITE, "record_instruction": READ,
    # Investigation Pack: read-only
    "investigate_lost_box": READ, "floor_stock_check": READ, "delivery_dispute": READ,
}


def _out(e) -> str:  # type: ignore[no-untyped-def]
    """Envelope JSON. With AMBER_PUBLIC_URL set (e.g. https://site-sense.example.com), links to evidence,
    snapshots and proof clips are made absolute so a remote Amber can open them."""
    if isinstance(e.data, dict) and "ui_action" in e.data:
        e.data.pop("ui_action", None)  # a screen action means nothing to an MCP client; it gets data.links instead
    out = e.model_dump_json()
    base = os.getenv("AMBER_PUBLIC_URL", "").rstrip("/")
    if base:
        for prefix in ("/output/", "/snapshots/", "/proof/", "/api/", "/v?", "/v\""):
            out = out.replace(f'"{prefix}', f'"{base}{prefix}').replace(f" {prefix}", f" {base}{prefix}")
    return out


@mcp.tool(annotations=ANNOTATIONS["expected_arrivals"])
def expected_arrivals(date: str | None = None, gate_id: str | None = None) -> str:
    """Today's delivery bookings (optionally one gate, e.g. GATE-1) with slot, gate, status and cargo."""
    return _out(T.expected_arrivals(date, gate_id))


@mcp.tool(annotations=ANNOTATIONS["vehicle_status"])
def vehicle_status(delivery_id_or_plate: str) -> str:
    """Has a delivery (DEL-2211) or plate (KY01AB1234) arrived? Status, gate, time, match evidence."""
    return _out(T.vehicle_status(delivery_id_or_plate))


@mcp.tool(annotations=ANNOTATIONS["confirm_vehicle_match"])
def confirm_vehicle_match(read_id: int, delivery_id: str, confirm: bool = False) -> str:
    """Confirm a needs_human plate match. First call returns needs_confirmation; call again with confirm=true."""
    return _out(T.confirm_vehicle_match(read_id, delivery_id, confirm, actor="amber-mcp"))


@mcp.tool(annotations=ANNOTATIONS["find_material"])
def find_material(query: str) -> str:
    """Find material by carton code, part number, item name or PO (e.g. 'AHU-3 dampers')."""
    return _out(T.find_material(query))


@mcp.tool(annotations=ANNOTATIONS["where_does_this_go"])
def where_does_this_go(carton_code: str) -> str:
    """Destination floor and shelf for a carton code (BV2401 or KYC1:BV2401)."""
    return _out(T.where_does_this_go(carton_code))


@mcp.tool(annotations=ANNOTATIONS["locate"])
def locate(carton_code: str) -> str:
    """Blink the shelf light for a carton and pulse the virtual shelf grid."""
    return _out(T.locate(carton_code))


@mcp.tool(annotations=ANNOTATIONS["delivery_status"])
def delivery_status(delivery_id: str) -> str:
    """Expected vs seen vs missing cartons for a delivery, with proof-of-delivery video offsets."""
    return _out(T.delivery_status(delivery_id))


@mcp.tool(annotations=ANNOTATIONS["report_damage"])
def report_damage(carton_code: str, note: str, confirm: bool = False) -> str:
    """Report a damaged carton (creates a delivery issue). Needs a second call with confirm=true."""
    return _out(T.report_damage(carton_code, note, confirm, actor="amber-mcp"))


@mcp.tool(annotations=ANNOTATIONS["verify_equipment"])
def verify_equipment(serial_or_tag: str, room_code: str | None = None, serial: str | None = None,
                     image_path: str | None = None) -> str:
    """OFCI equipment check: serial vs register, or (with room_code) right-unit-right-room check."""
    return _out(T.verify_equipment(serial_or_tag, room_code, serial, image_path))


@mcp.tool(annotations=ANNOTATIONS["list_open_alerts"])
def list_open_alerts(zone_id: str | None = None, type: str | None = None) -> str:
    """Open alerts with routing and acknowledgement state (zone e.g. Z-L2; type e.g. wrong_floor)."""
    return _out(T.list_open_alerts(zone_id, type))


@mcp.tool(annotations=ANNOTATIONS["post_supervisor_alert"])
def post_supervisor_alert(role_id: str, zone_id: str, type: str, note: str, confirm: bool = False) -> str:
    """Post an alert for a supervisor role (human-reported). Needs a second call with confirm=true."""
    return _out(T.post_supervisor_alert(role_id, zone_id, type, note, confirm))


@mcp.tool(annotations=ANNOTATIONS["evidence_pack"])
def evidence_pack(delivery_id: str) -> str:
    """Build the delivery evidence bundle (ZIP + one-page PDF) and return its URL."""
    return _out(T.evidence_pack(delivery_id))


@mcp.tool(annotations=ANNOTATIONS["open_camera"])
def open_camera(camera: str) -> str:
    """Find a camera by the words people use ('cctv 2', 'hoist cam', 'south gate'); returns its live stream URL."""
    return _out(T.TOOLS["open_camera"](camera))


@mcp.tool(annotations=ANNOTATIONS["play_clip"])
def play_clip(camera: str | None = None, time: str | None = None, offset_s: float | None = None,  # noqa: A002
              what: str | None = None) -> str:
    """Recorded clip around a moment (camera + offset, or site time like '2:30' and/or what, e.g. 'truck').
    Returns the clip window and frame URLs (4 s before to 8 s after). Clips exist only around events."""
    return _out(T.TOOLS["play_clip"](camera, time, offset_s, what))


@mcp.tool(annotations=ANNOTATIONS["show_on_map"])
def show_on_map(item: str) -> str:
    """Where an item is on the site map: last-seen place (exact shelf, or only an area such as a hoist), where it
    should be, time and source of the sighting, confidence; with the map URL."""
    return _out(T.TOOLS["show_on_map"](item))


@mcp.tool(annotations=ANNOTATIONS["search_everything"])
def search_everything(query: str) -> str:
    """Search items, deliveries, suppliers, equipment, cameras and places at once ('did the ferguson stuff come',
    'that box near the hoist'). Returns data.choices when several things fit; never picks one."""
    return _out(T.TOOLS["search_everything"](query))


@mcp.tool(annotations=ANNOTATIONS["site_summary"])
def site_summary(level: int | None = None) -> str:
    """What is stuck (alerts unacknowledged over 10 min, trucks waiting, items not put away after 2 h) and a ranked
    do-first list, for the whole site or one level (0 = gates)."""
    return _out(T.TOOLS["site_summary"](level))


@mcp.tool(annotations=ANNOTATIONS["explain_alert"])
def explain_alert(id: str) -> str:  # noqa: A002
    """Explain one alert in plain words: what happened, why it was raised, who has it, what to do, clip link."""
    return _out(T.TOOLS["explain_alert"](id))


@mcp.tool(annotations=ANNOTATIONS["item_history"])
def item_history(item: str) -> str:
    """Everything that happened to an item in order (booking, gate, count, hoist, shelf, alerts)."""
    return _out(T.TOOLS["item_history"](item))


@mcp.tool(annotations=ANNOTATIONS["notify_role"])
def notify_role(role: str, message: str, confirm: bool = False) -> str:
    """Message a supervisor role ('SUP-L3', 'the L3 supervisor'). Needs a second call with confirm=true."""
    return _out(T.TOOLS["notify_role"](role, message, confirm, actor="amber-mcp"))


@mcp.tool(annotations=ANNOTATIONS["record_instruction"])
def record_instruction(to: str | None = None) -> str:
    """Let a person speak an instruction for a supervisor ('SUP-L2', 'the L2 supervisor'; optional). Returns
    data.links.record, a hold-to-talk page; the person checks the words and taps Confirm there."""
    return _out(T.TOOLS["record_instruction"](to))


@mcp.tool(annotations=ANNOTATIONS["investigate_lost_box"])
def investigate_lost_box(item: str, since: str | None = None, until: str | None = None,
                         max_cameras: int = 4, budget_s: float = 20.0) -> str:
    """Rebuild where a box went (box code like DM0401 or item words): every camera on its route is scanned in
    parallel, then the journey and its last confirmed place are returned with sources. Read-only."""
    return _out(T.TOOLS["investigate_lost_box"](item, since, until, max_cameras, budget_s))


@mcp.tool(annotations=ANNOTATIONS["floor_stock_check"])
def floor_stock_check(level: int | None = None, stale_hours: float | None = None) -> str:
    """End-of-day stock check, one floor per worker (level 0-4, or every floor): missing, wrong shelf, wrong floor,
    not seen lately and unknown labels, per floor supervisor. Read-only."""
    return _out(T.TOOLS["floor_stock_check"](level, stale_hours))


@mcp.tool(annotations=ANNOTATIONS["delivery_dispute"])
def delivery_dispute(delivery_id: str, claimed_count: int | None = None, claimed_codes: str | None = None) -> str:
    """Compare a supplier's claim about a delivery (DEL-2211; count and/or comma-separated box codes) with the
    records, the gate count and where each box was seen afterwards. Read-only; offers the evidence pack."""
    return _out(T.TOOLS["delivery_dispute"](delivery_id, claimed_count, claimed_codes))


def main() -> None:
    logging.basicConfig(level=logging.WARNING, stream=sys.stderr)
    from app.seed import ensure_seeded

    ensure_seeded()  # works against a fresh DB too (AMBER_DB)
    mcp.run("stdio")


if __name__ == "__main__":
    main()
