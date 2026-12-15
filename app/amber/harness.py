"""One place that says why a turn stopped, and one opt-in record of every turn.

Providers differ in how they pick tools, but a finished turn means the same thing whoever ran it: it
answered, it offered a choice, it left a write waiting for Confirm, or it got nothing usable. `decide()`
maps the tool envelopes to that meaning once, so replies and human actions cannot drift apart between
Gemini, Claude and the offline rules. `write_args()` is the single guard that stops a model confirming
its own write.

`record_turn()` writes one JSON line per chat turn, and it is deliberately thin: labels, tool names,
counts and timings only. It never keeps the person's words, tool arguments, alert text, previews or
error messages, so a trace left on a laptop cannot leak what was said or sent on site. It is off unless
AMBER_HARNESS_LOG=1, it writes outside the repo by default (~/.amber/turns.jsonl, which no web mount
serves), and a failure to write is swallowed, because a trace must never break a chat turn.

Chat turns (`ask()`) are traced with channel "chat". The voice recorder's preview (POST
/api/instructions/preview) and every Confirm tap (POST /api/amber/confirm) are traced too, through `step()`,
with channels "recorder_preview" and "confirm" and the same rule: labels and counts, never words.
"""
from __future__ import annotations

import json
import logging
import os
import re
import time
from pathlib import Path
from typing import Any, Iterable

from app.envelope import Envelope

RANK = {"error": 0, "unmatched": 1, "needs_human": 2, "ok": 3}
STATUSES = ("ok", "unmatched", "needs_human", "error")
OUTCOMES = ("answered", "clarify", "confirm_pending", "needs_human", "failed")
REASONS = ("write_waiting_for_confirm", "choice_offered", "no_tool_result", "tool_error", "not_in_records",
           "person_must_check", "no_source")
PROVIDERS = ("gemini", "anthropic", "offline-rules")
CHANNELS = ("chat", "recorder_preview", "confirm")
_SAFE_NAME = re.compile(r"^[a-z_][a-z0-9_]{0,39}$")
_SAFE_ROLE = re.compile(r"^[A-Za-z0-9_-]{1,24}$")


def worst(envs: list[Envelope]) -> Envelope:
    """The envelope that decides the turn's status: error beats unmatched beats needs_human beats ok."""
    return min(envs, key=lambda e: RANK.get(e.status, 3))


def pending_confirm(envs: Iterable[Envelope]) -> Envelope | None:
    """The write preview a person still has to confirm, if this turn left one."""
    for e in envs:
        d = e.data or {}
        if d.get("needs_confirmation") and d.get("confirm_call"):
            return e
    return None


def write_args(name: str, args: dict[str, Any] | None, write_tools: Iterable[str]) -> dict[str, Any]:
    """Arguments for a tool a model asked for. A write is always previewed, never confirmed, by the model."""
    out = {k: v for k, v in (args or {}).items() if k != "actor"}
    if name in tuple(write_tools):
        out["confirm"] = False
    return out


def decide(envs: list[Envelope], card: dict[str, Any] | None = None, has_sources: bool = True
           ) -> tuple[str, str | None, str, str | None]:
    """(status, human_action, outcome, reason) for one finished turn.

    outcome is one of OUTCOMES; reason is the sentence a person should see, or None when it answered.
    """
    card = card or {}
    if not envs:
        return ("unmatched", "Rephrase with a carton code, delivery id, plate or item name.",
                "failed", "No tool answered, so nothing was checked.")
    bad = worst(envs)
    status = bad.status
    if status == "ok" and not has_sources:  # an answer with nothing behind it is not an answer
        status = "needs_human"
    human = bad.human_action or ("Check the tool result." if status != "ok" else None)
    if card.get("confirm") and status == "needs_human":
        human = "Tap Confirm to do it, or ignore to cancel."
    if pending_confirm(envs) is not None:
        return status, human, "confirm_pending", human
    if card.get("choices"):
        return status, human, "clarify", "Ask which one; do not pick for them."
    if status == "error":
        return status, human, "failed", human
    if status in ("unmatched", "needs_human"):
        return status, human, "needs_human", human
    return status, human, "answered", None


def reason_label(outcome: str, calls: list[dict[str, Any]] | None) -> str | None:
    """A fixed label for why a turn stopped, with none of the tool's own text in it."""
    if outcome == "answered":
        return None
    if outcome == "confirm_pending":
        return "write_waiting_for_confirm"
    if outcome == "clarify":
        return "choice_offered"
    calls = calls or []
    if not calls:
        return "no_tool_result"
    seen = {_status(c) for c in calls}
    if "error" in seen:
        return "tool_error"
    if "unmatched" in seen:
        return "not_in_records"
    if "needs_human" in seen:
        return "person_must_check"
    return "no_source"


def log_enabled() -> bool:
    return os.getenv("AMBER_HARNESS_LOG", "").strip().lower() in ("1", "true", "yes", "on")


def log_path() -> Path:
    """Outside the repo by default: nothing under a web mount can serve it."""
    p = os.getenv("AMBER_HARNESS_LOG_PATH")
    return Path(p) if p else Path.home() / ".amber" / "turns.jsonl"


def _name(value: Any) -> str:
    s = str(value or "")
    return s if _SAFE_NAME.match(s) else "unknown"


def _status(call: dict[str, Any]) -> str:
    s = str((call or {}).get("status") or "")
    return s if s in STATUSES else "error"


def _provider(value: Any) -> str:
    s = str(value or "")
    return s if s in PROVIDERS else "other"


def _role(value: Any) -> str | None:
    if not value:
        return None
    s = str(value)
    return s if _SAFE_ROLE.match(s) else "other"


def turn(out: Envelope, role: str | None = None, channel: str = "chat") -> dict[str, Any]:
    """The record of one chat turn: what ran, how it ended and what it cost. No words from the person."""
    d = out.data or {}
    calls = list(d.get("tool_calls") or [])
    outcome = str(d.get("outcome") or "")
    outcome = outcome if outcome in OUTCOMES else "failed"
    confirm = d.get("confirm") or {}
    return {
        "ts": time.strftime("%Y-%m-%dT%H:%M:%S"),
        "channel": channel if channel in CHANNELS else "other",
        "provider": _provider(d.get("provider")),
        "role": _role(role),
        "status": out.status if out.status in STATUSES else "error",
        "outcome": outcome,
        "reason": reason_label(outcome, calls),
        "tools": [{"name": _name((c.get("data") or {}).get("_tool")), "status": _status(c)} for c in calls],
        "confirm": {"tool": _name(confirm.get("tool"))} if confirm else None,
        "fallback": bool(d.get("fallback_reason")),
        "confidence": out.confidence,
        "sources": len(out.sources),
        "latency_ms": round(out.model_info.latency_ms or 0.0, 1),
        "cost_usd": out.model_info.cost_usd,
    }


def step(e: Envelope, role: str | None, channel: str, tool: str | None) -> dict[str, Any]:
    """The record of one tool step outside a chat turn (recorder preview, Confirm tap). No model ran, so
    provider is None. Same rule as `turn()`: the tool's name, status and outcome, never its words."""
    d = e.data or {}
    pending = d.get("confirm_call") if d.get("needs_confirmation") else None
    _, _, outcome, _ = decide([e], {"choices": d.get("choices"), "confirm": pending}, has_sources=bool(e.sources))
    view = e.model_copy(update={"data": {"tool_calls": [{"status": e.status, "data": {"_tool": tool}}],
                                         "outcome": outcome, "confirm": pending}})
    row = turn(view, role, channel)
    row["provider"] = None
    row["duplicate"] = bool(d.get("duplicate"))  # a repeated Confirm tap that sent nothing new
    return row


def record_turn(row: dict[str, Any] | None) -> dict[str, Any] | None:
    """Append one JSON line per turn. Off unless AMBER_HARNESS_LOG=1, and never raises into a chat turn."""
    if row is None or not log_enabled():
        return None
    try:
        path = log_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        line = json.dumps(row, default=str)
        with path.open("a", encoding="utf-8") as f:
            f.write(line + "\n")
    except Exception as ex:  # noqa: BLE001  a trace must never break a chat turn
        logging.getLogger("amber").warning("harness trace not written: %s", type(ex).__name__)
        return None
    return row
