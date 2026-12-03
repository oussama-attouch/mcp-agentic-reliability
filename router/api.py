"""FastAPI control-plane wrapper for the Phase 2 router.

This module is pure composition: it owns one MCP session and one compiled graph,
then exposes them over HTTP for the React control panel. No node, edge, prompt or
policy rule is re-implemented here.

Endpoints
---------
GET  /api/health        liveness + config (MCP, LLM, budget, guardrails)
GET  /api/tools         proxies ``tools/list`` from the MCP server
GET  /api/golden-set    the 30 labelled cases (for the eval panel)
POST /api/chat          run one turn, return message + full trajectory
GET  /api/chat/stream   same turn, streamed as Server-Sent Events
POST /api/evaluate      run the golden set and return accuracy + failures

Run from the ``router/`` directory:
    uvicorn api:app --host 127.0.0.1 --port 8001
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import sys
import time
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, Final

from fastapi import FastAPI, HTTPException, Query
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, ConfigDict, Field

# `uvicorn api:app` does not read .env by itself; load it before the app (and
# therefore RouterSettings) is constructed. Real environment variables win.
from dotenv import load_dotenv

load_dotenv(override=False)

# Monorepo bootstrap: this service is started from <repo>/router, while the
# evaluation harness lives in the sibling <repo>/evaluation package.
_REPO_ROOT = Path(__file__).resolve().parents[1]
if str(_REPO_ROOT) not in sys.path:  # pragma: no cover - import bootstrap
    sys.path.insert(0, str(_REPO_ROOT))

from evaluation.runner import load_golden_set, run_golden_set
from graph import build_graph
from main import ConfigurationError, RouterSettings, build_chat_model
from mcp_client import MCPClient, MCPConnectionError
from nodes import IntentClassifier, RouterNodes
from state import ToolSpec
from telemetry import RecordingMCPClient, run_graph_events, sse_event

logger = logging.getLogger("router.api")

DEFAULT_CORS_ORIGINS: Final[tuple[str, ...]] = (
    "http://localhost:5173",
    "http://127.0.0.1:5173",
)
DEFAULT_TOKEN_BUDGET: Final[int] = 60_000

#: The LLM factory shape allows injecting a scripted model in tests without
#: touching the production path.
LLMFactory = Callable[[], Any]


# ---------------------------------------------------------------------------
# Request models (extra="forbid": the dashboard is the only client, keep it strict)
# ---------------------------------------------------------------------------
class ChatRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    message: str = Field(..., min_length=1, max_length=4_000, description="User message.")


class EvaluateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    limit: int | None = Field(
        default=None, ge=1, le=200, description="Evaluate only the first N golden cases."
    )
    include_cases: bool = Field(
        default=True, description="Include the per-case rows in the response."
    )


# ---------------------------------------------------------------------------
# Runtime: one MCP session + one compiled graph per process
# ---------------------------------------------------------------------------
class Runtime:
    """Owns the long-lived dependencies. Reconnects on demand if MCP dropped."""

    def __init__(self, settings: RouterSettings, llm_factory: LLMFactory | None, token_budget: int) -> None:
        self.settings = settings
        self.token_budget = token_budget
        self._llm_factory = llm_factory

        self._client = MCPClient(settings.mcp_url)
        self.recorder = RecordingMCPClient(self._client)
        self.tool_specs: dict[str, ToolSpec] = {}
        self.graph: Any | None = None
        self.llm_error: str | None = None
        self._llm: Any | None = None
        self.lock = asyncio.Lock()

    # -- readiness ----------------------------------------------------------
    @property
    def mcp_connected(self) -> bool:
        return self._client.connected

    @property
    def llm_ready(self) -> bool:
        return self._llm is not None

    @property
    def ready(self) -> bool:
        return self.graph is not None and self.mcp_connected

    async def start(self) -> None:
        """Best-effort warm-up: the dashboard must still load if either side is down.

        The graph (and therefore the LLM client) is built eagerly so ``/api/health``
        immediately reports ``llm.ready``. Constructing the client does not call the
        provider, so a bad key still surfaces on the first request, not here.
        """
        try:
            await self.ensure_tools()
        except MCPConnectionError as exc:
            logger.error("MCP unavailable at startup: %s", exc)
            return
        try:
            await self.ensure_graph()
        except ConfigurationError as exc:
            logger.warning("LLM not configured: %s", exc)
        except MCPConnectionError as exc:
            logger.error("MCP unavailable while building the graph: %s", exc)

    async def stop(self) -> None:
        await self._client.close()

    # -- lazy building ------------------------------------------------------
    async def ensure_tools(self) -> None:
        if self._client.connected and self.tool_specs:
            return
        await self._client.connect()
        tools = await self._client.list_tools()
        self.tool_specs = {spec.name: spec for spec in tools}
        logger.info("Tool catalogue loaded: %s", ", ".join(sorted(self.tool_specs)))

    async def ensure_graph(self) -> None:
        if self.graph is not None and self._client.connected:
            return
        await self.ensure_tools()
        if self._llm is None:
            try:
                self._llm = self._llm_factory() if self._llm_factory else build_chat_model(self.settings)
            except ConfigurationError as exc:
                self.llm_error = str(exc)
                raise
            except Exception as exc:  # noqa: BLE001 - provider construction failure
                self.llm_error = f"Could not initialise the LLM: {type(exc).__name__}: {exc}"
                raise ConfigurationError(self.llm_error) from exc
            self.llm_error = None

        classifier = IntentClassifier(self._llm, self.tool_specs)
        nodes = RouterNodes(
            classifier=classifier,
            client=self.recorder,  # type: ignore[arg-type] - duck-typed call_tool proxy
            tool_specs=self.tool_specs,
            max_retries=self.settings.max_retries,
        )
        self.graph = build_graph(nodes)
        logger.info("Router graph compiled (%d tools)", len(self.tool_specs))


def _availability_error(exc: Exception) -> HTTPException:
    """Map startup/config failures onto a 503 the UI can render."""
    if isinstance(exc, MCPConnectionError):
        return HTTPException(
            status_code=503,
            detail={"error": "mcp_unavailable", "message": str(exc)},
        )
    return HTTPException(
        status_code=503,
        detail={"error": "llm_unavailable", "message": str(exc)},
    )


def _cors_origins() -> list[str]:
    raw = os.getenv("ROUTER_CORS_ORIGINS", "")
    origins = [item.strip() for item in raw.split(",") if item.strip()]
    return origins or list(DEFAULT_CORS_ORIGINS)


def _token_budget() -> int:
    raw = os.getenv("ROUTER_TOKEN_BUDGET", "")
    if not raw.strip():
        return DEFAULT_TOKEN_BUDGET
    value = int(raw)
    if value <= 0:
        raise ValueError("ROUTER_TOKEN_BUDGET must be a positive integer")
    return value


# ---------------------------------------------------------------------------
# App factory
# ---------------------------------------------------------------------------
def create_app(
    llm_factory: LLMFactory | None = None,
    *,
    settings: RouterSettings | None = None,
) -> FastAPI:
    """Build the dashboard API. ``llm_factory`` is injectable for deterministic tests."""
    resolved_settings = settings or RouterSettings.from_env()
    token_budget = _token_budget()
    runtime = Runtime(resolved_settings, llm_factory, token_budget)

    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        logging.basicConfig(
            level=logging.INFO if resolved_settings.verbose else logging.WARNING,
            format="%(asctime)s %(levelname)-7s %(name)s :: %(message)s",
            datefmt="%H:%M:%S",
        )
        logger.info(
            "Control panel API starting (mcp=%s, provider=%s, model=%s, budget=%d tokens)",
            resolved_settings.mcp_url,
            resolved_settings.provider,
            resolved_settings.model,
            token_budget,
        )
        await runtime.start()
        try:
            yield
        finally:
            await runtime.stop()
            logger.info("Control panel API stopped")

    app = FastAPI(
        title="Agentic Reliability - Control Panel API",
        version="0.3.0",
        description="HTTP wrapper around the deterministic LangGraph router.",
        lifespan=lifespan,
    )
    app.add_middleware(
        CORSMiddleware,
        allow_origins=_cors_origins(),
        allow_credentials=False,
        allow_methods=["GET", "POST", "OPTIONS"],
        allow_headers=["*"],
    )

    # -- health -------------------------------------------------------------
    @app.get("/api/health", tags=["ops"])
    async def health() -> dict[str, Any]:
        try:
            await runtime.ensure_tools()
        except MCPConnectionError as exc:
            logger.debug("health: MCP down (%s)", exc)

        return {
            "status": "ok" if runtime.ready else "degraded",
            "version": "0.3.0",
            "mcp": {
                "url": resolved_settings.mcp_url,
                "connected": runtime.mcp_connected,
                "tools": len(runtime.tool_specs),
            },
            "llm": {
                "provider": resolved_settings.provider,
                "model": resolved_settings.model,
                "ready": runtime.llm_ready,
                "error": runtime.llm_error,
            },
            "guardrails": {
                "max_retries": resolved_settings.max_retries,
                "recursion_limit": resolved_settings.recursion_limit,
            },
            "budget": {"max_tokens": token_budget},
        }

    # -- tool catalogue -----------------------------------------------------
    @app.get("/api/tools", tags=["tools"])
    async def tools() -> dict[str, Any]:
        try:
            await runtime.ensure_tools()
        except MCPConnectionError as exc:
            raise _availability_error(exc) from exc

        return {
            "server": {"url": resolved_settings.mcp_url, "connected": runtime.mcp_connected},
            "tools": [
                {
                    "name": spec.name,
                    "description": spec.description,
                    "required": list(spec.required_arguments),
                    "input_schema": dict(spec.input_schema),
                }
                for spec in sorted(runtime.tool_specs.values(), key=lambda item: item.name)
            ],
        }

    # -- golden set ---------------------------------------------------------
    @app.get("/api/golden-set", tags=["evaluation"])
    async def golden_set() -> dict[str, Any]:
        cases = load_golden_set()
        return {
            "total": len(cases),
            "cases": [
                {
                    "id": case.id,
                    "prompt": case.prompt,
                    "expected_tool": case.expected_tool,
                    "expected_args": dict(case.expected_args),
                    "expected_status": case.expected_status,
                    "notes": case.notes,
                }
                for case in cases
            ],
        }

    # -- chat (single response) --------------------------------------------
    @app.post("/api/chat", tags=["chat"])
    async def chat(payload: ChatRequest) -> dict[str, Any]:
        try:
            await runtime.ensure_graph()
        except (MCPConnectionError, ConfigurationError) as exc:
            raise _availability_error(exc) from exc

        async with runtime.lock:
            runtime.recorder.reset()
            started = time.perf_counter()
            events: list[dict[str, Any]] = []
            async for event in run_graph_events(
                runtime.graph,
                user_text=payload.message,
                recursion_limit=resolved_settings.recursion_limit,
            ):
                events.append(event)
            tool_calls = [record.to_dict() for record in runtime.recorder.drain()]

        done = events[-1]["data"] if events else {}
        state = dict(done.get("state") or {})
        return {
            "message": done.get("message", ""),
            "trajectory": [event for event in events if event["node"] != "done"],
            "tool_calls": tool_calls,
            "state": state,
            "usage": {
                "tokens_used": int(state.get("tokens_used") or 0),
                "token_budget": token_budget,
                "retry_count": int(state.get("retry_count") or 0),
            },
            "latency_ms": round((time.perf_counter() - started) * 1_000.0, 2),
        }

    # -- chat (SSE) ---------------------------------------------------------
    @app.get("/api/chat/stream", tags=["chat"])
    async def chat_stream(
        message: str = Query(..., min_length=1, max_length=4_000),
    ) -> StreamingResponse:
        """Server-Sent Events: one frame per executed node, then ``done``."""

        async def one_shot_error(exc: Exception) -> AsyncIterator[str]:
            detail = _availability_error(exc).detail
            logger.warning("stream unavailable: %s", detail)
            yield sse_event({"node": "error", "data": {"message": json.dumps(detail), "detail": detail}})
            yield sse_event({"node": "done", "data": {"message": "", "state": {}, "tool_calls": []}})

        try:
            await runtime.ensure_graph()
        except (MCPConnectionError, ConfigurationError) as exc:
            return StreamingResponse(one_shot_error(exc), media_type="text/event-stream")

        async def event_stream() -> AsyncIterator[str]:
            async with runtime.lock:
                runtime.recorder.reset()
                async for event in run_graph_events(
                    runtime.graph,
                    user_text=message,
                    recursion_limit=resolved_settings.recursion_limit,
                ):
                    if event["node"] == "done":
                        # Attach the recorded tool calls to the terminal frame.
                        event["data"]["tool_calls"] = [record.to_dict() for record in runtime.recorder.drain()]
                    yield sse_event(event)

        return StreamingResponse(
            event_stream(),
            media_type="text/event-stream",
            headers={
                "Cache-Control": "no-cache",
                "Connection": "keep-alive",
                "X-Accel-Buffering": "no",
            },
        )

    # -- evaluation ---------------------------------------------------------
    @app.post("/api/evaluate", tags=["evaluation"])
    async def evaluate(payload: EvaluateRequest | None = None) -> dict[str, Any]:
        request = payload or EvaluateRequest()
        try:
            await runtime.ensure_graph()
        except (MCPConnectionError, ConfigurationError) as exc:
            raise _availability_error(exc) from exc

        cases = load_golden_set()
        if request.limit:
            cases = cases[: request.limit]

        async with runtime.lock:
            runtime.recorder.reset()
            report = await run_golden_set(
                runtime.graph,
                cases,
                recursion_limit=resolved_settings.recursion_limit,
            )

        data = report.to_dict()
        if not request.include_cases:
            data.pop("cases", None)
        return data

    return app


app = create_app()
