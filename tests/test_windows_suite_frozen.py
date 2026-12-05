"""Exercise the packaged stdio server on an empty WhatsApp installation."""

import asyncio
import http.client
import json
import os
from pathlib import Path
import secrets
import sqlite3
import time

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
import pytest

from windows_app import security, settings, suite


@pytest.mark.asyncio
async def test_whatsapp_frozen_uses_authenticated_local_tls(tmp_path, monkeypatch):
    installer = os.environ.get("TELEGRAM_TEST_EXE")
    if not installer:
        pytest.skip("Set TELEGRAM_TEST_EXE for the frozen executable acceptance check")
    root = tmp_path / "suite"
    monkeypatch.setenv("ALEX_TELEGRAM_MCP_HOME", str(root))
    binary = Path(__file__).resolve().parents[1] / "build" / "whatsapp-bridge.exe"
    assert binary.is_file()
    (suite.data_root() / "store").mkdir(parents=True)
    security.prepare_endpoint()
    port = suite.allocate_port()
    token = secrets.token_urlsafe(48)
    settings.atomic_write(
        suite.data_root() / "endpoint.json", json.dumps({"port": port, "token": token})
    )
    bridge = suite.launch(
        [str(binary)],
        cwd=suite.data_root(),
        env={
            **os.environ,
            "WHATSAPP_MANAGED": "1",
            "BIND_ADDR": "127.0.0.1",
            "WHATSAPP_BRIDGE_PORT": str(port),
            "API_AUTH_TOKEN": token,
            "WHATSAPP_TLS_CERT": str(security.certificate()),
            "WHATSAPP_TLS_KEY": str(security.private_key()),
            "WA_PAIR_PHONE": "",
        },
    )
    try:
        deadline = time.monotonic() + 8
        while suite.status() == "unavailable":
            assert bridge.poll() is None and time.monotonic() < deadline
            await asyncio.sleep(0.1)
        assert suite.status() == "pairing_required"
        chat_jid = "fixture-chat@g.us"
        stamp = "2026-11-20T10:20:00Z"
        with sqlite3.connect(suite.data_root() / "store" / "messages.db") as db:
            db.execute("INSERT INTO chats VALUES (?, ?, ?)", (chat_jid, "Teststraße 34", stamp))
            db.execute(
                "INSERT INTO messages (id, chat_jid, content, timestamp, is_from_me) "
                "VALUES (?, ?, ?, ?, ?)",
                ("fixture-message", chat_jid, "Archived fixture", stamp, True),
            )
        for headers, path, expected in (
            ({}, "/qr.png", 401),
            (
                {"Host": "unrelated.invalid", "Authorization": f"Bearer {token}"},
                "/api/status",
                403,
            ),
            ({"Origin": "https://example.invalid"}, "/api/status", 403),
        ):
            conn = http.client.HTTPSConnection(
                "127.0.0.1", port, timeout=2, context=security.tls_context()
            )
            try:
                conn.request("GET", path, headers=headers)
                assert conn.getresponse().status == expected
            finally:
                conn.close()

        parameters = StdioServerParameters(
            command=installer, args=["--whatsapp-stdio"], env=dict(os.environ)
        )
        async with asyncio.timeout(25):
            async with stdio_client(parameters) as streams:
                async with ClientSession(*streams) as session:
                    await session.initialize()
                    tools = {tool.name for tool in (await session.list_tools()).tools}
                    assert {
                        "request_chat_history", "get_chat_history_status",
                        "request_media_retry", "get_media_retry_status",
                    } <= tools
                    result = await session.call_tool("get_bridge_status")
                    assert not result.isError
                    assert "logged_in" in str(result.content)
                    for include in (False, True):
                        listing = await session.call_tool(
                            "list_chats",
                            {
                                "query": "Teststraße 34",
                                "limit": 1,
                                "include_last_message": include,
                            },
                        )
                        details = await session.call_tool(
                            "get_chat", {"chat_jid": chat_jid, "include_last_message": include}
                        )
                        assert not listing.isError, listing.content
                        assert not details.isError, details.content
                        chat = details.structuredContent["result"]
                        assert listing.structuredContent["result"] == [chat]
                        assert chat["jid"] == chat_jid and chat["name"] == "Teststraße 34"
                        assert chat["last_message_time"] == "2026-11-20T10:20:00+00:00"
                        assert chat["last_message"] == ("Archived fixture" if include else None)
                    missing = await session.call_tool("get_chat", {"chat_jid": "unknown@g.us"})
                    assert not missing.isError, missing.content
                    assert missing.structuredContent["result"] is None
                    retry = await session.call_tool(
                        "get_media_retry_status", {"chat_jid": chat_jid, "message_id": "fixture-message"}
                    )
                    assert not retry.isError, retry.content
                    assert retry.structuredContent["result"]["state"] == "idle"
    finally:
        if bridge.poll() is None:
            bridge.terminate()
        bridge.wait(timeout=8)
