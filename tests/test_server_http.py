"""T1.2 — /healthz and the MCP wire protocol, fully in-process.

Uses ``httpx.ASGITransport`` (no sockets, no network) and drives the app's
lifespan manually to enter the streamable-HTTP session manager.
"""

from __future__ import annotations

from pathlib import Path

import anyio
import httpx
from mcp.server.transport_security import TransportSecuritySettings

from inventory_mcp import server

EXPECTED_TOOLS = {
    "search_items",
    "get_item",
    "add_item",
    "update_item",
    "spend_report",
    "warranties_expiring",
    "list_pending",
    "resolve_pending",
    "resolve_duplicates", "resolve_return",
    "inventory_overview",
    "update_items",
    "use_item",
    "probably_gone", "save_category", "remove_category",
    "trigger_scan",
    "scan_status",
}

INIT_REQUEST = {
    "jsonrpc": "2.0",
    "id": 1,
    "method": "initialize",
    "params": {
        "protocolVersion": "2025-03-26",
        "capabilities": {},
        "clientInfo": {"name": "pytest", "version": "0"},
    },
}

MCP_HEADERS = {"Accept": "application/json, text/event-stream"}


def _make_app(**kwargs: object) -> object:
    """Build the streamable-http app with rebinding protection off.

    ``host="0.0.0.0"`` + ``transport_security=None`` means any test Host
    header is accepted; production either binds loopback (SDK auto-protects)
    or sets ``MCP_ALLOWED_HOSTS`` (see the transport-security test below).
    """
    return server.mcp.streamable_http_app(
        host="0.0.0.0", json_response=True, transport_security=None, **kwargs  # type: ignore[arg-type]
    )


async def _open_session(client: httpx.AsyncClient) -> dict[str, str]:
    """initialize + notifications/initialized; return session headers."""
    response = await client.post("/mcp", json=INIT_REQUEST, headers=MCP_HEADERS)
    assert response.status_code == 200, response.text
    assert response.json()["result"]["serverInfo"]["name"] == "inventory"
    headers = {**MCP_HEADERS, "Mcp-Session-Id": response.headers["mcp-session-id"]}
    await client.post(
        "/mcp", json={"jsonrpc": "2.0", "method": "notifications/initialized"}, headers=headers
    )
    return headers


def test_healthz_returns_200(db_file: Path) -> None:
    async def main() -> None:
        app = _make_app()
        async with app.router.lifespan_context(app):
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://testserver"
            ) as client:
                response = await client.get("/healthz")
                assert response.status_code == 200
                assert response.json() == {"status": "ok"}

    anyio.run(main)


def test_mcp_handshake_lists_all_tools(db_file: Path) -> None:
    async def main() -> None:
        app = _make_app()
        async with app.router.lifespan_context(app):
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://testserver"
            ) as client:
                headers = await _open_session(client)
                response = await client.post(
                    "/mcp", json={"jsonrpc": "2.0", "id": 2, "method": "tools/list"}, headers=headers
                )
                assert response.status_code == 200
                names = {tool["name"] for tool in response.json()["result"]["tools"]}
                assert names == EXPECTED_TOOLS

    anyio.run(main)


def test_mcp_tool_roundtrip_over_the_wire(db_file: Path) -> None:
    """add_item → search_items through the real protocol, plus schema validation."""
    async def main() -> None:
        app = _make_app()
        async with app.router.lifespan_context(app):
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://testserver"
            ) as client:
                headers = await _open_session(client)

                async def call(call_id: int, name: str, arguments: dict) -> dict:
                    response = await client.post(
                        "/mcp",
                        json={
                            "jsonrpc": "2.0",
                            "id": call_id,
                            "method": "tools/call",
                            "params": {"name": name, "arguments": arguments},
                        },
                        headers=headers,
                    )
                    assert response.status_code == 200, response.text
                    return response.json()["result"]

                added = await call(3, "add_item", {"name": "Wire Drill", "category": "tools", "price": 10.0})
                assert not added.get("isError", False)

                found = await call(4, "search_items", {"query": "wire"})
                assert not found.get("isError", False)
                assert "Wire Drill" in found["content"][0]["text"]

                # Missing required argument → is_error result, not a crash.
                invalid = await call(5, "add_item", {})
                assert invalid.get("isError") is True

                # Unknown tool name → is_error result.
                unknown = await call(6, "no_such_tool", {})
                assert unknown.get("isError") is True

    anyio.run(main)


def test_transport_security_allowlist_is_enforced(db_file: Path) -> None:
    """With an allowlist configured, foreign Host headers get 421 (DNS-rebinding)."""
    app = server.mcp.streamable_http_app(
        host="0.0.0.0",
        json_response=True,
        transport_security=TransportSecuritySettings(
            enable_dns_rebinding_protection=True,
            allowed_hosts=["inventory.example.com", "inventory.example.com:*"],
        ),
    )

    async def main() -> None:
        async with app.router.lifespan_context(app):
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://evil.example.com"
            ) as client:
                response = await client.post("/mcp", json=INIT_REQUEST, headers=MCP_HEADERS)
                assert response.status_code == 421
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://inventory.example.com"
            ) as client:
                response = await client.post("/mcp", json=INIT_REQUEST, headers=MCP_HEADERS)
                assert response.status_code == 200

    anyio.run(main)


def test_build_transport_security_from_env() -> None:
    assert server.build_transport_security({}) is None
    settings = server.build_transport_security(
        {"MCP_ALLOWED_HOSTS": "a.example.com, a.example.com:*"}
    )
    assert settings is not None
    assert settings.enable_dns_rebinding_protection is True
    assert settings.allowed_hosts == ["a.example.com", "a.example.com:*"]
    assert settings.allowed_origins == []

    settings = server.build_transport_security(
        {"MCP_ALLOWED_HOSTS": "a.example.com", "MCP_ALLOWED_ORIGINS": "https://app.example.com"}
    )
    assert settings is not None
    assert settings.allowed_origins == ["https://app.example.com"]
