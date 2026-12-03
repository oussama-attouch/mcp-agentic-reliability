"""LangGraph state and the router's shared contracts.

``AgentState`` is the single object that flows through every node. The six fields
required by the Phase 2 specification are present verbatim:

    messages, tool_name, tool_args, tool_result, retry_count, error

Four additional keys carry *deterministic routing bookkeeping* so the graph never
has to infer control flow from prose:

    policy_decision, missing_arguments, execution_outcome, intent_reasoning

Keeping the decisions as explicit state (instead of re-parsing text later) is what
makes the router auditable: a trace shows exactly why the next node was chosen.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Annotated, Any, Final, Literal, TypedDict

from langchain_core.messages import AnyMessage
from langgraph.graph.message import add_messages
from pydantic import BaseModel, ConfigDict, Field

__all__ = [
    "AgentState",
    "ExecutionOutcome",
    "INTENT_TOOL_NAMES",
    "IntentClassification",
    "PolicyDecision",
    "Route",
    "ToolChoice",
    "ToolSpec",
    "initial_state",
]

# ---------------------------------------------------------------------------
# Tool taxonomy
# ---------------------------------------------------------------------------
#: The tools the classifier may select. This mirrors the Phase 1 catalogue and is
#: a deliberate *contract*: adding a tool on the MCP server is an API change here
#: too. If the two ever drift, the policy gate catches it deterministically
#: (``tool_not_available``) instead of executing an unknown tool.
#:
#: ``"none"`` and ``"chat"`` are non-tool intents:
#:   * ``"none"`` -> out-of-scope / malicious / unanswerable -> gate routes to fail
#:   * ``"chat"`` -> greeting, thanks, "what can you do?"      -> chat node replies
#:
#: ``clarify`` is deliberately NOT selectable by the model: the gate derives it
#: from the server's required-argument schema, so the LLM cannot skip or fake it.
ToolChoice = Literal[
    "get_user_orders",
    "get_revenue_by_region",
    "get_inventory_status",
    "get_order_details",
    "chat",
    "none",
]

INTENT_TOOL_NAMES: Final[tuple[str, ...]] = (
    "get_user_orders",
    "get_revenue_by_region",
    "get_inventory_status",
    "get_order_details",
)


class IntentClassification(BaseModel):
    """Structured output produced by the LLM in ``classify_intent``.

    ``extra="forbid"`` is what keeps a chatty model from smuggling a ``thought``
    or ``explanation`` field into the routing decision: unknown keys fail the
    structured-output parse instead of quietly arriving in the graph.
    """

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    tool_name: ToolChoice = Field(
        ...,
        description=(
            "Tool to run, or a non-tool intent: 'chat' for greetings/help/small "
            "talk, 'none' for out-of-scope or unanswerable requests."
        ),
    )
    arguments: dict[str, Any] = Field(
        default_factory=dict,
        description=(
            "Arguments for the tool, exactly matching its input schema. Omit "
            "arguments the user did not provide instead of guessing values."
        ),
    )
    reasoning: str = Field(
        default="",
        max_length=400,
        description="One short sentence explaining the choice (audit trail only).",
    )


# ---------------------------------------------------------------------------
# Routing decisions
# ---------------------------------------------------------------------------
class Route(StrEnum):
    """Outcome of the deterministic policy gate."""

    EXECUTE = "execute"
    CLARIFY = "clarify"
    FAIL = "fail"
    #: Non-tool conversation (greeting, thanks, capability question) -> chat node.
    CHAT = "chat"


class ExecutionOutcome(StrEnum):
    """Outcome of ``execute_tool``; drives the post-execution conditional edge."""

    SUCCESS = "success"
    NOT_FOUND = "not_found"
    VALIDATION_ERROR = "validation_error"
    RATE_LIMITED = "rate_limited"
    ERROR = "error"


@dataclass(frozen=True, slots=True)
class PolicyDecision:
    """A pure, inspectable verdict produced without any LLM involvement."""

    route: Route
    reason: str = ""
    error: str = ""
    missing_arguments: tuple[str, ...] = field(default=())

    @property
    def allowed(self) -> bool:
        return self.route is Route.EXECUTE


# ---------------------------------------------------------------------------
# Graph state
# ---------------------------------------------------------------------------
class AgentState(TypedDict, total=False):
    """State shared by every node of the routing graph.

    ``total=False`` because nodes return partial updates, and LangGraph merges
    them; ``add_messages`` appends instead of replacing the conversation.
    """

    # -- required by the Phase 2 specification -------------------------------
    messages: Annotated[list[AnyMessage], add_messages]
    tool_name: str
    tool_args: dict[str, Any]
    tool_result: str
    retry_count: int
    error: str

    # -- Phase 3: observability ---------------------------------------------
    #: Cumulative LLM tokens consumed by this turn, summed in ``classify_intent``
    #: from ``response.usage_metadata``. Read by the control panel's budget meter.
    tokens_used: int

    # -- deterministic routing bookkeeping -----------------------------------
    policy_decision: str
    missing_arguments: list[str]
    execution_outcome: str
    intent_reasoning: str


def initial_state(user_message: str, history: list[AnyMessage] | None = None) -> AgentState:
    """Build a fully populated starting state for one router turn.

    Every key is seeded so no node ever reads a missing key, and ``retry_count``
    starts at 0 for each turn: the retry budget is per request, not per session.
    ``tokens_used`` also resets per turn; the control panel accumulates it across
    turns for the session budget meter.
    """
    from langchain_core.messages import HumanMessage

    messages: list[AnyMessage] = list(history or [])
    messages.append(HumanMessage(content=user_message))

    return AgentState(
        messages=messages,
        tool_name="",
        tool_args={},
        tool_result="",
        retry_count=0,
        error="",
        tokens_used=0,
        policy_decision="",
        missing_arguments=[],
        execution_outcome="",
        intent_reasoning="",
    )


@dataclass(frozen=True, slots=True)
class ToolSpec:
    """Minimal, provider-agnostic view of an MCP tool definition."""

    name: str
    description: str
    input_schema: Mapping[str, Any]

    @property
    def required_arguments(self) -> tuple[str, ...]:
        """Required argument names, taken from the server's own JSON Schema."""
        required = self.input_schema.get("required", [])
        if not isinstance(required, (list, tuple)):
            return ()
        return tuple(str(name) for name in required)
