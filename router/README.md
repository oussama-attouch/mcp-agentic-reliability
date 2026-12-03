# Phase 2 — Deterministic Tool Router (Control Plane)

LangGraph state machine that turns a natural-language request into **exactly one**
read-only analytics tool call against the Phase 1 MCP server — with the LLM confined
to a single, schema-constrained step.

```
                    ┌──────────────────┐
   user message ───▶│ classify_intent  │  LLM + with_structured_output(IntentClassification)
                    └────────┬─────────┘  · the ONLY probabilistic routing node
                             ▼
                    ┌──────────────────┐
                    │   policy_gate    │  pure Python: tool whitelist, retry cap,
                    └─┬────┬─────┬───┬─┘  required args, payload size. No LLM, no I/O.
           execute    │    │     │   │  chat
                      ▼    │     │   └──────────────▶ generate_chat_response ──▶ END
             ┌────────────────┐  │                   (greeting / "what can you do?")
             │  execute_tool  │  │  clarify / fail
             └───┬────────┬───┘  └──────────┬────────────────┐
       retry     │        │  done           ▼                ▼
      (only on   │        ▼            clarify ──▶ END   fail_state ──▶ END
     -32602)     │       END
                 ▼
         classify_intent
```

Non-tool intents: `chat` (greetings, thanks, capability questions) is answered
conversationally; `none` (out of scope / malicious) fails closed with a refusal.
`clarify` is never chosen by the model — the gate derives it from the server's
required-argument schema.

---

## 1. Files

```
router/
├── requirements.txt      # exact pins
├── .env.example          # copy to .env, add your key
├── state.py              # AgentState (TypedDict) + IntentClassification + PolicyDecision
├── mcp_client.py         # async MCPClient: list_tools / call_tool, JSON-RPC -> status
├── nodes.py              # IntentClassifier, evaluate_policy (pure), RouterNodes, edge routers
├── graph.py              # StateGraph wiring + run_turn (recursion-limit backstop)
├── main.py               # CLI: REPL, --prompt, --list-tools, --verbose
└── verify_router.py      # deterministic harness for every branch (no API key needed)
```

The six `AgentState` fields required by the spec are unchanged; four extra keys
(`policy_decision`, `missing_arguments`, `execution_outcome`, `intent_reasoning`)
record *why* a branch was taken so the routing is auditable from the final state.

---

## 2. Run it

### Terminal 1 — Phase 1 data plane

```powershell
cd mcp-agentic-reliability/mcp-server
.\.venv\Scripts\Activate.ps1
python init_db.py            # only needed once
python -m uvicorn server:app --host 127.0.0.1 --port 8000
```

### Terminal 2 — the router

```powershell
cd mcp-agentic-reliability/router

# Option A (this workspace): the shared venv already has the Phase 2 pins installed.
..\.venv\Scripts\Activate.ps1

# Option B (standalone): create an isolated environment.
#   python -m venv .venv ; .\.venv\Scripts\Activate.ps1

python -m pip install -r requirements.txt
Copy-Item .env.example .env              # then edit .env and set DEEPSEEK_API_KEY

# connectivity smoke test - no API key required
python main.py --list-tools

# the two acceptance prompts
python main.py --prompt "Show me the orders for user 1 with limit 5"
python main.py --prompt "Show me the orders for user 999"

# interactive session
python main.py
python main.py --verbose                 # node-level routing traces on stderr
```

macOS / Linux:

```bash
cd mcp-agentic-reliability
python -m uvicorn server:app --host 127.0.0.1 --port 8000        # terminal 1
cd router && python -m venv .venv && source .venv/bin/activate   # terminal 2
pip install -r requirements.txt && cp .env.example .env
python main.py --prompt "Show me the orders for user 1 with limit 5"
```

### Deterministic verification (no API key)

```powershell
cd mcp-agentic-reliability/router
python verify_router.py                                           # 30 checks
python verify_router.py --rate-limit-url http://127.0.0.1:8001/mcp # + rate-limit branch
```

`verify_router.py` runs the real graph and the real MCP client, replacing only the LLM
with a scripted structured-output double — so every branch is reproducible in CI.

---

## 3. The two acceptance prompts

**`Show me the orders for user 1 with limit 5`** → `classify_intent` returns
`get_user_orders{user_id:1, limit:5}`, the gate allows it, the server answers, `END`:

```
assistant> {"tool":"get_user_orders","row_count":5,"truncated":false,"elapsed_ms":6.1,
            "rows":[{"order_id":1017,...}, ... 5 rows ...]}
```

**`Show me the orders for user 999`** → the server returns JSON-RPC `-32001`, which
`execute_tool` maps to a **terminal** deterministic answer (no retry, no extra LLM call):

```
assistant> No matching records were found. User 999 does not exist.
           I have not retried this request because the identifier does not exist.
```

A third, useful demo is a value the server rejects — `limit 1000`:

```powershell
python main.py --prompt "Show me the orders for user 1 with limit 1000" --verbose
```

The server answers `-32602` with field-level violations, the router appends a
`TOOL_FEEDBACK` system message, re-runs `classify_intent` **once**, and the corrected
call succeeds with `retry_count=1`. Repeat it `ROUTER_MAX_RETRIES` times and the gate
stops the run (see branch D in `verify_router.py`).

---

## 4. Routing table

### Classified intents → policy gate → node

| Intent | Gate decision | Node | What the user sees |
|---|---|---|---|
| a detected tool, all required args | `execute` | `execute_tool` | tool JSON payload |
| a detected tool, required arg missing | `clarify` (derived) | `clarify` | "I still need: user_id" |
| `chat` | `chat` | `generate_chat_response` | friendly reply listing the tools |
| `none` / unknown tool | `fail` | `fail_state` | scoped refusal |
| `retry_count > ROUTER_MAX_RETRIES` | `fail` | `fail_state` | "I stopped after N attempts" |

### MCP responses → routing

| Server response | `ToolCallStatus` | Next step | Retry? |
|---|---|---|---|
| `result` (row payload) | `success` | `END`, `tool_result` = payload JSON | no |
| `-32001` resource not found | `not_found` | `END`, deterministic message | **never** |
| `-32602` invalid arguments | `validation_error` | `classify_intent` with `TOOL_FEEDBACK` | once per `retry_count`, capped |
| `-32002` rate limited | `rate_limited` | `END`, message + `retry_after_seconds` | no |
| `-32603` / `-32000` / `-32010` | `error` | `END`, deterministic message | no |
| transport failure | `error` | `END`, message; session is dropped and reconnects next turn | no |

`ToolCallStatus` is defined once, in `mcp_client.py`, and the graph branches only on
that enum — never on message text.

---

## 5. Guardrails (what stops the LLM)

| Guard | Where | Behaviour |
|---|---|---|
| Tool whitelist | `evaluate_policy` | a tool the server does not expose never reaches `tools/call` (forged names are refused before any network call) |
| `Literal` output schema | `state.IntentClassification` | the model cannot return a tool name outside the catalogue, and `extra="forbid"` rejects invented fields |
| Required-argument check | `evaluate_policy` | missing args route to `clarify`, never to the server |
| Hard retry cap | `evaluate_policy` | `retry_count > ROUTER_MAX_RETRIES` (default 3) → `fail_state`; the loop stops even if the model wants to keep trying |
| Structural cap | `run_turn(config={"recursion_limit": …})` | `GraphRecursionError` becomes a deterministic answer, so a wiring bug cannot spin forever |
| Payload cap | `evaluate_policy` | arguments above 2 KB are refused |
| Fail-closed gate | `route_after_policy` | an unknown/missing verdict routes to `fail_state`, never to `execute_tool` |
| Terminal `not_found` | `execute_tool` | a missing entity is a fact, not a prompt to retry |
| `temperature=0`, bounded LLM retries | `main.build_chat_model` | the probabilistic step is as reproducible as the provider allows |

---

## 6. Configuration (`.env`)

| Variable | Default | Meaning |
|---|---|---|
| `ROUTER_PROVIDER` | `deepseek` | `deepseek` (default), `openai` or `anthropic` (the latter need their packages) |
| `ROUTER_MODEL` | `deepseek-chat` | any model with function-calling support |
| `DEEPSEEK_API_KEY` (or `OPENAI_API_KEY` / `ANTHROPIC_API_KEY`) | — | required for the selected provider |
| `ROUTER_MCP_URL` | `http://127.0.0.1:8000/mcp` | Phase 1 endpoint |
| `ROUTER_MAX_RETRIES` | `3` | LLM self-correction budget (initial attempt + 3 retries) |
| `ROUTER_RECURSION_LIMIT` | `24` | LangGraph structural backstop |

Exit codes: `0` normal, `2` configuration error, `3` MCP connection error, `130` Ctrl-C.
The CLI never crashes on a provider error — it prints a deterministic failure message.

---

## 7. Verification performed

| Check | Result |
|---|---|
| `verify_router.py` (policy gate, success, not_found, retry, cap, clarify, chat, chat fallback, forged tool, classifier failure, recursion backstop) | 39/39 PASS |
| `+ --rate-limit-url` (quota exhausted) | 33/33 PASS |
| Retry cap behaviour | 4 tool calls, 5 classifier calls, then `fail` — intents remained unconsumed (the loop really stopped) |
| `main.py --list-tools` without any API key | PASS, exit 0 |
| `main.py` with a missing key | actionable message, exit 2 |
| `main.py` with an invalid key | real `ChatOpenAI` call → `IntentClassificationError` → deterministic `fail_state`, exit 0 |
| ruff (`E9,F,I,B,UP,SIM`, line length 110) | clean |

---

## 8. Phase 3 — Control panel (trajectory, budget, accuracy)

A FastAPI wrapper plus a React dashboard. The router is not re-implemented: `api.py`
owns one MCP session and one compiled graph and exposes them over HTTP.

```
router/
├── api.py                  # FastAPI wrapper (chat, SSE, tools, evaluate)
├── telemetry.py            # RecordingMCPClient + graph -> trajectory events
├── verify_api.py           # API verification with an injected scripted LLM
└── README.md

../evaluation/              # sibling package imported by api.py (repo root on sys.path)
├── golden_set.json         # 30 labelled cases
├── runner.py               # scoring, confusion matrix, report + --selftest
└── __init__.py

../frontend/                # React 18 + TS + Vite + Tailwind 4 + lightweight-charts
├── package.json, vite.config.ts, tsconfig.json, index.html
└── src/{main.tsx,index.css,types.ts,api.ts,App.tsx}
    └── components/{ChatInterface,TrajectoryTimeline,ToolInspector,BudgetDashboard,EvaluationDashboard}.tsx
```

### Run the stack

```powershell
# terminal 1 - Phase 1 data plane
cd mcp-agentic-reliability/mcp-server
python -m uvicorn server:app --host 127.0.0.1 --port 8000

# terminal 2 - control-panel API
cd mcp-agentic-reliability/router
python -m pip install -r requirements.txt
uvicorn api:app --host 127.0.0.1 --port 8001

# terminal 3 - dashboard
cd mcp-agentic-reliability/frontend
npm install
npm run dev
# open http://localhost:5173
```

If another app already owns 5173 (Vite is started with `strictPort`), use
`npm run dev -- --port 5174 --host 127.0.0.1`; the dev proxy keeps `/api` same-origin,
so no CORS change is needed. To allow an extra origin anyway:
`$env:ROUTER_CORS_ORIGINS="http://localhost:5174"` before starting `api.py`.

### API surface

| Endpoint | Purpose |
|---|---|
| `GET /api/health` | MCP/LLM readiness, tool count, guardrails, token budget |
| `GET /api/tools` | proxies `tools/list` (name, description, required args, JSON Schema) |
| `GET /api/golden-set` | the 30 labelled cases |
| `POST /api/chat` | `{message}` → message + trajectory + tool calls + usage |
| `GET /api/chat/stream?message=` | same turn as SSE: one frame per node, then `done` |
| `POST /api/evaluate` | runs the golden set → accuracy, confusion matrix, failures |

`POST /api/chat` response (trimmed):

```json
{
  "message": "{\"tool\":\"get_user_orders\",\"row_count\":5,...}",
  "trajectory": [
    {"node": "classify_intent", "data": {"seq": 1, "elapsed_ms": 812.4,
      "update": {"tool_name": "get_user_orders", "tool_args": {"user_id": 1, "limit": 5},
                 "tokens_used": 734, "intent_reasoning": "user asked for user 1's orders"}}},
    {"node": "policy_gate", "data": {"seq": 2, "elapsed_ms": 812.6,
      "update": {"policy_decision": "execute", "error": "", "missing_arguments": []}}},
    {"node": "execute_tool", "data": {"seq": 3, "elapsed_ms": 828.1,
      "update": {"execution_outcome": "success", "error": "", "tool_result": "..."}}},
    {"node": "done", "data": {"seq": 4, "elapsed_ms": 828.2, "message": "...", "state": {...}}}
  ],
  "tool_calls": [{"tool": "get_user_orders", "arguments": {"user_id": 1, "limit": 5},
                  "status": "success", "error_code": null, "latency_ms": 15.4,
                  "row_count": 5, "result_text": "..."}],
  "state": {"tool_name": "get_user_orders", "policy_decision": "execute",
            "execution_outcome": "success", "retry_count": 0, "tokens_used": 734},
  "usage": {"tokens_used": 734, "token_budget": 60000, "retry_count": 0},
  "latency_ms": 828.4
}
```

### How the dashboard stays honest

* **Trajectory = real node updates.** `telemetry.run_graph_events` streams
  `stream_mode=["updates","values"]`; each timeline row renders the state delta the node
  actually returned. `policy_decision` is printed verbatim (`policy_decision: clarify`),
  never inferred from the tool name. Badge colours: green success, yellow retry/clarify, blue chat,
  red not_found/fail.
* **Tool inspector = observed calls.** `RecordingMCPClient` times and records every
  `tools/call` forwarded by the nodes (the MCP client itself is unmodified).
* **Budget = real usage.** `classify_intent` now reads `usage_metadata` via
  `with_structured_output(..., include_raw=True)` and accumulates `tokens_used` in state,
  including failed classifier calls. The meter is per session; the budget cap is
  `ROUTER_TOKEN_BUDGET` (default 60 000).
* **Accuracy = labelled data.** See `../evaluation/README.md` for the case taxonomy.
  The report splits tool / argument / status verdicts, and the confusion matrix is
  expected (rows) × actual (columns).

### Verification (no API key required)

| Check | Result |
|---|---|
| `python -m evaluation.runner --selftest` | 14/14 PASS (scorer, matrix, loader) |
| `python verify_api.py` (scripted LLM injected via `create_app(llm_factory=...)`) | 29/29 PASS |
| `/api/evaluate` with a perfect scripted model | 30/30, accuracy 1.0, diagonal confusion matrix |
| `/api/evaluate` with a one-tool model | accuracy 0.067 — proves scoring is not vacuous |
| `POST /api/chat` without a key | 503 + actionable message; `/api/tools` still 200 |
| SSE frames | `classify_intent → policy_gate → execute_tool → done`, done carries tool calls |
| CORS preflight from `http://localhost:5173` | allowed |
| `npm run build` (tsc `--noEmit` + Vite build) | clean, 39 modules |
| Vite dev proxy `/api/*` → :8001 | 200 with live health JSON |
| Phase 2 regression after the token change | `verify_router.py` 32/32 PASS |
| ruff on the new Python modules | clean |

