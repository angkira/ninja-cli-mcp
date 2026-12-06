"""Task status push: ``notifications/tasks`` over ``subscriptions/listen``.

Spec: ext-tasks 2026-07-28, "Task Status Notifications" — the client lists
``notifications.taskIds`` on ``subscriptions/listen``; the acknowledgement
echoes the honoured ``taskIds``; each ``notifications/tasks`` carries the full
``DetailedTask`` (what ``tasks/get`` returns); a client that did not declare
``io.modelcontextprotocol/tasks`` gets ``-32021``.

The end-to-end tests serve a lowlevel ``Server`` wired exactly like the four
ninja servers (``build_protocol_extensions`` + ``apply_extensions`` +
``on_subscriptions_listen``) over a real uvicorn ``/mcp`` on a free port, and
speak raw 2026-07-28 JSON-RPC over HTTP/SSE — the SDK client's ``listen()``
only surfaces the core change events, not extension notifications.
"""

from __future__ import annotations

import asyncio
import importlib
import json
import socket
from contextlib import asynccontextmanager
from itertools import count
from typing import TYPE_CHECKING, Any

import httpx
import pytest
import uvicorn
from mcp.server import Server, ServerRequestContext
from mcp.types import (
    CallToolRequestParams,
    CallToolResult,
    ListToolsResult,
    PaginatedRequestParams,
    TextContent,
    Tool,
)

from ninja_common.mcp_ext.apply import apply_extensions
from ninja_common.mcp_ext.models import TASK_STATUS_COMPLETED, TaskChanged
from ninja_common.mcp_ext.task_push import (
    SUBSCRIPTIONS_LISTEN_METHOD,
    TASK_IDS_FILTER_KEY,
    InMemoryTaskEventBus,
)
from ninja_common.mcp_ext.tasks_store import SqliteTaskStore
from ninja_common.mcp_ext.wiring import build_protocol_extensions


if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Awaitable, Callable
    from pathlib import Path

    from mcp.server.context import HandlerResult


PROTOCOL = "2026-07-28"
TASKS_EXTENSION = "io.modelcontextprotocol/tasks"
SUBSCRIPTION_ID_KEY = "io.modelcontextprotocol/subscriptionId"
ACK_METHOD = "notifications/subscriptions/acknowledged"
TASKS_NOTIFICATION = "notifications/tasks"
MISSING_CAPABILITY = -32021
SLOW_TOOL = "slow_tool"
FRAME_TIMEOUT = 10.0


# --------------------------------------------------------------------------- #
# Server under test
# --------------------------------------------------------------------------- #


class PushHarness:
    """A server wired like the ninja servers, with a tool the test releases."""

    def __init__(self, db_path: Path) -> None:
        self.release = asyncio.Event()
        self.events = InMemoryTaskEventBus()
        self.store = SqliteTaskStore(db_path, events=self.events)
        extensions = build_protocol_extensions(
            "push-test", self.store, [SLOW_TOOL], task_events=self.events
        )
        self.tasks_ext = extensions.tasks_ext

        async def list_tools(
            _ctx: ServerRequestContext[Any, Any], _params: PaginatedRequestParams | None
        ) -> ListToolsResult:
            return ListToolsResult(
                tools=[Tool(name=SLOW_TOOL, input_schema={"type": "object", "properties": {}})]
            )

        async def call_tool(
            _ctx: ServerRequestContext[Any, Any], _params: CallToolRequestParams
        ) -> CallToolResult:
            await self.release.wait()
            return CallToolResult(content=[TextContent(type="text", text="slow done")])

        async def call_tool_with_tasks(
            ctx: ServerRequestContext[Any, Any], params: CallToolRequestParams
        ) -> HandlerResult:
            async def call_next(_ctx: ServerRequestContext[Any, Any]) -> HandlerResult:
                return await call_tool(ctx, params)

            return await extensions.tasks_ext.intercept_tool_call(params, ctx, call_next)

        self.server: Server[Any] = Server(
            "push-test",
            on_list_tools=list_tools,
            on_call_tool=call_tool_with_tasks,
            on_list_resources=extensions.on_list_resources,
            on_read_resource=extensions.on_read_resource,
            on_subscriptions_listen=extensions.on_subscriptions_listen,
        )
        apply_extensions(self.server, [extensions.skills_ext, extensions.tasks_ext])


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


@asynccontextmanager
async def serve_http(server: Server[Any]) -> AsyncIterator[str]:
    """Serve *server*'s streamable-HTTP app on a free port; yield the ``/mcp`` URL."""
    port = _free_port()
    app = server.streamable_http_app(host="127.0.0.1")
    config = uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning", lifespan="on")
    uv = uvicorn.Server(config)
    runner = asyncio.create_task(uv.serve())
    try:
        for _ in range(200):
            if uv.started:
                break
            await asyncio.sleep(0.025)
        assert uv.started, "uvicorn did not start"
        yield f"http://127.0.0.1:{port}/mcp"
    finally:
        uv.should_exit = True
        await asyncio.wait_for(runner, timeout=10)


@pytest.fixture
async def harness(tmp_path: Path) -> PushHarness:
    return PushHarness(tmp_path / "tasks.db")


# --------------------------------------------------------------------------- #
# Raw 2026-07-28 client
# --------------------------------------------------------------------------- #


class RawClient:
    """Minimal 2026-07-28 HTTP client: every request carries the ``_meta`` envelope."""

    def __init__(self, http: httpx.AsyncClient, url: str, *, declare_tasks: bool) -> None:
        self._http = http
        self._url = url
        self._ids = count(1)
        extensions = {TASKS_EXTENSION: {}} if declare_tasks else {}
        self._capabilities: dict[str, Any] = {"extensions": extensions}

    def envelope(
        self, method: str, params: dict[str, Any], name: str | None = None
    ) -> tuple[int, dict[str, Any], dict[str, str]]:
        request_id = next(self._ids)
        body = {
            "jsonrpc": "2.0",
            "id": request_id,
            "method": method,
            "params": {
                **params,
                "_meta": {
                    "io.modelcontextprotocol/protocolVersion": PROTOCOL,
                    "io.modelcontextprotocol/clientCapabilities": self._capabilities,
                    "io.modelcontextprotocol/clientInfo": {"name": "push-test", "version": "1"},
                },
            },
        }
        headers = {
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
            "MCP-Protocol-Version": PROTOCOL,
            "Mcp-Method": method,
        }
        if name is not None:
            headers["Mcp-Name"] = name
        return request_id, body, headers

    async def request(
        self, method: str, params: dict[str, Any], name: str | None = None
    ) -> dict[str, Any]:
        """Send one request and return its JSON-RPC response message."""
        request_id, body, headers = self.envelope(method, params, name)
        response = await self._http.post(self._url, json=body, headers=headers)
        if response.headers["content-type"].startswith("application/json"):
            # JSON-RPC errors may ride a 4xx status (the SDK maps error codes).
            message: dict[str, Any] = response.json()
            return message
        for frame in _parse_sse(response.text):
            if frame.get("id") == request_id:
                return frame
        raise AssertionError(f"no response for {method}: {response.text}")

    @asynccontextmanager
    async def listen(
        self, notifications: dict[str, Any]
    ) -> AsyncIterator[tuple[int, Callable[[], Awaitable[dict[str, Any]]]]]:
        """Open ``subscriptions/listen``; yield ``(subscription_id, next_frame)``."""
        request_id, body, headers = self.envelope(
            SUBSCRIPTIONS_LISTEN_METHOD, {"notifications": notifications}
        )
        async with self._http.stream("POST", self._url, json=body, headers=headers) as response:
            assert response.status_code == 200
            frames = _sse_frames(response)

            async def next_frame() -> dict[str, Any]:
                return await asyncio.wait_for(anext(frames), FRAME_TIMEOUT)

            yield request_id, next_frame


def _parse_sse(text: str) -> list[dict[str, Any]]:
    """Decode every ``data:`` payload of a buffered SSE body."""
    return [
        json.loads(line[len("data:") :].strip())
        for line in text.splitlines()
        if line.startswith("data:") and line[len("data:") :].strip()
    ]


async def _sse_frames(response: httpx.Response) -> AsyncIterator[dict[str, Any]]:
    """Yield JSON-RPC messages from a live SSE response (comments are keepalives)."""
    data: list[str] = []
    async for line in response.aiter_lines():
        if line.startswith("data:"):
            data.append(line[len("data:") :].strip())
        elif not line and data:
            yield json.loads("\n".join(data))
            data = []
    if data:
        yield json.loads("\n".join(data))


@asynccontextmanager
async def client_for(harness: PushHarness, *, declare_tasks: bool) -> AsyncIterator[RawClient]:
    async with serve_http(harness.server) as url, httpx.AsyncClient(timeout=30) as http:
        yield RawClient(http, url, declare_tasks=declare_tasks)


async def start_task(client: RawClient) -> str:
    response = await client.request(
        "tools/call", {"name": SLOW_TOOL, "arguments": {}}, name=SLOW_TOOL
    )
    result = response["result"]
    assert result["resultType"] == "task", result
    task_id: str = result["taskId"]
    return task_id


def _without(frame_params: dict[str, Any], *keys: str) -> dict[str, Any]:
    return {key: value for key, value in frame_params.items() if key not in keys}


# --------------------------------------------------------------------------- #
# End-to-end over HTTP
# --------------------------------------------------------------------------- #


async def test_listen_pushes_full_task_state_until_completed(harness: PushHarness) -> None:
    async with client_for(harness, declare_tasks=True) as client:
        task_id = await start_task(client)

        async with client.listen({TASK_IDS_FILTER_KEY: [task_id, "no-such-task"]}) as (
            subscription_id,
            next_frame,
        ):
            ack = await next_frame()
            assert ack["method"] == ACK_METHOD
            # Only the known task is honoured; the unknown id is omitted.
            assert ack["params"]["notifications"] == {TASK_IDS_FILTER_KEY: [task_id]}
            assert ack["params"]["_meta"][SUBSCRIPTION_ID_KEY] == subscription_id

            snapshot = await next_frame()
            assert snapshot["method"] == TASKS_NOTIFICATION
            assert snapshot["params"]["taskId"] == task_id
            assert snapshot["params"]["status"] == "working"
            assert snapshot["params"]["_meta"][SUBSCRIPTION_ID_KEY] == subscription_id

            # Changes to a task nobody subscribed to produce no frame on this stream.
            other = await harness.store.create_task()
            await harness.store.update_task(other.task_id, status_message="unrelated")

            # A status-message (progress) update is pushed too.
            await harness.store.update_task(task_id, status_message="halfway")
            progress = await next_frame()
            assert progress["method"] == TASKS_NOTIFICATION
            assert progress["params"]["status"] == "working"
            assert progress["params"]["statusMessage"] == "halfway"

            harness.release.set()
            done = await next_frame()
            assert done["method"] == TASKS_NOTIFICATION
            assert done["params"]["status"] == TASK_STATUS_COMPLETED
            assert done["params"]["result"]["content"] == [{"type": "text", "text": "slow done"}]
            assert "resultType" not in done["params"]

            # Every honoured task is terminal: the server ends the stream gracefully.
            closing = await next_frame()
            assert closing["id"] == subscription_id
            assert closing["result"]["_meta"][SUBSCRIPTION_ID_KEY] == subscription_id

        # Polling stays authoritative and agrees with the push, field for field.
        polled = await client.request("tasks/get", {"taskId": task_id}, name=task_id)
        assert _without(polled["result"], "resultType", "_meta") == _without(
            done["params"], "_meta"
        )


async def test_listen_on_terminal_task_sends_snapshot_then_closes(harness: PushHarness) -> None:
    async with client_for(harness, declare_tasks=True) as client:
        harness.release.set()
        task_id = await start_task(client)
        await harness.tasks_ext.wait_for(task_id, timeout=FRAME_TIMEOUT)

        async with client.listen({TASK_IDS_FILTER_KEY: [task_id]}) as (subscription_id, next_frame):
            assert (await next_frame())["method"] == ACK_METHOD
            snapshot = await next_frame()
            assert snapshot["params"]["status"] == TASK_STATUS_COMPLETED
            closing = await next_frame()
            assert closing["id"] == subscription_id


async def test_non_declaring_client_is_refused_task_notifications(harness: PushHarness) -> None:
    task = await harness.store.create_task()
    async with client_for(harness, declare_tasks=False) as client:
        response = await client.request(
            SUBSCRIPTIONS_LISTEN_METHOD, {"notifications": {TASK_IDS_FILTER_KEY: [task.task_id]}}
        )

    assert "result" not in response
    assert response["error"]["code"] == MISSING_CAPABILITY
    assert response["error"]["data"]["requiredCapabilities"] == {
        "extensions": {TASKS_EXTENSION: {}}
    }


@pytest.mark.parametrize("declare_tasks", [True, False])
async def test_unsupported_filter_kinds_are_not_acknowledged(
    harness: PushHarness, declare_tasks: bool
) -> None:
    async with (
        client_for(harness, declare_tasks=declare_tasks) as client,
        client.listen({"toolsListChanged": True}) as (subscription_id, next_frame),
    ):
        ack = await next_frame()
        assert ack["method"] == ACK_METHOD
        assert ack["params"]["notifications"] == {}
        # Nothing was honoured, so nothing can ever be sent: graceful close.
        closing = await next_frame()
        assert closing["id"] == subscription_id


async def test_discover_advertises_tasks_extension(harness: PushHarness) -> None:
    async with client_for(harness, declare_tasks=True) as client:
        response = await client.request("server/discover", {})

    capabilities = response["result"]["capabilities"]
    assert TASKS_EXTENSION in capabilities["extensions"]


# --------------------------------------------------------------------------- #
# Store -> bus seam
# --------------------------------------------------------------------------- #


async def test_store_publishes_status_and_message_changes(tmp_path: Path) -> None:
    bus = InMemoryTaskEventBus()
    seen: list[TaskChanged] = []
    bus.subscribe(seen.append)
    store = SqliteTaskStore(tmp_path / "tasks.db", events=bus)

    task = await store.create_task()
    await store.update_task(task.task_id, status_message="step 1")
    await store.update_task(task.task_id, status=TASK_STATUS_COMPLETED)
    # Terminal rows are immutable: a late update writes nothing and publishes nothing.
    await store.update_task(task.task_id, status_message="late")

    assert seen == [TaskChanged(task.task_id), TaskChanged(task.task_id)]


async def test_bus_isolates_a_raising_listener() -> None:
    bus = InMemoryTaskEventBus()
    seen: list[TaskChanged] = []

    def broken(_event: TaskChanged) -> None:
        raise RuntimeError("listener bug")

    bus.subscribe(broken)
    unsubscribe = bus.subscribe(seen.append)
    await bus.publish(TaskChanged("t1"))
    unsubscribe()
    unsubscribe()  # idempotent
    await bus.publish(TaskChanged("t2"))

    assert seen == [TaskChanged("t1")]


# --------------------------------------------------------------------------- #
# Wiring of the four real servers
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    "module",
    ["ninja_coder.server", "ninja_researcher.server", "ninja_secretary.server", "ninja_agent.server"],
)
def test_every_server_serves_task_push(
    module: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("NINJA_TASKS_DB", str(tmp_path / "tasks.db"))
    server = importlib.import_module(module).create_server()

    assert server.get_request_handler(SUBSCRIPTIONS_LISTEN_METHOD) is not None
    assert TASKS_EXTENSION in server.extensions
