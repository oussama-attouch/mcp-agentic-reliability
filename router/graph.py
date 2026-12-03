"""Graph wiring for the deterministic tool router.

The graph is the whole control plane, and it is deliberately small:

    START -> classify_intent -> policy_gate
                                   |-- execute  --> execute_tool --+-- done  --> END
                                   |                                |
                                   |                                +-- retry --> classify_intent
                                   |-- clarify  --> clarify -------> END
                                   `-- fail     --> fail_state ----> END

Two independent loop guards exist:
  * ``policy_gate`` fails the run when ``retry_count > max_retries`` (semantic cap);
  * LangGraph's ``recursion_limit`` aborts the run if the graph itself misbehaves
    (structural backstop). Both are needed: a bug in an edge cannot be caught by
    the gate, and a bug in the gate is still bounded by the recursion limit.
"""

from __future__ import annotations

import logging
from collections.abc import Sequence
from typing import Final, cast

from langchain_core.messages import AnyMessage
from langgraph.errors import GraphRecursionError
from langgraph.graph import END, START, StateGraph
from langgraph.graph.state import CompiledStateGraph

from nodes import (
    NODE_CHAT,
    NODE_CLARIFY,
    NODE_CLASSIFY,
    NODE_EXECUTE,
    NODE_FAIL,
    NODE_GATE,
    RouterNodes,
    route_after_execution,
    route_after_policy,
)
from state import AgentState, Route, initial_state

logger = logging.getLogger("router.graph")

__all__ = [
    "DEFAULT_RECURSION_LIMIT",
    "build_graph",
    "final_answer",
    "run_turn",
]

#: Structural backstop. Each attempt costs ~3 supersteps (classify, gate, execute)
#: plus the terminal node, so 24 leaves generous headroom above a 3-retry budget
#: while still hard-stopping a runaway graph.
DEFAULT_RECURSION_LIMIT: Final[int] = 24


def build_graph(nodes: RouterNodes) -> CompiledStateGraph:
    """Compile the routing state machine."""
    builder = StateGraph(AgentState)

    builder.add_node(NODE_CLASSIFY, nodes.classify_intent)
    builder.add_node(NODE_GATE, nodes.policy_gate)
    builder.add_node(NODE_EXECUTE, nodes.execute_tool)
    builder.add_node(NODE_CLARIFY, nodes.clarify)
    builder.add_node(NODE_FAIL, nodes.fail_state)
    builder.add_node(NODE_CHAT, nodes.generate_chat_response)

    builder.add_edge(START, NODE_CLASSIFY)
    builder.add_edge(NODE_CLASSIFY, NODE_GATE)

    builder.add_conditional_edges(
        NODE_GATE,
        route_after_policy,
        {
            Route.EXECUTE.value: NODE_EXECUTE,
            Route.CLARIFY.value: NODE_CLARIFY,
            Route.FAIL.value: NODE_FAIL,
            Route.CHAT.value: NODE_CHAT,
        },
    )
    builder.add_conditional_edges(
        NODE_EXECUTE,
        route_after_execution,
        {"retry": NODE_CLASSIFY, "done": END},
    )

    builder.add_edge(NODE_CLARIFY, END)
    builder.add_edge(NODE_FAIL, END)
    # The chat node is terminal: it answers and the turn is over.
    builder.add_edge(NODE_CHAT, END)

    return builder.compile(name="analytics_tool_router")


async def run_turn(
    graph: CompiledStateGraph,
    user_text: str,
    history: Sequence[AnyMessage] | None = None,
    *,
    recursion_limit: int = DEFAULT_RECURSION_LIMIT,
) -> AgentState:
    """Execute one router turn and always return a state, never an exception.

    A ``GraphRecursionError`` (the structural backstop) is converted into the same
    terminal shape the graph itself produces, so callers have exactly one contract.
    """
    state = initial_state(user_text, list(history or []))
    try:
        result: AgentState = await graph.ainvoke(state, config={"recursion_limit": recursion_limit})
    except GraphRecursionError:
        logger.error("Graph recursion limit (%d) hit; aborting turn", recursion_limit)
        message = (
            "I aborted this request because the routing graph exceeded its step limit. "
            "Please rephrase the request."
        )
        return cast(
            AgentState,
            {**state, "tool_result": message, "error": message, "execution_outcome": "error"},
        )
    return result


def final_answer(state: AgentState) -> str:
    """The single user-facing string for a finished turn."""
    return str(state.get("tool_result") or state.get("error") or "No result was produced.")


def state_summary(state: AgentState) -> str:
    """Compact one-line view of a finished turn, used by --verbose."""
    return (
        f"tool={state.get('tool_name') or '-'} "
        f"args={state.get('tool_args') or {}} "
        f"decision={state.get('policy_decision') or '-'} "
        f"outcome={state.get('execution_outcome') or '-'} "
        f"retries={state.get('retry_count', 0)}"
    )
