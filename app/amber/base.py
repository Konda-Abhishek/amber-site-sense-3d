"""AmberProvider interface, provider selection (Gemini / Anthropic / offline rules) and the chat turn.

A chat turn: set the request context (role, screen, history) -> provider picks tools and phrases the reply ->
`combine` wraps it in one envelope whose facts, sources and confidence come only from the tool envelopes, and
collects what the UI needs for a card: ui_actions to run, choices to show as buttons, a pending write to confirm,
and clip / map / camera buttons.
"""
from __future__ import annotations

import os
import re
import logging
import time
from abc import ABC, abstractmethod
from typing import Any

from app.amber import context as ctx
from app.envelope import Envelope, Source, env

SYSTEM = """You are Amber, Kaya's construction-site assistant. You see the site only through tools (cameras, Kaya
records, shelf lights). Reply in 1-2 short spoken sentences, in plain words.

Rules:
- Every fact comes from a tool result in this conversation. Never invent locations, plates, serials, times or items.
  If a tool says unmatched or needs_human, say so and say who must check. If something cannot be known from the
  cameras and records (e.g. who moved a box off-camera), say that plainly.
- Use plain names ("Level 3 hoist", "Ball valves (2 in)", "Gate 2 (South)"), not codes, unless the person used a code.
  Mention confidence only when it is below 0.9. Name the source briefly ("the hoist camera saw it at 5:33 pm").
- Answer the real need:
  * "anything stuck?", "what's wrong", "what should I do first", "how's my level" -> site_summary (it lists
    unacknowledged alerts older than 10 min, trucks waiting, items not put away after 2 h, and a do-first list).
  * vague item/delivery/supplier questions ("did the ferguson stuff come", "that box near the hoist") -> search_everything.
  * "what happened to X", "where has X been" -> item_history. "why this alert", "explain this" -> explain_alert.
  * "find the AHU damper kit", "look for X", "I can't find box DM0401", "can a camera see it" -> find_item
    (checks the delivery and receipt first, then sightings and cameras, then the next places; never say a
    camera confirmed a shelf, and never say a box is missing because it was not scanned).
  * "investigate where DM0401 went", "trace BV2401", "where did X go" -> investigate_lost_box (scans every camera
    on the route in parallel; clip seconds are positions in a clip, not site times). "stock check", "end-of-day
    check" -> floor_stock_check(level only if said). "supplier says DEL-2211 had 6 boxes" -> delivery_dispute
    (delivery_id, claimed_count). These only report: mention their offers, never act on them.
  * where is X -> find_material; light/blink a shelf -> locate; show on the map -> show_on_map.
  * "move box BV2401 to shelf L2-B3" -> request_move(carton, shelf), with the words as said. It only asks the
    shelf's supervisor; never say the box was moved.
  * "record an instruction", "I want to flag something to the supervisor" -> record_instruction (opens the mic).
- Act when it is safe: opening a camera, playing a clip, filtering a screen, showing the map, blinking a shelf
  light are safe, so just do them (open_camera, play_clip, camera_control, filter_view, show_on_map, locate).
  "only level 3 alerts" -> filter_view(tab=alerts, filters={level: 3}).
  Pass camera words exactly as said ("cctv 2", "hoist cam") - the tool resolves them.
- Writes (notify_role, request_move, flag_instruction, post_supervisor_alert, report_damage, confirm_vehicle_match) are never done by you: call them
  once with confirm=false; the person taps Confirm. Say "Tap Confirm to send."
- "here" / "my level" = the asker's level from the context block. "this" = the current selection.
- If a tool returns choices, ask which one in one sentence; do not pick for them. For follow-ups like
  "and the other one?", use the earlier turns to know what "the other one" is."""


class AmberProvider(ABC):
    name = "base"

    @abstractmethod
    def chat(self, text: str, context: dict[str, Any] | None = None,
             history: list[dict[str, Any]] | None = None) -> tuple[str, list[Envelope], dict[str, Any]]:
        """Return (reply, tool envelopes used, usage {models, cost_usd, tokens?})."""


def _card(envs: list[Envelope]) -> dict[str, Any]:
    """Buttons and actions for a chat card, from the tool envelopes (latest wins)."""
    ui, choices, confirm, clip, mp, cam, offers = [], None, None, None, None, None, None
    for e in envs:
        d = e.data or {}
        if d.get("ui_action"):
            ui.append(d["ui_action"])
        if d.get("choices"):
            choices = d["choices"]
        if d.get("offers"):  # follow-up buttons from a read-only tool; each one starts a normal preview
            offers = d["offers"]
        if d.get("needs_confirmation") and d.get("confirm_call"):
            confirm = {**d["confirm_call"], "preview": e.answer, "fields": d.get("preview_fields")}
        elif d.get("needs_confirmation"):
            confirm = {"preview": e.answer, "tool": None}
        clip = d.get("clip") or clip
        if d.get("map"):
            mp = d["map"]
        cam = d.get("camera_id") or (d.get("clip") or {}).get("camera_id") or cam
    return {"ui_actions": ui, "choices": choices, "confirm": confirm, "clip": clip, "map": mp, "camera_id": cam,
            "offers": offers}


def combine(text: str, reply: str, envs: list[Envelope], usage: dict[str, Any], started: float) -> Envelope:
    """Wrap Amber's reply in an envelope: status/confidence from the tools, sources = union of tool sources."""
    card = _card(envs)
    if not envs:
        out = env("unmatched", reply or "I can't answer that from the project records.", confidence=0.0,
                  human_action="Rephrase with a carton code, delivery id, plate or item name.",
                  data={"question": text, "tool_calls": [], **card},
                  models=usage.get("models", ["amber-offline"]), started=started, cost_usd=usage.get("cost_usd", 0.0))
        _usage(out, usage)
        return out
    worst = min(envs, key=lambda e: {"error": 0, "unmatched": 1, "needs_human": 2, "ok": 3}[e.status])
    srcs: list[Source] = []
    seen = set()
    for e in envs:
        for s in e.sources:
            k = (s.type, s.id, s.offset_s)
            if k not in seen:
                seen.add(k)
                srcs.append(s)
    status = worst.status
    if status == "ok" and not srcs:  # an answer with nothing behind it is not an answer
        status = "needs_human"
    human = worst.human_action or ("Check the tool result." if status != "ok" else None)
    if card["confirm"] and status == "needs_human":
        human = "Tap Confirm to do it, or ignore to cancel."
    models = list(dict.fromkeys([*usage.get("models", []), *[m for e in envs for m in e.model_info.models]]))
    out = env(status, reply or worst.answer, confidence=min(e.confidence for e in envs), sources=srcs,
              human_action=human, started=started, cost_usd=usage.get("cost_usd", 0.0), models=models,
              data={"question": text, "tool_calls": [e.model_dump() for e in envs],
                    "tools": [_tool_name(e) for e in envs], **card})
    _usage(out, usage)
    return out


def _tool_name(e: Envelope) -> str:
    return (e.data or {}).get("_tool", "")


def _usage(out: Envelope, usage: dict[str, Any]) -> None:
    if usage.get("tokens"):
        out.model_info.tokens = usage["tokens"]  # type: ignore[attr-defined]
    if usage.get("fallback_reason"):
        out.data["fallback_reason"] = usage["fallback_reason"]


def get_provider() -> AmberProvider:
    want = os.getenv("AMBER_PROVIDER", "auto").lower()
    from app.amber.offline import OfflineProvider

    if want in ("auto", "anthropic") and os.getenv("ANTHROPIC_API_KEY"):
        from app.amber.anthropic import AnthropicProvider

        return AnthropicProvider()
    if want in ("auto", "gemini") and os.getenv("GEMINI_API_KEY"):
        from app.amber.gemini import GeminiProvider

        return GeminiProvider()
    return OfflineProvider()


_SECRET = re.compile(r"(key=|api[_-]?key[\"':= ]+|AIza)[A-Za-z0-9_\-]{6,}", re.I)


log = logging.getLogger(__name__)


def scrub(msg: str) -> str:
    """Error text without anything that looks like a key (never shown or logged with secrets)."""
    return _SECRET.sub("[redacted]", msg or "")[:200]


def ask(text: str, provider: AmberProvider | None = None, role: str | None = None,
        screen: dict[str, Any] | None = None, history_id: str | None = None) -> Envelope:
    t0 = time.perf_counter()
    c = ctx.make(role, screen, history_id)
    token = ctx.set_current(c)
    try:
        hist = ctx.history(history_id)
        try:
            p = provider or get_provider()
        except Exception as e:  # noqa: BLE001  (SDK missing / bad config)
            from app.amber.offline import OfflineProvider

            p = OfflineProvider()
            p.fallback = scrub(str(e))  # type: ignore[attr-defined]
            log.warning("provider unavailable, using offline rules: %s", p.fallback)
        name = p.name
        offline_note = getattr(p, "fallback", None)
        other = ctx.resolve_other(text, history_id)
        asked = other["say"] if other else text  # "the other one" -> the choice not picked yet
        try:
            reply, envs, usage = p.chat(asked, c, hist)
        except Exception as e:  # noqa: BLE001  - fall back to offline rules if the LLM call fails or times out
            from app.amber.offline import OfflineProvider

            reply, envs, usage = OfflineProvider().chat(text, c, hist)
            offline_note = scrub(f"{type(e).__name__}: {e}")
            log.warning("LLM call failed, fell back to offline rules: %s", offline_note)
            usage["fallback_reason"] = offline_note
            name = "offline-rules"
        out = combine(text, reply, envs, usage, t0)
        out.data["provider"] = name
        out.data["provider_label"] = {"gemini": "Gemini", "anthropic": "Claude", "offline-rules": "Offline rules"}.get(name, name)
        if offline_note:
            out.data["provider_note"] = "AI offline"
            out.data["fallback_reason"] = offline_note
        out.data["history_id"] = history_id
        out.data["context"] = {k: c.get(k) for k in ("role", "level", "zone", "tab", "selected_alert_id", "selected_camera")}
        ctx.remember(history_id, {"user": text, "reply": out.answer, "tools": out.data.get("tools", []),
                                  "choices": out.data.get("choices"), "status": out.status})
        return out
    finally:
        ctx.reset(token)
