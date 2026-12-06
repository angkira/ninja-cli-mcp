"""Streamable-HTTP-only transport: real uvicorn server, SDK client, stdio bridge."""

from __future__ import annotations

import contextlib
import json
import socket
import sys
import threading
import time
import urllib.error
import urllib.request
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING, Any, Final, cast

import anyio
import anyio.abc
import pytest
import uvicorn
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client
from mcp.server import Server, ServerRequestContext
from mcp.shared import _httpx_utils as httpx_utils
from mcp.shared.inbound import MCP_METHOD_HEADER, MCP_NAME_HEADER, MCP_PROTOCOL_VERSION_HEADER
from mcp.shared.message import ClientMessageMetadata, SessionMessage
from mcp.types import (
    CallToolRequestParams,
    CallToolResult,
    ListToolsResult,
    PaginatedRequestParams,
    TextContent,
    Tool,
)
from mcp_types import (
    PROTOCOL_VERSION_META_KEY,
    JSONRPCError,
    JSONRPCRequest,
    JSONRPCResponse,
)

from ninja_common.mcp_http import HEALTH_PATH, MCP_PATH, build_asgi_app
from ninja_common.stdio_bridge import (
    BridgeConnectionError,
    BridgeState,
    _fail_pending,
    stdio_to_streamable_http_bridge,
)


if TYPE_CHECKING:
    from collections.abc import Iterator

    from anyio.streams.memory import MemoryObjectReceiveStream, MemoryObjectSendStream


SERVER_NAME: Final = "transport-test"
TOOL_NAME: Final = "echo"
HOST: Final = "127.0.0.1"
STARTUP_TIMEOUT_S: Final = 10.0
BRIDGE_IO_TIMEOUT_S: Final = 20.0
LEGACY_VERSION: Final = "2025-11-25"
MODERN_VERSION: Final = "2026-07-28"
SRC_DIR: Final = Path(__file__).resolve().parents[2] / "src"

_BRIDGE_SCRIPT: Final = (
    "import sys\n"
    "from ninja_common.stdio_bridge import run_stdio_bridge\n"
    "run_stdio_bridge(sys.argv[1])\n"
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
                    description="Echo text back, optionally after a silent delay.",
                    input_schema={
                        "type": "object",
                        "properties": {
                            "text": {"type": "string"},
                            "delay": {"type": "number"},
                        },
                        "required": ["text"],
                    },
                )
            ]
        )

    async def call_tool(
        _ctx: ServerRequestContext[Any, Any], params: CallToolRequestParams
    ) -> CallToolResult:
        arguments = params.arguments or {}
        await anyio.sleep(float(arguments.get("delay", 0)))
        text = str(arguments.get("text", ""))
        return CallToolResult(content=[TextContent(type="text", text=f"echo:{text}")])

    return Server(SERVER_NAME, on_list_tools=list_tools, on_call_tool=call_tool)


@contextlib.contextmanager
def _running_server(port: int) -> Iterator[str]:
    """Run a real uvicorn server (in a thread) wrapping ``build_asgi_app``."""
    app = build_asgi_app(_build_server(), host=HOST)
    server = uvicorn.Server(
        uvicorn.Config(app, host=HOST, port=port, log_level="warning", timeout_graceful_shutdown=1)
    )
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()

    deadline = time.monotonic() + STARTUP_TIMEOUT_S
    while not server.started:
        if time.monotonic() > deadline or not thread.is_alive():
            server.should_exit = True
            raise RuntimeError("uvicorn test server failed to start")
        time.sleep(0.05)
    try:
        yield f"http://{HOST}:{port}"
    finally:
        server.should_exit = True
        thread.join(timeout=STARTUP_TIMEOUT_S)


@pytest.fixture(scope="module")
def base_url() -> Iterator[str]:
    """Module-wide server on a free port."""
    with _running_server(_free_port()) as url:
        yield url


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
        self.process = process
        self._stdin: anyio.abc.ByteSendStream = process.stdin
        self._stdout: anyio.abc.ByteReceiveStream = process.stdout
        self._buffer = b""

    @classmethod
    async def start(cls, url: str) -> _BridgeProcess:
        process = await anyio.open_process(
            [sys.executable, "-c", _BRIDGE_SCRIPT, url],
            env={"PYTHONPATH": str(SRC_DIR), "PATH": "/usr/bin:/bin"},
        )
        return cls(process)

    async def send(self, message_id: int | None, method: str, params: dict[str, Any]) -> None:
        message: dict[str, Any] = {"jsonrpc": "2.0", "method": method, "params": params}
        if message_id is not None:
            message["id"] = message_id
        await self._stdin.send(json.dumps(message).encode() + b"\n")

    async def close_stdin(self) -> None:
        await self._stdin.aclose()

    async def receive(self) -> dict[str, Any]:
        while b"\n" not in self._buffer:
            self._buffer += await self._stdout.receive()
        line, self._buffer = self._buffer.split(b"\n", 1)
        decoded: dict[str, Any] = json.loads(line)
        return decoded

    async def close(self) -> None:
        with contextlib.suppress(anyio.ClosedResourceError):
            await self._stdin.aclose()
        with anyio.move_on_after(BRIDGE_IO_TIMEOUT_S):
            await self.process.wait()
        if self.process.returncode is None:
            self.process.terminate()
            await self.process.wait()


def _legacy_initialize() -> dict[str, Any]:
    return {
        "protocolVersion": LEGACY_VERSION,
        "capabilities": {},
        "clientInfo": {"name": "bridge-test", "version": "0"},
    }


def _modern_params(**extra: Any) -> dict[str, Any]:
    return {
        "_meta": {
            PROTOCOL_VERSION_META_KEY: MODERN_VERSION,
            "io.modelcontextprotocol/clientInfo": {"name": "bridge-test", "version": "0"},
            "io.modelcontextprotocol/clientCapabilities": {},
        },
        **extra,
    }


async def test_bridge_round_trips_legacy_initialize_and_tools_list(base_url: str) -> None:
    bridge = await _BridgeProcess.start(f"{base_url}{MCP_PATH}")
    try:
        with anyio.fail_after(BRIDGE_IO_TIMEOUT_S):
            await bridge.send(1, "initialize", _legacy_initialize())
            init = await bridge.receive()
            assert init["id"] == 1
            assert init["result"]["serverInfo"]["name"] == SERVER_NAME

            await bridge.send(None, "notifications/initialized", {})
            await bridge.send(2, "tools/list", {})
            listing = await bridge.receive()
            assert listing["id"] == 2
            assert [tool["name"] for tool in listing["result"]["tools"]] == [TOOL_NAME]

            await bridge.send(3, "tools/call", {"name": TOOL_NAME, "arguments": {"text": "x"}})
            call = await bridge.receive()
            assert call["result"]["content"][0]["text"] == "echo:x"
    finally:
        await bridge.close()


async def test_bridge_carries_modern_stateless_requests(base_url: str) -> None:
    bridge = await _BridgeProcess.start(f"{base_url}{MCP_PATH}")
    try:
        with anyio.fail_after(BRIDGE_IO_TIMEOUT_S):
            await bridge.send(1, "tools/list", _modern_params())
            listing = await bridge.receive()
            assert "error" not in listing, listing
            assert [tool["name"] for tool in listing["result"]["tools"]] == [TOOL_NAME]

            await bridge.send(
                2, "tools/call", _modern_params(name=TOOL_NAME, arguments={"text": "modern"})
            )
            call = await bridge.receive()
            assert "error" not in call, call
            assert call["result"]["content"][0]["text"] == "echo:modern"
    finally:
        await bridge.close()


@pytest.mark.parametrize("modern", [False, True])
async def test_bridge_answers_in_flight_request_after_stdin_eof(
    base_url: str, modern: bool
) -> None:
    bridge = await _BridgeProcess.start(f"{base_url}{MCP_PATH}")
    try:
        with anyio.fail_after(BRIDGE_IO_TIMEOUT_S):
            params: dict[str, Any] = {
                "name": TOOL_NAME,
                "arguments": {"text": "late", "delay": 0.5},
            }
            if modern:
                await bridge.send(7, "tools/call", _modern_params(**params))
            else:
                await bridge.send(1, "initialize", _legacy_initialize())
                assert (await bridge.receive())["id"] == 1
                await bridge.send(None, "notifications/initialized", {})
                await bridge.send(7, "tools/call", params)
            await bridge.close_stdin()
            reply = await bridge.receive()
            assert reply["id"] == 7
            assert reply["result"]["content"][0]["text"] == "echo:late"
            await bridge.process.wait()
        assert bridge.process.returncode == 0
    finally:
        await bridge.close()


class _FakeStdin:
    """Async line source standing in for ``anyio.AsyncFile`` stdin."""

    def __init__(self, lines: MemoryObjectReceiveStream[str]) -> None:
        self._lines = lines

    def __aiter__(self) -> _FakeStdin:
        return self

    async def __anext__(self) -> str:
        try:
            return await self._lines.receive()
        except anyio.EndOfStream:
            raise StopAsyncIteration from None


class _FakeStdout:
    """Async sink standing in for ``anyio.AsyncFile`` stdout."""

    def __init__(self, out: MemoryObjectSendStream[str]) -> None:
        self._out = out

    async def write(self, text: str) -> None:
        await self._out.send(text)

    async def flush(self) -> None:
        return None


async def test_bridge_survives_silence_longer_than_sdk_read_timeout(
    base_url: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    short_default_s = 0.3
    silent_tool_s = 1.5
    monkeypatch.setattr(httpx_utils, "MCP_DEFAULT_SSE_READ_TIMEOUT", short_default_s)

    to_bridge_tx, to_bridge_rx = anyio.create_memory_object_stream[str](8)
    from_bridge_tx, from_bridge_rx = anyio.create_memory_object_stream[str](8)
    stdin = cast("anyio.AsyncFile[str]", _FakeStdin(to_bridge_rx))
    stdout = cast("anyio.AsyncFile[str]", _FakeStdout(from_bridge_tx))

    request = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "tools/call",
        "params": _modern_params(
            name=TOOL_NAME, arguments={"text": "slow", "delay": silent_tool_s}
        ),
    }
    with anyio.fail_after(BRIDGE_IO_TIMEOUT_S):
        async with anyio.create_task_group() as tg:
            tg.start_soon(
                partial(
                    stdio_to_streamable_http_bridge,
                    f"{base_url}{MCP_PATH}",
                    stdin=stdin,
                    stdout=stdout,
                )
            )
            await to_bridge_tx.send(json.dumps(request) + "\n")
            reply = json.loads(await from_bridge_rx.receive())
            await to_bridge_tx.aclose()
    assert "error" not in reply, reply
    assert reply["result"]["content"][0]["text"] == "echo:slow"


async def test_bridge_exits_non_zero_when_daemon_restarts_mid_session() -> None:
    port = _free_port()
    url = f"http://{HOST}:{port}{MCP_PATH}"
    bridge = await _BridgeProcess.start(url)
    try:
        with _running_server(port):
            with anyio.fail_after(BRIDGE_IO_TIMEOUT_S):
                await bridge.send(1, "initialize", _legacy_initialize())
                assert (await bridge.receive())["id"] == 1
                await bridge.send(None, "notifications/initialized", {})
        # The daemon restarted: every session is gone. Bridge stdin stays open.
        with _running_server(port), anyio.fail_after(BRIDGE_IO_TIMEOUT_S):
            await bridge.send(2, "tools/list", {})
            reply = await bridge.receive()
            assert reply["id"] == 2
            assert "error" in reply
            await bridge.process.wait()
        assert bridge.process.returncode == 1
        assert bridge.process.stderr is not None
        stderr = (await bridge.process.stderr.receive()).decode()
        assert "terminated" in stderr
    finally:
        await bridge.close()


async def test_bridge_state_answers_every_pending_request_on_transport_error() -> None:
    state = BridgeState()
    state.stamp(SessionMessage(JSONRPCRequest(jsonrpc="2.0", id=5, method="tools/list")))
    tx, rx = anyio.create_memory_object_stream[SessionMessage](4)
    await _fail_pending(state, tx, "boom")
    reply = rx.receive_nowait().message
    assert isinstance(reply, JSONRPCError)
    assert reply.id == 5
    assert "boom" in reply.error.message
    assert not state.pending


@pytest.mark.parametrize(
    ("method", "params", "expected_name"),
    [
        ("tools/list", {}, None),
        ("tools/call", {"name": "echo"}, "echo"),
        ("prompts/get", {"name": "p"}, "p"),
        ("resources/read", {"uri": "file:///x"}, "file:///x"),
        ("tasks/get", {"taskId": "t-1"}, "t-1"),
        ("tasks/update", {"taskId": "t-2"}, "t-2"),
        ("tasks/cancel", {"taskId": "t-3"}, "t-3"),
    ],
)
async def test_state_stamps_modern_headers_from_body(
    method: str, params: dict[str, Any], expected_name: str | None
) -> None:
    state = BridgeState()
    message = JSONRPCRequest(jsonrpc="2.0", id=1, method=method, params=_modern_params(**params))
    stamped = state.stamp(SessionMessage(message))
    assert isinstance(stamped.metadata, ClientMessageMetadata)
    headers = stamped.metadata.headers
    assert headers is not None
    assert headers[MCP_PROTOCOL_VERSION_HEADER] == MODERN_VERSION
    assert headers[MCP_METHOD_HEADER] == method
    assert headers.get(MCP_NAME_HEADER) == expected_name


async def test_state_stamps_negotiated_version_on_legacy_requests() -> None:
    state = BridgeState()
    init = SessionMessage(JSONRPCRequest(jsonrpc="2.0", id=1, method="initialize", params={}))
    assert state.stamp(init).metadata is None
    state.observe_response(
        SessionMessage(
            JSONRPCResponse(jsonrpc="2.0", id=1, result={"protocolVersion": LEGACY_VERSION})
        )
    )
    later = state.stamp(SessionMessage(JSONRPCRequest(jsonrpc="2.0", id=2, method="tools/list")))
    assert isinstance(later.metadata, ClientMessageMetadata)
    assert later.metadata.headers == {MCP_PROTOCOL_VERSION_HEADER: LEGACY_VERSION}
