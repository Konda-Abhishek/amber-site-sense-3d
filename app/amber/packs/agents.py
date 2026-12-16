"""AI agents for the Investigation Pack: each worker is a Gemini model with its own instructions and its own read-only
tools, running its own function-calling loop; a coordinator agent writes the final answer from their findings.

Grounding (so an agent cannot put a box somewhere it was not):
* an agent's facts are what its tools returned; the caller takes positions from those tool results, never from the
  agent's prose;
* an agent that answers without calling a tool, errors, or runs out of time is replaced by the code worker, and the
  step says so;
* the coordinator's text is checked against the evidence (every box code and shelf it names must be in it); if it
  fails, the code-built answer is used.

Every agent event (start, tool call, finding, fallback) is published on the dashboard stream as event "agent", so the
terminal and the dashboard can show the agents working live. The key (GEMINI_API_KEY) is never logged.

Models: AMBER_AGENT_MODEL for workers and AMBER_COORDINATOR_MODEL for the coordinator, both defaulting to GEMINI_MODEL
(gemini-3.5-flash-lite). AMBER_PACK_AGENTS=off turns the agents off (code workers only).
"""
from __future__ import annotations

import json
import logging
import os
import re
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from concurrent.futures import TimeoutError as FuturesTimeout
from typing import Any, Callable

log = logging.getLogger("amber.agents")

MAX_ROUNDS = 4
DEFAULT_MODEL = "gemini-3.5-flash-lite"
_POOL = ThreadPoolExecutor(max_workers=16, thread_name_prefix="agent-call")
_client_lock = threading.Lock()
_client: Any = None


def available() -> bool:
    """Agents run when a Gemini key is set and they are not switched off."""
    return bool(os.getenv("GEMINI_API_KEY")) and os.getenv("AMBER_PACK_AGENTS", "on").lower() not in ("off", "0", "false")


def worker_model() -> str:
    return os.getenv("AMBER_AGENT_MODEL") or os.getenv("GEMINI_MODEL") or DEFAULT_MODEL


def coordinator_model() -> str:
    return os.getenv("AMBER_COORDINATOR_MODEL") or os.getenv("GEMINI_MODEL") or DEFAULT_MODEL


def client() -> Any:
    """One shared google-genai client (tests replace this function with a fake)."""
    global _client
    with _client_lock:
        if _client is None:
            from google import genai
            from google.genai import types

            _client = genai.Client(api_key=os.environ["GEMINI_API_KEY"], http_options=types.HttpOptions(timeout=30000))
        return _client


def price(model: str) -> tuple[float, float]:
    from app.amber.gemini import DEFAULT_PRICE, PRICE

    return PRICE.get(model, DEFAULT_PRICE)


_numbers: dict[str, int] = {}


def new_run() -> str:
    return uuid.uuid4().hex[:8]


def _next_number(run: str) -> int:
    """Agents are shown as Agent 1, Agent 2, ... in the order one investigation creates them."""
    with _client_lock:
        _numbers[run] = _numbers.get(run, 0) + 1
        if len(_numbers) > 500:
            _numbers.pop(next(iter(_numbers)))
        return _numbers[run]


LISTENERS: list[Callable[[dict[str, Any]], None]] = []  # in-process watchers (the terminal client in --local mode)


def emit(run: str, tool: str, agent: str, event: str, text: str, **extra: Any) -> None:
    """One live event for the terminal and dashboard ('agent' on /api/stream)."""
    payload = {"run": run, "tool": tool, "agent": agent, "event": event, "text": text, **extra}
    for f in list(LISTENERS):
        try:
            f(payload)
        except Exception:  # noqa: BLE001
            pass
    try:
        from app.alerts import sse

        sse.publish("agent", payload)
    except Exception:  # noqa: BLE001  a missing stream never stops an investigation
        pass


# ------------------------------------------------------------------------------------------------ one agent
class Tool:
    """A read-only function an agent may call. params: name -> (type, description); type is string|integer|
    number|boolean|string[]."""

    def __init__(self, name: str, description: str, params: dict[str, tuple[str, str]],
                 fn: Callable[..., Any], summarize: Callable[[Any], str] | None = None) -> None:
        self.name, self.description, self.params, self.fn = name, description, params, fn
        self.summarize = summarize or (lambda r: f"{len(r)} results" if isinstance(r, list) else "done")

    def declaration(self, types: Any) -> Any:
        props = {}
        for k, (t, desc) in self.params.items():
            if t == "string[]":
                props[k] = types.Schema(type="ARRAY", items=types.Schema(type="STRING"), description=desc)
            else:
                props[k] = types.Schema(type=t.upper(), description=desc)
        return types.FunctionDeclaration(name=self.name, description=self.description,
                                         parameters=types.Schema(type="OBJECT", properties=props, required=list(self.params)))


class Agent:
    """A Gemini agent with a role, a task and its own tools. run() returns what it found and every tool result."""

    def __init__(self, name: str, role: str, task: str, tools: list[Tool], *, run: str, tool_name: str,
                 model: str | None = None) -> None:
        self.job = name  # what it checks (a camera, a floor, a record); its shown name is its number
        self.name = f"Agent {_next_number(run)}"
        self.role, self.task, self.tools = role, task, {t.name: t for t in tools}
        self.run_id, self.tool_name = run, tool_name
        self.model = model or worker_model()

    def _generate(self, contents: list[Any], cfg: Any, deadline: float) -> Any:
        return _generate_with_retry(self, contents, cfg, deadline)

    def run(self, deadline: float) -> dict[str, Any]:
        from google.genai import types

        t0 = time.perf_counter()
        emit(self.run_id, self.tool_name, self.name, "start", f"{self.name} started: {self.job}", job=self.job, model=self.model)
        cfg = types.GenerateContentConfig(
            system_instruction=self.role, temperature=0,
            tools=[types.Tool(function_declarations=[t.declaration(types) for t in self.tools.values()])] if self.tools else None,
            automatic_function_calling=types.AutomaticFunctionCallingConfig(disable=True))
        contents: list[Any] = [types.Content(role="user", parts=[types.Part(text=self.task)])]
        calls: list[dict[str, Any]] = []
        tin = tout = 0
        finding = ""
        for _ in range(MAX_ROUNDS):
            left = deadline - time.perf_counter()
            if left <= 0.2:
                raise TimeoutError(f"{self.name} ran out of time")
            r = self._generate(contents, cfg, deadline)
            um = getattr(r, "usage_metadata", None)
            if um:
                tin += getattr(um, "prompt_token_count", 0) or 0
                tout += (getattr(um, "candidates_token_count", 0) or 0) + (getattr(um, "thoughts_token_count", 0) or 0)
            fcs = getattr(r, "function_calls", None) or []
            if not fcs:
                finding = (getattr(r, "text", "") or "").strip()
                break
            contents.append(r.candidates[0].content)
            parts = []
            for fc in fcs:
                tool = self.tools.get(fc.name)
                args = dict(fc.args or {})
                if tool is None:
                    result: Any = {"error": f"no tool {fc.name}"}
                    summary = "unknown tool"
                else:
                    result = tool.fn(**args)
                    summary = tool.summarize(result)
                calls.append({"tool": fc.name, "args": args, "result": result, "summary": summary})
                emit(self.run_id, self.tool_name, self.name, "tool", f"{self.name} called {fc.name}({_args(args)}) → {summary}",
                     call=fc.name)
                parts.append(types.Part.from_function_response(name=fc.name, response={"result": _jsonable(result)}))
            contents.append(types.Content(role="user", parts=parts))
        pin, pout = price(self.model)
        out = {"agent": self.name, "job": self.job, "model": self.model, "finding": finding, "calls": calls,
               "tokens": {"in": tin, "out": tout}, "cost_usd": round(tin * pin / 1e6 + tout * pout / 1e6, 6),
               "ms": round((time.perf_counter() - t0) * 1000, 1)}
        emit(self.run_id, self.tool_name, self.name, "finding", f"{self.name}: {finding or '(no finding)'}",
             ms=out["ms"], cost_usd=out["cost_usd"])
        return out


RATE_LIMIT_WAIT_S = 2.0


def _is_rate_limit(ex: Exception) -> bool:
    return getattr(ex, "code", None) == 429 or "RESOURCE_EXHAUSTED" in str(ex)


def _generate_with_retry(agent: "Agent", contents: list[Any], cfg: Any, deadline: float) -> Any:
    """One model call. On Gemini's per-minute rate limit (429), wait and try again while there is time; the
    fallback reason then says 'rate limit' instead of the whole error."""
    waits = 0
    while True:
        left = deadline - time.perf_counter()
        if left <= 0.2:
            raise TimeoutError(f"{agent.name} ran out of time")
        fut = _POOL.submit(client().models.generate_content, model=agent.model, contents=contents, config=cfg)
        try:
            return fut.result(timeout=left)
        except FuturesTimeout:
            raise TimeoutError(f"{agent.name} ran out of time") from None
        except Exception as ex:  # noqa: BLE001
            if not _is_rate_limit(ex):
                raise
            wait = RATE_LIMIT_WAIT_S * (waits + 1)
            if deadline - time.perf_counter() < wait + 1.5:
                raise RuntimeError("Gemini rate limit (429): too many requests this minute") from None
            waits += 1
            emit(agent.run_id, agent.tool_name, agent.name, "tool", f"{agent.name}: Gemini busy (rate limit), retrying in {wait:.0f} s")
            time.sleep(wait)


def _args(a: dict[str, Any]) -> str:
    return ", ".join(f"{k}={v}" for k, v in a.items())


def _jsonable(x: Any) -> Any:
    return json.loads(json.dumps(x, default=str))


# ------------------------------------------------------------------------------------------------ coordinator
CODE_RE = re.compile(r"\b[A-Z]{2}\d{4}\b")
SHELF_RE = re.compile(r"\bL\d-[A-Z]\d\b")


def coordinate(run: str, tool_name: str, role: str, task: str, evidence_text: str, deadline: float) -> dict[str, Any]:
    """The coordinator agent: writes the answer from the workers' findings. Its text is accepted only when every box
    code and shelf it names appears in the evidence; otherwise ok=False and the code-built answer stands."""
    a = Agent("coordinator, writes the answer from the findings", role, task, [], run=run, tool_name=tool_name,
              model=coordinator_model())
    out = a.run(deadline)
    text = out["finding"]
    bad = sorted((set(CODE_RE.findall(text)) | set(SHELF_RE.findall(text))) - set(CODE_RE.findall(evidence_text))
                 - set(SHELF_RE.findall(evidence_text)))
    out["ok"] = bool(text) and not bad
    out["rejected"] = bad
    out["name"] = a.name
    if bad:
        emit(run, tool_name, a.name, "fallback", f"{a.name} (coordinator) named {', '.join(bad)}, which is not in the "
             "evidence; using the checked answer instead.")
    return out


def run_agent_or_code(agent: Agent | None, code: Callable[[float], dict[str, Any]],
                      merge: Callable[[dict[str, Any]], dict[str, Any] | None], deadline: float) -> dict[str, Any]:
    """One worker: the agent if there is one, else (or on any failure) the code worker. merge(agent_out) turns the
    agent's tool results into the worker result, or returns None when the agent did not look (no tool called)."""
    if agent is None:
        r = code(deadline)
        r["mode"] = "code"
        return r
    try:
        out = agent.run(deadline)
        r = merge(out)
        if r is None:
            raise RuntimeError("the agent answered without checking anything")
        r["mode"] = "agent"
        r["agent"] = {k: out[k] for k in ("model", "finding", "tokens", "cost_usd", "ms")}
        r["agent"]["name"], r["agent"]["job"] = agent.name, agent.job
        r["agent"]["calls"] = [{"tool": c["tool"], "args": c["args"], "summary": c["summary"]} for c in out["calls"]]
        return r
    except Exception as ex:  # noqa: BLE001  the demo never dies: the code worker answers, labelled
        reason = f"{type(ex).__name__}: {ex}"
        from app.amber.base import scrub

        reason = scrub(reason)
        log.warning("agent %s fell back to code: %s", agent.name, reason)
        emit(agent.run_id, agent.tool_name, agent.name, "fallback", f"{agent.name} unavailable ({reason}); code worker used.")
        r = code(deadline)
        r["mode"] = "code_fallback"
        r["fallback_reason"] = reason
        return r
