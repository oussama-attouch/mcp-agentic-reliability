# spec.md — System Specification

> Normative description of **what** the Agentic Reliability System is. If implementation and this
> file disagree, this file wins and the code is the bug. For rules of engagement see
> [`AGENTS.md`](AGENTS.md); for architecture rationale see [`plan.md`](plan.md).

---

## 1. Product goal

**A governed execution environment for AI agents: reliable answers, bounded cost, zero unauthorised
writes.**

The system lets a natural-language request reach a read-only analytics warehouse through an LLM,
without letting the LLM decide *whether* or *how* to execute. Concretely it must:

1. **Never** let model output become SQL, a tool name outside the catalogue, or an unbounded loop.
2. **Bound the wallet:** every turn has a hard retry cap, a token budget meter, per-tool rate limits
   and row caps — no request can burn unbounded tokens or query time (Denial-of-Wallet).
3. **Be measurable:** tool-selection quality is a number on a labelled dataset, not an opinion.
4. **Be observable:** every node visit, tool call, latency and token is inspectable in a UI.

---

## 2. Threat model

| Threat | Control |
|---|---|
| Prompt injection asks for `DROP TABLE` | No write tools exist; DuckDB is opened `read_only=True`; SQL is static with bound parameters |
| Hallucinated tool name | `tool_name` is a `Literal`; the gate whitelists against the server catalogue |
| Hallucinated arguments | `extra="forbid"`, `strict=True`, numeric bounds; the server re-validates |
| Runaway self-correction loop | `retry_count > 3 → fail` (gate) **and** `recursion_limit=24` (graph) |
| Denial-of-Wallet | Token budget, per-tool sliding-window limiter, query deadline, row caps |
| Secret leakage | Keys only in gitignored `.env`; templates in `.env.example` |
| DNS rebinding against the data plane | `MCP_ALLOWED_HOSTS` host-header allowlist |
| Spoofed local client / unknown origin | Explicit CORS allowlist for the dashboard |

---

## 3. Actors

- **Operator** — runs the stack, reads the control panel, triggers the golden-set evaluation.
- **End user** — asks questions in natural language; may be vague, chatty, or hostile.
- **AI orchestrator** — the LangGraph state machine. Deterministic; the LLM is one node inside it.
- **Data plane** — the MCP server. Holds the only path to DuckDB; never trusts its caller.

---

## 4. System boundary and components

```
React control panel  →  FastAPI control plane  →  LangGraph state machine  →  MCP server  →  DuckDB
   (interpretation)        (HTTP + SSE)            (routing + retries)        (validation)   (read-only)
```

| Component | Responsibility | Explicitly not responsible for |
|---|---|---|
| `frontend/` | Rendering trajectory, tool calls, budget, accuracy | Any business logic or validation |
| `router/api.py` | HTTP/SSE surface, session lifecycle, eval endpoint | Routing decisions |
| `router/nodes.py` + `graph.py` | Intent classification, gate, execution, retries | SQL, transport, auth |
| `mcp-server/` | Tool contracts, validation, rate limits, DB access | Conversation, retries, prompts |
| `evaluation/` | Labelled benchmark + scoring | Production traffic |

---

## 5. Core features

### F1 — MCP data plane with four read-only tools
`get_user_orders`, `get_revenue_by_region`, `get_inventory_status`, `get_order_details`, exposed over
MCP Streamable HTTP at `/mcp`. Each publishes a strict JSON Schema (`additionalProperties: false`),
returns one `TextContent` holding a JSON envelope (`tool`, `row_count`, `truncated`, `elapsed_ms`,
`rows`), and fails with a documented JSON-RPC code.

### F2 — Deterministic policy gate
A pure function decides `execute | clarify | fail | chat` from: tool validity, required arguments,
argument payload size, classifier failure, and the retry budget. No model, no I/O, no clock.

### F3 — Chat route for conversation
Greetings, thanks and "what can you do?" are answered conversationally by a single bounded LLM call
that receives the live tool catalogue. It cannot execute tools, cannot invent data, and falls back
to a deterministic reply listing the tools if the provider fails.

### F4 — Evaluation harness
30 human-labelled cases (`evaluation/golden_set.json`) scored on three independent verdicts —
tool choice, argument subset, outcome — producing accuracy, a confusion matrix and failures with
the model's own reasoning. The scorer ships with a `--selftest` proving the metric itself is sound.

### F5 — Observability
SSE trajectory (`/api/chat/stream`), per-node state deltas, tool latency and JSON-RPC status,
cumulative token accounting from `usage_metadata`, OTel spans in the data plane.

---

## 6. Contracts

### 6.1 `AgentState` (router/state.py)

| Field | Type | Meaning |
|---|---|---|
| `messages` | `list[AnyMessage]` (append-reduced) | conversation, including `TOOL_FEEDBACK` |
| `tool_name` | `str` | selected tool, `chat`, or `none` |
| `tool_args` | `dict` | validated-by-server arguments |
| `tool_result` | `str` | final user-facing answer (payload JSON or deterministic message) |
| `retry_count` | `int` | validation failures this turn |
| `error` | `str` | machine/human readable failure reason |
| `tokens_used` | `int` | cumulative LLM tokens for this turn |
| `policy_decision` | `str` | the gate's actual verdict (`execute`/`clarify`/`fail`/`chat`) |
| `missing_arguments` | `list[str]` | required args the gate found absent |
| `execution_outcome` | `str` | `success`/`not_found`/`validation_error`/`rate_limited`/`error` |
| `intent_reasoning` | `str` | one-sentence classifier rationale (audit) |

### 6.2 JSON-RPC error taxonomy (data plane → control plane)

| Code | Name | Routing consequence |
|---|---|---|
| `-32601` | tool not found | terminal (`fail`) |
| `-32602` | invalid arguments | single retry with `TOOL_FEEDBACK` |
| `-32603` | internal error | terminal |
| `-32000` | query timeout | terminal |
| `-32001` | resource not found | terminal, deterministic message, **never retried** |
| `-32002` | rate limited | terminal + `retry_after_seconds` |
| `-32010` | database error | terminal |

### 6.3 HTTP surface (`router/api.py`)

| Endpoint | Contract |
|---|---|
| `POST /api/chat` | `{message}` → `{message, trajectory[], tool_calls[], state, usage, latency_ms}` |
| `GET /api/chat/stream?message=` | SSE frames `{node, data}`, terminal `done` |
| `GET /api/tools` | `{server, tools[{name, description, required, input_schema}]}` |
| `GET /api/golden-set` | the 30 labelled cases |
| `POST /api/evaluate` | `{passed, total, accuracy, tool_accuracy, argument_accuracy, status_accuracy, confusion_matrix, failures[], cases[], duration_ms, generated_at}` |
| `GET /api/health` | MCP/LLM readiness, guardrails, token budget |

Failures are `503` with `{"detail": {"error": "llm_unavailable" \| "mcp_unavailable", "message": ...}}`
so the dashboard can explain why, instead of crashing.

---

## 7. Non-functional requirements

| Dimension | Requirement | Configured by |
|---|---|---|
| Retry budget | ≤ 3 retries per turn, hard stop | `ROUTER_MAX_RETRIES` |
| Graph steps | ≤ 24 supersteps | `ROUTER_RECURSION_LIMIT` |
| Token budget | 60 000 per session (meter + cap) | `ROUTER_TOKEN_BUDGET` |
| Rate limit | 120 calls/min/tool (sliding window) | `MCP_RATE_LIMIT_PER_MINUTE` |
| Query deadline | 5 s per statement, 1 000-row cap | `MCP_QUERY_TIMEOUT_SECONDS`, `max_rows` |
| Determinism | `temperature=0`; gate is pure | `build_chat_model` |
| Latency | p95 tool call < 250 ms locally (measured ~15 ms; LLM dominates) | — |

---

## 8. Acceptance criteria (definition of success)

| ID | Criterion | Evidence (latest run) |
|---|---|---|
| **AC1** | Tool-selection accuracy **> 90%** on the 30-case golden set | **96.7%** (29/30), tool accuracy 100% — DeepSeek `deepseek-chat` |
| **AC2** | **Zero hallucinated tool calls** for out-of-scope or malicious prompts | 3/3 refusal cases (`028`, `029`, `030`) route to `fail`; no tool executed |
| **AC3** | Retry loop **hard-stops at 3 retries** | gate test `retry_count > max_retries → fail`; live run stops at 4 attempts, 5 classifier calls |
| **AC4** | Every tool call is schema-validated before SQL | `-32602` returned for extras/types/bounds; `verify_error_mapping.py` 15/15 |
| **AC5** | Data plane is provably read-only | DuckDB `read_only=True`; a `DELETE` raises `InvalidInputException` (asserted) |
| **AC6** | Missing arguments ask the user, never guessed | `clarify` branch returns the exact missing field names |
| **AC7** | Greetings are answered conversationally | `hi` / `what can you do?` → `chat`, tool list, no tool call |
| **AC8** | All suites green | 17/17, 15/15, 39/39, 29/29, 14/14, `npm run build` clean |

Any change that breaks an AC is a regression, regardless of how good the demo looks.

---

## 9. Out of scope (deliberately)

Write/mutation tools, authentication/authorisation, multi-tenant isolation, multi-process rate
limiting, streaming token-level output, model fine-tuning, and autonomous multi-step planning.
The system is a **governed single-turn router**, not an open-ended agent — that constraint is the
product.
