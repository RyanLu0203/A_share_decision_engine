# 月末主板估值研究

`valuation` 在本地读取一份经过复验的月末收据，按交易日收盘时可见的年报和行业归属，比较同行 B/P 与三项等权排名。无需联网或 CSMAR，不改数据库结构，不产生交易指令。研究结果没有接入 P4、P5 或 P8 的评分和仓位。

## 使用

沿用[研究仓库](RESEARCH_WAREHOUSE.md)的 PostgreSQL 工作区和 `lakehouse`、`postgres` 扩展。若本机安装了旧的非编辑版包，需要先重装当前源码。已有依赖的开发环境可用 `uv pip install --no-deps .`。

```bash
uv run --no-sync ashare-decision valuation --scope 2026-11 \
  --as-of 2026-12-13T17:00:00+08:00 --limit 5

uv run --no-sync ashare-decision valuation --receipt "$MONTH_SHA" \
  --as-of "$CUTOFF" --refs valuation-inputs.json --symbol 600001.SH

uv run --no-sync ashare-decision valuation --replay "$REPORT_SHA"
```

第一条命令只使用月报，不提供年报和行业时会返回诊断及退出码 2。第二条使用固定的三个 Silver 清单。第三条重新验证市场收据、清单与原始时钟，并逐字节比对结果。使用实际的月份、可用时钟和摘要替换示例。

- `--scope YYYY-MM` 和 `--receipt SHA256` 二选一。仅允许带时区且不晚于当前时间的 `--as-of`。按月选择截止时刻前的最新收据，包括失败版。相同时刻有多版时需要指定摘要。
- 交易日和收据完成时刻单独保留。补采的月末行情只在核对完成后可用。12 月才取得的 11 月行情不能据此成为 11 月收盘时已知的交易信号。
- 不用 `--refs` 时仅计算正 `pb_mrq` 的倒数和非零 `pe_ttm` 的倒数。负盈利保留。独立的 `pb` 不替代 `pb_mrq`，两个诊断值不补年报因子。
- 所有在该月末交易的沪深主板股票先进入计算。随后才按 `--symbol` 和 `--limit` 展示，默认按代码显示 10 条。`matching`、`truncated` 只描述显示结果，`coverage` 始终描述全体。
- `report_path` 指向 `data/reports/monthly-valuation/<report_sha256>.json` 的完整、不可覆盖报告。每股保留观测、因子、行业、来源、名次和排除原因。整体保留来源端点、响应时刻、错误、覆盖、数据版本、质量与规则版本。重放只接受报告摘要，不接受其他时钟或清单。

| 退出码 | 含义 |
| --- | --- |
| 0 | 月报完整且至少有一个可比较的行业。个股仍可能有排除原因 |
| 2 | 合法查询的结果为缺交易名单、无可排名行业或原收据质量不完整。报告保留。命令行参数格式错误也可由 Typer 返回 2，此时无报告 |
| 1 | 无可见版本、清单错误、证据损坏、重放不一致或依赖缺失，停止输出 |

## 固定年报和行业证据

`--refs` 接受下列结构。示例中版本、摘要与行业代码为占位符。三个路径分别以 Silver 根目录为基准，version 和 sha256 均必须是对应的 64 位小写十六进制值。引用实际已发布的数据，不把本地文件名或当前成分名单视为历史证据。

```json
{
  "fundamentals": {
    "path": "dataset=fundamental_pit/version=<FY_VERSION>/manifest.json",
    "sha256": "<FY_MANIFEST_SHA>"
  },
  "membership": {
    "path": "dataset=industry_membership/version=<MEMBERSHIP_VERSION>/manifest.json",
    "sha256": "<MEMBERSHIP_MANIFEST_SHA>"
  },
  "taxonomy_nodes": {
    "path": "dataset=industry_taxonomy/version=<TAXONOMY_VERSION>/manifest.json",
    "sha256": "<TAXONOMY_MANIFEST_SHA>"
  },
  "taxonomy": "CITIC",
  "taxonomy_version": "<EXACT_EDITION>",
  "level": 1,
  "financial_industry_codes": ["<FINANCIAL_CODE_1>", "<FINANCIAL_CODE_2>"]
}
```

选择分类标准、版本和层级后，应明确列全该层级的金融行业代码。使用精确匹配，不接受通配符、前缀替代或当时无效的代码。程序核实每个指定代码在分类表可见，无法判断人工清单是否漏列。行业节点与股票归属在交易日满足左闭右开有效期。

系统以交易日上海时间 15:00 为财报和行业证据截止时点。要求当时已公布、可用、观测并入库。按股票选择最新可见合并财年，再逐表读取该财年最高可见修订；未完整采集的修订不从旧版拿数。缺少某张报表时不退回上一个完整年度。年末距交易日超过 550 个自然日时标记 `STALE_FY`，该阈值是研究假设。原始文档地址和可能含私人信息的来源记录标识不会直接写入报告。

## 计算口径

`industry-value.fy.v1` 使用 CNY 总额，分母是同一月末收据中正的总市值，年报使用合并口径。归母权益和归母净利润没有额外剥离其他权益工具。多股类公司需另核实总市值和权益的可比性。

| 字段 | 公式或约束 |
| --- | --- |
| `bp` | 正的归母权益 `total_hldr_eqy_exc_min_int` / 总市值 |
| `ep` | 归母净利润 `n_income_attr_p` / 总市值，保留零和负数 |
| `cfo_p` | 经营现金净流量 `n_cashflow_act` / 总市值，保留零和负数 |
| `enterprise_value` | 总市值 + `interest_bearing_debt` + `preferred_equity` + `minority_interest` − `cash_equivalents`。四项资产负债表输入均需明确提供非负值 |
| `ebit_ev` | 年报 `ebit` / 正 EV，独立诊断。已配置的基础字典缺少完整桥接时留空，不将营业利润或总负债替代 EBIT 或有息债务 |

B/P 基准和三项等权共用三项均有值的样本。每个行业至少 10 只合格股票，含自身。各项从低到高取平均名次，除以行业样本数。三项先用整数形式的二倍名次加总，统一换成等权百分位，保持真正的并列。分别按 B/P 和组合得分降序排列，并列按证券代码升序，行业内各取向下取整的前 20%。不使用 V/P 门槛，不按缺失因子重新分配权重。没有行业证据时不退回全市场排名。

结果为研究比较。合成的跨层测试验证数据管道。它不能证明实际历史覆盖、成交或收益优势。上线需要独立的时点数据验收、交易约束与含成本样本外验证。
