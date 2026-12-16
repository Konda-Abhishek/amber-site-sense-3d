"""Amber on Gemini (google-genai, manual function-calling loop). Model from GEMINI_MODEL (default gemini-3.5-flash-lite;
gemini-2.5-flash is closed to new API keys).

* every Amber tool is declared with typed parameters and hints;
* up to 5 rounds of tool calls; the whole turn must finish within AMBER_LLM_TIMEOUT_S (default 8 s), otherwise
  it raises and `ask()` falls back to the offline rules ("AI offline");
* write tools are always called with confirm=false (a person confirms in the UI);
* token usage and cost go to model_info, priced at $0.30 in / $2.50 out per 1M tokens.
The API key is read from GEMINI_API_KEY and never logged.
"""
from __future__ import annotations

import json
import os
import time
from concurrent.futures import ThreadPoolExecutor
from concurrent.futures import TimeoutError as FuturesTimeout
from typing import Any

from app.amber import context as ctx
from app.amber import tools as T
from app.amber.base import SYSTEM, AmberProvider
from app.envelope import Envelope

# $ per 1M tokens (in, out). Unknown models are costed at the gemini-2.5-flash rate, the project's planning price.
PRICE = {"gemini-2.5-flash": (0.30, 2.50), "gemini-2.5-pro": (1.25, 10.0)}
DEFAULT_PRICE = (0.30, 2.50)
_TYPE = {"string": "STRING", "integer": "INTEGER", "number": "NUMBER", "boolean": "BOOLEAN", "object": "OBJECT"}
FILTER_PROPS = {"level": "INTEGER", "type": "STRING", "status": "STRING", "query": "STRING"}
MAX_ROUNDS = 5
_POOL = ThreadPoolExecutor(max_workers=4, thread_name_prefix="gemini")


def compact(e: Envelope, limit: int = 2500) -> dict[str, Any]:
    """What the model sees of a tool result: the facts, not the whole payload (keeps tokens and cost down)."""
    d = {k: v for k, v in (e.data or {}).items() if k not in ("ui_action", "links", "tool_calls", "_tool", "journey", "pins",
                                                               "trail", "clip", "rows")}
    from app.display import plain_codes

    out = {"status": e.status, "answer": plain_codes(e.answer), "confidence": e.confidence, "needs_human": e.needs_human,
           "human_action": e.human_action, "sources": [s.model_dump(exclude_none=True) for s in e.sources[:6]], "data": d}
    if (e.data or {}).get("ui_action"):
        out["ui_action_done"] = e.data["ui_action"].get("type")
    s = json.dumps(out, default=str)
    if len(s) > limit:
        out["data"] = {"truncated": True, **{k: d[k] for k in ("choices", "query", "count", "priorities") if k in d}}
    return out


class GeminiProvider(AmberProvider):
    name = "gemini"

    def __init__(self) -> None:
        from google import genai
        from google.genai import types

        self.types = types
        self.timeout_s = float(os.getenv("AMBER_LLM_TIMEOUT_S", "8"))
        # the API refuses request deadlines under 10 s, so the 8 s turn budget is enforced here (see _generate)
        self.client = genai.Client(api_key=os.environ["GEMINI_API_KEY"], http_options=types.HttpOptions(timeout=15000))
        self.model = os.getenv("GEMINI_MODEL", "gemini-3.5-flash-lite")
        decls = []
        for n, f in T.TOOLS.items():
            props = {}
            req = []
            for k, (v, hint) in T.PARAMS[n].items():
                t = _TYPE[v.rstrip("?")]
                if t == "OBJECT":
                    sch = types.Schema(type="OBJECT", description=hint,
                                       properties={pk: types.Schema(type=pt) for pk, pt in FILTER_PROPS.items()})
                else:
                    sch = types.Schema(type=t, description=hint, enum=T.ENUMS.get((n, k)))
                props[k] = sch
                if not v.endswith("?"):
                    req.append(k)
            doc = " ".join((f.__doc__ or n).split())
            decls.append(types.FunctionDeclaration(name=n, description=doc,
                                                   parameters=types.Schema(type="OBJECT", required=req, properties=props)))
        self.tools = [types.Tool(function_declarations=decls)]

    def _config(self, remaining_s: float) -> Any:
        t = self.types
        kw: dict[str, Any] = dict(system_instruction=SYSTEM, temperature=0, tools=self.tools,
                                  automatic_function_calling=t.AutomaticFunctionCallingConfig(disable=True))
        if "2.5" in self.model and "pro" not in self.model:
            kw["thinking_config"] = t.ThinkingConfig(thinking_budget=0)  # fast tool routing; thinking adds seconds
        return t.GenerateContentConfig(**kw)

    def _generate(self, contents: list[Any], remaining_s: float) -> Any:
        """One model call that must answer within the turn's remaining budget (TimeoutError otherwise)."""
        fut = _POOL.submit(self.client.models.generate_content, model=self.model, contents=contents,
                           config=self._config(remaining_s))
        try:
            return fut.result(timeout=remaining_s)
        except FuturesTimeout:
            raise TimeoutError(f"Gemini turn over {self.timeout_s:g} s") from None

    def chat(self, text: str, context: dict[str, Any] | None = None,
             history: list[dict[str, Any]] | None = None) -> tuple[str, list[Envelope], dict[str, Any]]:
        t = self.types
        start = time.monotonic()
        contents: list[Any] = []
        for h in (history or [])[-ctx.MAX_TURNS:]:
            contents.append(t.Content(role="user", parts=[t.Part(text=h.get("user", ""))]))
            said = h.get("reply", "")
            if h.get("tools"):
                said += f"\n[tools used: {', '.join(x for x in h['tools'] if x)}]"
            if h.get("choices"):
                said += "\n[choices offered: " + "; ".join(f"{c['label']} (say: {c['say']})" for c in h["choices"]) + "]"
            contents.append(t.Content(role="model", parts=[t.Part(text=said)]))
        block = ctx.block(context)
        contents.append(t.Content(role="user", parts=[t.Part(text=f"[context]\n{block}\n[/context]\n{text}")]))
        envs: list[Envelope] = []
        tin = tout = 0
        reply = ""
        for _ in range(MAX_ROUNDS):
            remaining = self.timeout_s - (time.monotonic() - start)
            if remaining <= 0.3:
                raise TimeoutError(f"Gemini turn over {self.timeout_s:g} s")
            r = self._generate(contents, remaining)
            um = r.usage_metadata
            if um:
                tin += um.prompt_token_count or 0
                tout += (um.candidates_token_count or 0) + (getattr(um, "thoughts_token_count", 0) or 0)
            calls = r.function_calls or []
            if not calls:
                reply = (r.text or "").strip()
                break
            contents.append(r.candidates[0].content)
            parts = []
            for c in calls:
                args = {k: v for k, v in dict(c.args or {}).items() if k != "actor"}
                if c.name in T.WRITE_TOOLS:
                    args["confirm"] = False  # writes from chat always need a person's second step
                t_tool = time.monotonic()
                e = T.call(c.name, args)
                if c.name in T.PACK_TOOLS:  # investigations run their own agents on their own budget
                    start += time.monotonic() - t_tool
                envs.append(e)
                parts.append(t.Part.from_function_response(name=c.name, response=compact(e)))
            contents.append(t.Content(role="user", parts=parts))
        else:
            reply = envs[-1].answer if envs else ""
        if not reply and envs:
            reply = envs[-1].answer
        pin, pout = PRICE.get(self.model, DEFAULT_PRICE)
        cost = round(tin * pin / 1e6 + tout * pout / 1e6, 6)
        return reply, envs, {"models": [self.model], "cost_usd": cost, "tokens": {"in": tin, "out": tout}}
