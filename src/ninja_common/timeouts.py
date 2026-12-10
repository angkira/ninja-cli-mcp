"""Per-call wall-clock budgets for MCP tools that declare ``timeout_seconds``.

A tool that needs minutes must say so in its own input schema: a caller (and any
relay in front of it, e.g. the KnotGate adapter's
``mcpExecuteDeadline.deriveMcpExecuteBudget``) reads
``inputSchema.properties.timeout_seconds`` to derive how long it may wait. A
tool that declares nothing is waited on for the caller's fallback (60 s), which
is how a legitimate 4-minute deep-research run used to die at 60 s.

This module holds the one definition of that budget: the hard ceiling every
tool accepts, a monotonic :class:`Deadline` so the declared value is actually
honoured, and the JSON-schema property builder so every server advertises the
same shape.
"""

from __future__ import annotations

import time
from typing import Any


#: Hard ceiling accepted for any tool's own ``timeout_seconds``. One hour is
#: above every legitimate Ninja run (the longest, a parallel plan, defaults to
#: 1200 s) and keeps a hostile argument from pinning a turn forever.
MAX_TOOL_TIMEOUT_S = 3600


class Deadline:
    """A monotonic wall-clock budget for one tool call.

    Usage mirrors an ``asyncio.timeout`` scope but without aborting the call:
    the tool narrows each internal wait (a provider search, a page fetch, an
    LLM completion, a CLI invocation) to :meth:`remaining`, so it can return a
    partial result inside the budget instead of being killed outside it.
    """

    __slots__ = ("_budget_s", "_expires_at")

    def __init__(self, budget_s: float) -> None:
        """Start a budget of *budget_s* seconds from now."""
        self._budget_s = float(budget_s)
        self._expires_at = time.monotonic() + self._budget_s

    @property
    def budget_s(self) -> float:
        """The budget this deadline was created with, in seconds."""
        return self._budget_s

    def remaining(self) -> float:
        """Seconds left in the budget, never negative."""
        return max(0.0, self._expires_at - time.monotonic())

    def exhausted(self) -> bool:
        """Return True once the budget is spent."""
        return self.remaining() <= 0.0

    def clamp(self, seconds: float) -> float:
        """Return *seconds*, reduced to the remaining budget when that is smaller."""
        return max(0.0, min(float(seconds), self.remaining()))

    def attempt_timeout(self, minimum: int = 1) -> int:
        """Whole seconds for the next blocking attempt, at least *minimum*.

        Callers must check :meth:`exhausted` before starting a new attempt; this
        only guarantees a positive value so ``timeout_sec or default`` style
        fallbacks do not treat a spent budget as "no timeout".
        """
        return max(minimum, int(self.remaining()))


def timeout_seconds_schema(
    default_s: int,
    summary: str,
    *,
    maximum_s: int = MAX_TOOL_TIMEOUT_S,
) -> dict[str, Any]:
    """Build the ``timeout_seconds`` property for a tool's input schema.

    Args:
        default_s: Default budget in seconds (the tool's honest worst case).
        summary: One sentence on what the budget covers.
        maximum_s: Largest accepted budget, documented in the description.

    Returns:
        A JSON-schema property carrying ``type``, ``minimum``, ``maximum`` and
        ``default`` — the four fields a relay needs to derive its own deadline.
    """
    return {
        "type": "integer",
        "minimum": 1,
        "maximum": maximum_s,
        "default": default_s,
        "description": (
            f"{summary} In seconds: default {default_s}, maximum {maximum_s}. "
            "The tool stops at the budget and reports what it has."
        ),
    }
