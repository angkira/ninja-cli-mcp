"""The multi-agent tool handler must return a result, not a validation error."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest

from ninja_coder.driver import NinjaResult
from ninja_coder.models import MultiAgentTaskRequest
from ninja_coder.tools import ToolExecutor


class _Strategy:
    def build_command_with_multi_agent(self, *args: Any, **kwargs: Any) -> None:
        raise AssertionError("not used by the stub driver")


class _Driver:
    def __init__(self, strategy: Any, result: NinjaResult | Exception) -> None:
        self._strategy = strategy
        self._result = result
        self.config = SimpleNamespace(model="")

    async def execute_async(self, **_: Any) -> NinjaResult:
        if isinstance(self._result, Exception):
            raise self._result
        return self._result


def _request(tmp_path: Any) -> MultiAgentTaskRequest:
    return MultiAgentTaskRequest(task="add a hello function", repo_root=str(tmp_path))


@pytest.mark.asyncio
async def test_unsupported_cli_returns_error_result(tmp_path: Any) -> None:
    executor = ToolExecutor(driver=_Driver(object(), NinjaResult(success=True, summary="x")))  # type: ignore[arg-type]
    result = await executor.multi_agent_task(_request(tmp_path))
    assert result.status == "error"
    assert "OpenCode" in result.message


@pytest.mark.asyncio
async def test_success_and_failure_carry_message(tmp_path: Any) -> None:
    ok = NinjaResult(success=True, summary="✅ done")
    executor = ToolExecutor(driver=_Driver(_Strategy(), ok))  # type: ignore[arg-type]
    result = await executor.multi_agent_task(_request(tmp_path))
    assert result.status == "ok"
    assert result.message == "✅ done"

    bad = NinjaResult(success=False, summary="❌ nope", notes="why")
    executor = ToolExecutor(driver=_Driver(_Strategy(), bad))  # type: ignore[arg-type]
    result = await executor.multi_agent_task(_request(tmp_path))
    assert result.status == "error"
    assert result.message == "❌ nope"


@pytest.mark.asyncio
async def test_driver_exception_returns_error_result(tmp_path: Any) -> None:
    executor = ToolExecutor(driver=_Driver(_Strategy(), RuntimeError("boom")))  # type: ignore[arg-type]
    result = await executor.multi_agent_task(_request(tmp_path))
    assert result.status == "error"
    assert "boom" in result.message
