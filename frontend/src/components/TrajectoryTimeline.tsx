import type { TrajectoryEvent, TrajectoryUpdate } from "../types";

type Tone = "up" | "warn" | "down" | "info" | "muted";

const TONE_CLASS: Record<Tone, string> = {
  up: "border-up/40 bg-up/10 text-up",
  warn: "border-warn/40 bg-warn/10 text-warn",
  down: "border-down/40 bg-down/10 text-down",
  info: "border-info/40 bg-info/10 text-info",
  muted: "border-edge bg-panel-2 text-muted",
};

const DOT_CLASS: Record<Tone, string> = {
  up: "bg-up shadow-[0_0_8px_rgba(34,197,94,0.6)]",
  warn: "bg-warn shadow-[0_0_8px_rgba(234,179,8,0.6)]",
  down: "bg-down shadow-[0_0_8px_rgba(239,68,68,0.6)]",
  info: "bg-info shadow-[0_0_8px_rgba(56,189,248,0.5)]",
  muted: "bg-muted",
};

interface Badge {
  label: string;
  tone: Tone;
  detail?: string;
  meta?: string;
}

/**
 * Derive the badge from the node's *actual* state update.
 * `policy_gate` always renders the real `policy_decision` value from state -
 * the timeline never guesses what the gate decided.
 */
function describeEvent(event: TrajectoryEvent): Badge {
  const update: TrajectoryUpdate = event.data.update;
  const retries = typeof update.retry_count === "number" ? `retries ${update.retry_count}` : undefined;

  switch (event.node) {
    case "classify_intent":
      return {
        label: update.tool_name ? update.tool_name : "no tool",
        tone: "info",
        detail: update.intent_reasoning,
        meta: typeof update.tokens_used === "number" ? `${update.tokens_used} tok` : undefined,
      };
    case "policy_gate": {
      const decision = update.policy_decision ?? "unknown";
      const tone: Tone =
        decision === "execute" ? "up" : decision === "chat" ? "info" : decision === "clarify" ? "warn" : "down";
      return {
        label: `policy_decision: ${decision}`,
        tone,
        detail: update.error,
        meta: update.missing_arguments?.length ? `missing ${update.missing_arguments.join(", ")}` : undefined,
      };
    }
    case "execute_tool": {
      const outcome = update.execution_outcome ?? "unknown";
      const tone: Tone =
        outcome === "success"
          ? "up"
          : outcome === "validation_error"
            ? "warn"
            : outcome === "rate_limited"
              ? "warn"
              : "down";
      return {
        label: `outcome: ${outcome}`,
        tone,
        detail: update.error,
        meta: outcome === "validation_error" ? "retrying with corrections" : retries,
      };
    }
    case "clarify":
      return { label: "clarify", tone: "warn", detail: update.tool_result, meta: retries };
    case "generate_chat_response":
      return {
        label: "chat",
        tone: "info",
        detail: update.tool_result,
        meta: "conversational reply",
      };
    case "fail_state":
      return { label: "fail_state", tone: "down", detail: update.error, meta: retries };
    case "error":
      return { label: "graph error", tone: "down", detail: update.error };
    case "done":
      return {
        label: "done",
        tone: update.execution_outcome === "fail" ? "down" : "muted",
        meta: retries,
      };
    default:
      return { label: event.node, tone: "muted", detail: update.error };
  }
}

interface TrajectoryTimelineProps {
  events: TrajectoryEvent[];
  busy: boolean;
}

export default function TrajectoryTimeline({ events, busy }: TrajectoryTimelineProps) {
  return (
    <div className="flex min-h-0 flex-col border-t border-edge" style={{ flexBasis: "42%" }}>
      <div className="flex items-center justify-between border-b border-edge px-3 py-2">
        <span className="label-caps">Trajectory</span>
        <span className="text-[10px] text-muted">{events.length} node events</span>
      </div>

      <div className="min-h-0 flex-1 overflow-y-auto px-3 py-2">
        {events.length === 0 && !busy && (
          <p className="text-muted">Send a message to trace the graph.</p>
        )}

        <ol className="relative space-y-2 border-l border-edge pl-4">
          {events.map((event) => {
            const badge = describeEvent(event);
            return (
              <li key={`${event.node}-${event.data.seq}`} className="relative">
                <span
                  className={`absolute -left-[21px] top-1.5 h-2 w-2 rounded-full ${DOT_CLASS[badge.tone]}`}
                />
                <div className="flex flex-wrap items-center gap-1.5">
                  <span className="text-ink">{event.node}</span>
                  <span
                    className={`rounded border px-1.5 py-px text-[10px] uppercase tracking-wider ${TONE_CLASS[badge.tone]}`}
                  >
                    {badge.label}
                  </span>
                  <span className="ml-auto text-[10px] text-muted tabular">
                    #{event.data.seq} · {event.data.elapsed_ms.toFixed(1)} ms
                    {badge.meta ? ` · ${badge.meta}` : ""}
                  </span>
                </div>
                {badge.detail && (
                  <p className="mt-0.5 line-clamp-2 break-words text-[11px] text-muted-bright">
                    {badge.detail}
                  </p>
                )}
              </li>
            );
          })}
          {busy && (
            <li className="relative">
              <span className="absolute -left-[21px] top-1.5 h-2 w-2 animate-pulse rounded-full bg-accent" />
              <span className="text-[11px] text-accent">awaiting next node…</span>
            </li>
          )}
        </ol>
      </div>
    </div>
  );
}
