# 研究数据仓库

用于归档已有行情、个股和月末收据，按指定时刻还原当时已完成的整次核对。无需 CSMAR、个人令牌或外部网络。研究数据和已验收的行情、财务快照分开管理。

## 建库与同步

本机需有 PostgreSQL 17 和 Python 3.12。新环境可用下列命令。已有环境在原有安装参数中加入 `--extra lakehouse --extra postgres` 即可。

```bash
uv sync --locked --python 3.12 --extra lakehouse --extra postgres --no-editable
uv run --no-sync ashare-decision init-local
uv run --no-sync ashare-decision warehouse sync
uv run --no-sync ashare-decision warehouse verify
```

- `init-local` 初始化本机专用 PostgreSQL 和状态定位文件。已有旧 SQLite 数据库时遵循[迁移说明](STATE_POSTGRES.md)，不覆盖或自动回退。已有 PostgreSQL 工作区只需确保服务已启动。
- `warehouse sync` 扫描 `data/reports/public-quotes/` 与 `data/reports/public-research/` 的规范 JSON。用 `--receipt SHA256` 只处理一份。它不会解析 CSV 或 Markdown，也不会重新请求数据。输出区分新增 `created`、已登记 `unchanged` 和失败 `failed`。
- `warehouse verify` 从 PostgreSQL 索引出发，重放 Bronze，按表比对列类型、数据、文件摘要及行数。输出每个版本的来源、质量问题计数与单源指标数。原始报告目录离线时仍可验证。空索引返回空列表。
- 需要采集完成后直接入库时，安装 `quotes` 扩展，并在 `intake month`、`intake research` 或 `intake quote` 上追加 `--store`。原始命令仍默认只生成收据。启用写入后，先输出 `FINAL` 及收据位置，登记成功再输出 `STORED`。数据库故障时已保存的收据可用 `warehouse sync --receipt SHA256` 重试，不用重新取数。
- 同步或完整性核验失败返回 1。成功存储部分数据、冲突或来源失败记录不会消除原有状态。带 `--store` 的采集仍可返回质量退出码 2。核验通过只表示数据可复现。

## 存储布局

```mermaid
flowchart TD
    R["已保存的行情、个股、月末 JSON"] --> C{"哈希和离线重算一致"}
    C -->|否| X["报告失败，不登记"]
    C -->|是| B["Bronze 原样归档规范收据"]
    B --> S["Silver 六张带类型的研究表"]
    S --> G["Gold 月末股票估值宽表"]
    S --> M["逐版本清单与文件校验"]
    G --> M
    M --> P["PostgreSQL 事务登记版本"]
    P --> H["按收据或截止时点选择版本"]
    H --> V["校验归档并重算各表"]
    V --> Q["DuckDB 在内存中查询核验后的表"]
```

文件路径统一采用 `data/<层>/public-research/v1/sha256=<收据摘要>/`。每份收据对应一个不可变版本。重复采集同一个交易日会保留不同的核对时钟，不能把多个版本相加当成证券数量。

| 位置 | 用途 |
| --- | --- |
| Bronze · `receipt.json` | 与已验证收据逐字节相同，包含标准化源观测和安全错误码。上游未保存的原始网络载荷无法从中还原。 |
| Silver · `attempts.parquet` | 来源、公开端点或 SDK、开始和接收时钟、耗时、顺序与失败原因。 |
| Silver · `metrics.parquet` | 每股每字段一行。包括行情、估值、换手、融资融券、资金流和利率。以 `DECIMAL(38,12)` 保存数值，附单位、采用来源、支持来源和单源标记。宏观数据随查询上下文保留，不能按股票相加。 |
| Silver · `quality.parquet` | 缺项、冲突双方原值、已撤回预览、来源失败、日历差异、股池缺失、名单外记录等。冲突值不进入已采用的指标表。 |
| Silver · `calendar.parquet` | 逐源、逐日保存交易标志及日历核对标志。自然日为 `calendar_date`，月末核对日为 `trade_date`。 |
| Silver · `universe.parquet` | 月末股票清单、板块、在交易或停牌状态。没有当日交易清单时，禁止从估值记录倒推股票资格。 |
| Silver · `disclosures.parquet` | 公告 ID、发布日期、标题及链接，无法由公告标题推导财务事实。 |
| Gold · `monthly_values.parquet` | 月报专用。按正常交易股票左连接同版本同日指标，保留收盘价、PE TTM、PB MRQ、PS TTM、总市值、可选换手率和单列 PB，各有来源。未覆盖或隔离的字段保持 NULL。主板可用 `--board main` 选择。 |
| Silver · `manifest.json` | 固定格式、来源策略、交易日、核对时钟、质量状态和所有文件的相对路径、长度、行数、SHA-256。 |
| PostgreSQL · `research.receipt_index` | 按工作区和收据哈希唯一登记清单摘要、类型、范围、核对时钟与质量状态。`research.research_index_metadata` 检查结构指纹。只存索引，不重复存放分析行。 |

首次写入时建立独立的 `research` 模式。既有 `state` v7、`csmar`、正式数据版本和日报水位均不变。生产环境仅使用已有私有 PostgreSQL 定位文件，不连接外部主机。研究行和输出均为 `policy_use_authorized=false`。

## 查询历史版本

以下为格式示例。将月份和查询截止时间替换为本地实际值。截止时间须带时区，不能用未来时刻。以交易日查询时仍需指定实际研究时钟。

```bash
uv run --no-sync ashare-decision warehouse history \
  --kind month --scope 2026-11 --as-of 2026-12-13T16:32:00+08:00

uv run --no-sync ashare-decision warehouse read monthly_values \
  --kind month --scope 2026-11 --board main --limit 5 --as-of 2026-12-13T16:32:00+08:00

uv run --no-sync ashare-decision warehouse read quality \
  --kind stock --scope 000001.SZ@2025-01-02 --field pb_mrq --as-of 2026-12-13T16:32:00+08:00

uv run --no-sync ashare-decision warehouse read attempts \
  --receipt RECEIPT_SHA256 --as-of 2026-12-13T16:32:00+08:00
```

- 用 `--kind month --scope YYYY-MM` 查询月报。单股研究用 `stock`，单独行情用 `quote`，两者的范围均为 `代码@YYYY-MM-DD`。也可以只用 `--receipt` 固定确切版本。
- `observed_at` 记录来源响应时钟。经核对的结论以整份收据的 `decision_time` 作为 `available_at`。迟到的补录只能按实际核对时钟使用。入库不会把今天采集的历史数字改写成当年已知信息。
- 选择截止时刻前或恰好该时刻的最新**完整版本**，包括失败版本。有相同核对时钟时要求指定摘要。失败、隔离和缺项都不会从旧版静默补值。截止时刻早于所有版本时拒绝读取。
- 查询仅针对当前版本核验后的 Arrow 表。固定 SQL 方案支持 `--symbol`、`--field`、`--board`，仅限含相应列的表。结果按稳定顺序输出，数字以精确十进制字符串返回，默认上限 100 行，最高 10,000 行。检查 `matching` 和 `truncated`，避免误把截断的样本当成全量。

## 财报与公司行动

财报沿用已存在的 `fundamental_fact_pit.v1` 三表历史，公司行动沿用 `corporate_action_pit.v1`。以下命令只读已经发布的正式 Silver 数据，要求明确的 Silver 相对路径及受信任的清单摘要。示例中的版本与摘要均须来自对应数据集。

```bash
uv run --no-sync ashare-decision warehouse statement \
  "dataset=fundamental_pit/version=${VERSION}/manifest.json" "$MANIFEST_SHA" 600000.SH \
  --statement-type income_statement --scope consolidated --filing-type fy \
  --period-basis year_to_date --period-start 2023-01-01 --period-end 2023-12-31 \
  --as-of 2024-04-01T09:00:00+08:00 --metric revenue

uv run --no-sync ashare-decision warehouse actions \
  "dataset=corporate_action/version=${ACTION_VERSION}/manifest.json" "$ACTION_SHA" 600000.SH \
  --as-of 2025-05-01T09:00:00+08:00
```

核对发布时间和可用时间后，选择当时可见的最高修订。指定的财务指标必须同属一版，缺项时直接报错。公司行动保留撤销记录。没有符合条件的公司行动返回空结果，不能据此证明历史覆盖完整。公开研究层不会用估值倍数替代原始财报，也不生成未经模型验证的 V/P、EV/EBITDA 或交易因子。

[月末估值研究](MONTHLY_VALUATION.md)可读取单版月末宽表和额外固定的 Silver 年报、行业归属与行业分类清单，独立对照 B/P 与三项等权排名。研究结果不回写原收据。[公开年报补采模式](MONTHLY_VALUATION.md#public-annual)单独保留采集时钟和规范化收据，只在观察完成后用于研究，不注册为过去的正式历史。

## 中断和备份

每份收据单独提交。先以不可覆盖的方式写入归档、表和清单，再逐一复核，最后才在 PostgreSQL 事务中登记。若写入在登记前中断，未登记的文件不会被读取。再次同步可以复用完全相同的文件。遇到同名不同内容的文件会停止该份写入，不能自动覆盖或删除。已登记版本在增量同步时复核文件摘要，`verify` 和 `read` 额外重建整份投影。

按[状态库备份流程](STATE_POSTGRES.md)备份 PostgreSQL，同时保存三层文件目录和原收据。建议暂停写入后一起备份。工作区绑定数据根目录绝对路径，变更根目录需要重新登记并核对。只备份数据库无法还原分析文件。
