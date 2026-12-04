# AGENTS.md — Operating Instructions for AI Coding Agents

> **Audience:** Cursor, Claude Code, GitHub Copilot, or any autonomous agent that edits this
> repository.
> **Status:** normative. If a task request conflicts with this file, stop and ask a human.
> **Read order:** [`spec.md`](spec.md) (what) → [`plan.md`](plan.md) (how) → this file (rules) →
> [`tasks.md`](tasks.md) (current state).

---

## 1. Repository map

| Path | Owns | Never touched from an unrelated phase |
|---|---|---|
| `mcp-server/` | Phase 1 data plane: FastAPI + MCP Streamable HTTP at `/mcp`, Pydantic tool schemas, DuckDB access, rate limiter | router code |
| `router/` | Phase 2 control plane: `state.py`, `nodes.py`, `graph.py`, `mcp_client.py`; Phase 3 `api.py` + `telemetry.py` | MCP server internals |
| `evaluation/` | `golden_set.json` (30 labelled cases) and `runner.py` (scoring, confusion matrix, `--selftest`) | production code paths |
| `frontend/` | React 18 + TypeScript control panel (Vite 7, Tailwind 4, lightweight-charts 5) | Python services |
| `docs/` | Screenshots and static assets | — |
| root | `README.md`, `docker-compose.yml`, `.env.example`, `LICENSE` | implementation details |

Two files are shared contracts and must be changed together: `router/state.py`
(`AgentState`, `IntentClassification`, `Route`) and `router/mcp_client.py`
(JSON-RPC → status mapping).

---

## 2. Tech stack (pinned — do not upgrade casually)

| Layer | Stack |
|---|---|
| Runtime | Python ≥ 3.11 (verified 3.13.1), Node ≥ 18 (verified 22.x) |
| Data plane | FastAPI 0.165.0, Uvicorn 0.55.0, DuckDB 2.0.1, `mcp` 1.30.0, OpenTelemetry 1.45.3 |
| Control plane | LangGraph 1.2.25, langchain-core 1.8.5, `langchain-deepseek` 1.2.1, Pydantic 2.14.4 |
| UI | React 18.3.1, TypeScript 5.9.3 (strict), Vite 7.3.8, TailwindCSS 4.3.5, lightweight-charts 5.3.0 |

Changing a pin requires: install, run **every** suite in §5, and a note in `plan.md`.

---

## 3. Golden rules (non-negotiable)

### G1 — NEVER put an LLM call inside the `policy_gate`
`router/nodes.py::evaluate_policy()` must stay a **pure Python function**: no network, no model,
no file or DB access, no clock. Same input → same output, always. All nondeterminism lives in
`classify_intent` and `generate_chat_response` only.

### G2 — Always enforce `extra="forbid"` on Pydantic models
Every tool-argument model in `mcp-server/schemas.py` inherits `StrictToolArgs`
(`extra="forbid"`, `strict=True`, bounds via `Field`). The router's `IntentClassification`
is equally strict. Never relax to `extra="ignore"` or `"allow"` to make a prompt work.

### G3 — Never commit `.env` files
Secrets live in `router/.env` and root `.env`, both gitignored. Commit templates only
(`.env.example`, `router/.env.example`). Before a commit, run:

```bash
git diff --cached | grep -Ei 'sk-|api[_-]?key=' && echo "SECRET FOUND — STOP" || echo "clean"
```

### G4 — The model proposes, Python decides
The classifier may choose a tool name, `"chat"`, or `"none"`. It may **never** choose
`"clarify"` or `"fail"` — those are derived by the gate from the server's required-argument
schema and the tool whitelist. Do not "simplify" this by letting the LLM pick them.

### G5 — The database is read-only and SQL is static
`database.py` opens DuckDB with `read_only=True`; SQL lives in module-level `SQL_*` constants
and every value is a bound `?` parameter. Never interpolate LLM output into SQL.

### G6 — Error codes are a public contract
`-32601`, `-32602`, `-32603`, `-32000`, `-32001`, `-32002`, `-32010` are consumed by
`mcp_client.py`, the graph, the API and the UI badges. Changing or adding one requires updates
in: `mcp-server/server.py`, `router/mcp_client.py`, `router/state.py` (`ExecutionOutcome`),
`router/README.md`, `frontend/src/types.ts`, `frontend/src/components/ToolInspector.tsx`.

### G7 — The retry cap is not negotiable per request
`ROUTER_MAX_RETRIES=3` is enforced by the gate (`retry_count > max_retries → fail`); LangGraph's
`recursion_limit` (24) is an independent structural backstop. Never raise either to "make the
demo pass".

### G8 — Evaluation labels are human-authored
Never edit `evaluation/golden_set.json` expectations to match current model output. Fix the
system or open a discussion; a tuned benchmark is worthless.

---

## 4. Code style

**Python** — lint before every commit (the command used in this repo):

```bash
ruff check <files> --select E9,F,I,B,UP,SIM --line-length 110 --ignore SIM117
```

Conventions: type hints on every public function; `from __future__ import annotations`;
`Final` for constants; no bare `except:` (use `# noqa: BLE001` + a reason); structured logging
via `logging.getLogger("router.*")`; provider errors converted to `IntentClassificationError`,
never leaked to the graph as raw exceptions.

**TypeScript** — `npm run build` runs `tsc --noEmit && vite build`. Rules: `strict: true`,
`noUncheckedIndexedAccess`, `noUnusedLocals/Parameters`; no `any` in component props; wire
types live in `src/types.ts` and mirror `router/api.py` exactly.

**Markdown** — these files are executable context. Keep them short, factual and versioned with
the code they describe.

---

## 5. Testing mandate

> Any change to the router must pass `verify_router.py` and `evaluation.runner --selftest`.

Full matrix by blast radius:

| You changed | You must run | Expected |
|---|---|---|
| `router/nodes.py`, `graph.py`, `state.py` | `python verify_router.py` + `python -m evaluation.runner --selftest` | 39/39, 14/14 |
| `router/api.py`, `telemetry.py` | `python verify_api.py` (+ the two above) | 29/29 |
| `mcp-server/**` | `python test_client.py`, `python verify_error_mapping.py` (server on `:8000`) | 17/17, 15/15 |
| Any prompt or model change | `curl -X POST :8001/api/evaluate` → record accuracy in `tasks.md` | ≥ 0.90 |
| `evaluation/golden_set.json` | `python -m evaluation.runner --selftest` + full live evaluate | 14/14, new baseline recorded |
| `frontend/**` | `cd frontend && npm run build` | clean |

Prerequisite for all suites: the MCP server must be running on `http://127.0.0.1:8000`.
The router suites inject a scripted LLM, so they need **no API key**.

---

## 6. Change recipes

### 6.1 Add a tool (touches 6 files)
1. `mcp-server/schemas.py` — new `StrictToolArgs` subclass + register in `ARGS_MODELS` / `TOOL_NAMES`.
2. `mcp-server/database.py` — a parameterised `SQL_*` constant (read-only, bounded rows).
3. `mcp-server/server.py` — handler on `AnalyticsTools` + `ToolSpec` entry (list_tools is derived from the registry).
4. `router/state.py` — add the name to `ToolChoice` **and** `INTENT_TOOL_NAMES` (this is the router's contract).
5. `evaluation/golden_set.json` — add labelled cases; keep the tool count balanced.
6. Re-run §5; update `router/README.md` tool table and this file if the count changes.

### 6.2 Change the classifier prompt
Only `CLASSIFIER_SYSTEM_PROMPT` in `router/nodes.py`. Then: `verify_router.py` (prompt-independent,
must stay 39/39), live `POST /api/evaluate`, and record the delta in `tasks.md`. A prompt change
that lowers accuracy must be reverted or justified in the commit message.

### 6.3 Change the API surface
`router/api.py` is the only HTTP boundary for the UI. Update `frontend/src/types.ts` and `src/api.ts`
in the same commit; `verify_api.py` asserts the response shapes.

### 6.4 Touch the frontend
Components are presentational; state lives in `App.tsx`. The trajectory timeline must render the
**actual** `policy_decision` and `execution_outcome` from the SSE/JSON payload — never a local
inference. Badge semantics: green = success, amber = retry/clarify, red = fail, blue = chat.

---

## 7. Definition of done

- [ ] Lint clean (Python + `npm run build`).
- [ ] Every suite in §5 run, counts recorded.
- [ ] Accuracy ≥ 0.90 on the live golden set (or a documented reason).
- [ ] No `.env`, key, or DuckDB file staged (`git status --short` reviewed).
- [ ] Docs updated: `README.md` if the user-facing flow changed; `agentic-docs/tasks.md` always.
- [ ] Commit message states what changed **and** the verification evidence.

---

## 8. Forbidden actions

1. Adding an LLM call, network call or I/O to `evaluate_policy` (G1).
2. Weakening `extra="forbid"`/`strict=True`, or removing argument bounds (G2).
3. Committing `.env`, API keys, `*.duckdb`, `node_modules/`, `dist/` (G3, enforced by `.gitignore`).
4. Letting the model emit `clarify`/`fail` or execute a tool outside the server's catalogue (G4).
5. Building SQL from user or model input (G5).
6. Renaming/removing JSON-RPC codes without the six-file sweep (G6).
7. Raising retry caps or the recursion limit to make a test pass (G7).
8. Editing golden-set expectations to match a model (G8).
9. Replacing the deterministic `StateGraph` with an `AgentExecutor`, autonomous agent loop, or
   "manager" LLM that chooses the next step.
10. Silent fallbacks that hide a provider failure from the operator (the `chat` fallback is the one
    sanctioned exception — it is logged and deterministic).

---

## 9. How to run and verify (canonical commands)

```bash
# terminal 1 — data plane
cd mcp-server && python -m pip install -r requirements.txt
python init_db.py
python -m uvicorn server:app --host 127.0.0.1 --port 8000

# terminal 2 — control plane (loads router/.env automatically)
cd router && python -m pip install -r requirements.txt
python -m uvicorn api:app --host 127.0.0.1 --port 8001

# terminal 3 — UI
cd frontend && npm install && npm run dev        # http://localhost:5173

# verification (no API key needed for the router suites)
cd mcp-server  && python test_client.py && python verify_error_mapping.py
cd ../router   && python verify_router.py && python verify_api.py
cd ..          && python -m evaluation.runner --selftest
curl -s -X POST http://127.0.0.1:8001/api/evaluate -H "Content-Type: application/json" -d "{}"
```

If a command fails, fix the cause — do not edit the suite to match the bug.
