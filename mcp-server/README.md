# `mcp-server` — Phase 1: read-only analytics MCP data plane

FastAPI process that exposes four DuckDB-backed analytics tools over **MCP Streamable
HTTP** at `/mcp`, so the router (and any other MCP client) can query the warehouse
without ever writing SQL.

- **Transport:** MCP Streamable HTTP (`POST/GET/DELETE /mcp`), stateful sessions
- **Protocol:** MCP `2025-11-25` (negotiated with the official `mcp` Python SDK)
- **Data:** DuckDB opened `read_only=True`; every value bound as a SQL parameter
- **Contract:** strict Pydantic v2 arguments (`extra="forbid"`, no coercion) and structured
  JSON-RPC errors instead of free-text failures

```
mcp-server/
├── requirements.txt          # exact pins
├── init_db.py                # creates + seeds analytics.duckdb, then self-verifies
├── schemas.py                # strict Pydantic v2 argument models
├── database.py               # DuckDB access layer + the 4 read-only SQL statements
├── server.py                 # FastAPI app, MCP transport, rate limiter, OTel spans
├── test_client.py            # MCP SDK client: handshake, tools/list, tools/call, guard rails
└── verify_error_mapping.py   # offline checks for the JSON-RPC error contract
```

## Run

```bash
cd mcp-server
python -m pip install -r requirements.txt
python init_db.py                                   # seed (12 users / 184 orders / 15 items)
python -m uvicorn server:app --host 127.0.0.1 --port 8000
```

```bash
python test_client.py            # 17 checks, no API key needed
python verify_error_mapping.py   # 15 checks on the error taxonomy
```

## Tools

| Tool | Arguments | Returns |
|---|---|---|
| `get_user_orders` | `user_id` (required), `limit` 1–100, `status` | orders joined with user + region |
| `get_revenue_by_region` | `region`, `include_cancelled`, `limit` 1–50 | per-region revenue aggregates |
| `get_inventory_status` | `item_id`, `max_stock_level`, `limit` 1–200 | stock level + derived status |
| `get_order_details` | `order_id` (required) | one order with customer context |

Every successful call returns a single `TextContent` whose text is a JSON string:
`{"tool", "row_count", "truncated", "elapsed_ms", "rows"}`.

## JSON-RPC error taxonomy

| Code | Meaning | Raised when |
|---|---|---|
| `-32601` | tool not found | unknown tool name (lists `available_tools`) |
| `-32602` | invalid arguments | Pydantic rejection (per-field `violations`) |
| `-32603` | internal error | unexpected exception (internals logged, not returned) |
| `-32000` | query timeout | statement exceeded the deadline |
| `-32001` | resource not found | unknown user / order id |
| `-32002` | rate limited | per-tool sliding window (`retry_after_seconds`) |
| `-32010` | database error | DuckDB rejected the query |

## Guard rails

`extra="forbid"` + `strict=True` + numeric bounds, statically-typed SQL with bound
parameters, `read_only=True` (DuckDB rejects writes), per-tool rate limiting, row caps with
a `truncated` flag, and per-query deadlines. A missing database fails the process at
startup (exit 3) instead of failing the first tool call.

## Configuration

| Variable | Default | Purpose |
|---|---|---|
| `MCP_HOST` / `MCP_PORT` | `127.0.0.1` / `8000` | bind address |
| `MCP_DB_PATH` | `<dir>/analytics.duckdb` | DuckDB file (read-only) |
| `MCP_RATE_LIMIT_ENABLED` | `true` | toggle the limiter |
| `MCP_RATE_LIMIT_PER_MINUTE` | `120` | per-tool quota |
| `MCP_QUERY_TIMEOUT_SECONDS` | `5.0` | per-query deadline |
| `MCP_OTEL_ENABLED` | `false` | emit OpenTelemetry spans |
| `MCP_ALLOWED_HOSTS` | `127.0.0.1,localhost,::1` | accepted `Host` headers — **add the container name when running in Docker** |

## Tests

| Check | Result |
|---|---|
| `test_client.py` (handshake, capabilities, schemas, 4 tools, 5 negative cases) | 17/17 |
| `verify_error_mapping.py` (error table, limiter, concurrency, read-only guard) | 15/15 |
| `init_db.py` (seed + the four real queries) | PASS |
