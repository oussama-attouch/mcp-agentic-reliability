import type { ToolCallRecord } from "../types";

const STATUS_STYLE: Record<string, string> = {
  success: "border-up/40 bg-up/10 text-up",
  not_found: "border-down/40 bg-down/10 text-down",
  validation_error: "border-warn/40 bg-warn/10 text-warn",
  rate_limited: "border-warn/40 bg-warn/10 text-warn",
  error: "border-down/40 bg-down/10 text-down",
};

interface ToolInspectorProps {
  calls: ToolCallRecord[];
  busy: boolean;
}

export default function ToolInspector({ calls, busy }: ToolInspectorProps) {
  return (
    <div className="flex h-full min-h-0 flex-col">
      <div className="flex items-center justify-between border-b border-edge px-3 py-2">
        <span className="label-caps">Tool inspector</span>
        <span className="text-[10px] text-muted">{calls.length} call(s)</span>
      </div>

      <div className="min-h-0 flex-1 space-y-3 overflow-y-auto px-3 py-3">
        {calls.length === 0 && (
          <p className="text-muted">
            {busy ? "Waiting for the first tools/call…" : "No tool calls in the current turn."}
          </p>
        )}

        {calls.map((call, index) => {
          const style = STATUS_STYLE[call.status] ?? "border-edge bg-panel-2 text-muted";
          return (
            <article key={`${call.tool}-${index}`} className="panel overflow-hidden">
              <header className="flex flex-wrap items-center gap-2 border-b border-edge-soft px-2 py-1.5">
                <span className="text-ink">{call.tool}</span>
                <span
                  className={`rounded border px-1.5 py-px text-[10px] uppercase tracking-wider ${style}`}
                >
                  {call.status}
                </span>
                <span className="ml-auto text-[10px] text-muted tabular">
                  {call.error_code !== null ? `JSON-RPC ${call.error_code}` : "JSON-RPC 0"}
                  {call.row_count !== null ? ` · ${call.row_count} rows` : ""}
                </span>
              </header>

              <div className="space-y-2 px-2 py-2">
                <div className="flex items-baseline justify-between">
                  <span className="label-caps">latency</span>
                  <span className="tabular text-ink">{call.latency_ms.toFixed(2)} ms</span>
                </div>

                <div>
                  <div className="label-caps mb-0.5">arguments</div>
                  <pre className="max-h-32 overflow-auto border border-edge-soft bg-void p-1.5 text-[11px] leading-relaxed text-muted-bright">
                    {JSON.stringify(call.arguments, null, 2)}
                  </pre>
                </div>

                {call.message && (
                  <p className={`text-[11px] ${call.status === "success" ? "text-muted" : "text-down"}`}>
                    {call.message}
                  </p>
                )}

                <details className="group">
                  <summary className="cursor-pointer list-none text-[10px] uppercase tracking-widest text-muted hover:text-accent">
                    ▸ result
                  </summary>
                  <pre className="mt-1 max-h-64 overflow-auto border border-edge-soft bg-void p-1.5 text-[11px] leading-relaxed text-muted-bright">
                    {call.result_text || "(empty)"}
                  </pre>
                </details>
              </div>
            </article>
          );
        })}
      </div>
    </div>
  );
}
