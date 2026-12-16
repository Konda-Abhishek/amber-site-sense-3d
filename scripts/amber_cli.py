"""Amber from the terminal: ask questions, run the Investigation Pack, follow offers and confirm writes.

It talks to the running server (the same live data as the dashboard):
  questions go to /api/amber/chat; a tool command goes to /api/amber/tool (a write only comes back as a preview);
  'yes' sends a preview through /api/amber/confirm.

Usage (from the project folder; ./amber is a shortcut for this script):
  ./amber                                         interactive chat (numbers pick offers, 'yes' confirms)
  ./amber ask "supplier says DEL-2211 had 6 boxes"
  ./amber tools                                   every Amber tool as a command, with its options
  ./amber <tool> ...                              run one tool, e.g. ./amber delivery-status DEL-2211,
                                                  ./amber request-move BV2401 L2-B3 (preview, then yes/no)
  The three AI-agent commands (Investigation Pack):
  ./amber investigate DM0401 [--since 10:00] [--until 13:30] [--cameras 6] [--budget 30]
  ./amber stock-check [--level 2] [--stale-hours 12]
  ./amber dispute DEL-2211 [--claimed 6] [--codes "BV2401,DM0402"]
Options for every command: --server URL (default $AMBER_URL or http://localhost:8000), --role ID (default
$AMBER_ROLE or PM-01), --sources (list sources), --json (raw JSON), --local (run in-process on data/app.db, no server).

Nothing is ever sent without a yes: a write only comes back as a preview, and the interactive chat asks first.
"""
from __future__ import annotations

import argparse
import contextlib
import json
import os
import sys
import threading
import time
import uuid
from pathlib import Path
from typing import Any, Callable

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

DEFAULT_SERVER = "http://localhost:8000"
COLOR = sys.stdout.isatty() and not os.getenv("NO_COLOR")


def _c(code: str, text: str) -> str:
    return f"\033[{code}m{text}\033[0m" if COLOR else text


STATUS_COLOR = {"ok": "32", "needs_human": "33", "unmatched": "35", "error": "31"}


# ------------------------------------------------------------------------------------------------ transport
class Server:
    """Chat, tool commands and Confirm over HTTP. `client` is any httpx.Client (tests pass a TestClient)."""

    def __init__(self, url: str, role: str | None, client: Any = None, local: bool = False,
                 live: Callable[[str], None] | None = None) -> None:
        self.url = url.rstrip("/")
        self.role = role
        self.local = local
        self.live = live  # where to print agents working, live (None = don't watch)
        self.history_id = uuid.uuid4().hex[:12]
        if client is None and not local:
            import httpx

            client = httpx.Client(base_url=self.url, timeout=120)
        self.client = client

    def chat(self, text: str) -> dict[str, Any]:
        if self.local:
            from app.amber.base import ask

            return ask(text, role=self.role, history_id=self.history_id).model_dump()
        r = self.client.post("/api/amber/chat", json={"text": text, "role": self.role, "history_id": self.history_id})
        r.raise_for_status()
        return r.json()

    def confirm(self, call: dict[str, Any]) -> dict[str, Any]:
        body = {"tool": call["tool"], "args": call.get("args") or {}, "role": self.role, "history_id": self.history_id}
        if self.local:
            raise SystemExit("Confirm needs the server (it records who confirmed); run without --local.")
        r = self.client.post("/api/amber/confirm", json=body)
        r.raise_for_status()
        return r.json()

    def tool(self, name: str, args: dict[str, Any]) -> dict[str, Any]:
        """Run one tool with exact arguments. A write tool only comes back as a preview (the server forces it)."""
        args = {k: v for k, v in args.items() if v is not None}
        if self.local:
            from app.amber import tools as T

            if name in T.WRITE_TOOLS:
                args = {**args, "confirm": False}  # a preview only, as on the server
            e = T.call(name, args).model_dump()
            d = e.setdefault("data", {})
            d.setdefault("_tool", name)
            if d.get("needs_confirmation") and d.get("confirm_call") and not d.get("confirm"):
                d["confirm"] = {**d["confirm_call"], "preview": e["answer"]}
            return e
        r = self.client.post("/api/amber/tool", json={"tool": name, "args": args, "role": self.role,
                                                       "history_id": self.history_id})
        r.raise_for_status()
        return r.json()


    @contextlib.contextmanager
    def watching(self):  # type: ignore[no-untyped-def]
        """Print the agents' live events while a request runs: from the server's stream, or in-process (--local)."""
        if self.live is None:
            yield
            return
        printer = AgentPrinter(self.live)
        if self.local:
            from app.amber.packs import agents as AG

            AG.LISTENERS.append(printer)
            try:
                yield
            finally:
                AG.LISTENERS.remove(printer)
            return
        ready, stop = threading.Event(), threading.Event()
        held: dict[str, Any] = {}
        t = threading.Thread(target=_listen, args=(f"{self.url}/api/stream", printer, ready, stop, held), daemon=True)
        t.start()
        ready.wait(3)  # subscribed before the request starts, so the first events are not missed
        try:
            yield
        finally:
            time.sleep(0.3)  # let the last events arrive
            stop.set()
            with contextlib.suppress(Exception):
                held["client"].close()  # ends the blocked read; the thread then exits


def _listen(url: str, printer: "AgentPrinter", ready: threading.Event, stop: threading.Event,
            held: dict[str, Any]) -> None:
    """Print 'agent' events from the server's stream until stopped. The read never times out (agents can work
    quietly for many seconds); watching() closes the client to end it."""
    import httpx

    try:
        c = httpx.Client(timeout=httpx.Timeout(5, read=None))
        held["client"] = c
        with c.stream("GET", url) as r:
            ready.set()
            event = None
            for line in r.iter_lines():
                if stop.is_set():
                    return
                if line.startswith("event:"):
                    event = line[6:].strip()
                elif line.startswith("data:") and event == "agent":
                    printer(json.loads(line[5:].strip()))
    except Exception:  # noqa: BLE001  no live view is not an error (and closing the client ends up here)
        ready.set()


class AgentPrinter:
    ICON = {"plan": "▶", "start": "🤖", "tool": "  →", "finding": "  ✓", "fallback": "  ⚙"}

    def __init__(self, out: Callable[[str], None]) -> None:
        self.out = out
        self.lock = threading.Lock()

    def __call__(self, ev: dict[str, Any]) -> None:
        icon = self.ICON.get(ev.get("event", ""), "·")
        extra = ""
        if ev.get("event") == "finding" and ev.get("ms") is not None:
            extra = _c("2", f"  ({ev['ms'] / 1000:.1f} s, ${ev.get('cost_usd', 0):.5f})")
        color = {"plan": "1", "start": "36", "fallback": "33", "finding": "32"}.get(ev.get("event", ""), "0")
        with self.lock:
            self.out(_c(color, f"{icon} {ev.get('text', '')}") + extra)


# ------------------------------------------------------------------------------------------------ printing
def _tool_data(e: dict[str, Any]) -> list[tuple[str, dict[str, Any]]]:
    """(tool name, its data) for a chat answer (several tool calls) or a direct tool answer."""
    d = e.get("data") or {}
    if "tool_calls" in d:
        return [(c.get("data", {}).get("_tool") or "tool", c.get("data") or {}) for c in d["tool_calls"]]
    return [(d.get("_tool") or "tool", d)]


def actions_of(e: dict[str, Any]) -> list[dict[str, Any]]:
    """What the person can pick next, numbered in the order shown: offers, then choices."""
    d = e.get("data") or {}
    offers = d.get("offers") or next((td.get("offers") for _, td in _tool_data(e) if td.get("offers")), None) or []
    choices = d.get("choices") or []
    return ([{"label": o["label"], "say": o["say"], "kind": "offer"} for o in offers]
            + [{"label": c["label"], "say": c["say"], "kind": "choice"} for c in choices])


def render(e: dict[str, Any], sources: bool = False) -> str:
    d = e.get("data") or {}
    st = e.get("status", "?")
    head = _c(STATUS_COLOR.get(st, "0"), f"[{st} · {e.get('confidence', 0):.2f}]")
    tools = d.get("tools") or [d.get("_tool")] if (d.get("tools") or d.get("_tool")) else []
    lines = [f"{head} {e.get('answer', '').replace('Tap Confirm to send', 'Say yes to send')}"]
    if tools:
        lines.append(_c("2", f"  tools: {', '.join(t for t in tools if t)}  ·  {e.get('model_info', {}).get('latency_ms', 0)} ms"))
    for name, td in _tool_data(e):
        steps = td.get("steps") or []
        if steps:
            lines.append(_c("1", f"  Steps ({name}):"))
            lines += [f"    {i}. {s}" for i, s in enumerate(steps, 1)]
        workers = td.get("workers") or []
        if workers:
            lines.append(_c("2", "  Workers: " + ", ".join(
                f"{w['worker']} {w['status']}" + (f" {w['ms']:.0f} ms" if w.get("ms") is not None else "") for w in workers)))
    conf = d.get("confirm")
    ai = next((td.get("ai") for _, td in _tool_data(e) if td.get("ai")), None)
    if ai:
        if ai["mode"] == "agents":
            lines.append(_c("35", f"  AI: {ai['agents']} agent{'s' if ai['agents'] != 1 else ''}"
                            + (f", {ai['fallbacks']} fell back to code" if ai["fallbacks"] else "")
                            + f" · {ai['tokens']['in'] + ai['tokens']['out']} tokens · ${ai['cost_usd']:.5f}"))
        else:
            lines.append(_c("2", "  AI: off (no GEMINI_API_KEY on the server); code workers answered"))
    if e.get("human_action") and st != "ok" and not (conf and conf.get("tool")):
        lines.append(_c("33", f"  Needs a person: {e['human_action']}"))
    if conf and conf.get("tool"):
        lines.append(_c("36", f"  Preview ({conf['tool']}): nothing is sent until you say yes."))
        for k, v in conf.get("fields") or []:
            lines.append(f"    {k}: {v}")
    acts = actions_of(e)
    if acts:
        lines.append(_c("1", "  Next:"))
        lines += [f"    [{i}] {a['label']}" + _c("2", f'   ("{a["say"]}")') for i, a in enumerate(acts, 1)]
    srcs = e.get("sources") or []
    if sources and srcs:
        lines.append(_c("1", f"  Sources ({len(srcs)}):"))
        for s in srcs:
            extra = (f" @ {s['timestamp']}" if s.get("timestamp") else "") + (f" (+{s['offset_s']} s)" if s.get("offset_s") is not None else "")
            lines.append(f"    - {s['type']}: {s['id']}" + (f" — {s['ref']}" if s.get("ref") else "") + extra)
    elif srcs:
        lines.append(_c("2", f"  {len(srcs)} sources (add --sources to list them)"))
    return "\n".join(lines)


# ------------------------------------------------------------------------------------------------ interactive
HELP = """Type a question for Amber, or any tool as a command ('tools' lists all of them), e.g.
  delivery-status DEL-2211      locate BV2401      request-move BV2401 L2-B3      site-summary --level 2
  AI agents: investigate DM0401 --cameras 6 · stock-check --level 2 · dispute DEL-2211 --claimed 6
After an answer:
  1, 2, ...   pick a numbered offer or choice (offers only open a preview)
  yes / no    send or cancel the preview shown (nothing is sent without yes)
  tools       every command and its options       sources   list the last answer's sources
  json        show the last answer as JSON        help      this text        quit   leave"""


def repl(server: Server, read: Callable[[str], str] = input, write: Callable[[str], None] = print) -> None:
    write(_c("1", f"Amber at {server.url} as {server.role or 'default role'} ('help' for commands, 'quit' to leave)"))
    last: dict[str, Any] | None = None     # the last answer (for 'sources' and 'json')
    menu: list[dict[str, Any]] = []        # the numbered offers/choices of the last answer (kept through a preview)
    pending: dict[str, Any] | None = None  # a write preview waiting for yes / no
    while True:
        try:
            line = read(_c("36", "amber> ")).strip()
        except (EOFError, KeyboardInterrupt):
            write("")
            return
        if not line:
            continue
        low = line.lower()
        if low in ("quit", "exit", "q"):
            return
        if low == "help":
            write(HELP)
            continue
        if low in ("tools", "commands"):
            write(tools_text())
            continue
        if low in ("sources", "json"):
            if last:
                write(json.dumps(last, indent=2) if low == "json" else render(last, sources=True))
            continue
        if low in ("yes", "y", "confirm", "send"):
            if not pending:
                write("Nothing to confirm.")
                continue
            last, pending = server.confirm(pending), None
            write(render(last))
            continue
        if low in ("no", "n", "cancel"):
            write("Cancelled; nothing was sent." if pending else "Nothing to cancel.")
            pending = None
            continue
        if line.isdigit():
            n = int(line)
            if not 1 <= n <= len(menu):
                write(f"Pick 1-{len(menu)}." if menu else "Nothing to pick.")
                continue
            write(_c("2", f"> {menu[n - 1]['say']}"))
            line = menu[n - 1]["say"]
        cmd = as_command(line)
        if cmd is not None and cmd.cmd == "bad":
            write("Not a valid command; type 'tools' for every command and its options.")
            continue
        with server.watching():
            last = run_pack(server, cmd) if cmd is not None else server.chat(line)
        conf = (last.get("data") or {}).get("confirm")
        pending = conf if conf and conf.get("tool") else None
        acts = actions_of(last)
        menu = acts if acts or not pending else menu  # a preview keeps the list, so 'no' then another number works
        write(render(last))


# ------------------------------------------------------------------------------------------------ main
def _common(top: bool) -> argparse.ArgumentParser:
    """The shared options; on subcommands they default to 'not given', so an option placed before the command
    (./amber --server URL ask ...) is not reset by the subcommand."""
    c = argparse.ArgumentParser(add_help=False)
    keep = {} if top else {"default": argparse.SUPPRESS}
    c.add_argument("--server", help="server URL", **(keep or {"default": os.getenv("AMBER_URL", DEFAULT_SERVER)}))
    c.add_argument("--role", help="who is asking, e.g. SUP-L2", **(keep or {"default": os.getenv("AMBER_ROLE", "PM-01")}))
    c.add_argument("--sources", action="store_true", help="list every source", **keep)
    c.add_argument("--json", action="store_true", help="print the raw JSON envelope", **keep)
    c.add_argument("--local", action="store_true", help="run in-process on data/app.db (no server)", **keep)
    c.add_argument("--quiet", action="store_true", help="don't show the agents working live", **keep)
    return c


def build_parser() -> argparse.ArgumentParser:
    common = _common(top=False)
    p = argparse.ArgumentParser(prog="amber", description="Amber Site Sense from the terminal.", parents=[_common(top=True)])
    sub = p.add_subparsers(dest="cmd")
    sub.add_parser("chat", parents=[common], help="interactive chat (default)")
    a = sub.add_parser("ask", parents=[common], help="ask one question")
    a.add_argument("text", nargs="+")
    i = sub.add_parser("investigate", parents=[common], help="trace where a box went (all cameras on its route)")
    i.add_argument("item", nargs="+")
    i.add_argument("--since")
    i.add_argument("--until")
    i.add_argument("--cameras", type=int)
    i.add_argument("--budget", type=float, help="seconds allowed")
    s = sub.add_parser("stock-check", parents=[common], help="end-of-day stock check, one worker per floor")
    s.add_argument("--level", type=int, help="0 = ground, 1-4; omit for every floor")
    s.add_argument("--stale-hours", type=float)
    d = sub.add_parser("dispute", parents=[common], help="check a supplier's claim about a delivery")
    d.add_argument("delivery_id")
    d.add_argument("--claimed", type=int, help="boxes the supplier says it delivered")
    d.add_argument("--codes", help="box codes the supplier lists, comma separated")
    sub.add_parser("tools", parents=[common], help="list every Amber tool as a command")
    add_tool_commands(sub, common)
    return p


PACK_CMDS = ("investigate", "stock-check", "dispute")
PACK_FULL = {"investigate": "investigate_lost_box", "stock-check": "floor_stock_check", "dispute": "delivery_dispute"}
HIDDEN = ("confirm", "actor")  # never typed: Confirm is a separate yes


def tool_specs() -> dict[str, dict[str, Any]]:
    """Every Amber tool: {name: {params, write, pack}} from the tool registry in this repo."""
    from app.amber import tools as T

    return {n: {"params": {k: v for k, v in T.PARAMS[n].items() if k not in HIDDEN}, "write": n in T.WRITE_TOOLS,
                "pack": n in T.PACK_TOOLS} for n in T.TOOLS}


def cmd_name(tool: str) -> str:
    return tool.replace("_", "-")


def _positionals(params: dict[str, tuple[str, str]]) -> list[str]:
    return [k for k, (t, _) in params.items() if not t.endswith("?")]


def usage(tool: str, spec: dict[str, Any]) -> str:
    req = " ".join(f"<{k}>" for k in _positionals(spec["params"]))
    opt = " ".join(f"[--{k.replace('_', '-')} {t.rstrip('?').upper()}]" for k, (t, _) in spec["params"].items() if t.endswith("?"))
    return " ".join(x for x in (cmd_name(tool), req, opt) if x)


def tools_text() -> str:
    specs = tool_specs()
    lines = [f"{len(specs)} Amber tools (./amber <command> ...; in the chat type the same without ./amber):"]
    groups = (("AI agents (Investigation Pack)", lambda s: s["pack"]), ("Ask / look up", lambda s: not s["pack"] and not s["write"]),
              ("Change something (preview first, sent only after yes)", lambda s: s["write"]))
    for title, keep in groups:
        lines.append(_c("1", f"\n{title}:"))
        for n, sp in specs.items():
            if keep(sp):
                alias = next((a for a, full in PACK_FULL.items() if full == n), None)
                lines.append(f"  {usage(n, sp)}" + (_c("2", f"   (short: {alias})") if alias else ""))
    lines.append(_c("2", "\nRequired values go in order (quote ones with spaces; the last one may be several words). "
                         "'./amber <command> -h' explains each option."))
    return "\n".join(lines)


def _type(t: str) -> Any:
    t = t.rstrip("?")
    return {"integer": int, "number": float, "object": json.loads,
            "boolean": lambda v: str(v).lower() in ("1", "true", "yes", "y")}.get(t, str)


def add_tool_commands(sub: Any, common: argparse.ArgumentParser) -> None:
    for name, spec in tool_specs().items():
        if cmd_name(name) in PACK_CMDS:
            continue
        help_ = ("AI agents: " if spec["pack"] else "") + ("preview a change (asks before sending)" if spec["write"] else "")
        tp = sub.add_parser(cmd_name(name), parents=[common], aliases=[name] if "_" in name else [],
                            help=help_ or None, description=usage(name, spec))
        tp.set_defaults(tool=name)
        req = _positionals(spec["params"])
        for k, (t, hint) in spec["params"].items():
            if k in req:
                last_words = k == req[-1] and t == "string"
                tp.add_argument(k, nargs="+" if last_words else None, type=None if last_words else _type(t), help=hint)
            else:
                tp.add_argument(f"--{k.replace('_', '-')}", dest=k, type=_type(t), help=hint)
        if spec["write"]:
            tp.add_argument("--yes", action="store_true", help="send after showing the preview, without asking")


def tool_args(a: argparse.Namespace) -> dict[str, Any]:
    spec = tool_specs()[a.tool]
    out = {}
    for k in spec["params"]:
        v = getattr(a, k, None)
        out[k] = " ".join(v) if isinstance(v, list) else v
    return out


def run_pack(server: Server, a: argparse.Namespace) -> dict[str, Any]:
    if getattr(a, "tool", None):
        return server.tool(a.tool, tool_args(a))
    if a.cmd == "investigate":
        return server.tool("investigate_lost_box", {"item": " ".join(a.item), "since": a.since, "until": a.until,
                                                    "max_cameras": a.cameras, "budget_s": a.budget})
    if a.cmd == "stock-check":
        return server.tool("floor_stock_check", {"level": a.level, "stale_hours": a.stale_hours})
    return server.tool("delivery_dispute", {"delivery_id": a.delivery_id, "claimed_count": a.claimed,
                                            "claimed_codes": a.codes})


def as_command(line: str) -> argparse.Namespace | None:
    """A pack command typed in the chat ('stock-check --level 2', 'investigate DM0401 --cameras 6').
    Plain sentences ('investigate where DM0401 went') stay questions for Amber."""
    import shlex

    try:
        words = shlex.split(line)
    except ValueError:
        return None
    if not words:
        return None
    first = words[0].lower()
    names = {cmd_name(n) for n in tool_specs()} | set(tool_specs())
    if first in ("investigate", "dispute"):  # English words too: only a command when it has --options
        if not any(w.startswith("--") for w in words):
            return None
    elif first not in names | {"stock-check"}:
        return None
    words[0] = first
    try:
        return build_parser().parse_args(words)
    except SystemExit:  # argparse already printed what was wrong
        return argparse.Namespace(cmd="bad")


def run(argv: list[str] | None = None, client: Any = None, out: Callable[[str], None] = print,
        read: Callable[[str], str] = input) -> int:
    a = build_parser().parse_args(argv)
    live = None if (a.json or getattr(a, "quiet", False) or client is not None) else out
    server = Server(a.server, a.role, client=client, local=a.local, live=live)
    try:
        if a.cmd in (None, "chat"):
            repl(server, read=read, write=out)
            return 0
        if a.cmd == "tools":
            out(tools_text())
            return 0
        with server.watching():
            e = server.chat(" ".join(a.text)) if a.cmd == "ask" else run_pack(server, a)
    except Exception as ex:  # noqa: BLE001  a terminal user needs one plain line, not a traceback
        if type(ex).__name__ in ("ConnectError", "ConnectTimeout") or "connect" in str(ex).lower():
            out(f"Cannot reach the server at {a.server}. Start it, or pass --server URL (or --local).")
            return 2
        raise
    if a.json:
        out(json.dumps(e, indent=2))
    else:
        out(render(e, sources=a.sources))
        conf = (e.get("data") or {}).get("confirm")
        if conf and conf.get("tool"):
            if getattr(a, "yes", False):
                yes = True
            else:
                try:
                    yes = read(_c("36", "Send it? [y/N] ")).strip().lower() in ("y", "yes")
                except (EOFError, KeyboardInterrupt):
                    yes = False
            if not yes:
                out("Cancelled; nothing was sent.")
                return 0
            e = server.confirm(conf)
            out(render(e, sources=a.sources))
        elif actions_of(e):
            out(_c("2", '  To follow one: ./amber ask "<the text in brackets>"  (or use ./amber chat and type its number)'))
    return 0 if e.get("status") in ("ok", "needs_human") else 1


if __name__ == "__main__":
    sys.exit(run())
