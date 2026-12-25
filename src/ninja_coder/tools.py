"""
MCP tool implementations for the Coder module.

This module contains the business logic for all code-related MCP tools.
Tools are implemented as async functions that delegate execution to the AI code CLI.

IMPORTANT: Tools return ONLY concise summaries to the orchestrator, never source code.
"""

from __future__ import annotations

import asyncio
import os
import re
import time
import uuid
from datetime import datetime
from pathlib import Path

from ninja_coder.driver import InstructionBuilder, NinjaDriver, NinjaResult
from ninja_coder.models import (
    AgentInfo,
    BranchDiscardRequest,
    BranchDiscardResult,
    BranchListRequest,
    BranchListResult,
    BranchMergeRequest,
    BranchMergeResult,
    ExecutionMode,
    GetAgentsRequest,
    GetAgentsResult,
    MultiAgentTaskRequest,
    MultiAgentTaskResult,
    ParallelPlanRequest,
    PlanExecutionResult,
    ProviderErrorInfo,
    QueryLogsRequest,
    QueryLogsResult,
    SequentialPlanRequest,
    SimpleTaskRequest,
    SimpleTaskResult,
    StepResult,
)
from ninja_coder.worktree import WorktreeGitError, WorktreeManager
from ninja_common.logging_utils import get_logger
from ninja_common.metrics import MetricsTracker, create_task_metrics
from ninja_common.path_utils import validate_repo_root
from ninja_common.security import InputValidator, monitored, rate_limited
from ninja_common.timeouts import Deadline


logger = get_logger(__name__)


def _paths_within_worktree(paths: list[str], worktree_path: str | None) -> list[str]:
    """Drop paths that resolve outside *worktree_path*.

    Results are git-grounded relative to the worktree, but a defensive filter
    keeps a stray absolute/``..`` path from escaping the isolated tree. When no
    worktree was used the list is returned unchanged.

    Args:
        paths: Candidate repo-relative (or absolute) paths.
        worktree_path: Worktree root, or ``None`` when isolation was not used.

    Returns:
        The subset of *paths* that stay inside the worktree.
    """
    if not worktree_path:
        return paths
    root = Path(worktree_path).resolve()
    kept: list[str] = []
    for raw in paths:
        candidate = Path(raw)
        resolved = (candidate if candidate.is_absolute() else root / candidate).resolve()
        if resolved == root or root in resolved.parents:
            kept.append(raw)
    return kept


#: Env var holding a comma-separated list of backup model ids used when the
#: primary model fails with a quota/rate-limit/overload error. Empty/unset =
#: no fallback (historical behavior). Read per call via ``parse_fallback_chain``.
FALLBACK_MODELS_ENV_VAR = "NINJA_FALLBACK_MODELS"

#: Substrings/patterns identifying a model-side failure (HTTP 429/503,
#: quota-exhausted, overloaded, rate-limited). Matched case-insensitively
#: against the combined result text (summary, notes, stdout, stderr).
_MODEL_SIDE_ERROR_PATTERNS: tuple[re.Pattern[str], ...] = tuple(
    re.compile(pattern, re.IGNORECASE)
    for pattern in (
        r"\b429\b",
        r"\b503\b",
        r"quota",
        r"rate[\s_\-]*limit",
        r"overload",
        r"too\s+many\s+requests",
        r"service\s+unavailable",
        r"insufficient\s+quota",
        r"model\s+overloaded",
    )
)


def parse_fallback_chain(primary_model: str, raw: str | None = None) -> list[str]:
    """Parse the ``NINJA_FALLBACK_MODELS`` chain into backup model ids.

    Args:
        primary_model: The primary model id; entries duplicating it are dropped.
        raw: Raw env value (defaults to the ``NINJA_FALLBACK_MODELS`` env var).
            Split on commas, stripped, empties dropped, order preserved.

    Returns:
        Ordered list of fallback model ids (may be empty = no fallback).
    """
    if raw is None:
        raw = os.environ.get(FALLBACK_MODELS_ENV_VAR, "")
    chain: list[str] = []
    seen: set[str] = set()
    primary = (primary_model or "").strip()
    if primary:
        seen.add(primary)
    for part in raw.split(","):
        model_id = part.strip()
        if not model_id or model_id in seen:
            continue
        seen.add(model_id)
        chain.append(model_id)
    return chain


def is_model_side_error(result: NinjaResult) -> bool:
    """Check whether a failed result looks like a model-side failure.

    Matches quota/rate-limit/overload signatures (HTTP 429/503,
    "quota-exhausted", "overloaded", "rate limit", "insufficient quota",
    "model overloaded") in the combined result text. Auth/billing errors
    (e.g. invalid API key, insufficient credits) do not match.

    Args:
        result: The failed driver result to inspect.

    Returns:
        True when the error signature indicates the model (not the
        request/auth) failed and a fallback model is worth trying.
    """
    provider_error = getattr(result, "provider_error", None)
    if provider_error is not None:
        # The CLI told us exactly what happened: only transient kinds justify
        # another attempt; a quota/auth/unknown-model refusal never does, and
        # must not be papered over by silently switching model.
        return bool(provider_error.retryable)
    text = "\n".join(
        [
            result.summary or "",
            result.notes or "",
            result.stdout or "",
            result.stderr or "",
        ]
    )
    return any(pattern.search(text) for pattern in _MODEL_SIDE_ERROR_PATTERNS)


def provider_error_info(result: NinjaResult) -> ProviderErrorInfo | None:
    """Public, typed form of a failed result's provider error (``None`` if none)."""
    error = getattr(result, "provider_error", None)
    if error is None or result.success:
        return None
    return ProviderErrorInfo(
        kind=error.kind.value,
        message=error.message,
        status=error.status,
        reset_at=error.reset_at,
        retryable=error.retryable,
    )


class ToolExecutor:
    """
    Executor for MCP tools.

    This class provides the implementation for all tools exposed by the MCP server.
    All code execution is delegated to the AI code CLI.

    IMPORTANT: All responses are kept concise - only summaries, never source code.
    """

    def __init__(self, driver: NinjaDriver | None = None):
        """
        Initialize the tool executor.

        Args:
            driver: NinjaDriver instance. If None, creates one from env.
        """
        self.driver = driver or NinjaDriver()

    def _result_to_step_result(self, step_id: str, result: NinjaResult) -> StepResult:
        """
        Convert NinjaResult to StepResult.

        Returns ONLY concise summary information, no source code.
        """
        status: str = "ok" if result.success else "fail"

        # Ensure summary is concise (max 500 chars)
        summary = result.summary[:500] if len(result.summary) > 500 else result.summary

        # Prepare error message if failed
        error_message = None
        if not result.success:
            # Ensure error message is concise (max 300 chars)
            error_message = result.notes[:300] if len(result.notes) > 300 else result.notes

        return StepResult(
            id=step_id,
            status=status,  # type: ignore
            summary=summary,
            files_touched=result.suspected_touched_paths[:10],  # Max 10 paths
            error_message=error_message,
        )

    @rate_limited(max_calls=50, time_window=60)
    @monitored
    async def simple_task(
        self, request: SimpleTaskRequest, client_id: str = "default"
    ) -> SimpleTaskResult:
        """
        Execute a simple single-pass CODE WRITING task.

        This tool runs the AI code CLI in quick mode for fast code writing.
        The CLI has full responsibility for reading/writing files.

        Returns ONLY a concise summary - NO source code is returned.

        Args:
            request: Simple task request parameters.
            client_id: Client identifier for isolation and rate limiting.

        Returns:
            Simple task result with CONCISE summary and metadata (no source code).

        Raises:
            PermissionError: If rate limit is exceeded.
            ValueError: If inputs are invalid.
        """
        logger.info(f"Executing simple task in {request.repo_root} for client {client_id}")

        # Generate task ID and start timer
        task_id = str(uuid.uuid4())
        start_time = time.time()

        # Validate and sanitize inputs
        try:
            # Validate repo root with security checks
            repo_path = InputValidator.validate_repo_root(request.repo_root)

            # Validate task is not empty
            if not request.task or not request.task.strip():
                raise ValueError("Task description cannot be empty")

            # Sanitize task description
            InputValidator.sanitize_string(request.task, max_length=50000)

            # Validate context paths
            if request.context_paths:
                for path in request.context_paths:
                    InputValidator.sanitize_path(path, base_dir=repo_path)

        except ValueError as e:
            # Record failed metrics
            duration = time.time() - start_time
            self._record_metrics(
                task_id=task_id,
                tool_name="coder_simple_task",
                task_description=request.task[:200],  # Truncate for safety
                output="",
                duration_sec=duration,
                success=False,
                execution_mode="quick",
                repo_root=request.repo_root,
                error_message=f"Input validation failed: {e!s}",
                client_id=client_id,
            )
            self._log_outcome(
                task_id=task_id,
                tool_name="coder_simple_task",
                success=False,
                client_id=client_id,
                reason=f"Input validation failed: {e!s}",
            )
            return SimpleTaskResult(
                status="error",
                summary=f"❌ Input validation failed: {e!s}",
                notes="Invalid or potentially unsafe input detected",
            )
        except PermissionError as e:
            # Rate limit exceeded
            logger.warning(f"Rate limit exceeded for simple_task (client {client_id}): {e}")
            self._log_outcome(
                task_id=task_id,
                tool_name="coder_simple_task",
                success=False,
                client_id=client_id,
                reason=f"Rate limit exceeded: {e!s}",
            )
            return SimpleTaskResult(
                status="error",
                summary=f"⚠️ Rate limit exceeded: {e!s}",
                notes="Too many requests - please slow down",
            )

        # Build instruction (reuse on retry)
        builder = InstructionBuilder(request.repo_root, ExecutionMode.QUICK)
        instruction = builder.build_quick_task(
            task=request.task,
            context_paths=request.context_paths,
            allowed_globs=request.allowed_globs,
            deny_globs=request.deny_globs,
        )
        if request.model_class is not None:
            instruction["model_class"] = request.model_class.value

        # Retry configuration (configurable via environment variables)
        max_retries = int(os.environ.get("NINJA_MAX_RETRIES", "2"))
        retry_delay_sec = int(os.environ.get("NINJA_RETRY_DELAY_SEC", "5"))

        # Backup models to try when the primary fails with a quota /
        # rate-limit / overload error. Empty = historical behavior.
        # The driver honors ``instruction["model_override"]`` (see
        # ``NinjaDriver._select_model_for_task``), so swapping models is a
        # call-layer override — no driver changes needed.
        fallback_chain = parse_fallback_chain(self.driver.config.model)
        fallback_idx = 0

        # Execute with retry logic for aider errors
        last_result = None
        attempt = 0
        # The request's own ``timeout_seconds`` (when given) bounds the WHOLE
        # call, retries included: each attempt gets what is left and a spent
        # budget stops the retry loop.
        deadline = Deadline(request.timeout_seconds) if request.timeout_seconds else None
        for attempt in range(max_retries + 1):  # +1 for initial attempt
            attempt_timeout: int | None = request.timeout_seconds
            if deadline is not None:
                if last_result is not None and deadline.exhausted():
                    logger.warning(
                        f"Simple task budget ({request.timeout_seconds}s) exhausted; not retrying"
                    )
                    break
                attempt_timeout = deadline.attempt_timeout()
            if attempt > 0:
                logger.info(
                    f"Retrying task (attempt {attempt + 1}/{max_retries + 1}) after aider error for client {client_id}"
                )
                await asyncio.sleep(
                    deadline.clamp(retry_delay_sec) if deadline is not None else retry_delay_sec
                )

            # Execute via AI code CLI
            try:
                result = await self.driver.execute_async(
                    repo_root=request.repo_root,
                    step_id=f"simple_task_attempt_{attempt}",
                    instruction=instruction,
                    timeout_sec=attempt_timeout,
                    task_type="quick",  # Simple tasks are always quick
                )
            except BaseException as e:
                # Guarantee an outcome entry even on interruption (e.g.
                # CancelledError when the MCP client disconnects mid-flight).
                self._log_outcome(
                    task_id=task_id,
                    tool_name="coder_simple_task",
                    success=False,
                    client_id=client_id,
                    reason=f"Execution interrupted ({type(e).__name__}): {e!s}",
                )
                raise

            last_result = result

            # Success - no retry needed
            if result.success:
                if attempt > 0:
                    logger.info(f"Task succeeded on attempt {attempt + 1} for client {client_id}")
                break

            # Check if this is a retryable aider error
            if hasattr(result, "aider_error_detected") and result.aider_error_detected:
                logger.warning(
                    f"Aider error detected on attempt {attempt + 1} for client {client_id}: {result.notes[:100]}"
                )
                # Continue to retry (unless we're out of attempts)
                if attempt < max_retries:
                    # Model-side failure (quota/rate-limit/overload): swap in
                    # the next fallback model for the next attempt. Non-model
                    # errors retry with the same model as before.
                    if is_model_side_error(result) and fallback_idx < len(fallback_chain):
                        fallback_model = fallback_chain[fallback_idx]
                        fallback_idx += 1
                        instruction["model_override"] = fallback_model
                        logger.warning(
                            f"Model-side failure detected for client {client_id}; "
                            f"falling back to model '{fallback_model}' "
                            f"(attempt {attempt + 2}/{max_retries + 1})"
                        )
                    continue
                else:
                    logger.error(
                        f"Max retries ({max_retries}) exceeded for aider errors for client {client_id}"
                    )
            else:
                # Non-retryable error (validation, API key, model not found, etc.)
                logger.error(f"Non-retryable error for client {client_id}: {result.summary[:100]}")
                break

        # Record metrics with retry info
        duration = time.time() - start_time
        file_scope = ",".join(request.allowed_globs) if request.allowed_globs else None

        # Add retry info to notes if we retried
        final_notes = last_result.notes
        if attempt > 0:
            retry_info = f" [Succeeded after {attempt} {'retry' if attempt == 1 else 'retries'}]"
            final_notes = (
                f"{final_notes}{retry_info}" if final_notes else f"Task completed{retry_info}"
            )

        self._record_metrics(
            task_id=task_id,
            tool_name="coder_simple_task",
            task_description=request.task,
            output=last_result.stdout,
            duration_sec=duration,
            success=last_result.success,
            execution_mode="quick",
            repo_root=request.repo_root,
            file_scope=file_scope,
            error_message=last_result.summary if not last_result.success else None,
            client_id=client_id,
        )

        # Guaranteed outcome log (covers success, failure and timeout — the
        # driver signals timeout as success=False with a "timed out" summary)
        self._log_outcome(
            task_id=task_id,
            tool_name="coder_simple_task",
            success=last_result.success,
            client_id=client_id,
            reason=None if last_result.success else last_result.summary,
        )

        # Return CONCISE result (no source code)
        return SimpleTaskResult(
            status="ok" if last_result.success else "error",
            summary=last_result.summary[:500],  # Ensure concise
            notes=final_notes[:300] if final_notes else "",  # Ensure concise
            logs_ref=last_result.raw_logs_path,
            suspected_touched_paths=last_result.suspected_touched_paths[:10],  # Max 10 paths
            error=provider_error_info(last_result),
        )

    def _log_outcome(
        self,
        task_id: str,
        tool_name: str,
        success: bool,
        client_id: str,
        reason: str | None = None,
    ) -> None:
        """Write a guaranteed execution outcome to the structured JSONL log.

        Every tool execution (success, failure, timeout, interruption) must
        leave exactly one outcome entry in ~/.cache/ninja-mcp/logs/ so that
        STARTED entries are always paired with an outcome. Best-effort: this
        never raises, so logging can never break a tool response.

        Args:
            task_id: Unique execution identifier.
            tool_name: MCP tool name (e.g. coder_simple_task).
            success: Whether the execution succeeded.
            client_id: Client identifier.
            reason: Error/timeout reason when success is False.
        """
        try:
            self.driver.structured_logger.log_result(
                success=success,
                summary=(
                    f"[{tool_name}] outcome: {'success' if success else 'failure'}"
                    + (f" - {reason[:300]}" if reason and not success else "")
                ),
                task_id=task_id,
                tool_name=tool_name,
                client_id=client_id,
                outcome="success" if success else "failure",
                error_reason=None if success else (reason or "unknown"),
            )
        except Exception as e:
            logger.warning(f"Failed to log outcome for task {task_id}: {e}")

    def _record_metrics(
        self,
        task_id: str,
        tool_name: str,
        task_description: str,
        output: str,
        duration_sec: float,
        success: bool,
        execution_mode: str,
        repo_root: str,
        file_scope: str | None = None,
        error_message: str | None = None,
        client_id: str = "default",
    ) -> None:
        """Record metrics for a task execution."""
        try:
            tracker = MetricsTracker(Path(repo_root))
            metrics = create_task_metrics(
                task_id=task_id,
                model=self.driver.config.model,
                tool_name=tool_name,
                task_description=task_description,
                output=output,
                duration_sec=duration_sec,
                success=success,
                execution_mode=execution_mode,
                repo_root=repo_root,
                file_scope=file_scope,
                error_message=error_message,
            )
            tracker.record_task(metrics)
        except Exception as e:
            logger.warning(f"Failed to record metrics for client {client_id}: {e}")

    async def execute_plan_sequential(
        self, request: SequentialPlanRequest, client_id: str = "default"
    ) -> PlanExecutionResult:
        """
        Execute CODE WRITING plan steps in ONE subprocess with structured prompt.

        All steps are executed together in a single process, allowing the AI to maintain
        context across steps and produce a comprehensive result.

        Returns ONLY concise summaries per step - NO source code.

        Args:
            request: Sequential plan request parameters.
            client_id: Client identifier for isolation and rate limiting.

        Returns:
            Plan execution result with per-step CONCISE summaries (no source code).
        """
        logger.info(
            f"Executing {len(request.steps)} steps sequentially (single-process) for {client_id}"
        )

        # Generate task ID and start timer
        plan_task_id = str(uuid.uuid4())
        start_time = time.time()

        # Validate repo root
        try:
            validate_repo_root(request.repo_root)
        except ValueError as e:
            self._log_outcome(
                task_id=plan_task_id,
                tool_name="coder_execute_plan_sequential",
                success=False,
                client_id=client_id,
                reason=f"Input validation failed: {e!s}",
            )
            return PlanExecutionResult(
                overall_status="failed",
                steps=[],
                files_modified=[],
                notes=f"❌ {e!s}",
            )

        # 1. Build rich prompt with all steps using PromptBuilder
        from ninja_coder.prompt_builder import PromptBuilder
        from ninja_coder.result_parser import ResultParser

        builder_prompt = PromptBuilder(request.repo_root)
        prompt = builder_prompt.build_sequential_plan(
            steps=request.steps,
            mode=request.mode,
        )

        # 2. Build instruction
        instruction_builder = InstructionBuilder(request.repo_root, request.mode)
        instruction = instruction_builder.build_quick_task(
            task=prompt,
            context_paths=[],  # Already included in prompt
            allowed_globs=request.global_allowed_globs,
            deny_globs=request.global_deny_globs,
        )

        # 3. Execute (with model fallback on quota/rate-limit/overload).
        # The driver honors ``instruction["model_override"]``, so each
        # attempt can pin a different model without driver changes. Empty
        # fallback chain = single attempt (historical behavior).
        fallback_chain = parse_fallback_chain(self.driver.config.model)
        result = None
        # The request's own ``timeout_seconds`` (when given) is the budget for
        # the WHOLE call: each attempt gets what is left, and a spent budget
        # stops the fallback chain instead of granting every model a fresh one.
        plan_budget_s = self._estimate_sequential_timeout(request)
        deadline = Deadline(plan_budget_s) if plan_budget_s else None
        # First iteration uses the primary model; each subsequent iteration
        # pins the next fallback via ``model_override``.
        for fallback_model in [None, *fallback_chain]:
            attempt_timeout: int | None = plan_budget_s
            if deadline is not None:
                if result is not None and deadline.exhausted():
                    logger.warning(
                        f"Sequential plan budget ({plan_budget_s}s) exhausted; "
                        f"not trying fallback model '{fallback_model}'"
                    )
                    break
                attempt_timeout = deadline.attempt_timeout()
            if fallback_model is not None:
                instruction["model_override"] = fallback_model
                logger.warning(
                    f"Model-side failure in sequential plan for client {client_id}; "
                    f"falling back to model '{fallback_model}'"
                )
            try:
                result = await self.driver.execute_async(
                    repo_root=request.repo_root,
                    step_id=f"sequential_plan_{plan_task_id[:8]}",
                    instruction=instruction,
                    timeout_sec=attempt_timeout,
                    task_type="sequential_plan",
                )
            except Exception as e:
                logger.error(f"Sequential plan execution failed: {e}")
                self._log_outcome(
                    task_id=plan_task_id,
                    tool_name="coder_execute_plan_sequential",
                    success=False,
                    client_id=client_id,
                    reason=f"Execution error: {e!s}",
                )
                return PlanExecutionResult(
                    overall_status="failed",
                    steps=[],
                    files_modified=[],
                    notes=f"❌ Execution error: {e!s}",
                )
            except BaseException as e:
                # Guarantee an outcome entry even on interruption (e.g.
                # CancelledError when the MCP client disconnects mid-flight).
                self._log_outcome(
                    task_id=plan_task_id,
                    tool_name="coder_execute_plan_sequential",
                    success=False,
                    client_id=client_id,
                    reason=f"Execution interrupted ({type(e).__name__}): {e!s}",
                )
                raise

            if result.success:
                break
            # Retry only model-side retryable failures with a fallback left;
            # anything else returns the last error unchanged.
            if not (getattr(result, "aider_error_detected", False) and is_model_side_error(result)):
                break
        assert result is not None  # loop always runs at least once

        # 4. Parse structured result
        if result.success:
            try:
                parser = ResultParser()
                plan_result = parser.parse_plan_result(result.stdout)
            except Exception as e:
                logger.warning(f"Failed to parse structured result: {e}")
                # Fallback: create basic result
                plan_result = PlanExecutionResult(
                    overall_status="success" if result.success else "failed",
                    steps=[
                        StepResult(
                            id=step.id,
                            status="ok",
                            summary="Completed (details in output)",
                            files_touched=[],
                        )
                        for step in request.steps
                    ],
                    files_modified=_paths_within_worktree(
                        result.suspected_touched_paths, result.worktree_path
                    ),
                    notes=(result.notes or result.summary)[:500],
                )
        else:
            plan_result = PlanExecutionResult(
                overall_status="failed",
                steps=[],
                files_modified=[],
                notes=(result.notes or result.summary)[:500],
            )

        if result.notes and result.notes not in plan_result.notes:
            plan_result.notes = (
                f"{plan_result.notes}\n{result.notes}" if plan_result.notes else result.notes
            )[:500]
        plan_result.patch_path = result.patch_path
        plan_result.error = provider_error_info(result)

        # 5. Record metrics
        duration = time.time() - start_time
        self._record_metrics(
            task_id=plan_task_id,
            tool_name="coder_execute_plan_sequential",
            task_description=f"Sequential plan ({len(request.steps)} steps)",
            output=result.stdout,
            duration_sec=duration,
            success=result.success,
            execution_mode=request.mode.value,
            repo_root=request.repo_root,
            client_id=client_id,
        )

        # Guaranteed outcome log (success, failure and driver-reported timeout)
        self._log_outcome(
            task_id=plan_task_id,
            tool_name="coder_execute_plan_sequential",
            success=plan_result.overall_status == "success",
            client_id=client_id,
            reason=None if plan_result.overall_status == "success" else plan_result.notes,
        )

        return plan_result

    def _estimate_sequential_timeout(self, request: SequentialPlanRequest) -> int | None:
        """Resolve this call's CLI budget from the request's own ``timeout_seconds``.

        ``None`` (the field was omitted) defers to the driver's per-task-type
        timeout, which stays environment-configurable — exactly as before.
        """
        return request.timeout_seconds

    async def execute_plan_parallel(
        self, request: ParallelPlanRequest, client_id: str = "default"
    ) -> PlanExecutionResult:
        """Execute CODE WRITING plan steps in ONE subprocess with parallelization instructions."""

        logger.info(
            f"Executing {len(request.steps)} steps in parallel (single-process, fanout={request.fanout}) for {client_id}"
        )

        # Generate task ID and start timer
        plan_task_id = str(uuid.uuid4())
        start_time = time.time()

        # Validate repo root
        try:
            validate_repo_root(request.repo_root)
        except ValueError as e:
            self._log_outcome(
                task_id=plan_task_id,
                tool_name="coder_execute_plan_parallel",
                success=False,
                client_id=client_id,
                reason=f"Input validation failed: {e!s}",
            )
            return PlanExecutionResult(
                overall_status="failed",
                steps=[],
                files_modified=[],
                notes=f"❌ {e!s}",
            )

        # 1. Build rich prompt with all tasks using PromptBuilder
        from ninja_coder.prompt_builder import PromptBuilder
        from ninja_coder.result_parser import ResultParser

        builder_prompt = PromptBuilder(request.repo_root)
        prompt = builder_prompt.build_parallel_plan(
            tasks=request.steps,
            fanout=request.fanout,
            mode=request.mode,
        )

        # 2. Build instruction
        instruction_builder = InstructionBuilder(request.repo_root, request.mode)
        instruction = instruction_builder.build_quick_task(
            task=prompt,
            context_paths=[],  # Already included in prompt
            allowed_globs=request.global_allowed_globs,
            deny_globs=request.global_deny_globs,
        )

        # 3. Execute ONCE (complexity routes isolation via task_type:
        # "simple" -> "quick" = in-place, no worktree; "complex" ->
        # "parallel_plan" = isolated ninja/* worktree). Fail fast on garbage.
        if request.complexity == "simple":
            task_type = "quick"
        elif request.complexity == "complex":
            task_type = "parallel_plan"
        else:  # Defensive: pydantic Literal already rejects this.
            raise ValueError(
                f'Invalid complexity {request.complexity!r}: expected "simple" or "complex"'
            )
        # Execute with model fallback on quota/rate-limit/overload (see
        # sequential path: ``instruction["model_override"]`` pins the model
        # per attempt). Empty fallback chain = single attempt (historical).
        fallback_chain = parse_fallback_chain(self.driver.config.model)
        result = None
        # Same whole-call budget rule as the sequential path.
        plan_budget_s = self._estimate_parallel_timeout(request)
        deadline = Deadline(plan_budget_s) if plan_budget_s else None
        # First iteration uses the primary model; each subsequent iteration
        # pins the next fallback via ``model_override``.
        for fallback_model in [None, *fallback_chain]:
            attempt_timeout: int | None = plan_budget_s
            if deadline is not None:
                if result is not None and deadline.exhausted():
                    logger.warning(
                        f"Parallel plan budget ({plan_budget_s}s) exhausted; "
                        f"not trying fallback model '{fallback_model}'"
                    )
                    break
                attempt_timeout = deadline.attempt_timeout()
            if fallback_model is not None:
                instruction["model_override"] = fallback_model
                logger.warning(
                    f"Model-side failure in parallel plan for client {client_id}; "
                    f"falling back to model '{fallback_model}'"
                )
            try:
                result = await self.driver.execute_async(
                    repo_root=request.repo_root,
                    step_id=f"parallel_plan_{plan_task_id[:8]}",
                    instruction=instruction,
                    timeout_sec=attempt_timeout,
                    task_type=task_type,
                )
            except Exception as e:
                logger.error(f"Parallel plan execution failed: {e}")
                self._log_outcome(
                    task_id=plan_task_id,
                    tool_name="coder_execute_plan_parallel",
                    success=False,
                    client_id=client_id,
                    reason=f"Execution error: {e!s}",
                )
                return PlanExecutionResult(
                    overall_status="failed",
                    steps=[],
                    files_modified=[],
                    notes=f"❌ Execution error: {e!s}",
                )
            except BaseException as e:
                # Guarantee an outcome entry even on interruption (e.g.
                # CancelledError when the MCP client disconnects mid-flight).
                self._log_outcome(
                    task_id=plan_task_id,
                    tool_name="coder_execute_plan_parallel",
                    success=False,
                    client_id=client_id,
                    reason=f"Execution interrupted ({type(e).__name__}): {e!s}",
                )
                raise

            if result.success:
                break
            # Retry only model-side retryable failures with a fallback left;
            # anything else returns the last error unchanged.
            if not (getattr(result, "aider_error_detected", False) and is_model_side_error(result)):
                break
        assert result is not None  # loop always runs at least once

        # 4. Parse structured result
        if result.success:
            try:
                parser = ResultParser()
                plan_result = parser.parse_plan_result(result.stdout)
            except Exception as e:
                logger.warning(f"Failed to parse structured result: {e}")
                # Fallback: create basic result
                plan_result = PlanExecutionResult(
                    overall_status="success" if result.success else "failed",
                    steps=[
                        StepResult(
                            id=step.id,
                            status="ok",
                            summary="Completed (details in output)",
                            files_touched=[],
                        )
                        for step in request.steps
                    ],
                    files_modified=_paths_within_worktree(
                        result.suspected_touched_paths, result.worktree_path
                    ),
                    notes=(result.notes or result.summary)[:500],
                )
        else:
            plan_result = PlanExecutionResult(
                overall_status="failed",
                steps=[],
                files_modified=[],
                notes=(result.notes or result.summary)[:500],
            )

        if result.notes and result.notes not in plan_result.notes:
            plan_result.notes = (
                f"{plan_result.notes}\n{result.notes}" if plan_result.notes else result.notes
            )[:500]
        plan_result.patch_path = result.patch_path
        plan_result.error = provider_error_info(result)

        # 5. Record metrics
        duration = time.time() - start_time
        self._record_metrics(
            task_id=plan_task_id,
            tool_name="coder_execute_plan_parallel",
            task_description=f"Parallel plan ({len(request.steps)} tasks)",
            output=result.stdout,
            duration_sec=duration,
            success=result.success,
            execution_mode=request.mode.value,
            repo_root=request.repo_root,
            client_id=client_id,
        )

        # Guaranteed outcome log (success, failure and driver-reported timeout)
        self._log_outcome(
            task_id=plan_task_id,
            tool_name="coder_execute_plan_parallel",
            success=plan_result.overall_status == "success",
            client_id=client_id,
            reason=None if plan_result.overall_status == "success" else plan_result.notes,
        )

        return plan_result

    def _estimate_parallel_timeout(self, request: ParallelPlanRequest) -> int | None:
        """Resolve this call's CLI budget from the request's own ``timeout_seconds``.

        ``None`` (the field was omitted) defers to the driver's per-task-type
        timeout, which stays environment-configurable — exactly as before.
        """
        return request.timeout_seconds

    async def get_agents(
        self,
        request: GetAgentsRequest,
        client_id: str = "default",
    ) -> GetAgentsResult:
        """Get information about available specialized agents.

        Args:
            request: Get agents request parameters.
            client_id: Client identifier for isolation and rate limiting.

        Returns:
            Get agents result with agent information.
        """
        logger.info(f"[{client_id}] Getting available agents")

        try:
            # Import multi-agent orchestrator
            from ninja_coder.multi_agent import MultiAgentOrchestrator

            # Create orchestrator (requires OpenCode strategy)
            if hasattr(self.driver._strategy, "build_command_with_multi_agent"):
                orchestrator = MultiAgentOrchestrator(self.driver._strategy)
                summary = orchestrator.get_agent_summary()

                agents = [
                    AgentInfo(
                        name=agent["name"],
                        description=agent["description"],
                        keywords=agent["keywords"],
                    )
                    for agent in summary["agents"]
                ]

                return GetAgentsResult(
                    status="ok",
                    total_agents=summary["total_agents"],
                    agents=agents,
                )
            else:
                return GetAgentsResult(
                    status="error",
                    total_agents=0,
                    agents=[],
                )

        except Exception as e:
            logger.error(f"[{client_id}] Get agents failed: {e}", exc_info=True)
            return GetAgentsResult(
                status="error",
                total_agents=0,
                agents=[],
            )

    async def multi_agent_task(
        self,
        request: MultiAgentTaskRequest,
        client_id: str = "default",
    ) -> MultiAgentTaskResult:
        """Execute task with multi-agent orchestration.

        Args:
            request: Multi-agent task request parameters.
            client_id: Client identifier for isolation and rate limiting.

        Returns:
            Multi-agent task result.
        """
        logger.info(f"[{client_id}] Executing multi-agent task for {request.repo_root}")

        step_id = f"multiagent_{int(datetime.utcnow().timestamp())}"

        try:
            # Verify strategy supports multi-agent
            if not hasattr(self.driver._strategy, "build_command_with_multi_agent"):
                return MultiAgentTaskResult(
                    status="error",
                    summary="❌ Multi-agent orchestration requires OpenCode CLI",
                    notes="Current CLI does not support multi-agent mode. Set NINJA_CODE_BIN=opencode",
                    agents_used=[],
                    message="❌ Multi-agent orchestration requires OpenCode CLI",
                )

            # Import multi-agent orchestrator
            from ninja_coder.multi_agent import MultiAgentOrchestrator

            orchestrator = MultiAgentOrchestrator(self.driver._strategy)

            # Analyze task
            analysis = orchestrator.analyze_task(request.task, request.context_paths)

            # Select agents
            agents = orchestrator.select_agents(request.task, analysis)
            logger.info(f"🤖 Selected {len(agents)} agents: {', '.join(agents)}")

            # Build enhanced prompt with ultrawork
            context = {
                "complexity": analysis.complexity,
                "task_type": analysis.task_type,
                "estimated_files": analysis.estimated_files,
            }
            enhanced_prompt = orchestrator.build_ultrawork_prompt(request.task, agents, context)

            # Build instruction
            builder = InstructionBuilder(request.repo_root, mode=ExecutionMode.QUICK)
            instruction = builder.build_quick_task(
                task=enhanced_prompt,
                context_paths=request.context_paths,
                allowed_globs=request.allowed_globs,
                deny_globs=request.deny_globs,
            )

            # Execute task
            result = await self.driver.execute_async(
                repo_root=request.repo_root,
                step_id=step_id,
                instruction=instruction,
                timeout_sec=request.timeout_seconds,
                task_type="parallel",  # Multi-agent is like parallel execution
            )

            if result.success:
                return MultiAgentTaskResult(
                    status="ok",
                    summary=result.summary,
                    notes=result.notes,
                    agents_used=agents,
                    suspected_touched_paths=result.suspected_touched_paths,
                    session_id=None,  # Session support removed
                    message=result.summary,
                )
            else:
                return MultiAgentTaskResult(
                    status="error",
                    summary=result.summary,
                    notes=result.notes,
                    agents_used=agents,
                    suspected_touched_paths=result.suspected_touched_paths,
                    session_id=None,  # Session support removed
                    error=provider_error_info(result),
                    message=result.summary,
                )

        except Exception as e:
            logger.error(f"[{client_id}] Multi-agent task failed: {e}", exc_info=True)
            return MultiAgentTaskResult(
                status="error",
                summary=f"❌ Failed to execute multi-agent task: {str(e)[:100]}",
                notes=str(e),
                agents_used=[],
                message=f"❌ Failed to execute multi-agent task: {str(e)[:100]}",
            )

    async def list_branches(
        self,
        request: BranchListRequest,
        client_id: str = "default",
    ) -> BranchListResult:
        """List ``ninja/*`` isolation branches of a repository.

        Args:
            request: Branch list request.
            client_id: Client identifier for logging.

        Returns:
            Branch list result (never raises).
        """
        logger.info(f"[{client_id}] Listing isolation branches in {request.repo_root}")
        try:
            validate_repo_root(request.repo_root)
            branches = WorktreeManager().list_branches(request.repo_root)
            return BranchListResult(
                status="ok",
                branches=branches,
                message=f"✅ Found {len(branches)} isolation branch(es)",
            )
        except (ValueError, WorktreeGitError) as e:
            return BranchListResult(status="error", branches=[], message=f"❌ {e!s}"[:300])

    async def merge_branch(
        self,
        request: BranchMergeRequest,
        client_id: str = "default",
    ) -> BranchMergeResult:
        """Merge a ``ninja/*`` isolation branch into the repository's current branch.

        Args:
            request: Branch merge request.
            client_id: Client identifier for logging.

        Returns:
            Branch merge result (never raises). A conflicting merge is aborted.
        """
        logger.info(f"[{client_id}] Merging {request.branch} into {request.repo_root}")
        try:
            validate_repo_root(request.repo_root)
            head = WorktreeManager().merge_branch(request.repo_root, request.branch)
            return BranchMergeResult(
                status="ok",
                branch=request.branch,
                head=head,
                message=f"✅ Merged {request.branch} into the current branch",
            )
        except (ValueError, WorktreeGitError) as e:
            return BranchMergeResult(
                status="error",
                branch=request.branch,
                head=None,
                message=f"❌ Merge failed (aborted, repository unchanged): {e!s}"[:500],
            )

    async def discard_branch(
        self,
        request: BranchDiscardRequest,
        client_id: str = "default",
    ) -> BranchDiscardResult:
        """Delete a ``ninja/*`` isolation branch.

        Args:
            request: Branch discard request.
            client_id: Client identifier for logging.

        Returns:
            Branch discard result (never raises). Without ``force`` git refuses
            to delete a branch whose commits are not merged.
        """
        logger.info(f"[{client_id}] Discarding {request.branch} in {request.repo_root}")
        try:
            validate_repo_root(request.repo_root)
            WorktreeManager().delete_branch(request.repo_root, request.branch, force=request.force)
            return BranchDiscardResult(
                status="ok",
                branch=request.branch,
                message=f"✅ Deleted branch {request.branch}",
            )
        except (ValueError, WorktreeGitError) as e:
            return BranchDiscardResult(
                status="error",
                branch=request.branch,
                message=f"❌ {e!s}"[:500],
            )

    async def query_logs(
        self,
        request: QueryLogsRequest,
        client_id: str = "default",
    ) -> QueryLogsResult:
        """Query structured logs with filters.

        Args:
            request: Query logs request parameters.
            client_id: Client identifier for isolation and rate limiting.

        Returns:
            Query logs result with matching entries.
        """
        logger.info(
            f"[{client_id}] Querying logs: session_id={request.session_id}, "
            f"task_id={request.task_id}, level={request.level}, limit={request.limit}"
        )

        try:
            # Query using driver's structured logger
            entries = self.driver.structured_logger.query_logs(
                session_id=request.session_id,
                task_id=request.task_id,
                cli_name=request.cli_name,
                level=request.level,
                limit=request.limit,
                offset=request.offset,
            )

            # Count total matching entries
            total_count = self.driver.structured_logger.count_logs(
                session_id=request.session_id,
                task_id=request.task_id,
                cli_name=request.cli_name,
                level=request.level,
            )

            return QueryLogsResult(
                status="ok",
                entries=entries,
                total_count=total_count,
                returned_count=len(entries),
                message=f"✅ Found {total_count} matching log entries (returned {len(entries)})",
            )

        except Exception as e:
            logger.error(f"[{client_id}] Query logs failed: {e}", exc_info=True)
            return QueryLogsResult(
                status="error",
                entries=[],
                total_count=0,
                returned_count=0,
                message=f"❌ Failed to query logs: {str(e)[:100]}",
            )


# Singleton executor instance
_executor: ToolExecutor | None = None
_executor_config_hash: str | None = None


def _get_config_hash() -> str:
    """
    Get a hash of the current configuration from environment variables.

    This is used to detect when configuration changes require recreating the executor.
    """
    import hashlib

    from ninja_common.secrets import get_secret

    # Get all config-relevant env vars. Secrets are recorded only as a
    # presence flag — their value is never read into the hash.
    config_vars = [
        ("NINJA_CODE_BIN", os.getenv("NINJA_CODE_BIN", "")),
        ("NINJA_MODEL", os.getenv("NINJA_MODEL", "")),
        ("OPENROUTER_MODEL", os.getenv("OPENROUTER_MODEL", "")),
        ("OPENAI_MODEL", os.getenv("OPENAI_MODEL", "")),
        ("OPENAI_BASE_URL", os.getenv("OPENAI_BASE_URL", "")),
        ("OPENROUTER_API_KEY", "set" if get_secret("OPENROUTER_API_KEY") else ""),
        ("OPENAI_API_KEY", "set" if get_secret("OPENAI_API_KEY") else ""),
        ("NINJA_TIMEOUT_SEC", os.getenv("NINJA_TIMEOUT_SEC", "")),
    ]

    # Create a stable hash of the configuration
    config_str = "|".join(f"{k}={v}" for k, v in sorted(config_vars))
    return hashlib.sha256(config_str.encode()).hexdigest()


def get_executor() -> ToolExecutor:
    """
    Get the global tool executor instance.

    If configuration has changed since last call, recreates the executor
    with the new configuration.
    """
    global _executor, _executor_config_hash

    current_config_hash = _get_config_hash()

    # Recreate executor if config changed or doesn't exist
    if _executor is None or _executor_config_hash != current_config_hash:
        if _executor is not None:
            logger.info("Configuration changed, recreating executor")
        _executor = ToolExecutor()
        _executor_config_hash = current_config_hash

    return _executor


def reset_executor() -> None:
    """Reset the global tool executor (for testing)."""
    global _executor, _executor_config_hash
    _executor = None
    _executor_config_hash = None
