"""OpenTelemetry wiring for the ninja MCP servers.

The MCP SDK already wraps every inbound request in a span
(``OpenTelemetryMiddleware``) and propagates W3C ``traceparent`` through
``_meta``, but against the no-op tracer provider of ``opentelemetry-api``
nothing is exported. This module adds the three pieces the servers need:

* :func:`configure_telemetry` — installs an exporting ``TracerProvider`` at
  server startup **only** when the operator asked for it
  (``OTEL_EXPORTER_OTLP_ENDPOINT`` / ``OTEL_EXPORTER_OTLP_TRACES_ENDPOINT`` /
  ``OTEL_TRACES_EXPORTER``) *and* the optional ``ninja-mcp[otel]`` extra is
  installed. Otherwise it does nothing and never fails startup.
* :func:`job_span` — the ``ninja.job`` span around one durable job/task run.
* :func:`with_trace_context` — W3C env-carrier propagation
  (``TRACEPARENT``/``TRACESTATE``) into spawned CLI subprocesses.

``opentelemetry-api`` is a hard dependency of ``mcp`` itself, so the API is
always importable; only the SDK and exporter are optional.
"""

from __future__ import annotations

import logging
import os
import sys
from contextlib import contextmanager
from typing import TYPE_CHECKING, Final

from opentelemetry import propagate, trace


if TYPE_CHECKING:
    from collections.abc import Iterator, Mapping

    from opentelemetry.sdk.trace import TracerProvider as SdkTracerProvider
    from opentelemetry.sdk.trace.export import SpanExporter
    from opentelemetry.trace import Span


logger = logging.getLogger(__name__)

#: Generic OTLP endpoint (all signals).
OTLP_ENDPOINT_ENV: Final = "OTEL_EXPORTER_OTLP_ENDPOINT"
#: Traces-only OTLP endpoint.
OTLP_TRACES_ENDPOINT_ENV: Final = "OTEL_EXPORTER_OTLP_TRACES_ENDPOINT"
#: Exporter selector; ``none`` disables export explicitly.
TRACES_EXPORTER_ENV: Final = "OTEL_TRACES_EXPORTER"
#: OTLP wire protocol selectors (traces-specific wins over generic).
OTLP_PROTOCOL_ENV: Final = "OTEL_EXPORTER_OTLP_PROTOCOL"
OTLP_TRACES_PROTOCOL_ENV: Final = "OTEL_EXPORTER_OTLP_TRACES_PROTOCOL"

#: ``OTEL_TRACES_EXPORTER`` values (comma-separated list per the OTel spec).
EXPORTER_NONE: Final = "none"
EXPORTER_OTLP: Final = "otlp"
#: Console exporter; always written to stderr (stdout is the stdio MCP transport).
EXPORTER_CONSOLE: Final = "console"
#: OTLP protocol value selecting the gRPC exporter (anything else: HTTP/protobuf).
OTLP_PROTOCOL_GRPC: Final = "grpc"

#: Instrumentation scope of the spans this package creates.
TRACER_NAME: Final = "ninja-mcp"

#: Span wrapping one durable job/task execution.
JOB_SPAN_NAME: Final = "ninja.job"
ATTR_JOB_ID: Final = "ninja.job.id"
ATTR_MODULE: Final = "ninja.module"
ATTR_TOOL: Final = "ninja.tool"

#: W3C env-carrier variable names for child processes.
TRACEPARENT_ENV: Final = "TRACEPARENT"
TRACESTATE_ENV: Final = "TRACESTATE"
_TRACEPARENT_KEY: Final = "traceparent"
_TRACESTATE_KEY: Final = "tracestate"

_state: dict[str, bool] = {"configured": False, "skip_logged": False}
"""Process-wide guard: the OTel tracer provider itself is process-global."""


def telemetry_requested(environ: Mapping[str, str]) -> bool:
    """Whether the environment asks for trace export.

    Args:
        environ: Environment to inspect.

    Returns:
        ``True`` when an OTLP endpoint or a traces exporter other than
        ``none`` is configured.
    """
    exporter = environ.get(TRACES_EXPORTER_ENV, "").strip().lower()
    if exporter == EXPORTER_NONE:
        return False
    if exporter:
        return True
    return bool(environ.get(OTLP_ENDPOINT_ENV) or environ.get(OTLP_TRACES_ENDPOINT_ENV))


def _skip(reason: str) -> None:
    """Log once, at debug, why telemetry stays a no-op (export was not requested)."""
    if not _state["skip_logged"]:
        _state["skip_logged"] = True
        logger.debug("OpenTelemetry export disabled: %s", reason)


def _requested_but_unavailable(reason: str) -> None:
    """Warn that the environment asked for export but it could not be set up."""
    logger.warning("OpenTelemetry export requested but not enabled: %s", reason)


def _requested_exporters(environ: Mapping[str, str]) -> list[str]:
    """Exporter names from ``OTEL_TRACES_EXPORTER``; ``otlp`` when only an endpoint is set."""
    raw = environ.get(TRACES_EXPORTER_ENV, "")
    names = [name.strip().lower() for name in raw.split(",") if name.strip()]
    return names or [EXPORTER_OTLP]


def _otlp_exporter(environ: Mapping[str, str]) -> SpanExporter:
    """Build the OTLP span exporter selected by the OTLP protocol env vars.

    The exporter reads endpoint, headers and timeouts from the standard
    ``OTEL_EXPORTER_OTLP_*`` variables itself.

    Raises:
        ImportError: The ``otel`` extra (OTLP exporter) is not installed.
    """
    protocol = (
        environ.get(OTLP_TRACES_PROTOCOL_ENV) or environ.get(OTLP_PROTOCOL_ENV) or ""
    ).lower()
    if protocol == OTLP_PROTOCOL_GRPC:
        from opentelemetry.exporter.otlp.proto.grpc.trace_exporter import (
            OTLPSpanExporter as GrpcSpanExporter,
        )

        return GrpcSpanExporter()
    from opentelemetry.exporter.otlp.proto.http.trace_exporter import (
        OTLPSpanExporter as HttpSpanExporter,
    )

    return HttpSpanExporter()


def _exporters_from_env(environ: Mapping[str, str]) -> list[SpanExporter]:
    """Build every supported exporter named by the environment.

    Unsupported names (e.g. ``zipkin``) are skipped with a debug log rather
    than failing startup.

    Raises:
        ImportError: The ``otel`` extra is not installed.
    """
    exporters: list[SpanExporter] = []
    for name in _requested_exporters(environ):
        if name == EXPORTER_OTLP:
            exporters.append(_otlp_exporter(environ))
        elif name == EXPORTER_CONSOLE:
            from opentelemetry.sdk.trace.export import ConsoleSpanExporter

            exporters.append(ConsoleSpanExporter(out=sys.stderr))
        else:
            logger.debug("Unsupported %s value %r ignored", TRACES_EXPORTER_ENV, name)
    return exporters


def configure_telemetry(
    service_name: str,
    *,
    environ: Mapping[str, str] | None = None,
    exporter: SpanExporter | None = None,
    install_global: bool = True,
) -> SdkTracerProvider | None:
    """Install an exporting tracer provider when the operator configured one.

    Safe to call from every server entry point (stdio and HTTP): it never
    raises — a missing extra, an unsupported exporter or any failure while
    building the exporter/provider is logged at WARNING (export was requested
    but is off) and the server starts without telemetry. Without ``OTEL_*``
    configuration it logs once at debug. Only the first successful global
    installation takes effect.

    Args:
        service_name: ``service.name`` resource attribute (e.g. ``ninja-coder``).
        environ: Environment to read; defaults to ``os.environ``.
        exporter: Span exporter to use instead of the ones named by the
            environment (tests inject an in-memory exporter here).
        install_global: Register the provider as the process-global one (the
            SDK's request spans and :func:`job_span` then export through it).

    Returns:
        The installed provider, or ``None`` when telemetry stays a no-op.
    """
    env = os.environ if environ is None else environ
    if not telemetry_requested(env):
        _skip(f"neither {OTLP_ENDPOINT_ENV} nor {TRACES_EXPORTER_ENV} is set")
        return None
    if install_global and _state["configured"]:
        logger.debug("OpenTelemetry already configured for this process")
        return None
    try:
        from opentelemetry.sdk.resources import SERVICE_NAME, Resource
        from opentelemetry.sdk.trace import TracerProvider
        from opentelemetry.sdk.trace.export import BatchSpanProcessor

        span_exporters = [exporter] if exporter is not None else _exporters_from_env(env)
        if not span_exporters:
            _requested_but_unavailable(
                f"no supported exporter in {TRACES_EXPORTER_ENV}={env.get(TRACES_EXPORTER_ENV)!r}"
            )
            return None
        provider = TracerProvider(resource=Resource.create({SERVICE_NAME: service_name}))
        for span_exporter in span_exporters:
            provider.add_span_processor(BatchSpanProcessor(span_exporter))
        if install_global:
            trace.set_tracer_provider(provider)
    except ImportError as exc:
        _requested_but_unavailable(
            f"install the 'otel' extra (ninja-mcp[otel]) to export traces ({exc})"
        )
        return None
    except Exception as exc:  # startup boundary: telemetry must never stop a server
        _requested_but_unavailable(f"{type(exc).__name__}: {exc}")
        return None
    if install_global:
        _state["configured"] = True
        logger.info("OpenTelemetry trace export enabled for %s", service_name)
    return provider


@contextmanager
def job_span(
    job_id: str,
    *,
    module: str | None,
    tool: str | None,
    tracer_provider: trace.TracerProvider | None = None,
) -> Iterator[Span]:
    """Wrap one durable job/task execution in a ``ninja.job`` span.

    The span becomes the current context, so the SDK's outbound propagation
    and :func:`with_trace_context` (CLI subprocesses) both parent under it.

    Args:
        job_id: Durable job/task id (``ninja.job.id``).
        module: Server module (``ninja.module``), e.g. ``coder``.
        tool: Tool that started the job (``ninja.tool``).
        tracer_provider: Provider to use; defaults to the global one.

    Yields:
        The active span (non-recording when telemetry is not configured).
    """
    attributes: dict[str, str] = {ATTR_JOB_ID: job_id}
    if module is not None:
        attributes[ATTR_MODULE] = module
    if tool is not None:
        attributes[ATTR_TOOL] = tool
    tracer = trace.get_tracer(TRACER_NAME, tracer_provider=tracer_provider)
    with tracer.start_as_current_span(JOB_SPAN_NAME, attributes=attributes) as span:
        yield span


def with_trace_context(env: Mapping[str, str] | None) -> dict[str, str] | None:
    """Return the child environment carrying the right W3C trace context.

    Follows the environment-variable carrier convention so a spawned CLI that
    understands it joins the current trace:

    * **Recording span** (telemetry configured and a span is active):
      ``TRACEPARENT``/``TRACESTATE`` are set from the current context; a stale
      ``TRACESTATE`` is dropped when the context has none.
    * **Otherwise** (telemetry off, no span): nothing is injected, and a
      ``TRACEPARENT``/``TRACESTATE`` inherited from the server's own
      environment is removed — unless that ``TRACEPARENT`` is exactly what the
      current context propagates, i.e. still valid for it. A child is never
      parented under a trace the server itself is not part of.

    Args:
        env: Complete child environment, or ``None`` to inherit ``os.environ``.

    Returns:
        The environment to spawn the child with (``None``: inherit unchanged).
    """
    base: Mapping[str, str] = os.environ if env is None else env
    carrier: dict[str, str] = {}
    propagate.inject(carrier)
    current = carrier.get(_TRACEPARENT_KEY)

    if current and trace.get_current_span().is_recording():
        child = dict(base)
        child[TRACEPARENT_ENV] = current
        tracestate = carrier.get(_TRACESTATE_KEY)
        if tracestate:
            child[TRACESTATE_ENV] = tracestate
        else:
            # Never hand a child a tracestate belonging to some other trace.
            child.pop(TRACESTATE_ENV, None)
        return child

    inherited = base.get(TRACEPARENT_ENV)
    stale = (inherited is not None and inherited != current) or (
        inherited is None and TRACESTATE_ENV in base
    )
    if not stale:
        return None if env is None else dict(base)
    child = dict(base)
    child.pop(TRACEPARENT_ENV, None)
    child.pop(TRACESTATE_ENV, None)
    return child


__all__ = [
    "ATTR_JOB_ID",
    "ATTR_MODULE",
    "ATTR_TOOL",
    "JOB_SPAN_NAME",
    "OTLP_ENDPOINT_ENV",
    "OTLP_TRACES_ENDPOINT_ENV",
    "TRACEPARENT_ENV",
    "TRACESTATE_ENV",
    "TRACES_EXPORTER_ENV",
    "configure_telemetry",
    "job_span",
    "telemetry_requested",
    "with_trace_context",
]
