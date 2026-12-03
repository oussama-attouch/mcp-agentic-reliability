/** Thin typed client for the FastAPI wrapper (proxied to :8001 by Vite). */

import type {
  ChatResponse,
  EvaluationReport,
  HealthResponse,
  TrajectoryEvent,
  TurnState,
  ToolCallRecord,
  ToolsResponse,
  GoldenCase,
} from "./types";

const BASE = "/api";

export class ApiError extends Error {
  readonly status: number;

  constructor(status: number, message: string) {
    super(message);
    this.name = "ApiError";
    this.status = status;
  }
}

function describeDetail(body: unknown): string | null {
  if (!body || typeof body !== "object") return null;
  const detail = (body as { detail?: unknown }).detail;
  if (typeof detail === "string") return detail;
  if (detail && typeof detail === "object") {
    const message = (detail as { message?: unknown }).message;
    if (typeof message === "string") return message;
    const error = (detail as { error?: unknown }).error;
    if (typeof error === "string") return error;
  }
  return null;
}

async function request<T>(path: string, init?: RequestInit): Promise<T> {
  const response = await fetch(`${BASE}${path}`, {
    ...init,
    headers: { "Content-Type": "application/json", ...(init?.headers ?? {}) },
  });
  if (!response.ok) {
    let body: unknown = null;
    try {
      body = await response.json();
    } catch {
      /* non-JSON error body */
    }
    throw new ApiError(response.status, describeDetail(body) ?? `HTTP ${response.status}`);
  }
  return (await response.json()) as T;
}

export const getHealth = (): Promise<HealthResponse> => request<HealthResponse>("/health");

export const getTools = (): Promise<ToolsResponse> => request<ToolsResponse>("/tools");

export const getGoldenSet = (): Promise<{ total: number; cases: GoldenCase[] }> =>
  request<{ total: number; cases: GoldenCase[] }>("/golden-set");

export const postChat = (message: string): Promise<ChatResponse> =>
  request<ChatResponse>("/chat", { method: "POST", body: JSON.stringify({ message }) });

export const postEvaluate = (limit?: number): Promise<EvaluationReport> =>
  request<EvaluationReport>("/evaluate", {
    method: "POST",
    body: JSON.stringify(limit ? { limit } : {}),
  });

/** Terminal SSE frame produced by `GET /api/chat/stream`. */
export interface StreamDonePayload {
  message: string;
  state: TurnState;
  tool_calls: ToolCallRecord[];
  elapsed_ms: number;
}

export interface StreamHandlers {
  onEvent: (event: TrajectoryEvent) => void;
  onDone: (payload: StreamDonePayload) => void;
  onError: (message: string) => void;
}

/**
 * Subscribe to the SSE trajectory stream. Returns a disposer.
 *
 * EventSource is used deliberately: it reconnects, needs no polyfill, and the
 * endpoint is a plain GET (the backend closes the stream after the `done` frame).
 */
export function streamChat(message: string, handlers: StreamHandlers): () => void {
  const source = new EventSource(`${BASE}/chat/stream?message=${encodeURIComponent(message)}`);
  let finished = false;

  source.onmessage = (event: MessageEvent<string>) => {
    let parsed: { node?: string; data?: unknown };
    try {
      parsed = JSON.parse(event.data) as { node?: string; data?: unknown };
    } catch {
      return;
    }
    if (!parsed.node || !parsed.data) return;

    if (parsed.node === "done") {
      finished = true;
      handlers.onDone(parsed.data as StreamDonePayload);
      source.close();
      return;
    }
    if (parsed.node === "error") {
      const data = parsed.data as { message?: string };
      handlers.onError(data.message ?? "The stream reported an error.");
      return;
    }
    handlers.onEvent(parsed as TrajectoryEvent);
  };

  source.onerror = () => {
    if (!finished) {
      handlers.onError("Lost the SSE connection to the control-panel API.");
    }
    source.close();
  };

  return () => source.close();
}
