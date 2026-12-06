"""Shared ASGI wiring for the ninja MCP servers' HTTP transport.

A single listening port serves Streamable HTTP only (protocol ``2026-07-28``):

- ``POST/GET/DELETE /mcp`` - the MCP endpoint;
- ``GET /healthz`` - liveness probe for containers and supervisors.

The legacy HTTP+SSE transport (``/sse`` + ``/messages``) is not served: it has
been deprecated since protocol 2025-03-26. Long-running work is surfaced through
the Tasks extension and progress notifications over the ``/mcp`` stream.

``build_asgi_app`` owns that wiring so the four servers do not copy the same
route block. It reuses ``Server.streamable_http_app`` (which supplies the
session-manager lifespan) and injects the health route through its supported
``custom_starlette_routes`` hook, so no Starlette internals are patched.
"""

from __future__ import annotations

from importlib.metadata import PackageNotFoundError, version
from typing import TYPE_CHECKING, Any, Final

from starlette.responses import JSONResponse
from starlette.routing import Route


if TYPE_CHECKING:
    from mcp.server.lowlevel.server import Server
    from starlette.applications import Starlette
    from starlette.requests import Request


#: Streamable HTTP endpoint path.
MCP_PATH: Final = "/mcp"

#: Health probe path.
HEALTH_PATH: Final = "/healthz"

#: Transport identifier reported by the health probe.
TRANSPORT_NAME: Final = "streamable-http"

#: Distribution that ships every ninja server.
PACKAGE_NAME: Final = "ninja-mcp"

#: Version reported when the distribution metadata is unavailable.
UNKNOWN_VERSION: Final = "0.0.0-dev"


def _package_version() -> str:
    """Return the installed ``ninja-mcp`` version, or a dev placeholder."""
    try:
        return version(PACKAGE_NAME)
    except PackageNotFoundError:
        return UNKNOWN_VERSION


def _health_route(server_name: str, streamable_path: str, health_path: str) -> Route:
    """Build the ``GET`` health route for one server."""
    payload = {
        "status": "ok",
        "server": server_name,
        "version": _package_version(),
        "transport": TRANSPORT_NAME,
        "endpoint": streamable_path,
    }

    async def healthz(_request: Request) -> JSONResponse:
        return JSONResponse(payload)

    return Route(health_path, endpoint=healthz, methods=["GET"])


def build_asgi_app(
    server: Server[Any],
    *,
    host: str,
    streamable_path: str = MCP_PATH,
    health_path: str = HEALTH_PATH,
) -> Starlette:
    """Build the ASGI app serving Streamable HTTP for one server.

    Args:
        server: Low-level MCP server to expose.
        host: Bind host, forwarded to the streamable-HTTP transport so its
            localhost DNS-rebinding guard matches the listener.
        streamable_path: Streamable HTTP endpoint path.
        health_path: Health probe path.

    Returns:
        Starlette app serving ``streamable_path`` and ``health_path``.
    """
    return server.streamable_http_app(
        host=host,
        streamable_http_path=streamable_path,
        custom_starlette_routes=[_health_route(server.name, streamable_path, health_path)],
    )
