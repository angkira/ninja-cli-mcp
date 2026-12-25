"""Tests that a declared ``timeout_seconds`` budget is real, not decorative.

Two rules are covered here:

* the shared :class:`Deadline` arithmetic (the single mechanism every server
  uses), and
* the enforcement each long-running tool implements, exercised with slow fakes
  so a call that would exceed its own budget returns *inside* it.

No network access is performed; providers, the driver and the runner are fakes.
"""

from __future__ import annotations

import asyncio
import time
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, Mock, patch

import pytest

from ninja_agent.models import (
    AgentExecCommandResult,
    AgentExecPipelineRequest,
    PipelineStep,
)
from ninja_agent.runner import RunnerToolExecutor
from ninja_coder.driver import NinjaConfig, NinjaDriver, NinjaResult
from ninja_coder.models import (
    ParallelPlanRequest,
    PlanStep,
    SequentialPlanRequest,
    SimpleTaskRequest,
)
from ninja_coder.tools import ToolExecutor
from ninja_common.rate_balancer import reset_rate_balancer
from ninja_common.timeouts import MAX_TOOL_TIMEOUT_S, Deadline, timeout_seconds_schema
from ninja_researcher.models import (
    DeepResearchBatchRequest,
    DeepResearchRequest,
    ErrorKind,
    QuickResearchRequest,
)
from ninja_researcher.tools import ResearchToolExecutor, reset_executor


if TYPE_CHECKING:
    from pathlib import Path


# --------------------------------------------------------------------------- #
# (1) The shared budget mechanism
# --------------------------------------------------------------------------- #


def test_deadline_counts_down_and_exhausts() -> None:
    deadline = Deadline(0.3)
    assert deadline.budget_s == 0.3
    assert not deadline.exhausted()
    assert 0.0 < deadline.remaining() <= 0.3

    time.sleep(0.35)
    assert deadline.exhausted()
    assert deadline.remaining() == 0.0


def test_deadline_clamps_inner_waits_and_never_returns_zero_timeout() -> None:
    deadline = Deadline(0.2)
    # An inner wait larger than the budget is narrowed to what is left.
    assert deadline.clamp(30.0) <= 0.2
    # ... and a spent budget still yields a positive attempt timeout, so
    # ``timeout_sec or default`` fallbacks cannot read 0 as "unlimited".
    assert deadline.attempt_timeout() >= 1

    time.sleep(0.25)
    assert deadline.clamp(30.0) == 0.0
    assert deadline.attempt_timeout() == 1


def test_timeout_seconds_schema_declares_default_and_bounds() -> None:
    prop = timeout_seconds_schema(300, "Budget for the whole call.")
    assert prop["type"] == "integer"
    assert prop["default"] == 300
    assert prop["minimum"] == 1
    assert prop["maximum"] == MAX_TOOL_TIMEOUT_S
    assert "300" in prop["description"]
    assert str(MAX_TOOL_TIMEOUT_S) in prop["description"]


# --------------------------------------------------------------------------- #
# (2) Researcher: deep research, quick research, batch
# --------------------------------------------------------------------------- #


@pytest.fixture(autouse=True)
def _fresh_rate_balancer() -> None:
    """Reset the global rate balancer so tests never wait on shared tokens."""
    reset_rate_balancer()


def _executor() -> ResearchToolExecutor:
    reset_executor()
    return ResearchToolExecutor()


class _SlowProvider:
    """Provider whose searches never finish inside a test's budget."""

    def __init__(self, delay_s: float = 30.0) -> None:
        self._delay_s = delay_s

    def is_available(self) -> bool:
        return True

    def get_name(self) -> str:
        return "slow"

    async def search(self, query: str, max_results: int = 10) -> list[dict[str, Any]]:
        await asyncio.sleep(self._delay_s)
        return []


class _MixedProvider:
    """Answers the first query immediately and stalls on the rest."""

    def is_available(self) -> bool:
        return True

    def get_name(self) -> str:
        return "mixed"

    async def search(self, query: str, max_results: int = 10) -> list[dict[str, Any]]:
        if query == "fast":
            return [{"title": "t", "url": "https://example.org/a", "snippet": "s"}]
        await asyncio.sleep(30)
        return []


def _patch_provider(provider: Any):
    return (
        patch(
            "ninja_researcher.tools.SearchProviderFactory.get_default_provider",
            return_value=provider.get_name(),
        ),
        patch(
            "ninja_researcher.tools.SearchProviderFactory.get_provider",
            return_value=provider,
        ),
    )


async def test_deep_research_returns_partial_inside_its_budget() -> None:
    """A stalled query is cut at the budget; finished sources are still returned."""
    provider = _MixedProvider()
    executor = _executor()
    request = DeepResearchRequest(
        topic="topic",
        queries=["fast", "slow"],
        parallel_agents=2,
        enrich=False,
        synthesize=False,
        timeout_seconds=1,
    )

    default_patch, provider_patch = _patch_provider(provider)
    started = time.monotonic()
    with default_patch, provider_patch:
        result = await executor.deep_research(request)
    elapsed = time.monotonic() - started

    assert elapsed < 5.0
    assert result.status == "partial"
    assert result.sources_found == 1
    assert result.error is not None
    assert result.error.kind is ErrorKind.timeout
    assert "1s" in result.summary


async def test_deep_research_without_sources_reports_a_timeout() -> None:
    """Every query stalled => a typed timeout error, not a raw exception."""
    provider = _SlowProvider()
    executor = _executor()
    request = DeepResearchRequest(
        topic="topic", queries=["a", "b"], enrich=False, synthesize=False, timeout_seconds=1
    )

    default_patch, provider_patch = _patch_provider(provider)
    started = time.monotonic()
    with default_patch, provider_patch:
        result = await executor.deep_research(request)
    elapsed = time.monotonic() - started

    assert elapsed < 5.0
    assert result.status == "error"
    assert result.error is not None
    assert result.error.kind is ErrorKind.timeout


async def test_quick_research_stops_at_its_budget() -> None:
    provider = _SlowProvider()
    executor = _executor()
    request = QuickResearchRequest(query="q", enrich=False, timeout_seconds=1)

    default_patch, provider_patch = _patch_provider(provider)
    started = time.monotonic()
    with default_patch, provider_patch:
        result = await executor.quick_research(request)
    elapsed = time.monotonic() - started

    assert elapsed < 5.0
    assert result.status == "error"
    assert result.error is not None
    assert result.error.kind is ErrorKind.timeout


async def test_deep_research_batch_narrows_sub_requests_to_its_budget() -> None:
    """The batch budget stops the run; later topics are reported as not run."""
    provider = _SlowProvider()
    executor = _executor()
    request = DeepResearchBatchRequest(
        requests=[
            DeepResearchRequest(topic="one", enrich=False, synthesize=False),
            DeepResearchRequest(topic="two", enrich=False, synthesize=False),
        ],
        inter_call_delay_s=0.0,
        timeout_seconds=1,
    )

    default_patch, provider_patch = _patch_provider(provider)
    started = time.monotonic()
    with default_patch, provider_patch:
        result = await executor.deep_research_batch(request)
    elapsed = time.monotonic() - started

    assert elapsed < 8.0
    assert result.status == "timeout"
    assert result.total == 2
    assert result.completed == 1
    assert result.error is not None
    assert result.error.kind is ErrorKind.timeout


def test_researcher_defaults_match_the_declared_worst_case() -> None:
    assert DeepResearchRequest(topic="t").timeout_seconds == 300
    assert DeepResearchBatchRequest(requests=[DeepResearchRequest(topic="t")]).timeout_seconds == 600
    assert QuickResearchRequest(query="q").timeout_seconds == 180


# --------------------------------------------------------------------------- #
# (3) Coder: the declared budget reaches the driver
# --------------------------------------------------------------------------- #


@pytest.fixture
def coder_executor(tmp_path: Path) -> ToolExecutor:
    driver = Mock(spec=NinjaDriver)
    driver.config = NinjaConfig(model="anthropic/claude-3.5-sonnet", bin_path="opencode")
    driver._strategy = Mock()
    driver._strategy.name = "opencode"
    driver.session_manager = Mock()
    driver.structured_logger = Mock()
    driver.structured_logger.info = Mock()
    driver.structured_logger.log_command = Mock()
    driver.structured_logger.log_result = Mock()
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "a.py").write_text("x = 1\n")
    return ToolExecutor(driver=driver)


def _steps() -> list[PlanStep]:
    return [PlanStep(id="s1", title="Step 1", task="Do the thing")]


def test_coder_plan_budget_is_declared_and_passed_through(
    coder_executor: ToolExecutor, tmp_path: Path
) -> None:
    request = SequentialPlanRequest(
        repo_root=str(tmp_path), steps=_steps(), timeout_seconds=42
    )
    assert coder_executor._estimate_sequential_timeout(request) == 42

    parallel = ParallelPlanRequest(
        repo_root=str(tmp_path), steps=_steps(), timeout_seconds=77
    )
    assert coder_executor._estimate_parallel_timeout(parallel) == 77


def test_coder_omitted_budget_still_defers_to_the_driver(
    coder_executor: ToolExecutor, tmp_path: Path
) -> None:
    """Backwards compatibility: no field => the driver's own (env-tunable) timeout."""
    sequential = SequentialPlanRequest(repo_root=str(tmp_path), steps=_steps())
    parallel = ParallelPlanRequest(repo_root=str(tmp_path), steps=_steps())
    assert coder_executor._estimate_sequential_timeout(sequential) is None
    assert coder_executor._estimate_parallel_timeout(parallel) is None


async def test_coder_sequential_passes_the_budget_to_the_cli(
    coder_executor: ToolExecutor, tmp_path: Path
) -> None:
    coder_executor.driver.execute_async = AsyncMock(
        return_value=NinjaResult(
            success=False,
            summary="⏱️ Task timed out",
            notes="Execution exceeded the timeout",
            stdout="",
            stderr="",
            exit_code=-1,
        )
    )
    request = SequentialPlanRequest(
        repo_root=str(tmp_path), steps=_steps(), timeout_seconds=42
    )

    await coder_executor.execute_plan_sequential(request)

    kwargs = coder_executor.driver.execute_async.call_args.kwargs
    assert 1 <= kwargs["timeout_sec"] <= 42
    assert kwargs["task_type"] == "sequential_plan"


async def test_coder_simple_task_passes_the_budget_to_the_cli(
    coder_executor: ToolExecutor, tmp_path: Path
) -> None:
    coder_executor.driver.execute_async = AsyncMock(
        return_value=NinjaResult(
            success=True,
            summary="done",
            notes="",
            stdout="",
            stderr="",
            exit_code=0,
        )
    )
    request = SimpleTaskRequest(
        task="Add a docstring", repo_root=str(tmp_path), timeout_seconds=90
    )

    await coder_executor.simple_task(request)

    kwargs = coder_executor.driver.execute_async.call_args.kwargs
    assert 1 <= kwargs["timeout_sec"] <= 90


# --------------------------------------------------------------------------- #
# (4) Agent: the pipeline budget narrows per-step timeouts
# --------------------------------------------------------------------------- #


class _FakeRunner(RunnerToolExecutor):
    """Runner whose commands record their timeout and take *work_s* seconds."""

    def __init__(self, work_s: float) -> None:
        super().__init__()
        self._work_s = work_s
        self.seen: list[tuple[str, int]] = []

    async def run_command(self, *args: Any, **kwargs: Any) -> AgentExecCommandResult:
        command = kwargs.get("cmd", args[0] if args else "")
        self.seen.append((command, kwargs["timeout"]))
        await asyncio.sleep(self._work_s)
        return AgentExecCommandResult(success=True, summary="ok")


async def test_agent_pipeline_budget_narrows_steps_and_skips_the_rest() -> None:
    runner = _FakeRunner(work_s=0.35)
    request = AgentExecPipelineRequest(
        repo_root="/tmp",
        steps=[PipelineStep(command=f"echo {i}", timeout=120) for i in range(4)],
        timeout_seconds=1,
    )

    result = await runner.exec_pipeline(request)

    # Every started step was narrowed to the ~1 s budget, never the 120 s default.
    assert runner.seen
    assert all(timeout == 1 for _, timeout in runner.seen)
    assert result.success is False
    skipped = [step for step in result.steps if step.skipped]
    assert skipped, "the steps that no longer fit the budget must be reported as skipped"
    assert any("exhausted" in step.summary for step in skipped)


async def test_agent_pipeline_without_a_shared_budget_keeps_step_timeouts() -> None:
    runner = _FakeRunner(work_s=0.0)
    request = AgentExecPipelineRequest(
        repo_root="/tmp",
        steps=[PipelineStep(command="echo 1", timeout=45)],
    )

    result = await runner.exec_pipeline(request)

    assert runner.seen == [("echo 1", 45)]
    assert result.success is True
