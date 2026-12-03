/** Wire types shared with the FastAPI wrapper (router/api.py). */

export type JsonRecord = Record<string, unknown>;

export interface HealthResponse {
  status: "ok" | "degraded";
  version: string;
  mcp: { url: string; connected: boolean; tools: number };
  llm: { provider: string; model: string; ready: boolean; error: string | null };
  guardrails: { max_retries: number; recursion_limit: number };
  budget: { max_tokens: number };
}

export interface ToolInfo {
  name: string;
  description: string;
  required: string[];
  input_schema: JsonRecord;
}

export interface ToolsResponse {
  server: { url: string; connected: boolean };
  tools: ToolInfo[];
}

/** The state delta a single node returned (sanitised server-side). */
export interface TrajectoryUpdate {
  tool_name?: string;
  tool_args?: JsonRecord;
  tool_result?: string;
  retry_count?: number;
  error?: string;
  tokens_used?: number;
  policy_decision?: string;
  missing_arguments?: string[];
  execution_outcome?: string;
  intent_reasoning?: string;
  messages_added?: number;
}

export interface TrajectoryEvent {
  node: string;
  data: { seq: number; elapsed_ms: number; update: TrajectoryUpdate };
}

export type ToolCallStatus =
  | "success"
  | "not_found"
  | "validation_error"
  | "rate_limited"
  | "error";

export interface ToolCallRecord {
  tool: string;
  arguments: JsonRecord;
  status: ToolCallStatus | string;
  latency_ms: number;
  error_code: number | null;
  message: string;
  row_count: number | null;
  result_text: string;
}

export interface TurnState {
  tool_name?: string;
  tool_args?: JsonRecord;
  tool_result?: string;
  retry_count?: number;
  error?: string;
  tokens_used?: number;
  policy_decision?: string;
  missing_arguments?: string[];
  execution_outcome?: string;
  intent_reasoning?: string;
}

export interface Usage {
  tokens_used: number;
  token_budget: number;
  retry_count: number;
}

export interface ChatResponse {
  message: string;
  trajectory: TrajectoryEvent[];
  tool_calls: ToolCallRecord[];
  state: TurnState;
  usage: Usage;
  latency_ms: number;
}

export interface GoldenCase {
  id: string;
  prompt: string;
  expected_tool: string;
  expected_args: JsonRecord;
  expected_status: string | null;
  notes: string;
}

export interface ConfusionMatrix {
  labels: string[];
  matrix: number[][];
}

export interface EvaluationFailure {
  id: string;
  prompt: string;
  expected_tool: string;
  actual_tool: string;
  expected_args: JsonRecord;
  actual_args: JsonRecord;
  expected_status: string | null;
  actual_status: string;
  tool_match: boolean;
  args_match: boolean;
  status_match: boolean;
  reasoning: string;
  error: string;
  retry_count: number;
  notes: string;
}

export interface EvaluationCaseRow {
  id: string;
  prompt: string;
  expected_tool: string;
  actual_tool: string;
  expected_status: string | null;
  actual_status: string;
  passed: boolean;
  retry_count: number;
  tokens_used: number;
  latency_ms: number;
  reasoning: string;
}

export interface EvaluationReport {
  passed: number;
  total: number;
  accuracy: number;
  tool_accuracy: number;
  argument_accuracy: number;
  status_accuracy: number;
  confusion_matrix: ConfusionMatrix;
  failures: EvaluationFailure[];
  cases?: EvaluationCaseRow[];
  duration_ms: number;
  generated_at: string;
  errors?: { id: string; prompt: string; error: string }[];
}

/** One user turn in the session, including a turn that is still streaming. */
export interface ChatTurn {
  id: string;
  userMessage: string;
  events: TrajectoryEvent[];
  response: ChatResponse | null;
  error: string | null;
  startedAt: number;
}
