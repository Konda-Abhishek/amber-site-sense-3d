"""The terminal client (scripts/amber_cli.py): same answers as the dashboard, offers by number, nothing sent without yes."""
from __future__ import annotations

import sys
from pathlib import Path

import numpy as np
import pytest
from fastapi.testclient import TestClient
from sqlmodel import func, select

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import amber_cli as cli  # noqa: E402

from app.db import session  # noqa: E402
from app.models import Alert  # noqa: E402


@pytest.fixture()
def http(site, monkeypatch):
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.setenv("AMBER_PROVIDER", "offline")
    monkeypatch.setattr(cli, "COLOR", False)
    from app.main import app

    return TestClient(app)


@pytest.fixture()
def played(http):
    from app import display
    from app.settings import cameras_cfg
    from app.vision.scripted import ScriptedPipeline, load

    display.forget()
    frame = np.zeros((720, 1280, 3), np.uint8)
    for cam in cameras_cfg():
        if cam.get("script"):
            p = ScriptedPipeline(cam, load(cam["script"]))
            p.start()
            t, end = 0.0, max([e["t"] for e in p.events] + [0]) + 1
            while t <= end:
                p.process(frame, t)
                t += 0.2
    return http


def _alerts() -> int:
    with session() as s:
        return s.exec(select(func.count()).select_from(Alert)).one()


def _run(argv, client, inputs=()):
    out: list[str] = []
    feed = iter(inputs)

    def read(_prompt: str) -> str:
        try:
            return next(feed)
        except StopIteration:
            raise EOFError from None

    code = cli.run(argv, client=client, out=out.append, read=read)
    return code, "\n".join(out)


def test_ask_prints_answer_steps_and_offers(played):
    code, text = _run(["ask", "investigate", "where", "DM0401", "went"], played)
    assert code == 0
    assert "[ok" in text and "tools: investigate_lost_box" in text
    assert "Steps (investigate_lost_box):" in text and "1. Plan:" in text
    assert '[1] Ask to move DM0401 to L2-B2   ("move box DM0401 to shelf L2-B2")' in text


def test_pack_commands_pass_their_options(played, monkeypatch):
    seen = {}
    real = cli.Server.tool

    def spy(self, name, args):
        seen[name] = {k: v for k, v in args.items() if v is not None}
        self.local = True  # run the tool in-process on the test database instead of over MCP
        return real(self, name, args)

    monkeypatch.setattr(cli.Server, "tool", spy)
    code, text = _run(["investigate", "DM0401", "--cameras", "2", "--budget", "5"], played)
    assert code == 0 and seen["investigate_lost_box"] == {"item": "DM0401", "max_cameras": 2, "budget_s": 5.0}
    assert "Last confirmed: Level 2, Shelf B1" in text and "Workers:" in text
    _, text = _run(["stock-check", "--level", "2"], played)
    assert seen["floor_stock_check"] == {"level": 2} and "Stock check, Level 2" in text
    _, text = _run(["dispute", "DEL-2211", "--claimed", "6", "--codes", "BV2401,QQ1234"], played)
    assert seen["delivery_dispute"] == {"delivery_id": "DEL-2211", "claimed_count": 6, "claimed_codes": "BV2401,QQ1234"}
    assert "support the supplier" in text and "Not on this order: QQ1234" in text


def test_json_and_sources_flags(played):
    _, text = _run(["ask", "--json", "find", "DM0401"], played)
    assert text.lstrip().startswith("{") and '"status"' in text
    _, text = _run(["ask", "--sources", "find", "DM0401"], played)
    assert "Sources (" in text and "po_line: PO-1077#4" in text


def test_chat_picks_an_offer_by_number_and_sends_only_on_yes(played):
    before = _alerts()
    _, text = _run(["chat", "--role", "SUP-L2"], played,
                   ["investigate where DM0401 went", "1", "no", "1", "yes", "yes", "quit"])
    assert "> move box DM0401 to shelf L2-B2" in text
    assert "Preview (request_move): nothing is sent until you say yes" in text
    assert "Cancelled; nothing was sent." in text
    assert _alerts() == before + 1  # the one 'yes' after a preview sent exactly one move request
    assert "Nothing to confirm." in text  # a second yes has nothing left to send


def test_chat_numbers_out_of_range_and_help(http):
    _, text = _run([], http, ["help", "the valves", "9", "quit"])
    assert "pick a numbered offer" in text and "[1]" in text and "Pick 1-" in text


def test_server_not_running_says_so(site, monkeypatch):
    monkeypatch.setattr(cli, "COLOR", False)
    out: list[str] = []
    code = cli.run(["--server", "http://127.0.0.1:9", "ask", "hi"], out=out.append)
    assert code == 2 and "Cannot reach the server at http://127.0.0.1:9" in out[0]


def test_local_mode_needs_no_server(site, monkeypatch):
    monkeypatch.setattr(cli, "COLOR", False)
    monkeypatch.setenv("AMBER_PROVIDER", "offline")
    out: list[str] = []
    assert cli.run(["--local", "stock-check", "--level", "2"], out=out.append) == 0
    assert out[0] == "▶ Stock check: 1 floor worker in parallel."  # the live view (no key: code workers)
    assert any("Stock check, Level 2" in x for x in out) and any("AI: off" in x for x in out)


def test_a_new_question_clears_old_numbers(played):
    _, text = _run(["chat"], played, ["investigate where DM0401 went", "has DEL-2211 arrived?", "1", "quit"])
    assert "Nothing to pick." in text


def test_commands_typed_in_the_chat_run_the_pack(played, monkeypatch):
    real = cli.Server.tool
    seen = {}

    def spy(self, name, args):
        seen[name] = {k: v for k, v in args.items() if v is not None}
        self.local = True
        return real(self, name, args)

    monkeypatch.setattr(cli.Server, "tool", spy)
    _, text = _run(["chat"], played, ["stock-check --level 2", "investigate DM0401 --cameras 2",
                                      "dispute DEL-2211 --claimed 6", "stock-check --level", "quit"])
    assert seen == {"floor_stock_check": {"level": 2}, "investigate_lost_box": {"item": "DM0401", "max_cameras": 2},
                    "delivery_dispute": {"delivery_id": "DEL-2211", "claimed_count": 6}}
    assert "Stock check, Level 2" in text and "Not a valid command" in text


def test_sentences_stay_questions_for_amber():
    assert cli.as_command("investigate where DM0401 went") is None
    assert cli.as_command("stock-check").cmd == "stock-check"


# ------------------------------------------------------------------------------------------------ every tool
EXAMPLES = {
    "investigate": ["DM0401"], "stock-check": ["--level", "2"], "dispute": ["DEL-2211", "--claimed", "6"],
    "investigate-lost-box": ["DM0401", "--max-cameras", "2"], "floor-stock-check": [],
    "delivery-dispute": ["DEL-2211", "--claimed-codes", "BV2401,DM0402"],
    "expected-arrivals": [], "vehicle-status": ["DEL-2211"], "find-material": ["ball", "valves"],
    "where-does-this-go": ["BV2401"], "locate": ["BV2401"], "delivery-status": ["DEL-2211"],
    "verify-equipment": ["CH-2"], "list-open-alerts": [], "evidence-pack": ["DEL-2211"],
    "open-camera": ["hoist", "cam"], "play-clip": ["--camera", "hoist"], "camera-control": ["all", "pause"],
    "filter-view": ["alerts", "--filters", '{"level": 3}'], "show-on-map": ["BV2401"], "record-instruction": [],
    "search-everything": ["DM0401"], "site-summary": ["--level", "2"], "explain-alert": [], "item-history": ["DM0401"],
    "find-item": ["DM0401"],
    "confirm-vehicle-match": ["1", "DEL-2211"], "report-damage": ["BV2401", "corner", "crushed"],
    "post-supervisor-alert": ["SUP-L2", "Z-L2", "blocked_aisle", "pallet", "in", "aisle"],
    "notify-role": ["SUP-L3", "please", "check", "the", "hoist"], "request-move": ["BV2401", "L2-B3"],
    "flag-instruction": ["move", "the", "pallet", "--to", "SUP-L2"],
}


def test_every_amber_tool_is_a_terminal_command(played):
    specs = cli.tool_specs()
    commands = {cli.cmd_name(n) for n in specs}
    assert len(specs) == 29 and commands <= set(EXAMPLES)
    for cmd, args in EXAMPLES.items():
        code, text = _run([cmd, *args], played)  # no input: a write preview is cancelled
        assert text.startswith("["), (cmd, text)
        assert "[error" not in text, (cmd, text)
    code, text = _run(["tools"], played)
    assert text.startswith("29 Amber tools") and "request-move <carton> <shelf>" in text and "(short: investigate)" in text


def test_a_write_command_previews_then_asks(played):
    before = _alerts()
    code, text = _run(["notify-role", "SUP-L3", "please", "check", "the", "hoist"], played, inputs=["n"])
    assert "Cancelled; nothing was sent." in text and _alerts() == before
    code, text = _run(["notify-role", "SUP-L3", "please", "check", "the", "hoist"], played, inputs=["y"])
    assert text.count("\n[") == 1 and _alerts() == before + 1  # preview, then the sent result
    code, text = _run(["notify-role", "SUP-L3", "check", "again", "--yes"], played)
    assert _alerts() == before + 2


def test_the_server_never_sends_a_write_from_the_tool_endpoint(played):
    before = _alerts()
    r = played.post("/api/amber/tool", json={"tool": "notify_role", "args": {"role": "SUP-L3", "message": "x", "confirm": True}})
    assert r.status_code == 200 and r.json()["data"]["confirm"]["tool"] == "notify_role" and _alerts() == before
    assert played.post("/api/amber/tool", json={"tool": "nope"}).status_code == 404
    assert len(played.get("/api/amber/tools").json()["tools"]) == 29


def test_tool_commands_typed_in_the_chat(played):
    before = _alerts()
    code, text = _run(["chat"], played, inputs=["delivery-status DEL-2211", "notify-role SUP-L3 bring the ladder", "no",
                                                "tools", "bogus-command x"])
    assert "tools: delivery_status" in text and "Cancelled; nothing was sent." in text and _alerts() == before
    assert "29 Amber tools" in text
