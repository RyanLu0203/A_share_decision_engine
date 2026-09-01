# Coding Agent Guide

This repository is a small, local-first A-share decision engine. Keep it smaller and clearer than the legacy repository.

## Read Before Editing

Use these documents as the current design baseline:

1. `README.md`
2. `docs/PROJECT_PLAN.md`
3. `docs/architecture/DATA_STORAGE_RFC.md`
4. `docs/architecture/DECISION_POLICY_RFC.md`
5. `docs/MIGRATION_FROM_PREMARKET_CORE.md`

When code and prose disagree, stop and surface the conflict. Do not silently invent a new product boundary.

## Product Boundary

- EOD + premarket decision support, not real-time execution.
- No broker orders, automatic trading, credential storage or paid raw payloads in Git.
- LLM output may extract or explain evidence; it must not directly set target weights.
- Data and model failures must lower confidence, degrade a module or stop the output. Never fabricate a value.

## Development Rules

- Work on one clearly named issue or capability at a time.
- Prefer domain names such as `security_master.py` or `market_regime.py`; never create `goal01.py`, `phase2_final.py` or workflow-preservation modules.
- Keep modules focused. Split a file when it mixes provider calls, normalization, storage and decision logic.
- Provider-specific objects must stop at the adapter boundary. Canonical code must not depend on provider DataFrames or Chinese column names.
- Every historical query must make its decision time explicit and enforce PIT eligibility.
- Store analytical facts in Parquet, analytical queries in DuckDB and mutable run/state metadata in SQLite unless an RFC changes this decision.
- Network calls are off in unit tests. Use small synthetic or legally distributable fixtures.
- Do not copy directories from `A_share_premarket_core`. Port only small verified ideas or pure functions behind new contracts.
- Do not add a dashboard, deep-learning model, reinforcement learning, streaming system or microservice before the roadmap dependency is satisfied.

## Quality Gate

Before completing a change, run:

```bash
ruff check .
mypy src
pytest --cov=ashare_decision_engine --cov-report=term-missing
```

A change is done only when:

- behavior is covered by focused tests;
- failure and stale-data behavior are explicit;
- configuration and thresholds are versioned rather than hidden in code;
- no secrets, local databases, raw market data or generated artifacts are tracked;
- the implementation is reproducible for an explicit `decision_time`;
- relevant documentation is updated without adding historical checkpoint narratives.

## Git Workflow

This repository deliberately has no mandatory multi-agent audit process, CODEOWNERS gate or required PR review. Small, low-risk changes may be committed directly. Use a branch/PR for broad migrations, storage-contract changes or destructive refactors. Keep commits narrow and descriptive.
