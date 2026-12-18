"""Request-scoped middleware: trace id and access logging.

F15.AC2 requires that every response and every log line carry the same ULID
``trace_id``, so that a report -- "this visit looks wrong" or "I got an error" --
is diagnosable from one identifier without reproducing anything.

ULID rather than UUID4 for two reasons: it sorts by creation time, so logs read
in order, and it gives better index locality when the same value is stored on a
``visits`` row (docs/DATA_MODEL.md §5.1).
"""

from __future__ import annotations

import time
from collections.abc import Awaitable, Callable
from typing import Final

import structlog
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request
from starlette.responses import PlainTextResponse, Response
from starlette.types import ASGIApp, Receive, Scope, Send
from ulid import ULID

log = structlog.get_logger(__name__)

# The public capture surface (SPEC §1.1, ADR-0034): all the link host may reach.
LINK_HOST_PATHS: Final = frozenset({"/r", "/r/", "/privacy"})
LINK_HOST_PREFIXES: Final = ("/r/",)


def link_host_allows(path: str) -> bool:
    return path in LINK_HOST_PATHS or path.startswith(LINK_HOST_PREFIXES)


class HostGateMiddleware:
    """The link host serves the capture surface and nothing else (ADR-0033).

    Caddy already routes only ``/r*`` and ``/privacy`` for that host, having rewritten a clean
    ``/{slug}`` to ``/r/{slug}`` before it gets here (ADR-0042); this is the same rule
    in the application, so a routing mistake at the edge cannot expose the admin API on
    the host every visitor sees. A plain ASGI middleware, not ``BaseHTTPMiddleware``: it
    sits in front of every capture, and costs one dictionary lookup.
    """

    def __init__(self, app: ASGIApp, *, link_host: str | None) -> None:
        self.app = app
        self.link_host = link_host.lower() if link_host else None

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if self.link_host is None or scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        host = b""
        for name, value in scope.get("headers", ()):
            if name == b"host":
                host = value
                break
        hostname = host.decode("latin-1").split(":", 1)[0].lower().rstrip(".")
        if hostname == self.link_host and not link_host_allows(scope.get("path", "")):
            log.info("link_host_refused", method=scope.get("method"))
            response = PlainTextResponse(
                "Not found",
                status_code=404,
                headers={"Cache-Control": "no-store", "X-Robots-Tag": "noindex, nofollow"},
            )
            await response(scope, receive, send)
            return
        await self.app(scope, receive, send)


TRACE_HEADER = "X-Trace-Id"

# Paths excluded from access logging. Container healthchecks run every 10
# seconds and would otherwise be most of the log volume.
_QUIET_PATHS = frozenset({"/healthz", "/readyz"})


class TraceIdMiddleware(BaseHTTPMiddleware):
    """Assign a trace id, bind it to the logging context, return it on the response."""

    async def dispatch(
        self, request: Request, call_next: Callable[[Request], Awaitable[Response]]
    ) -> Response:
        trace_id = str(ULID())
        request.state.trace_id = trace_id

        # contextvars, not a parameter: every log call in this request --
        # including from code with no reference to the request -- picks it up.
        structlog.contextvars.clear_contextvars()
        structlog.contextvars.bind_contextvars(trace_id=trace_id)

        # The context var is bound before call_next, so it is already in place if
        # the request raises -- which is what makes the error handler's log line
        # and the client's error body carry the same id.
        response = await call_next(request)
        response.headers[TRACE_HEADER] = trace_id
        return response


class AccessLogMiddleware(BaseHTTPMiddleware):
    """Emit one structured line per request.

    Deliberately records the path template rather than the raw path where one is
    available, so a capture URL with a slug does not turn the log into a list of
    live tracking links.
    """

    async def dispatch(
        self, request: Request, call_next: Callable[[Request], Awaitable[Response]]
    ) -> Response:
        started = time.perf_counter()
        response = await call_next(request)
        duration_ms = round((time.perf_counter() - started) * 1000, 2)

        if request.url.path in _QUIET_PATHS:
            return response

        route = request.scope.get("route")
        path = getattr(route, "path", request.url.path)

        log.info(
            "http_request",
            method=request.method,
            path=path,
            status=response.status_code,
            duration_ms=duration_ms,
        )
        return response
