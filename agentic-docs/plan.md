# plan.md — Architecture and Delivery Plan

> How the system was built and **why** each decision was made. Read after [`spec.md`](spec.md),
> before touching code. Decisions here are load-bearing; changing one requires an ADR-style note
> in the commit message and a suite run per [`AGENTS.md`](AGENTS.md).

---

## 1. Architecture

```
┌─ Browser ───────────────────────────────────────────────────────────────────┐
│ React control panel (Vite/TS) — chat · trajectory · tool inspector · budget │
└───────────────┬─────────────────────────────────────────────────────────────┘
                │ POST /api/chat · GET /api/chat/stream (SSE) · POST /api/evaluate
                ▼
┌─ Control plane: router/api.py (FastAPI, :8001) ─────────────────────────────┐
│ one MCP session · one compiled graph · per-turn tool-call recorder · CORS   │
└───────────────┬─────────────────────────────────────────────────────────────┘
                ▼
┌─ Router: LangGraph StateGraph (deterministic) ──────────────────────────────┐
│                                                                             │
│  classify_intent ─▶ policy_gate ─┬─ execute ─▶ execute_tool ─┬─ done ─▶ END │
│  (LLM, structured)  (pure Python)├─ clarify ─▶ clarify  ─▶ END             │
│                                   ├─ chat    ─▶ generate_chat_response ▶ END│
│                                   └─ fail    ─▶ fail_state ─▶ END           │
│          ▲                                                                  │
│          └──────── retry (validation_error only, capped at 3) ──────────────┘
└───────────────┬─────────────────────────────────────────────────────────────┘
                │ MCP Streamable HTTP · tools/list · tools/call
                ▼
┌─ Data plane: mcp-server/ (FastAPI + MCP SDK, :8000) ────────────────────────┐
│ Pydantic v2 (extra="forbid") · rate limit · JSON-RPC codes · OTel spans     │
└───────────────┬─────────────────────────────────────────────────────────────┘
                ▼
┌─ DuckDB (analytics.duckdb, read_only=True, bound parameters only) ──────────┐
│ users · orders · inventory                                                  │
└─────────────────────────────────────────────────────────────────────────────┘
```

**Invariant:** only two nodes may call a model (`classify_intent`, `generate_chat_response`), and
neither is allowed to decide execution. Only one component can reach the database (`mcp-server/`).

---

## 2. Delivery phases

| Phase | Delivered | Exit evidence |
|---|---|---|
| **1 — Data plane** | 4 read-only tools over MCP Streamable HTTP, strict schemas, error taxonomy, rate limit, OTel | `test_client.py` 17/17, `verify_error_mapping.py` 15/15 |
| **2 — Control plane** | LangGraph router, pure gate, typed MCP client, capped retry loop, chat route | `verify_router.py` 39/39 |
| **3 — Observability** | FastAPI wrapper + SSE, evaluation harness, React panel, token accounting | `verify_api.py` 29/29, `--selftest` 14/14, clean `tsc` |
| **4 — Model evaluation** | DeepSeek provider, live golden-set measurement | 96.7% (29/30), tool accuracy 100% |
| **5 — Agentic docs** | This documentation set | files present, committed |

---

## 3. Key technical decisions

### D1 — Why LangGraph (and not an AgentExecutor)
The requirement is **deterministic routing with a bounded loop**, which is exactly a state machine.
LangGraph gives an explicit `StateGraph` of named nodes, conditional edges that are ordinary Python
functions, and a structural `recursion_limit` that is independent of any business logic.
An `AgentExecutor` hands the next-step choice to the model; that is the failure mode we are
engineering against. LangGraph also makes retries inspectable: each visit is a state delta we can
stream to the UI.

### D2 — Why MCP (and not direct function calls)
Tool contracts should outlive the orchestrator. MCP puts the catalogue, JSON Schema and errors on
the wire (`tools/list`, `tools/call`), so the router discovers tools instead of importing them, and
any MCP client (Cursor, Claude Desktop, a future orchestrator) can reuse the data plane unchanged.
It also gives a real protocol boundary to test: JSON-RPC codes, sessions, transport security.

### D3 — Why DeepSeek (and not OpenAI/Anthropic by default)
Structured tool calling at a fraction of the token cost, OpenAI-compatible API surface
(`ChatDeepSeek` subclasses `BaseChatOpenAI`, so `with_structured_output` → function calling and
`usage_metadata` both work unchanged). Measured on the golden set: 96.7% accuracy, 100% tool
selection. Provider is a factory (`build_chat_model`), so OpenAI/Anthropic remain one env var away.

### D4 — Why the official `mcp` SDK instead of `fastapi-mcp`
`fastapi-mcp` derives tools from OpenAPI and flattens every failure into `isError: true` text —
which would erase the JSON-RPC codes the gate depends on. The official SDK gives explicit
capabilities, exact input schemas, and real error objects.

### D5 — Why a hand-registered `CallToolRequest` handler
The SDK's `@server.call_tool()` decorator catches every exception and converts it to `isError`
content, destroying the code. Registering on `server.request_handlers` lets a raised `McpError`
reach the wire as a proper JSON-RPC error.

### D6 — Why a raw ASGI route for `/mcp`
Starlette's `Mount("/mcp")` compiles to `/mcp/{path:path}` and answers `POST /mcp` with a **307**;
many MCP clients drop the session on redirect. An exact-match ASGI route also streams SSE without
buffering.

### D7 — Why DuckDB (read-only, file-based)
Analytical SQL over a single file with zero infrastructure; `read_only=True` makes the data plane's
guarantee enforceable at the storage layer, not just by convention. The same file seeds in Docker.

### D8 — Why token accounting uses `include_raw=True`
`with_structured_output` returns only the parsed model, which discards `usage_metadata`. Asking for
`include_raw=True` yields `{raw, parsed, parsing_error}`, so the budget meter counts real tokens —
including failed classifier calls (an error costs tokens too).

### D9 — Why the policy gate is a pure function
`evaluate_policy(...)` takes primitives and returns a `PolicyDecision`. No I/O means it can be unit
tested exhaustively and cannot be prompt-injected. All model influence stops at
`IntentClassification`; `clarify` and `fail` are derived from the server's schema and whitelist.

### D10 — Why the monorepo uses a `sys.path` bootstrap
Each service is a flat module directory (`uvicorn api:app` from `router/`) while `evaluation/` is a
sibling package. Two explicit bootstrap lines (documented inline, mirrored in the Dockerfiles) keep
both runnable without turning the repo into an installable distribution. Trade-off accepted for
zero-install DX; revisit if packaging is ever needed.

### D11 — Why Docker allowlists the container hostname
The router reaches the data plane at `http://mcp-server:8000`, and the MCP transport validates the
`Host` header against `MCP_ALLOWED_HOSTS`. Without `mcp-server` in that list, the first `tools/call`
returns `421`. This is configured in `docker-compose.yml` and documented as a sharp edge.

### D12 — Why the frontend only renders the server's decisions
The trajectory timeline prints `policy_decision` and `execution_outcome` verbatim. Any client-side
inference would let the UI and the system disagree — the dashboard's value is that it never lies.

---

## 4. Risk register

| Risk | Likelihood | Mitigation |
|---|---|---|
| Model drifts after a prompt change | High | Golden set + recorded baseline; every prompt edit re-measured |
| Provider outage / bad key | Medium | Fail-closed 503 with actionable message; chat has a deterministic fallback |
| New tool breaks the router contract | Medium | `ToolChoice` is a literal; gate rejects unknown tools before any call |
| Accidental write path | Low | `read_only=True` + no write tools + static SQL |
| Secret committed | Low | `.env` gitignored, templates only, diff scan before commit |
| Session/transport drop mid-turn | Low | `MCPClient` drops a dead session and reconnects next turn |
| Over-fitting the benchmark | Medium | 30 cases written before seeing output; labels only changed by humans |

---

## 5. Verification strategy

Three layers, all runnable without an API key except the live evaluation:

1. **Contract tests** — `test_client.py`, `verify_error_mapping.py` (data plane behaviour, error codes).
2. **Deterministic graph tests** — `verify_router.py`, `verify_api.py` inject a scripted LLM, so
   routing, retries, caps and SSE are asserted without provider variance.
3. **Measurement** — `evaluation/runner.py` scores the live model; `--selftest` proves the scorer
   itself is correct (a metric that can only return 100% is worthless).

---

## 6. Next steps (not committed to)

- Grow the golden set to 200+ cases with stratified sampling before quoting confidence intervals.
- Redis-backed rate limiting for horizontal scaling; per-session token caps enforced server-side.
- OTLP exporter + Grafana dashboard replacing the console span exporter.
- AuthN/AuthZ in front of the control plane; per-tenant tool catalogues.
