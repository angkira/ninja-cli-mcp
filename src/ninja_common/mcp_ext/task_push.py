"""Task status push for the Tasks extension (``notifications/tasks`` over ``subscriptions/listen``).

The ext-tasks specification (2026-07-28, "Task Status Notifications") lets a
server push task state instead of making clients poll ``tasks/get``:

* the client opens ``subscriptions/listen`` with
  ``params.notifications.taskIds = [<taskId>, ...]``;
* the server's first frame is ``notifications/subscriptions/acknowledged``
  whose ``notifications.taskIds`` is the subset it agreed to report on;
* every change is pushed as ``notifications/tasks`` whose params are the full
  ``DetailedTask`` — identical to what ``tasks/get`` would return — with the
  listen request's JSON-RPC id under ``_meta["io.modelcontextprotocol/subscriptionId"]``;
* a client that asks for ``taskIds`` without declaring
  ``io.modelcontextprotocol/tasks`` gets ``-32021``.

This module holds the two halves of that flow:

* :class:`InMemoryTaskEventBus` — the in-process fan-out the durable store
  publishes :class:`~ninja_common.mcp_ext.models.TaskChanged` events on (the
  store's injected :class:`~ninja_common.mcp_ext.tasks_store.TaskEventSink`);
* :class:`TasksListenHandler` — the ``subscriptions/listen`` request handler
  that turns those events into stamped ``notifications/tasks`` frames.

Polling stays the source of truth: the push path re-reads the store through
the same renderer ``tasks/get`` uses, so both always agree.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from typing import TYPE_CHECKING, Any, Final, Protocol, cast

import anyio
import anyio.lowlevel
import anyio.streams.memory
from mcp.server.mcpserver import require_client_extension
from mcp.shared.exceptions import MCPError
from mcp.shared.subscriptions import SUBSCRIPTION_ID_META_KEY
from mcp_types import (
    INTERNAL_ERROR,
    INVALID_PARAMS,
    INVALID_REQUEST,
    METHOD_NOT_FOUND,
    SubscriptionFilter,
    SubscriptionsAcknowledgedNotification,
    SubscriptionsAcknowledgedNotificationParams,
    SubscriptionsListenRequestParams,
    SubscriptionsListenResult,
)

from ninja_common.mcp_ext.models import (
    GetTaskResult,
    TaskChanged,
    TaskStatusNotification,
    TaskStatusNotificationParams,
    is_terminal,
)
from ninja_common.mcp_ext.protocol import PROTOCOL_2026, TASKS_EXTENSION_ID


if TYPE_CHECKING:
    from mcp.server.context import ServerRequestContext
    from mcp_types import ServerNotification


logger = logging.getLogger(__name__)

#: Request method that opens a notification stream (2026-07-28 core).
SUBSCRIPTIONS_LISTEN_METHOD: Final = "subscriptions/listen"

#: Key the Tasks extension merges into the ``subscriptions/listen`` filter and
#: its acknowledgement (ext-tasks ``TaskSubscriptionNotifications.taskIds``).
TASK_IDS_FILTER_KEY: Final = "taskIds"

#: ``GetTaskResult`` field that is a result discriminator, not task state.
_RESULT_TYPE_FIELD: Final = "resultType"

#: Default per-stream backlog; a stream whose client stops reading is ended.
DEFAULT_MAX_BUFFERED_EVENTS: Final = 1024

#: Default cap on concurrently open listen streams per handler.
DEFAULT_MAX_SUBSCRIPTIONS: Final = 1024

#: Default cap on concurrently open listen streams that watch no task. They are
#: held open until the client cancels, so they get their own small cap and can
#: never starve the task streams' slots.
DEFAULT_MAX_IDLE_SUBSCRIPTIONS: Final = 32

#: Seconds a stream waits for a store event before re-reading its pending tasks.
#: Catches changes that publish nothing: lazy TTL expiry, writes by another
#: process sharing ``NINJA_TASKS_DB``, or a custom store without an event sink.
DEFAULT_RECONCILE_INTERVAL_SECONDS: Final = 5.0

TaskChangedListener = Callable[[TaskChanged], None]
"""Synchronous, non-raising subscriber invoked on the publisher's event loop."""


class TaskEventBus(Protocol):
    """Fan-out seam between the task store and open listen streams.

    ``publish`` satisfies :class:`~ninja_common.mcp_ext.tasks_store.TaskEventSink`;
    ``subscribe`` is local, synchronous registration returning an idempotent
    unsubscribe callable. Implement over an external pub/sub to fan out across
    processes; the in-process default is :class:`InMemoryTaskEventBus`.
    """

    async def publish(self, event: TaskChanged) -> None:
        """Deliver *event* to every subscribed listener."""
        ...

    def subscribe(self, listener: TaskChangedListener) -> Callable[[], None]:
        """Register *listener*; return a callable that unregisters it."""
        ...


class TaskStateRenderer(Protocol):
    """Renders the ``tasks/get`` view of one task (implemented by ``TasksExtension``)."""

    async def render_task(self, task_id: str) -> GetTaskResult | None:
        """Return the ``tasks/get`` result for *task_id*, or ``None`` if unknown/expired."""
        ...


class InMemoryTaskEventBus:
    """In-process :class:`TaskEventBus`: synchronous fan-out in subscription order."""

    def __init__(self) -> None:
        # Keyed by a per-subscription token so one callable may subscribe twice.
        self._listeners: dict[object, TaskChangedListener] = {}

    async def publish(self, event: TaskChanged) -> None:
        """Deliver *event* to every listener; a raising listener is logged and skipped.

        Push is best-effort by design — a broken listener must never fail the
        store write that published the event — so this is a fan-out boundary.
        """
        for listener in list(self._listeners.values()):
            try:
                listener(event)
            except Exception:  # fan-out boundary: isolate listeners from each other
                logger.exception("task event listener raised; continuing")
        # Let listen streams drain between bursts of publishes.
        await anyio.lowlevel.checkpoint()

    def subscribe(self, listener: TaskChangedListener) -> Callable[[], None]:
        """Register *listener* and return an idempotent unsubscribe callable."""
        token = object()
        self._listeners[token] = listener

        def unsubscribe() -> None:
            self._listeners.pop(token, None)

        return unsubscribe


def requested_task_ids(requested: SubscriptionFilter) -> list[str] | None:
    """Return the ``taskIds`` a listen filter asks for, or ``None`` if absent.

    Raises:
        MCPError: ``-32602`` when ``taskIds`` is present but not a list of strings.
    """
    extra = requested.model_extra or {}
    if TASK_IDS_FILTER_KEY not in extra:
        return None
    raw = extra[TASK_IDS_FILTER_KEY]
    if not isinstance(raw, list) or not all(isinstance(item, str) for item in raw):
        raise MCPError(
            code=INVALID_PARAMS,
            message=f"notifications.{TASK_IDS_FILTER_KEY} must be an array of task id strings",
        )
    # De-duplicate, keep the client's order.
    return list(dict.fromkeys(cast("list[str]", raw)))


def task_notification(state: GetTaskResult, meta: dict[str, Any]) -> TaskStatusNotification:
    """Build the stamped ``notifications/tasks`` frame for one ``tasks/get`` state."""
    detailed = state.model_dump(by_alias=True, mode="json", exclude_none=True)
    detailed.pop(_RESULT_TYPE_FIELD, None)
    detailed["_meta"] = meta
    return TaskStatusNotification(params=TaskStatusNotificationParams.model_validate(detailed))


def _state_key(state: GetTaskResult) -> tuple[str, str | None, str]:
    """Identity of one observable task state, used to suppress duplicate frames."""
    return (state.status, state.status_message, state.last_updated_at)


class TasksListenHandler:
    """Serves ``subscriptions/listen`` for the Tasks extension's ``taskIds`` filter.

    One call is one stream. Only ``taskIds`` is honoured: the ninja servers
    publish no tool/prompt/resource change events (their lists are static), so
    those filter keys are omitted from the acknowledgement, as the spec
    prescribes for unsupported types. Unknown or expired task ids are omitted
    the same way.

    Stream lifecycle:

    1. acknowledgement (always the first frame);
    2. one snapshot per honoured task — closes the race between ``tools/call``
       returning the handle and the stream opening;
    3. one frame per subsequent change (status or status message), driven by
       store events and, every ``reconcile_interval`` seconds without one, by
       re-reading the pending tasks; a task that vanished (deleted, expired) is
       no longer watched;
    4. once every watched task is terminal or gone nothing can change any more,
       so the handler ends the stream gracefully with a
       ``SubscriptionsListenResult``.

    A stream that watches **no** task (no ``taskIds``, or only unknown ids)
    stays open after the acknowledgement until the client cancels it, as the
    core spec describes — closing at once would make a generic client that
    re-listens on close spin. Such idle streams do not count against
    ``max_subscriptions``; they have their own cap, ``max_idle_subscriptions``,
    beyond which the request is refused with ``-32603`` before the
    acknowledgement. A client disconnect cancels the handler (abrupt
    close). A backlog overflow ends the stream with ``-32603`` rather than a
    successful result, so the client knows to re-listen or poll.

    Args:
        renderer: Produces the ``tasks/get`` view of a task.
        events: Bus the task store publishes :class:`TaskChanged` on.
        max_buffered_events: Per-stream backlog before a stalled stream is ended.
        max_subscriptions: Concurrent task-watching stream cap (``-32603`` beyond it).
        max_idle_subscriptions: Concurrent cap on streams watching no task
            (``-32603`` beyond it).
        reconcile_interval: Seconds without an event before pending tasks are
            re-read from the store.
    """

    def __init__(
        self,
        renderer: TaskStateRenderer,
        events: TaskEventBus,
        *,
        max_buffered_events: int = DEFAULT_MAX_BUFFERED_EVENTS,
        max_subscriptions: int = DEFAULT_MAX_SUBSCRIPTIONS,
        max_idle_subscriptions: int = DEFAULT_MAX_IDLE_SUBSCRIPTIONS,
        reconcile_interval: float = DEFAULT_RECONCILE_INTERVAL_SECONDS,
    ) -> None:
        if reconcile_interval <= 0:
            raise ValueError(f"reconcile_interval must be positive, got {reconcile_interval}")
        if max_buffered_events <= 0:
            raise ValueError(f"max_buffered_events must be positive, got {max_buffered_events}")
        if max_subscriptions <= 0:
            raise ValueError(f"max_subscriptions must be positive, got {max_subscriptions}")
        if max_idle_subscriptions <= 0:
            raise ValueError(
                f"max_idle_subscriptions must be positive, got {max_idle_subscriptions}"
            )
        self._renderer = renderer
        self._events = events
        self._max_buffered_events = max_buffered_events
        self._max_subscriptions = max_subscriptions
        self._max_idle_subscriptions = max_idle_subscriptions
        self._reconcile_interval = reconcile_interval
        # One entry per open stream, keyed by its buffer: an overflowing stream
        # frees its slot from ``deliver`` even if its handler is wedged in a
        # transport write (mirrors the SDK's ``ListenHandler``).
        self._streams: set[anyio.streams.memory.MemoryObjectSendStream[TaskChanged]] = set()
        # One opaque token per open stream that watches no task.
        self._idle_streams: set[object] = set()

    @property
    def open_streams(self) -> int:
        """Number of task-watching listen streams currently holding a slot."""
        return len(self._streams)

    @property
    def idle_streams(self) -> int:
        """Number of open listen streams that watch no task."""
        return len(self._idle_streams)

    async def __call__(
        self,
        ctx: ServerRequestContext[Any, Any],
        params: SubscriptionsListenRequestParams,
    ) -> SubscriptionsListenResult:
        """Serve one listen stream until its tasks are terminal or the client leaves."""
        if ctx.protocol_version != PROTOCOL_2026:
            raise MCPError(code=METHOD_NOT_FOUND, message="Method not found")
        subscription_id = ctx.request_id
        if subscription_id is None:
            raise MCPError(INVALID_REQUEST, f"{SUBSCRIPTIONS_LISTEN_METHOD} requires a request id")
        wanted = requested_task_ids(params.notifications)
        if wanted is not None:
            require_client_extension(ctx, TASKS_EXTENSION_ID)
        meta: dict[str, Any] = {SUBSCRIPTION_ID_META_KEY: subscription_id}
        if not wanted:
            return await self._hold_idle(ctx, meta, subscription_id)
        if len(self._streams) >= self._max_subscriptions:
            raise MCPError(INTERNAL_ERROR, "Subscription limit reached")

        send, recv = anyio.create_memory_object_stream[TaskChanged](self._max_buffered_events)
        watched = frozenset(wanted or ())

        def deliver(event: TaskChanged) -> None:
            if event.task_id not in watched:
                return  # other tasks' churn must not fill this stream's backlog
            try:
                send.send_nowait(event)
            except anyio.ClosedResourceError:
                pass  # the stream is unwinding
            except anyio.WouldBlock:
                logger.warning("listen stream %r backlog full; ending it", subscription_id)
                self._streams.discard(send)
                send.close()

        # Subscribe before rendering snapshots so no change between the
        # snapshot read and the first event read is lost.
        unsubscribe = self._events.subscribe(deliver)
        self._streams.add(send)

        def release_task_slot() -> None:
            """Free everything this stream holds as a task stream (idempotent)."""
            unsubscribe()
            self._streams.discard(send)
            send.close()
            recv.close()

        try:
            snapshots: dict[str, GetTaskResult] = {}
            for task_id in wanted:
                state = await self._renderer.render_task(task_id)
                if state is not None:
                    snapshots[task_id] = state
            if not snapshots:
                # Only unknown ids: release the task slot and hold an idle one.
                return await self._hold_idle(ctx, meta, subscription_id, release=release_task_slot)

            await self._send(ctx, self._acknowledgement(list(snapshots), meta), subscription_id)
            last_sent: dict[str, tuple[str, str | None, str]] = {}
            pending: set[str] = set()
            for task_id, state in snapshots.items():
                await self._send(ctx, task_notification(state, meta), subscription_id)
                last_sent[task_id] = _state_key(state)
                if not is_terminal(state.status):
                    pending.add(task_id)

            async def refresh(task_id: str) -> None:
                """Re-read *task_id*; emit a frame if it changed, stop watching if done."""
                state = await self._renderer.render_task(task_id)
                if state is None:
                    pending.discard(task_id)  # deleted or expired: no longer watched
                    return
                key = _state_key(state)
                if last_sent.get(task_id) != key:
                    await self._send(ctx, task_notification(state, meta), subscription_id)
                    last_sent[task_id] = key
                if is_terminal(state.status):
                    pending.discard(task_id)

            while pending:
                event: TaskChanged | None = None
                with anyio.move_on_after(self._reconcile_interval):
                    try:
                        event = await recv.receive()
                    except anyio.EndOfStream:
                        # Only ``deliver`` closes the buffer, and only on overflow:
                        # end abnormally so the client re-listens or polls.
                        raise MCPError(
                            INTERNAL_ERROR,
                            "Listen stream backlog overflowed; re-listen or poll tasks/get",
                        ) from None
                if event is None:
                    for task_id in sorted(pending):  # reconcile: nothing was published
                        await refresh(task_id)
                elif event.task_id in pending:
                    await refresh(event.task_id)
        finally:
            release_task_slot()
        return SubscriptionsListenResult(_meta=meta)

    async def _hold_idle(
        self,
        ctx: ServerRequestContext[Any, Any],
        meta: dict[str, Any],
        subscription_id: str | int,
        *,
        release: Callable[[], None] | None = None,
    ) -> SubscriptionsListenResult:
        """Acknowledge a stream that watches no task and hold it open until cancelled.

        Args:
            release: Frees a task-stream slot and bus subscription the caller
                took; called first, so an idle stream holds no task-stream
                resources.

        Raises:
            MCPError: ``-32603`` when ``max_idle_subscriptions`` streams are open
                (raised before the acknowledgement).
        """
        if release is not None:
            release()
        if len(self._idle_streams) >= self._max_idle_subscriptions:
            raise MCPError(INTERNAL_ERROR, "Idle listen stream limit reached")
        slot = object()
        self._idle_streams.add(slot)
        try:
            await self._send(ctx, self._acknowledgement([], meta), subscription_id)
            # Nothing to report on, ever: keepalives come from the transport;
            # the client's cancel or disconnect cancels this wait.
            await anyio.sleep_forever()
        finally:
            self._idle_streams.discard(slot)
        return SubscriptionsListenResult(_meta=meta)

    @staticmethod
    def _acknowledgement(
        task_ids: list[str], meta: dict[str, Any]
    ) -> SubscriptionsAcknowledgedNotification:
        """The first frame: the honoured subset of the requested filter."""
        honored = SubscriptionFilter.model_validate(
            {TASK_IDS_FILTER_KEY: task_ids} if task_ids else {}
        )
        return SubscriptionsAcknowledgedNotification(
            params=SubscriptionsAcknowledgedNotificationParams(notifications=honored, _meta=meta)
        )

    @staticmethod
    async def _send(
        ctx: ServerRequestContext[Any, Any],
        notification: SubscriptionsAcknowledgedNotification | TaskStatusNotification,
        subscription_id: str | int,
    ) -> None:
        """Write one frame onto this listen request's response stream.

        ``ServerSession.send_notification`` is typed with the SDK's closed
        core-notification union, which deliberately excludes extension
        notifications; at runtime it serializes any ``Notification`` model by
        alias, so the extension frame is passed through that same writer.
        """
        await ctx.session.send_notification(
            cast("ServerNotification", notification), related_request_id=subscription_id
        )


__all__ = [
    "DEFAULT_MAX_BUFFERED_EVENTS",
    "DEFAULT_MAX_IDLE_SUBSCRIPTIONS",
    "DEFAULT_MAX_SUBSCRIPTIONS",
    "DEFAULT_RECONCILE_INTERVAL_SECONDS",
    "SUBSCRIPTIONS_LISTEN_METHOD",
    "TASK_IDS_FILTER_KEY",
    "InMemoryTaskEventBus",
    "TaskChangedListener",
    "TaskEventBus",
    "TaskStateRenderer",
    "TasksListenHandler",
    "requested_task_ids",
    "task_notification",
]
