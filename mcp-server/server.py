"""Phase 1 data plane: a read-only analytics MCP server over Streamable HTTP.

Architecture
------------
    FastAPI app
      GET  /            -> service metadata
      GET  /health      -> liveness probe (MCP ready + DuckDB reachable)
      *    /mcp         -> MCP Streamable HTTP transport (official mcp SDK)

Every tool follows the same pipeline, and no step can be skipped:

    tools/call  ->  rate limit  ->  Pydantic validation (extra="forbid")
                ->  read-only DuckDB query (bound parameters)
                ->  OpenTelemetry span
                ->  TextContent(JSON string) | JSON-RPC error (-32xxx)

Run:
    uvicorn server:app --host 127.0.0.1 --port 8000
"""

from __future__ import annotations

import asyncio
import contextlib
import functools
import inspect
import json
import logging
import os
import time
import uuid
from collections import deque
from collections.abc import AsyncIterator, Awaitable, Callable, Iterable, Sequence
from dataclasses import dataclass
from enum import IntEnum
from pathlib import Path
from typing import Any, Final, Generic, ParamSpec, TypeVar

import uvicorn
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from mcp.server.lowlevel import Server
from mcp.server.streamable_http_manager import StreamableHTTPSessionManager
from mcp.server.transport_security import TransportSecuritySettings
from mcp.shared.exceptions import McpError
from mcp.types import (
    CallToolRequest,
    CallToolResult,
    ErrorData,
    ServerResult,
    TextContent,
    Tool,
    ToolAnnotations,
)
from opentelemetry import trace
from opentelemetry.sdk.resources import SERVICE_NAME, SERVICE_VERSION, Resource
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import BatchSpanProcessor, ConsoleSpanExporter
from opentelemetry.trace import Status, StatusCode
from pydantic import ValidationError
from starlette.routing import Route
from starlette.types import Receive, Scope, Send

from database import (
    SQL_INVENTORY_STATUS,
    SQL_ORDER_DETAILS,
    SQL_ORDER_EXISTS,
    SQL_REVENUE_BY_REGION,
    SQL_USER_EXISTS,
    SQL_USER_ORDERS,
    DatabaseError,
    DuckDBClient,
    QueryResult,
    QueryTimeout,
    ResourceNotFound,
)
from schemas import (
    TOOL_NAMES,
    GetInventoryStatusArgs,
    GetOrderDetailsArgs,
    GetRevenueByRegionArgs,
    GetUserOrdersArgs,
    StrictToolArgs,
    ToolName,
)

logger = logging.getLogger("mcp.analytics")

BASE_DIR: Final[Path] = Path(__file__).resolve().parent
SERVER_NAME: Final[str] = "agentic-reliability-analytics"
SERVER_VERSION: Final[str] = "0.1.0"
TRACER_NAME: Final[str] = "mcp.analytics"


# ---------------------------------------------------------------------------
# JSON-RPC / MCP error codes
# ---------------------------------------------------------------------------
class ErrorCode(IntEnum):
    """Error codes emitted over the wire.

    -32601/-32602/-32603 are standard JSON-RPC 2.0 codes. -32000..-32099 is the
    range JSON-RPC reserves for server-defined errors; the MCP spec leaves it to
    implementations, so we document one stable code per failure class.
    """

    TOOL_NOT_FOUND = -32601
    INVALID_ARGUMENTS = -32602
    INTERNAL_ERROR = -32603
    QUERY_TIMEOUT = -32000
    RESOURCE_NOT_FOUND = -32001
    RATE_LIMITED = -32002
    DATABASE_ERROR = -32010


def rpc_error(
    code: ErrorCode,
    message: str,
    *,
    data: dict[str, Any] | None = None,
) -> McpError:
    """Build the exception the SDK serialises into a JSON-RPC error response."""
    return McpError(ErrorData(code=int(code), message=message, data=data))


# ---------------------------------------------------------------------------
# Settings
# ---------------------------------------------------------------------------
def _env_bool(name: str, default: bool) -> bool:
    raw = os.getenv(name)
    if raw is None:
        return default
    normalised = raw.strip().lower()
    if normalised in {"1", "true", "yes", "on"}:
        return True
    if normalised in {"0", "false", "no", "off"}:
        return False
    raise ValueError(f"{name} must be a boolean (got {raw!r})")


def _env_int(name: str, default: int, *, minimum: int = 0) -> int:
    raw = os.getenv(name)
    if raw is None or raw.strip() == "":
        return default
    value = int(raw)
    if value < minimum:
        raise ValueError(f"{name} must be >= {minimum} (got {value})")
    return value


def _env_float(name: str, default: float, *, minimum: float = 0.0) -> float:
    raw = os.getenv(name)
    if raw is None or raw.strip() == "":
        return default
    value = float(raw)
    if value <= minimum:
        raise ValueError(f"{name} must be > {minimum} (got {value})")
    return value


def _transport_host_patterns(hosts: Sequence[str]) -> list[str]:
    """Expand bare hostnames into the patterns the MCP transport security layer matches.

    The SDK compares the raw ``Host`` header (which usually carries a port) against
    ``allowed_hosts`` and supports a trailing ``:*`` wildcard, so each configured
    host is registered in both forms (plus bracketed forms for IPv6 literals).
    """
    patterns: list[str] = []
    for host in hosts:
        patterns.extend((host, f"{host}:*"))
        if ":" in host:
            patterns.extend((f"[{host}]", f"[{host}]:*"))
    return list(dict.fromkeys(patterns))


@dataclass(frozen=True, slots=True)
class Settings:
    """Runtime configuration, read from the environment at startup."""

    host: str
    port: int
    db_path: Path
    rate_limit_per_minute: int
    rate_limit_enabled: bool
    query_timeout_seconds: float
    otel_enabled: bool
    log_level: str
    allowed_hosts: tuple[str, ...]

    @property
    def transport_host_patterns(self) -> list[str]:
        return _transport_host_patterns(self.allowed_hosts)

    @classmethod
    def from_env(cls) -> Settings:
        hosts_raw = os.getenv("MCP_ALLOWED_HOSTS", "127.0.0.1,localhost,::1")
        allowed_hosts = tuple(host.strip() for host in hosts_raw.split(",") if host.strip())
        settings = cls(
            host=os.getenv("MCP_HOST", "127.0.0.1"),
            port=_env_int("MCP_PORT", 8000, minimum=1),
            db_path=Path(os.getenv("MCP_DB_PATH", str(BASE_DIR / "analytics.duckdb"))).expanduser().resolve(),
            rate_limit_per_minute=_env_int("MCP_RATE_LIMIT_PER_MINUTE", 120, minimum=1),
            rate_limit_enabled=_env_bool("MCP_RATE_LIMIT_ENABLED", True),
            query_timeout_seconds=_env_float("MCP_QUERY_TIMEOUT_SECONDS", 5.0, minimum=0.0),
            otel_enabled=_env_bool("MCP_OTEL_ENABLED", False),
            log_level=os.getenv("MCP_LOG_LEVEL", "INFO").upper(),
            allowed_hosts=allowed_hosts or ("127.0.0.1", "localhost", "::1"),
        )
        return settings


# ---------------------------------------------------------------------------
# Observability
# ---------------------------------------------------------------------------
def configure_logging(level: str) -> None:
    logging.basicConfig(
        level=getattr(logging, level, logging.INFO),
        format="%(asctime)s %(levelname)-8s %(name)s :: %(message)s",
        datefmt="%Y-%m-%dT%H:%M:%S",
        force=True,
    )


def configure_tracing() -> TracerProvider | None:
    """Install a console-exporting TracerProvider (Phase 1: no collector needed)."""
    provider = TracerProvider(
        resource=Resource.create(
            {
                SERVICE_NAME: SERVER_NAME,
                SERVICE_VERSION: SERVER_VERSION,
                "service.phase": "phase1-data-plane",
            }
        )
    )
    provider.add_span_processor(BatchSpanProcessor(ConsoleSpanExporter()))
    try:
        trace.set_tracer_provider(provider)
    except Exception:  # noqa: BLE001 - a provider may already be installed
        logger.warning("A global TracerProvider is already set; keeping the existing one", exc_info=True)
        return None
    logger.info("OpenTelemetry tracing enabled (ConsoleSpanExporter)")
    return provider


P = ParamSpec("P")
R = TypeVar("R")


def _first_tool_args(args: Sequence[Any], kwargs: dict[str, Any]) -> StrictToolArgs | None:
    for candidate in (*args, *kwargs.values()):
        if isinstance(candidate, StrictToolArgs):
            return candidate
    return None


def instrument(tool_name: str) -> Callable[[Callable[P, Awaitable[R]]], Callable[P, Awaitable[R]]]:
    """Wrap a tool handler in an OpenTelemetry span that records latency and outcome.

    The span carries the tool name, the (bounded, non-secret) arguments, the row
    count and the wall-clock duration, and is marked ERROR on any failure path so
    latency/error alerts work in Phase 3.
    """

    def decorator(func: Callable[P, Awaitable[R]]) -> Callable[P, Awaitable[R]]:
        if not inspect.iscoroutinefunction(func):
            raise TypeError(f"@instrument requires an async handler, got {func.__qualname__}")

        @functools.wraps(func)
        async def wrapper(*args: P.args, **kwargs: P.kwargs) -> R:
            tracer = trace.get_tracer(TRACER_NAME)
            started = time.perf_counter()
            # record_exception=False: failures are recorded once, explicitly, below.
            with tracer.start_as_current_span(f"mcp.tool.{tool_name}", record_exception=False) as span:
                span.set_attribute("mcp.tool.name", tool_name)
                span.set_attribute("mcp.transport", "streamable_http")

                tool_args = _first_tool_args(args, kwargs)
                if tool_args is not None:
                    span.set_attribute(
                        "mcp.tool.arguments",
                        json.dumps(tool_args.model_dump(mode="json"), separators=(",", ":"))[:1024],
                    )

                try:
                    result = await func(*args, **kwargs)
                except McpError as exc:
                    span.set_attribute("mcp.error.code", int(exc.error.code))
                    span.set_status(Status(StatusCode.ERROR, f"JSON-RPC {int(exc.error.code)}"))
                    raise
                except BaseException as exc:  # noqa: BLE001 - record every non-protocol failure
                    span.record_exception(exc)
                    span.set_status(Status(StatusCode.ERROR, type(exc).__name__))
                    raise

                span.set_attribute("mcp.tool.duration_ms", round((time.perf_counter() - started) * 1_000.0, 3))
                if isinstance(result, QueryResult):
                    span.set_attribute("db.row_count", result.row_count)
                    span.set_attribute("db.elapsed_ms", round(result.elapsed_ms, 3))
                    span.set_attribute("db.truncated", result.truncated)
                span.set_status(Status(StatusCode.OK))
                return result

        return wrapper

    return decorator


# ---------------------------------------------------------------------------
# Rate limiting
# ---------------------------------------------------------------------------
class SlidingWindowRateLimiter:
    """Per-tool sliding-window limiter.

    In-process and intentionally simple: Phase 1 runs a single worker. When the
    data plane is scaled horizontally this moves to Redis (or an API gateway)
    without changing the tool contract, which already returns -32002 + retry hint.
    """

    def __init__(self, limit: int, window_seconds: float = 60.0) -> None:
        if limit < 1:
            raise ValueError("limit must be >= 1")
        self._limit = limit
        self._window = window_seconds
        self._hits: deque[float] = deque()
        self._lock = asyncio.Lock()

    @property
    def limit(self) -> int:
        return self._limit

    async def try_acquire(self) -> float | None:
        """Return ``None`` when allowed, else the seconds until a slot frees up."""
        now = time.monotonic()
        async with self._lock:
            while self._hits and (now - self._hits[0]) >= self._window:
                self._hits.popleft()
            if len(self._hits) >= self._limit:
                return round(self._window - (now - self._hits[0]), 3)
            self._hits.append(now)
            return None


# ---------------------------------------------------------------------------
# Tool catalogue
# ---------------------------------------------------------------------------
TOOL_DESCRIPTIONS: Final[dict[ToolName, str]] = {
    "get_user_orders": (
        "List a single user's orders, newest first. Returns order_id, amount, status, "
        "user_name and region. Use this when the agent knows which user it is "
        "investigating. Raises RESOURCE_NOT_FOUND (-32001) if the user does not exist."
    ),
    "get_revenue_by_region": (
        "Aggregate revenue per region: user_count, order_count, total_revenue and "
        "avg_order_value. Cancelled orders are excluded unless include_cancelled is "
        "true. Pass region to narrow the report to one region."
    ),
    "get_inventory_status": (
        "Inspect stock levels. Returns item_id, stock_level and a derived stock_status "
        "(out_of_stock, low, in_stock). Use max_stock_level to find items that need "
        "restocking (e.g. 25)."
    ),
    "get_order_details": (
        "Fetch one order with its customer context: amount, status, user_id, user_name, "
        "region and the customer's lifetime order count. Raises RESOURCE_NOT_FOUND "
        "(-32001) if the order does not exist."
    ),
}

TOOL_TITLES: Final[dict[ToolName, str]] = {
    "get_user_orders": "Get user orders",
    "get_revenue_by_region": "Get revenue by region",
    "get_inventory_status": "Get inventory status",
    "get_order_details": "Get order details",
}

ArgsT = TypeVar("ArgsT", bound=StrictToolArgs)


@dataclass(frozen=True, slots=True)
class ToolSpec(Generic[ArgsT]):
    """A tool = strict argument model + async handler. Validated at wiring time."""

    name: ToolName
    title: str
    description: str
    args_model: type[ArgsT]
    handler: Callable[[ArgsT], Awaitable[QueryResult]]


class AnalyticsTools:
    """The four read-only tool implementations.

    Each handler receives an already-validated, frozen argument model and returns a
    :class:`QueryResult`. Failure mapping happens once, in ``ToolRegistry.dispatch``.
    """

    def __init__(self, client: DuckDBClient) -> None:
        self._client = client

    @instrument("get_user_orders")
    async def get_user_orders(self, args: GetUserOrdersArgs) -> QueryResult:
        if not await self._client.exists(SQL_USER_EXISTS, (args.user_id,)):
            raise ResourceNotFound(f"User {args.user_id} does not exist.")
        return await self._client.execute(
            SQL_USER_ORDERS,
            (args.user_id, args.status, args.status, args.limit),
        )

    @instrument("get_revenue_by_region")
    async def get_revenue_by_region(self, args: GetRevenueByRegionArgs) -> QueryResult:
        return await self._client.execute(
            SQL_REVENUE_BY_REGION,
            (args.include_cancelled, args.region, args.region, args.limit),
        )

    @instrument("get_inventory_status")
    async def get_inventory_status(self, args: GetInventoryStatusArgs) -> QueryResult:
        return await self._client.execute(
            SQL_INVENTORY_STATUS,
            (args.item_id, args.item_id, args.max_stock_level, args.max_stock_level, args.limit),
        )

    @instrument("get_order_details")
    async def get_order_details(self, args: GetOrderDetailsArgs) -> QueryResult:
        if not await self._client.exists(SQL_ORDER_EXISTS, (args.order_id,)):
            raise ResourceNotFound(f"Order {args.order_id} does not exist.")
        return await self._client.execute(SQL_ORDER_DETAILS, (args.order_id,))

    def tool_specs(self) -> tuple[ToolSpec[Any], ...]:
        return (
            ToolSpec(
                name="get_user_orders",
                title=TOOL_TITLES["get_user_orders"],
                description=TOOL_DESCRIPTIONS["get_user_orders"],
                args_model=GetUserOrdersArgs,
                handler=self.get_user_orders,
            ),
            ToolSpec(
                name="get_revenue_by_region",
                title=TOOL_TITLES["get_revenue_by_region"],
                description=TOOL_DESCRIPTIONS["get_revenue_by_region"],
                args_model=GetRevenueByRegionArgs,
                handler=self.get_revenue_by_region,
            ),
            ToolSpec(
                name="get_inventory_status",
                title=TOOL_TITLES["get_inventory_status"],
                description=TOOL_DESCRIPTIONS["get_inventory_status"],
                args_model=GetInventoryStatusArgs,
                handler=self.get_inventory_status,
            ),
            ToolSpec(
                name="get_order_details",
                title=TOOL_TITLES["get_order_details"],
                description=TOOL_DESCRIPTIONS["get_order_details"],
                args_model=GetOrderDetailsArgs,
                handler=self.get_order_details,
            ),
        )


def _violations(exc: ValidationError) -> list[dict[str, str]]:
    """Flatten a Pydantic error into JSON-safe, LLM-readable violations."""
    return [
        {
            "field": ".".join(str(part) for part in error["loc"]) or "<model>",
            "type": str(error["type"]),
            "msg": str(error["msg"]),
        }
        for error in exc.errors(include_url=False)
    ]


class ToolRegistry:
    """Validated catalogue + the single place where tools are dispatched.

    Responsibilities: unknown-tool detection, rate limiting, Pydantic validation,
    exception -> JSON-RPC error mapping, and result serialisation.
    """

    def __init__(
        self,
        specs: Iterable[ToolSpec[Any]],
        *,
        rate_limit_per_minute: int,
        rate_limit_enabled: bool,
    ) -> None:
        self._specs: dict[str, ToolSpec[Any]] = {}
        for spec in specs:
            if spec.name in self._specs:
                raise ValueError(f"Duplicate tool name: {spec.name}")
            self._specs[spec.name] = spec

        missing = set(TOOL_NAMES) - set(self._specs)
        if missing:
            raise ValueError(f"Tool catalogue is incomplete; missing: {sorted(missing)}")

        self._rate_limit_enabled = rate_limit_enabled
        self._limiters: dict[str, SlidingWindowRateLimiter] = {
            name: SlidingWindowRateLimiter(rate_limit_per_minute) for name in self._specs
        }

    @property
    def tool_names(self) -> tuple[str, ...]:
        return tuple(self._specs)

    def definitions(self) -> list[Tool]:
        """The ``tools/list`` payload, generated from the Pydantic models."""
        return [
            Tool(
                name=spec.name,
                title=spec.title,
                description=spec.description,
                inputSchema=spec.args_model.model_json_schema(),
                annotations=ToolAnnotations(
                    readOnlyHint=True,
                    destructiveHint=False,
                    idempotentHint=True,
                    openWorldHint=False,
                ),
            )
            for spec in self._specs.values()
        ]

    async def dispatch(self, tool_name: str, arguments: dict[str, Any] | None) -> CallToolResult:
        request_id = uuid.uuid4().hex[:12]
        spec = self._specs.get(tool_name)
        if spec is None:
            raise rpc_error(
                ErrorCode.TOOL_NOT_FOUND,
                f"Unknown tool '{tool_name}'.",
                data={"available_tools": sorted(self._specs), "request_id": request_id},
            )

        if self._rate_limit_enabled:
            retry_after = await self._limiters[tool_name].try_acquire()
            if retry_after is not None:
                logger.warning("Rate limit hit for %s (request_id=%s)", tool_name, request_id)
                raise rpc_error(
                    ErrorCode.RATE_LIMITED,
                    f"Rate limit exceeded for tool '{tool_name}'. Retry in {retry_after}s.",
                    data={
                        "tool": tool_name,
                        "limit_per_minute": self._limiters[tool_name].limit,
                        "retry_after_seconds": retry_after,
                        "request_id": request_id,
                    },
                )

        # Layer 1: Pydantic contract (extra="forbid", strict types, bounds).
        try:
            validated = spec.args_model.model_validate(arguments or {})
        except ValidationError as exc:
            logger.info("Rejected invalid arguments for %s (request_id=%s): %s", tool_name, request_id, _violations(exc))
            raise rpc_error(
                ErrorCode.INVALID_ARGUMENTS,
                f"Invalid arguments for tool '{tool_name}'.",
                data={"tool": tool_name, "violations": _violations(exc), "request_id": request_id},
            ) from exc

        # Layer 2: execution, with every failure rendered as a stable JSON-RPC code.
        try:
            result = await spec.handler(validated)
        except McpError:
            raise
        except ResourceNotFound as exc:
            raise rpc_error(
                ErrorCode.RESOURCE_NOT_FOUND,
                str(exc),
                data={"tool": tool_name, "request_id": request_id},
            ) from exc
        except QueryTimeout as exc:
            logger.warning("Query timeout in %s (request_id=%s)", tool_name, request_id)
            raise rpc_error(
                ErrorCode.QUERY_TIMEOUT,
                str(exc),
                data={"tool": tool_name, "request_id": request_id},
            ) from exc
        except DatabaseError as exc:
            logger.error("Database error in %s (request_id=%s): %s", tool_name, request_id, exc, exc_info=True)
            raise rpc_error(
                ErrorCode.DATABASE_ERROR,
                "The analytics database rejected the query.",
                data={"tool": tool_name, "request_id": request_id},
            ) from exc
        except Exception as exc:  # noqa: BLE001 - last line of defence
            logger.exception("Unhandled error in %s (request_id=%s)", tool_name, request_id)
            raise rpc_error(
                ErrorCode.INTERNAL_ERROR,
                "Internal server error while executing the tool.",
                data={"tool": tool_name, "error_type": type(exc).__name__, "request_id": request_id},
            ) from exc

        payload = {
            "tool": tool_name,
            "row_count": result.row_count,
            "truncated": result.truncated,
            "elapsed_ms": round(result.elapsed_ms, 3),
            "rows": result.rows,
        }
        # The contract with the orchestrator: a single JSON string.
        text = json.dumps(payload, ensure_ascii=False, allow_nan=False, separators=(",", ":"))
        logger.info(
            "tool=%s rows=%d elapsed_ms=%.2f request_id=%s",
            tool_name,
            result.row_count,
            result.elapsed_ms,
            request_id,
        )
        return CallToolResult(content=[TextContent(type="text", text=text)])


# ---------------------------------------------------------------------------
# MCP server (low-level SDK server: explicit capabilities + full control of errors)
# ---------------------------------------------------------------------------
MCP_INSTRUCTIONS: Final[str] = (
    "Read-only analytics data plane for the Agentic Reliability System. "
    "All four tools are read-only and idempotent, so they are safe to retry. "
    "Every tool returns a JSON object with `row_count`, `elapsed_ms`, `truncated` "
    "and `rows`. Errors are JSON-RPC errors: -32602 invalid arguments, -32001 "
    "resource not found, -32002 rate limited (respect retry_after_seconds), "
    "-32000 query timeout, -32010 database error, -32603 internal error."
)


def build_mcp_server(registry: ToolRegistry) -> Server:
    """Wire the registry into a low-level MCP server.

    Two deliberate choices, both required for this system's error contract:

    1. ``initialize`` answers with explicit capabilities; registering a
       ``ListToolsRequest`` handler advertises ``capabilities.tools``.
    2. ``tools/call`` is registered on ``request_handlers`` directly instead of via
       the ``@server.call_tool()`` decorator. The decorator catches every exception
       and flattens it into an ``isError: true`` text blob, which destroys the
       JSON-RPC code. With a direct handler, ``Server._handle_request`` converts a
       raised :class:`McpError` into a proper JSON-RPC error object, so the agent
       receives e.g. ``{"code": -32002, "message": "...", "data": {...}}``.
    """
    server: Server = Server(
        SERVER_NAME,
        version=SERVER_VERSION,
        instructions=MCP_INSTRUCTIONS,
    )

    @server.list_tools()
    async def _list_tools() -> list[Tool]:
        return registry.definitions()

    async def _call_tool(request: CallToolRequest) -> ServerResult:
        result = await registry.dispatch(request.params.name, request.params.arguments or {})
        return ServerResult(result)

    server.request_handlers[CallToolRequest] = _call_tool
    return server


# ---------------------------------------------------------------------------
# FastAPI application
# ---------------------------------------------------------------------------
class MCPTransportEndpoint:
    """Raw ASGI endpoint that forwards ``/mcp`` traffic to the MCP session manager.

    Deliberately an ASGI application rather than a FastAPI path operation:

    * SSE responses are streamed straight to the socket instead of being
      buffered into a single ``Response`` object;
    * ``/mcp`` matches exactly, so no client is ever bounced through a 307
      trailing-slash redirect (many MCP clients do not follow redirects on POST).
    """

    def __init__(self, runtime: dict[str, Any]) -> None:
        self._runtime = runtime

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        transport: StreamableHTTPSessionManager | None = self._runtime.get("transport")
        if transport is None:
            body = json.dumps(
                {
                    "jsonrpc": "2.0",
                    "id": None,
                    "error": {"code": int(ErrorCode.INTERNAL_ERROR), "message": "MCP transport is not ready."},
                }
            ).encode("utf-8")
            await send(
                {
                    "type": "http.response.start",
                    "status": 503,
                    "headers": [(b"content-type", b"application/json")],
                }
            )
            await send({"type": "http.response.body", "body": body})
            return
        # The SDK owns session ids, SSE framing and JSON-RPC parsing/validation.
        await transport.handle_request(scope, receive, send)


def _register_mcp_endpoint(app: FastAPI, runtime: dict[str, Any]) -> None:
    endpoint = MCPTransportEndpoint(runtime)
    for path in ("/mcp", "/mcp/"):
        app.router.routes.append(Route(path, endpoint=endpoint, include_in_schema=False))


def create_app(settings: Settings | None = None) -> FastAPI:
    """Build the ASGI app: MCP transport at ``/mcp`` plus ops endpoints."""
    settings = settings or Settings.from_env()
    configure_logging(settings.log_level)

    # Held by the ASGI bridge and populated by the lifespan handler.
    runtime: dict[str, Any] = {}

    @contextlib.asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        provider: TracerProvider | None = None
        client: DuckDBClient | None = None

        if settings.otel_enabled:
            provider = configure_tracing()

        logger.info(
            "Starting %s v%s (db=%s, rate_limit=%s/min, otel=%s)",
            SERVER_NAME,
            SERVER_VERSION,
            settings.db_path,
            settings.rate_limit_per_minute if settings.rate_limit_enabled else "disabled",
            settings.otel_enabled,
        )

        try:
            client = DuckDBClient(
                settings.db_path,
                query_timeout_seconds=settings.query_timeout_seconds,
            )
            # Fail fast: a missing/unreadable database must stop the process now,
            # not after the first tool call.
            client.connect()

            registry = ToolRegistry(
                AnalyticsTools(client).tool_specs(),
                rate_limit_per_minute=settings.rate_limit_per_minute,
                rate_limit_enabled=settings.rate_limit_enabled,
            )
            transport = StreamableHTTPSessionManager(
                app=build_mcp_server(registry),
                json_response=True,  # POST answers with plain JSON (no SSE framing)
                stateless=False,  # session-capable: SSE progress + resumability later
                security_settings=TransportSecuritySettings(
                    enable_dns_rebinding_protection=True,
                    allowed_hosts=settings.transport_host_patterns,
                ),
            )

            app.state.settings = settings
            app.state.db = client
            app.state.registry = registry
            app.state.mcp_ready = True
            runtime["transport"] = transport

            # The session manager owns an anyio task group, so it must live for the
            # whole application lifetime.
            async with transport.run():
                logger.info("MCP Streamable HTTP transport ready at /mcp with tools: %s", ", ".join(registry.tool_names))
                try:
                    yield
                finally:
                    runtime.clear()
                    app.state.mcp_ready = False
                    logger.info("MCP transport stopped")
        finally:
            if client is not None:
                client.close()
            if provider is not None:
                provider.shutdown()

    app = FastAPI(
        title="Agentic Reliability - Analytics MCP Server",
        version=SERVER_VERSION,
        description=(
            "Phase 1 data plane. Exposes four read-only DuckDB tools to an AI agent "
            "over MCP Streamable HTTP at /mcp."
        ),
        lifespan=lifespan,
    )

    # -- ops endpoints ------------------------------------------------------
    @app.get("/", tags=["ops"], summary="Service metadata")
    async def root(request: Request) -> JSONResponse:
        registry: ToolRegistry | None = getattr(request.app.state, "registry", None)
        return JSONResponse(
            {
                "service": SERVER_NAME,
                "version": SERVER_VERSION,
                "transport": "streamable_http",
                "mcp_endpoint": "/mcp",
                "health": "/health",
                "tools": list(registry.tool_names) if registry is not None else list(TOOL_NAMES),
            }
        )

    @app.get("/health", tags=["ops"], summary="Liveness probe")
    async def health(request: Request) -> JSONResponse:
        client: DuckDBClient | None = getattr(request.app.state, "db", None)
        registry: ToolRegistry | None = getattr(request.app.state, "registry", None)
        database_ok = await client.ping() if client is not None else False
        mcp_ready = bool(getattr(request.app.state, "mcp_ready", False))
        healthy = database_ok and mcp_ready
        return JSONResponse(
            {
                "status": "ok" if healthy else "degraded",
                "database": {"ok": database_ok, "path": str(settings.db_path)},
                "mcp": {"ready": mcp_ready, "transport": "streamable_http", "endpoint": "/mcp"},
                "tools": list(registry.tool_names) if registry is not None else [],
            },
            status_code=200 if healthy else 503,
        )

    # -- MCP Streamable HTTP at /mcp ---------------------------------------
    _register_mcp_endpoint(app, runtime)
    return app


app = create_app()


def main() -> None:
    settings = Settings.from_env()
    uvicorn.run(
        app,
        host=settings.host,
        port=settings.port,
        log_level=settings.log_level.lower(),
        access_log=True,
    )


if __name__ == "__main__":
    main()
