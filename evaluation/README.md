# Why the golden set matters (the 30-line version)

1. "Vibes" is not a metric. A demo that works once on the happy path tells you nothing about
   the next 100 requests.
2. The golden set is 30 prompts with a **human-labelled** expected tool, expected arguments and
   expected outcome — written before looking at model output, so it cannot be reverse-engineered.
3. It turns "the agent seems fine" into **27/30 = 90.0% tool-selection accuracy**, a number that
   moves when the prompt changes and gets caught when it regresses.
4. It is a **regression gate**, not a demo: change the classifier prompt, swap the model, bump the
   schema — re-run `POST /api/evaluate` and diff the report.
5. It measures **tool selection and argument extraction separately**, because they fail differently.
   Right tool with the wrong `user_id` is the dangerous case; picking the wrong tool is obvious.
6. It measures **outcome**, not just routing: `not_found` must stay terminal, `clarify` must be a
   question, `fail` must be a refusal.
7. It pins the **edge cases that pushy models get wrong**: missing required args (must clarify,
   never invent an id), ambiguous referents, write requests, out-of-scope questions.
8. It pins the **anti-hallucination case**: a prompt naming a non-existent procedure must be
   refused, not mapped onto a real tool.
9. It pins **self-correction**: case 007 sends `limit=500`, the server rejects it with `-32602`,
   and the case only passes if the retry loop recovers with a valid call.
10. It produces a **confusion matrix** (expected × actual), so misroutes cluster visibly —
   e.g. `get_order_details` being picked for order-related prompts that want `get_user_orders`.
11. Failures are captured **with the model's own `reasoning`**, so triage is a prompt review,
    not a re-run of the demo in front of an audience.
12. It runs against the **real MCP server and real graph** — DuckDB, JSON-RPC codes, policy gate —
    not a mocked tool layer.
13. It is **cheap and offline-capable**: the runner can be driven by an injected scripted model
    (`verify_api.py`) so the scoring path is itself tested with no API key or network.
14. The scorer has its **own self-test** (`python -m evaluation.runner --selftest`): it proves the
    metric is computed correctly before it is trusted.
15. The scoring is deliberately **not vacuous**: a one-tool model scores 0.067, and the report shows
    the failures — a scorer that can only return 100% is worthless.
16. It separates **accuracy from latency and cost**: the report carries per-case latency and tokens,
    because the cheapest wrong answer is still wrong.
17. It makes the retry cap **visible**: the report shows `retry_count` per case, so a model that
    "passes" by thrashing the retry loop is caught.
18. It supports the interview claim **"I measure tool-selection accuracy on a labelled dataset"**
    with a number, a matrix and a failure list instead of an anecdote.
19. It is the same artifact a team would use to decide **model upgrades**: run it on the candidate,
    compare accuracy and cost, then argue with data.
20. It is a **shared contract**: PMs can read the prompts, engineers read the failures, both agree
    on what "correct" means before the model is blamed.
21. It produces **CI-integrated evidence**: the endpoint returns JSON, so a pipeline can fail a
    build when accuracy drops below a threshold.
22. It exposes the **difference between model error and system error**: `passed` requires the whole
    pipeline (validation → policy → MCP → JSON-RPC) to behave, so infrastructure regressions fail
    the suite too.
23. Coverage is **intentional**: 8 `get_user_orders`, 4 `get_order_details`, 6
    `get_revenue_by_region`, 6 `get_inventory_status`, 3 `clarify`, 3 `fail`
    (counts verified against `golden_set.json`).
24. It includes **paraphrase pairs** ("What orders does user 7 have?" vs "Show me user 1's recent
    orders") to measure robustness to phrasing, not memorisation.
25. It includes **negative controls**: out-of-scope prompts whose correct behaviour is a refusal.
26. It keeps the **taxonomy explicit**: `expected_tool` is a tool name or the terminal label
    `clarify` / `fail`, so a refusal is scored as a success, not as a missing tool.
27. It is **small on purpose (n=30)**: a smoke suite that runs in seconds and is read end-to-end;
    it is not a statistically powered benchmark, and the README says so instead of overclaiming.
28. Scaling plan is explicit: grow to 200+ cases with **stratified sampling** per tool and per
    error class before quoting confidence intervals.
29. It pairs metrics with **budget evidence**: tokens per case and per turn come from
    `usage_metadata`, so accuracy cost is visible next to accuracy.
30. Bottom line: reliability is measured, reproduced and defended with a labelled dataset —
    anything else is a demo that happened to work once.
