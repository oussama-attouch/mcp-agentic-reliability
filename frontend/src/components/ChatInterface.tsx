import { useEffect, useRef, useState } from "react";

export interface ChatMessageView {
  role: "user" | "assistant";
  content: string;
  tone?: "normal" | "error" | "muted";
}

interface ChatInterfaceProps {
  messages: ChatMessageView[];
  busy: boolean;
  useStream: boolean;
  onToggleStream: () => void;
  onSend: (message: string) => void;
}

export default function ChatInterface({
  messages,
  busy,
  useStream,
  onToggleStream,
  onSend,
}: ChatInterfaceProps) {
  const [draft, setDraft] = useState("");
  const scrollRef = useRef<HTMLDivElement | null>(null);

  useEffect(() => {
    const node = scrollRef.current;
    if (node) node.scrollTop = node.scrollHeight;
  }, [messages.length, busy]);

  const submit = () => {
    const value = draft.trim();
    if (!value || busy) return;
    onSend(value);
    setDraft("");
  };

  return (
    <div className="flex min-h-0 flex-1 flex-col">
      <div className="flex items-center justify-between border-b border-edge px-3 py-2">
        <span className="label-caps">Chat · control plane</span>
        <button
          type="button"
          onClick={onToggleStream}
          className={`rounded border px-2 py-0.5 text-[10px] uppercase tracking-widest transition-colors ${
            useStream
              ? "border-accent/50 bg-accent/10 text-accent"
              : "border-edge bg-panel-2 text-muted hover:text-ink"
          }`}
          title="Toggle Server-Sent Events trajectory streaming"
        >
          {useStream ? "sse live" : "sse off"}
        </button>
      </div>

      <div ref={scrollRef} className="min-h-0 flex-1 space-y-3 overflow-y-auto px-3 py-3">
        {messages.length === 0 && (
          <p className="text-muted">
            Ask the analytics router something, e.g.
            <span className="text-ink"> “Show me the orders for user 1 with limit 5”</span> or
            <span className="text-ink"> “Show me the orders for user 999”</span>.
          </p>
        )}
        {messages.map((message, index) => (
          <div key={`${message.role}-${index}`} className="space-y-1">
            <div className="label-caps">{message.role === "user" ? "you" : "router"}</div>
            <div
              className={`whitespace-pre-wrap break-words border-l-2 pl-2 ${
                message.tone === "error"
                  ? "border-down/60 text-down"
                  : message.tone === "muted"
                    ? "border-edge text-muted"
                    : message.role === "user"
                      ? "border-accent/50 text-ink"
                      : "border-edge text-muted-bright"
              }`}
            >
              {message.content}
            </div>
          </div>
        ))}
        {busy && <div className="animate-pulse text-accent">▌ routing…</div>}
      </div>

      <form
        className="border-t border-edge p-2"
        onSubmit={(event) => {
          event.preventDefault();
          submit();
        }}
      >
        <textarea
          value={draft}
          onChange={(event) => setDraft(event.target.value)}
          onKeyDown={(event) => {
            if (event.key === "Enter" && !event.shiftKey) {
              event.preventDefault();
              submit();
            }
          }}
          rows={2}
          placeholder={busy ? "waiting for the router…" : "message  (Enter to send, Shift+Enter for newline)"}
          disabled={busy}
          className="w-full resize-none border border-edge bg-void px-2 py-1.5 text-ink placeholder:text-muted/70 focus:border-accent/60 focus:outline-none disabled:opacity-60"
        />
        <div className="mt-1.5 flex items-center justify-between">
          <span className="text-[10px] text-muted">
            deterministic policy gate · retry cap enforced
          </span>
          <button
            type="submit"
            disabled={busy || draft.trim().length === 0}
            className="border border-accent/50 bg-accent/10 px-3 py-1 text-[11px] uppercase tracking-widest text-accent transition-colors hover:bg-accent/20 disabled:cursor-not-allowed disabled:opacity-40"
          >
            {busy ? "running" : "send"}
          </button>
        </div>
      </form>
    </div>
  );
}
