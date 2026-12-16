"""Evaluate Amber chat on 40 messy site questions (tests/eval/amber_questions.jsonl).

    python scripts/eval_amber.py                 # Gemini (needs GEMINI_API_KEY; skipped without one)
    python scripts/eval_amber.py --provider offline
    python scripts/eval_amber.py --delay 4       # pause between questions (free-tier rate limits)

Runs against a fresh copy of the sample project (output/eval_amber.db) after every camera has read its
own video once, with no fixed answers. Reports:
  * tool-choice accuracy: a question counts when Amber called at least one of its expected tools (target >= 85%);
  * fact rate: share of expected facts (lower-case words) present in the reply or its choice buttons;
  * latency (p50 / p95 / mean, whole chat turn) and cost (tokens x $0.30 in / $2.50 out per 1M for Gemini Flash);
  * fallbacks: turns where the model failed and the offline rules answered ("AI offline").
Writes output/eval_amber_<provider>.json. The API key is never printed.
"""
from __future__ import annotations

import argparse
import json
import logging
import os
import statistics
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
QUESTIONS = ROOT / "tests" / "eval" / "amber_questions.jsonl"


def load_questions() -> list[dict]:
    return [json.loads(x) for x in QUESTIONS.read_text(encoding="utf-8").splitlines() if x.strip()]


def setup_site(db_path: Path) -> None:
    """Fresh sample project after each camera has really read its own video once, and the receiver has counted."""
    import cv2

    os.environ["AMBER_DB"] = str(db_path)
    os.environ["AMBER_MOCK_DIR"] = str(db_path.parent / "eval_amber_mock")
    from app import db, display
    from app.seed import seed
    from app.services import deliveries
    from app.settings import ROOT as APP, cameras_cfg
    from app.vision import anpr
    from app.vision.pipeline import CameraPipeline

    if db_path.exists():
        db_path.unlink()
    db.use_db(db_path)
    seed()
    display.forget()
    if not anpr.warmup():
        print("No plate reader installed: trucks are known by their gate pass only.")
    for cam in cameras_cfg():
        cap = cv2.VideoCapture(str(APP / cam["source"]))
        if not cap.isOpened():
            raise SystemExit(f"Cannot open {cam['source']}")
        fps = cap.get(cv2.CAP_PROP_FPS) or 24
        p = CameraPipeline({**cam, "_w": int(cap.get(3)), "_h": int(cap.get(4))})
        step, i, seen = max(1, round(fps / 5)), 0, {}
        while True:
            ok, frame = cap.read()
            if not ok:
                break
            if i % step == 0:
                for e in p.process(frame, i / fps)[1]:
                    if e.get("code"):
                        seen.setdefault(e["code"], e["t"])
            i += 1
        p.flush(i / fps)
        cap.release()
        if cam["kind"] == "pov":  # what the receiver's phone sends: the boxes it read in this video
            deliveries.pod_from_codes("DEL-2211", [{"code": c, "offset_s": s} for c, s in seen.items()])


def _alert_id(kind: str) -> int | None:
    from app.alerts.service import open_alerts

    return next((a.id for a in open_alerts() if a.type == kind), None)


def run(provider_name: str, delay: float = 0.0, only: list[int] | None = None) -> dict:
    logging.disable(logging.WARNING)
    from app.amber import context as ctx
    from app.amber.base import ask

    if provider_name == "gemini":
        from app.amber.gemini import GeminiProvider

        provider = GeminiProvider()
    elif provider_name == "anthropic":
        from app.amber.anthropic import AnthropicProvider

        provider = AnthropicProvider()
    else:
        from app.amber.offline import OfflineProvider

        provider = OfflineProvider()
    (ROOT / "output").mkdir(exist_ok=True)
    setup_site(ROOT / "output" / "eval_amber.db")
    ctx.forget()
    rows = []
    for q in load_questions():
        if only and q["id"] not in only:
            continue
        screen = dict(q.get("screen") or {})
        for k, v in list(screen.items()):
            if isinstance(v, str) and v.startswith("$"):
                screen[k] = _alert_id(v[1:])
        t0 = time.perf_counter()
        e = ask(q["q"], provider, role=q.get("role"), screen=screen or None,
                history_id=f"eval-{q.get('history_id') or q['id']}")
        wall = (time.perf_counter() - t0) * 1000
        called = [t for t in e.data.get("tools", []) if t]
        text = " ".join([e.answer, *[c.get("label", "") for c in (e.data.get("choices") or [])]]).lower()
        facts = q.get("facts") or []
        hit = [f for f in facts if f.lower() in text]
        tool_ok = bool(set(called) & set(q["tools"]))
        tokens = getattr(e.model_info, "tokens", None) or {}
        rows.append({"id": q["id"], "q": q["q"], "expected": q["tools"], "called": called, "tool_ok": tool_ok,
                     "facts": facts, "facts_hit": hit, "answer": e.answer, "status": e.status,
                     "provider": e.data.get("provider"), "fallback": bool(e.data.get("provider_note")),
                     "fallback_reason": e.data.get("fallback_reason"), "latency_ms": round(wall, 1),
                     "cost_usd": e.model_info.cost_usd, "tokens": tokens})
        mark = "OK " if tool_ok else "BAD"
        print(f"{mark} {q['id']:>2} {wall:7.0f} ms  ${e.model_info.cost_usd:.5f}  {','.join(called) or '-':28s} "
              f"facts {len(hit)}/{len(facts)}  {q['q'][:40]:40s} -> {e.answer[:80]}")
        if delay:
            time.sleep(delay)
    n = len(rows)
    with_facts = [r for r in rows if r["facts"]]
    lat = sorted(r["latency_ms"] for r in rows)
    summary = {
        "provider": provider_name, "model": getattr(provider, "model", "amber-offline"), "questions": n,
        "tool_accuracy": round(sum(r["tool_ok"] for r in rows) / n, 3) if n else 0.0,
        "fact_rate": round(statistics.mean(len(r["facts_hit"]) / len(r["facts"]) for r in with_facts), 3) if with_facts else None,
        "latency_ms": {"p50": lat[n // 2] if n else 0, "p95": lat[min(n - 1, int(n * 0.95))] if n else 0,
                       "mean": round(statistics.mean(lat), 1) if n else 0},
        "cost_usd": {"total": round(sum(r["cost_usd"] for r in rows), 5),
                     "per_question": round(sum(r["cost_usd"] for r in rows) / n, 6) if n else 0},
        "tokens": {"in": sum((r["tokens"] or {}).get("in", 0) for r in rows),
                   "out": sum((r["tokens"] or {}).get("out", 0) for r in rows)},
        "fallbacks": sum(r["fallback"] for r in rows), "target_tool_accuracy": 0.85,
    }
    out = {"summary": summary, "rows": rows}
    (ROOT / "output" / f"eval_amber_{provider_name}.json").write_text(json.dumps(out, indent=2, default=str), encoding="utf-8")
    print(json.dumps(summary, indent=2))
    return out


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--provider", default="gemini", choices=["gemini", "anthropic", "offline"])
    ap.add_argument("--delay", type=float, default=0.0)
    ap.add_argument("--only", type=int, nargs="*")
    a = ap.parse_args()
    from app import settings  # noqa: F401  (loads .env)

    key = {"gemini": "GEMINI_API_KEY", "anthropic": "ANTHROPIC_API_KEY"}.get(a.provider)
    if key and not os.getenv(key):
        print(f"skipped: {key} is not set (offline: --provider offline)")
        sys.exit(0)
    res = run(a.provider, a.delay, a.only)
    sys.exit(0 if res["summary"]["tool_accuracy"] >= 0.85 or a.provider == "offline" else 1)
