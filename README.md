# A Share Decision Engine

面向个人投资研究的 **A 股每日盘前决策引擎**（Daily Premarket Decision Engine）。

本项目不追求毫秒级行情、自动下单或高频因子挖掘，而是把全市场 EOD 数据、隔夜外部市场、公告新闻、市场状态、行业轮动、个股筛选、组合风险和仓位规则组织成一条每天可复现、可解释、可回测的决策链。

> 项目输出是研究与决策支持，不是收益保证。MVP 不连接券商，不创建订单，不执行交易。

## Product Goal

每天开盘前回答六个问题：

1. **Market Regime**：当前是进攻、结构性、震荡、防御还是压力市场？
2. **Sector Rotation**：哪些行业正在改善、哪些已经过热、哪些正在退潮？
3. **Stock Discovery**：全 A 股中哪些股票兼具可交易性、相对强度、结构修复和基本面质量？
4. **Stock Diagnosis & Forecast**：候选股在 1–3D、5D、10D、20D 的上涨、下行与超额收益概率如何？
5. **Portfolio Fit**：候选股是否会放大当前组合的行业集中、相关性和回撤风险？
6. **Premarket Action**：最终应当 `ADD / HOLD / REDUCE / EXIT / WATCH / AVOID`，理由、置信度和失效条件是什么？

## Decision Pipeline

```text
External / Global Environment
            ↓
Market Regime Engine
            ↓
Sector Rotation Engine
            ↓
Stock Discovery Engine
            ↓
Stock Diagnosis & Forecast Engine
            ↓
Portfolio & Risk Engine
            ↓
Premarket Decision Policy
            ↓
Immutable Snapshot + Daily Report
```

## Core Principles

- **Data first**：先完成全市场、可增量、可回放的数据底座，再开发复杂模型和界面。
- **Point-in-Time safe**：任何特征只能使用决策时点之前真实可得的数据。
- **Rules before complexity**：市场状态、仓位上限、风险否决和行为映射先规则化；机器学习只负责概率估计和排序增量。
- **Portfolio-aware**：个股信号不能脱离当前持仓、行业暴露、相关性和总风险预算。
- **Explainable and falsifiable**：每个结论必须给出证据、数据版本、置信度与失效条件。
- **Fail soft, never fabricate**：数据缺失时降级或停止相应模块，不填造指标，不把旧数据伪装成最新数据。
- **No live execution in MVP**：不做券商接入、自动订单、分钟级策略、强化学习或无人监督实盘。

## Recommended Stack

| Layer | Choice |
|---|---|
| Runtime | Python 3.12 + `uv` |
| Dataframes / ETL | Polars + PyArrow |
| Analytical storage | Parquet + DuckDB |
| Mutable local state | SQLite |
| Validation | Pydantic + explicit data-contract tests |
| Baseline models | Logistic/Ridge + LightGBM challenger |
| CLI / orchestration | Typer + idempotent jobs + launchd/cron |
| API | FastAPI（V1 后期） |
| UI | Next.js（数据与决策闭环稳定后） |
| Quality | pytest + Ruff + mypy + GitHub Actions |

## Repository Structure

```text
A_share_decision_engine/
├── src/ashare_decision_engine/
│   ├── config.py
│   ├── cli.py
│   ├── data/              # provider contracts, canonical schemas, ingestion, quality
│   ├── storage/           # lake layout, manifests, SQLite state
│   ├── features/          # market, sector, stock, event features
│   ├── decision/          # regime, rotation, discovery, forecast, portfolio, policy
│   ├── backtest/          # A-share execution constraints and evaluation
│   ├── reporting/         # snapshots and premarket reports
│   ├── orchestration/     # EOD/night/premarket jobs
│   └── interfaces/        # CLI first; API later
├── configs/
├── docs/
├── tests/
├── data/                  # local only; gitignored
├── artifacts/             # local models/reports; gitignored
└── apps/                  # dashboard deferred
```

Directories are added only when real code lands. The project deliberately avoids creating dozens of empty modules or copying the old repository wholesale.

## Data Architecture

```text
provider payloads
    ↓
bronze/raw          append-only, source-preserving
    ↓
silver/normalized  canonical schema + PIT timestamps + dedup + reconciliation
    ↓
gold/features      versioned features, scores, labels and model outputs
    ↓
snapshots          immutable as-of decision bundle + manifest + checksums
    ↓
reports             daily Markdown/JSON/HTML output
```

- Parquet stores analytical tables.
- DuckDB performs cross-sectional queries, transforms, feature computation and backtest reads.
- SQLite stores job runs, watermarks, dataset versions, portfolio state, watchlists, manual annotations and decision logs.
- No raw paid-provider payload, credentials, local database or full data lake is committed to GitHub.

See [Data & Storage Architecture RFC](docs/architecture/DATA_STORAGE_RFC.md).

## Decision Policy

The first production-capable policy is a hybrid system:

- **Rule-based**：tradability filters, market-regime exposure bands, risk vetoes, single-stock/sector caps, action mapping and invalidation rules.
- **Statistical / ML**：cross-sectional ranking, calibrated return/downside probabilities and model ensembling.
- **LLM-assisted only**：announcement/news extraction, evidence summarization, catalyst/risk tagging and human-readable explanation. LLM output cannot directly set target weights.

See [Decision Policy RFC](docs/architecture/DECISION_POLICY_RFC.md).

## MVP Scope

MVP is complete only when the system can reproducibly generate, for an arbitrary historical `decision_time`:

- full-market data-health report;
- market regime and recommended total exposure band;
- ranked sectors with stage labels;
- top stock candidates and structural-low diagnostics;
- current-portfolio risk and concentration diagnostics;
- portfolio-aware action list with reasons and invalidation conditions;
- A-share-realistic backtest results including costs, suspensions, price limits and T+1 constraints;
- immutable snapshot and daily report that can be replayed from its manifest.

Complex deep learning, reinforcement learning, real-time streaming, broker integration, cloud microservices and a large dashboard are explicitly outside MVP.

## Build Order

1. **P0 Foundation**：repository, config, CLI, logging, storage layout, CI and architecture contracts.
2. **P1 Data Core**：security master, calendar, OHLCV, daily indicators, adjustment factors and incremental lake.
3. **P2 PIT & Quality**：fundamentals, industry history, announcements, reconciliation and manifests.
4. **P3 Market Intelligence**：market regime, breadth, style and sector rotation baselines.
5. **P4 Stock Discovery**：universe filters, structural-low score and opportunity ranking.
6. **P5 Backtest**：A-share execution simulator and walk-forward evaluation.
7. **P6 Forecast**：regularized logistic baseline and calibrated LightGBM challenger.
8. **P7 Portfolio Policy**：risk budgeting, position sizing and action mapping.
9. **P8 Daily Operations**：EOD/night/premarket jobs, failure degradation and report generation.
10. **P9 Interface**：FastAPI and compact dashboard after the pipeline is stable.

The detailed 10–12 week plan and acceptance criteria are in [Project Plan](docs/PROJECT_PLAN.md).

## Local Bootstrap

```bash
# Python 3.12
uv venv
uv pip install -e ".[dev]"

ashare-decision init-local
ashare-decision doctor
pytest
```

## Relationship to the Old Repository

`A_share_premarket_core` remains a frozen research/data-infrastructure archive. This repository selectively reuses its strongest ideas—provider normalization, PIT semantics, immutable snapshots, network isolation, risk tests and selected adapters—but does not inherit the historical `goal*`, audit-governance, workflow-preservation or 23-page UI burden.

See [Migration Plan](docs/MIGRATION_FROM_PREMARKET_CORE.md).

## Current Status

**P0 — initialized.** No market data, score, forecast or recommendation is considered production-ready yet.
