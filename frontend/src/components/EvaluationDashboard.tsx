import type { EvaluationReport } from "../types";

interface EvaluationDashboardProps {
  report: EvaluationReport | null;
  running: boolean;
  error: string | null;
  caseCount: number;
  onRun: () => void;
}

function accuracyTone(accuracy: number): string {
  if (accuracy >= 0.9) return "text-up";
  if (accuracy >= 0.75) return "text-warn";
  return "text-down";
}

function mismatchTags(failure: EvaluationReport["failures"][number]): string[] {
  const tags: string[] = [];
  if (!failure.tool_match) tags.push("tool");
  if (!failure.args_match) tags.push("args");
  if (!failure.status_match) tags.push("status");
  return tags;
}

export default function EvaluationDashboard({
  report,
  running,
  error,
  caseCount,
  onRun,
}: EvaluationDashboardProps) {
  return (
    <div className="panel flex h-full min-h-0 flex-col">
      <div className="flex flex-wrap items-center gap-3 border-b border-edge px-3 py-2">
        <span className="label-caps">Evaluation · golden set</span>
        <span className="text-[10px] text-muted">{caseCount} labelled cases</span>
        {report && (
          <span className="text-[10px] text-muted">
            run {new Date(report.generated_at).toLocaleTimeString()} · {report.duration_ms.toFixed(0)} ms
          </span>
        )}
        <button
          type="button"
          onClick={onRun}
          disabled={running}
          className="ml-auto border border-accent/50 bg-accent/10 px-3 py-1 text-[11px] uppercase tracking-widest text-accent transition-colors hover:bg-accent/20 disabled:cursor-not-allowed disabled:opacity-40"
        >
          {running ? "running golden set…" : "run golden set"}
        </button>
      </div>

      {error && (
        <div className="border-b border-down/40 bg-down/10 px-3 py-2 text-[11px] text-down">{error}</div>
      )}

      {!report && !running && (
        <div className="flex flex-1 items-center justify-center px-6 text-center">
          <p className="max-w-2xl text-muted">
            Measures tool-selection accuracy on 30 labelled prompts instead of vibes: each case records the
            expected tool, the expected arguments and the expected outcome. Run it to get accuracy, a
            confusion matrix and the failing prompts with the model's reasoning.
          </p>
        </div>
      )}

      {report && (
        <div className="grid min-h-0 flex-1 grid-cols-[180px_minmax(0,1fr)_minmax(0,1.15fr)] gap-0 divide-x divide-edge">
          {/* Accuracy */}
          <div className="flex flex-col justify-center gap-2 px-3 py-2">
            <div className={`tabular text-4xl leading-none ${accuracyTone(report.accuracy)}`}>
              {(report.accuracy * 100).toFixed(1)}%
            </div>
            <div className="text-[11px] text-muted">
              {report.passed}/{report.total} passed
            </div>
            <dl className="mt-1 space-y-1 text-[11px]">
              <div className="flex justify-between">
                <dt className="text-muted">tool</dt>
                <dd className="tabular text-ink">{(report.tool_accuracy * 100).toFixed(1)}%</dd>
              </div>
              <div className="flex justify-between">
                <dt className="text-muted">args</dt>
                <dd className="tabular text-ink">{(report.argument_accuracy * 100).toFixed(1)}%</dd>
              </div>
              <div className="flex justify-between">
                <dt className="text-muted">status</dt>
                <dd className="tabular text-ink">{(report.status_accuracy * 100).toFixed(1)}%</dd>
              </div>
              <div className="flex justify-between">
                <dt className="text-muted">failures</dt>
                <dd className={`tabular ${report.failures.length > 0 ? "text-down" : "text-up"}`}>
                  {report.failures.length}
                </dd>
              </div>
            </dl>
          </div>

          {/* Confusion matrix */}
          <div className="min-h-0 overflow-auto px-3 py-2">
            <div className="label-caps mb-1">confusion matrix · expected ↓ / actual →</div>
            <table className="border-collapse text-[9px]">
              <thead>
                <tr>
                  <th />
                  {report.confusion_matrix.labels.map((label) => (
                    <th key={label} className="px-1 pb-1 text-left font-normal text-muted">
                      <span className="block max-w-[64px] truncate" title={label}>
                        {label}
                      </span>
                    </th>
                  ))}
                </tr>
              </thead>
              <tbody>
                {report.confusion_matrix.matrix.map((row, rowIndex) => {
                  const rowLabel = report.confusion_matrix.labels[rowIndex] ?? "";
                  return (
                    <tr key={rowLabel}>
                      <th className="max-w-[80px] truncate px-1 text-right font-normal text-muted" title={rowLabel}>
                        {rowLabel}
                      </th>
                      {row.map((value, columnIndex) => {
                        const diagonal = rowIndex === columnIndex;
                        const classes =
                          value === 0
                            ? "text-muted/40"
                            : diagonal
                              ? "bg-up/20 text-up"
                              : "bg-down/20 text-down";
                        return (
                          <td
                            key={`${rowIndex}-${columnIndex}`}
                            className={`tabular border border-edge-soft px-1.5 py-0.5 text-center ${classes}`}
                          >
                            {value}
                          </td>
                        );
                      })}
                    </tr>
                  );
                })}
              </tbody>
            </table>
            <p className="mt-1 text-[10px] text-muted">
              diagonal = correct · off-diagonal cells are misroutes
            </p>
          </div>

          {/* Failures */}
          <div className="min-h-0 overflow-auto px-3 py-2">
            <div className="label-caps mb-1">failing prompts · {report.failures.length}</div>
            {report.failures.length === 0 ? (
              <p className="text-[11px] text-up">No failures. Every case matched tool, arguments and outcome.</p>
            ) : (
              <ul className="space-y-2">
                {report.failures.map((failure) => (
                  <li key={failure.id} className="border border-edge-soft bg-void/50 p-1.5">
                    <div className="flex flex-wrap items-center gap-1.5">
                      <span className="text-[10px] text-muted">#{failure.id}</span>
                      <span className="break-words text-[11px] text-ink">{failure.prompt}</span>
                      {mismatchTags(failure).map((tag) => (
                        <span
                          key={tag}
                          className="rounded border border-down/40 bg-down/10 px-1 text-[9px] uppercase text-down"
                        >
                          {tag}
                        </span>
                      ))}
                      {failure.retry_count > 0 && (
                        <span className="rounded border border-warn/40 bg-warn/10 px-1 text-[9px] uppercase text-warn">
                          {failure.retry_count} retry
                        </span>
                      )}
                    </div>
                    <div className="mt-0.5 text-[10px] text-muted">
                      expected <span className="text-muted-bright">{failure.expected_tool}</span> · got{" "}
                      <span className="text-down">{failure.actual_tool}</span> (
                      {failure.actual_status})
                      {Object.keys(failure.expected_args).length > 0 && (
                        <span>
                          {" "}
                          · args {JSON.stringify(failure.expected_args)} vs{" "}
                          {JSON.stringify(failure.actual_args)}
                        </span>
                      )}
                    </div>
                    {failure.reasoning && (
                      <div className="mt-0.5 text-[10px] italic text-muted-bright">
                        reasoning: {failure.reasoning}
                      </div>
                    )}
                  </li>
                ))}
              </ul>
            )}
          </div>
        </div>
      )}
    </div>
  );
}
