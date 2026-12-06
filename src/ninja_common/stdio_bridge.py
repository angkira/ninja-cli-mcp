"""Transparent stdio <-> Streamable HTTP bridge for the ninja MCP daemons.

Hosts that only speak stdio launch ``ninja-mcp daemon connect <module>``; this
module relays their JSON-RPC traffic to the daemon's ``/mcp`` endpoint using the
MCP SDK's own stdio server and Streamable HTTP client transports.

The SDK HTTP client only emits the routing headers (``MCP-Protocol-Version``,
``Mcp-Method``, ``Mcp-Name``) when a message carries ``ClientMessageMetadata``,
which a stdio-sourced message never does. :class:`BridgeState` therefore derives
them from each JSON-RPC body, so both protocol eras work through the bridge:

- modern stateless (``2026-07-28``): the version comes from
  ``params._meta["io.modelcontextprotocol/protocolVersion"]``;
- legacy (session based): the version negotiated by ``initialize`` is attached
  to every later message, and the SDK transport echoes ``Mcp-Session-Id``.
"""

from __future__ import annotations

import logging
import os
import sys
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import TYPE_CHECKING, BinaryIO, Final, NoReturn, cast
from urllib.parse import urlparse

import anyio
import httpx2
from mcp.client.streamable_http import streamable_http_client
from mcp.server.stdio import stdio_server
from mcp.shared._httpx_utils import create_mcp_http_client
from mcp.shared.inbound import (
    MCP_METHOD_HEADER,
    MCP_NAME_HEADER,
    MCP_PROTOCOL_VERSION_HEADER,
    NAME_BEARING_METHODS,
    encode_header_value,
)
from mcp.shared.message import ClientMessageMetadata, SessionMessage
from mcp_types import (
    INTERNAL_ERROR,
    PROTOCOL_VERSION_META_KEY,
    ErrorData,
    JSONRPCError,
    JSONRPCNotification,
    JSONRPCRequest,
    JSONRPCResponse,
    RequestId,
)


if TYPE_CHECKING:
    from collections.abc import Mapping

    from anyio.streams.memory import MemoryObjectSendStream


logger = logging.getLogger(__name__)

#: Default TCP ports for URLs that omit one.
HTTP_DEFAULT_PORT: Final = 80
HTTPS_DEFAULT_PORT: Final = 443

#: Streamable HTTP path of every module daemon.
DAEMON_MCP_PATH: Final = "/mcp"

#: How long the bridge waits for the daemon's TCP port to accept a connection.
BRIDGE_CONNECT_TIMEOUT_S: Final = 5.0

#: Connect/write/pool timeout of the bridge's HTTP client.
BRIDGE_HTTP_TIMEOUT_S: Final = 30.0

#: Read timeout of the bridge's HTTP client. ``None`` = unbounded: a tool may
#: legitimately stay silent for longer than the SDK's 300 s default, and the
#: host (not the bridge) owns request deadlines.
BRIDGE_READ_TIMEOUT_S: Final[float | None] = None

#: After stdin closes, how long to wait for answers to in-flight requests.
BRIDGE_DRAIN_TIMEOUT_S: Final = 30.0

#: Tasks-extension methods (SEP-2663) whose ``Mcp-Name`` is the task id.
TASK_NAME_BEARING_METHODS: Final[Mapping[str, str]] = MappingProxyType(
    {"tasks/get": "taskId", "tasks/update": "taskId", "tasks/cancel": "taskId"}
)

#: Method -> params key mirrored as ``Mcp-Name``: the SDK's table plus tasks.
BRIDGE_NAME_BEARING_METHODS: Final[Mapping[str, str]] = MappingProxyType(
    {**NAME_BEARING_METHODS, **TASK_NAME_BEARING_METHODS}
)

#: HTTP status a Streamable HTTP server answers for a session it no longer knows.
SESSION_GONE_STATUS: Final = 404

#: Header carrying the MCP session id (lowercase, as exposed by httpx2).
SESSION_ID_HEADER: Final = "mcp-session-id"

#: After the daemon reports the session gone, how long to wait for the host to
#: receive the resulting error answers before exiting.
SESSION_LOST_FLUSH_TIMEOUT_S: Final = 2.0

#: Result key carrying the negotiated version in a legacy ``initialize`` result.
INITIALIZE_METHOD: Final = "initialize"
_PROTOCOL_VERSION_RESULT_KEY: Final = "protocolVersion"
_META_KEY: Final = "_meta"


class InterruptibleStdin:
    """Async line source over a binary stream that can be stopped from outside.

    The SDK's default stdin wrapper reads in a shielded worker thread, so the
    bridge could not exit on a daemon-side failure while the host keeps stdin
    open. :meth:`stop` ends iteration and abandons the blocked read.
    """

    def __init__(self, stream: BinaryIO) -> None:
        self._stream = stream
        self._stopped = anyio.Event()

    def stop(self) -> None:
        """Make iteration end, even while a read is blocked."""
        self._stopped.set()

    def __aiter__(self) -> InterruptibleStdin:
        return self

    async def __anext__(self) -> str:
        if self._stopped.is_set():
            raise StopAsyncIteration
        lines: list[bytes] = []

        async def read(scope: anyio.CancelScope) -> None:
            lines.append(
                await anyio.to_thread.run_sync(self._stream.readline, abandon_on_cancel=True)
            )
            scope.cancel()

        async def watch_stop(scope: anyio.CancelScope) -> None:
            await self._stopped.wait()
            scope.cancel()

        async with anyio.create_task_group() as tg:
            tg.start_soon(read, tg.cancel_scope)
            tg.start_soon(watch_stop, tg.cancel_scope)
        if not lines or not lines[0]:
            raise StopAsyncIteration
        return lines[0].decode("utf-8", errors="replace")


class BridgeConnectionError(RuntimeError):
    """Raised when the daemon behind a bridge cannot be reached."""


class BridgeSessionLostError(RuntimeError):
    """Raised when the daemon reports the MCP session gone (e.g. it restarted).

    The host should respawn the bridge, which opens a fresh session.
    """


async def _ensure_daemon_reachable(url: str) -> None:
    """Fail fast when nothing accepts TCP connections at ``url``.

    Args:
        url: Streamable HTTP endpoint of the daemon.

    Raises:
        BridgeConnectionError: The URL has no host/port, or the connection is
            refused or times out.
    """
    parsed = urlparse(url)
    if parsed.hostname is None:
        raise BridgeConnectionError(f"Invalid daemon URL: {url}")
    default_port = HTTPS_DEFAULT_PORT if parsed.scheme == "https" else HTTP_DEFAULT_PORT
    port = parsed.port or default_port
    try:
        with anyio.fail_after(BRIDGE_CONNECT_TIMEOUT_S):
            stream = await anyio.connect_tcp(parsed.hostname, port)
    except (OSError, TimeoutError) as e:
        raise BridgeConnectionError(f"Cannot reach daemon at {url}: {e}") from e
    await stream.aclose()


def _modern_version(message: JSONRPCRequest | JSONRPCNotification) -> str | None:
    """Return the per-request modern protocol version carried in ``params._meta``."""
    params = message.params
    if not isinstance(params, dict):
        return None
    meta = params.get(_META_KEY)
    if not isinstance(meta, dict):
        return None
    version = meta.get(PROTOCOL_VERSION_META_KEY)
    return version if isinstance(version, str) else None


def _error_response(
    request_id: RequestId, message: str, code: int = INTERNAL_ERROR
) -> SessionMessage:
    """Build a JSON-RPC error response for ``request_id``."""
    return SessionMessage(
        JSONRPCError(jsonrpc="2.0", id=request_id, error=ErrorData(code=code, message=message))
    )


@dataclass
class BridgeState:
    """Per-bridge protocol state: outbound header stamping and in-flight tracking."""

    negotiated_version: str | None = None
    pending: set[RequestId] = field(default_factory=set)
    _initialize_ids: set[RequestId] = field(default_factory=set)
    _idle: anyio.Event = field(default_factory=anyio.Event)

    def __post_init__(self) -> None:
        self._idle.set()

    def stamp(self, item: SessionMessage) -> SessionMessage:
        """Attach the routing headers the SDK client would have stamped.

        Also records outstanding request ids so answers can be awaited.
        """
        message = item.message
        if isinstance(message, JSONRPCRequest):
            self._track(message)
        if not isinstance(message, JSONRPCRequest | JSONRPCNotification):
            return self._with_headers(item, self._legacy_headers())

        modern = _modern_version(message)
        if modern is None:
            return self._with_headers(item, self._legacy_headers())

        headers = {MCP_PROTOCOL_VERSION_HEADER: modern, MCP_METHOD_HEADER: message.method}
        name_key = BRIDGE_NAME_BEARING_METHODS.get(message.method)
        params = message.params
        if name_key is not None and isinstance(params, dict):
            name = params.get(name_key)
            if isinstance(name, str):
                headers[MCP_NAME_HEADER] = encode_header_value(name)
        return self._with_headers(item, headers)

    def _legacy_headers(self) -> dict[str, str]:
        if self.negotiated_version is None:
            return {}
        return {MCP_PROTOCOL_VERSION_HEADER: self.negotiated_version}

    @staticmethod
    def _with_headers(item: SessionMessage, headers: dict[str, str]) -> SessionMessage:
        if not headers:
            return item
        return SessionMessage(item.message, ClientMessageMetadata(headers=headers))

    def _track(self, request: JSONRPCRequest) -> None:
        if not self.pending:
            self._idle = anyio.Event()
        self.pending.add(request.id)
        if request.method == INITIALIZE_METHOD:
            self._initialize_ids.add(request.id)

    def observe_response(self, message: SessionMessage) -> None:
        """Record a daemon-to-host message: settle ids, learn the legacy version."""
        body = message.message
        if not isinstance(body, JSONRPCResponse | JSONRPCError):
            return
        if body.id is None:
            return
        if body.id in self._initialize_ids:
            self._initialize_ids.discard(body.id)
            if isinstance(body, JSONRPCResponse):
                version = body.result.get(_PROTOCOL_VERSION_RESULT_KEY)
                if isinstance(version, str):
                    self.negotiated_version = version
        self.pending.discard(body.id)
        if not self.pending:
            self._idle.set()

    async def wait_idle(self) -> None:
        """Wait until every outstanding request has been answered."""
        await self._idle.wait()


async def _fail_pending(
    state: BridgeState, sink: MemoryObjectSendStream[SessionMessage], reason: str
) -> None:
    """Answer every outstanding request with a JSON-RPC error."""
    for request_id in sorted(state.pending, key=str):
        reply = _error_response(request_id, reason)
        await sink.send(reply)
        state.observe_response(reply)


async def stdio_to_streamable_http_bridge(
    url: str,
    *,
    stdin: anyio.AsyncFile[str] | None = None,
    stdout: anyio.AsyncFile[str] | None = None,
    read_timeout_s: float | None = BRIDGE_READ_TIMEOUT_S,
    drain_timeout_s: float = BRIDGE_DRAIN_TIMEOUT_S,
) -> None:
    """Bridge an MCP client on stdio to a daemon's Streamable HTTP endpoint.

    Every JSON-RPC message (requests, responses, notifications such as
    progress) is relayed in both directions; only the HTTP routing headers are
    added. When stdin closes the bridge stops sending but waits (up to
    ``drain_timeout_s``) for answers to in-flight requests before exiting.

    Args:
        url: Streamable HTTP endpoint (e.g. ``http://127.0.0.1:8100/mcp``).
        stdin: Optional stdin substitute (defaults to the process stdin).
        stdout: Optional stdout substitute (defaults to the process stdout).
        read_timeout_s: HTTP read timeout; ``None`` disables it.
        drain_timeout_s: Cap on waiting for in-flight answers after stdin EOF.

    Raises:
        BridgeConnectionError: The daemon is unreachable.
        BridgeSessionLostError: The daemon no longer knows the session.
    """
    await _ensure_daemon_reachable(url)

    interruptible: InterruptibleStdin | None = None
    if stdin is None:
        interruptible = InterruptibleStdin(sys.stdin.buffer)
        stdin = cast("anyio.AsyncFile[str]", interruptible)

    state = BridgeState()
    session_lost = anyio.Event()
    timeout = httpx2.Timeout(BRIDGE_HTTP_TIMEOUT_S, read=read_timeout_s)

    async def note_session_gone(response: httpx2.Response) -> None:
        # A 404 on a request that carried a session id means the daemon forgot
        # the session (typically a restart); only a fresh bridge can recover.
        if (
            response.status_code == SESSION_GONE_STATUS
            and SESSION_ID_HEADER in response.request.headers
        ):
            session_lost.set()

    async with (
        stdio_server(stdin=stdin, stdout=stdout) as (stdio_read, stdio_write),
        create_mcp_http_client(timeout=timeout) as http_client,
        streamable_http_client(url, http_client=http_client) as (http_read, http_write),
    ):
        http_client.event_hooks["response"].append(note_session_gone)
        try:
            async with anyio.create_task_group() as tg:

                async def host_to_daemon() -> None:
                    async for item in stdio_read:
                        if isinstance(item, Exception):
                            logger.error(f"Bridge: invalid message from host: {item}")
                            continue
                        stamped = state.stamp(item)
                        try:
                            await http_write.send(stamped)
                        except (anyio.ClosedResourceError, anyio.BrokenResourceError) as e:
                            logger.error(f"Bridge: cannot send to daemon: {e}")
                            if isinstance(item.message, JSONRPCRequest):
                                reply = _error_response(
                                    item.message.id, f"Bridge transport closed: {e}"
                                )
                                await stdio_write.send(reply)
                                state.observe_response(reply)
                    with anyio.move_on_after(drain_timeout_s):
                        await state.wait_idle()
                    tg.cancel_scope.cancel()

                async def daemon_to_host() -> None:
                    async for item in http_read:
                        if isinstance(item, Exception):
                            logger.error(f"Bridge: daemon transport error: {item}")
                            await _fail_pending(
                                state, stdio_write, f"Bridge transport error: {item}"
                            )
                            continue
                        # Settle only after the host has the answer: settling
                        # first would let the drain finish and cancel the send.
                        await stdio_write.send(item)
                        state.observe_response(item)
                    tg.cancel_scope.cancel()

                async def exit_on_session_loss() -> None:
                    await session_lost.wait()
                    # Let the error answers for in-flight requests reach the host.
                    with anyio.move_on_after(SESSION_LOST_FLUSH_TIMEOUT_S):
                        await state.wait_idle()
                    tg.cancel_scope.cancel()

                tg.start_soon(exit_on_session_loss)
                tg.start_soon(host_to_daemon)
                tg.start_soon(daemon_to_host)
        finally:
            # Close the host-facing writer so the SDK stdio task group can end.
            if interruptible is not None:
                interruptible.stop()
            with anyio.CancelScope(shield=True):
                await stdio_write.aclose()
                await http_write.aclose()

    if session_lost.is_set():
        raise BridgeSessionLostError(
            f"Daemon session at {url} was terminated (daemon restarted?); reconnect the bridge"
        )


#: Process exit code for any bridge failure.
BRIDGE_FAILURE_EXIT_CODE: Final = 1


def run_stdio_bridge(url: str) -> NoReturn:
    """Run the bridge to completion as a CLI and terminate the process.

    Exit code ``0`` means the host closed the connection normally; ``1`` means
    the daemon was unreachable or the session was lost, after a clear message
    on stderr, so the host can respawn the bridge.

    The process is ended with ``os._exit`` after flushing the standard
    streams: when the daemon side fails first, a stdin read may still be
    blocked in a worker thread, which would otherwise keep the interpreter
    from shutting down.

    Args:
        url: Streamable HTTP endpoint of the daemon.
    """
    code = 0
    try:
        anyio.run(stdio_to_streamable_http_bridge, url)
    except (BridgeConnectionError, BridgeSessionLostError) as e:
        print(f"Error: {e}", file=sys.stderr)
        code = BRIDGE_FAILURE_EXIT_CODE
    sys.stdout.flush()
    sys.stderr.flush()
    os._exit(code)
