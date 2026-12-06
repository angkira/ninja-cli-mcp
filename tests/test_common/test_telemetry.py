"""OpenTelemetry wiring: opt-in export, the ``ninja.job`` span, env-carrier propagation."""

from __future__ import annotations

import functools
import sys
from typing import TYPE_CHECKING, Any

import pytest

from ninja_common import telemetry
from ninja_common.jobs import JobManager
from ninja_common.mcp_ext.models import CreateTaskResult
from ninja_common.mcp_ext.tasks import TasksExtension
from ninja_common.mcp_ext.tasks_store import SqliteTaskStore
from ninja_common.subprocess_runner import run_cancellable
from ninja_common.telemetry import (
    ATTR_JOB_ID,
    ATTR_MODULE,
    ATTR_TOOL,
    JOB_SPAN_NAME,
    TRACEPARENT_ENV,
    TRACESTATE_ENV,
    configure_telemetry,
    job_span,
    telemetry_requested,
    with_trace_context,
)


sdk_trace = pytest.importorskip("opentelemetry.sdk.trace")
in_memory = pytest.importorskip("opentelemetry.sdk.trace.export.in_memory_span_exporter")

if TYPE_CHECKING:
    from pathlib import Path

    from opentelemetry.sdk.trace import TracerProvider


ENDPOINT_ENV = {"OTEL_EXPORTER_OTLP_ENDPOINT": "http://127.0.0.1:4318"}
PRINT_TRACE_ENV = (
    "import os; print(os.environ.get('TRACEPARENT', ''));"
    " print(os.environ.get('TRACESTATE', ''))"
)


@pytest.fixture
def exporter() -> Any:
    return in_memory.InMemorySpanExporter()


@pytest.fixture
def provider(exporter: Any) -> TracerProvider:
    installed = configure_telemetry(
        "ninja-test", environ=ENDPOINT_ENV, exporter=exporter, install_global=False
    )
    assert installed is not None
    return installed


def w3c_traceparent(context: Any) -> str:
    """The W3C ``traceparent`` value a span context propagates as."""
    return f"00-{context.trace_id:032x}-{context.span_id:016x}-{int(context.trace_flags):02x}"


def finished(provider: TracerProvider, exporter: Any) -> list[Any]:
    provider.force_flush()
    return list(exporter.get_finished_spans())


# --------------------------------------------------------------------------- #
# Opt-in configuration
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    ("environ", "expected"),
    [
        ({}, False),
        ({"OTEL_TRACES_EXPORTER": "none"}, False),
        ({"OTEL_TRACES_EXPORTER": "none", **ENDPOINT_ENV}, False),
        ({"OTEL_TRACES_EXPORTER": "otlp"}, True),
        (ENDPOINT_ENV, True),
        ({"OTEL_EXPORTER_OTLP_TRACES_ENDPOINT": "http://collector:4318/v1/traces"}, True),
    ],
)
def test_telemetry_requested(environ: dict[str, str], expected: bool) -> None:
    assert telemetry_requested(environ) is expected


def test_noop_without_env(monkeypatch: pytest.MonkeyPatch) -> None:
    def must_not_install(_provider: Any) -> None:
        raise AssertionError("a tracer provider was installed without OTEL_* env")

    monkeypatch.setattr(telemetry.trace, "set_tracer_provider", must_not_install)
    assert configure_telemetry("ninja-test", environ={}) is None


def test_missing_extra_is_a_noop_not_a_crash(monkeypatch: pytest.MonkeyPatch) -> None:
    # A ``None`` entry makes ``import opentelemetry.sdk.trace`` raise ImportError.
    monkeypatch.setitem(sys.modules, "opentelemetry.sdk.trace", None)
    assert configure_telemetry("ninja-test", environ=ENDPOINT_ENV, install_global=False) is None


def test_global_install_happens_once(monkeypatch: pytest.MonkeyPatch, exporter: Any) -> None:
    installed: list[Any] = []
    monkeypatch.setattr(telemetry.trace, "set_tracer_provider", installed.append)
    monkeypatch.setitem(telemetry._state, "configured", False)

    first = configure_telemetry("ninja-test", environ=ENDPOINT_ENV, exporter=exporter)
    second = configure_telemetry("ninja-test", environ=ENDPOINT_ENV, exporter=exporter)

    assert first is not None
    assert second is None
    assert installed == [first]
    first.shutdown()


@pytest.mark.parametrize("protocol", ["http/protobuf", "grpc"])
def test_default_otlp_exporter_is_built_from_env(protocol: str) -> None:
    environ = {**ENDPOINT_ENV, "OTEL_EXPORTER_OTLP_PROTOCOL": protocol}
    provider = configure_telemetry("ninja-test", environ=environ, install_global=False)
    assert provider is not None
    assert provider.resource.attributes["service.name"] == "ninja-test"
    provider.shutdown()


def test_console_exporter_writes_to_stderr_not_stdout(
    capsys: pytest.CaptureFixture[str],
) -> None:
    provider = configure_telemetry(
        "ninja-test", environ={"OTEL_TRACES_EXPORTER": "console"}, install_global=False
    )
    assert provider is not None
    with job_span("job-c", module="agent", tool=None, tracer_provider=provider):
        pass
    provider.force_flush()
    provider.shutdown()

    captured = capsys.readouterr()
    assert captured.out == ""
    assert JOB_SPAN_NAME in captured.err


def test_only_unsupported_exporters_is_a_noop() -> None:
    assert (
        configure_telemetry(
            "ninja-test", environ={"OTEL_TRACES_EXPORTER": "zipkin"}, install_global=False
        )
        is None
    )


# --------------------------------------------------------------------------- #
# ninja.job span + TRACEPARENT in the child
# --------------------------------------------------------------------------- #


async def test_job_span_recorded_and_traceparent_reaches_subprocess(
    provider: TracerProvider, exporter: Any
) -> None:
    with job_span("job-1", module="coder", tool="coder_simple_task", tracer_provider=provider) as span:
        child = await run_cancellable([sys.executable, "-c", PRINT_TRACE_ENV], timeout=30)
        context = span.get_span_context()

    traceparent = child.stdout.splitlines()[0]
    assert traceparent == w3c_traceparent(context)

    (recorded,) = finished(provider, exporter)
    assert recorded.name == JOB_SPAN_NAME
    assert recorded.attributes == {
        ATTR_JOB_ID: "job-1",
        ATTR_MODULE: "coder",
        ATTR_TOOL: "coder_simple_task",
    }
    assert recorded.resource.attributes["service.name"] == "ninja-test"


async def test_job_manager_runs_each_job_in_a_job_span(
    provider: TracerProvider,
    exporter: Any,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        "ninja_common.jobs.job_span", functools.partial(job_span, tracer_provider=provider)
    )
    jobs = JobManager(SqliteTaskStore(tmp_path / "tasks.db"), module="coder")
    child_env: list[str] = []

    async def work() -> dict[str, Any]:
        child = await run_cancellable([sys.executable, "-c", PRINT_TRACE_ENV], timeout=30)
        child_env.append(child.stdout.splitlines()[0])
        return {"content": [{"type": "text", "text": "ok"}], "isError": False}

    await jobs.run_tracked(work, status_message="coder_simple_task", tool="coder_simple_task")

    (recorded,) = finished(provider, exporter)
    assert recorded.name == JOB_SPAN_NAME
    assert recorded.attributes[ATTR_MODULE] == "coder"
    assert recorded.attributes[ATTR_TOOL] == "coder_simple_task"
    job_id = recorded.attributes[ATTR_JOB_ID]
    assert (await jobs.status(str(job_id))) is not None
    assert child_env == [w3c_traceparent(recorded.context)]


class _TasksContext:
    """Minimal request context: a 2026-07-28 client that declared the Tasks extension."""

    protocol_version = "2026-07-28"

    def __init__(self) -> None:
        capabilities = type("Caps", (), {"extensions": {"io.modelcontextprotocol/tasks": {}}})()
        self.session = type("Session", (), {"client_capabilities": capabilities})()


async def test_tasks_extension_runs_each_task_in_a_job_span(
    provider: TracerProvider,
    exporter: Any,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from mcp_types import CallToolRequestParams

    monkeypatch.setattr(
        "ninja_common.mcp_ext.tasks.job_span", functools.partial(job_span, tracer_provider=provider)
    )
    ext = TasksExtension(
        SqliteTaskStore(tmp_path / "tasks.db"), task_tools=["agent_exec_pipeline"], module="agent"
    )

    async def call_next(_ctx: Any) -> dict[str, Any]:
        return {"content": [], "isError": False}

    handle = await ext.intercept_tool_call(
        CallToolRequestParams(name="agent_exec_pipeline", arguments={}), _TasksContext(), call_next
    )
    assert isinstance(handle, CreateTaskResult)
    task_id = handle.task_id
    await ext.wait_for(task_id, timeout=10)

    (recorded,) = finished(provider, exporter)
    assert recorded.attributes == {
        ATTR_JOB_ID: task_id,
        ATTR_MODULE: "agent",
        ATTR_TOOL: "agent_exec_pipeline",
    }


# --------------------------------------------------------------------------- #
# Env carrier without an active span
# --------------------------------------------------------------------------- #


def test_with_trace_context_is_a_passthrough_without_a_span() -> None:
    assert with_trace_context(None) is None
    env = {"PATH": "/bin"}
    result = with_trace_context(env)
    assert result == env
    assert result is not env


def test_with_trace_context_drops_a_foreign_tracestate(provider: TracerProvider) -> None:
    stale = {"PATH": "/bin", TRACESTATE_ENV: "vendor=stale"}
    with job_span("job-2", module=None, tool=None, tracer_provider=provider):
        result = with_trace_context(stale)

    assert result is not None
    assert result[TRACEPARENT_ENV].startswith("00-")
    assert TRACESTATE_ENV not in result
    assert stale[TRACESTATE_ENV] == "vendor=stale"  # caller's mapping untouched
