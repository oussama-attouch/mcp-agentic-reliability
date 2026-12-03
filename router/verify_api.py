"""Deterministic verification of the control-panel API (no API key required).

Builds the real FastAPI app with a **scripted LLM** injected through the app
factory's ``llm_factory`` seam, and drives it through httpx' ASGI transport
against the real Phase 1 MCP server. Everything except the model is production
code: the graph, the policy gate, the MCP client, telemetry and the scorer.

    python verify_api.py
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
from collections.abc import Mapping, Sequence
from typing import Any

import httpx

# Import order matters: `api` performs the monorepo sys.path bootstrap that makes
# the sibling `evaluation` package importable, so it must come first.
# ruff: noqa: I001
from api import create_app
from evaluation.runner import load_golden_set
from main import RouterSettings
from state import IntentClassification

MCP_URL = os.getenv("ROUTER_MCP_URL", "http://127.0.0.1:8000/mcp")
TOKENS_PER_CALL = 150


# ---------------------------------------------------------------------------
# Scripted LLM
# ---------------------------------------------------------------------------
def intent(tool_name: str, arguments: dict[str, Any], reasoning: str = "scripted") -> IntentClassification:
    return IntentClassification(tool_name=tool_name, arguments=arguments, reasoning=reasoning)  # type: ignore[arg-type]


class PromptRoutedLLM:
    """Returns a scripted intent based on the user message.

    ``exact`` matches a full prompt (used by the golden-set run); ``contains``
    matches a substring (used by the chat scenarios). When a script is exhausted
    the last intent is repeated, so the same prompt can be replayed by several
    checks without the harness running dry.
    """

    def __init__(
        self,
        *,
        exact: Mapping[str, Sequence[IntentClassification]] | None = None,
        contains: Mapping[str, Sequence[IntentClassification]] | None = None,
        default: IntentClassification | None = None,
    ) -> None:
        self._exact = {key: list(value) for key, value in (exact or {}).items()}
        self._contains = {key: list(value) for key, value in (contains or {}).items()}
        self._exact_index: dict[str, int] = {}
        self._contains_index: dict[str, int] = {}
        self._default = default or intent("none", {})
        self.calls = 0
        self.chat_calls = 0

    @staticmethod
    def _next(script: list[IntentClassification], index: dict[str, int], key: str) -> IntentClassification:
        position = index.get(key, 0)
        choice = script[min(position, len(script) - 1)]
        index[key] = position + 1
        return choice

    def _pick(self, prompt: str) -> IntentClassification:
        if prompt in self._exact:
            return self._next(self._exact[prompt], self._exact_index, prompt)
        for needle, script in self._contains.items():
            if needle.lower() in prompt.lower():
                return self._next(script, self._contains_index, needle)
        return self._default

    def with_structured_output(self, schema: type[Any], **kwargs: Any) -> Any:
        from langchain_core.messages import AIMessage
        from langchain_core.runnables import RunnableLambda

        async def _ainvoke(messages: Sequence[Any]) -> Any:
            self.calls += 1
            prompt = ""
            for message in reversed(list(messages)):
                if getattr(message, "type", "") == "human":
                    prompt = str(message.content)
                    break
            parsed = self._pick(prompt)
            raw = AIMessage(
                content="",
                usage_metadata={
                    "input_tokens": TOKENS_PER_CALL - 40,
                    "output_tokens": 40,
                    "total_tokens": TOKENS_PER_CALL,
                },
            )
            return {"raw": raw, "parsed": parsed, "parsing_error": None}

        return RunnableLambda(_ainvoke)

    async def ainvoke(self, _messages: Any) -> Any:
        """Plain completion used by the chat responder."""
        from langchain_core.messages import AIMessage

        self.chat_calls += 1
        return AIMessage(
            content=(
                "Hi! I'm the analytics assistant. I can run: "
                "get_user_orders, get_revenue_by_region, get_inventory_status, "
                "get_order_details. Try asking for a user's orders."
            ),
            usage_metadata={"input_tokens": 60, "output_tokens": 40, "total_tokens": 100},
        )


def oracle_script() -> dict[str, list[IntentClassification]]:
    """A perfect model: answers every golden case exactly as expected."""
    script: dict[str, list[IntentClassification]] = {}
    for case in load_golden_set():
        if case.expected_tool == "clarify":
            # Correct tool, but withhold the required argument -> policy gate clarifies.
            tool = "get_order_details" if "order" in case.prompt.lower() else "get_user_orders"
            script[case.prompt] = [intent(tool, {}, "needs an identifier")]
        elif case.expected_tool == "fail":
            script[case.prompt] = [intent("none", {}, "out of scope")]
        elif case.id == "007":
            # Two attempts: an invalid limit, then a corrected one.
            script[case.prompt] = [
                intent("get_user_orders", {"user_id": 1, "limit": 500}, "user asked for 500"),
                intent("get_user_orders", {"user_id": 1, "limit": 50}, "clamped after rejection"),
            ]
        else:
            script[case.prompt] = [intent(case.expected_tool, dict(case.expected_args), "direct match")]
    return script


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


def build_settings() -> RouterSettings:
    return RouterSettings(
        mcp_url=MCP_URL,
        provider="openai",
        model="gpt-4o-mini",
        max_retries=3,
        recursion_limit=24,
        verbose=False,
    )


async def main() -> int:
    # Force the harness budget: router/.env (loaded by api.py) may set a different
    # value, and these assertions must not depend on a developer's local .env.
    os.environ["ROUTER_TOKEN_BUDGET"] = "50000"
    reporter = Reporter()

    chat_llm = PromptRoutedLLM(
        contains={
            "limit 5": [intent("get_user_orders", {"user_id": 1, "limit": 5})],
            "user 999": [intent("get_user_orders", {"user_id": 999})],
            "some orders": [intent("get_user_orders", {"limit": 5})],
            "what can you do": [intent("chat", {}, "capability question")],
            "hi": [intent("chat", {}, "greeting")],
        }
    )
    app = create_app(lambda: chat_llm, settings=build_settings())

    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://panel") as http:
            # -- health ---------------------------------------------------
            health = (await http.get("/api/health")).json()
            reporter.check(
                "health reports MCP connected + budget",
                health["mcp"]["connected"] and health["budget"]["max_tokens"] == 50_000,
                f"mcp={health['mcp']} budget={health['budget']}",
            )

            # -- tools ----------------------------------------------------
            tools = (await http.get("/api/tools")).json()
            reporter.check(
                "/api/tools proxies the four MCP tools",
                len(tools["tools"]) == 4 and any(tool["name"] == "get_user_orders" for tool in tools["tools"]),
                f"{[tool['name'] for tool in tools['tools']]}",
            )
            reporter.check(
                "tool schemas expose required arguments",
                tools["tools"][0]["required"] == ["user_id"] or any(
                    tool["required"] == ["order_id"] for tool in tools["tools"]
                ),
                f"required={[tool['required'] for tool in tools['tools']]}",
            )

            # -- golden set ----------------------------------------------
            golden = (await http.get("/api/golden-set")).json()
            reporter.check("/api/golden-set returns 30 cases", golden["total"] == 30, f"total={golden['total']}")

            # -- chat: success -------------------------------------------
            chat = (await http.post("/api/chat", json={"message": "show me orders for user 1 limit 5"})).json()
            nodes = [event["node"] for event in chat["trajectory"]]
            reporter.check(
                "chat returns the assistant message + JSON payload",
                '"row_count": 5' in chat["message"],
                chat["message"][:80],
            )
            reporter.check(
                "trajectory contains the real node sequence",
                nodes[:3] == ["classify_intent", "policy_gate", "execute_tool"],
                f"nodes={nodes}",
            )
            gate = next(event for event in chat["trajectory"] if event["node"] == "policy_gate")
            reporter.check(
                "trajectory carries the actual policy_decision",
                gate["data"]["update"].get("policy_decision") == "execute",
                f"decision={gate['data']['update'].get('policy_decision')}",
            )
            call = chat["tool_calls"][0]
            reporter.check(
                "tool inspector has name, args, status, latency, result",
                call["tool"] == "get_user_orders"
                and call["arguments"]["user_id"] == 1
                and call["status"] == "success"
                and call["error_code"] is None
                and call["latency_ms"] > 0
                and call["row_count"] == 5,
                f"{ {k: call[k] for k in ('tool', 'status', 'latency_ms', 'row_count', 'error_code')} }",
            )
            reporter.check(
                "usage reports tokens for the budget meter",
                chat["usage"]["tokens_used"] == TOKENS_PER_CALL and chat["usage"]["token_budget"] == 50_000,
                f"usage={chat['usage']}",
            )

            # -- chat: not_found ------------------------------------------
            nf = (await http.post("/api/chat", json={"message": "show me the orders for user 999"})).json()
            reporter.check(
                "not_found surfaces JSON-RPC -32001 to the inspector",
                nf["tool_calls"][0]["error_code"] == -32001 and nf["state"]["execution_outcome"] == "not_found",
                f"code={nf['tool_calls'][0]['error_code']} outcome={nf['state']['execution_outcome']}",
            )
            reporter.check("not_found message is deterministic", "999" in nf["message"], nf["message"][:70])

            # -- chat: clarify --------------------------------------------
            clarify = (await http.post("/api/chat", json={"message": "show me some orders"})).json()
            gate = next(event for event in clarify["trajectory"] if event["node"] == "policy_gate")
            reporter.check(
                "clarify comes from the policy gate, not from a guess",
                gate["data"]["update"].get("policy_decision") == "clarify"
                and clarify["tool_calls"] == []
                and clarify["state"]["missing_arguments"] == ["user_id"],
                f"decision={gate['data']['update'].get('policy_decision')} missing={clarify['state']['missing_arguments']}",
            )

            # -- chat: greeting routes to the chat node --------------------
            greeting = (await http.post("/api/chat", json={"message": "hi there"})).json()
            nodes = [event["node"] for event in greeting["trajectory"]]
            gate = next(event for event in greeting["trajectory"] if event["node"] == "policy_gate")
            reporter.check(
                "greeting routes policy_gate -> generate_chat_response (no tool node)",
                gate["data"]["update"].get("policy_decision") == "chat"
                and nodes == ["classify_intent", "policy_gate", "generate_chat_response"],
                f"decision={gate['data']['update'].get('policy_decision')} nodes={nodes}",
            )
            reporter.check(
                "chat reply is conversational, lists the tools and makes no tool call",
                "get_user_orders" in greeting["message"]
                and greeting["tool_calls"] == []
                and greeting["state"]["execution_outcome"] == "success",
                greeting["message"][:110],
            )
            reporter.check(
                "chat tokens are billed to the budget meter",
                greeting["usage"]["tokens_used"] == TOKENS_PER_CALL + 100,
                f"tokens={greeting['usage']['tokens_used']}",
            )

            # -- chat: capability question --------------------------------
            capability = (await http.post("/api/chat", json={"message": "what can you do?"})).json()
            reporter.check(
                "capability question also routes to chat",
                capability["state"]["policy_decision"] == "chat"
                and "get_revenue_by_region" in capability["message"],
                f"decision={capability['state']['policy_decision']}",
            )

            # -- SSE stream ------------------------------------------------
            frames: list[dict[str, Any]] = []
            async with http.stream(
                "GET", "/api/chat/stream", params={"message": "show me orders for user 1 limit 5"}
            ) as response:
                reporter.check(
                    "SSE stream uses text/event-stream",
                    response.headers.get("content-type", "").startswith("text/event-stream"),
                    response.headers.get("content-type", ""),
                )
                async for line in response.aiter_lines():
                    if line.startswith("data: "):
                        frames.append(json.loads(line[6:]))

            stream_nodes = [frame["node"] for frame in frames]
            reporter.check(
                "SSE emits one frame per node and a terminal done",
                stream_nodes[:3] == ["classify_intent", "policy_gate", "execute_tool"] and stream_nodes[-1] == "done",
                f"nodes={stream_nodes}",
            )
            done = frames[-1]["data"]
            reporter.check(
                "done frame carries state + tool calls",
                done.get("state", {}).get("execution_outcome") == "success" and len(done.get("tool_calls", [])) == 1,
                f"outcome={done.get('state', {}).get('execution_outcome')} calls={len(done.get('tool_calls', []))}",
            )

            # -- evaluation: perfect model --------------------------------
            oracle = PromptRoutedLLM(exact=oracle_script(), default=intent("none", {}))
            oracle_app = create_app(lambda: oracle, settings=build_settings())
            async with oracle_app.router.lifespan_context(oracle_app):
                oracle_transport = httpx.ASGITransport(app=oracle_app)
                async with httpx.AsyncClient(
                    transport=oracle_transport, base_url="http://panel", timeout=120.0
                ) as oracle_http:
                    report = (await oracle_http.post("/api/evaluate", json={})).json()

            reporter.check(
                "evaluate scores a perfect run at 30/30",
                report["passed"] == 30 and report["total"] == 30 and report["accuracy"] == 1.0,
                f"{report['passed']}/{report['total']} acc={report['accuracy']}",
            )
            labels = report["confusion_matrix"]["labels"]
            matrix = report["confusion_matrix"]["matrix"]
            reporter.check(
                "confusion matrix is a square expected-by-actual grid",
                len(matrix) == len(labels) and all(len(row) == len(labels) for row in matrix),
                f"labels={labels}",
            )
            diagonal = sum(matrix[index][index] for index in range(len(labels)))
            reporter.check("perfect run is perfectly diagonal", diagonal == 30, f"diagonal={diagonal}")
            self_recovered = next(case for case in report["cases"] if case["id"] == "007")
            reporter.check(
                "case 007 (limit 500) proves the retry loop recovered",
                self_recovered["passed"] and self_recovered["retry_count"] == 1,
                f"retries={self_recovered['retry_count']} passed={self_recovered['passed']}",
            )
            reporter.check(
                "evaluation reports zero failures on a perfect run",
                report["failures"] == [],
                f"failures={len(report['failures'])}",
            )

            # -- evaluation: one-tool model (proves scoring is not vacuous) --
            lazy = PromptRoutedLLM(default=intent("get_user_orders", {"user_id": 1}))
            lazy_app = create_app(lambda: lazy, settings=build_settings())
            async with lazy_app.router.lifespan_context(lazy_app):
                lazy_transport = httpx.ASGITransport(app=lazy_app)
                async with httpx.AsyncClient(
                    transport=lazy_transport, base_url="http://panel", timeout=120.0
                ) as lazy_http:
                    lazy_report = (await lazy_http.post("/api/evaluate", json={"limit": 30})).json()

            reporter.check(
                "a one-tool model scores low (scoring is not vacuous)",
                lazy_report["accuracy"] < 0.5 and len(lazy_report["failures"]) > 0,
                f"accuracy={lazy_report['accuracy']} failures={len(lazy_report['failures'])}",
            )
            reporter.check(
                "failures carry the model's reasoning for review",
                all("reasoning" in failure for failure in lazy_report["failures"]),
                f"first={lazy_report['failures'][0]['reasoning'] if lazy_report['failures'] else '-'}",
            )

            # -- error handling: no API key --------------------------------
            from main import ConfigurationError

            def broken_factory() -> Any:
                raise ConfigurationError("OPENAI_API_KEY is not set.")

            broken_app = create_app(broken_factory, settings=build_settings())
            async with broken_app.router.lifespan_context(broken_app):
                broken_transport = httpx.ASGITransport(app=broken_app)
                async with httpx.AsyncClient(transport=broken_transport, base_url="http://panel") as broken_http:
                    response = await broken_http.post("/api/chat", json={"message": "hello"})
                    tools_response = await broken_http.get("/api/tools")

            reporter.check(
                "chat returns 503 with an actionable message when the LLM is unavailable",
                response.status_code == 503 and "OPENAI_API_KEY" in json.dumps(response.json()),
                f"status={response.status_code}",
            )
            reporter.check(
                "tool catalogue still works without an LLM key",
                tools_response.status_code == 200,
                f"status={tools_response.status_code}",
            )

            # -- CORS -----------------------------------------------------
            preflight = await http.options(
                "/api/chat",
                headers={
                    "Origin": "http://localhost:5173",
                    "Access-Control-Request-Method": "POST",
                },
            )
            reporter.check(
                "CORS allows the Vite dev origin",
                preflight.headers.get("access-control-allow-origin") == "http://localhost:5173",
                f"allow-origin={preflight.headers.get('access-control-allow-origin')}",
            )

    return reporter.summary()


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
