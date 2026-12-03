"""End-to-end proof that the MCP server works.

Connects to http://127.0.0.1:8000/mcp over Streamable HTTP, performs the MCP
handshake, lists the tools, calls ``get_user_orders`` (the Phase-1 acceptance
criterion) plus the other three tools, and then proves the guard rails hold:

  * unknown parameters        -> JSON-RPC -32602
  * wrong types / out of range-> JSON-RPC -32602
  * unknown user / order      -> JSON-RPC -32001
  * unknown tool              -> JSON-RPC -32601
  * burst over the limit      -> JSON-RPC -32002   (only with --rate-limit-probe)

Exit code 0 means every check passed. Usage:
    python test_client.py
    python test_client.py --url http://127.0.0.1:8000/mcp
    python test_client.py --rate-limit-probe 10
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import timedelta
from typing import Any, Final

from mcp import ClientSession
from mcp.client.streamable_http import streamablehttp_client
from mcp.shared.exceptions import McpError
from mcp.types import CallToolResult, InitializeResult, TextContent

DEFAULT_URL: Final[str] = "http://127.0.0.1:8000/mcp"
EXPECTED_TOOLS: Final[tuple[str, ...]] = (
    "get_user_orders",
    "get_revenue_by_region",
    "get_inventory_status",
    "get_order_details",
)


# ---------------------------------------------------------------------------
# Reporting
# ---------------------------------------------------------------------------
@dataclass(slots=True)
class Check:
    name: str
    passed: bool
    detail: str = ""


@dataclass(slots=True)
class Reporter:
    checks: list[Check] = field(default_factory=list)

    def record(self, name: str, passed: bool, detail: str = "") -> bool:
        self.checks.append(Check(name=name, passed=passed, detail=detail))
        print(f"[{'PASS' if passed else 'FAIL'}] {name}" + (f" :: {detail}" if detail else ""))
        return passed

    @property
    def failed(self) -> list[Check]:
        return [check for check in self.checks if not check.passed]

    def summary(self) -> None:
        total = len(self.checks)
        failed = len(self.failed)
        print("\n" + "=" * 72)
        print(f"SUMMARY: {total - failed}/{total} checks passed")
        for check in self.failed:
            print(f"  FAILED: {check.name} :: {check.detail}")
        print("=" * 72)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------
def _json_payload(result: CallToolResult) -> dict[str, Any]:
    """Extract the JSON string our tools return inside TextContent."""
    for item in result.content:
        if isinstance(item, TextContent):
            return json.loads(item.text)
    raise AssertionError(f"No TextContent in tool result: {result.content!r}")


async def _expect_rpc_error(
    session: ClientSession,
    tool: str,
    arguments: dict[str, Any],
    expected_code: int,
) -> tuple[bool, str]:
    """Call a tool and assert it fails with a specific JSON-RPC error code."""
    try:
        result = await session.call_tool(tool, arguments)
    except McpError as exc:
        code = int(exc.error.code)
        if code != expected_code:
            return False, f"expected code {expected_code}, got {code}: {exc.error.message}"
        data = exc.error.data if isinstance(exc.error.data, dict) else {}
        request_id = data.get("request_id", "-")
        return True, f"code={code} request_id={request_id}"
    else:
        return False, f"expected JSON-RPC error {expected_code}, got a successful result: {result.model_dump_json()[:200]}"


def _schema_summary(schema: dict[str, Any]) -> str:
    properties = schema.get("properties", {})
    required = schema.get("required", [])
    names = ", ".join(f"{name}{'*' if name in required else ''}" for name in properties)
    return f"properties=[{names}] additionalProperties={schema.get('additionalProperties')}"


async def _probe_rate_limit(session: ClientSession, reporter: Reporter, count: int) -> None:
    """Fire a burst and assert the server answers with -32002."""
    allowed = 0
    limited: McpError | None = None
    for _ in range(count):
        try:
            await session.call_tool("get_user_orders", {"user_id": 1, "limit": 1})
            allowed += 1
        except McpError as exc:
            limited = exc
            break

    if limited is None:
        reporter.record(
            f"burst of {count} calls triggers RATE_LIMITED (-32002)",
            False,
            f"allowed={allowed} calls, never rate limited (raise the burst or lower MCP_RATE_LIMIT_PER_MINUTE)",
        )
        return

    code = int(limited.error.code)
    data = limited.error.data if isinstance(limited.error.data, dict) else {}
    reporter.record(
        f"burst of {count} calls triggers RATE_LIMITED (-32002)",
        code == -32002 and data.get("retry_after_seconds", 0) > 0,
        f"allowed={allowed} then code={code} data={json.dumps(data)}",
    )


# ---------------------------------------------------------------------------
# Test suite
# ---------------------------------------------------------------------------
async def run_suite(url: str, rate_limit_probe: int | None) -> int:
    reporter = Reporter()

    print(f"Connecting to {url} ...")
    async with streamablehttp_client(url) as (read_stream, write_stream, get_session_id):
        async with ClientSession(read_stream, write_stream, read_timeout_seconds=timedelta(seconds=30)) as session:
            # -- 1. initialization handshake -------------------------------
            init: InitializeResult = await session.initialize()
            print(f"Connected. session_id={get_session_id() or '<none>'}")
            print(f"Server: {init.serverInfo.name} v{init.serverInfo.version}")
            print(f"Protocol version: {init.protocolVersion}")

            capabilities = init.capabilities
            tools_capability = getattr(capabilities, "tools", None)
            reporter.record(
                "initialize declares the 'tools' capability",
                tools_capability is not None,
                f"capabilities={json.dumps(capabilities.model_dump(exclude_none=True))}",
            )
            if init.instructions:
                print(f"Instructions: {init.instructions[:160]}...")

            # When probing rate limits we stop here: a deliberately tight limit
            # would otherwise reject the functional checks that follow.
            if rate_limit_probe is not None:
                await _probe_rate_limit(session, reporter, rate_limit_probe)
                reporter.summary()
                return 0 if not reporter.failed else 1

            # -- 2. tools/list ---------------------------------------------
            listed = await session.list_tools()
            names = tuple(tool.name for tool in listed.tools)
            reporter.record(
                "tools/list returns the 4 analytics tools",
                set(names) == set(EXPECTED_TOOLS),
                f"got {list(names)}",
            )

            tools_by_name = {tool.name: tool for tool in listed.tools}
            for tool_name in EXPECTED_TOOLS:
                tool = tools_by_name.get(tool_name)
                if tool is None:
                    reporter.record(f"schema: {tool_name}", False, "tool missing")
                    continue
                schema = tool.inputSchema or {}
                reporter.record(
                    f"schema is strict: {tool_name}",
                    schema.get("additionalProperties") is False,
                    _schema_summary(schema),
                )

            # -- 3. THE acceptance criterion: get_user_orders ---------------
            orders_result = await session.call_tool("get_user_orders", {"user_id": 1, "limit": 3})
            orders_payload = _json_payload(orders_result)
            print("\nget_user_orders(user_id=1, limit=3) ->")
            print(json.dumps(orders_payload, indent=2)[:1200])

            rows = orders_payload.get("rows", [])
            reporter.record(
                "get_user_orders returns exactly `limit` rows",
                len(rows) == 3 and orders_payload.get("row_count") == 3,
                f"row_count={orders_payload.get('row_count')}",
            )
            expected_keys = {"order_id", "user_id", "user_name", "region", "amount", "status"}
            reporter.record(
                "get_user_orders rows carry the documented columns",
                bool(rows) and expected_keys.issubset(rows[0].keys()),
                f"keys={sorted(rows[0].keys()) if rows else []}",
            )
            reporter.record(
                "get_user_orders result is a JSON string the agent can parse",
                isinstance(orders_payload, dict) and "elapsed_ms" in orders_payload,
                f"payload keys={sorted(orders_payload.keys())}",
            )

            # -- 4. the other three tools ----------------------------------
            revenue_payload = _json_payload(await session.call_tool("get_revenue_by_region", {}))
            reporter.record(
                "get_revenue_by_region returns per-region aggregates",
                bool(revenue_payload["rows"]) and "total_revenue" in revenue_payload["rows"][0],
                f"regions={[row['region'] for row in revenue_payload['rows']]}",
            )

            inventory_payload = _json_payload(
                await session.call_tool("get_inventory_status", {"max_stock_level": 25, "limit": 5})
            )
            reporter.record(
                "get_inventory_status filters on max_stock_level",
                bool(inventory_payload["rows"])
                and all(row["stock_level"] <= 25 for row in inventory_payload["rows"]),
                f"items={[(row['item_id'], row['stock_level'], row['stock_status']) for row in inventory_payload['rows']]}",
            )

            first_order_id = rows[0]["order_id"] if rows else 0
            details_payload = _json_payload(await session.call_tool("get_order_details", {"order_id": first_order_id}))
            reporter.record(
                "get_order_details joins order + customer context",
                details_payload["row_count"] == 1 and "user_total_orders" in details_payload["rows"][0],
                f"order_id={first_order_id} row={details_payload['rows'][0] if details_payload['rows'] else None}",
            )

            # -- 5. guard rails: validation ---------------------------------
            print("\nNegative tests (guard rails):")
            ok, detail = await _expect_rpc_error(
                session, "get_user_orders", {"user_id": 1, "limit": 5, "bogus_field": "hallucinated"}, -32602
            )
            reporter.record("hallucinated extra parameter rejected (-32602)", ok, detail)

            ok, detail = await _expect_rpc_error(session, "get_user_orders", {"user_id": "1"}, -32602)
            reporter.record("string passed for int rejects under strict mode (-32602)", ok, detail)

            ok, detail = await _expect_rpc_error(session, "get_user_orders", {"user_id": 1, "limit": 1000}, -32602)
            reporter.record("limit above le=100 rejected (-32602)", ok, detail)

            ok, detail = await _expect_rpc_error(session, "get_order_details", {"order_id": 999_999}, -32001)
            reporter.record("unknown order id returns RESOURCE_NOT_FOUND (-32001)", ok, detail)

            ok, detail = await _expect_rpc_error(session, "drop_all_tables", {}, -32601)
            reporter.record("unknown tool returns TOOL_NOT_FOUND (-32601)", ok, detail)

    reporter.summary()
    return 0 if not reporter.failed else 1


def parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="MCP client smoke test for the analytics server.")
    parser.add_argument("--url", default=DEFAULT_URL, help=f"MCP endpoint (default: {DEFAULT_URL}).")
    parser.add_argument(
        "--rate-limit-probe",
        type=int,
        default=None,
        metavar="N",
        help="Fire N calls in a burst and expect the (N+1)th to be rate limited. "
        "Run the server with MCP_RATE_LIMIT_PER_MINUTE small for this test.",
    )
    return parser.parse_args(argv)


def _describe_exception(exc: BaseException) -> str:
    """Flatten anyio/trio ExceptionGroups into a single readable line."""
    lines: list[str] = []

    def walk(error: BaseException, depth: int) -> None:
        if isinstance(error, BaseExceptionGroup):
            for sub_error in error.exceptions:
                walk(sub_error, depth + 1)
            return
        lines.append(f"{'  ' * depth}{type(error).__name__}: {error}")

    walk(exc, 0)
    return "\n        ".join(lines) if lines else f"{type(exc).__name__}: {exc}"


def main(argv: Sequence[str] | None = None) -> int:
    args = parse_args(argv)
    try:
        return asyncio.run(run_suite(args.url, args.rate_limit_probe))
    except (KeyboardInterrupt, asyncio.CancelledError):  # pragma: no cover
        print("\nInterrupted.")
        return 130
    except BaseException as exc:  # noqa: BLE001 - connection failures deserve a clear message
        print(f"\n[FATAL] Could not complete the MCP session against {args.url}")
        print(f"        {_describe_exception(exc)}")
        print("\nIs the server running?")
        print("    uvicorn server:app --host 127.0.0.1 --port 8000")
        return 2


if __name__ == "__main__":
    sys.exit(main())
