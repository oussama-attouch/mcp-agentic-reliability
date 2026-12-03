"""LangGraph nodes: one probabilistic step and four deterministic ones.

Node inventory
--------------
``classify_intent``  (LLM)      maps the conversation to a tool + arguments
``policy_gate``      (pure)     decides execute / clarify / fail - **no LLM, no I/O**
``execute_tool``     (I/O)      calls the MCP server and translates the outcome
``clarify``          (pure)     asks the user for the missing arguments
``fail_state``       (pure)     terminal, deterministic failure message

The asymmetry is intentional: the only place a model is allowed to influence
control flow is ``classify_intent``, and even there its output is a constrained
Pydantic object. Everything downstream is rule-based and replayable.
"""

from __future__ import annotations

import json
import logging
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Final, Protocol

from langchain_core.messages import AIMessage, AnyMessage, SystemMessage
from langchain_core.runnables import Runnable
from pydantic import BaseModel, ValidationError

from mcp_client import MCPClient, ToolCallStatus
from state import (
    AgentState,
    ExecutionOutcome,
    IntentClassification,
    PolicyDecision,
    Route,
    ToolSpec,
)

logger = logging.getLogger("router.nodes")

__all__ = [
    "NODE_CHAT",
    "NODE_CLARIFY",
    "NODE_CLASSIFY",
    "NODE_EXECUTE",
    "NODE_FAIL",
    "NODE_GATE",
    "ChatReply",
    "ChatResponder",
    "IntentClassificationError",
    "IntentClassifier",
    "RouterNodes",
    "StructuredOutputLLM",
    "evaluate_policy",
    "render_tool_catalogue",
]

# Node names, imported by graph.py so wiring and implementation cannot drift.
NODE_CLASSIFY: Final[str] = "classify_intent"
NODE_GATE: Final[str] = "policy_gate"
NODE_EXECUTE: Final[str] = "execute_tool"
NODE_CLARIFY: Final[str] = "clarify"
NODE_FAIL: Final[str] = "fail_state"
NODE_CHAT: Final[str] = "generate_chat_response"

#: Hard cap on the argument payload an LLM may hand to a tool (abuse guard).
MAX_ARGUMENT_BYTES: Final[int] = 2_048
#: How many previous messages the classifier sees (keeps prompts bounded).
MAX_HISTORY_MESSAGES: Final[int] = 10


class IntentClassificationError(RuntimeError):
    """The LLM could not produce a usable ``IntentClassification``.

    ``tokens_used`` is carried so failed calls are still billed to the budget
    meter - a provider error costs the same tokens as a successful one.
    """

    def __init__(self, message: str, *, tokens_used: int = 0) -> None:
        super().__init__(message)
        self.tokens_used = tokens_used


class StructuredOutputLLM(Protocol):
    """The only LLM capability this router is allowed to use."""

    def with_structured_output(self, schema: type[BaseModel], **kwargs: Any) -> Runnable[Any, Any]:
        ...


# ---------------------------------------------------------------------------
# Prompt construction
# ---------------------------------------------------------------------------
CLASSIFIER_SYSTEM_PROMPT: Final[str] = """You are the intent classifier of a \
deterministic analytics router. You do not answer questions: you select ONE route and \
its arguments, and a Python policy gate decides what happens next.

Available tools (read live from the MCP server):
{catalogue}

Rules:
1. Return exactly one `tool_name` from the list above, "chat", or "none".
2. Use "chat" for greetings ("hi", "hello", "thanks"), small talk, and questions about
   your own capabilities ("what can you do?", "how do I use this?"). Do not pick a tool
   for these.
3. Use "none" for anything out of scope, unanswerable, or unsafe - e.g. weather, general
   knowledge, or requests to delete/modify data that no tool supports. Never map those
   onto a real tool.
4. If the user clearly wants a tool but omitted a required argument, still return that
   tool with the arguments you do have. Do NOT use "chat" or "none" for this case: the
   policy gate detects the missing argument and asks the user for it.
5. Arguments must use the exact parameter names and types from the tool's schema.
6. Omit every argument the user did not state. Never invent user ids, order ids or amounts.
7. Pass user-supplied values through unchanged - do not clamp them. The server validates
   arguments; if it rejects them you will receive TOOL_FEEDBACK and one chance to correct them.
8. Keep `reasoning` to one short sentence.

Do not add commentary, SQL or explanations outside the structured output."""


def render_tool_catalogue(tool_specs: Mapping[str, ToolSpec]) -> str:
    """Render the server's tool schemas as a deterministic prompt block."""
    lines: list[str] = []
    for name, spec in sorted(tool_specs.items()):
        properties = spec.input_schema.get("properties", {})
        optional = [key for key in properties if key not in spec.required_arguments]
        required = list(spec.required_arguments) or ["none"]
        lines.append(
            f"- {name}: {spec.description}\n"
            f"    required: {', '.join(required)} | optional: {', '.join(optional) or 'none'}"
        )
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Node 1 - probabilistic, but schema-constrained
# ---------------------------------------------------------------------------
@dataclass(frozen=True, slots=True)
class ClassificationResult:
    """One classifier round trip: the intent plus what it cost."""

    intent: IntentClassification
    tokens_used: int = 0
    latency_ms: float = 0.0


def _usage_tokens(raw: Any) -> int:
    """Total tokens from a LangChain message's ``usage_metadata`` (0 when absent)."""
    usage = getattr(raw, "usage_metadata", None)
    if not isinstance(usage, Mapping):
        return 0
    total = usage.get("total_tokens")
    if isinstance(total, int):
        return total
    prompt_tokens = usage.get("input_tokens")
    completion_tokens = usage.get("output_tokens")
    if isinstance(prompt_tokens, int) or isinstance(completion_tokens, int):
        return int(prompt_tokens or 0) + int(completion_tokens or 0)
    return 0


class IntentClassifier:
    """Wraps an LLM with ``with_structured_output(IntentClassification)``.

    ``include_raw=True`` keeps the underlying ``AIMessage`` alongside the parsed
    model, which is the only way to read ``usage_metadata`` when structured
    output is enabled - that is where the control panel's token meter comes from.

    Any provider failure (bad key, timeout, unparseable output) is converted into
    :class:`IntentClassificationError`, which the graph turns into a deterministic
    failure instead of an exception escaping the graph.
    """

    def __init__(
        self,
        llm: StructuredOutputLLM,
        tool_specs: Mapping[str, ToolSpec],
        *,
        max_history_messages: int = MAX_HISTORY_MESSAGES,
    ) -> None:
        self._llm = llm
        # include_raw=True: {"raw": AIMessage, "parsed": IntentClassification, ...}
        self._structured: Runnable[Any, Any] = llm.with_structured_output(
            IntentClassification, include_raw=True
        )
        self._system_prompt = CLASSIFIER_SYSTEM_PROMPT.format(
            catalogue=render_tool_catalogue(tool_specs)
        )
        self._max_history = max(1, max_history_messages)

    @property
    def llm(self) -> StructuredOutputLLM:
        """The underlying chat model, reused by :class:`ChatResponder`."""
        return self._llm

    async def classify(self, messages: Sequence[AnyMessage]) -> ClassificationResult:
        history = list(messages)[-self._max_history :]
        prompt: list[AnyMessage] = [SystemMessage(content=self._system_prompt), *history]
        started = time.perf_counter()
        try:
            raw = await self._structured.ainvoke(prompt)
        except Exception as exc:  # noqa: BLE001 - provider and parsing failures both land here
            raise IntentClassificationError(
                f"The intent classifier failed ({type(exc).__name__}): {exc}"
            ) from exc
        latency_ms = (time.perf_counter() - started) * 1_000.0

        parsed, raw_message = _split_structured_result(raw)
        tokens = _usage_tokens(raw_message)
        if isinstance(parsed, IntentClassification):
            return ClassificationResult(intent=parsed, tokens_used=tokens, latency_ms=latency_ms)
        if isinstance(parsed, Mapping):
            try:
                intent = IntentClassification.model_validate(parsed)
            except ValidationError as exc:
                raise IntentClassificationError(
                    f"The classifier returned an invalid intent: {exc}", tokens_used=tokens
                ) from exc
            return ClassificationResult(intent=intent, tokens_used=tokens, latency_ms=latency_ms)
        raise IntentClassificationError(
            f"The classifier returned {type(parsed).__name__}, expected IntentClassification.",
            tokens_used=tokens,
        )


def _split_structured_result(raw: Any) -> tuple[Any, Any]:
    """Normalise ``include_raw`` output (and tolerate plain-model fakes)."""
    if isinstance(raw, Mapping) and "parsed" in raw:
        return raw.get("parsed"), raw.get("raw")
    if isinstance(raw, Mapping) and "raw" in raw:
        return None, raw.get("raw")
    return raw, None


# ---------------------------------------------------------------------------
# Node 1b - conversational responder (chat route only)
# ---------------------------------------------------------------------------
CHAT_SYSTEM_PROMPT: Final[str] = """You are the friendly front desk of the Agentic \
Reliability System, a read-only analytics router. You cannot run queries yourself; a \
controller at the Python layer does that when the user asks a data question.

Available tools (read live from the MCP server):
{catalogue}

Rules:
- Greetings, thanks and small talk: reply warmly in one or two sentences, then offer help.
- "What can you do?" / capability questions: list every available tool above with a
  one-line description each, and give one example question the user could ask.
- Never invent data, ids, revenue figures or query results, and never claim you ran a
  query. If the user wants data, invite them to ask a concrete question.
- Writes and deletes are out of scope: say so plainly and briefly.
- Keep the answer under 120 words, plain text, no tables."""


@dataclass(frozen=True, slots=True)
class ChatReply:
    """One conversational reply plus the tokens it cost."""

    text: str
    tokens_used: int = 0


def _fallback_chat_reply(tool_specs: Mapping[str, ToolSpec]) -> str:
    """Deterministic reply used when the provider is unavailable."""
    lines = []
    for name, spec in sorted(tool_specs.items()):
        summary = spec.description.split(". ")[0].rstrip(".") or "query data"
        lines.append(f"- {name}: {summary}.")
    listing = "\n".join(lines) if lines else "- (no tools reported by the server)"
    return (
        "Hi! I'm the analytics assistant for the Agentic Reliability System. "
        "I can answer questions with these read-only tools:\n"
        f"{listing}\n"
        'Try: "Show me the orders for user 1" or "Revenue by region".'
    )


class ChatResponder:
    """Generates the free-form reply for the ``chat`` route.

    This is the only unconstrained LLM output in the system: it never touches a
    tool, never writes state used for routing, and degrades to a deterministic
    canned reply if the provider fails. Conversation stays friendly; the control
    plane stays deterministic.
    """

    def __init__(self, llm: StructuredOutputLLM, tool_specs: Mapping[str, ToolSpec]) -> None:
        self._llm = llm
        self._system_prompt = CHAT_SYSTEM_PROMPT.format(catalogue=render_tool_catalogue(tool_specs))
        self._fallback = _fallback_chat_reply(tool_specs)

    @property
    def fallback(self) -> str:
        return self._fallback

    async def respond(self, messages: Sequence[AnyMessage]) -> ChatReply:
        history = list(messages)[-MAX_HISTORY_MESSAGES:]
        prompt: list[AnyMessage] = [SystemMessage(content=self._system_prompt), *history]
        try:
            raw = await self._llm.ainvoke(prompt)  # type: ignore[attr-defined]
        except Exception as exc:  # noqa: BLE001 - chat must never break the turn
            logger.warning("Chat responder failed (%s); using deterministic fallback", exc)
            return ChatReply(text=self._fallback)

        tokens = _usage_tokens(raw)
        text = raw if isinstance(raw, str) else str(getattr(raw, "content", "") or "")
        text = text.strip()
        if not text:
            logger.warning("Chat responder returned an empty message; using fallback")
            return ChatReply(text=self._fallback, tokens_used=tokens)
        return ChatReply(text=text, tokens_used=tokens)


# ---------------------------------------------------------------------------
# Node 2 - deterministic policy gate (pure function, no I/O)
# ---------------------------------------------------------------------------
def evaluate_policy(
    *,
    tool_name: str,
    tool_args: Mapping[str, Any],
    retry_count: int,
    classifier_error: str,
    tool_specs: Mapping[str, ToolSpec],
    max_retries: int,
    max_argument_bytes: int = MAX_ARGUMENT_BYTES,
) -> PolicyDecision:
    """Decide the next hop for one turn. Pure: same input, same output, always.

    Order matters - the hard safety caps are evaluated before any informational
    check, so a runaway loop can never be rescued by a later condition.
    """
    # (a) hard retry cap - the anti-infinite-self-healing guard
    if retry_count > max_retries:
        return PolicyDecision(
            route=Route.FAIL,
            reason="retry_cap",
            error=(
                f"I stopped after {retry_count} failed attempts (limit: {max_retries}). "
                "The tool kept rejecting the generated arguments, so I will not keep retrying."
            ),
        )

    # (b) the classifier itself failed - deterministic failure, no LLM retry
    if classifier_error:
        return PolicyDecision(route=Route.FAIL, reason="classification_error", error=classifier_error)

    # (c) non-tool conversation (greeting / help / small talk) -> chat node.
    #     Allowed unconditionally: it cannot touch data, so there is nothing to guard.
    if tool_name == Route.CHAT.value:
        return PolicyDecision(route=Route.CHAT, reason="ok")

    # (d) tool must be one the server actually exposes
    spec = tool_specs.get(tool_name)
    if spec is None:
        if tool_name in ("", "none"):
            message = (
                "I can only answer questions about orders, revenue, or inventory. "
                "Nothing in that request maps to an available analytics tool."
            )
        else:
            message = (
                f"The selected tool '{tool_name}' is not available on the analytics server. "
                f"Available tools: {', '.join(sorted(tool_specs)) or 'none'}."
            )
        return PolicyDecision(
            route=Route.FAIL,
            reason="invalid_tool",
            error=message,
            missing_arguments=(),
        )

    # (e) argument payload must be a bounded mapping
    if not isinstance(tool_args, Mapping):
        return PolicyDecision(
            route=Route.FAIL,
            reason="invalid_arguments_type",
            error="The router produced arguments that are not key/value pairs; refusing to call the tool.",
        )
    try:
        serialized_size = len(json.dumps(dict(tool_args), default=str).encode("utf-8"))
    except (TypeError, ValueError):
        return PolicyDecision(
            route=Route.FAIL,
            reason="invalid_arguments_payload",
            error="The router produced arguments that cannot be serialised as JSON.",
        )
    if serialized_size > max_argument_bytes:
        return PolicyDecision(
            route=Route.FAIL,
            reason="arguments_too_large",
            error=(
                f"The generated arguments are {serialized_size} bytes, above the "
                f"{max_argument_bytes}-byte limit. Refusing to forward them."
            ),
        )

    # (f) required arguments must be present before we spend a network call
    missing = tuple(
        name for name in spec.required_arguments if name not in tool_args or tool_args[name] is None
    )
    if missing:
        return PolicyDecision(
            route=Route.CLARIFY,
            reason="missing_arguments",
            missing_arguments=missing,
        )

    return PolicyDecision(route=Route.EXECUTE, reason="ok")


# ---------------------------------------------------------------------------
# Router nodes
# ---------------------------------------------------------------------------
class RouterNodes:
    """The five nodes plus the pure gate they share.

    Dependencies are injected (classifier, client, catalogue, caps), so the graph
    can be built with a scripted LLM in tests and a real one in production
    without changing a single edge.
    """

    def __init__(
        self,
        *,
        classifier: IntentClassifier,
        client: MCPClient,
        tool_specs: Mapping[str, ToolSpec],
        max_retries: int = 3,
        max_argument_bytes: int = MAX_ARGUMENT_BYTES,
        chat_responder: ChatResponder | None = None,
    ) -> None:
        if max_retries < 0:
            raise ValueError("max_retries must be >= 0")
        self._classifier = classifier
        self._client = client
        self._tool_specs = dict(tool_specs)
        self._max_retries = max_retries
        self._max_argument_bytes = max_argument_bytes
        # Reuses the classifier's model; injectable for tests.
        self._chat = chat_responder or ChatResponder(classifier.llm, self._tool_specs)

    # -- Node 1 -------------------------------------------------------------
    async def classify_intent(self, state: AgentState) -> dict[str, Any]:
        """Ask the LLM for a tool + arguments, constrained to the server schema.

        Phase 3: this is the only place tokens are spent, so it is also the only
        place ``tokens_used`` is incremented (success **and** failure paths).
        """
        messages: list[AnyMessage] = list(state.get("messages", []))
        tokens_so_far = int(state.get("tokens_used", 0))
        try:
            result = await self._classifier.classify(messages)
        except IntentClassificationError as exc:
            logger.warning("Intent classification failed: %s", exc)
            return {
                "tool_name": "",
                "tool_args": {},
                "intent_reasoning": "",
                "error": str(exc),
                "execution_outcome": "",
                "tokens_used": tokens_so_far + exc.tokens_used,
            }

        intent = result.intent
        logger.info(
            "classified tool=%s args=%s reasoning=%r tokens=%d",
            intent.tool_name,
            intent.arguments,
            intent.reasoning,
            result.tokens_used,
        )
        return {
            "tool_name": intent.tool_name,
            "tool_args": dict(intent.arguments),
            "intent_reasoning": intent.reasoning,
            "error": "",
            "execution_outcome": "",
            "tokens_used": tokens_so_far + result.tokens_used,
        }

    # -- Node 2 -------------------------------------------------------------
    async def policy_gate(self, state: AgentState) -> dict[str, Any]:
        """Run the pure policy function and record its verdict in state."""
        decision = evaluate_policy(
            tool_name=str(state.get("tool_name", "")),
            tool_args=state.get("tool_args", {}),
            retry_count=int(state.get("retry_count", 0)),
            classifier_error=str(state.get("error", "")),
            tool_specs=self._tool_specs,
            max_retries=self._max_retries,
            max_argument_bytes=self._max_argument_bytes,
        )
        logger.info(
            "policy_gate -> %s (reason=%s, tool=%s, retry=%d/%d)",
            decision.route.value,
            decision.reason,
            state.get("tool_name", ""),
            int(state.get("retry_count", 0)),
            self._max_retries,
        )
        return {
            "policy_decision": decision.route.value,
            "error": decision.error,
            "missing_arguments": list(decision.missing_arguments),
        }

    # -- Node 3 -------------------------------------------------------------
    async def execute_tool(self, state: AgentState) -> dict[str, Any]:
        """Call the MCP tool and map its status onto the next hop."""
        tool_name = str(state.get("tool_name", ""))
        tool_args = dict(state.get("tool_args", {}))
        retry_count = int(state.get("retry_count", 0))

        result = await self._client.call_tool(tool_name, tool_args)
        logger.info("tool=%s -> %s", tool_name, result.describe())

        if result.status is ToolCallStatus.SUCCESS:
            payload = result.data if result.data is not None else {}
            return {
                "tool_result": json.dumps(payload, ensure_ascii=False, default=str),
                "execution_outcome": ExecutionOutcome.SUCCESS.value,
                "error": "",
            }

        if result.status is ToolCallStatus.NOT_FOUND:
            # Deterministic, terminal: a missing entity is a fact, not something to retry.
            message = (
                f"No matching records were found. {result.message} "
                "I have not retried this request because the identifier does not exist."
            )
            return {
                "tool_result": message,
                "execution_outcome": ExecutionOutcome.NOT_FOUND.value,
                "error": message,
            }

        if result.status is ToolCallStatus.VALIDATION_ERROR:
            # The only loop in the system: hand the rejection back to the LLM, once per retry.
            violations = result.details.get("violations", [])
            feedback = (
                f"TOOL_FEEDBACK: {tool_name} rejected the arguments with a validation error "
                f"(JSON-RPC {result.error_code}): {result.message} "
                f"violations={json.dumps(violations, ensure_ascii=False, default=str)}. "
                f"Attempt {retry_count + 1} of {self._max_retries}. "
                "Re-classify with corrected arguments that satisfy the tool schema."
            )
            return {
                "messages": [SystemMessage(content=feedback)],
                "retry_count": retry_count + 1,
                "execution_outcome": ExecutionOutcome.VALIDATION_ERROR.value,
                "error": result.message,
                "tool_result": "",
            }

        if result.status is ToolCallStatus.RATE_LIMITED:
            retry_after = result.details.get("retry_after_seconds")
            hint = f" Retry after {retry_after}s." if retry_after is not None else ""
            message = f"The analytics service is rate limited right now.{hint} {result.message}"
            return {
                "tool_result": message,
                "execution_outcome": ExecutionOutcome.RATE_LIMITED.value,
                "error": message,
            }

        message = f"The analytics service failed and I could not complete the request. {result.message}"
        return {
            "tool_result": message,
            "execution_outcome": ExecutionOutcome.ERROR.value,
            "error": message,
        }

    # -- terminal nodes -----------------------------------------------------
    async def generate_chat_response(self, state: AgentState) -> dict[str, Any]:
        """Answer greetings / capability questions conversationally.

        Reached only when the policy gate routes ``chat``. The reply is written to
        ``messages`` and ``tool_result`` (so the API's single answer field works)
        and the turn is marked ``success``: nothing failed, there was just nothing
        to query.
        """
        messages: list[AnyMessage] = list(state.get("messages", []))
        tokens_so_far = int(state.get("tokens_used", 0))
        reply = await self._chat.respond(messages)
        logger.info("chat -> %r (tokens=%d)", reply.text[:80], reply.tokens_used)
        return {
            "messages": [AIMessage(content=reply.text)],
            "tool_result": reply.text,
            "execution_outcome": ExecutionOutcome.SUCCESS.value,
            "error": "",
            "tokens_used": tokens_so_far + reply.tokens_used,
        }

    async def clarify(self, state: AgentState) -> dict[str, Any]:
        """Ask for exactly the arguments the server schema marks as required."""
        missing = list(state.get("missing_arguments", []))
        tool_name = str(state.get("tool_name", ""))
        if missing:
            question = (
                f"To use `{tool_name}` I still need: {', '.join(missing)}. "
                "Could you provide that?"
            )
        else:  # pragma: no cover - defensive, the gate only routes here with a list
            question = "I need a bit more information before I can run that query."
        logger.info("clarify -> %s", question)
        return {
            "tool_result": question,
            "messages": [AIMessage(content=question)],
            "execution_outcome": "",
        }

    async def fail_state(self, state: AgentState) -> dict[str, Any]:
        """Terminal failure: reuse the gate's message, never invent a new one."""
        message = str(state.get("error", "")) or "The request could not be completed."
        logger.info("fail_state -> %s", message)
        return {"tool_result": message}


# ---------------------------------------------------------------------------
# Conditional-edge routers (pure, synchronous, trivially testable)
# ---------------------------------------------------------------------------
def route_after_policy(state: AgentState) -> str:
    """Map the recorded policy verdict to the next node."""
    decision = str(state.get("policy_decision", ""))
    if decision in (
        Route.EXECUTE.value,
        Route.CLARIFY.value,
        Route.FAIL.value,
        Route.CHAT.value,
    ):
        return decision
    # Unreachable in a compiled graph (the gate always writes this), but a missing
    # decision must fail closed rather than execute a tool.
    return Route.FAIL.value


def route_after_execution(state: AgentState) -> str:
    """Only a validation error loops back to the classifier; everything else ends."""
    outcome = str(state.get("execution_outcome", ""))
    return "retry" if outcome == ExecutionOutcome.VALIDATION_ERROR.value else "done"
