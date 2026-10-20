# A Share Decision Engine

面向个人投资研究的 **A 股每日盘前决策引擎**（Daily Premarket Decision Engine）。

本项目不追求毫秒级行情、自动下单或高频因子挖掘，而是把全市场 EOD 数据、隔夜外部市场、公告新闻、市场状态、行业轮动、个股筛选、组合风险和仓位规则组织成一条每天可复现、可解释、可回测的决策链。

> 项目输出是研究与决策支持，不是收益保证。MVP 不连接券商，不创建订单，不执行交易。

## Product Goal

每天开盘前回答六个问题：

1. **Market Regime**：当前是进攻、结构性、震荡、防御还是压力市场？
2. **Sector Rotation**：哪些行业正在改善、哪些已经过热、哪些正在退潮？
3. **Stock Discovery**：全 A 股中哪些股票兼具可交易性、相对强度、结构修复和基本面质量？
4. **Stock Diagnosis & Forecast**：候选股在 3D、5D、10D、20D 交易日期限的超额收益、跑赢与下行概率如何？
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
      ├─→ Stock Diagnosis & Forecast Research (P7 disabled; no policy edge)
      └─→ Portfolio & Risk Engine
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
| New persistent SQL storage | PostgreSQL 17; CSMAR source/observation/quality tables implemented |
| Operational registries | PostgreSQL `state` schema; 15 schema-v7 tables, verified legacy migration and retained backups |
| Validation | Pydantic + explicit data-contract tests |
| Baseline models | Logistic/Ridge + lazy optional LightGBM challenger |
| CLI / orchestration | Typer + idempotent jobs + versioned static schedule rendering |
| API | 本机只读 FastAPI，读取已存快照 |
| UI | FastAPI 同源静态五页界面；独立 Next.js 应用暂不引入 |
| Quality | pytest + Ruff + mypy + GitHub Actions |

## Repository Structure

```text
A_share_decision_engine/
├── src/ashare_decision_engine/
│   ├── config.py
│   ├── cli.py
│   ├── data/              # provider contracts, canonical schemas, ingestion, quality
│   ├── observability/     # structured JSON logging
│   ├── storage/           # lake layout, manifests, PostgreSQL state
│   ├── features/          # market, sector, stock, event features
│   ├── forecast/          # disabled P7 labels, splits, models, calibration, metrics
│   ├── decision/          # regime, rotation, discovery, portfolio, policy
│   ├── backtest/          # A-share execution constraints and evaluation
│   ├── reporting/         # snapshots and premarket reports
│   ├── orchestration/     # EOD/night/premarket jobs
│   └── interfaces/        # read-only snapshot API and same-origin dashboard
├── configs/
├── docs/
├── tests/
├── data/                  # local only; gitignored
├── artifacts/             # content-addressed local research artifacts; gitignored
└── apps/                  # separate frontend runtime deferred
```

Directories are added only when real code lands. The project deliberately avoids creating dozens of empty modules or copying the old repository wholesale.

## Data Architecture

新数据 SQL 存储采用 **PostgreSQL，不使用 SQLite**。CSMAR 原始 CSV/API 行、标准化
日行情及质量摘要保存在 PostgreSQL 的 `csmar` schema 中；支持事务写入、重复导入幂等、
从原始数据重算并校验数据库记录。参见 [CSMAR + PostgreSQL 本机使用说明](docs/CSMAR_POSTGRES.md)。

CSMAR 拒绝响应可保留经类型校验的原生数字错误码，通用错误分类保持兼容。
服务端文本和凭据不会复制到诊断；HTTP、传输及格式错误不从响应内容猜测原生码。
错误码本身不证明配额或恢复时间，也不会触发自动重试。

CSMAR 日风险状态观测可保存为精确 SQL 来源证据和可回放的 Parquet 研究文件。
回放绑定独立交易日历、COUNT/QUERY 对和真实采集时钟，明确列出填充日期与缺失交易日。
这类离散观测不替代证券主表，不证明连续法律风险区间，也不推进每日水位或决策日志。

P1–P11 的可变状态使用 PostgreSQL `state` schema；Parquet/DuckDB 分析读链保持不变。
已有 SQLite 状态可通过显式命令备份、逐表比对后切换，旧库保留为离线备份。
CSMAR 的独立核心契约验收现支持固定官方字段单位说明、数值精度、成交量价一致性与
源查询计数比对；验收结果以私有不可变证据保存，正式 P2 来源资格仍须补齐时间与覆盖证据。
参见 [CSMAR 数据契约](docs/research/CSMAR_DAILY_SOURCE_CONTRACT.md)。
独立深交所覆盖核验支持完整自然月日历及单证券停复牌事件的完整分页回放；
区分休市、未解释的交易日缺失与停牌事件，不以事件列表代替历史全天停牌状态。
参见 [独立交易日与停牌覆盖契约](docs/research/CSMAR_SESSION_COVERAGE_CONTRACT.md)。
历史逐日状态候选核验使用 CSMAR 固定六字段投影，交叉复核正常/休市状态与量额，
不引入复权价格；缺失类型及全天/盘中停牌语义、历史可得性仍单独阻断正式验收。
参见 [逐日状态契约](docs/research/CSMAR_DAILY_STATE_CONTRACT.md)。
独立 v2 样本核验按官方交易日检查状态，保留未知休市日；显式核对单日/跨日停牌与
盘中反例，量额差异及事件重复继续阻断，不改写 v1 或生成正式停牌事件。
参见 [停复牌样本核验](docs/research/CSMAR_SUSPENSION_SAMPLE_CONTRACT.md)。
独立来源差异诊断回放完整证据链，定位整元取整现象及无日期事件的内容标识冲突，
保留精确量额比较和全部验收阻塞，不改写原始数据或去重事件。
其 v2 契约可用查询响应自带的严格字段字典解决类型证据缺口，保留原检查结论；
显式重抓命令支持同一历史样本的五次有界查询和来源修订比较。
参见 [CSMAR 来源差异诊断](docs/research/CSMAR_RECONCILIATION.md)。
独立升级来源核验支持 `TRDNEW_Dalyr` 未复权行情和 `TSR_Stkstat` 带日期/时间的
停复牌历史，精确比较同一来源族的量额、排除填充价格，按官方交易时段区分全天与盘中
停牌。限定样本通过仅为 `SCOPED_SOURCE_VALIDATED`，不改写旧库，不替代全市场/PIT/P2
及每日模拟运行验收。参见 [升级来源契约](docs/research/CSMAR_TRADING_SOURCE_CONTRACT.md)。
限定的升级来源可经完整回放发布到 P2 Bronze/Parquet、数据集清单及 PostgreSQL 注册表。
公告支持将 CSMAR 编号与巨潮官方查询、实际下载的 PDF 哈希交叉匹配后发布规范元数据。
每日输入准备入口检查 P3 全部十一项输入；缺项时生成明确的停止报告。
`intake inspect-scope` 可在主表或股票范围缺失时, 用显式样本逐项回放来源并列出行情缺失日期,
区分数据类存在与单股覆盖; 诊断不授予验收、不改变水位, 也不算正式日报。
P4/P5 和研究风险计算另有已注册来源的收益适配入口, 根据完整回放的标准化版本选择公开价格变动口径,
保留独立 schema、来源与策略版本; 原 Tushare 计算入口仍严格限定原来源。此接入不授予来源验收或执行权限。
证券主表的独立观测版本显式保存来源覆盖截止日, 股票范围构建与 P3 读取拒绝过期或尚未可得的版本。
重新发布不会延长来源覆盖, 原完整上市历史校验仍为必需; 数据形状和时钟通过不代表来源验收完成。
独立盘后入口核对限定正常交易样本的未复权行情，并发布带历史锚点和价格核对的复权因子、
股本市值与明确计算的换手率；当天源数据为空时保留上一验收版本并报告未就绪。
参见 [每日数据接入与验收入口](docs/DAILY_DATA_INTAKE.md)。
已核验的两份巨潮银行原始利润表另有离线标准化入口, 将人民币百万元按固定字典换算为
六条规范财务记录并发布不可变 Silver 与可读核验报告。原始报表数与指标数分别保留,
更正记录完整性、正式来源验收和每日决策仍单独阻断, 不将六条指标登记成六条原始数据。
已核读公告还可通过独立的来源复核入口保存闭合查询、完整文件和逐份报表对应关系,
并在明确决策时点离线检查证据完整性及未决阻塞。该入口保留真实归档时钟,
不将文件哈希或人工声明自动当作完整来源验收, 也不修改既有数据和账户。
独立注册入口会将两份原始报表的接收量与六条指标的数据集行数分别写入状态库,
并对 SQL、原始来源、规范数据及注册凭据做完整回放, 保留来源验收未完成的状态。
另有显式完整 PDF 归档和离线重放命令, 将两份原文的字节哈希、大小与重新解析的表格证据绑定,
分别保留原始观察与实际归档时间; 此项不替代更正覆盖、正式来源验收或每日决策。
历史章节中提到的 SQLite 事务/表契约仍作为离线兼容规范；默认运行后端已改为 PostgreSQL。
参见 [状态库迁移和恢复说明](docs/STATE_POSTGRES.md)。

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
- PostgreSQL stores job runs, watermarks, dataset versions, portfolio state, watchlists, manual annotations and decision logs.
- No raw paid-provider payload, credentials, local database or full data lake is committed to GitHub.

The P1 reference-data layer now defines canonical, PIT-safe security-master, trading-calendar
and industry-taxonomy records. Reference validity intervals are half-open
`[effective_from, effective_to)`, and canonical `delist_date` is the first date on which a
security is no longer legally listed. Taxonomy-node PIT event dates must equal
`effective_from` in Shanghai, and source updates cannot postdate availability.
AKShare/BaoStock current-identity observations are cross-check evidence only: without
effective-date and availability evidence they must never be backfilled into historical
membership.

CSMAR's bounded `TRDNEW_Dalyr` risk-status projection has an offline replay adapter
(`csmar.daily-risk-status-coverage.v1`). It verifies successful COUNT/QUERY pairs,
the exact four-field dictionary, actual capture clocks and an independent natural-day
calendar. Native labels 1/2/3 map to normal/ST/*ST observations; other regimes fail
closed. Holiday and carried-forward rows cannot fill missing session observations.
This reports session coverage only: it does not publish legal-listing or continuous
risk intervals, attest live-source acceptance, or backdate availability.

The SZSE current A-share directory replay profile verifies an unfiltered, actual-date
metadata page against its complete native XLSX export. It requires the declared total,
unique literal-text security codes, exact headers, actual capture clocks and matching
first-page identity fields. Both Main Board and ChiNext entries remain in the observed
population. These are current identity cross-checks only; source share-count units,
historical names, risk intervals and the canonical expected universe remain separate.

The separate SZSE short-name history replay checks the complete unfiltered one-page
event population, exact schema, date boundaries, name-chain continuity and real capture
clocks. It preserves N/C/ST prefixes and resolves half-open name intervals only within
the observed date range. Its listing date needs an independently qualified anchor;
name evidence alone never publishes security-master membership or classifies risk.

Accepted reference batches are published as immutable, content-addressed Silver Parquet
versions with checksummed manifests. PostgreSQL records provider-run state, dataset-version
metadata and watermarks; it does not replace Parquet as the analytical source of truth. P1
stores effective-dated taxonomy nodes. P3 uses the separate
`industry_membership_history.v1` contract, pure PIT resolver and typed immutable Silver
publish/load path. `fundamental_fact_pit.v1` now also has its pure contract and as-of
statement resolver plus typed immutable Silver publish/load and registered-domain replay. Its
first offline acquisition slice now adds a fixture-tested Tushare financial-statement adapter,
an externally pinned canonical metric dictionary, an original-only normalizer, profile
completeness checks and exact Bronze-to-Silver replay evidence. The offline P3 event slice now
also defines `corporate_action_pit.v1` and `announcement_document_metadata.v1`, pure PIT
resolvers, and typed immutable Silver publish/load with registered-domain replay. Live event
adapters, credentials/entitlements and validated historical coverage remain future work.

The implemented provider boundary is offline and fixture-tested. Injected-client adapters
currently cover the Tushare trading calendar for SSE/SZSE, the BaoStock trading calendar for
SSE, AKShare/BaoStock current-identity observations, and BaoStock unadjusted SSE/SZSE daily
bars solely for comparison with the Tushare primary. They also cover the Tushare
`balancesheet`, `income` and `cashflow` projections described below. No accepted BSE
trading-calendar or BSE daily-bar reconciliation source exists yet, so those requests fail
closed. These tests do not validate real network access, credentials, Tushare
points/entitlements or the providers' historical coverage. Provider results retain the complete
resolved request, deterministic request fingerprint, exact source columns and
observed-versus-declared-empty header evidence; an empty `suspend_d` result is valid only
through that explicit projection contract.

P2 now has strict, frozen canonical contracts for unadjusted daily bars, daily indicators,
adjustment factors and three-state suspension/resumption events; a manifest-attested,
decision-time-safe daily completeness gate; and offline, fixture-tested Tushare adapters and
normalizers for all four projections. The current gate proves SSE/SZSE coverage and reports
the unsupported BSE calendar as an explicit degraded scope—it does not claim full A-share
coverage. Explicit Arrow schemas, reproducible logical-row hashes and immutable
partition-manifest contracts pin units, keys, PIT fields, structured source-run lineage,
quality-report references, normalized batch content, empty datasets and removed partitions.
The local promotion path now verifies exact quality and expected-universe artifacts,
materializes immutable monthly Silver Parquet, publishes a complete parent-linked commit last,
atomically compare-and-swaps the SQLite watermark, and replays every manifest-referenced
Bronze and Silver byte offline. Each provider result is stored as canonical JSON in an
immutable run directory;
its request, source header/schema, observation time, rows, byte size and hashes are bound to the
batch lineage and rechecked at materialization, commit, registration and historical replay.
For the four supported Tushare projections, an immutable version now also binds the complete
normalizer invocation and primary-only, all-in-scope row-selection policy. Publication,
materialization, commit, registration and historical replay deterministically rebuild the
canonical table from the exact Bronze bytes and reject unknown or cross-dataset versions.
Any declared supporting sources remain exact audit evidence but cannot contribute accepted
rows in this v1 normalization profile.

Daily bars now also have a separate comparison-only reconciliation profile,
`daily-bar.tushare-primary.baostock-crosscheck.primary-only.v1`, for the fixture-tested offline
SSE/SZSE scope. Tushare remains the sole accepted primary; BaoStock is independently
normalized only as a cross-check and must never be averaged, backfilled, substituted or mixed
into canonical rows. The frozen policy compares OHLC/pre-close with a `0.01 CNY` absolute
tolerance, volume with `100 shares`, and amount with `1,000 CNY`: agreement is GREEN, missing
secondary coverage is AMBER, and a substantive field mismatch is RED. Duplicate, unexpected,
wrong-provider, out-of-scope or PIT-invalid secondary rows are invalid evidence and fail closed
before a report can be promoted. Both exact Bronze results are replayed into a content-addressed
`market-reconciliation.v1` artifact. Comparison batches use `partitioned-batch-manifest.v3`;
materialization, commit, schema-v6 registration and complete historical replay all reload the
artifact, rerun both normalizers and the reconciliation policy, and require the accepted Arrow
table to equal the Tushare primary exactly. RED fails before artifact or batch publication.
The existing `BatchManifest v2` path remains unchanged for non-reconciled batches and retains
its same-provider completeness proof.

Full-universe daily bars pin one exact suspension batch and the completeness-policy version.
Every trusted boundary replays both batches from Bronze, reloads the expected universe, requires
`expected_rows == universe_count`, and recomputes the exact quality report; post-decision rows,
unexplained missing symbols and forged GREEN reports therefore cannot reach a dataset commit.
Deterministic normalization failures now have a separate, content-addressed
`market-normalization-failure.v1` artifact. It is deliberately not a `BatchManifest`, quality
report or dataset commit and therefore cannot promote canonical rows. Offline verification
reloads the exact Bronze inputs (and the pinned expected universe for a full-universe scope),
replays the frozen normalizer and exact scope, and requires structural equality with the
declared failure. Only a narrow allowlist of domain failure classes is persisted; raw
exception text, tracebacks and provider-native values are neither stored nor hashed.
Successful normalization and unexpected/system exceptions create no failure artifact. A
schema-v6 registry API verifies the exact artifact and Bronze replay before entering SQLite,
then atomically changes the primary run from `RUNNING` to `FAILED` and inserts its exact
failure reference. Exact retries are idempotent, supporting runs must already be exact
`SUCCESS` records, and this failure path never creates `dataset_versions` or advances a
watermark. Live credentials/endpoints, BSE acceptance and automatic provider fallback or
secondary-row selection remain open; the implemented BaoStock path is corroboration only.

Effective-dated market-rule and explicit security-trading-event contracts are also
implemented, together with a pure PIT-safe daily price-limit resolver and immutable,
content-addressed Silver Parquet publication/replay. The code contains no real-world exchange
ratios or effective dates and never infers risk-warning or no-limit treatment from a security
name. A source-backed official historical rule/event corpus, its ingestion path and live
three-exchange acceptance are still open; BSE calendar acquisition remains unsupported.

The manifest-pinned market analytics boundary is also implemented for explicit exact heads of
the four P2 datasets: daily bars, daily indicators, adjustment factors and suspensions. It
completes the full verified replay first and then selects only the current head generation's
partition map; it never scans a directory or resolves a mutable "latest" dataset. Rows are
projected as of one decision time only when `event_time`, `available_at`, `observed_at` and
`ingested_at` are present and no later than the cutoff, and `source_updated_at` is either null
or no later than it. The attestation preserves the worst commit/partition/batch/reconciliation
quality: GREEN and AMBER remain visible, while RED is rejected. Typed, bounded
projection/date/symbol filters run in a disposable in-memory DuckDB connection; callers cannot
submit SQL, and external access, extension loading/autoload, temporary spill and mutable
resource settings are disabled or locked before data is exposed. Exact-schema, deterministic
Arrow is the primary output. Feature inputs can be created only through the loader, which
rechecks the dataset/schema/decision-time/row-count/quality binding and row scope to prevent a
caller from splicing a subset under another attestation. It rejects dates after the Shanghai
decision date, preserves canonical order, and offers Polars only as an optional lazy
conversion. The feature boundary now also implements
`factor_adjusted_daily_return.v1` as a factory-only Arrow result. For each symbol it joins every
history-scope Tushare bar to the exact same-day Tushare factor and computes adjacent actual-bar
return as `(P_t F_t)/(P_{t-1} F_{t-1})-1`; `history_start_date` may precede
`output_start_date` solely to supply that first output row's lookback. Missing factors fail the
whole batch, while missing calendar sessions are not synthesized: there is no zero fill,
interpolation, `pre_close` substitution or cross-provider mixing. Arithmetic uses Decimal,
rounds once to `1e-12` with round-half-even, and fails the whole batch if the
`decimal128(24,12)` output cannot represent a value. The row's event time remains the current
bar event, while availability, observation and ingestion times are the maxima across the
current and, when present, previous bar/factor pairs. Both exact upstream attestations remain
attached and effective quality is the worse of GREEN/AMBER. This is a feature-only total-return
measure derived from factor-adjusted closes, not an execution price; independent corporate-action
reconciliation, Gold publication, a persistent DuckDB database and live-provider validation
remain unimplemented.

The implemented `industry_membership_history.v1` boundary accepts only source-backed
`historical_effective_interval` evidence. Its natural key is
`(symbol, taxonomy, taxonomy_version, level, effective_from)`; intervals are half-open, and
each row carries `published_at`, a source-document reference, and mandatory PIT
`available_at`, `source_record_id` and `revision_id`. One provider owns each
taxonomy/version. Duplicate keys, overlapping intervals, multiple revisions or mixed
providers are RED and cannot publish. The pure resolver derives the market date in
`Asia/Shanghai`, requires the exact taxonomy/version/level and an exact effective,
decision-available taxonomy code/name, and can require complete coverage for an explicit
symbol set. It never backfills current labels, falls back to an older interval when a newer
effective row is not yet available, infers membership, or fuses providers. Valid rows publish
to an exact Arrow Silver schema with interval/backfill metadata through an immutable,
content-addressed manifest; load rechecks the manifest and bytes, reconstructs the models and
reruns the complete validator. The generic reference publisher also recomputes official
membership semantics and binds row providers/run IDs before any write; load and registry
replay that official spec before advancing operational state. Bounded CSMAR observed-source
admission now replays a complete CITIC 2.0 tree, security-specific implementation-start
history and complete annual corroboration; its explicit source version is separate from
CITIC 2024. Publication/availability uses the actual observed response bound, never guessed
historical timestamps. See [daily source intake](docs/DAILY_DATA_INTAKE.md). Whole-market
and historical-publication acceptance remain open. Neither are provider fallback/fusion,
or multi-revision correction/tombstone selection for membership. Cross-dataset history is now
closed by the decision-input snapshot described below; that binding does not turn fixture data
into accepted provider coverage.

`fundamental_fact_pit.v1` models balance-sheet, income-statement and cash-flow facts only;
provider `financial_indicator` rows remain excluded because the current dictionary maps raw
statement fields rather than derived indicators. A statement identity
is `(symbol, statement_type, consolidation_scope, filing_type, period_basis, period_start,
period_end)`, and a fact key adds `(metric, revision_id)`. Every fact also persists required
`source_company_type` as an opaque provider-normalized code. It is not part of canonical
statement identity, but every fact in one revision bundle must agree on it and a completeness
profile checks each bundle against the same `profile.comp_type`. Every revision is
evidence-backed as one `full_statement_snapshot`: `revision_sequence=0` is original, later
contiguous sequences are restatements, and the opaque top-level `revision_id` must match PIT
lineage. The literal records a provider/source assertion that the rows form one statement
snapshot; even with a metric profile, it proves only the profile's required metrics rather
than every economically possible line item.

The separate closed CNINFO nonbank epoch can retain both full original PDFs and
replay two native annual/interim document rows into twelve current-period facts
across balance, income and cash-flow statements. It uses a scale-one yuan
dictionary, preserves total versus parent-attributable profit, and does not publish
comparatives as new earlier originals. PostgreSQL, Bronze, full-PDF reparse,
dictionary and Silver lineage remain verifiable on retry. This publication does
not establish correction-population completeness, operational source admission or
a complete daily snapshot; the existing bank epoch is unchanged. See
[daily source intake](docs/DAILY_DATA_INTAKE.md).

The pure `fundamental_statement_at` resolver validates the entire supplied history, filters on
both `published_at` and `available_at`, and atomically selects the highest eligible revision.
It never combines metrics from different revisions. With no `expected_metrics`, raw inspection
returns all facts provided in the selected source-asserted bundle and makes no metric-coverage
claim. Callers can either pass explicit `expected_metrics` or use the profile-aware resolver;
all requested/profile-required metrics must exist, while additional facts are allowed. An
unavailable new revision therefore leaves the prior source-asserted bundle visible until the
boundary is reached.

V1 recognizes consolidated/parent-company scope and the calendar `q1`/`h1`/`q3`/`fy`
boundaries. Balance sheets are instant facts with equal start/end dates; income and cash-flow
statements are year-to-date from January 1. PIT event time resolves to period end, and
publication/availability lineage cannot move backward or precede the economic event.

Publication evidence distinguishes an exact `source_timestamp` from a source date mapped
conservatively to Shanghai `23:59:59.999999`; date-only evidence cannot become available
before `00:00` the next Shanghai day. Values accept finite `Decimal` input only—never float—and
use explicit units. CNY amounts and CNY-per-share facts require `currency=CNY`; share facts
are integral; fractions and multiples have no currency.

The baseline external dictionary is the canonical JSON file
`configs/fundamental_metric_dictionary.tushare_core.v1.json`. Its dictionary version is
`tushare-core.v1`, its semantic fingerprint is
`255bab98152f107216114f915425b4c779c42b37844d68eb48cd90251b114656`, and the exact resource
SHA-256 is `b3946c23ac4a731b0bbc85c5e25cfd6e81ecd7af2f21be3637f365dc2446da76`.
The file binds Tushare source projections, company-type profiles (`comp_type=1..4`),
source-to-canonical metric mappings, units, currency, scale and required metric sets. Loading
requires an absolute path plus the exact resource hash; durable replay publishes the same
canonical bytes under the content-addressed Silver
`_metadata/fundamental-metric-dictionaries/.../dictionary.json` path. The dictionary is
configuration evidence, not proof of provider access or historical coverage.

The injected-client Tushare adapter supports only the ordinary `balancesheet`, `income` and
`cashflow` endpoints for one explicit symbol and a bounded announcement-date interval. Each
request binds the dictionary version/fingerprint and projects the eight provider identity
fields plus only the selected metric fields. The first canonical profile accepts
`report_type=1` (consolidated) and `report_type=6` (parent company) only; provider `comp_type`
means company type, not consolidation scope. Other report types remain Bronze-only and fail
normalization. Provider `end_type` is retained only inside the provider-native identity; it is
opaque and never determines filing or quarter semantics, which come from the canonical
`end_date` boundary. The normalizer is deliberately original-only: only `update_flag=0` can
become `revision_sequence=0`; `update_flag=1`, duplicates and ambiguous rows fail closed
because the provider flag alone does not establish an ordered revision chain. For date-only
evidence it uses the later of `ann_date` and `f_ann_date`, maps that Shanghai date to local
end-of-day, and makes the facts available no earlier than the next Shanghai midnight. The
precise source boundary is recorded in
[`docs/research/TUSHARE_FUNDAMENTAL_SOURCE_CONTRACT.md`](docs/research/TUSHARE_FUNDAMENTAL_SOURCE_CONTRACT.md).

The implemented storage boundary pins the exact Arrow schema, field order, primary key and
metadata, including non-null `source_company_type`, with `value` stored as
`decimal128(38,12)`. Publication rejects the entire batch instead of rounding or truncating
when any original `Decimal` has more than 12 fractional digits or more than 26 integer digits.
Original input scale is authoritative, so trailing fractional zeros still count toward the
12-digit scale limit.

Typed publication validates the complete history, creates an immutable content-addressed
Silver Parquet version, and pins file bytes and lineage in a checksummed manifest. The common
publisher accepts only the official fundamental spec, recomputes domain quality, and binds
record providers and ingestion run IDs to the declared manifest context before writing. Typed
load requires an externally pinned expected manifest hash, then verifies the
content-addressed manifest location, file checksums, exact schema, logical content-derived
dataset version, quality summary and provider/run lineage, reconstructs the strict models and
reruns the complete history validator. Registry admission performs the same official-spec
replay before opening the state-changing transaction and binds the primary run and row-level
provider/ingestion times to that immutable artifact. A new run cannot borrow an older artifact
without a separately implemented reuse attestation, so a self-consistent but semantically
invalid or unrelated artifact cannot advance run, dataset-version or watermark state.

The fundamental replay layer adds a content-addressed
`fundamental-bronze-silver-replay.v1` attestation. It pins one exact Bronze manifest and
request/source schema, the exact dictionary artifact and bytes, normalizer/profile/company
type, exact Silver manifest/schema/content and row counts. Loading the attestation reloads
those references, reruns normalization and profile completeness, and requires structural
equality with the stored Silver facts.

`assess_fundamental_supplied_scope_completeness` evaluates only a caller-supplied in-memory set
of records and exact expected identities under one dictionary profile. Its
`FundamentalSuppliedScopeCompletenessReport` status is either `complete_supplied_scope` or
`incomplete_supplied_scope`; it fixes `denominator_kind=caller_supplied_identities`,
`history_coverage_claim=false`, `source_horizon_verified=false` and
`fact_artifact_attested=false`. The report binds both `records_fingerprint` and
`expected_scope_fingerprint`, but those hashes do not turn caller input into acquisition or
artifact evidence. This API cannot certify provider history, full-market scope or historical
collection coverage.

One provider owns a fundamental dataset; fusion and fallback are not resolver behavior. This
offline slice still has no validated real credentials, Tushare points/entitlements or real
history coverage, no source-backed corrected-statement revision chain, and no large-scale
fundamental partitioning.

The offline event boundary stores source state, not trading instructions. Corporate actions
are atomic, source-backed revision snapshots for ordinary A shares: corrections become new
immutable revisions, and an as-of query switches the entire snapshot only after both its
announcement and availability cutoffs. Each action snapshot binds one closed official source
authority to a namespaced document identity, authority-matching reference, media type, byte
size, announcement clock and lowercase SHA-256 of the authoritative bytes actually retrieved;
conflicting evidence fails closed. A later revision must cite a new document identity.
Announcement corrections, supplements, replacements and cancellations are retained as new
immutable document metadata linked to earlier documents; the Silver table keeps official
references and hashes of bytes actually obtained, but no source body or LLM extraction.
Date-only evidence is bounded at Shanghai end-of-day and cannot become available before the
following Shanghai day. Exact Arrow schemas, content-addressed manifests, typed reconstruction
and registered-domain validation make both histories replayable offline from an externally
pinned manifest hash. This does not establish live acquisition, population coverage,
adjustment-factor reconciliation, execution eligibility, tax/cash treatment or any portfolio
mutation. See the
[`A-share Event Source Contract`](docs/research/A_SHARE_EVENT_SOURCE_CONTRACT.md).

`decision-input-snapshot.v1` now closes the historical input boundary without containing a
score, forecast, policy action or portfolio mutation. It requires exactly eleven replay roots:
security master, trading calendar, the four P2 market heads (daily bar, daily indicator,
adjustment factor and suspension), industry taxonomy and membership, fundamentals, corporate
actions and announcement metadata. The four market inputs bind exact dataset commits; the
other seven bind exact Silver manifests. Every binding retains its canonical content-addressed
path, externally pinned manifest SHA-256, dataset/schema/reader version, artifact creation time
and effective replay quality. A separate canonical projection scope pins the resolver version,
the common UTC `decision_time`, explicit exchange/date or taxonomy parameters, expected-universe
hash, selected-row count and selected-row content hash. The four market scopes must agree,
taxonomy and membership scopes must agree, and fundamental/corporate-action/announcement
scopes must agree. Every ranged scope ends no later than the Shanghai decision date, and every
upstream data artifact must already exist by the cutoff.

The expected-universe v1 JSON is deterministic derived proof, not evidence that this derived
file itself existed at the historical cutoff: its v1 contract has no creation timestamp and it
may be regenerated later. Authority comes from its exact security-master and calendar source
paths/hashes/versions, whose manifests must predate the cutoff, plus exact replay at the same
`decision_time`. Snapshot integrity is kept separate from decision readiness and historical
coverage. V1 always records `HISTORY_COVERAGE_UNATTESTED`; unsupported BSE coverage and any
AMBER effective dataset quality remain visible, while `market_rule` and
`security_trading_event` are explicitly unavailable optional modules.
`build_decision_input_snapshot` derives declarations only from replayed explicit sources;
`write_decision_input_snapshot` and `load_decision_input_snapshot` use the same replay primitive.
Canonical JSON is published under an immutable `snapshot_id=<content_hash>` path; a correction
creates a new content-addressed snapshot with `supersedes_snapshot_id`, and registry admission
replays the entire pinned closure before accepting it.

See [Data & Storage Architecture RFC](docs/architecture/DATA_STORAGE_RFC.md).

## P4 Market & Sector Baseline

The supported P4 entrypoint, `build_market_sector_baseline`, accepts one storage-loaded P3
decision snapshot and derives the universe, cutoff, date range and exact market heads from that
closure. It produces a deterministic five-state market regime with attributed 20/60/120-session
trend, breadth, liquidity, stress and style components, plus a deterministic industry
leaderboard with relative-strength, breadth, volume/turnover, trend-quality and stage evidence.
Every formula, threshold and weight is embedded in the content-addressed result.

P4 v1 is intentionally conservative about what is missing. External-risk data and the sector
earnings/valuation/catalyst feature artifacts are explicit `UNAVAILABLE` inputs and are
reweighted, never filled with zero. Historical windows still use the decision-date universe,
and P3 does not attest the full historical open-session sequence. Horizons therefore mean the
last N observed market dates and expose their date bounds. All outputs carry
`HISTORICAL_UNIVERSE_COVERAGE_UNATTESTED` plus
`HISTORICAL_SESSION_CALENDAR_UNATTESTED` and remain `DEGRADED`. Exposure bands,
sector stages and eligibility fields are research diagnostics only; they cannot create target
weights or orders.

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
2. **P1 Reference Data**：historical security master, status history, calendar and industry taxonomy.
3. **P2 Market Data Lake**：OHLCV, indicators, adjustment factors, suspensions and incremental promotion.
4. **P3 PIT Fundamentals & Events**：financial revisions, corporate actions, announcements and industry history.
5. **P4 Market & Sector Baseline**：market regime, breadth, style and sector rotation.
6. **P5 Stock Discovery**：tradable universe, structural-low score and opportunity ranking.
7. **P6 A-share Backtest**：execution simulator and walk-forward evaluation.
8. **P7 Forecast V1**：3/5/10/20-trading-day research labels, purged walk-forward, Logistic/Ridge baselines and a lazy optional calibrated LightGBM challenger; never policy-authorized in v1.
9. **P8 Portfolio & Policy**：rules-only risk budgeting, position sizing and action mapping; P7 output is not an action input.
10. **P9 Daily Operations**：pinned-P3 daily run/replay, calendar-derived freshness, immutable reports and static schedule rendering.
11. **P10 News/LLM Evidence**：timestamped extraction and evidence cards without decision authority.
12. **P11 API/UI**：read-only FastAPI and compact dashboard after the pipeline is stable.

The detailed 10–12 week plan and acceptance criteria are in [Project Plan](docs/PROJECT_PLAN.md).

## Local Bootstrap

```bash
# Python 3.12
# Install PostgreSQL 17 first (macOS: brew install postgresql@17).
uv sync --locked --extra dev --extra lakehouse --extra etl --extra events --extra api --extra postgres --no-editable

uv run --no-sync ashare-decision init-local
uv run --no-sync ashare-decision doctor
uv run --no-sync ashare-decision runtime-check
uv run --no-sync ashare-decision daily-run --request path/to/daily-request.json
uv run --no-sync ashare-decision replay-run \
  --manifest-path snapshots/.../manifest.json \
  --manifest-sha256 <sha256>
uv run --no-sync ashare-decision daily-schedule --eod-trigger-date 2026-09-03
uv run --no-sync ruff check .
uv run --no-sync mypy src
uv run --no-sync python scripts/ci_test_shards.py --family core --shard 0 --shards 1 -- \
  --cov=ashare_decision_engine --cov-report=term-missing --cov-fail-under=75
```

The rules-only package is intentionally import-safe without ML extras. To develop or run the P7
Logistic/Ridge/LightGBM research adapters, sync the pinned optional runtime explicitly:

```bash
uv sync --locked --extra dev --extra lakehouse --extra etl --extra ml --extra events --extra api --extra postgres --no-editable
uv run --no-sync pytest -n 4 --dist worksteal --cov=ashare_decision_engine --cov-report=term-missing --cov-fail-under=75
```

CI partitions every core test across four disjoint shards, runs the Forecast modules with
ML extras, and requires all five coverage files before enforcing aggregate coverage of 75%.
Scheduling uses a versioned work-weight profile for expensive closure replays and collected
case counts for unprofiled modules. Modules stay in one shard and one worker so their full
input-closure fixtures are reused; the weights do not predict or guarantee wall-clock time.
Core tests whose names mention forecasts remain included. CLI network-opt-in tests exercise
both plain and colored terminal errors, compare their unstyled messages, and reject access
before private source setup in either mode.

The bounded CNINFO disclosure adapter uses the exact A-share issuer ID returned by the
official lookup. Both legacy `gssz` IDs and ten-digit numeric IDs are supported; the ID is
never constructed from a ticker. Ambiguous matches and malformed IDs stop before querying
disclosures. Supporting an issuer ID does not attest its historical disclosure coverage.

The macOS LightGBM wheel also requires the OpenMP runtime. Install it once with
`brew install libomp` before running the native LightGBM round-trip or the complete quality
gate. Linux CI obtains the required runtime through its platform wheel.

`init-local` creates validated, gitignored runtime paths and initializes the
versioned PostgreSQL operational registry (existing SQLite requires explicit migration).
`doctor` reports the backend and performs a local, zero-provider-network readiness
check and reports `READY_FOR_P1` only when configuration, paths and state schema are valid.
The non-editable sync makes the console entry point independently importable. After changing
packaged source, rebuild that installed entry point before CLI testing with:

```bash
uv sync --locked --extra dev --extra lakehouse --extra etl --extra ml --extra events --extra api --extra postgres --no-editable --reinstall-package ashare-decision-engine
```

`runtime-check` provides a read-only, metadata-only readiness report with exit 0/2 and fixed
diagnostic codes. The local API exposes process liveness at `/api/health` and readiness at
`/api/ready` (200/503). Neither endpoint acquires data, calls models, initializes storage or
declares investment readiness. See [runtime diagnostics](docs/LOCAL_RESEARCH_INTERFACE.md#runtime-diagnostics-no-data-acquisition).

## Relationship to the Old Repository

`A_share_premarket_core` remains a frozen research/data-infrastructure archive. This repository selectively reuses its strongest ideas—provider normalization, PIT semantics, immutable snapshots, network isolation, risk tests and selected adapters—but does not inherit the historical `goal*`, audit-governance, workflow-preservation or 23-page UI burden.

See [Migration Plan](docs/MIGRATION_FROM_PREMARKET_CORE.md).

## Current Status

**P1 Reference Data — contract and local storage slice implemented; live acceptance remains
open.** The repository now has effective-dated security-master history and PIT-safe
legal-universe queries, natural-day calendar validation and primary/fallback reconciliation,
effective-dated taxonomy nodes, injected-client adapters plus strict normalizers for the
accepted Tushare, BaoStock and AKShare projections, and immutable Silver publication with
manifest verification and transactional SQLite registration. Calendar acquisition is
currently limited to Tushare SSE/SZSE and BaoStock SSE; BSE has no accepted source and fails
closed. Current-only identity rows remain ineligible for historical-universe construction.

**P2 Market Data Lake — contracts and offline provider slices implemented, not
production-ready.** Strict canonical market records, the primary-provider daily completeness
gate, Tushare `daily`, `daily_basic`, `adj_factor` and `suspend_d` adapters/normalizers,
explicit Arrow storage schemas, logical content hashes and recursively checked JSON manifest
graphs are covered by synthetic or fixture-based offline tests. Expected-universe evidence is
rebuilt from hash-pinned security-master and calendar manifests; current BSE coverage remains
explicitly degraded. Real endpoints, credentials, Tushare points/entitlements and historical
coverage have not been validated. The implemented APPEND/UPSERT path binds each accepted batch
to its canonical row-content hash, writes and re-reads exact Parquet bytes, verifies quality
and universe evidence, traverses complete parent history, and registers the resulting head
with transactional SQLite compare-and-swap semantics. Bronze lineage is now byte-verified:
immutable canonical provider-result payloads and their exact request,
source-schema, header, timestamp, count, size and checksum bindings are replayed for every
historical batch owner. For the four supported Tushare projections, immutable primary-only
profiles now close the derivation gap: the exact Bronze result is re-normalized, every primary
row is selected, caller tables are compared exactly, and unknown versions fail closed
throughout the trusted path. Daily bars additionally implement the frozen comparison-only
Tushare-primary/BaoStock-secondary v1 profile for offline SSE/SZSE fixtures. It uses fixed
absolute tolerances (`0.01 CNY` for OHLC/pre-close, `100 shares` for volume and `1,000 CNY`
for amount), classifies exact/within-tolerance agreement as GREEN, missing secondary coverage
as AMBER and substantive conflict as RED, and never averages, fills, substitutes or mixes
BaoStock rows into accepted data. Two exact Bronze inputs, the content-addressed reconciliation
artifact and `partitioned-batch-manifest.v3` are replayed at materialization, commit,
registration and historical-read boundaries; RED cannot publish. The existing v2 batch path
is unchanged. Full-universe daily-bar batches also pin and replay an exact
same-provider suspension batch, then deterministically reproduce the decision-time
completeness report before publication, materialization, commit, registration and historical
replay. Deterministic normalizer-domain failures are independently persisted and replayed as
content-addressed `market-normalization-failure.v1` evidence; they cannot be interpreted as a
quality report, successful batch or commit, and successful/system-error paths produce no such
artifact. SQLite schema v6 registers the replayed exact reference in the same transaction as
the primary `RUNNING → FAILED` transition, idempotently, without touching dataset versions or
watermarks. Automatic provider selection/fallback, live credentials and endpoint acceptance,
an accepted BSE calendar, a source-backed official historical market-rule/event corpus and
its ingestion, automated
correction/compaction and proven partition-removal tombstones are still pending. The
effective-dated rule/event contracts, data-driven resolver and immutable reference storage
exist, but synthetic/fixture coverage is not operational exchange acceptance. No score,
forecast or recommendation is considered production-ready.

**P3 PIT Fundamentals & Events remains open.** Industry membership has a validated contract,
resolver and immutable Silver replay path, but no live/licensed adapter or accepted historical
coverage; its v1 specifically does not select or merge multiple revisions. Fundamentals
now use the `fundamental_fact_pit.v1` contract, atomic as-of statement resolver and exact-schema
immutable Silver publish/load with manifest/content verification and registered-domain replay.
The external `tushare-core.v1` dictionary, injected Tushare three-statement adapter,
original-only normalizer, profile/caller-supplied-scope completeness checks and exact
Bronze-to-Silver replay attestation are fixture-tested offline. Real credentials,
points/entitlements and historical collection coverage are not validated; corrected statements
still fail closed, and large-scale partitioning remains unimplemented. The offline event slice
adds `corporate_action_pit.v1` and `announcement_document_metadata.v1` contracts, PIT resolvers,
typed immutable Silver publication/load and registered-domain replay. It has no live adapter or
coverage proof, retains no announcement body, performs no LLM extraction or adjustment
reconciliation, and cannot change cash or holdings. The implemented
`decision-input-snapshot.v1` now binds and replays the exact P1/P2/P3 input closure and its
system-as-of selected rows. It does not prove live acquisition or historical population
coverage and does not make P3 production-ready.

**P4 Market & Sector Baseline — deterministic research baseline implemented.** The supported
builder replays one exact P3 snapshot, reopens and byte-semantically compares its four market
tables, derives factor-adjusted returns and produces a content-addressed market-regime result
plus CITIC sector leaderboard. All components, observed 20/60/120-date bounds, configured and
effective weights, contributions, confidence, stage evidence and deterministic tie breaks are
visible. Optional external/earnings/valuation/catalyst families are unavailable rather than
zero-imputed. Current-universe historical reuse and an unattested historical session calendar
force `DEGRADED`, non-execution semantics.

**P5 Stock Discovery — deterministic candidate funnel implemented as a research-only v1.** The
storage-backed path binds the exact P3/P4 closure, applies versioned listing-age, risk-warning,
history, latest-data, liquidity, membership and eligibility filters, and retains a machine-readable
reason set for every excluded symbol. Eligible stocks expose market/sector relative strength,
trend-repair, structural-low and volume-quality evidence, falling-knife veto/cap diagnostics,
confidence, a reproducible full ranking and exact top-30/top-10 prefixes. The result contract
reconstructs its Shanghai decision trade date, raw hard-filter facts, component formulas,
quality propagation, warnings, exclusions, score caps and ranks instead of trusting derived
labels. Fundamental-quality,
valuation and catalyst features remain unavailable until separately attested feature artifacts
exist. Historical session/universe coverage and upcoming-session corporate-action, price-limit
and suspension eligibility are not operationally proven, so P5 remains `DEGRADED`, cannot issue
orders and is not a validated alpha strategy.

**P6 A-share Backtest — deterministic execution mechanics implemented for synthetic/offline
validation.** `simulate_daily_backtest` is a pure event-driven daily engine with the fixed
`signal at close → next exchange open` convention. It resolves the effective security
classification and price-limit rule at the simulated open, consumes only unadjusted executable
prices, processes sells before buys, tracks acquisition lots with T+1 sellability, applies
whole-lot and full-position odd-lot rules, and refuses fills during full/open suspension or at
an adverse one-price limit. Fee/tax schedules are separate PIT-visible effective histories;
the engine contains no hard-coded current tax rate. Capacity and price impact use an explicit
lagged median-amount/volatility record, so execution-day volume never leaks into an opening
fill. Every positive fill additionally requires replay-bounded, source-referenced opening
evidence whose observation window lies wholly in the 30 minutes before the official opening
call-auction result. It carries a declared source-content digest, an executable price envelope
and side-specific buy/sell share availability; zero-volume bars cannot fill and held positions
carry their prior mark as stale rather than treating zero-volume OHLC as a fresh price. Actual
execution-price notional remains below the configured participation cap. Every PIT clock is
bounded by an explicit `replay_as_of`, every supplied open session must have closed by that
cutoff, and capacity is anchored to the preceding open session and available by signal
generation. The complete request also identifies the signal batch by source reference and
content digest, including an empty research batch.

Each fill uses one cash-quantum-aligned settlement delta consistently for cash and buy book
cost or sell proceeds. Results bind the complete request hash and retain `replay_as_of` as the
knowledge cutoff, while the final portfolio state's economic `state_as_of` equals the exact
official close of the last replayed session. Valuation evidence may arrive after that economic
close but must remain within the replay cutoff. Results expose every order reason,
share/order fill ratio, fee component, slippage cost, participation, gross/one-way turnover,
daily NAV, drawdown and stale valuation; strict reconstruction recomputes their accounting
identities. Simulation, execution math and validation share one fixed Decimal context, while
canonical decimal hashing is context-free, so caller precision cannot change outputs or IDs.
The request bounds Decimal coefficient width, individual share counts and aggregate holdings by
symbol. Capacity is first retained as a
whole-share ceiling so a legal full-position odd-lot sale is not erased by standard-lot rounding;
buys and ordinary sells remain whole-lot constrained. Every rule's minimum price still applies
on explicit no-price-limit sessions, and modeled prices below it become no-fill outcomes.

The Arrow-shaped research adapter only translates exact research rows into the same strict
order contracts and then calls the event simulator; it has no second, more permissive fill
path. `assess_decision_snapshot_backtest_readiness` makes the present P3 boundary explicit:
P3 v1 is one cutoff, fixes historical coverage as unattested, omits market-rule/security-event
roots and gives corporate-action records no cash/inventory accounting authority. Consequently
only a fully closed synthetic fixture can be `SYNTHETIC_VALIDATED`; every real-data v1 result is
`RESEARCH_ONLY_DEGRADED`, never execution-authorized. Missing negative suspension or corporate-
action coverage blocks the order, and an unresolved corporate action affecting a held position
stops performance calculation instead of silently ignoring the event. A held symbol's raw
`pre_close` must also equal its prior raw mark; an unexplained break fails closed because P6 v1
has no ledger authorized to book an apparent ex-rights event. A longitudinal
backtest-input manifest, independently reconciled corporate-action accounting, accepted
historical rule/event corpus, Gold publication and live historical acceptance remain open.
Canonical request, signal-source, evidence and result hashes are deterministic content-integrity
identities, not trusted signatures or proof that the declared source bytes were externally
accepted. Real promotion additionally requires independently verified source artifacts and
externally pinned accepted manifests.

**P7 Forecast V1 — bounded research contracts only; every current model is disabled for
policy use.** The implemented boundary builds separate 3/5/10/20-official-trading-session
labels from two clocks: feature `decision_time`/`as_of_date` fixes what was knowable when the
signal was created, while label `available_at` fixes when the complete forward outcome became
knowable. Labels use independent stock and research-benchmark return series, and incomplete
horizons retain an explicit non-`AVAILABLE` status rather than being imputed. Forecast V1
admits feature decisions only at exactly 08:30 Asia/Shanghai with `as_of_date` strictly before
the decision date; its SSE/SZSE/BSE regular-session contract accepts `session_close_at` only at
exactly 15:00. A different decision or close schedule requires a new versioned clock contract.
The current default research comparator is
`equal_weight_effective_universe_daily.v1`; it is not CSI data, is not an independently sourced
market benchmark and carries a survivorship blocker until historical effective-universe
coverage is attested. An official index calendar/benchmark may be added only through its own
source, license, PIT and replay contract.

Forecast evaluation uses date-grouped expanding purged walk-forward folds with ordered
train/calibration-fit/calibration-select/test blocks. Overlapping label windows are purged,
calibrator candidates fit and are selected only within the later validation period, and the
test block remains untouched until evaluation.
Regularized Logistic classification and Ridge excess-return ranking are the mandatory
scikit-learn baselines. LightGBM is imported lazily from the optional `ml` extra and is only a
challenger; absence of LightGBM cannot break the rules-only package or P8. Research reports
reconstruct Logistic event-probability Brier/log-loss/ECE/precision@K separately from Ridge
expected-return rank IC and assumed-cost long top-K evidence. Any future promotion additionally
requires a separate P6 cost-aware replay rather than relying on the assumed-cost summary,
accuracy or AUC; until that replay exists, `statistical_eligible` remains false.

The implemented source/feature/label/fold/model/calibration objects are strict,
content-addressed research contracts; each experiment embeds the defensively revalidated config
and its canonical hash, while OOS metrics and fail-closed promotion assessments are replayed
from their bound rows. A compact local store atomically publishes canonical JSON envelopes under
`experiments/models/calibration/reports/<artifact_id>/artifact.json`, rejects symlinks and
parent-directory swaps as well as mutable `latest` paths, and verifies exact bytes on load. It
is not Gold publication or a model serving registry. Content hashes are integrity identities,
not proof of source acceptance or strategy value. A closed synthetic fixture can validate
mechanics but cannot authorize a
recommendation, target weight, order or trade.
Inputs originating from the present P3/P5 real-data boundary remain
`RESEARCH_ONLY_DEGRADED`; all Forecast V1 source gates set `policy_use_authorized=false`, and
P8 remains deterministic rules-only.

**P8 Portfolio & Policy — implemented as a research-only rules boundary.**
`portfolio-policy.v1` turns the exact P5 baseline, an attested portfolio ledger snapshot,
effective-dated issuer/sector/style classifications and pre-cutoff risk evidence into three
jointly feasible lower/base/upper weight vectors. The risk feature layer derives annualized
volatility, downside volatility, maximum drawdown and deterministic positive-correlation
clusters from factor-adjusted returns. Under-observed relationships share one conservative
`UNRESOLVED_CORRELATION` cluster rather than being treated as independent. P8 accepts only the
intact factory-produced risk object, so changing derived statistics and recomputing a public
hash is not an accepted provenance path.

Sizing starts from the P4 exposure band and can only shrink through portfolio drawdown, input
quality, inverse risk, liquidity/exit capacity, the 15% single-stock and issuer caps, 35% sector
cap, 45% correlation-cluster cap, 10% cash floor and conservative 18% weighted-risk proxy.
Unused budget remains cash. The action state machine emits `AVOID/WATCH/HOLD/ADD/REDUCE/EXIT`,
keeps the desired action separate from T+1/turnover feasibility, and prioritizes risk reduction
before adds. Observed current/sellable weights retain exact fixed-context ratios, and each add
is checked again against the post-sell cash, exposure, single-name, issuer, sector, cluster,
liquidity and weighted-risk state. The ledger requires an exact 15:00 Shanghai close, rejects
future acquisition lots and recomputes end-of-session-flow-adjusted NAV; insufficient attested
NAV coverage uses the conservative 35% exposure multiplier. It produces weight plans—not
shares, orders or fills—and the next opening auction is always explicitly unattested. Every
current result is `RESEARCH_ONLY_DEGRADED`,
`actionable=false` and `execution_authorized=false`; no P7 model or probability exists in the
P8 schema or call signature.

**P9 Daily Operations — engineering boundary implemented; rollout evidence remains open.**
`daily-run` consumes one immutable, already-published `decision-input-snapshot.v1` containing
the exact eleven-source P3 closure plus the request-bound portfolio evidence. It makes no
provider call, reruns the factory P3 → P4 → P5 → risk → P8 rules-only chain, and publishes a
content-addressed bundle containing `request.json`, an optional `decision.json`, `report.json`,
`report.md` and a manifest written last. A critical input or integrity failure publishes an
explicit RED bundle without a fabricated decision or action. `replay-run` performs a
zero-network hash-first load, rebuilds every factory result and requires the P8 and report bytes
and all P3-to-P8 identities to match. RED replay must reproduce the same failed stage and
failure category from immutable inputs; hash-valid failure JSON alone is insufficient.

SQLite schema v7 adds four dedicated control-plane tables: `daily_runs`,
`daily_job_attempts`, `daily_decision_registry` and `paper_decision_reviews`. The report always
retains all eight stage summaries, while `daily_job_attempts` contains only stages that were
actually attempted; skipped, disabled, deferred and blocked stages do not receive invented
attempt rows, and only `publish-report` points at the final daily manifest. P9 v1 never executes
P7: `train-or-score` is `DISABLED/0` on a completed path, or `BLOCKED/0` when an earlier failure
terminates the causal chain. A current-core completed run is AMBER rather than a fabricated
GREEN. ORANGE requires a core age above the canonical budget but within the fallback
budget and an explicit `STALE_ACCEPTED`; RED means no decision is available. The reusable retry
primitive retries only `UPSTREAM_TRANSIENT`, but the pinned offline runner has no retryable
provider operation in v1.

Both `HISTORICAL_DRY_RUN` and `LIVE_PAPER` consume the pinned local P3 closure in v1;
`LIVE_PAPER` emits `LIVE_INGEST_NOT_IMPLEMENTED_USING_PINNED_P3` and does not enable a live
provider path. A new `LIVE_PAPER` request is nevertheless fail-closed: its operating date must
be the current Shanghai date, it must start inside the configured 08:30–08:40 policy window,
and the pinned official calendar must show every covered exchange open. Core market age is
derived from the latest replayed daily-bar/daily-indicator/adjustment-factor dates and completed
sessions in that same pinned calendar; no caller-provided day/session count is trusted.

`daily-schedule` deterministically renders the eight versioned Asia/Shanghai civil-time windows
from an explicit EOD trigger date. It neither infers exchange trading days nor installs or
mutates launchd, cron or another operating-system scheduler. The final close-time review stays
`UNASSESSED_P6_CLOCK_MISMATCH`: P8's 08:30 decision report cannot be presented as the outcome of
P6's `close signal → next open` execution clock. Every P9 output therefore remains research
only, `actionable=false` and `execution_authorized=false`; no order or fill is created. The
engineering implementation and fixture-backed replay criteria do not constitute the Week 11
five-consecutive-trading-day dry-run evidence, which must still be accumulated without manual
code edits before that rollout gate can close.

**P10 Event Evidence — text/PDF provenance and explicit DeepSeek transport implemented; source/semantic acceptance open.**

`event-source`, `event-extraction`, `event-evidence` and `replay-event-evidence` form a separate
research-only evidence workflow. The request pins one exact P3 announcement projection and can
optionally pin the corresponding P9 daily bundle. Neither workflow overwrites that daily report,
mutates the daily run journal nor supplies P8 weights. These offline commands never invoke a
model; the separate opt-in `deepseek-extract` command can make one paid request per invocation.

Original locally supplied bytes must match the P3 document SHA-256 and size. Retaining them
requires a separate user-attested retention reference; the source's metadata-access evidence
does not automatically grant body-retention, model-transmission or redistribution rights.
Original `text/plain` UTF-8 and versioned PDF-derived text are supported. PDF text retains the
original hash, pinned parser version, page boundaries, derived-text hash and actual parsing clock;
replay re-extracts the original PDF. Encrypted, image-only and malformed PDFs fail closed.
HTML and OCR remain unsupported. Converted text must never replace the original document hash.

External extraction JSON is strictly typed and source-anchored: each claim must name a disclosed
symbol and reproduce an exact half-open Unicode-code-point span. Model/version, exact supported
prompt and prompt hash, raw response, generation time and recording time remain in the immutable
trace. These model/prompt declarations are not independently verified invocation receipts.
Labels and confidence are **unverified model interpretations**, even when their quotes match.
Unexpected fields, including target weights, fail validation. Missing or future evidence, stale
documents and unsupported media produce explicit statuses, not synthetic neutral scores.

```bash
# All paths below are user-supplied examples; SHA values must be real retained artifact hashes.
uv run ashare-decision event-source \
  --snapshot-path <exact-pinned-p3-path> --snapshot-sha256 <p3-sha256> \
  --document-id <pinned-document-id> --body-file <local-original-file> \
  --retention-reference <your-retention-evidence-reference>

# Use the exact EXTRACTION_PROMPT constant from data/event_evidence.py for external extraction.
# prompt-file contains those exact UTF-8 bytes, with no appended newline.
uv run ashare-decision event-extraction \
  --source-path <returned-source-path> --source-sha256 <returned-source-sha256> \
  --response-file <external-response.json> --prompt-file <exact-prompt.txt> \
  --model <model-version> --generated-at <timezone-aware-ISO-time>

uv run ashare-decision event-evidence --request <local-request.json>
uv run ashare-decision replay-event-evidence \
  --manifest-path <returned-bundle-path> --manifest-sha256 <returned-bundle-sha256>
```

An `event-evidence-request.v1` JSON contains `decision_time`, `decision_snapshot: {path, sha256}`,
optional `daily_snapshot: {path, sha256}`, sorted/unique `sources` and `extractions` reference arrays,
and `code_version`. Omitted arrays mean absent evidence, not automatic discovery. Policy defaults
are versioned in `EventEvidencePolicy`: 4 MiB source, 256 KiB response, 168-hour publication age,
1,000 documents, and `policy_use_authorized=false`. A response is `{"claims": [...]}`; each claim
contains only `symbol`, `event_type`, `polarity`, `confidence`, `start`, `end`, and `quote`.

The source-retention and response-recording CLI clocks use actual UTC time; importing old files
today cannot make their derived claims usable at an earlier historical decision cutoff. Eligible
evidence must satisfy all source, retention, generation and recording clocks at that exact cutoff.
The bundle points to canonical request/report JSON, typed Parquet features and escaped Markdown
evidence cards. Replay validates the entire source/response closure and reconstructs all outputs
offline. Coverage means **only the pinned P3 scope**, never whole-market announcement coverage.

`event-parse-pdf` produces `event-text.v1`; `event-text-extraction` validates external claims
against its exact Unicode spans within one page. The parser is `pypdf-6.19.0-plain.v1`, in an
isolated process with a 15-second wall timeout, 10-second CPU limit, 100-page/250,000-character
budgets and a memory guard (768 MiB address-space limit on Linux; sampled RSS guard on macOS).
This is resource containment, not a security sandbox or an OCR/visual-layout fidelity guarantee.

DeepSeek uses a fixed HTTPS endpoint, JSON mode, no redirects or automatic retries, a
32,000-character input limit and 4,096 output tokens. Successful calls save request/response
bytes and a replayable local transport receipt, never the authorization header. A receipt is
not a provider signature and does not certify semantic quality. Empty, truncated or invalid
outputs are rejected. See [local setup](docs/LOCAL_RESEARCH_INTERFACE.md) for safe key setup.

P10 remains incomplete: documented/licensed live announcement acquisition, entity/semantic
quality evaluation, event lifecycle interpretation and out-of-sample incremental-value evidence
are still open. A synthetic live call proves connectivity only. Corrections/cancellations are
displayed as P3 relationships, not silently resolved into a final investment conclusion.

**P11 API/UI — local read-only snapshot browser.**

Run `uv run ashare-decision serve` and open `http://127.0.0.1:8765`. Market, Sector, Candidates,
Portfolio and History render only persisted P9 reports, with explicit snapshot clocks, warnings
and research-only status. The UI contains no provider/model calls, strategy recalculation,
order controls or invented demo records. GET routes validate stored hashes and identities; this
is not full factory replay. Use offline `replay-run` for that stronger check. Missing journals
produce an empty view; damaged or incompatible journals produce an error, not stale decisions.
The compact interface is served from the same FastAPI process instead of introducing the
previously proposed separate Next.js application. It is not an authenticated network deployment.
The shared runtime panel shows current directory/database checks and manual recovery hints;
refresh, timeout and invalid responses clear older results. Snapshot loading and runtime checks
are independent. See the [interface guide](docs/LOCAL_RESEARCH_INTERFACE.md).
