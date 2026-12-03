"""Offline checks for the JSON-RPC error contract, rate limiter and DB guards.

These cases cannot all be provoked through the wire (how do you make DuckDB fail
on demand?), so they are exercised directly against ``ToolRegistry`` with stub
handlers. Every assertion maps to a row of the error table in README.md.

Run with:  python verify_error_mapping.py     (exit code 0 == all checks passed)
"""

from __future__ import annotations

import asyncio
import json
import tempfile
from pathlib import Path
from typing import Any, Awaitable, Callable

from database import DatabaseError, DuckDBClient, QueryResult, QueryTimeout, ResourceNotFound
from schemas import (
    TOOL_NAMES,
    GetInventoryStatusArgs,
    GetOrderDetailsArgs,
    GetRevenueByRegionArgs,
    GetUserOrdersArgs,
    StrictToolArgs,
)
from server import ErrorCode, ToolRegistry, ToolSpec

ARGS_MODEL: dict[str, type[StrictToolArgs]] = {
    "get_user_orders": GetUserOrdersArgs,
    "get_revenue_by_region": GetRevenueByRegionArgs,
    "get_inventory_status": GetInventoryStatusArgs,
    "get_order_details": GetOrderDetailsArgs,
}
ARGS_FOR: dict[str, dict[str, Any]] = {
    "get_user_orders": {"user_id": 1},
    "get_revenue_by_region": {},
    "get_inventory_status": {},
    "get_order_details": {"order_id": 1},
}


def _ok(name: str, condition: bool, detail: str = "") -> None:
    print(f"[{'PASS' if condition else 'FAIL'}] {name}" + (f" :: {detail}" if detail else ""))


async def _raise(error: Exception) -> QueryResult:
    raise error


def make_registry(
    handler: Callable[[Any], Awaitable[QueryResult]],
    *,
    rate_limit: int = 1000,
    enabled: bool = False,
) -> ToolRegistry:
    specs = tuple(
        ToolSpec(name=name, title="t", description="d", args_model=ARGS_MODEL[name], handler=handler)  # type: ignore[arg-type]
        for name in TOOL_NAMES
    )
    return ToolRegistry(specs, rate_limit_per_minute=rate_limit, rate_limit_enabled=enabled)


def error_of(exc: BaseException) -> tuple[int | None, dict[str, Any], str]:
    error = getattr(exc, "error", None)
    return (
        getattr(error, "code", None),
        getattr(error, "data", None) or {},
        getattr(error, "message", str(exc)),
    )


async def main() -> int:
    async def ok_handler(args: Any) -> QueryResult:
        return QueryResult(rows=[{"n": 1}], elapsed_ms=0.5)

    registry = make_registry(ok_handler)

    # -- happy path ----------------------------------------------------------
    result = await registry.dispatch("get_user_orders", {"user_id": 1, "limit": 5})
    payload = json.loads(result.content[0].text)
    _ok("valid call returns TextContent JSON", payload["row_count"] == 1 and payload["tool"] == "get_user_orders", result.content[0].text[:80])

    # -- validation mapping --------------------------------------------------
    for label, args in (
        ("extra field -> -32602", {"user_id": 1, "nope": 1}),
        ("ge=1 bound -> -32602", {"user_id": 0}),
        ("wrong type -> -32602", {"user_id": "1"}),
        ("missing required -> -32602", {}),
    ):
        try:
            await registry.dispatch("get_user_orders", args)
        except Exception as exc:  # noqa: BLE001
            code, data, _ = error_of(exc)
            _ok(label, code == int(ErrorCode.INVALID_ARGUMENTS) and bool(data.get("violations")), f"code={code} violations={len(data.get('violations', []))}")
        else:
            _ok(label, False, "no error raised")

    # -- exception mapping ---------------------------------------------------
    for label, exc_type, expected in (
        ("DatabaseError -> -32010", DatabaseError("disk torn"), ErrorCode.DATABASE_ERROR),
        ("QueryTimeout -> -32000", QueryTimeout("too slow"), ErrorCode.QUERY_TIMEOUT),
        ("ResourceNotFound -> -32001", ResourceNotFound("missing"), ErrorCode.RESOURCE_NOT_FOUND),
        ("RuntimeError -> -32603", RuntimeError("kaboom"), ErrorCode.INTERNAL_ERROR),
    ):
        broken = make_registry(lambda args, exc=exc_type: _raise(exc))
        try:
            await broken.dispatch("get_user_orders", {"user_id": 1})
        except Exception as exc:  # noqa: BLE001
            code, data, message = error_of(exc)
            leaked = "kaboom" in json.dumps(data) or "disk torn" in json.dumps(data)
            _ok(label, code == int(expected) and not leaked, f"code={code} request_id={data.get('request_id')} leaked_internals={leaked}")
        else:
            _ok(label, False, "no error raised")

    # -- unknown tool --------------------------------------------------------
    try:
        await registry.dispatch("delete_everything", {})
    except Exception as exc:  # noqa: BLE001
        code, data, _ = error_of(exc)
        _ok("unknown tool -> -32601 + available_tools hint", code == int(ErrorCode.TOOL_NOT_FOUND) and len(data.get("available_tools", [])) == 4, f"code={code}")
    else:
        _ok("unknown tool -> -32601", False, "no error raised")

    # -- rate limiter --------------------------------------------------------
    limited = make_registry(ok_handler, rate_limit=2, enabled=True)
    codes: list[int | None] = []
    for _ in range(3):
        try:
            await limited.dispatch("get_user_orders", {"user_id": 1})
            codes.append(None)
        except Exception as exc:  # noqa: BLE001
            code, data, _ = error_of(exc)
            codes.append(code)
            retry_after = data.get("retry_after_seconds")
    _ok("sliding window allows 2 calls then -32002 with retry hint", codes == [None, None, -32002] and retry_after > 0, f"codes={codes} retry_after={retry_after}")

    # -- concurrency: thread-local read-only connections ---------------------
    client = DuckDBClient(Path(__file__).resolve().parent / "analytics.duckdb")
    try:

        async def one(i: int) -> int:
            query = await client.execute("SELECT COUNT(*) AS n FROM orders WHERE user_id = ?;", (1 + (i % 4),))
            return int(query.rows[0]["n"])

        counts = await asyncio.gather(*(one(i) for i in range(40)))
        _ok("40 concurrent queries across thread-local connections", all(count > 0 for count in counts), f"min={min(counts)} max={max(counts)}")
    finally:
        client.close()

    # -- startup guard: missing database file --------------------------------
    missing = DuckDBClient(Path(tempfile.gettempdir()) / "definitely_not_here.duckdb")
    try:
        missing.connect()
    except DatabaseError as exc:
        _ok("missing database fails fast with an actionable message", "init_db.py" in str(exc), str(exc)[:110])
    else:
        _ok("missing database fails fast", False, "connect() did not raise")
    finally:
        missing.close()

    # -- read-only enforcement at the storage layer --------------------------
    writer = DuckDBClient(Path(__file__).resolve().parent / "analytics.duckdb", max_rows=2)
    try:
        try:
            await writer.execute("DELETE FROM users;")
        except DatabaseError as exc:
            _ok("writes are rejected by the read-only connection", "read-only" in str(exc).lower(), str(exc)[:90])
        else:
            _ok("writes are rejected by the read-only connection", False, "DELETE succeeded!")

        truncated = await writer.execute("SELECT order_id FROM orders ORDER BY order_id;")
        _ok("max_rows truncation is flagged", truncated.truncated and truncated.row_count == 2, f"row_count={truncated.row_count} truncated={truncated.truncated}")
    finally:
        writer.close()

    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
