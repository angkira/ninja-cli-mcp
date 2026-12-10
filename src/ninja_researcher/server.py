"""
MCP stdio server for ninja-researcher module.

This module implements the Model Context Protocol (MCP) server that
exposes tools for web search and research tasks.

Usage:
    python -m ninja_researcher.server
"""

from __future__ import annotations

import asyncio
import logging
import sys
from typing import Any

import anyio
from mcp.server import Server, ServerRequestContext
from mcp.server.stdio import stdio_server
from mcp.types import (
    CallToolRequestParams,
    CallToolResult,
    ListToolsResult,
    PaginatedRequestParams,
    Tool,
    ToolAnnotations,
)

from ninja_common.logging_utils import get_logger, setup_logging
from ninja_common.mcp_ext.apply import apply_extensions
from ninja_common.mcp_ext.task_push import InMemoryTaskEventBus
from ninja_common.mcp_ext.wiring import build_protocol_extensions
from ninja_common.mcp_meta import (
    ServerMeta,
    ToolMeta,
    apply_tool_meta,
    dict_result,
    model_result,
    server_icon,
    server_kwargs,
    tool_call_result,
)
from ninja_common.mcp_tasks import SqliteTaskStore, make_session_progress_callback, task_scope
from ninja_common.telemetry import configure_telemetry
from ninja_common.timeouts import timeout_seconds_schema
from ninja_researcher.models import (
    ArxivSearchRequest,
    ArxivSearchResult,
    DeepResearchBatchRequest,
    DeepResearchBatchResult,
    DeepResearchRequest,
    FactCheckRequest,
    FactCheckResult,
    GenerateReportRequest,
    PaperFetchRequest,
    PaperFetchResult,
    QuickResearchRequest,
    QuickResearchResult,
    ReportResult,
    ResearchResult,
    SummarizeSourcesRequest,
    SummaryResult,
)
from ninja_researcher.tools import get_executor


# Set up logging to stderr (stdout is for MCP protocol)
setup_logging(level=logging.INFO)
logger = get_logger(__name__)


# Tool definitions
TOOLS: list[Tool] = [
    Tool(
        name="researcher_quick_research",
        description=(
            "Single-question research with cited answer. Use deep_research for multi-query reports."
        ),
        input_schema={
            "type": "object",
            "properties": {
                "query": {
                    "type": "string",
                    "description": "Research question",
                },
                "search_provider": {
                    "type": "string",
                    "enum": ["duckduckgo", "serper", "perplexity"],
                    "description": "Provider to use (defaults to NINJA_SEARCH_PROVIDER, then auto)",
                },
                "max_results": {
                    "type": "integer",
                    "minimum": 1,
                    "maximum": 50,
                    "default": 10,
                    "description": "Maximum sources/citations to gather",
                },
                "enrich": {
                    "type": "boolean",
                    "default": True,
                    "description": "Fetch pages to replace provider snippets with real extracted text",
                },
                "include_domains": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "If set, keep only sources whose host matches one of these",
                },
                "exclude_domains": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Drop sources whose host matches any of these (subdomains too)",
                },
                "prefer_domains": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Order matching sources first, preserving relative order",
                },
                "timeout_seconds": timeout_seconds_schema(
                    180,
                    "Budget for the search, page enrichment and synthesis of this question.",
                ),
            },
            "required": ["query"],
        },
    ),
    Tool(
        name="researcher_deep_research",
        description="Multi-query research with written report. Use quick_research for single questions; batch for multiple topics.",
        input_schema={
            "type": "object",
            "properties": {
                "topic": {
                    "type": "string",
                    "description": "Research topic",
                },
                "queries": {
                    "type": "array",
                    "items": {"type": "string"},
                    "default": [],
                    "description": "Specific queries (auto-generated if empty)",
                },
                "search_provider": {
                    "type": "string",
                    "enum": ["duckduckgo", "serper", "perplexity"],
                    "description": "Provider to use (defaults to NINJA_SEARCH_PROVIDER, then auto)",
                },
                "max_sources": {
                    "type": "integer",
                    "minimum": 1,
                    "maximum": 100,
                    "default": 20,
                    "description": "Maximum sources to gather",
                },
                "parallel_agents": {
                    "type": "integer",
                    "minimum": 1,
                    "maximum": 8,
                    "default": 4,
                    "description": "Number of parallel search agents",
                },
                "enrich": {
                    "type": "boolean",
                    "default": True,
                    "description": "Fetch pages to replace provider snippets with real extracted text",
                },
                "include_domains": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "If set, keep only sources whose host matches one of these",
                },
                "exclude_domains": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Drop sources whose host matches any of these (subdomains too)",
                },
                "prefer_domains": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Order matching sources first, preserving relative order",
                },
                "synthesize": {
                    "type": "boolean",
                    "default": True,
                    "description": "Produce a written report when a synthesis engine is available",
                },
                "report_type": {
                    "type": "string",
                    "enum": ["comprehensive", "summary", "technical", "executive"],
                    "default": "comprehensive",
                    "description": "Report style when synthesize is enabled",
                },
                "timeout_seconds": timeout_seconds_schema(
                    300,
                    "Budget for multi-query search, enrichment and the written report; "
                    "partial findings are returned when it runs out.",
                ),
            },
            "required": ["topic"],
        },
    ),
    Tool(
        name="researcher_generate_report",
        description="Synthesize provided sources into a cited report (comprehensive, summary, technical, executive).",
        input_schema={
            "type": "object",
            "properties": {
                "topic": {
                    "type": "string",
                    "description": "Report topic",
                },
                "sources": {
                    "type": "array",
                    "items": {"type": "object"},
                    "description": (
                        "Source documents to synthesize. Each object should have "
                        "'url' and 'title' fields. The text body may be provided "
                        "under any of: 'snippet', 'content', or 'description'."
                    ),
                },
                "report_type": {
                    "type": "string",
                    "enum": ["comprehensive", "summary", "technical", "executive"],
                    "default": "comprehensive",
                    "description": "Type of report to generate",
                },
                "parallel_agents": {
                    "type": "integer",
                    "minimum": 1,
                    "maximum": 8,
                    "default": 4,
                    "description": "Number of parallel synthesis agents",
                },
                "use_llm": {
                    "type": "boolean",
                    "description": (
                        "Force LLM synthesis on/off. Omit to use an LLM when a "
                        "synthesis engine is configured, else the template."
                    ),
                },
                "timeout_seconds": timeout_seconds_schema(
                    180,
                    "Budget for one synthesis pass over the given sources; the "
                    "deterministic template is used when the LLM does not fit.",
                ),
            },
            "required": ["topic", "sources"],
        },
    ),
    Tool(
        name="researcher_fact_check",
        description=("Verify a claim via LLM verdict over sources (verified|disputed|uncertain)."),
        input_schema={
            "type": "object",
            "properties": {
                "claim": {
                    "type": "string",
                    "description": "Claim to verify",
                },
                "sources": {
                    "type": "array",
                    "items": {"type": "string"},
                    "default": [],
                    "description": "URLs to check against (auto-search if empty)",
                },
                "timeout_seconds": timeout_seconds_schema(
                    120,
                    "Budget for the optional search plus the LLM verdict.",
                ),
            },
            "required": ["claim"],
        },
    ),
    Tool(
        name="researcher_summarize_sources",
        description=("Summarize URLs into per-source plus combined summaries."),
        input_schema={
            "type": "object",
            "properties": {
                "urls": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "URLs to summarize",
                },
                "max_length": {
                    "type": "integer",
                    "minimum": 100,
                    "maximum": 5000,
                    "default": 500,
                    "description": "Maximum summary length in words",
                },
                "timeout_seconds": timeout_seconds_schema(
                    180,
                    "Budget for fetching and summarizing the URLs; leftovers are "
                    "reported as skipped.",
                ),
            },
            "required": ["urls"],
        },
    ),
    Tool(
        name="researcher_arxiv_search",
        description="Search arXiv papers; categories default [cs.RO, cs.LG] ANDed with the query.",
        input_schema={
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "Search query"},
                "categories": {
                    "type": "array",
                    "items": {"type": "string"},
                    "default": ["cs.RO", "cs.LG"],
                    "description": "arXiv categories ANDed with the query",
                },
                "max_results": {
                    "type": "integer",
                    "minimum": 1,
                    "maximum": 50,
                    "default": 10,
                    "description": "Maximum number of papers",
                },
                "sort_by": {
                    "type": "string",
                    "enum": ["relevance", "lastUpdatedDate", "submittedDate"],
                    "default": "relevance",
                    "description": "arXiv sort order",
                },
                "full_metadata": {
                    "type": "boolean",
                    "default": False,
                    "description": "Include optional fields such as comment and categories",
                },
            },
            "required": ["query"],
        },
    ),
    Tool(
        name="researcher_paper_fetch",
        description="Fetch an arXiv paper or web page; extract sections and numbers with context.",
        input_schema={
            "type": "object",
            "properties": {
                "source": {
                    "type": "string",
                    "description": "arXiv URL/id (abs, pdf, ar5iv) or a generic URL",
                },
                "sections": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Section headings to extract (case-insensitive)",
                },
                "extract_numbers": {
                    "type": "boolean",
                    "default": False,
                    "description": "Extract numeric tokens with sentence context",
                },
            },
            "required": ["source"],
        },
    ),
    Tool(
        name="researcher_deep_research_batch",
        description="Batch up to 5 deep-research topics serially.",
        input_schema={
            "type": "object",
            "properties": {
                "requests": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "topic": {"type": "string"},
                            "queries": {"type": "array", "items": {"type": "string"}},
                            "search_provider": {
                                "type": "string",
                                "enum": ["duckduckgo", "serper", "perplexity"],
                            },
                            "max_sources": {"type": "integer", "minimum": 1, "maximum": 100},
                            "parallel_agents": {"type": "integer", "minimum": 1, "maximum": 8},
                            "enrich": {"type": "boolean"},
                            "synthesize": {"type": "boolean"},
                            "report_type": {"type": "string"},
                            "timeout_seconds": {"type": "integer", "minimum": 1, "maximum": 3600},
                        },
                        "required": ["topic"],
                    },
                    "minItems": 1,
                    "maxItems": 5,
                    "description": "Deep research requests (1..5)",
                },
                "mode": {
                    "type": "string",
                    "enum": ["serial"],
                    "default": "serial",
                    "description": "Execution mode",
                },
                "inter_call_delay_s": {
                    "type": "number",
                    "minimum": 0,
                    "maximum": 120,
                    "default": 15,
                    "description": "Delay between calls in seconds",
                },
                "on_error": {
                    "type": "string",
                    "enum": ["continue", "abort", "retry_backoff"],
                    "default": "retry_backoff",
                    "description": "Behavior when a request returns a typed error",
                },
                "timeout_seconds": timeout_seconds_schema(
                    600,
                    "Budget for the whole serial batch; each sub-request is narrowed "
                    "to what is left.",
                ),
            },
            "required": ["requests"],
        },
    ),
]

_RO = ToolAnnotations(read_only_hint=True, idempotent_hint=True, open_world_hint=False)
_RO_WEB = ToolAnnotations(read_only_hint=True, idempotent_hint=True, open_world_hint=True)

# Tool metadata: titles, behavior hints, and result models for
# outputSchema + structuredContent.
_TOOL_META: dict[str, ToolMeta] = {
    "researcher_quick_research": ToolMeta(
        title="Quick research", annotations=_RO_WEB, result_model=QuickResearchResult
    ),
    "researcher_deep_research": ToolMeta(
        title="Deep research", annotations=_RO_WEB, result_model=ResearchResult
    ),
    "researcher_generate_report": ToolMeta(
        title="Generate report", annotations=_RO, result_model=ReportResult
    ),
    "researcher_fact_check": ToolMeta(
        title="Fact check", annotations=_RO_WEB, result_model=FactCheckResult
    ),
    "researcher_summarize_sources": ToolMeta(
        title="Summarize sources", annotations=_RO_WEB, result_model=SummaryResult
    ),
    "researcher_arxiv_search": ToolMeta(
        title="arXiv search", annotations=_RO_WEB, result_model=ArxivSearchResult
    ),
    "researcher_paper_fetch": ToolMeta(
        title="Fetch paper", annotations=_RO_WEB, result_model=PaperFetchResult
    ),
    "researcher_deep_research_batch": ToolMeta(
        title="Batch deep research",
        annotations=_RO_WEB,
        result_model=DeepResearchBatchResult,
    ),
}

TOOLS = apply_tool_meta(TOOLS, _TOOL_META, server_icon("researcher"))

#: Tools a 2026-07-28 client that declared ``io.modelcontextprotocol/tasks``
#: receives a task handle for instead of a blocking result. Every other client
#: keeps the synchronous behaviour described by the tool schema.
TASK_TOOLS: frozenset[str] = frozenset(
    {
        "researcher_deep_research",
        "researcher_deep_research_batch",
        "researcher_paper_fetch",
    }
)


def create_server() -> Server:
    """Create and configure the MCP server."""
    # Durable task store for the Tasks extension; one instance per server.
    # Task changes are published on this bus; `subscriptions/listen` streams
    # subscribe to it to push `notifications/tasks` (polling stays authoritative).
    task_events = InMemoryTaskEventBus()
    store = SqliteTaskStore(events=task_events)
    # Skills advertise ``skills/*`` and serve skill files through Resources;
    # Tasks turns the long-running tools into durable task handles for clients
    # that declared it. Both are 2026-07-28 only.
    extensions = build_protocol_extensions("researcher", store, TASK_TOOLS, task_events=task_events)

    async def list_tools(
        _ctx: ServerRequestContext[Any, Any],
        _params: PaginatedRequestParams | None,
    ) -> ListToolsResult:
        """Return the list of available tools."""
        return ListToolsResult(tools=TOOLS)

    async def call_tool(
        ctx: ServerRequestContext[Any, Any],
        params: CallToolRequestParams,
    ) -> CallToolResult:
        """Handle tool invocations synchronously."""
        name = params.name
        arguments: dict[str, Any] = dict(params.arguments or {})

        async def _invoke() -> tuple[list, dict[str, Any], bool]:
            client_id = "default"
            logger.info(f"[{client_id}] Tool called: {name}")

            executor = get_executor()

            try:
                if name == "researcher_quick_research":
                    request = QuickResearchRequest(**arguments)
                    result = await executor.quick_research(request, client_id=client_id)

                elif name == "researcher_deep_research":
                    request = DeepResearchRequest(**arguments)
                    result = await executor.deep_research(request, client_id=client_id)

                elif name == "researcher_generate_report":
                    request = GenerateReportRequest(**arguments)
                    result = await executor.generate_report(request, client_id=client_id)

                elif name == "researcher_fact_check":
                    request = FactCheckRequest(**arguments)
                    result = await executor.fact_check(request, client_id=client_id)

                elif name == "researcher_summarize_sources":
                    request = SummarizeSourcesRequest(**arguments)
                    result = await executor.summarize_sources(request, client_id=client_id)

                elif name == "researcher_arxiv_search":
                    request = ArxivSearchRequest(**arguments)
                    result = await executor.arxiv_search(request, client_id=client_id)

                elif name == "researcher_paper_fetch":
                    request = PaperFetchRequest(**arguments)
                    result = await executor.paper_fetch(request, client_id=client_id)

                elif name == "researcher_deep_research_batch":
                    request = DeepResearchBatchRequest(**arguments)
                    result = await executor.deep_research_batch(request, client_id=client_id)

                else:
                    texts, structured = dict_result({"error": f"Unknown tool: {name}"})
                    return texts, structured, True

                # Serialize result to JSON
                result_json = result.model_dump()
                logger.info(
                    f"[{client_id}] Tool {name} completed with status: {result_json.get('status', 'unknown')}"
                )

                texts, structured = model_result(result)
                return texts, structured, False

            except Exception as e:
                # Framework-level failure (request-model validation or an
                # unhandled handler exception): keep the envelope, mark the call
                # as an error so clients branching on is_error see the failure.
                logger.error(f"[{client_id}] Tool {name} failed: {e}", exc_info=True)
                texts, structured = dict_result(
                    {
                        "status": "error",
                        "error": str(e),
                        "error_type": type(e).__name__,
                    }
                )
                return texts, structured, True

        # Sync path heartbeat: forward progress as notifications/progress
        # when the client passed a progressToken (keeps long runs alive).
        progress_token = (ctx.meta or {}).get("progress_token")
        if progress_token is not None:
            callback = make_session_progress_callback(ctx.session, progress_token)
            async with task_scope(f"sync-{name}", progress=callback):
                texts, structured, is_error = await _invoke()
        else:
            texts, structured, is_error = await _invoke()

        return tool_call_result((texts, structured), is_error=is_error)

    # The lowlevel server runs no extension interceptors, so the Tasks
    # ``tools/call`` interceptor is composed here. ``call_tool`` itself is left
    # untouched: it is the straight-through path for every non-declaring client.
    async def call_tool_with_tasks(
        ctx: ServerRequestContext[Any, Any],
        params: CallToolRequestParams,
    ) -> CallToolResult | dict[str, Any] | None:
        """Run ``call_tool`` behind the Tasks extension's interceptor."""

        async def call_next(_ctx: ServerRequestContext[Any, Any]) -> CallToolResult:
            return await call_tool(ctx, params)

        return await extensions.tasks_ext.intercept_tool_call(params, ctx, call_next)

    server = Server(
        "ninja-researcher",
        version="0.3.0",
        **server_kwargs(
            ServerMeta(
                instructions="""Ninja Researcher: cited web research.
quick_research: single question + cited answer. deep_research: multi-query + report. generate_report: synthesize given sources. fact_check: LLM verdict. arxiv_search/paper_fetch: papers. batch: up to 5 topics serially.""",
                kind="researcher",
            )
        ),
        on_list_tools=list_tools,
        on_call_tool=call_tool_with_tasks,
        on_list_resources=extensions.on_list_resources,
        on_read_resource=extensions.on_read_resource,
        on_subscriptions_listen=extensions.on_subscriptions_listen,
    )
    apply_extensions(server, [extensions.skills_ext, extensions.tasks_ext])
    return server


def _is_client_disconnect(exc: BaseException) -> bool:
    """Return True if *exc* (or all leaves of an ExceptionGroup) are stream-closed errors."""
    _disconnect_types = (anyio.ClosedResourceError, anyio.BrokenResourceError)
    if isinstance(exc, BaseExceptionGroup):
        return all(_is_client_disconnect(e) for e in exc.exceptions)
    return isinstance(exc, _disconnect_types)


async def main_stdio() -> None:
    """Run the MCP server over stdio."""
    logger.info("Starting ninja-researcher server (stdio mode)")

    server = create_server()

    try:
        async with stdio_server() as (read_stream, write_stream):
            logger.info("Server ready, waiting for requests")
            await server.run(
                read_stream,
                write_stream,
                server.create_initialization_options(),
            )
    except BaseException as exc:
        if _is_client_disconnect(exc):
            logger.warning("Client disconnected during server run (stream closed)")
        else:
            raise


async def main_http(host: str, port: int) -> None:
    """Run the MCP server over HTTP (Streamable HTTP at /mcp, health at /healthz)."""
    import uvicorn

    from ninja_common.mcp_http import build_asgi_app

    logger.info(f"Starting ninja-researcher server (Streamable HTTP mode) on {host}:{port}")

    server = create_server()
    app = build_asgi_app(server, host=host)

    config = uvicorn.Config(app, host=host, port=port, log_level="info")
    server_instance = uvicorn.Server(config)
    await server_instance.serve()


def run() -> None:
    """Entry point for running the server."""
    import argparse

    parser = argparse.ArgumentParser(description="Ninja Researcher MCP Server")
    parser.add_argument(
        "--http",
        action="store_true",
        help="Run server in Streamable HTTP mode (default: stdio)",
    )
    parser.add_argument(
        "--port",
        type=int,
        default=8101,
        help="Port for HTTP server (default: 8101)",
    )
    parser.add_argument(
        "--host",
        type=str,
        default="127.0.0.1",
        help="Host to bind to (default: 127.0.0.1)",
    )

    args = parser.parse_args()

    # Load config from ~/.ninja-mcp.env into environment variables
    try:
        from ninja_common.config_manager import ConfigManager

        ConfigManager().export_env()
    except Exception:
        pass  # Config file may not exist, continue with env vars

    # Trace export is opt-in (OTEL_* env + the `otel` extra); a no-op otherwise.
    configure_telemetry("ninja-researcher")

    try:
        if args.http:
            asyncio.run(main_http(args.host, args.port))
        else:
            asyncio.run(main_stdio())
    except KeyboardInterrupt:
        logger.info("Server stopped by user")
    except Exception as e:
        logger.error(f"Server error: {e}", exc_info=True)
        sys.exit(1)


if __name__ == "__main__":
    run()
