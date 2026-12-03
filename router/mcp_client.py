"""Async MCP client for the Phase 1 analytics server.

Responsibilities, deliberately limited to transport + error translation:

* keep one Streamable HTTP session open for the lifetime of the router;
* expose ``list_tools()`` and ``call_tool()``;
* turn every JSON-RPC error into a **typed status** the graph can branch on.

The graph never sees an exception from the server: a rate limit, a validation
error and a crashed database all arrive as ``ToolCallResult`` objects with a
``status``. That is what keeps routing deterministic.
"""

from __future__ import annotations

import contextlib
import json
import logging
from collections.abc import Mapping
from contextlib import AsyncExitStack
from dataclasses import dataclass, field
from datetime import timedelta
from enum import StrEnum
from typing import Any, Final

from mcp import ClientSession
from mcp.client.streamable_http import streamablehttp_client
from mcp.shared.exceptions import McpError
from mcp.types import TextContent

from state import ExecutionOutcome, ToolSpec

logger = logging.getLogger("router.mcp")

__all__ = [
    "MCPClient",
    "MCPConnectionError",
    "ToolCallResult",
    "ToolCallStatus",
]

#: Phase 1 error codes we translate into routing decisions.
CODE_NOT_FOUND: Final[int] = -32001
CODE_RATE_LIMITED: Final[int] = -32002
CODE_VALIDATION_ERROR: Final[int] = -32602


class ToolCallStatus(StrEnum):
    """Outcome of one ``tools/call`` round trip."""

    SUCCESS = ExecutionOutcome.SUCCESS.value
    NOT_FOUND = ExecutionOutcome.NOT_FOUND.value
    VALIDATION_ERROR = ExecutionOutcome.VALIDATION_ERROR.value
    RATE_LIMITED = ExecutionOutcome.RATE_LIMITED.value
    ERROR = ExecutionOutcome.ERROR.value


@dataclass(frozen=True, slots=True)
class ToolCallResult:
    """Structured, exception-free result of a tool call."""

    status: ToolCallStatus
    data: dict[str, Any] | None = None
    message: str = ""
    error_code: int | None = None
    raw_text: str = ""
    details: Mapping[str, Any] = field(default_factory=dict)

    @property
    def ok(self) -> bool:
        return self.status is ToolCallStatus.SUCCESS

    def describe(self) -> str:
        code = f" (JSON-RPC {self.error_code})" if self.error_code is not None else ""
        return f"{self.status.value}{code}: {self.message}"


class MCPConnectionError(RuntimeError):
    """The router could not establish (or lost) the MCP session."""


class MCPClient:
    """One long-lived MCP session against the analytics server.

    Usage::

        async with MCPClient("http://127.0.0.1:8000/mcp") as client:
            tools = client.tools
            result = await client.call_tool("get_user_orders", {"user_id": 1})

    The SDK's transport is a pair of async context managers, so they are held in
    an :class:`AsyncExitStack` for as long as the client lives. A dropped session
    is detected on the next call, reported as ``status="error"`` and torn down so
    the following call reconnects instead of reusing a dead transport.
    """

    def __init__(
        self,
        url: str,
        *,
        call_timeout_seconds: float = 30.0,
        sse_read_timeout_seconds: float = 60.0,
    ) -> None:
        self._url = url
        self._call_timeout = call_timeout_seconds
        self._sse_timeout = sse_read_timeout_seconds
        self._stack: AsyncExitStack | None = None
        self._session: ClientSession | None = None
        self._tools: dict[str, ToolSpec] = {}

    # -- lifecycle ----------------------------------------------------------
    @property
    def url(self) -> str:
        return self._url

    @property
    def connected(self) -> bool:
        return self._session is not None

    @property
    def tools(self) -> dict[str, ToolSpec]:
        """Tool catalogue discovered at connect time, keyed by tool name."""
        return dict(self._tools)

    async def __aenter__(self) -> MCPClient:
        await self.connect()
        return self

    async def __aexit__(self, exc_type: object, exc: object, tb: object) -> None:
        await self.close()

    async def connect(self) -> None:
        """Open the transport, run the MCP handshake and cache the tool catalogue."""
        if self._session is not None:
            return

        stack = AsyncExitStack()
        try:
            read_stream, write_stream, _ = await stack.enter_async_context(
                streamablehttp_client(
                    self._url,
                    timeout=self._call_timeout,
                    sse_read_timeout=self._sse_timeout,
                )
            )
            session = await stack.enter_async_context(
                ClientSession(
                    read_stream,
                    write_stream,
                    read_timeout_seconds=timedelta(seconds=self._call_timeout),
                )
            )
            init_result = await session.initialize()
        except Exception as exc:  # noqa: BLE001 - normalised into one connection error
            with contextlib.suppress(Exception):
                await stack.aclose()
            raise MCPConnectionError(
                f"Could not connect to the MCP server at {self._url}: {type(exc).__name__}: {exc}. "
                "Is Phase 1 running? (python -m uvicorn server:app --port 8000)"
            ) from exc

        self._stack = stack
        self._session = session
        logger.info(
            "MCP session established with %s v%s (protocol %s)",
            init_result.serverInfo.name,
            init_result.serverInfo.version,
            init_result.protocolVersion,
        )
        await self.refresh_tools()

    async def close(self) -> None:
        """Tear the session down. Safe to call more than once."""
        stack, self._stack, self._session, self._tools = self._stack, None, None, {}
        if stack is not None:
            with contextlib.suppress(Exception):
                await stack.aclose()

    async def _drop_session(self) -> None:
        """Close a broken transport so the next call reconnects."""
        logger.warning("Dropping MCP session; next call will reconnect")
        await self.close()

    # -- tools --------------------------------------------------------------
    async def refresh_tools(self) -> dict[str, ToolSpec]:
        """Fetch ``tools/list`` and cache the catalogue."""
        session = self._require_session()
        try:
            listed = await session.list_tools()
        except McpError as exc:
            raise MCPConnectionError(f"tools/list failed: {exc.error.message}") from exc
        tools = {
            tool.name: ToolSpec(
                name=tool.name,
                description=tool.description or "",
                input_schema=dict(tool.inputSchema or {}),
            )
            for tool in listed.tools
        }
        self._tools = tools
        logger.info(
            "Discovered %d tools: %s",
            len(tools),
            ", ".join(sorted(tools)),
        )
        return dict(tools)

    async def list_tools(self) -> list[ToolSpec]:
        """Return the cached catalogue, fetching it once if empty."""
        if not self._tools:
            await self.refresh_tools()
        return list(self._tools.values())

    # -- calls --------------------------------------------------------------
    async def call_tool(self, tool_name: str, arguments: Mapping[str, Any] | None = None) -> ToolCallResult:
        """Call one tool and translate every outcome into a :class:`ToolCallResult`."""
        session = self._require_session()
        payload = dict(arguments or {})
        try:
            raw = await session.call_tool(tool_name, payload)
        except McpError as exc:
            return _from_mcp_error(exc)
        except Exception as exc:  # noqa: BLE001 - transport/session failure
            await self._drop_session()
            return ToolCallResult(
                status=ToolCallStatus.ERROR,
                message=f"MCP transport error: {type(exc).__name__}: {exc}",
            )

        if raw.isError:
            return ToolCallResult(
                status=ToolCallStatus.ERROR,
                message="The MCP server reported a tool error.",
                raw_text=_text_of(raw.content),
            )
        return _from_success(raw.content)

    def _require_session(self) -> ClientSession:
        if self._session is None:
            raise MCPConnectionError(
                f"No MCP session. Call `await client.connect()` first (url={self._url})."
            )
        return self._session


# ---------------------------------------------------------------------------
# Translation helpers (pure functions - unit-testable without a server)
# ---------------------------------------------------------------------------
def _text_of(content: list[Any]) -> str:
    for item in content:
        if isinstance(item, TextContent):
            return item.text
    return ""


def _from_success(content: list[Any]) -> ToolCallResult:
    text = _text_of(content)
    if not text:
        return ToolCallResult(
            status=ToolCallStatus.ERROR,
            message="The MCP server returned no text content.",
        )
    try:
        parsed = json.loads(text)
    except json.JSONDecodeError:
        # Not our server's contract, but do not crash on a plain-text payload.
        logger.warning("Tool result was not JSON; returning raw text")
        return ToolCallResult(status=ToolCallStatus.SUCCESS, raw_text=text)
    if not isinstance(parsed, dict):
        return ToolCallResult(status=ToolCallStatus.SUCCESS, raw_text=text)
    return ToolCallResult(status=ToolCallStatus.SUCCESS, data=parsed, raw_text=text)


def _from_mcp_error(exc: McpError) -> ToolCallResult:
    code = int(exc.error.code)
    message = str(exc.error.message)
    details: Mapping[str, Any] = exc.error.data if isinstance(exc.error.data, dict) else {}

    if code == CODE_NOT_FOUND:
        return ToolCallResult(
            status=ToolCallStatus.NOT_FOUND,
            message=message,
            error_code=code,
            details=details,
        )
    if code == CODE_VALIDATION_ERROR:
        return ToolCallResult(
            status=ToolCallStatus.VALIDATION_ERROR,
            message=message,
            error_code=code,
            details=details,
        )
    if code == CODE_RATE_LIMITED:
        return ToolCallResult(
            status=ToolCallStatus.RATE_LIMITED,
            message=message,
            error_code=code,
            details=details,
        )
    logger.error("Unmapped MCP error %s: %s", code, message)
    return ToolCallResult(
        status=ToolCallStatus.ERROR,
        message=message or f"Unmapped JSON-RPC error {code}.",
        error_code=code,
        details=details,
    )
