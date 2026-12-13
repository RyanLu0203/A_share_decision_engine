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

- For external data, keep the default acquisition path usable without CSMAR. Start
  compatible independent sources concurrently with a bounded deadline. Show the first
  valid result immediately as provisional, then cross-check all completed observations.
  Rank by documented quality, fill supported gaps, and surface disagreements. Never
  let latency decide the final value or silently overwrite a published snapshot.
- Each run must disclose source names, public endpoints or local evidence identifiers,
  scope, clocks, failures and field-level attribution. Keep replayable receipts even
  for failed and partial runs. No credentials or private request URLs in diagnostics.
  Existing acceptance contracts still apply to promotion into P2/P3.
- Work on one clearly named issue or capability at a time.
- Prefer domain names such as `security_master.py` or `market_regime.py`; never create `goal01.py`, `phase2_final.py` or workflow-preservation modules.
- Keep modules focused. Split a file when it mixes provider calls, normalization, storage and decision logic.
- Provider-specific objects must stop at the adapter boundary. Canonical code must not depend on provider DataFrames or Chinese column names.
- Every historical query must make its decision time explicit and enforce PIT eligibility.
- Persistent SQL storage uses PostgreSQL, not SQLite (user-directed RFC-001 amendment). CSMAR intake owns the `csmar` schema; operational registries use `state`. Preserve immutable Parquet/DuckDB contracts. Legacy SQLite is offline compatibility only: migrate with backup, all-table parity and explicit quiesced cutover; never fall back on PostgreSQL failure or delete old backups. See `docs/STATE_POSTGRES.md`.
- Network calls are off in unit tests. Use small synthetic or legally distributable fixtures.
- Do not copy directories from `A_share_premarket_core`. Port only small verified ideas or pure functions behind new contracts.
- Do not add a dashboard, deep-learning model, reinforcement learning, streaming system or microservice before the roadmap dependency is satisfied.

## P1 Reference-Data Contract

- Security, status, calendar and taxonomy validity intervals are half-open: `[effective_from, effective_to)`.
- Canonical `delist_date` is the first date on which a security is no longer legally listed. Provider-specific meanings must be converted explicitly in a versioned normalizer.
- Current identity observations without effective-date and availability evidence are cross-checks only. Never use them to manufacture historical security membership.
- P1 owns effective-dated taxonomy nodes. Effective-dated security-to-industry membership belongs to P3 and must not be inferred from a current constituent list.
- Silver Parquet versions and their manifests hold immutable analytical truth. PostgreSQL holds mutable run status, dataset-version registration and watermarks; do not duplicate analytical rows there.
- Fixture-tested normalizers are not evidence that live provider acquisition, entitlements or historical coverage have been validated.

## P7 Forecast Contract

- Horizons are exactly 3/5/10/20 official trading sessions. Preserve separate feature
  `decision_time`/`as_of_date` and label `available_at` clocks and never mature an incomplete
  forward label.
- Split the panel by signal date with chronological expanding
  train/calibration-fit/calibration-select/test blocks. Purge overlapping label intervals,
  apply the versioned official-session embargo at every boundary, fit calibrator candidates on
  calibration-fit and choose them on the later calibration-select block.
- Logistic classification and Ridge continuous-return/ranking are mandatory baselines.
  LightGBM is a lazy optional challenger; the core and P8 rules-only path must import and run
  without ML packages.
- Required evidence is Brier score, log loss, ECE/reliability, precision@K, daily rank IC and
  P6 cost/fill results. Accuracy or AUC alone cannot promote a model.
- `equal_weight_effective_universe_daily.v1` is a research comparator with a survivorship
  blocker, not CSI data or an independently sourced official index.
- Research artifacts are canonical and content-addressed, but hashes and synthetic fixtures
  grant no trading authority. All current real inputs/models remain disabled and P8 is
  rules-only.

## P8 Portfolio and Action Contract

- P8 accepts the complete factory-produced P5 baseline, never separately spliced P3/P4/P5
  objects. Portfolio, classification, risk and prior-action evidence must be explicit,
  content-addressed and point-in-time eligible for the same decision clock.
- Portfolio risk uses only trailing factor-adjusted returns: volatility, downside volatility
  and positive-correlation connected components are deterministic. Insufficient correlation
  evidence shares one unresolved cluster; it never becomes a set of convenient singletons.
  P8 accepts only the intact in-process factory risk result, not a rehashed reconstruction.
- Portfolio state is marked at the exact 15:00 Shanghai close. Future lots are invalid;
  flow-adjusted NAV follows the versioned end-of-session-flow recurrence. Incomplete or short
  NAV history applies the configured conservative exposure multiplier, never zero drawdown as
  proof of safety.
- Strategic lower/base/upper target vectors must each satisfy the cash, single-stock, issuer,
  sector, correlation-cluster, liquidity and conservative target-risk limits. Unallocated
  budget remains cash; no constraint may be relaxed to fill the regime band.
- Desired action and execution feasibility are separate. T+1 or daily-turnover limits can
  block or phase a REDUCE/EXIT without changing the desired action. The next opening auction
  remains unknown at the premarket cutoff, and P8 creates no orders or fills. Current and
  sellable weights remain exact; every planned add is rechecked against the sell-only
  intermediate state's cash, exposure, concentration, liquidity and risk limits.
- Every P8 result remains `RESEARCH_ONLY_DEGRADED`, `actionable=false` and
  `execution_authorized=false` while P4/P5 source-acceptance gates remain open. P7 models,
  probabilities and calibrators are forbidden P8 inputs.

## Quality Gate

Before completing a change, run:

```bash
uv sync --locked --extra dev --extra lakehouse --extra etl --extra ml --extra events --extra api --extra postgres --no-editable --reinstall-package ashare-decision-engine
uv run --no-sync ashare-decision csmar start-db
uv run --no-sync ruff check .
uv run --no-sync mypy src
uv run --no-sync pytest --cov=ashare_decision_engine --cov-report=term-missing --cov-fail-under=75
```

For faster full regression, add `-n 4 --dist worksteal` using the locked dev `pytest-xdist`
dependency. This changes scheduling only; retain all tests and the same coverage threshold.

A change is done only when:

- behavior is covered by focused tests;
- failure and stale-data behavior are explicit;
- configuration and thresholds are versioned rather than hidden in code;
- no secrets, local databases, raw market data or generated artifacts are tracked;
- the implementation is reproducible for an explicit `decision_time`;
- relevant documentation is updated without adding historical checkpoint narratives.

## Git Workflow

This repository deliberately has no mandatory multi-agent audit process, CODEOWNERS gate or required PR review. Small, low-risk changes may be committed directly. Use a branch/PR for broad migrations, storage-contract changes or destructive refactors. Keep commits narrow and descriptive.
