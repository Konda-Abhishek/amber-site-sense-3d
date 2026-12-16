from __future__ import annotations

import asyncio

import httpx
import pytest

from app.mcp_auth import MCPAuth


async def _ok_app(scope, receive, send):  # noqa: ANN001
    await send({"type": "http.response.start", "status": 200, "headers": [(b"content-type", b"text/plain")]})
    await send({"type": "http.response.body", "body": b"ok"})


def _get(client_host: str, headers: dict | None = None) -> int:
    async def go() -> int:
        transport = httpx.ASGITransport(app=MCPAuth(_ok_app), client=(client_host, 5000))
        async with httpx.AsyncClient(transport=transport, base_url="http://t") as c:
            return (await c.post("/", headers=headers or {})).status_code
    return asyncio.run(go())


def test_no_token_allows_only_this_machine(monkeypatch):
    monkeypatch.delenv("AMBER_MCP_TOKEN", raising=False)
    assert _get("127.0.0.1") == 200
    assert _get("::1") == 200
    assert _get("203.0.113.9") == 401


@pytest.mark.parametrize("header,code", [
    ({"Authorization": "Bearer s3cret-token"}, 200),
    ({"Authorization": "bearer s3cret-token"}, 200),
    ({"Authorization": "Bearer wrong"}, 401),
    ({"Authorization": "s3cret-token"}, 401),
    ({}, 401),
])
def test_token_required_for_everyone(monkeypatch, header, code):
    monkeypatch.setenv("AMBER_MCP_TOKEN", "s3cret-token")
    assert _get("203.0.113.9", header) == code
    assert _get("127.0.0.1", header) == code  # with a token set, even local callers must send it


def test_tools_carry_safety_hints():
    from app.mcp_server import mcp

    tools = {t.name: t for t in asyncio.run(mcp.list_tools())}
    assert len(tools) == 24  # 12 original + 8 Phase 3 tools + record_instruction + 3 Investigation Pack tools
    for t in ("investigate_lost_box", "floor_stock_check", "delivery_dispute"):
        assert tools[t].annotations.readOnlyHint is True  # the pack only reports
    assert tools["record_instruction"].annotations.readOnlyHint is True  # only a link; the person confirms there
    assert tools["vehicle_status"].annotations.readOnlyHint is True
    for w in ("confirm_vehicle_match", "report_damage", "post_supervisor_alert", "locate", "verify_equipment", "notify_role"):
        assert tools[w].annotations.readOnlyHint is False
    assert "confirm=true" in (mcp.instructions or "")
