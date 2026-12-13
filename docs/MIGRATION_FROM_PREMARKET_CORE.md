# Migration from `A_share_premarket_core`

## 1. Decision

`A_share_premarket_core` remains a frozen research/data-infrastructure archive on its authoritative `project-current` branch. `A_share_decision_engine` is a clean product repository.

Migration means **porting a verified capability behind the new interfaces**, not copying old directories and renaming the package.

## 2. Why a Clean Repository Is Necessary

The old repository has valuable engineering work, but its product boundary and implementation history are different:

- local read-only research workspace;
- heavy evidence/governance/authorization workflow;
- 22 GET-only API routes and a 23-page Next.js workspace;
- recommendation, actionable position and execution capabilities intentionally locked;
- narrow operational coverage relative to the new full-market scanner;
- many historical `goal*`, audit, contract-design and workflow-preservation modules embedded in production paths;
- large modules that preserve research stages rather than reusable domain boundaries.

Trying to convert that tree in place would keep its coupling, naming and governance burden. A new repository gives the daily decision product a small dependency graph and clear ownership.

## 3. Migration Classification

### 3.1 Migrate the idea, then re-implement cleanly

| Old capability | New destination | Treatment |
|---|---|---|
| Point-in-time semantics | `data/contracts`, PIT query layer, tests | retain `available_at/observed_at/ingested_at` discipline; simplify authorization machinery |
| Schema normalization | `data/schemas`, provider normalizers | retain explicit units/names; create small dataset-specific normalizers |
| Immutable snapshots/checksums | `storage/snapshots`, manifests | preserve concept; implement a compact manifest and replay reader |
| Network isolation/secrets | provider clients/config | retain default-safe credentials and bounded calls; remove per-goal opt-in bureaucracy |
| Provider health/failure categories | `data/providers`, orchestration | retain structured failure taxonomy; simplify to operational statuses |
| Data-quality tests | `data/quality`, `tests/data_contract` | port useful invariants, not historical goal assertions |
| Risk diagnostics | `decision/portfolio` | extract mathematical primitives only after independent unit tests |
| Backtest constraints | `backtest` | port concepts/fixtures selectively; rewrite around current action policy |
| FastAPI composition ideas | `interfaces/api` in V1 | reuse read-model separation, not old route set |
| Next.js component ideas | `apps/web` in V1 | visual reference only; do not copy 23-page information architecture |

### 3.2 Candidate code for selective extraction

Review these types of modules line by line and port only small independently testable functions:

- symbol/date/unit normalization;
- checksumming and manifest helpers;
- filesystem safety/path resolution;
- provider response fixtures and schema-drift detection;
- pure risk calculations;
- A-share calendar/tradability rules;
- snapshot read-only patterns;
- security and no-secret tests.

Every ported function requires:

1. a named new-domain owner;
2. no imports from legacy `goal*`, workflow or audit modules;
3. a focused unit test;
4. a short source note identifying the old commit/path;
5. a rewrite when the old function is tightly coupled or larger than necessary.

### 3.3 Rewrite

These capabilities should be rebuilt against the new architecture:

- provider registry and configuration;
- full-market incremental ingestion;
- Parquet/DuckDB analytical storage and the PostgreSQL dataset registry;
- security master and historical universe;
- fundamental PIT tables;
- sector membership history;
- feature store and score versioning;
- market regime, sector rotation and stock discovery;
- prediction labels/training/evaluation;
- portfolio state and position sizing;
- action policy and report generation;
- scheduler/orchestration;
- API response models and dashboard.

### 3.4 Freeze and do not migrate

- `goal*.py` implementations and goal-number naming;
- `contract_design/` historical design snapshots;
- `workflow_preservation.py` and workflow-status machinery;
- historical governance/authorization gates unrelated to data safety;
- duplicated audit reports and checkpoint narratives;
- old project-level `AGENTS.md`, `CODEX.md`, giant `PROJECT_STATE.md` and large historical changelog as active instructions;
- old recommendation/execution capability locks as code architecture;
- 23-page Workspace and route registry;
- browser-assisted scraping/probe machinery that lacks a durable legal/provider contract;
- old factor families already found not ready;
- DQN/RL plans;
- raw data, local databases, caches, logs, credentials and paid-provider payloads.

These remain accessible in the archive for evidence and reference.

## 4. iFinD Boundary

The old repository contains substantial iFinD protocol, acceptance, normalization and bundle code. Current accepted truth is that service/tool discovery and bounded identity metadata were tested, while a later live response contract failed before canonical data acceptance.

Therefore:

- do not copy the full iFinD subsystem into MVP;
- core datasets must work with non-iFinD sources;
- preserve only credential-safety lessons, field mappings/fixtures that are still valid and non-sensitive structural diagnostics;
- create a new `IfindAdapter` only after a small live schema probe succeeds under the new `ProviderAdapter` contract;
- store no raw licensed response in Git;
- treat iFinD as an optional enhancement, not a fallback silently mixed row by row with public sources.

## 5. Migration Procedure

### Step 1 — Inventory

Create a table for each candidate old module:

```text
old_path
old_commit
capability
pure_or_coupled
new_owner_module
license/data sensitivity
tests available
migration decision
```

### Step 2 — Characterization tests

Before changing behavior, capture small synthetic or legally distributable fixtures and expected outputs. Do not migrate a function solely because its old audit passed.

### Step 3 — Port behind new contracts

- provider code returns `ProviderResult`;
- canonical records use new schema/PIT fields;
- storage writes through staging/validation/promotion;
- risk/backtest code receives domain objects rather than file paths;
- no legacy config path or environment variable becomes a hidden dependency.

### Step 4 — Compare

For the same bounded fixture:

- compare normalized fields and units;
- compare checksums and missingness behavior;
- compare risk calculations;
- document intentional differences;
- reject any migration that requires dragging unrelated old modules.

### Step 5 — Accept or rewrite

A port is accepted only when new tests pass and the resulting module is smaller, clearer and aligned with the daily decision product. Otherwise rewrite from the contract.

## 6. Migration Work Packages

| Package | Old asset | New work | Timing |
|---|---|---|---|
| M1 PIT semantics | normalization/PIT tests/docs | compact `PITMetadata`, as-of filters and leakage tests | Week 1–2 |
| M2 Provider patterns | AKShare/Tencent provider, health and failure code | new Tushare/AKShare/BaoStock adapters and fixture tests | Week 2 |
| M3 Storage safety | policy/lake hardening/manifests | new lake layout, atomic promotion, PostgreSQL registry | Week 1–3 |
| M4 Reference data | symbol/calendar/status work | historical security master and rule tables | Week 2–3 |
| M5 Risk primitives | portfolio-risk modules | volatility/concentration/correlation calculations | Week 9–10 |
| M6 Backtest realism | old backtest experiments | new event-driven daily A-share simulator | Week 7 |
| M7 Forecast research | old prediction experiments | new dual-clock labels, purged four-block evaluation and content-addressed evidence | Week 9 |
| M8 Read models | FastAPI read-only separation | compact snapshot API after operations stabilize | Week 12+ |
| M9 UI reference | Next.js components | rebuild only five product pages | Week 12+ |
| M10 iFinD | protocol/normalizers/fixtures | optional adapter after MVP | V2 |

### M6 implementation decision

The P6 simulator is a clean implementation under the new canonical contracts. No legacy
`goal10*` backtest module, configuration, output file or runtime import was copied. The new
engine uses explicit `Decimal` fee/slippage mathematics, effective/PIT-visible rule data,
validated exchange-calendar chains, an explicit replay cutoff, exact-prior-open capacity,
dedicated pre-open call-auction evidence with a declared source digest, observation window,
price envelope and side-specific liquidity, T+1 acquisition lots and machine-readable no-fill
reasons. Zero-volume holdings use stale prior marks, while an unexplained held-symbol raw
`pre_close` discontinuity fails closed without the future corporate-action ledger. Every
supplied open session closes by the replay cutoff; the request binds whole
signal-batch provenance, including an empty batch. One cash-quantum-aligned settlement delta is used
consistently for cash and buy book cost or sell proceeds. Results bind the request and replay
knowledge cutoff, while final-state economic time equals the exact official close of the last
replayed session. Valuation evidence may arrive after that close but not after the cutoff.
Results strictly reconstruct portfolio accounting under a fixed Decimal context independent of
caller precision. Numeric domains, including per-symbol aggregate holdings, are bounded; raw
whole-share capacity preserves legal full-position odd-lot sells before the ordinary lot policy
is applied. An explicit no-limit event never waives the matched rule's minimum price. Its
Arrow-shaped research adapter delegates to that same simulator instead of
preserving a legacy parallel calculation path.

These content hashes are deterministic integrity identities, not trusted signatures or source
acceptance. Only synthetic fixtures are validated; real-data v1 stays
`RESEARCH_ONLY_DEGRADED`, with no execution authority, until externally pinned accepted
manifests/source verification, longitudinal history and corporate-action accounting are closed.
Old reports remain historical comparison material only and confer no current data, strategy or
promotion evidence.

### M7 implementation decision

Forecast V1 is also a clean implementation under the new P3/P5/P6 contracts. Do not migrate an
old fitted estimator, label table, train/test split, probability, benchmark return, notebook or
promotion report. In particular, a legacy output cannot establish its original feature clock,
future label-availability clock, historical-universe membership, corporate-action treatment or
execution costs merely because it contains a checksum.

The new boundary fixes 3/5/10/20 official-trading-session horizons, distinct feature
`decision_time`/`as_of_date` and label `available_at` clocks, independent stock/benchmark
observations and a date-grouped expanding
train/calibration-fit/calibration-select/test plan with label-overlap purge and embargo.
Regularized Logistic and Ridge are rebuilt as fold-local baselines; LightGBM is a lazy optional
challenger. Platt/eligible-isotonic candidates fit on calibration-fit, are compared on the later
calibration-select partition and are refit only on the combined validation rows. Evaluation
binds Brier score, log loss, ECE/reliability, precision@K, daily rank IC and assumed-cost
evidence; any future promotion separately requires P6 cost/fill evidence.

The configured comparator `equal_weight_effective_universe_daily.v1` is a new research-only
definition, not a migrated index and not CSI data. Until the new repository proves complete
historical effective-universe coverage, it retains a survivorship blocker. An independently
sourced official benchmark requires a new provider/storage/replay acceptance path; legacy
benchmark rows cannot fill that gap.

New feature panels, labels, fold plans, model/calibration objects and promotion assessments use
canonical content identities and bind exact inputs, policies and runtime versions. The local
research store publishes only canonical JSON envelopes to immutable content paths and has no
legacy or mutable `latest` pointer. These artifacts do not inherit legacy authorizations.
`SYNTHETIC_VALIDATED` grants only fixture-level mechanical evidence, and current real
inputs/models remain `RESEARCH_ONLY_DEGRADED` with
`policy_use_authorized=false`. P8 stays rules-only; no old or new Forecast V1 artifact may
change an action, weight or order.

## 7. Anti-Corruption Rules

The new repository must not:

- import `ashare_premarket` as a runtime dependency;
- read old configs or outputs implicitly;
- use legacy `goal` identifiers in module names;
- copy legacy state-machine locks into ordinary development;
- require legacy snapshots for a fresh installation;
- combine old and new provider data without provenance;
- treat an old audit report as current data evidence;
- reuse exposed or historical credentials.

A one-time explicit import tool may read a validated legacy dataset outside Git, but it must normalize into the new contract and record source commit/hash.

## 8. Old Repository Freeze Checklist

- [ ] Add an archive notice explaining the new product repository.
- [ ] Record the final authoritative branch and commit.
- [ ] Disable unnecessary scheduled Actions and deployments.
- [ ] Keep historical tags/releases intact.
- [ ] Do not delete evidence required to understand prior results.
- [ ] Rotate/revoke any credential that may have been exposed historically.
- [ ] Mark raw/local/paid data as external and confirm it is not tracked.
- [ ] Open no new feature work except migration-support or critical security fixes.

## 9. New Repository Migration Checklist

- [ ] Implement new contracts before porting providers.
- [ ] Maintain a migration ledger under `docs/migration/` when the first code is ported.
- [ ] Add characterization fixture and test for every migrated primitive.
- [ ] Record old commit/path in the new commit or source note.
- [ ] Remove legacy terminology and coupled config paths.
- [ ] Re-run type, unit, integration and leakage tests.
- [ ] Verify repository contains no raw data/secrets.
- [ ] Measure whether the new code is materially simpler; reject ports that recreate the old dependency graph.

## 10. Final Rule

**Reuse proven concepts and tiny pure functions; do not reuse the old product architecture.** The value of the old repository is the engineering knowledge it accumulated, not the obligation to preserve every file.
