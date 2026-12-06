"""OpenTelemetry wiring: opt-in export, the ``ninja.job`` span, env-carrier propagation."""

from __future__ import annotations

import functools
import logging
import sys
from typing import TYPE_CHECKING, Any

import pytest
from opentelemetry import context as otel_context
from opentelemetry import trace
from opentelemetry.trace import NonRecordingSpan, SpanContext, TraceFlags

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


def test_missing_extra_is_a_noop_not_a_crash(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    # A ``None`` entry makes ``import opentelemetry.sdk.trace`` raise ImportError.
    monkeypatch.setitem(sys.modules, "opentelemetry.sdk.trace", None)
    with caplog.at_level(logging.WARNING, logger=telemetry.__name__):
        assert (
            configure_telemetry("ninja-test", environ=ENDPOINT_ENV, install_global=False) is None
        )
    # Export was requested by env, so the failure is visible, not silent.
    assert any(
        record.levelno == logging.WARNING and "otel" in record.getMessage()
        for record in caplog.records
    )


def test_exporter_build_failure_never_crashes_startup(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    def broken(_environ: object) -> object:
        raise RuntimeError("bad OTEL_EXPORTER_OTLP_HEADERS")

    monkeypatch.setattr(telemetry, "_otlp_exporter", broken)
    with caplog.at_level(logging.WARNING, logger=telemetry.__name__):
        assert (
            configure_telemetry("ninja-test", environ=ENDPOINT_ENV, install_global=False) is None
        )
    assert any(
        record.levelno == logging.WARNING and "bad OTEL_EXPORTER_OTLP_HEADERS" in record.getMessage()
        for record in caplog.records
    )


def test_provider_install_failure_never_crashes_startup(
    monkeypatch: pytest.MonkeyPatch, exporter: Any, caplog: pytest.LogCaptureFixture
) -> None:
    def refuse(_provider: object) -> None:
        raise RuntimeError("provider refused")

    monkeypatch.setattr(telemetry.trace, "set_tracer_provider", refuse)
    monkeypatch.setitem(telemetry._state, "configured", False)
    with caplog.at_level(logging.WARNING, logger=telemetry.__name__):
        assert configure_telemetry("ninja-test", environ=ENDPOINT_ENV, exporter=exporter) is None
    assert telemetry._state["configured"] is False
    assert any("provider refused" in record.getMessage() for record in caplog.records)


def test_no_env_logs_nothing_above_debug(caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level(logging.DEBUG, logger=telemetry.__name__):
        assert configure_telemetry("ninja-test", environ={}, install_global=False) is None
    assert all(record.levelno <= logging.DEBUG for record in caplog.records)


def test_installed_otlp_exporters_import_cleanly() -> None:
    # Guards the venv against an opentelemetry-api / -sdk version skew (the
    # grpc exporter import broke with api 1.46.1 against sdk 1.45.2).
    from opentelemetry.exporter.otlp.proto.grpc.trace_exporter import OTLPSpanExporter as Grpc
    from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter as Http

    assert Grpc is not None
    assert Http is not None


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


def test_with_trace_context_is_a_passthrough_without_a_span(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv(TRACEPARENT_ENV, raising=False)
    monkeypatch.delenv(TRACESTATE_ENV, raising=False)
    assert with_trace_context(None) is None
    env = {"PATH": "/bin"}
    result = with_trace_context(env)
    assert result == env
    assert result is not env


FOREIGN_TRACEPARENT = "00-0af7651916cd43dd8448eb211c80319c-b7ad6b7169203331-01"


def test_no_injection_when_telemetry_is_off() -> None:
    # Global provider is the API no-op: spans are not recording.
    with job_span("job-off", module="coder", tool="coder_simple_task") as span:
        assert not span.is_recording()
        result = with_trace_context({"PATH": "/bin"})
    assert result == {"PATH": "/bin"}


def test_no_injection_from_a_propagated_but_unrecorded_context() -> None:
    # Telemetry off, but the request carried a traceparent in _meta: the
    # context is valid yet nothing records it, so children must not join it.
    remote = SpanContext(
        trace_id=0x1234,
        span_id=0x5678,
        is_remote=True,
        trace_flags=TraceFlags(TraceFlags.SAMPLED),
    )
    token = otel_context.attach(trace.set_span_in_context(NonRecordingSpan(remote)))
    try:
        result = with_trace_context({"PATH": "/bin"})
    finally:
        otel_context.detach(token)
    assert result == {"PATH": "/bin"}


def test_inherited_traceparent_is_stripped_when_not_valid_for_context(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Explicit child env carrying the server's own (foreign) trace context.
    explicit = with_trace_context(
        {"PATH": "/bin", TRACEPARENT_ENV: FOREIGN_TRACEPARENT, TRACESTATE_ENV: "v=1"}
    )
    assert explicit == {"PATH": "/bin"}

    # Inherited environment (env=None): the copy drops the server's variables.
    monkeypatch.setenv(TRACEPARENT_ENV, FOREIGN_TRACEPARENT)
    monkeypatch.setenv(TRACESTATE_ENV, "v=1")
    inherited = with_trace_context(None)
    assert inherited is not None
    assert TRACEPARENT_ENV not in inherited
    assert TRACESTATE_ENV not in inherited


def test_inherited_traceparent_matching_current_context_is_kept() -> None:
    parent = SpanContext(
        trace_id=0x0AF7651916CD43DD8448EB211C80319C,
        span_id=0xB7AD6B7169203331,
        is_remote=True,
        trace_flags=TraceFlags(TraceFlags.SAMPLED),
    )
    token = otel_context.attach(trace.set_span_in_context(NonRecordingSpan(parent)))
    try:
        result = with_trace_context({"PATH": "/bin", TRACEPARENT_ENV: FOREIGN_TRACEPARENT})
    finally:
        otel_context.detach(token)
    assert result == {"PATH": "/bin", TRACEPARENT_ENV: FOREIGN_TRACEPARENT}


def test_with_trace_context_drops_a_foreign_tracestate(provider: TracerProvider) -> None:
    stale = {"PATH": "/bin", TRACESTATE_ENV: "vendor=stale"}
    with job_span("job-2", module=None, tool=None, tracer_provider=provider):
        result = with_trace_context(stale)

    assert result is not None
    assert result[TRACEPARENT_ENV].startswith("00-")
    assert TRACESTATE_ENV not in result
    assert stale[TRACESTATE_ENV] == "vendor=stale"  # caller's mapping untouched
