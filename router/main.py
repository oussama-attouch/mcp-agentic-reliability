"""CLI entry point for the deterministic tool router.

    python main.py                      # interactive REPL
    python main.py --prompt "..."       # one-shot (repeatable --prompt)
    python main.py --list-tools         # connectivity check, no LLM key required
    python main.py --verbose            # show node-level routing traces

Configuration comes from the environment (see .env.example). The LLM is built
exactly once, the MCP session is held for the whole session, and every turn runs
through the same compiled graph - there is no agent executor anywhere.
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import os
import sys
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any, Final

from dotenv import load_dotenv
from langchain_core.messages import AIMessage, AnyMessage, HumanMessage

from graph import (
    DEFAULT_RECURSION_LIMIT,
    build_graph,
    final_answer,
    run_turn,
    state_summary,
)
from mcp_client import MCPClient, MCPConnectionError
from nodes import IntentClassifier, RouterNodes
from state import ToolSpec

logger = logging.getLogger("router.main")

DEFAULT_MCP_URL: Final[str] = "http://127.0.0.1:8000/mcp"
#: DeepSeek is the default provider; the others remain available but optional.
DEFAULT_PROVIDER: Final[str] = "deepseek"
DEFAULT_MODELS: Final[dict[str, str]] = {
    "deepseek": "deepseek-chat",          # DeepSeek V3 - strong function calling
    "openai": "gpt-4o-mini",
    "anthropic": "claude-3-5-sonnet-latest",
}
#: Assistant turns kept as context for follow-up questions.
MAX_SESSION_HISTORY: Final[int] = 8


class ConfigurationError(RuntimeError):
    """The router is misconfigured (missing key, unknown provider, bad URL)."""


# ---------------------------------------------------------------------------
# Settings
# ---------------------------------------------------------------------------
def _env_int(name: str, default: int, *, minimum: int) -> int:
    raw = os.getenv(name)
    if raw is None or raw.strip() == "":
        return default
    try:
        value = int(raw)
    except ValueError as exc:
        raise ConfigurationError(f"{name} must be an integer (got {raw!r}).") from exc
    if value < minimum:
        raise ConfigurationError(f"{name} must be >= {minimum} (got {value}).")
    return value


@dataclass(frozen=True, slots=True)
class RouterSettings:
    """Everything the router reads from the environment."""

    mcp_url: str
    provider: str
    model: str
    max_retries: int
    recursion_limit: int
    verbose: bool

    @classmethod
    def from_env(cls, *, verbose: bool = False) -> RouterSettings:
        mcp_url = os.getenv("ROUTER_MCP_URL", DEFAULT_MCP_URL).strip()
        if not mcp_url.startswith(("http://", "https://")):
            raise ConfigurationError(f"ROUTER_MCP_URL must be an http(s) URL (got {mcp_url!r}).")

        provider = os.getenv("ROUTER_PROVIDER", DEFAULT_PROVIDER).strip().lower()
        if provider not in DEFAULT_MODELS:
            raise ConfigurationError(
                f"ROUTER_PROVIDER must be one of {sorted(DEFAULT_MODELS)} (got {provider!r})."
            )
        default_model = DEFAULT_MODELS[provider]

        return cls(
            mcp_url=mcp_url,
            provider=provider,
            model=os.getenv("ROUTER_MODEL", default_model).strip() or default_model,
            max_retries=_env_int("ROUTER_MAX_RETRIES", 3, minimum=0),
            recursion_limit=_env_int("ROUTER_RECURSION_LIMIT", DEFAULT_RECURSION_LIMIT, minimum=4),
            verbose=verbose,
        )


# ---------------------------------------------------------------------------
# LLM construction (the only probabilistic dependency in the system)
# ---------------------------------------------------------------------------
def build_chat_model(settings: RouterSettings) -> Any:
    """Return a chat model with ``with_structured_output`` support.

    ``temperature=0`` and a bounded retry budget keep the one probabilistic step
    as reproducible and as cheap-to-fail as the provider allows.

    DeepSeek is the default provider. ``ChatDeepSeek`` is an OpenAI-compatible
    ``BaseChatOpenAI`` subclass, so ``with_structured_output(..., include_raw=True)``
    resolves to function calling and still exposes ``usage_metadata`` for the
    control panel's budget meter.
    """
    if settings.provider == "deepseek":
        if not os.getenv("DEEPSEEK_API_KEY"):
            raise ConfigurationError(
                "DEEPSEEK_API_KEY is not set. Copy router/.env.example to router/.env and add "
                "your key, or export DEEPSEEK_API_KEY before running."
            )
        try:
            from langchain_deepseek import ChatDeepSeek
        except ModuleNotFoundError as exc:
            raise ConfigurationError(
                "ROUTER_PROVIDER=deepseek requires langchain-deepseek: "
                "`python -m pip install langchain-deepseek`."
            ) from exc

        return ChatDeepSeek(
            model=settings.model,          # alias of model_name, e.g. deepseek-chat
            temperature=0,                 # deterministic routing
            timeout=60,
            max_retries=2,
        )

    if settings.provider == "openai":
        if not os.getenv("OPENAI_API_KEY"):
            raise ConfigurationError(
                "OPENAI_API_KEY is not set. Copy router/.env.example to router/.env and add "
                "your key, or export OPENAI_API_KEY before running."
            )
        from langchain_openai import ChatOpenAI

        return ChatOpenAI(model=settings.model, temperature=0, timeout=45, max_retries=2)

    if not os.getenv("ANTHROPIC_API_KEY"):
        raise ConfigurationError(
            "ANTHROPIC_API_KEY is not set. Add it to router/.env or export it before running."
        )
    try:
        from langchain_anthropic import ChatAnthropic
    except ModuleNotFoundError as exc:
        raise ConfigurationError(
            "ROUTER_PROVIDER=anthropic requires langchain-anthropic: "
            "`python -m pip install langchain-anthropic`."
        ) from exc
    return ChatAnthropic(model=settings.model, temperature=0, timeout=45, max_retries=2)


# ---------------------------------------------------------------------------
# Session
# ---------------------------------------------------------------------------
def _print_banner(settings: RouterSettings, tool_specs: Sequence[ToolSpec]) -> None:
    print(f"MCP server : {settings.mcp_url}")
    print(f"LLM        : {settings.provider}:{settings.model} (temperature=0)")
    print(f"Guardrails : max_retries={settings.max_retries}, recursion_limit={settings.recursion_limit}")
    print(f"Tools      : {', '.join(sorted(spec.name for spec in tool_specs))}")
    print()


def _print_tools(tool_specs: Sequence[ToolSpec]) -> None:
    for spec in sorted(tool_specs, key=lambda item: item.name):
        required = ", ".join(spec.required_arguments) or "none"
        print(f"- {spec.name} (required: {required})")
        print(f"    {spec.description}")


async def _run_turn_with_history(
    graph: Any,
    settings: RouterSettings,
    user_text: str,
    history: list[AnyMessage],
) -> dict[str, Any]:
    state = await run_turn(
        graph,
        user_text,
        history,
        recursion_limit=settings.recursion_limit,
    )
    answer = final_answer(state)
    print(f"\nassistant> {answer}\n")
    if settings.verbose:
        print(f"[trace] {state_summary(state)}", file=sys.stderr)

    history.extend([HumanMessage(content=user_text), AIMessage(content=answer)])
    # Keep the rolling window bounded so prompts stay small.
    del history[:-MAX_SESSION_HISTORY]
    return state


async def run(settings: RouterSettings, *, prompts: Sequence[str], list_tools_only: bool) -> int:
    async with MCPClient(settings.mcp_url) as client:
        tools: list[ToolSpec] = await client.list_tools()
        tool_specs = {spec.name: spec for spec in tools}
        _print_banner(settings, tools)

        if list_tools_only:
            _print_tools(tools)
            return 0

        classifier = IntentClassifier(build_chat_model(settings), tool_specs)
        nodes = RouterNodes(
            classifier=classifier,
            client=client,
            tool_specs=tool_specs,
            max_retries=settings.max_retries,
        )
        graph = build_graph(nodes)
        history: list[AnyMessage] = []

        for prompt in prompts:
            print(f"\nyou> {prompt}")
            await _run_turn_with_history(graph, settings, prompt, history)

        if prompts:
            return 0

        # Interactive REPL: input() runs in a worker thread so the MCP session's
        # background tasks keep draining while we wait for the user.
        while True:
            try:
                user_text = (await asyncio.to_thread(input, "you> ")).strip()
            except (EOFError, KeyboardInterrupt):
                print("\nBye.")
                return 0
            if not user_text:
                continue
            if user_text.lower() in {"exit", "quit", ":q"}:
                print("Bye.")
                return 0
            await _run_turn_with_history(graph, settings, user_text, history)


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------
def parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Deterministic LangGraph tool router for the analytics MCP server."
    )
    parser.add_argument(
        "--prompt",
        action="append",
        default=None,
        metavar="TEXT",
        help="Run one prompt and exit. Repeat the flag to run several prompts in one session.",
    )
    parser.add_argument(
        "--list-tools",
        action="store_true",
        help="Connect to the MCP server, print its tool catalogue and exit (no LLM key needed).",
    )
    parser.add_argument("--verbose", action="store_true", help="Log node-level routing decisions.")
    return parser.parse_args(argv)


def main(argv: Sequence[str] | None = None) -> int:
    args = parse_args(argv)
    load_dotenv(override=False)

    logging.basicConfig(
        level=logging.INFO if args.verbose else logging.WARNING,
        format="%(asctime)s %(levelname)-7s %(name)s :: %(message)s",
        datefmt="%H:%M:%S",
    )

    try:
        settings = RouterSettings.from_env(verbose=args.verbose)
        return asyncio.run(
            run(settings, prompts=args.prompt or (), list_tools_only=args.list_tools)
        )
    except ConfigurationError as exc:
        print(f"[configuration error] {exc}", file=sys.stderr)
        return 2
    except MCPConnectionError as exc:
        print(f"[mcp error] {exc}", file=sys.stderr)
        return 3
    except KeyboardInterrupt:
        print("\nInterrupted.")
        return 130


if __name__ == "__main__":
    sys.exit(main())
