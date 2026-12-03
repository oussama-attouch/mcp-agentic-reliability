"""Observability sidecar for the control panel.

Two concerns live here, both pure "wrap, don't modify":

1. :class:`RecordingMCPClient` - a transparent proxy around ``MCPClient`` that
   records tool name, arguments, JSON-RPC status, latency and result for every
   call. The graph nodes are untouched; they still see a client with the same
   ``call_tool`` contract.

2. :func:`run_graph_events` - drives ``graph.astream`` and emits one event per
   executed node. Each event carries the node's **actual state update**, which is
   what the trajectory timeline renders (``policy_decision`` comes from the
   ``policy_gate`` update itself, never from a heuristic).
"""

from __future__ import annotations

import json
import logging
import time
from collections.abc import AsyncGenerator, Mapping, Sequence
from dataclasses import dataclass
from enum import Enum
from typing import Any, Final

from langchain_core.messages import BaseMessage
from langgraph.errors import GraphRecursionError

from graph import final_answer
from mcp_client import MCPClient, ToolCallResult
from state import initial_state

logger = logging.getLogger("router.telemetry")

#: Tool results are for display; keep the SSE/JSON payload bounded.
MAX_RESULT_CHARS: Final[int] = 4_000

__all__ = [
    "MAX_RESULT_CHARS",
    "RecordingMCPClient",
    "ToolCallRecord",
    "run_graph_events",
    "state_view",
]


# ---------------------------------------------------------------------------
# Tool call recording
# ---------------------------------------------------------------------------
@dataclass(frozen=True, slots=True)
class ToolCallRecord:
    """One observed ``tools/call`` round trip, as shown by the Tool Inspector."""

    tool: str
    arguments: Mapping[str, Any]
    status: str
    latency_ms: float
    error_code: int | None = None
    message: str = ""
    row_count: int | None = None
    result_text: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "tool": self.tool,
            "arguments": dict(self.arguments),
            "status": self.status,
            "latency_ms": round(self.latency_ms, 2),
            "error_code": self.error_code,
            "message": self.message,
            "row_count": self.row_count,
            "result_text": self.result_text,
        }


class RecordingMCPClient:
    """Transparent proxy that records every ``call_tool`` it forwards.

    ``RouterNodes`` only depends on ``call_tool``, so this satisfies the node's
    client type at runtime while leaving the MCP client itself unmodified.
    """

    def __init__(self, client: MCPClient) -> None:
        self._client = client
        self._records: list[ToolCallRecord] = []

    async def call_tool(self, tool_name: str, arguments: Mapping[str, Any] | None = None) -> ToolCallResult:
        started = time.perf_counter()
        result = await self._client.call_tool(tool_name, arguments)
        latency_ms = (time.perf_counter() - started) * 1_000.0

        data = result.data or {}
        row_count = data.get("row_count") if isinstance(data.get("row_count"), int) else None
        self._records.append(
            ToolCallRecord(
                tool=tool_name,
                arguments=dict(arguments or {}),
                status=result.status.value,
                latency_ms=latency_ms,
                error_code=result.error_code,
                message=result.message,
                row_count=row_count,
                result_text=(result.raw_text or "")[:MAX_RESULT_CHARS],
            )
        )
        return result

    async def list_tools(self) -> Any:
        return await self._client.list_tools()

    def reset(self) -> None:
        self._records.clear()

    def drain(self) -> list[ToolCallRecord]:
        records, self._records = self._records, []
        return records


# ---------------------------------------------------------------------------
# JSON-safe projection of state
# ---------------------------------------------------------------------------
#: Fields of ``AgentState`` the UI is allowed to see. ``messages`` is excluded
#: (it holds BaseMessage objects and can be large); nodes report how many messages
#: they added instead.
STATE_FIELDS: Final[tuple[str, ...]] = (
    "tool_name",
    "tool_args",
    "tool_result",
    "retry_count",
    "error",
    "tokens_used",
    "policy_decision",
    "missing_arguments",
    "execution_outcome",
    "intent_reasoning",
)


def _jsonable(value: Any) -> Any:
    """Best-effort conversion of graph values into JSON-safe primitives."""
    if value is None or isinstance(value, (bool, int, float, str)):
        return value
    if isinstance(value, Enum):
        return value.value
    if isinstance(value, BaseMessage):
        return {"role": value.type, "content": str(value.content)[:500]}
    if isinstance(value, Mapping):
        return {str(key): _jsonable(item) for key, item in value.items()}
    if isinstance(value, (list, tuple, set)):
        return [_jsonable(item) for item in value]
    return str(value)


def state_view(state: Mapping[str, Any]) -> dict[str, Any]:
    """Project a full ``AgentState`` onto the JSON-safe fields the UI uses."""
    return {field_name: _jsonable(state.get(field_name)) for field_name in STATE_FIELDS}


def _sanitize_update(update: Mapping[str, Any]) -> dict[str, Any]:
    """Turn one node's state delta into a small JSON object for the timeline."""
    sanitized: dict[str, Any] = {}
    for key, value in update.items():
        if key == "messages":
            sanitized["messages_added"] = len(value) if isinstance(value, (list, tuple)) else 1
            continue
        if key in STATE_FIELDS:
            sanitized[key] = _jsonable(value)
    return sanitized


# ---------------------------------------------------------------------------
# Streaming
# ---------------------------------------------------------------------------
async def run_graph_events(
    graph: Any,
    *,
    user_text: str,
    history: Sequence[Any] = (),
    recursion_limit: int = 24,
) -> AsyncGenerator[dict[str, Any], None]:
    """Yield ``{"node": ..., "data": ...}`` for every executed node, then ``done``.

    ``stream_mode=["updates", "values"]`` gives both the per-node delta (to
    attribute an event to the node that produced it) and the full state snapshot
    (to read the terminal result). One source of truth, no reconstruction.
    """
    started = time.perf_counter()
    state = initial_state(user_text, list(history))
    final_state: Mapping[str, Any] = state
    seq = 0

    try:
        async for mode, chunk in graph.astream(
            state,
            config={"recursion_limit": recursion_limit},
            stream_mode=["updates", "values"],
        ):
            if mode == "values":
                final_state = chunk
                continue
            if not isinstance(chunk, Mapping):
                continue
            for node_name, update in chunk.items():
                seq += 1
                yield {
                    "node": str(node_name),
                    "data": {
                        "seq": seq,
                        "elapsed_ms": round((time.perf_counter() - started) * 1_000.0, 2),
                        "update": _sanitize_update(update if isinstance(update, Mapping) else {}),
                    },
                }
    except GraphRecursionError:
        logger.error("Graph recursion limit (%d) hit while streaming", recursion_limit)
        message = (
            "I aborted this request because the routing graph exceeded its step limit. "
            "Please rephrase the request."
        )
        seq += 1
        yield {
            "node": "error",
            "data": {"seq": seq, "elapsed_ms": round((time.perf_counter() - started) * 1_000.0, 2),
                     "update": {"error": message, "execution_outcome": "error"}},
        }
        yield {
            "node": "done",
            "data": {
                "seq": seq + 1,
                "elapsed_ms": round((time.perf_counter() - started) * 1_000.0, 2),
                "message": message,
                "state": {**state_view(state), "error": message, "execution_outcome": "error"},
            },
        }
        return

    seq += 1
    yield {
        "node": "done",
        "data": {
            "seq": seq,
            "elapsed_ms": round((time.perf_counter() - started) * 1_000.0, 2),
            "message": final_answer(dict(final_state)),
            "state": state_view(final_state),
        },
    }


def sse_event(event: Mapping[str, Any]) -> str:
    """Format one event as a Server-Sent Events frame."""
    return f"data: {json.dumps(event, ensure_ascii=False, default=str)}\n\n"
