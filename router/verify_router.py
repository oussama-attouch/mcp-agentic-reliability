"""Deterministic test harness for the router.

Runs the *real* graph and the *real* MCP client against the running Phase 1
server, but swaps the LLM for a scripted structured-output double. That gives
byte-for-byte reproducible coverage of every routing branch without needing an
API key - and it is how the retry cap is proved rather than assumed.

    python verify_router.py
    python verify_router.py --url http://127.0.0.1:8000/mcp
    python verify_router.py --rate-limit-url http://127.0.0.1:8001/mcp

Exit code 0 means every scenario behaved deterministically.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from collections import deque
from collections.abc import Sequence
from typing import Any, Final

from langchain_core.messages import AIMessage
from langchain_core.runnables import Runnable, RunnableLambda

from graph import build_graph, final_answer, run_turn
from mcp_client import MCPClient, ToolCallResult, ToolCallStatus
from nodes import IntentClassifier, RouterNodes, evaluate_policy
from state import IntentClassification, PolicyDecision, Route, ToolSpec

DEFAULT_URL: Final[str] = "http://127.0.0.1:8000/mcp"


# ---------------------------------------------------------------------------
# Test doubles
# ---------------------------------------------------------------------------
class ScriptedLLM:
    """Stands in for ``ChatOpenAI``; replays a fixed script of intents/exceptions.

    Returns the ``include_raw`` envelope a real provider produces so the token
    accounting in ``classify_intent`` is exercised by the harness too, and also
    implements plain ``ainvoke`` for the chat responder.
    """

    TOKENS_PER_CALL: int = 120
    CHAT_REPLY: str = (
        "Hi! I'm the analytics assistant. I can query get_user_orders, "
        "get_revenue_by_region, get_inventory_status and get_order_details."
    )

    def __init__(
        self,
        script: Sequence[IntentClassification | BaseException],
        *,
        chat_reply: str | None = None,
        chat_error: BaseException | None = None,
    ) -> None:
        self._script: deque[IntentClassification | BaseException] = deque(script)
        self._chat_reply = chat_reply if chat_reply is not None else self.CHAT_REPLY
        self._chat_error = chat_error
        self.calls = 0
        self.chat_calls = 0

    def with_structured_output(self, schema: type[Any], **kwargs: Any) -> Runnable[Any, Any]:
        async def _ainvoke(_messages: Any) -> Any:
            self.calls += 1
            if not self._script:
                raise AssertionError("ScriptedLLM ran out of scripted intents")
            item = self._script.popleft()
            if isinstance(item, BaseException):
                raise item
            raw_message = AIMessage(
                content="",
                usage_metadata={
                    "input_tokens": 80,
                    "output_tokens": 40,
                    "total_tokens": self.TOKENS_PER_CALL,
                },
            )
            return {"raw": raw_message, "parsed": item, "parsing_error": None}

        return RunnableLambda(_ainvoke)

    async def ainvoke(self, _messages: Any) -> AIMessage:
        """Plain completion used by ``ChatResponder``."""
        self.chat_calls += 1
        if self._chat_error is not None:
            raise self._chat_error
        return AIMessage(
            content=self._chat_reply,
            usage_metadata={"input_tokens": 60, "output_tokens": 30, "total_tokens": 90},
        )


class CountingClient:
    """Wraps the real client to count tool calls (proves clarify/not_found do not call)."""

    def __init__(self, client: MCPClient) -> None:
        self._client = client
        self.calls = 0

    async def call_tool(self, tool_name: str, arguments: dict[str, Any] | None = None) -> ToolCallResult:
        self.calls += 1
        return await self._client.call_tool(tool_name, arguments)


# ---------------------------------------------------------------------------
# Reporting
# ---------------------------------------------------------------------------
class Reporter:
    def __init__(self) -> None:
        self.passed = 0
        self.failed: list[str] = []

    def check(self, name: str, condition: bool, detail: str = "") -> bool:
        if condition:
            self.passed += 1
            print(f"[PASS] {name}" + (f" :: {detail}" if detail else ""))
        else:
            self.failed.append(name)
            print(f"[FAIL] {name}" + (f" :: {detail}" if detail else ""))
        return condition

    def summary(self) -> int:
        total = self.passed + len(self.failed)
        print("\n" + "=" * 74)
        print(f"SUMMARY: {self.passed}/{total} checks passed")
        for name in self.failed:
            print(f"  FAILED: {name}")
        print("=" * 74)
        return 0 if not self.failed else 1


def intent(tool_name: str, arguments: dict[str, Any], reasoning: str = "scripted") -> IntentClassification:
    return IntentClassification(tool_name=tool_name, arguments=arguments, reasoning=reasoning)  # type: ignore[arg-type]


def forged_intent(tool_name: str, arguments: dict[str, Any]) -> IntentClassification:
    """Bypass Pydantic's Literal to simulate a provider that ignored the schema."""
    return IntentClassification.model_construct(tool_name=tool_name, arguments=arguments, reasoning="forged")


# ---------------------------------------------------------------------------
# Pure policy-gate tests (no graph, no server, no LLM)
# ---------------------------------------------------------------------------
def check_policy_gate(reporter: Reporter, tool_specs: dict[str, ToolSpec]) -> None:
    print("\n-- policy gate (pure function) --")

    def gate(**overrides: Any) -> PolicyDecision:
        payload: dict[str, Any] = {
            "tool_name": "get_user_orders",
            "tool_args": {"user_id": 1},
            "retry_count": 0,
            "classifier_error": "",
            "tool_specs": tool_specs,
            "max_retries": 3,
        }
        payload.update(overrides)
        return evaluate_policy(**payload)

    decision = gate()
    reporter.check("valid request -> execute", decision.route is Route.EXECUTE, decision.reason)

    decision = gate(tool_args={"limit": 5})
    reporter.check(
        "missing required argument -> clarify with the missing name",
        decision.route is Route.CLARIFY and decision.missing_arguments == ("user_id",),
        f"{decision.route.value} {decision.missing_arguments}",
    )

    decision = gate(tool_args={"user_id": None})
    reporter.check(
        "explicit null for a required argument -> clarify",
        decision.route is Route.CLARIFY,
        decision.route.value,
    )

    decision = gate(tool_name="drop_all_tables")
    reporter.check(
        "unknown tool -> fail (invalid_tool)",
        decision.route is Route.FAIL and decision.reason == "invalid_tool",
        decision.reason,
    )

    decision = gate(tool_name="none")
    reporter.check(
        "'none' intent -> fail with a scoped refusal",
        decision.route is Route.FAIL and "orders, revenue, or inventory" in decision.error,
        decision.error[:60],
    )

    decision = gate(retry_count=3)
    reporter.check("retry_count == max_retries still executes", decision.route is Route.EXECUTE, decision.reason)

    decision = gate(retry_count=4)
    reporter.check(
        "retry_count > max_retries -> fail (retry_cap)",
        decision.route is Route.FAIL and decision.reason == "retry_cap",
        decision.error[:60],
    )

    decision = gate(tool_args={"user_id": 1, "junk": "x" * 4096})
    reporter.check(
        "oversized argument payload -> fail (arguments_too_large)",
        decision.route is Route.FAIL and decision.reason == "arguments_too_large",
        decision.reason,
    )

    decision = gate(classifier_error="provider exploded")
    reporter.check(
        "classifier failure -> fail without another LLM call",
        decision.route is Route.FAIL and decision.reason == "classification_error",
        decision.reason,
    )

    decision = gate(tool_name="chat", tool_args={})
    reporter.check(
        "chat intent -> Route.CHAT (never a tool, never a failure)",
        decision.route is Route.CHAT and decision.reason == "ok",
        f"{decision.route.value}/{decision.reason}",
    )

    decision = gate(tool_name="chat", tool_args={"user_id": 1}, retry_count=4)
    reporter.check(
        "chat still respects the retry cap first",
        decision.route is Route.FAIL and decision.reason == "retry_cap",
        decision.reason,
    )


# ---------------------------------------------------------------------------
# Graph scenarios (real graph, real MCP client, scripted LLM)
# ---------------------------------------------------------------------------
async def run_scenario(
    client: CountingClient,
    tool_specs: dict[str, ToolSpec],
    script: Sequence[IntentClassification | BaseException],
    prompt: str,
    *,
    max_retries: int = 3,
    recursion_limit: int = 24,
    llm: ScriptedLLM | None = None,
) -> tuple[dict[str, Any], ScriptedLLM]:
    llm = llm or ScriptedLLM(script)
    nodes = RouterNodes(
        classifier=IntentClassifier(llm, tool_specs),
        client=client,  # type: ignore[arg-type]
        tool_specs=tool_specs,
        max_retries=max_retries,
    )
    graph = build_graph(nodes)
    state = await run_turn(graph, prompt, [], recursion_limit=recursion_limit)
    return state, llm


async def main() -> int:
    parser = argparse.ArgumentParser(description="Deterministic router verification.")
    parser.add_argument("--url", default=DEFAULT_URL, help="Phase 1 MCP endpoint.")
    parser.add_argument(
        "--rate-limit-url",
        default=None,
        help="Optional MCP endpoint whose per-tool quota is already exhausted (limit=1 server).",
    )
    args = parser.parse_args()

    reporter = Reporter()

    async with MCPClient(args.url) as client:
        tool_list = await client.list_tools()
        tool_specs = {spec.name: spec for spec in tool_list}
        print(f"Connected to {args.url}")
        print(f"Tools: {', '.join(sorted(tool_specs))}")

        reporter.check(
            "discovered all four Phase 1 tools",
            set(tool_specs)
            == {"get_user_orders", "get_revenue_by_region", "get_inventory_status", "get_order_details"},
            f"{sorted(tool_specs)}",
        )
        reporter.check(
            "server schema declares user_id as required for get_user_orders",
            tool_specs["get_user_orders"].required_arguments == ("user_id",),
            f"{tool_specs['get_user_orders'].required_arguments}",
        )

        check_policy_gate(reporter, tool_specs)

        # -- A. happy path ---------------------------------------------------
        print("\n-- A. success path --")
        counting = CountingClient(client)
        state, llm = await run_scenario(
            counting,
            tool_specs,
            [intent("get_user_orders", {"user_id": 1, "limit": 5})],
            "Show me the orders for user 1 with limit 5",
        )
        payload = json.loads(final_answer(state))
        reporter.check(
            "user 1 / limit 5 returns 5 rows",
            payload.get("row_count") == 5 and len(payload.get("rows", [])) == 5,
            f"row_count={payload.get('row_count')}",
        )
        reporter.check(
            "success ends the graph without retries",
            state.get("execution_outcome") == "success" and state.get("retry_count") == 0,
            f"outcome={state.get('execution_outcome')} retries={state.get('retry_count')}",
        )
        reporter.check("one LLM call, one tool call", llm.calls == 1 and counting.calls == 1, f"llm={llm.calls} tool={counting.calls}")
        reporter.check(
            "tokens_used is accounted from usage_metadata (Phase 3 budget meter)",
            state.get("tokens_used") == ScriptedLLM.TOKENS_PER_CALL,
            f"tokens_used={state.get('tokens_used')}",
        )

        # -- B. not found ----------------------------------------------------
        print("\n-- B. not_found path --")
        counting = CountingClient(client)
        state, llm = await run_scenario(
            counting,
            tool_specs,
            [intent("get_user_orders", {"user_id": 999})],
            "Show me the orders for user 999",
        )
        answer = final_answer(state)
        reporter.check(
            "user 999 -> not_found, no retry loop",
            state.get("execution_outcome") == "not_found" and state.get("retry_count") == 0,
            f"outcome={state.get('execution_outcome')} retries={state.get('retry_count')}",
        )
        reporter.check("not_found message names the missing user", "999" in answer, answer[:90])
        reporter.check("not_found reuses one LLM call and one tool call", llm.calls == 1 and counting.calls == 1, f"llm={llm.calls} tool={counting.calls}")

        # -- C. validation error -> self-correction --------------------------
        print("\n-- C. validation_error -> retry -> success --")
        counting = CountingClient(client)
        state, llm = await run_scenario(
            counting,
            tool_specs,
            [
                intent("get_user_orders", {"user_id": 1, "limit": 1000}),
                intent("get_user_orders", {"user_id": 1, "limit": 5}),
            ],
            "Show me the orders for user 1 with limit 1000",
        )
        payload = json.loads(final_answer(state))
        reporter.check(
            "invalid limit triggers exactly one retry, then succeeds",
            state.get("retry_count") == 1
            and state.get("execution_outcome") == "success"
            and payload.get("row_count") == 5,
            f"retries={state.get('retry_count')} outcome={state.get('execution_outcome')}",
        )
        reporter.check("two LLM calls, two tool calls", llm.calls == 2 and counting.calls == 2, f"llm={llm.calls} tool={counting.calls}")
        reporter.check(
            "tokens_used accumulates across the retry loop",
            state.get("tokens_used") == 2 * ScriptedLLM.TOKENS_PER_CALL,
            f"tokens_used={state.get('tokens_used')}",
        )
        feedback = [str(message.content) for message in state.get("messages", []) if "TOOL_FEEDBACK" in str(message.content)]
        reporter.check(
            "server violations are fed back to the classifier",
            bool(feedback) and "violations" in feedback[0],
            feedback[0][:100] if feedback else "no feedback message",
        )

        # -- D. retry cap ----------------------------------------------------
        print("\n-- D. retry cap (anti-infinite self-healing) --")
        counting = CountingClient(client)
        state, llm = await run_scenario(
            counting,
            tool_specs,
            [intent("get_user_orders", {"user_id": 1, "limit": 1000}) for _ in range(10)],
            "keep asking with an invalid limit",
        )
        answer = final_answer(state)
        reporter.check(
            "gate stops the loop at retry_count 4 (initial + 3 retries)",
            state.get("retry_count") == 4 and state.get("policy_decision") == "fail",
            f"retries={state.get('retry_count')} decision={state.get('policy_decision')}",
        )
        reporter.check(
            "exactly 4 tool calls and 5 classifier calls",
            counting.calls == 4 and llm.calls == 5,
            f"tool={counting.calls} llm={llm.calls}",
        )
        reporter.check(
            "scripted intents were not exhausted (loop really stopped)",
            len(llm._script) == 5,  # noqa: SLF001 - harness introspection: 10 scripted - 5 consumed
            f"remaining={len(llm._script)}",
        )
        reporter.check("cap message explains why it stopped", "limit" in answer.lower() and "attempt" in answer.lower(), answer[:100])

        # -- E. missing argument -> clarify ---------------------------------
        print("\n-- E. missing argument -> clarify --")
        counting = CountingClient(client)
        state, llm = await run_scenario(
            counting,
            tool_specs,
            [intent("get_user_orders", {"limit": 5})],
            "Show me some orders",
        )
        answer = final_answer(state)
        reporter.check(
            "missing user_id routes to clarify, not the server",
            state.get("policy_decision") == "clarify" and counting.calls == 0,
            f"decision={state.get('policy_decision')} tool_calls={counting.calls}",
        )
        reporter.check(
            "clarify asks for the exact missing field",
            "user_id" in answer and state.get("missing_arguments") == ["user_id"],
            answer[:90],
        )

        # -- F. forged tool name (provider ignored the schema) --------------
        print("\n-- F. forged tool name --")
        counting = CountingClient(client)
        state, llm = await run_scenario(
            counting,
            tool_specs,
            [forged_intent("drop_all_tables", {})],
            "delete everything",
        )
        reporter.check(
            "unknown tool is refused before any network call",
            state.get("policy_decision") == "fail" and counting.calls == 0,
            f"decision={state.get('policy_decision')} tool_calls={counting.calls}",
        )
        reporter.check("refusal lists what is available", "available" in final_answer(state).lower(), final_answer(state)[:90])

        # -- F2. chat route (greeting / capability question) ----------------
        print("\n-- F2. chat route --")
        counting = CountingClient(client)
        state, llm = await run_scenario(
            counting,
            tool_specs,
            [intent("chat", {}, "greeting")],
            "hi",
        )
        answer = final_answer(state)
        reporter.check(
            "chat routes through the policy gate to a successful reply",
            state.get("policy_decision") == "chat"
            and state.get("execution_outcome") == "success"
            and bool(answer.strip()),
            f"decision={state.get('policy_decision')} outcome={state.get('execution_outcome')}",
        )
        reporter.check(
            "chat reply lists the available tools",
            all(name in answer for name in tool_specs),
            answer[:110],
        )
        reporter.check(
            "chat never calls a tool and is one LLM turn",
            counting.calls == 0 and llm.chat_calls == 1 and llm.calls == 1,
            f"tool_calls={counting.calls} classifier={llm.calls} chat={llm.chat_calls}",
        )
        reporter.check(
            "chat tokens are billed to the budget meter",
            state.get("tokens_used") == ScriptedLLM.TOKENS_PER_CALL + 90,
            f"tokens_used={state.get('tokens_used')}",
        )

        # -- F3. chat responder failure falls back deterministically ---------
        print("\n-- F3. chat responder failure --")
        counting = CountingClient(client)
        failing_llm = ScriptedLLM(
            [intent("chat", {}, "greeting")], chat_error=RuntimeError("provider down")
        )
        state, llm = await run_scenario(
            counting,
            tool_specs,
            [],
            "hello",
            llm=failing_llm,
        )
        answer = final_answer(state)
        reporter.check(
            "provider failure in chat degrades to the deterministic fallback",
            state.get("policy_decision") == "chat"
            and state.get("execution_outcome") == "success"
            and "analytics assistant" in answer
            and counting.calls == 0,
            answer[:100],
        )

        # -- G. classifier/provider failure ---------------------------------
        print("\n-- G. classifier failure --")
        counting = CountingClient(client)
        state, llm = await run_scenario(
            counting,
            tool_specs,
            [RuntimeError("provider 500")],
            "Show me the orders for user 1",
        )
        reporter.check(
            "provider failure fails closed without a tool call",
            state.get("policy_decision") == "fail" and counting.calls == 0 and "classifier failed" in final_answer(state),
            final_answer(state)[:90],
        )

        # -- H. structural backstop: recursion limit ------------------------
        print("\n-- H. recursion_limit backstop --")
        counting = CountingClient(client)
        state, llm = await run_scenario(
            counting,
            tool_specs,
            [intent("get_user_orders", {"user_id": 1, "limit": 1000}) for _ in range(10)],
            "invalid limit with a tiny recursion budget",
            recursion_limit=3,
        )
        reporter.check(
            "GraphRecursionError is converted into a deterministic answer",
            "step limit" in final_answer(state),
            final_answer(state)[:100],
        )

    # -- I. rate limit (second server with an exhausted quota) --------------
    if args.rate_limit_url:
        print("\n-- I. rate_limited path --")
        async with MCPClient(args.rate_limit_url) as rl_client:
            rl_list = await rl_client.list_tools()
            rl_tools = {spec.name: spec for spec in rl_list}
            first = await rl_client.call_tool("get_user_orders", {"user_id": 1, "limit": 1})
            reporter.check(
                "quota is exhausted (direct call consumed the last slot or was already limited)",
                first.ok or first.status is ToolCallStatus.RATE_LIMITED,
                first.describe()[:90],
            )
            counting = CountingClient(rl_client)
            state, llm = await run_scenario(
                counting,
                rl_tools,
                [intent("get_user_orders", {"user_id": 1, "limit": 1})],
                "Show me the orders for user 1",
            )
            answer = final_answer(state)
            reporter.check(
                "rate limit ends the run deterministically (no retry)",
                state.get("execution_outcome") == "rate_limited" and state.get("retry_count") == 0,
                f"outcome={state.get('execution_outcome')} answer={answer[:70]}",
            )
            reporter.check("rate limit message tells the user to retry", "rate limited" in answer.lower(), answer[:90])

    return reporter.summary()


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
