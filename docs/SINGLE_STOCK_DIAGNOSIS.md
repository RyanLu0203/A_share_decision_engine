# A / SHARE 单股诊断 · V1.2

输入代码或简称，先看诊断日、财报期和数据状态，再分别看投资价值、入场时机和否决理由。算法只做收盘后的研究分类。所有模式均禁用历史信号回填、策略采纳和交易执行。

## 用一分钟试用

在仓库根目录运行以下命令，打开输出中 `html` 指向的文件。

```bash
uv run --locked --no-dev ashare-decision diagnose build --sample
```

- 样本包含 160 只虚构公司，无需数据库、行情账户或网络采集。示例走势和逐股数据是合成的。真实版不会用示例填补缺项。
- 按 ⌘ K 或 Ctrl K 搜索。选择股票后依次查看「诊断依据」「评分拆解」「资金与公告」。按「查来源」看采用值、冲突、失败、公开接口、时间和回执。按「报告」导出 JSON，打印功能只输出当前页。
- 「月末财报」「模拟建仓」「持仓体检」沿用 [V1 月报](DIAGNOSIS_DEMO.md) 的价格与日期。历史 C、R6、宏观和资金对照有独立账本，不能用来证明本页双评分的收益。新规则尚未做独立样本验证。

## 从公开数据构建

需要 Python 3.12 以上和 uv。按[真实观察版准备步骤](DIAGNOSIS_DEMO.md#构建真实观察版)生成同一月末的 `QUALITY_SHA` 和 `TAPE_SHA`。月报从[公开清单](DAILY_DATA_INTAKE.md#monthly-and-single-stock-research)、[年报估值](MONTHLY_VALUATION.md#public-annual)和[三年质量](FINANCIAL_QUALITY.md)生成，无需 CSMAR。首次构建或完整回放需要本机研究仓库及其上游证据。仅有股票代码的 CSV 无法替代它们。

```bash
uv sync --locked --extra postgres --extra lakehouse --extra api --extra quotes
uv run --no-sync ashare-decision diagnose market --allow-network
```

读取最后一行的 `panel` 作为 `PANEL_SHA`。默认以上海时间 15 点 30 分为日界。在此之前向前取一天，再用深交所与 BaoStock 一致的日历确认最近收盘日。也可传入 `--through YYYY-MM-DD` 指定已经结束的日期，或用 `--previous "$PANEL_SHA"` 复用此前核验过的同日历史日线。日期和收盘价都由接口返回，禁止用本机时间冒充行情时间。

```bash
uv run --no-sync ashare-decision diagnose collect 000651.SZ "$PANEL_SHA" --allow-network
```

将最终结果的 `detail.sha` 记作 `DETAIL_SHA`。这步可选。希望离线包带多只逐股核对记录时，对同一面板分别采集，构建时重复提供 `--detail`。每只股票限一份。若只准备联网查询，可以省略所有 `--detail`。

```bash
uv run --no-sync ashare-decision diagnose build \
  --quality "$QUALITY_SHA" --tape "$TAPE_SHA" --panel "$PANEL_SHA" \
  --detail "$DETAIL_SHA"
```

输出 `html`、`receipt` 和 `bundle`。保存 `bundle` 作为 `BUNDLE_SHA`。可选的 `--flow` 和 `--caps` 仅载入历史复盘，后者需要前者。省略 `--tape` 仍可按股票代码查询，不能交叉核实名称时会暂停判断。所有 SHA 均指向本机内容寻址的档案，真实数据不随代码分发。

### 两种打开方式

直接打开 HTML 可离线检索整个月末样本。没有预存逐股记录的股票保留基础分、风险和待补证据，缺数据不能进入模拟候选。搜索框仅覆盖这期沪深主板清单。

在工作目录启动本机联网版后，选择股票会触发查询。下列命令随机选择一个本地端口并打开浏览器。退出时在终端按 Ctrl C。

```bash
uv run --no-sync ashare-decision diagnose serve "$BUNDLE_SHA" --port 0 --allow-network --open-browser
```

- 去掉 `--allow-network` 时只提供离线内容。联网版只监听 `127.0.0.1`，独立于 [P11 只读接口](LOCAL_RESEARCH_INTERFACE.md)。只有本机同源页面带临时会话标识的请求才能查询样本内代码。输入搜索文本不会发送请求。外部行情接口会收到所需的代码、日期等查询参数，持仓和自选不参与采集。
- 同一服务内，最多同时核对两只股票。重复请求共享正在进行的采集。可用回执缓存 15 分钟，「重新核对」可获取新回执。页面关闭后已经启动的采集可继续到完成，服务退出后内存缓存消失。使用随机端口会改变浏览器来源，跨次启动需保留自选时可改用固定端口。
- 跨过下一自然日的收盘截止时间，旧页面只作回顾。重启联网版尝试刷新交易日历、日行情和利率。实际交易日变化后清空旧的逐股判断，须重新查询。更新失败会退回有日期的存档。刷新使用原月末清单，**不自动换月或获取新一期财报**。超过 31 日须重新准备月报。休市日可能要求重新核验日历。
- 通信失败、冲突和资料不足是三个不同状态。连接失败时页面标记已存档内容并停用当轮报告导出。数据源局部失败会生成可回放的部分结果。不同来源的争议字段会列明并暂停通过。

## 一次诊断怎样产生

| 环节 | 核对内容 | 实现位置 |
|---|---|---|
| 月末底稿 | 固定主板范围、同行、年报和质量门槛 | `reporting/diagnosis_snapshot.py` |
| 每日市场 | 两份交易日历、61 个交易日的收盘与涨跌、最新总市值和证券状态、中美国债 | `data/providers/diagnosis_panel.py`、`orchestration/diagnosis_market.py` |
| 单股查询 | 逐组首个有效结果预览、跨来源核对、公告与成交历史 | `orchestration/diagnosis_detail.py`、`data/research_review.py` |
| 特征 | 诊断日市值重排同行、财报成长、行业动量、市场宽度、技术趋势 | `features/diagnosis_signals.py` |
| 判断 | 双评分、信息覆盖、否决和等待项 | `features/entry_conditions.py` |
| 归档与入口 | HTML、JSON、命令行和本机查询 | `reporting/diagnosis_center.py`、`interfaces/diagnosis_commands.py`、`interfaces/diagnosis_service.py` |

市场采集总预算 210 秒，日历按月双源核对，其他任务至多三路并行。东方财富日行情为单一面板来源，BaoStock 补充简称与交易状态。查询一只股票时，按原 [逐股研究](DAILY_DATA_INTAKE.md#monthly-and-single-stock-research) 口径并发发起 11 项核对，另查 2 个指定日期的交易所融资余额，共用 15 秒采集时限。有效响应按行情、估值、利率、订单、融资和公告分组预览。正式结果按既定来源优先级和容差选值，成交历史使用 BaoStock 未复权口径。行情冲突字段隔离，明细和市场面板还会交叉核对收盘、市值、PE、PB 和中国十年期国债收益率。

## 怎样读两项分数

`stock-review.research.v1.2` 中的权重、分界线和等待条件均为研究假设。价值和时机分别计算，风险不作为可以被高分抵消的扣分项。

| 维度 | 计算口径 |
|---|---|
| 相对估值 | 价值分 35%。净资产、归母利润、经营现金流分别除以诊断日总市值，按同行分位等权。PE TTM 与 PB MRQ 单列 |
| 基本面 | 价值分 30% 取三年质量体系的分数，20% 取营收同比和净利润对称变化的同行分位均值。对称变化为两期差额的两倍除以两期绝对值之和，零分母留空 |
| 行业 | 价值分 15% 取两项成长中位数的跨行业分位均值。择时占 15 份，行业 20 日表现中位数的跨行业分位与行业站上 20 日线的比例各半 |
| 宏观与市场 | 择时 25 份。20 日与 60 日宽度分别占市场分的 40% 与 30%。正 PE 中位数倒数减中债十年期达到 2 个百分点、该利率不高于五个交易日前各得 15 分。美债用前一 A 股交易日对应的当地值，仅作背景 |
| 技术趋势 | 择时 30 份。收盘和 MA5 各自不低于 MA20、MA20 高于五日前、收盘不低于 MA60、近五日涨幅为正，每项 20 分。用 60 个日涨跌幅连乘，基期为 100。RSI 取最近 14 个变动的上涨量占绝对变动量之比，走势不作为复权成交价格 |
| 资金行为 | 择时 20 份。五日上涨日成交额占比占 8 份，平盘计半。前一交易日相对四个交易日前的融资余额变化占 6 份，五日大单类净额除以同期成交额占 6 份。后两项分别将正负 5%、正负 10% 线性映射至 100 和 0 分并截断 |
| 事件与情绪 | 市场涨跌扩散和资金行为提供交易情绪背景。巨潮七日公告索引只做标题风险词筛查，触发即暂停核对原文。索引为空与请求失败分开显示。未做新闻语义打分，未调用 DeepSeek |

同行可比样本至少 10 家，行业分位需至少 3 个行业，宽度要求连续走势覆盖至少 80% 且至少 10 家。择时共 90 份，按比例折算为百分制。缺失项计算理论上下限，已知权重不足 84 份时暂停判断。例如缺少 6 份订单数据，其他项共贡献 54 份，则区间为 60.0 到 66.7。按下界 60.0 判断，区间不代表概率。

### 风险优先级

1. 风险标记、异常交易、经营现金流非正、应计比率或资产负债率超过同行 P80、20 日成交额中位数低于 3,000 万元会触发否决。
2. 不适用普通企业口径的行业另评。关键证据缺失、少于两家来源支持收盘、公告未核或风险词命中、跨源冲突、月报过期时暂停。单项缺失仍可展示已知部分。
3. 月末和诊断日的 C 组条件均须满足。价值达到 70 分、择时下界达到 65 分、市场达到 40 分、趋势至少三项且收盘和 MA5 均不低于 MA20，才继续检查过热与异常波动。
4. 收盘高于 MA20 超过 10%、RSI 达 80、单日绝对涨跌达 9.8% 均需等待。全部条件通过仅进入模拟候选。系统不生成目标仓位、订单或预期收益。

## 离线复核

```bash
uv run --no-sync ashare-decision diagnose replay "$BUNDLE_SHA"
uv run --no-sync ashare-decision diagnose replay "$REVIEW_SHA" --single
```

整包重算从同版本月报、日面板和逐股证据开始，校验输入、归档、HTML 与权限字段。第二条使用联网查询导出 JSON 的 `receipt`，同时核验其整包和明细。离线预置股票归入整包，没有额外的单次查询回执。回放不会重新采集或发布结果。需保留同版本代码和本机 `data/reports` 中的上游档案。

- `diagnosis-observations` 与 `diagnosis-panels` 保存市场观察和清单。
- `public-research` 与 `diagnosis-detail` 保存逐股回执和绑定的 20 日成交、5 日订单及滞后融资证据。
- `diagnosis-center` 与 `diagnosis-reviews` 保存页面、输入投影、构建回执和单次诊断。

记录分开保留行情日期、财报期间、各来源采集时间与核对时间。当下取得的历史观察无法证明当时已知，不得回填历史选股。浏览器验收可用安装了 Playwright 和 Chromium 的环境运行 `node tests/frontend/diagnosis_center.browser.cjs path/to/file.html`，也可用 `CHROME_BIN` 指定本机浏览器。
