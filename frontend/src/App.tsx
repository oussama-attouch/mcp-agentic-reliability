import { useCallback, useEffect, useMemo, useState } from "react";

import { ApiError, getGoldenSet, getHealth, postChat, postEvaluate, streamChat } from "./api";
import BudgetDashboard, { type BurnPoint } from "./components/BudgetDashboard";
import ChatInterface, { type ChatMessageView } from "./components/ChatInterface";
import EvaluationDashboard from "./components/EvaluationDashboard";
import ToolInspector from "./components/ToolInspector";
import TrajectoryTimeline from "./components/TrajectoryTimeline";
import type {
  ChatResponse,
  ChatTurn,
  EvaluationReport,
  HealthResponse,
  TrajectoryEvent,
} from "./types";

const ERROR_KEYS = ["not_found", "validation_error", "rate_limited", "error"] as const;

function describeError(error: unknown): string {
  if (error instanceof ApiError) return `${error.message} (HTTP ${error.status})`;
  if (error instanceof Error) return error.message;
  return String(error);
}

/** Pretty-print the JSON payload the router returns, or show the sentence as-is. */
function formatAnswer(response: ChatResponse): string {
  try {
    return JSON.stringify(JSON.parse(response.message), null, 2);
  } catch {
    return response.message;
  }
}

function percentile95(values: number[]): number | null {
  if (values.length === 0) return null;
  const sorted = [...values].sort((a, b) => a - b);
  const index = Math.max(0, Math.ceil(sorted.length * 0.95) - 1);
  return sorted[index] ?? null;
}

function StatusChip({ label, ok, detail }: { label: string; ok: boolean; detail: string }) {
  return (
    <div className="flex items-center gap-1.5 border border-edge bg-panel px-2 py-1">
      <span className={`h-1.5 w-1.5 rounded-full ${ok ? "bg-up" : "bg-down"}`} />
      <span className="text-[10px] uppercase tracking-widest text-muted">{label}</span>
      <span className="text-[10px] text-muted-bright">{detail}</span>
    </div>
  );
}

export default function App() {
  const [health, setHealth] = useState<HealthResponse | null>(null);
  const [healthError, setHealthError] = useState<string | null>(null);
  const [turns, setTurns] = useState<ChatTurn[]>([]);
  const [busy, setBusy] = useState(false);
  const [chatError, setChatError] = useState<string | null>(null);
  const [useSse, setUseSse] = useState(false);

  const [report, setReport] = useState<EvaluationReport | null>(null);
  const [evalBusy, setEvalBusy] = useState(false);
  const [evalError, setEvalError] = useState<string | null>(null);
  const [caseCount, setCaseCount] = useState(0);

  // -- bootstrap ---------------------------------------------------------
  useEffect(() => {
    let cancelled = false;
    const load = async () => {
      try {
        const result = await getHealth();
        if (!cancelled) {
          setHealth(result);
          setHealthError(null);
        }
      } catch (error) {
        if (!cancelled) setHealthError(describeError(error));
      }
    };
    void load();
    const timer = window.setInterval(() => void load(), 20_000);
    return () => {
      cancelled = true;
      window.clearInterval(timer);
    };
  }, []);

  useEffect(() => {
    getGoldenSet()
      .then((response) => setCaseCount(response.total))
      .catch(() => setCaseCount(0));
  }, []);

  // -- one chat turn -----------------------------------------------------
  const send = useCallback(
    async (message: string) => {
      const id = `${Date.now()}-${Math.random().toString(16).slice(2)}`;
      const startedAt = Date.now();
      setChatError(null);
      setBusy(true);
      setTurns((previous) => [
        ...previous,
        { id, userMessage: message, events: [], response: null, error: null, startedAt },
      ]);

      try {
        if (useSse) {
          await new Promise<void>((resolve, reject) => {
            const disposer = streamChat(message, {
              onEvent: (event: TrajectoryEvent) => {
                setTurns((previous) =>
                  previous.map((turn) =>
                    turn.id === id ? { ...turn, events: [...turn.events, event] } : turn,
                  ),
                );
              },
              onDone: (payload) => {
                setTurns((previous) =>
                  previous.map((turn) =>
                    turn.id === id
                      ? {
                          ...turn,
                          response: {
                            message: payload.message,
                            trajectory: turn.events,
                            tool_calls: payload.tool_calls,
                            state: payload.state,
                            usage: {
                              tokens_used: payload.state.tokens_used ?? 0,
                              token_budget: health?.budget.max_tokens ?? 0,
                              retry_count: payload.state.retry_count ?? 0,
                            },
                            latency_ms: payload.elapsed_ms,
                          },
                        }
                      : turn,
                  ),
                );
                disposer();
                resolve();
              },
              onError: (streamMessage) => {
                disposer();
                reject(new Error(streamMessage));
              },
            });
          });
        } else {
          const response = await postChat(message);
          setTurns((previous) =>
            previous.map((turn) =>
              turn.id === id ? { ...turn, response, events: response.trajectory } : turn,
            ),
          );
        }
      } catch (error) {
        const message_ = describeError(error);
        setChatError(message_);
        setTurns((previous) =>
          previous.map((turn) => (turn.id === id ? { ...turn, error: message_ } : turn)),
        );
      } finally {
        setBusy(false);
      }
    },
    [health, useSse],
  );

  // -- evaluation --------------------------------------------------------
  const runEvaluation = useCallback(async () => {
    setEvalBusy(true);
    setEvalError(null);
    try {
      setReport(await postEvaluate());
    } catch (error) {
      setEvalError(describeError(error));
    } finally {
      setEvalBusy(false);
    }
  }, []);

  // -- derived session metrics ------------------------------------------
  const completed = useMemo(() => turns.filter((turn) => turn.response !== null), [turns]);

  const sessionTokens = useMemo(
    () => completed.reduce((total, turn) => total + (turn.response?.usage.tokens_used ?? 0), 0),
    [completed],
  );

  const sessionRetries = useMemo(
    () => completed.reduce((total, turn) => total + (turn.response?.usage.retry_count ?? 0), 0),
    [completed],
  );

  const allCalls = useMemo(
    () => completed.flatMap((turn) => turn.response?.tool_calls ?? []),
    [completed],
  );

  const p95 = useMemo(
    () => percentile95(allCalls.slice(-20).map((call) => call.latency_ms)),
    [allCalls],
  );

  const errorCounts = useMemo(() => {
    const counts: Record<string, number> = {};
    for (const key of ERROR_KEYS) counts[key] = 0;
    for (const call of allCalls) {
      if (call.status !== "success" && call.status in counts) {
        counts[call.status] = (counts[call.status] ?? 0) + 1;
      }
    }
    return counts;
  }, [allCalls]);

  const burnSeries = useMemo<BurnPoint[]>(() => {
    let cumulative = 0;
    let previousTime = 0;
    return completed.map((turn) => {
      cumulative += turn.response?.usage.tokens_used ?? 0;
      let time = Math.floor(turn.startedAt / 1_000);
      if (time <= previousTime) time = previousTime + 1;
      previousTime = time;
      return { time, value: cumulative };
    });
  }, [completed]);

  const activeTurn = turns.length > 0 ? turns[turns.length - 1] : undefined;
  const trajectory = activeTurn?.events ?? [];
  const toolCalls = activeTurn?.response?.tool_calls ?? [];

  const messages = useMemo<ChatMessageView[]>(
    () =>
      turns.flatMap<ChatMessageView>((turn) => {
        const answer: ChatMessageView = turn.response
          ? { role: "assistant", content: formatAnswer(turn.response) }
          : turn.error
            ? { role: "assistant", content: turn.error, tone: "error" }
            : { role: "assistant", content: "…", tone: "muted" };
        return [{ role: "user", content: turn.userMessage }, answer];
      }),
    [turns],
  );

  const tokenBudget = health?.budget.max_tokens ?? 0;
  const mcpOk = health?.mcp.connected ?? false;
  const llmOk = health?.llm.ready ?? false;

  return (
    <div className="flex min-h-screen flex-col gap-2 p-2">
      {/* header */}
      <header className="panel flex flex-wrap items-center gap-2 px-3 py-2">
        <div className="mr-2">
          <span className="text-accent">▮</span>{" "}
          <span className="tracking-[0.2em] text-ink">AGENTIC RELIABILITY</span>{" "}
          <span className="text-muted">/ control panel</span>
        </div>
        <StatusChip label="mcp" ok={mcpOk} detail={mcpOk ? `${health?.mcp.tools ?? 0} tools` : "offline"} />
        <StatusChip
          label="llm"
          ok={llmOk}
          detail={llmOk ? `${health?.llm.provider}:${health?.llm.model}` : "no key"}
        />
        <StatusChip
          label="guardrails"
          ok={true}
          detail={`retry ≤ ${health?.guardrails.max_retries ?? "?"} · recursion ${health?.guardrails.recursion_limit ?? "?"}`}
        />
        <StatusChip label="budget" ok={true} detail={`${tokenBudget.toLocaleString()} tok`} />
        {health?.llm.error && (
          <span className="text-[10px] text-down">llm: {health.llm.error}</span>
        )}
        {(healthError || chatError) && (
          <span className="ml-auto max-w-[46ch] truncate text-[10px] text-down" title={healthError ?? chatError ?? ""}>
            {healthError ?? chatError}
          </span>
        )}
      </header>

      {/* three columns */}
      <main className="grid min-h-0 flex-1 gap-2 xl:grid-cols-[40%_35%_25%]">
        <section className="panel flex h-[70vh] min-h-0 flex-col xl:h-auto">
          <ChatInterface
            messages={messages}
            busy={busy}
            useStream={useSse}
            onToggleStream={() => setUseSse((value) => !value)}
            onSend={(message) => void send(message)}
          />
          <TrajectoryTimeline events={trajectory} busy={busy} />
        </section>

        <section className="panel h-[46vh] min-h-0 xl:h-auto">
          <ToolInspector calls={toolCalls} busy={busy} />
        </section>

        <section className="panel h-[60vh] min-h-0 xl:h-auto">
          <BudgetDashboard
            tokensUsed={sessionTokens}
            tokenBudget={tokenBudget}
            retries={sessionRetries}
            maxRetries={health?.guardrails.max_retries ?? 3}
            p95={p95}
            errorCounts={errorCounts}
            totalCalls={allCalls.length}
            burnSeries={burnSeries}
          />
        </section>
      </main>

      {/* bottom bar */}
      <section className="h-[38vh] min-h-[240px]">
        <EvaluationDashboard
          report={report}
          running={evalBusy}
          error={evalError}
          caseCount={caseCount}
          onRun={() => void runEvaluation()}
        />
      </section>
    </div>
  );
}
