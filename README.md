# Agentic Reliability System: MCP Server + Deterministic Tool Router

A production-shaped agent stack where the **LLM decides intent only** — a pure-Python policy
gate decides everything else. Three services, one repo: a read-only analytics MCP server, a
LangGraph router with hard guardrails, and a React control panel that shows the trajectory,
the token budget and the tool-selection accuracy on a labelled dataset.

![Control panel](docs/screenshot.png)

> The image above is a placeholder (`docs/screenshot.png`). Run the stack and replace it with a
> real capture — the file path is part of the repo so the README never breaks.

---

## Architecture

```
React UI → FastAPI → LangGraph → Policy Gate → MCP Server → DuckDB
```

```
┌──────────────────────────────────────────────────────────────────────────────┐
│  React control panel  (Vite + TS + Tailwind, :5173 dev / :8080 docker)       │
│  chat · trajectory timeline · tool inspector · budget & metrics · evaluation │
└───────────────┬──────────────────────────────────────────────────────────────┘
                │  POST /api/chat · GET /api/chat/stream (SSE) · POST /api/evaluate
                ▼
┌──────────────────────────────────────────────────────────────────────────────┐
│  FastAPI control plane  (router/api.py, :8001)                               │
│  one MCP session · one compiled graph · per-turn tool-call recorder          │
└───────────────┬──────────────────────────────────────────────────────────────┘
                ▼
┌──────────────────────────────────────────────────────────────────────────────┐
│  LangGraph  (StateGraph, raw — no AgentExecutor)                             │
│                                                                              │
│   START ─▶ classify_intent ─▶ policy_gate ─┬─ execute ─▶ execute_tool ─┐     │
│            (LLM, structured  (pure Python, │                           │     │
│             output — the      no LLM, no   │        ┌── done ─────────┘     │
│             ONLY model call)  I/O)         ├─ clarify ─▶ END                │
│                                            ├─ chat    ─▶ generate_chat ─▶ END│
│                                            └─ fail    ─▶ END                │
│                        ▲                                                   │
│                        └──── retry (validation_error only, capped) ─────────┘
└───────────────┬──────────────────────────────────────────────────────────────┘
                │  MCP Streamable HTTP · tools/list · tools/call
                ▼
┌──────────────────────────────────────────────────────────────────────────────┐
│  MCP server  (mcp-server/, :8000)                                            │
│  Pydantic v2 validation (extra="forbid") · rate limit · JSON-RPC error codes │
└───────────────┬──────────────────────────────────────────────────────────────┘
                ▼
┌──────────────────────────────────────────────────────────────────────────────┐
│  DuckDB  (analytics.duckdb, read_only=True, bound parameters only)           │
│  users · orders · inventory                                                  │
└──────────────────────────────────────────────────────────────────────────────┘
```

**Control flow is deterministic.** The model returns a constrained `IntentClassification`
(`tool_name` is a `Literal`, `extra="forbid"`). From there: a pure policy gate decides
`execute | clarify | chat | fail`; only a `-32602` validation error may loop back, and the loop is
capped at 3 retries with LangGraph's `recursion_limit` as an independent backstop.

`chat` covers greetings and capability questions ("hi", "what can you do?"): the LLM gets one
free-form turn that can only describe the tools, while `clarify` and `fail` stay derived by the
Python gate. So small talk is friendly without ever touching data or weakening the guardrails.

---

## Repository layout

```
mcp-agentic-reliability/
├── mcp-server/                 # Phase 1 — read-only analytics data plane
│   ├── server.py               # FastAPI + MCP Streamable HTTP at /mcp
│   ├── schemas.py              # strict Pydantic v2 tool arguments (extra="forbid")
│   ├── database.py             # DuckDB read-only layer + the 4 SQL statements
│   ├── init_db.py              # deterministic seed + self-verification
│   ├── test_client.py          # MCP SDK end-to-end tests (17 checks)
│   ├── verify_error_mapping.py # JSON-RPC error taxonomy tests (15 checks)
│   ├── requirements.txt
│   ├── Dockerfile
│   └── README.md
├── router/                     # Phase 2 — LangGraph router + Phase 3 API
│   ├── state.py                # AgentState (TypedDict) + IntentClassification
│   ├── nodes.py                # classifier · policy gate · executor · edge routers
│   ├── graph.py                # StateGraph wiring + recursion-limit backstop
│   ├── mcp_client.py           # async MCP client, JSON-RPC → typed status
│   ├── telemetry.py            # recording MCP proxy + per-node trajectory events
│   ├── api.py                  # FastAPI wrapper: chat / SSE / tools / evaluate
│   ├── main.py                 # CLI (REPL, --prompt, --list-tools)
│   ├── verify_router.py        # 32 deterministic routing checks
│   ├── verify_api.py           # 25 API + SSE + evaluation checks
│   ├── requirements.txt · .env.example · Dockerfile
│   └── README.md
├── evaluation/                 # Phase 3 — labelled benchmark
│   ├── golden_set.json         # 30 cases (4 tools + clarify + fail edge cases)
│   ├── runner.py               # scoring, confusion matrix, report, --selftest
│   ├── __init__.py
│   └── README.md               # the 30-line rationale
├── frontend/                   # Phase 3 — React control panel
│   ├── src/App.tsx             # 3-column layout + session metrics
│   ├── src/components/         # Chat · Trajectory · ToolInspector · Budget · Evaluation
│   ├── package.json · vite.config.ts · tsconfig.json · index.html
│   ├── Dockerfile · nginx.conf
│   └── ...
├── docs/screenshot.png         # placeholder — replace with a real capture
├── docker-compose.yml          # all three services in one command
├── .env.example
├── .gitignore
└── README.md
```

---

## Quick start

Three terminals. Node 18+, Python 3.11+.

### Terminal 1 — MCP server (data plane, :8000)

```powershell
cd mcp-agentic-reliability/mcp-server
python -m venv ../.venv
..\.venv\Scripts\Activate.ps1
python -m pip install -r requirements.txt
python init_db.py
python -m uvicorn server:app --host 127.0.0.1 --port 8000
```

### Terminal 2 — router API (control plane, :8001)

```powershell
cd mcp-agentic-reliability
.\.venv\Scripts\Activate.ps1
cd router
python -m pip install -r requirements.txt
Copy-Item .env.example .env      # then set DEEPSEEK_API_KEY
uvicorn api:app --host 127.0.0.1 --port 8001
```

### Terminal 3 — control panel (:5173)

```powershell
cd mcp-agentic-reliability/frontend
npm install
npm run dev                      # http://localhost:5173
```

Open <http://localhost:5173>, ask *"Show me the orders for user 1 with limit 5"* to see the
trajectory, then click **Run Golden Set** for accuracy + confusion matrix.

> bash/macOS equivalent: `python3 -m venv .venv && source .venv/bin/activate`, same commands.

### One command with Docker (bonus)

```bash
cd mcp-agentic-reliability
cp .env.example .env             # add DEEPSEEK_API_KEY
docker compose up --build        # UI http://localhost:8080, API :8001, MCP :8000
```

Services are health-checked and ordered: `mcp-server` (healthy) → `router` → `frontend`.
Host ports are parameters (`MCP_PORT`, `API_PORT`, `FRONTEND_PORT`), so a busy 8080 is a
one-line fix: `FRONTEND_PORT=8081 docker compose up -d`.

The compose file sets `MCP_ALLOWED_HOSTS=mcp-server,...` because the router reaches the data
plane at `http://mcp-server:8000` and the server's DNS-rebinding guard validates the `Host`
header — without it the first `tools/call` would return `421`.

---

## Key achievements

| Area | What was built |
|---|---|
| **Strict schemas** | Every tool argument model is Pydantic v2 with `extra="forbid"`, `strict=True`, bounds, and `additionalProperties: false` published in `tools/list`. A hallucinated parameter is rejected with `-32602` and per-field violations — never silently dropped. |
| **Deterministic policy gate** | `evaluate_policy()` is a pure function: tool whitelist, required-argument check (from the server's own JSON Schema), argument size cap, hard retry cap, fail-closed routing. **No LLM, no I/O** — unit-testable and replayable. |
| **Bounded retry loop** | Only `-32602` loops back. `retry_count > 3` → `fail_state` (semantic cap), and LangGraph's `recursion_limit` is a second, independent structural cap. `not_found`, `rate_limited` and `error` are terminal. |
| **JSON-RPC error taxonomy** | Seven documented codes (`-32601`, `-32602`, `-32603`, `-32000`, `-32001`, `-32002`, `-32010`) emitted as real JSON-RPC error objects, mapped to typed client statuses, then to deterministic UI badges. |
| **Evaluation harness** | 30 labelled cases → accuracy, tool/argument/status verdicts, confusion matrix, failing prompts with the model's reasoning. The scorer has its own self-test. |
| **Observability** | OTel spans per tool call in the data plane; per-node trajectory events in the router; token accounting from `usage_metadata`; tool latency + status recorded by a transparent proxy. |
| **Verified end-to-end** | Phase 1: 17/17 · Phase 2: 32/32 · Phase 3: 25/25 + 14/14 · frontend: `tsc --noEmit` + Vite build clean. |

---

## Why the golden set matters (30 lines)

1. "Vibes" is not a metric. A demo that works once tells you nothing about the next 100 requests.
2. The golden set is 30 prompts with **human-labelled** expected tool, arguments and outcome — written before seeing model output, so it cannot be reverse-engineered.
3. It turns "the agent seems fine" into **27/30 = 90.0% tool-selection accuracy**, a number that moves when the prompt changes and gets caught when it regresses.
4. It is a **regression gate**: change the classifier prompt, swap the model, bump the schema — re-run `POST /api/evaluate` and diff the report.
5. It measures **tool selection and argument extraction separately**, because they fail differently.
6. It measures **outcome**, not just routing: `not_found` must stay terminal, `clarify` must be a question, `fail` must be a refusal.
7. It pins the edges pushy models get wrong: missing required args (must clarify, never invent an id), ambiguous referents, write requests, out-of-scope questions.
8. It pins the **anti-hallucination case**: a prompt naming a non-existent procedure must be refused, not mapped onto a real tool.
9. It pins **self-correction**: case 007 sends `limit=500`, the server rejects it with `-32602`, and the case passes only if the retry loop recovers.
10. It produces a **confusion matrix** (expected × actual), so misroutes cluster visibly.
11. Failures are captured **with the model's own reasoning**, so triage is a prompt review, not a re-run in front of an audience.
12. It runs against the **real MCP server and real graph** — DuckDB, JSON-RPC codes, policy gate — not a mocked tool layer.
13. It is **offline-capable**: the runner can be driven by an injected scripted model, so the scoring path is itself tested with no key or network.
14. The scorer has its **own self-test** — the metric is proven before it is trusted.
15. The scoring is **not vacuous**: a one-tool model scores 0.067 and the report shows the failures.
16. It separates **accuracy from latency and cost**: per-case latency and tokens are in the report.
17. It makes the retry cap **visible**: `retry_count` per case catches models that "pass" by thrashing the loop.
18. It backs the interview claim **"I measure tool-selection accuracy on a labelled dataset"** with a number, a matrix and a failure list.
19. It is the artifact a team would use to decide **model upgrades** — compare accuracy and cost, argue with data.
20. It is a **shared contract**: PMs can read the prompts, engineers read the failures, both agree on "correct" before blaming the model.
21. It produces **CI-integrated evidence**: JSON in, JSON out, so a pipeline can fail a build below a threshold.
22. It exposes the difference between **model error and system error**, because `passed` requires the whole pipeline to behave.
23. Coverage is **intentional**: 8 `get_user_orders`, 4 `get_order_details`, 6 `get_revenue_by_region`, 6 `get_inventory_status`, 3 `clarify`, 3 `fail`.
24. It includes **paraphrase pairs** to measure robustness to phrasing, not memorisation.
25. It includes **negative controls** whose correct behaviour is a refusal.
26. The **taxonomy is explicit**: `expected_tool` is a tool name or the terminal label `clarify` / `fail`.
27. It is **small on purpose (n=30)**: a smoke suite that runs in seconds and can be read end-to-end — not a statistically powered benchmark, and the docs say so.
28. The scaling plan is explicit: grow to 200+ cases with **stratified sampling** before quoting confidence intervals.
29. It pairs metrics with **budget evidence**: tokens per case and per turn come from `usage_metadata`.
30. Reliability is measured, reproduced and defended with a labelled dataset — anything else is a demo that happened to work once.

---

## Verification

| Phase | Suite | Result |
|---|---|---|
| 1 — data plane | `mcp-server/test_client.py` | 17/17 |
| 1 — data plane | `mcp-server/verify_error_mapping.py` | 15/15 |
| 2 — router | `router/verify_router.py` | 32/32 |
| 3 — API + SSE | `router/verify_api.py` | 25/25 |
| 3 — scorer | `python -m evaluation.runner --selftest` | 14/14 |
| 3 — frontend | `npm run build` (`tsc --noEmit` + Vite) | clean |
| 3 — evaluation | perfect scripted model / one-tool model | 30/30 (1.0) / 2/30 (0.067) |
| Docker | `docker compose up --build` → all 3 healthy, `/api/health` sees 4 MCP tools, SSE through nginx | verified |

Run them yourself (no API key needed for the router suites):

```powershell
# terminal 1: the MCP server must be up
cd mcp-server && python test_client.py && python verify_error_mapping.py

# router suites use an injected scripted LLM
cd ../router && python verify_router.py && python verify_api.py
cd .. && python -m evaluation.runner --selftest

# frontend type-check + bundle
cd frontend && npm run build
```

---

## Configuration

| Service | Variable | Default | Purpose |
|---|---|---|---|
| mcp-server | `MCP_DB_PATH` | `mcp-server/analytics.duckdb` | DuckDB file (opened read-only) |
| mcp-server | `MCP_RATE_LIMIT_PER_MINUTE` | `120` | per-tool quota |
| mcp-server | `MCP_ALLOWED_HOSTS` | `127.0.0.1,localhost,::1` | accepted `Host` headers (add container DNS names) |
| mcp-server | `MCP_OTEL_ENABLED` | `false` | emit spans to stdout |
| router | `ROUTER_MCP_URL` | `http://127.0.0.1:8000/mcp` | data-plane endpoint |
| router | `ROUTER_PROVIDER` / `ROUTER_MODEL` | `deepseek` / `deepseek-chat` | LLM provider (`openai` / `anthropic` optional, need their packages) |
| router | `ROUTER_MAX_RETRIES` | `3` | self-correction budget per turn |
| router | `ROUTER_TOKEN_BUDGET` | `60000` | dashboard budget meter cap |
| router | `ROUTER_CORS_ORIGINS` | Vite origins | extra allowed browser origins |

Secrets live in `router/.env` (local) or the root `.env` (compose). Both are gitignored;
`.env.example` files are templates.

---

## Design notes

- **Official `mcp` SDK, not `fastapi-mcp`.** `fastapi-mcp` derives tools from OpenAPI and
  flattens every failure into `isError: true` text, which would erase the JSON-RPC codes this
  system depends on. The official SDK gives explicit capabilities, exact schemas and real
  error objects.
- **Low-level `Server` with a hand-registered `tools/call` handler**, because the SDK's
  `@server.call_tool()` decorator catches every exception and destroys the error code.
- **Raw ASGI route for `/mcp`**, because a Starlette `Mount("/mcp")` compiles to
  `/mcp/{path:path}` and answers `POST /mcp` with a 307 — many MCP clients drop the session.
- **Monorepo path bootstrap.** `router/api.py` and `evaluation/runner.py` add the repo root /
  `router/` to `sys.path` so the flat-module services stay runnable (`uvicorn api:app`) while
  `evaluation/` remains a sibling package. Documented in the code; `Dockerfile`s mirror the
  layout for the same reason.

---

## For AI coding agents

This repo ships **Markdown-Driven Development** context for AI assistants (Cursor, Claude Code,
GitHub Copilot). Read them before changing anything:

| File | Purpose |
|---|---|
| [`agentic-docs/spec.md`](agentic-docs/spec.md) | **What** the system is: product goal, threat model, contracts, acceptance criteria |
| [`agentic-docs/plan.md`](agentic-docs/plan.md) | **How** it was built: architecture, 12 key decisions with rationale, risk register |
| [`agentic-docs/AGENTS.md`](agentic-docs/AGENTS.md) | **Rules** of engagement: golden rules, style, testing mandate, change recipes |
| [`agentic-docs/tasks.md`](agentic-docs/tasks.md) | **State**: phase checklist, measurement log, open backlog |

The normative rule for any agent: the model proposes, Python decides — no LLM call inside the
policy gate, strict Pydantic everywhere, and every router change must pass `verify_router.py`
plus `evaluation.runner --selftest`.

---

## License

MIT — see [LICENSE](LICENSE). Built as a portfolio reference implementation; the data is
synthetic and the services expose no write operations.
