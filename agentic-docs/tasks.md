# tasks.md — Execution Checklist

> Living execution record. An AI agent picking up this repository starts here to learn what is
> **done**, what was **measured**, and what is still open. Tick a box only with evidence attached;
> when a phase lands, add its committed hash and suite counts.

**Legend:** `[x]` shipped and verified · `[ ]` open · *(evidence)* = command + result.

---

## Phase 1 — MCP server with Pydantic schemas  ✅

- [x] Scaffold `mcp-server/` with pinned `requirements.txt` (fastapi 0.165.0, uvicorn 0.55.0, pydantic 2.14.4, duckdb 2.0.1, mcp 1.30.0, otel 1.45.3).
- [x] `init_db.py`: deterministic seed (12 users · 184 orders · 15 inventory items) + self-verifying seed run.
- [x] `schemas.py`: `StrictToolArgs` (`extra="forbid"`, `strict=True`, bounds) for all 4 tools.
- [x] `database.py`: read-only DuckDB, `?`-bound parameters, thread-local connections, row cap + deadline.
- [x] `server.py`: MCP Streamable HTTP at `/mcp`, capabilities handshake, 4 tools, JSON-RPC taxonomy, sliding-window rate limiter, OTel spans.
- [x] Tests: `test_client.py` **17/17**, `verify_error_mapping.py` **15/15**.
- [x] Docker image with seed-then-serve entrypoint and healthcheck.

## Phase 2 — LangGraph router with deterministic policy gate  ✅

- [x] `state.py`: `AgentState`, `IntentClassification` (`Literal` tool names, `extra="forbid"`), `Route`, `PolicyDecision`.
- [x] `nodes.py`: `IntentClassifier` (structured output), `evaluate_policy` (**pure function**), `execute_tool`, `clarify`, `fail_state`.
- [x] `graph.py`: raw `StateGraph`, conditional edges, retry loop on `-32602` only, `recursion_limit=24` backstop.
- [x] `mcp_client.py`: long-lived session, JSON-RPC → typed status, reconnect on transport failure.
- [x] Retry cap verified: 4 tool calls / 5 classifier calls, then `fail` — no infinite self-healing.
- [x] Tests: `verify_router.py` **39/39** *(after chat route; 32/32 at phase exit)*.

## Phase 3 — React control panel with SSE trajectory streaming  ✅

- [x] `api.py`: `/api/chat`, `/api/chat/stream` (SSE), `/api/tools`, `/api/golden-set`, `/api/evaluate`, `/api/health`, CORS.
- [x] `telemetry.py`: `RecordingMCPClient` (latency + JSON-RPC status) and `run_graph_events` (`stream_mode=["updates","values"]`).
- [x] `tokens_used` in state, incremented from `usage_metadata` via `include_raw=True`.
- [x] Frontend: 3-column layout (chat + trajectory, tool inspector, budget/metrics), bottom evaluation bar, SSE toggle, dark terminal theme.
- [x] Trajectory renders the **actual** `policy_decision` / `execution_outcome` from state.
- [x] Tests: `verify_api.py` **29/29**, `npm run build` clean.

## Phase 4 — Evaluate DeepSeek-V3 (96.7% accuracy)  ✅

- [x] Install `langchain-deepseek==1.2.1`; provider factory defaults to `ChatDeepSeek(model="deepseek-chat", temperature=0)`.
- [x] `router/.env` loading for `uvicorn api:app`; key never committed (gitignored, diff-scanned).
- [x] Baseline run: **27/30 = 90.0%** (tool 93.3%, args 96.7%, status 93.3%).
- [x] Chat intent + classifier rule 4 ("return the tool, let the gate ask for missing args").
- [x] Final run: **29/30 = 96.7%**, tool accuracy **100%**, args 96.7%, status 100%; only case `020` ("out of stock" → missing `max_stock_level: 0`) fails.
- [x] Live scenario checks: `hi` → chat · `what can you do?` → chat · `delete all orders` → fail · `show orders user 1` → execute · `show me the orders` → clarify.
- [x] Docs updated (README, router/README) and committed.

## Phase 5 — Add Agentic Markdown files  ✅

- [x] `agentic-docs/AGENTS.md` — rules of engagement, golden rules, style, testing mandate, change recipes.
- [x] `agentic-docs/spec.md` — product goal, threat model, features, contracts, acceptance criteria.
- [x] `agentic-docs/plan.md` — architecture, phases, 12 key decisions, risk register, verification strategy.
- [x] `agentic-docs/tasks.md` — this checklist.
- [x] Linked from `README.md` so humans and agents find them.

---

## Open backlog (not started)

- [ ] Expand the golden set to 200+ stratified cases; record confidence intervals.
- [ ] Add a CI workflow running the keyless suites (17/17, 15/15, 39/39, 29/29, 14/14) + `npm run build`.
- [ ] Redis-backed rate limiter and server-side per-session token ceiling.
- [ ] OTLP exporter + Grafana dashboard (replace console span exporter).
- [ ] AuthN/AuthZ in front of `/api/*`; per-tenant tool catalogues.
- [ ] Frontend: replay a stored trajectory from `evaluation/*-report.json`.
- [ ] Add regression baseline enforcement (fail CI if accuracy drops below 0.90).

---

## Measurement log

| Date | Model | Cases | Accuracy | Tool | Args | Status | Notes |
|---|---|---|---|---|---|---|---|
| baseline | DeepSeek `deepseek-chat` | 30 | 27/30 = 90.0% | 93.3% | 96.7% | 93.3% | clarify cases 025/027 failed (`none` instead of tool) |
| post-chat | DeepSeek `deepseek-chat` | 30 | **29/30 = 96.7%** | **100%** | 96.7% | 100% | only 020 fails (out-of-stock arg mapping) |

Update this table after **every** prompt, model or golden-set change. An unrecorded run does not exist.
