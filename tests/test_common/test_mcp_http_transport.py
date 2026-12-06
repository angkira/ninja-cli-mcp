"""Streamable-HTTP-only transport: real uvicorn server, SDK client, stdio bridge."""

from __future__ import annotations

import json
import socket
import sys
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import TYPE_CHECKING, Any, Final

import anyio
import anyio.abc
import pytest
import uvicorn
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client
from mcp.server import Server, ServerRequestContext
from mcp.types import (
    LATEST_PROTOCOL_VERSION,
    CallToolRequestParams,
    CallToolResult,
    ListToolsResult,
    PaginatedRequestParams,
    TextContent,
    Tool,
)

from ninja_common.daemon import BridgeConnectionError, stdio_to_streamable_http_bridge
from ninja_common.mcp_http import HEALTH_PATH, MCP_PATH, build_asgi_app


if TYPE_CHECKING:
    from collections.abc import Iterator


SERVER_NAME: Final = "transport-test"
TOOL_NAME: Final = "echo"
HOST: Final = "127.0.0.1"
STARTUP_TIMEOUT_S: Final = 10.0
BRIDGE_IO_TIMEOUT_S: Final = 20.0
SRC_DIR: Final = Path(__file__).resolve().parents[2] / "src"

_BRIDGE_SCRIPT: Final = (
    "import sys, anyio\n"
    "from ninja_common.daemon import stdio_to_streamable_http_bridge\n"
    "anyio.run(stdio_to_streamable_http_bridge, sys.argv[1])\n"
)


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind((HOST, 0))
        return int(sock.getsockname()[1])


def _build_server() -> Server[Any]:
    async def list_tools(
        _ctx: ServerRequestContext[Any, Any], _params: PaginatedRequestParams | None
    ) -> ListToolsResult:
        return ListToolsResult(
            tools=[
                Tool(
                    name=TOOL_NAME,
                    description="Echo text back.",
                    input_schema={
                        "type": "object",
                        "properties": {"text": {"type": "string"}},
                        "required": ["text"],
                    },
                )
            ]
        )

    async def call_tool(
        _ctx: ServerRequestContext[Any, Any], params: CallToolRequestParams
    ) -> CallToolResult:
        text = str((params.arguments or {}).get("text", ""))
        return CallToolResult(content=[TextContent(type="text", text=f"echo:{text}")])

    return Server(SERVER_NAME, on_list_tools=list_tools, on_call_tool=call_tool)


@pytest.fixture(scope="module")
def base_url() -> Iterator[str]:
    """Run a real uvicorn server (in a thread) wrapping ``build_asgi_app``."""
    port = _free_port()
    app = build_asgi_app(_build_server(), host=HOST)
    server = uvicorn.Server(uvicorn.Config(app, host=HOST, port=port, log_level="warning"))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()

    deadline = time.monotonic() + STARTUP_TIMEOUT_S
    while not server.started:
        if time.monotonic() > deadline or not thread.is_alive():
            server.should_exit = True
            raise RuntimeError("uvicorn test server failed to start")
        time.sleep(0.05)

    yield f"http://{HOST}:{port}"

    server.should_exit = True
    thread.join(timeout=STARTUP_TIMEOUT_S)


async def test_sdk_client_round_trip_over_mcp(base_url: str) -> None:
    async with streamable_http_client(f"{base_url}{MCP_PATH}") as (read, write):
        async with ClientSession(read, write) as session:
            await session.initialize()
            tools = await session.list_tools()
            assert [tool.name for tool in tools.tools] == [TOOL_NAME]
            result = await session.call_tool(TOOL_NAME, {"text": "hi"})
    assert isinstance(result.content[0], TextContent)
    assert result.content[0].text == "echo:hi"


@pytest.mark.parametrize("path", ["/sse", "/messages"])
def test_legacy_sse_routes_are_gone(base_url: str, path: str) -> None:
    with pytest.raises(urllib.error.HTTPError) as excinfo:
        urllib.request.urlopen(f"{base_url}{path}", timeout=5)
    assert excinfo.value.code == 404


def test_healthz_reports_streamable_http(base_url: str) -> None:
    with urllib.request.urlopen(f"{base_url}{HEALTH_PATH}", timeout=5) as response:
        assert response.status == 200
        payload = json.loads(response.read())
    assert set(payload) == {"status", "server", "version", "transport", "endpoint"}
    assert payload["status"] == "ok"
    assert payload["server"] == SERVER_NAME
    assert payload["transport"] == "streamable-http"
    assert payload["endpoint"] == MCP_PATH
    assert isinstance(payload["version"], str)
    assert payload["version"]


async def test_bridge_fails_fast_when_daemon_unreachable() -> None:
    url = f"http://{HOST}:{_free_port()}{MCP_PATH}"
    with pytest.raises(BridgeConnectionError, match="Cannot reach daemon"):
        await stdio_to_streamable_http_bridge(url)


class _BridgeProcess:
    """Drives a bridge subprocess with newline-delimited JSON-RPC over pipes."""

    def __init__(self, process: anyio.abc.Process) -> None:
        assert process.stdin is not None
        assert process.stdout is not None
        self._process = process
        self._stdin: anyio.abc.ByteSendStream = process.stdin
        self._stdout: anyio.abc.ByteReceiveStream = process.stdout
        self._buffer = b""

    async def send(self, message_id: int | None, method: str, params: dict[str, Any]) -> None:
        message: dict[str, Any] = {"jsonrpc": "2.0", "method": method, "params": params}
        if message_id is not None:
            message["id"] = message_id
        await self._stdin.send(json.dumps(message).encode() + b"\n")

    async def receive(self) -> dict[str, Any]:
        while b"\n" not in self._buffer:
            self._buffer += await self._stdout.receive()
        line, self._buffer = self._buffer.split(b"\n", 1)
        decoded: dict[str, Any] = json.loads(line)
        return decoded

    async def close(self) -> None:
        await self._stdin.aclose()
        with anyio.move_on_after(BRIDGE_IO_TIMEOUT_S):
            await self._process.wait()
        if self._process.returncode is None:
            self._process.terminate()
            await self._process.wait()


async def test_bridge_round_trips_initialize_and_tools_list(base_url: str) -> None:
    process = await anyio.open_process(
        [sys.executable, "-c", _BRIDGE_SCRIPT, f"{base_url}{MCP_PATH}"],
        env={"PYTHONPATH": str(SRC_DIR), "PATH": "/usr/bin:/bin"},
    )
    bridge = _BridgeProcess(process)
    try:
        with anyio.fail_after(BRIDGE_IO_TIMEOUT_S):
            await bridge.send(
                1,
                "initialize",
                {
                    "protocolVersion": LATEST_PROTOCOL_VERSION,
                    "capabilities": {},
                    "clientInfo": {"name": "bridge-test", "version": "0"},
                },
            )
            init = await bridge.receive()
            assert init["id"] == 1
            assert init["result"]["serverInfo"]["name"] == SERVER_NAME

            await bridge.send(None, "notifications/initialized", {})
            await bridge.send(2, "tools/list", {})
            listing = await bridge.receive()
            assert listing["id"] == 2
            assert [tool["name"] for tool in listing["result"]["tools"]] == [TOOL_NAME]
    finally:
        await bridge.close()
