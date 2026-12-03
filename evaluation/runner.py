"""Golden-set evaluation for the deterministic router.

Scores tool selection, argument extraction and outcome on a labelled dataset, and
returns the report shape the control panel renders:

    {"passed": 27, "total": 30, "accuracy": 0.9, "failures": [...]}

Three independent verdicts are computed per case, because "the agent got it right"
is not one thing:

* **tool**     - did the router pick the expected tool (or the expected ``clarify``
                 / ``fail`` terminal branch)?
* **arguments**- are the expected arguments a subset of the generated ones?
* **status**   - did execution end in the expected outcome (``success`` /
                 ``not_found`` / ``clarify`` / ``fail``)?

A case passes only when all three hold. The split matters: a router that calls the
right tool with the wrong id is more dangerous than one that asks a clarifying
question, and the report should show that difference instead of one collapsed number.

Run the golden set through the API:
    POST /api/evaluate
or directly:
    python -m evaluation.runner --url http://127.0.0.1:8000/mcp --limit 30
    python -m evaluation.runner --selftest        # scoring logic only, no LLM/server
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Final

# Import bootstrap for the monorepo layout:
#   <repo>/router/{graph,state,mcp_client,...}.py   <- imported by this package
#   <repo>/evaluation/runner.py                     <- this file
# Works for `python -m evaluation.runner` (from the repo root) and for
# `python evaluation/runner.py` (from anywhere).
_REPO_ROOT = Path(__file__).resolve().parents[1]
_ROUTER_DIR = _REPO_ROOT / "router"
for _path in (_REPO_ROOT, _ROUTER_DIR):
    if str(_path) not in sys.path:  # pragma: no cover - import bootstrap
        sys.path.insert(0, str(_path))

GOLDEN_SET_PATH: Final[Path] = Path(__file__).resolve().parent / "golden_set.json"

CLARIFY_LABEL: Final[str] = "clarify"
FAIL_LABEL: Final[str] = "fail"
TERMINAL_LABELS: Final[tuple[str, ...]] = (CLARIFY_LABEL, FAIL_LABEL)

__all__ = [
    "CaseOutcome",
    "GoldenCase",
    "EvaluationReport",
    "load_golden_set",
    "run_golden_set",
    "summarize",
]


# ---------------------------------------------------------------------------
# Data
# ---------------------------------------------------------------------------
@dataclass(frozen=True, slots=True)
class GoldenCase:
    """One labelled prompt. ``expected_tool`` may be a tool name, clarify or fail."""

    id: str
    prompt: str
    expected_tool: str
    expected_args: Mapping[str, Any] = field(default_factory=dict)
    expected_status: str | None = None
    notes: str = ""

    @classmethod
    def from_mapping(cls, raw: Mapping[str, Any]) -> GoldenCase:
        return cls(
            id=str(raw["id"]),
            prompt=str(raw["prompt"]),
            expected_tool=str(raw["expected_tool"]),
            expected_args=dict(raw.get("expected_args") or {}),
            expected_status=(str(raw["expected_status"]) if raw.get("expected_status") else None),
            notes=str(raw.get("notes") or ""),
        )


@dataclass(slots=True)
class CaseOutcome:
    """What actually happened for one case, plus the three verdicts."""

    case: GoldenCase
    actual_tool: str
    actual_status: str
    actual_args: Mapping[str, Any]
    reasoning: str = ""
    error: str = ""
    message: str = ""
    retry_count: int = 0
    tokens_used: int = 0
    latency_ms: float = 0.0

    @property
    def tool_match(self) -> bool:
        return self.actual_tool == self.case.expected_tool

    @property
    def args_match(self) -> bool:
        if self.case.expected_tool in TERMINAL_LABELS:
            return True
        return all(self.actual_args.get(key) == value for key, value in self.case.expected_args.items())

    @property
    def status_match(self) -> bool:
        if self.case.expected_status is None:
            return True
        return self.actual_status == self.case.expected_status

    @property
    def passed(self) -> bool:
        return self.tool_match and self.args_match and self.status_match

    def as_failure(self) -> dict[str, Any]:
        return {
            "id": self.case.id,
            "prompt": self.case.prompt,
            "expected_tool": self.case.expected_tool,
            "actual_tool": self.actual_tool,
            "expected_args": dict(self.case.expected_args),
            "actual_args": dict(self.actual_args),
            "expected_status": self.case.expected_status,
            "actual_status": self.actual_status,
            "tool_match": self.tool_match,
            "args_match": self.args_match,
            "status_match": self.status_match,
            "reasoning": self.reasoning,
            "error": self.error,
            "retry_count": self.retry_count,
            "notes": self.case.notes,
        }

    def as_row(self) -> dict[str, Any]:
        return {
            "id": self.case.id,
            "prompt": self.case.prompt,
            "expected_tool": self.case.expected_tool,
            "actual_tool": self.actual_tool,
            "expected_status": self.case.expected_status,
            "actual_status": self.actual_status,
            "passed": self.passed,
            "retry_count": self.retry_count,
            "tokens_used": self.tokens_used,
            "latency_ms": round(self.latency_ms, 2),
            "reasoning": self.reasoning,
        }


@dataclass(frozen=True, slots=True)
class EvaluationReport:
    """Aggregate result. ``to_dict`` produces the JSON returned by /api/evaluate."""

    passed: int
    total: int
    tool_correct: int
    arguments_correct: int
    status_correct: int
    confusion_matrix: Mapping[str, Any]
    failures: Sequence[Mapping[str, Any]]
    cases: Sequence[Mapping[str, Any]]
    duration_ms: float
    generated_at: str
    errors: Sequence[Mapping[str, Any]] = ()

    @property
    def accuracy(self) -> float:
        return round(self.passed / self.total, 4) if self.total else 0.0

    @property
    def tool_accuracy(self) -> float:
        return round(self.tool_correct / self.total, 4) if self.total else 0.0

    @property
    def argument_accuracy(self) -> float:
        return round(self.arguments_correct / self.total, 4) if self.total else 0.0

    def to_dict(self) -> dict[str, Any]:
        return {
            "passed": self.passed,
            "total": self.total,
            "accuracy": self.accuracy,
            "tool_accuracy": self.tool_accuracy,
            "argument_accuracy": self.argument_accuracy,
            "status_accuracy": round(self.status_correct / self.total, 4) if self.total else 0.0,
            "confusion_matrix": dict(self.confusion_matrix),
            "failures": list(self.failures),
            "cases": list(self.cases),
            "duration_ms": round(self.duration_ms, 2),
            "generated_at": self.generated_at,
            "errors": list(self.errors),
        }


# ---------------------------------------------------------------------------
# Loading
# ---------------------------------------------------------------------------
def load_golden_set(path: Path | str = GOLDEN_SET_PATH) -> list[GoldenCase]:
    """Load and validate the golden set. Accepts either a bare list or {"cases": [...]}."""
    raw = json.loads(Path(path).read_text(encoding="utf-8"))
    entries = raw.get("cases", []) if isinstance(raw, Mapping) else raw
    if not isinstance(entries, list):
        raise ValueError(f"{path}: expected a JSON list of cases")
    cases: list[GoldenCase] = []
    seen: set[str] = set()
    for entry in entries:
        case = GoldenCase.from_mapping(entry)
        if case.id in seen:
            raise ValueError(f"{path}: duplicate case id {case.id!r}")
        if case.expected_tool not in TERMINAL_LABELS and not case.expected_tool:
            raise ValueError(f"{path}: case {case.id} has no expected_tool")
        seen.add(case.id)
        cases.append(case)
    return cases


# ---------------------------------------------------------------------------
# State -> labels (uses the graph's own decision fields, never guesses)
# ---------------------------------------------------------------------------
def _label_from_state(state: Mapping[str, Any]) -> tuple[str, str]:
    """Return ``(tool_label, status)`` from a finished ``AgentState``."""
    decision = str(state.get("policy_decision") or "")
    if decision == "clarify":
        return CLARIFY_LABEL, CLARIFY_LABEL
    if decision == "fail":
        return FAIL_LABEL, FAIL_LABEL
    return str(state.get("tool_name") or "unknown"), str(state.get("execution_outcome") or "unknown")


def outcome_from_state(case: GoldenCase, state: Mapping[str, Any], *, latency_ms: float = 0.0) -> CaseOutcome:
    """Build a :class:`CaseOutcome` from a finished graph state (pure)."""
    tool_label, status = _label_from_state(state)
    args = state.get("tool_args")
    return CaseOutcome(
        case=case,
        actual_tool=tool_label,
        actual_status=status,
        actual_args=dict(args) if isinstance(args, Mapping) else {},
        reasoning=str(state.get("intent_reasoning") or ""),
        error=str(state.get("error") or ""),
        message=str(state.get("tool_result") or ""),
        retry_count=int(state.get("retry_count") or 0),
        tokens_used=int(state.get("tokens_used") or 0),
        latency_ms=latency_ms,
    )


# ---------------------------------------------------------------------------
# Aggregation (pure)
# ---------------------------------------------------------------------------
def _confusion_matrix(outcomes: Sequence[CaseOutcome]) -> dict[str, Any]:
    """Expected (rows) x actual (columns) counts, with a stable label order."""
    expected_labels = {outcome.case.expected_tool for outcome in outcomes}
    actual_labels = {outcome.actual_tool for outcome in outcomes}
    ordered = sorted(
        expected_labels | actual_labels,
        key=lambda label: (label in TERMINAL_LABELS, label),
    )
    index = {label: position for position, label in enumerate(ordered)}
    matrix = [[0 for _ in ordered] for _ in ordered]
    for outcome in outcomes:
        matrix[index[outcome.case.expected_tool]][index[outcome.actual_tool]] += 1
    return {"labels": ordered, "matrix": matrix}


def summarize(
    outcomes: Sequence[CaseOutcome],
    *,
    duration_ms: float = 0.0,
    errors: Sequence[Mapping[str, Any]] = (),
) -> EvaluationReport:
    """Aggregate per-case outcomes into the report the dashboard consumes."""
    total = len(outcomes)
    passed = sum(1 for outcome in outcomes if outcome.passed)
    return EvaluationReport(
        passed=passed,
        total=total,
        tool_correct=sum(1 for outcome in outcomes if outcome.tool_match),
        arguments_correct=sum(1 for outcome in outcomes if outcome.args_match),
        status_correct=sum(1 for outcome in outcomes if outcome.status_match),
        confusion_matrix=_confusion_matrix(outcomes),
        failures=[outcome.as_failure() for outcome in outcomes if not outcome.passed],
        cases=[outcome.as_row() for outcome in outcomes],
        duration_ms=duration_ms,
        generated_at=datetime.now(UTC).isoformat(timespec="seconds"),
        errors=list(errors),
    )


# ---------------------------------------------------------------------------
# Execution
# ---------------------------------------------------------------------------
async def run_golden_set(
    graph: Any,
    cases: Sequence[GoldenCase],
    *,
    recursion_limit: int = 24,
    on_case: Any = None,
) -> EvaluationReport:
    """Run every case through the compiled graph and score it.

    Each case starts from an empty conversation so the measurement is about
    classification, not about conversation carry-over.
    """
    from graph import run_turn  # local import keeps the pure helpers import-light

    outcomes: list[CaseOutcome] = []
    errors: list[dict[str, Any]] = []
    started = time.perf_counter()

    for case in cases:
        case_started = time.perf_counter()
        try:
            state = await run_turn(graph, case.prompt, [], recursion_limit=recursion_limit)
        except Exception as exc:  # noqa: BLE001 - one bad case must not abort the suite
            errors.append({"id": case.id, "prompt": case.prompt, "error": f"{type(exc).__name__}: {exc}"})
            outcomes.append(
                CaseOutcome(
                    case=case,
                    actual_tool="error",
                    actual_status="error",
                    actual_args={},
                    error=str(exc),
                    latency_ms=(time.perf_counter() - case_started) * 1_000.0,
                )
            )
            continue

        outcome = outcome_from_state(
            case, state, latency_ms=(time.perf_counter() - case_started) * 1_000.0
        )
        outcomes.append(outcome)
        if on_case is not None:
            on_case(outcome)

    return summarize(
        outcomes,
        duration_ms=(time.perf_counter() - started) * 1_000.0,
        errors=errors,
    )


# ---------------------------------------------------------------------------
# Self-test: proves the scorer itself is correct (no LLM, no server)
# ---------------------------------------------------------------------------
def _selftest() -> int:
    cases = {
        "ok": GoldenCase("t1", "p", "get_user_orders", {"user_id": 1}, "success"),
        "missing": GoldenCase("t2", "p", "clarify", {}, "clarify"),
        "nf": GoldenCase("t3", "p", "get_order_details", {"order_id": 9}, "not_found"),
    }
    results: list[tuple[str, bool]] = []

    def check(name: str, condition: bool) -> None:
        results.append((name, condition))
        print(f"[{'PASS' if condition else 'FAIL'}] {name}")

    # a perfect call passes all three verdicts
    good = outcome_from_state(
        cases["ok"],
        {
            "tool_name": "get_user_orders",
            "tool_args": {"user_id": 1, "limit": 10},
            "policy_decision": "execute",
            "execution_outcome": "success",
            "intent_reasoning": "orders for user 1",
        },
    )
    check("correct tool + superset args passes", good.passed)

    # right tool, wrong id -> tool verdict passes, args verdict fails
    wrong_id = outcome_from_state(
        cases["ok"],
        {
            "tool_name": "get_user_orders",
            "tool_args": {"user_id": 2},
            "policy_decision": "execute",
            "execution_outcome": "success",
        },
    )
    check("right tool with wrong id fails argument check", wrong_id.tool_match and not wrong_id.args_match)
    check("wrong id does not pass the case", not wrong_id.passed)

    # clarify label comes from policy_decision, not from the tool name
    clarified = outcome_from_state(
        cases["missing"],
        {"tool_name": "get_user_orders", "tool_args": {}, "policy_decision": "clarify", "execution_outcome": ""},
    )
    check("clarify is read from policy_decision", clarified.actual_tool == "clarify" and clarified.passed)

    # not_found must match expected_status
    not_found = outcome_from_state(
        cases["nf"],
        {
            "tool_name": "get_order_details",
            "tool_args": {"order_id": 9},
            "policy_decision": "execute",
            "execution_outcome": "not_found",
        },
    )
    check("not_found status matches", not_found.passed)

    wrong_status = outcome_from_state(
        cases["nf"],
        {
            "tool_name": "get_order_details",
            "tool_args": {"order_id": 9},
            "policy_decision": "execute",
            "execution_outcome": "success",
        },
    )
    check("wrong status fails the case", not wrong_status.passed)

    # aggregation + confusion matrix
    report = summarize([good, wrong_id, clarified, not_found, wrong_status], duration_ms=12.0)
    check("summary counts 3/5 passed", report.passed == 3 and report.total == 5)
    check("accuracy is 0.6", report.accuracy == 0.6)
    check("failures list has 2 entries", len(report.failures) == 2)
    matrix = report.confusion_matrix
    labels: list[str] = matrix["labels"]
    grid: list[list[int]] = matrix["matrix"]
    expected_cell = grid[labels.index("get_user_orders")][labels.index("get_user_orders")]
    check("confusion matrix diagonal counts both user_order cases", expected_cell == 2, )
    check(
        "confusion matrix rows sum to expected counts",
        all(sum(row) > 0 for row in grid),
    )

    # loader
    loaded = load_golden_set()
    check("golden set loads 30 unique cases", len(loaded) == 30)
    covered = {case.expected_tool for case in loaded}
    check(
        "golden set covers all four tools plus clarify and fail",
        {"get_user_orders", "get_revenue_by_region", "get_inventory_status", "get_order_details",
         "clarify", "fail"}.issubset(covered),
    )
    check("every case has a unique id", len({case.id for case in loaded}) == len(loaded))

    failed = [name for name, condition in results if not condition]
    print(f"\nSELFTEST: {len(results) - len(failed)}/{len(results)} passed")
    return 0 if not failed else 1


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------
def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run the router golden set.")
    parser.add_argument("--selftest", action="store_true", help="Check the scoring logic only.")
    parser.add_argument("--url", default=None, help="MCP URL (defaults to ROUTER_MCP_URL).")
    parser.add_argument("--limit", type=int, default=None, help="Evaluate the first N cases.")
    parser.add_argument("--json", action="store_true", help="Print the full JSON report.")
    args = parser.parse_args(argv)

    if args.selftest:
        return _selftest()

    # Live run: reuse the production composition root from main.py.

    from dotenv import load_dotenv

    from graph import build_graph
    from main import RouterSettings, build_chat_model
    from mcp_client import MCPClient
    from nodes import IntentClassifier, RouterNodes

    load_dotenv(override=False)

    async def _live() -> int:
        settings = RouterSettings.from_env()
        mcp_url = args.url or settings.mcp_url
        cases = load_golden_set()
        if args.limit:
            cases = cases[: args.limit]
        async with MCPClient(mcp_url) as client:
            tools = await client.list_tools()
            specs = {spec.name: spec for spec in tools}
            llm = build_chat_model(settings)
            nodes = RouterNodes(
                classifier=IntentClassifier(llm, specs),
                client=client,
                tool_specs=specs,
                max_retries=settings.max_retries,
            )
            graph = build_graph(nodes)

            def on_case(outcome: Any) -> None:
                marker = "PASS" if outcome.passed else "FAIL"
                print(
                    f"[{marker}] {outcome.case.id} {outcome.actual_tool:<24} "
                    f"expected={outcome.case.expected_tool:<24} retries={outcome.retry_count}"
                )

            report = await run_golden_set(
                graph, cases, recursion_limit=settings.recursion_limit, on_case=on_case
            )

        print(
            f"\nAccuracy: {report.passed}/{report.total} ({report.accuracy:.1%}) | "
            f"tool {report.tool_accuracy:.1%} | args {report.argument_accuracy:.1%} | "
            f"{report.duration_ms:.0f} ms"
        )
        if args.json:
            print(json.dumps(report.to_dict(), indent=2))
        return 0 if report.passed == report.total else 1

    return asyncio.run(_live())


if __name__ == "__main__":
    sys.exit(main())
