"""DuckDB data-access layer for the analytics MCP server.

Design rules enforced here:

* **Read-only by construction.** Connections are opened with ``read_only=True``;
  DuckDB itself rejects any INSERT/UPDATE/DDL on such a handle.
* **Parameter binding only.** Every value coming from an LLM is passed as a
  bound parameter (``?`` placeholders). No string interpolation, ever.
* **No blocking of the event loop.** Queries execute in a worker thread and are
  bounded by an ``asyncio`` deadline.
* **Thread-local connections.** DuckDB connection objects are not safe for
  concurrent use, so each worker thread gets its own handle; a read-only file can
  be opened by many handles in the same process.
* **JSON-safe results.** ``DECIMAL``/``date``/``datetime`` values are normalised so
  the tool layer can ``json.dumps`` the output without surprises.

The four read-only queries the MCP tools execute live in this module as
``SQL_*`` constants, next to the schema they target.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import logging
import math
import threading
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path
from typing import Any, Final, TypeVar

import duckdb

logger = logging.getLogger(__name__)

__all__ = [
    "AnalyticsError",
    "DatabaseError",
    "QueryTimeout",
    "ResourceNotFound",
    "QueryResult",
    "DuckDBClient",
    "SQL_USER_EXISTS",
    "SQL_ORDER_EXISTS",
    "SQL_USER_ORDERS",
    "SQL_REVENUE_BY_REGION",
    "SQL_INVENTORY_STATUS",
    "SQL_ORDER_DETAILS",
]

T = TypeVar("T")


# ---------------------------------------------------------------------------
# Errors
# ---------------------------------------------------------------------------
class AnalyticsError(Exception):
    """Base class for every error raised by the data plane."""


class DatabaseError(AnalyticsError):
    """DuckDB refused or failed to execute a statement."""


class QueryTimeout(AnalyticsError):
    """A statement exceeded the configured deadline."""


class ResourceNotFound(AnalyticsError):
    """A requested entity (user, order, ...) does not exist."""


# ---------------------------------------------------------------------------
# SQL - the four read-only queries exposed as MCP tools
# ---------------------------------------------------------------------------
# Each statement is fully parameterised. Optional filters use the
# ``CAST(? AS <type>) IS NULL OR ...`` idiom so one prepared statement serves
# both the "filtered" and "unfiltered" cases.

#: Existence probe used to turn "no such user" into a structured -32001 error
#: instead of an empty result set.
SQL_USER_EXISTS: Final[str] = "SELECT 1 AS found FROM users WHERE id = ? LIMIT 1;"

#: Existence probe for ``get_order_details``.
SQL_ORDER_EXISTS: Final[str] = "SELECT 1 AS found FROM orders WHERE order_id = ? LIMIT 1;"

#: Tool: get_user_orders. Parameters: (user_id, status, status, limit).
SQL_USER_ORDERS: Final[str] = """
SELECT
    o.order_id,
    o.user_id,
    u.name   AS user_name,
    u.region,
    o.amount,
    o.status
FROM orders AS o
JOIN users  AS u ON u.id = o.user_id
WHERE o.user_id = ?
  AND (CAST(? AS VARCHAR) IS NULL OR o.status = CAST(? AS VARCHAR))
ORDER BY o.order_id DESC
LIMIT ?;
"""

#: Tool: get_revenue_by_region.
#: Parameters: (include_cancelled, region, region, limit).
SQL_REVENUE_BY_REGION: Final[str] = """
SELECT
    u.region,
    COUNT(DISTINCT u.id)                     AS user_count,
    COUNT(o.order_id)                        AS order_count,
    COALESCE(SUM(o.amount), 0)               AS total_revenue,
    COALESCE(ROUND(AVG(o.amount), 2), 0)     AS avg_order_value
FROM users AS u
LEFT JOIN orders AS o
       ON o.user_id = u.id
      AND (CAST(? AS BOOLEAN) OR o.status <> 'cancelled')
WHERE (CAST(? AS VARCHAR) IS NULL OR u.region = CAST(? AS VARCHAR))
GROUP BY u.region
ORDER BY total_revenue DESC, u.region ASC
LIMIT ?;
"""

#: Tool: get_inventory_status.
#: Parameters: (item_id, item_id, max_stock_level, max_stock_level, limit).
SQL_INVENTORY_STATUS: Final[str] = """
SELECT
    i.item_id,
    i.stock_level,
    CASE
        WHEN i.stock_level = 0  THEN 'out_of_stock'
        WHEN i.stock_level < 50 THEN 'low'
        ELSE 'in_stock'
    END AS stock_status
FROM inventory AS i
WHERE (CAST(? AS INTEGER) IS NULL OR i.item_id = CAST(? AS INTEGER))
  AND (CAST(? AS INTEGER) IS NULL OR i.stock_level <= CAST(? AS INTEGER))
ORDER BY i.stock_level ASC, i.item_id ASC
LIMIT ?;
"""

#: Tool: get_order_details. Parameters: (order_id,).
SQL_ORDER_DETAILS: Final[str] = """
SELECT
    o.order_id,
    o.amount,
    o.status,
    o.user_id,
    u.name   AS user_name,
    u.region,
    (SELECT COUNT(*) FROM orders AS o2 WHERE o2.user_id = u.id) AS user_total_orders
FROM orders AS o
JOIN users  AS u ON u.id = o.user_id
WHERE o.order_id = ?;
"""


# ---------------------------------------------------------------------------
# Result container
# ---------------------------------------------------------------------------
@dataclass(frozen=True, slots=True)
class QueryResult:
    """A JSON-ready result set plus execution metadata."""

    rows: list[dict[str, Any]]
    elapsed_ms: float
    truncated: bool = False

    @property
    def row_count(self) -> int:
        return len(self.rows)


# ---------------------------------------------------------------------------
# Value normalisation
# ---------------------------------------------------------------------------
def _json_safe(value: Any) -> Any:
    """Convert a DuckDB value into something ``json.dumps`` accepts."""
    if value is None or isinstance(value, (str, bool, int)):
        return value
    if isinstance(value, float):
        # JSON has no NaN/Infinity; degrade them to null rather than emit invalid JSON.
        return value if math.isfinite(value) else None
    if isinstance(value, Decimal):
        # Analytics consumers (and LLMs) want plain numbers; money is summed as DECIMAL.
        return float(value)
    if isinstance(value, (dt.datetime, dt.date, dt.time)):
        return value.isoformat()
    if isinstance(value, dt.timedelta):
        return value.total_seconds()
    if isinstance(value, (bytes, bytearray, memoryview)):
        return bytes(value).hex()
    return str(value)


# ---------------------------------------------------------------------------
# Client
# ---------------------------------------------------------------------------
class DuckDBClient:
    """Read-only DuckDB access with per-thread connections and bounded latency."""

    def __init__(
        self,
        db_path: Path | str,
        *,
        query_timeout_seconds: float = 5.0,
        max_rows: int = 1_000,
        threads: int = 4,
        memory_limit: str = "512MB",
    ) -> None:
        self._db_path = Path(db_path).expanduser().resolve()
        self._query_timeout_seconds = query_timeout_seconds
        self._max_rows = max_rows
        self._threads = threads
        self._memory_limit = memory_limit

        self._local = threading.local()
        self._all_connections: list[duckdb.DuckDBPyConnection] = []
        self._connections_lock = threading.Lock()

    # -- lifecycle ----------------------------------------------------------
    @property
    def db_path(self) -> Path:
        return self._db_path

    def connect(self) -> None:
        """Open (and cache) the calling thread's connection; fails fast."""
        self._connection()

    def close(self) -> None:
        """Close every connection this client ever opened. Safe to call twice."""
        with self._connections_lock:
            connections, self._all_connections = self._all_connections, []
        for connection in connections:
            try:
                connection.close()
            except Exception:  # noqa: BLE001 - shutdown must not raise
                logger.debug("Ignoring error while closing DuckDB connection", exc_info=True)
        if hasattr(self._local, "conn"):
            del self._local.conn

    def _connection(self) -> duckdb.DuckDBPyConnection:
        """Return this thread's read-only connection, opening it on first use."""
        existing = getattr(self._local, "conn", None)
        if existing is not None:
            return existing

        if not self._db_path.is_file():
            raise DatabaseError(
                f"Database file not found: {self._db_path}. "
                "Run `python init_db.py` to create and seed analytics.duckdb."
            )

        try:
            connection = duckdb.connect(str(self._db_path), read_only=True)
            # Bound resource usage so one bad query cannot starve the box.
            connection.execute(f"SET threads TO {int(self._threads)};")
            connection.execute(f"SET memory_limit = '{self._memory_limit}';")
        except duckdb.Error as exc:
            raise DatabaseError(f"Could not open DuckDB at {self._db_path}: {exc}") from exc

        self._local.conn = connection
        with self._connections_lock:
            self._all_connections.append(connection)
        logger.info("Opened read-only DuckDB connection to %s (thread=%s)", self._db_path, threading.current_thread().name)
        return connection

    # -- execution ----------------------------------------------------------
    def _run_sync(self, sql: str, params: Sequence[Any]) -> QueryResult:
        started = time.perf_counter()
        connection = self._connection()
        try:
            cursor = connection.execute(sql, list(params))
            columns = [column[0] for column in (cursor.description or ())]
            raw_rows = cursor.fetchmany(self._max_rows + 1)
        except duckdb.Error as exc:
            raise DatabaseError(f"{type(exc).__name__}: {exc}") from exc

        truncated = len(raw_rows) > self._max_rows
        if truncated:
            raw_rows = raw_rows[: self._max_rows]

        rows = [
            {column: _json_safe(value) for column, value in zip(columns, raw_row, strict=True)}
            for raw_row in raw_rows
        ]
        return QueryResult(
            rows=rows,
            elapsed_ms=(time.perf_counter() - started) * 1_000.0,
            truncated=truncated,
        )

    def _exists_sync(self, sql: str, params: Sequence[Any]) -> bool:
        connection = self._connection()
        try:
            return connection.execute(sql, list(params)).fetchone() is not None
        except duckdb.Error as exc:
            raise DatabaseError(f"{type(exc).__name__}: {exc}") from exc

    async def _in_thread(self, func: Callable[..., T], *args: Any) -> T:
        try:
            return await asyncio.wait_for(asyncio.to_thread(func, *args), timeout=self._query_timeout_seconds)
        except (TimeoutError, asyncio.TimeoutError) as exc:  # noqa: UP041 - TimeoutError is the 3.11 alias
            raise QueryTimeout(
                f"Query exceeded the {self._query_timeout_seconds:g}s deadline."
            ) from exc

    # -- public async API ---------------------------------------------------
    async def execute(self, sql: str, params: Sequence[Any] = ()) -> QueryResult:
        """Run a read-only statement and return JSON-ready rows."""
        return await self._in_thread(self._run_sync, sql, params)

    async def exists(self, sql: str, params: Sequence[Any] = ()) -> bool:
        """Run an existence probe (``SELECT 1 ... LIMIT 1``)."""
        return await self._in_thread(self._exists_sync, sql, params)

    async def ping(self) -> bool:
        """Cheap liveness probe used by ``GET /health``."""
        try:
            result = await self.execute("SELECT 1 AS ok;")
        except AnalyticsError:
            logger.warning("DuckDB ping failed", exc_info=True)
            return False
        return bool(result.rows and result.rows[0]["ok"] == 1)
