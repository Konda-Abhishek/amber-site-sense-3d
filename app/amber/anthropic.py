"""Amber on Claude (Messages API, manual tool-use loop). Model from ANTHROPIC_MODEL (default claude-sonnet-5-5)."""
from __future__ import annotations

import json
import os
from typing import Any

from app.amber import tools as T
from app.amber.base import SYSTEM, AmberProvider
from app.envelope import Envelope

PRICE = {"claude-sonnet-5-5": (2.0, 10.0), "claude-opus-5-5": (4.0, 20.0), "claude-haiku-5-5": (0.10, 0.50)}


class AnthropicProvider(AmberProvider):
    name = "anthropic"

    def __init__(self) -> None:
        import anthropic

        self.client = anthropic.Anthropic()
        self.model = os.getenv("ANTHROPIC_MODEL", "claude-sonnet-5-5")
        self.tools = [{"name": n, "description": (f.__doc__ or n).strip(), "input_schema": T.json_schema(n, hints=True)}
                      for n, f in T.TOOLS.items()]

    def _create(self, messages: list[dict[str, Any]]) -> Any:
        kw = dict(model=self.model, max_tokens=2000, system=SYSTEM, tools=self.tools, messages=messages,
                  output_config={"effort": "low"})
        try:  # server-side refusal fallback (beta); retried without it on SDKs/platforms that reject it
            return self.client.beta.messages.create(betas=["server-side-fallback-2026-07-01"],
                                                    extra_body={"fallbacks": "default"}, **kw)
        except Exception:  # noqa: BLE001
            return self.client.messages.create(**kw)

    def chat(self, text: str, context: dict[str, Any] | None = None,
             history: list[dict[str, Any]] | None = None) -> tuple[str, list[Envelope], dict[str, Any]]:
        from app.amber import context as ctx

        messages: list[dict[str, Any]] = []
        for h in (history or [])[-ctx.MAX_TURNS:]:
            said = h.get("reply", "") + (f"\n[choices offered: {'; '.join(c['label'] for c in h['choices'])}]"
                                         if h.get("choices") else "")
            messages += [{"role": "user", "content": h.get("user", "") or "-"}, {"role": "assistant", "content": said or "-"}]
        messages.append({"role": "user", "content": f"[context]\n{ctx.block(context)}\n[/context]\n{text}"})
        envs: list[Envelope] = []
        tin = tout = 0
        reply = ""
        for _ in range(5):
            r = self._create(messages)
            tin += r.usage.input_tokens
            tout += r.usage.output_tokens
            if r.stop_reason == "refusal":
                reply = "I can't help with that request."
                break
            messages.append({"role": "assistant", "content": r.content})
            uses = [b for b in r.content if b.type == "tool_use"]
            if r.stop_reason != "tool_use" or not uses:
                reply = " ".join(b.text for b in r.content if b.type == "text").strip()
                break
            results = []
            for b in uses:
                raw = b.input if isinstance(b.input, dict) else json.loads(b.input or "{}")
                args = {k: v for k, v in raw.items() if k != "actor"}
                if b.name in T.WRITE_TOOLS:
                    args["confirm"] = False  # writes from chat always need a human's second step
                e = T.call(b.name, args)
                envs.append(e)
                results.append({"type": "tool_result", "tool_use_id": b.id, "content": e.model_dump_json()})
            messages.append({"role": "user", "content": results})
        pin, pout = PRICE.get(self.model, (2.0, 10.0))
        return reply, envs, {"models": [self.model], "cost_usd": round(tin * pin / 1e6 + tout * pout / 1e6, 6),
                             "tokens": {"in": tin, "out": tout}}
