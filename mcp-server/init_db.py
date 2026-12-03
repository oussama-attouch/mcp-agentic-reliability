"""Create and seed ``analytics.duckdb`` with deterministic mock data.

Usage:
    python init_db.py                # (re)create ./analytics.duckdb and verify it
    python init_db.py --no-verify    # create only
    python init_db.py --db other.duckdb

The script is idempotent: it drops and recreates the three tables every run, and
the pseudo-random seed is fixed, so two runs produce byte-identical data. Writing
happens on a normal read-write handle; the MCP server only ever opens the file
read-only.
"""

from __future__ import annotations

import argparse
import asyncio
import random
import sys
from collections.abc import Sequence
from decimal import Decimal
from pathlib import Path
from typing import Final

import duckdb

BASE_DIR: Final[Path] = Path(__file__).resolve().parent
DEFAULT_DB_PATH: Final[Path] = BASE_DIR / "analytics.duckdb"
RANDOM_SEED: Final[int] = 20_240_517

#: First order id handed out by the seeder (stable across runs, easy to eyeball).
FIRST_ORDER_ID: Final[int] = 1000

DDL: Final[tuple[str, ...]] = (
    """
    CREATE TABLE users (
        id      INTEGER PRIMARY KEY,
        name    VARCHAR NOT NULL,
        region  VARCHAR NOT NULL
    );
    """,
    """
    CREATE TABLE orders (
        order_id INTEGER      PRIMARY KEY,
        user_id  INTEGER      NOT NULL,
        amount   DECIMAL(12, 2) NOT NULL,
        status   VARCHAR      NOT NULL CHECK (status IN ('pending', 'shipped', 'delivered', 'cancelled'))
    );
    """,
    """
    CREATE TABLE inventory (
        item_id      INTEGER PRIMARY KEY,
        stock_level  INTEGER NOT NULL CHECK (stock_level >= 0)
    );
    """,
    "CREATE INDEX idx_orders_user_id ON orders (user_id);",
    "CREATE INDEX idx_orders_status ON orders (status);",
)

USERS: Final[tuple[tuple[int, str, str], ...]] = (
    (1, "Ada Okafor", "EU"),
    (2, "Bruno Silva", "LATAM"),
    (3, "Chen Wei", "APAC"),
    (4, "Dana Levi", "EU"),
    (5, "Emeka Nwosu", "EU"),
    (6, "Farah Haddad", "APAC"),
    (7, "Gustavo Rojas", "LATAM"),
    (8, "Hana Sato", "APAC"),
    (9, "Ivo Petrov", "EU"),
    (10, "Jonas Meyer", "US"),
    (11, "Keiko Tanaka", "APAC"),
    (12, "Lucia Marchetti", "LATAM"),
)

#: item_id -> stock_level. Deliberately includes a few zero / low-stock items.
INVENTORY: Final[tuple[tuple[int, int], ...]] = (
    (101, 0),
    (102, 3),
    (103, 12),
    (104, 47),
    (105, 48),
    (106, 75),
    (107, 120),
    (108, 240),
    (109, 0),
    (110, 8),
    (111, 64),
    (112, 310),
    (113, 155),
    (114, 26),
    (115, 500),
)

ORDER_STATUSES: Final[tuple[tuple[str, float], ...]] = (
    ("delivered", 0.55),
    ("shipped", 0.20),
    ("pending", 0.15),
    ("cancelled", 0.10),
)


def _build_orders() -> list[tuple[int, int, Decimal, str]]:
    """Generate a deterministic, deterministic-per-user order set."""
    rng = random.Random(RANDOM_SEED)
    statuses = [status for status, _ in ORDER_STATUSES]
    weights = [weight for _, weight in ORDER_STATUSES]

    orders: list[tuple[int, int, Decimal, str]] = []
    order_id = FIRST_ORDER_ID
    for user_id, _name, _region in USERS:
        # Every user gets 5-20 orders; user 1 always gets a healthy number so the
        # documented demo call is never empty.
        count = rng.randint(5, 20) if user_id != 1 else 18
        for _ in range(count):
            amount = Decimal(rng.randint(500, 50_000)) / Decimal(100)
            orders.append((order_id, user_id, amount.quantize(Decimal("0.01")), rng.choices(statuses, weights)[0]))
            order_id += 1
    return orders


def seed(db_path: Path) -> tuple[int, int, int]:
    """(Re)create the database file and load the mock data. Returns row counts."""
    if db_path.exists():
        print(f"[init_db] removing existing database {db_path}")
        db_path.unlink()
    db_path.parent.mkdir(parents=True, exist_ok=True)

    orders = _build_orders()

    connection = duckdb.connect(str(db_path))
    try:
        connection.execute("BEGIN TRANSACTION;")
        for statement in DDL:
            connection.execute(statement)
        connection.executemany("INSERT INTO users (id, name, region) VALUES (?, ?, ?);", list(USERS))
        connection.executemany("INSERT INTO inventory (item_id, stock_level) VALUES (?, ?);", list(INVENTORY))
        connection.executemany(
            "INSERT INTO orders (order_id, user_id, amount, status) VALUES (?, ?, ?, ?);",
            [list(order) for order in orders],
        )
        connection.execute("COMMIT;")
    except Exception:
        connection.execute("ROLLBACK;")
        raise
    finally:
        connection.close()

    return len(USERS), len(orders), len(INVENTORY)


async def verify(db_path: Path) -> bool:
    """Execute the four tool queries end-to-end through the real data layer."""
    # Imported lazily so `--no-verify` keeps working even without server deps installed.
    from database import (
        SQL_INVENTORY_STATUS,
        SQL_ORDER_DETAILS,
        SQL_REVENUE_BY_REGION,
        SQL_USER_ORDERS,
        DuckDBClient,
    )

    client = DuckDBClient(db_path)
    checks: list[tuple[str, list[object], object]] = []

    min_order = await client.execute("SELECT MIN(order_id) AS min_id FROM orders;")
    first_order_id = int(min_order.rows[0]["min_id"])

    checks.append(("get_user_orders", [1, None, None, 3], SQL_USER_ORDERS))
    checks.append(("get_revenue_by_region", [False, None, None, 10], SQL_REVENUE_BY_REGION))
    checks.append(("get_inventory_status", [None, None, 25, 25, 10], SQL_INVENTORY_STATUS))
    checks.append(("get_order_details", [first_order_id], SQL_ORDER_DETAILS))

    all_ok = True
    try:
        for tool_name, params, sql in checks:
            result = await client.execute(sql, params)  # type: ignore[arg-type]
            status = "OK " if result.rows else "EMPTY"
            all_ok = all_ok and bool(result.rows)
            print(
                f"[verify] {status} {tool_name:<22} rows={result.row_count:<3} "
                f"elapsed={result.elapsed_ms:6.2f}ms"
            )
            if result.rows:
                preview = result.rows[0]
                print(f"         first row: {preview}")
    finally:
        client.close()
    return all_ok


def parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Create and seed the analytics DuckDB database.")
    parser.add_argument(
        "--db",
        type=Path,
        default=DEFAULT_DB_PATH,
        help=f"Database file to create (default: {DEFAULT_DB_PATH.name}).",
    )
    parser.add_argument(
        "--no-verify",
        action="store_true",
        help="Skip running the four tool queries after seeding.",
    )
    return parser.parse_args(argv)


def main(argv: Sequence[str] | None = None) -> int:
    args = parse_args(argv)
    db_path: Path = args.db.expanduser().resolve()

    users, orders, items = seed(db_path)
    print(f"[init_db] created {db_path}")
    print(f"[init_db] users={users} orders={orders} inventory_items={items}")

    if args.no_verify:
        return 0

    verified = asyncio.run(verify(db_path))
    print(f"[init_db] verification: {'PASS' if verified else 'FAIL'}")
    return 0 if verified else 1


if __name__ == "__main__":
    sys.exit(main())
