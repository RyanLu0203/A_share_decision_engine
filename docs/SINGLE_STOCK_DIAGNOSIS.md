# A / SHARE 单股诊断 · V1.5

[架构图、算法、历史实验和分阶段验收](DIAGNOSIS_ROADMAP.md)

输入代码或简称，先看诊断日、财报期和数据状态，再分别看投资价值、入场时机和否决理由。算法只做收盘后的研究分类。所有模式均禁用历史信号回填、策略采纳和交易执行。

无密钥示例中搜索 `DEMO001`，可以看到虚构公司财报、三条示例标题归并的两个事件、五问报告和风险复核。所有演示数据只在样本视图中生成，不能作为事件对照样本。

## 用一分钟试用

在仓库根目录运行以下命令，打开输出中 `html` 指向的文件。

```bash
uv run --locked --no-dev ashare-decision diagnose build --sample
```

- 样本包含 160 只虚构公司，无需数据库、行情账户或网络采集。示例走势和逐股数据是合成的。真实版不会用示例填补缺项。
- 按 ⌘ K 或 Ctrl K 搜索。选择股票后可切换「诊断依据」「研究判断」「季度财报」「评分拆解」「资金与公告」「新闻情绪」。按「查来源」看采用值、冲突、失败、公开接口、时间和回执。按「报告」导出 JSON，打印功能只输出当前页。
- 「月末财报」「模拟建仓」「持仓体检」沿用 [V1 月报](DIAGNOSIS_DEMO.md) 的价格与日期。历史 C、R6、宏观和资金对照有独立账本，不能用来证明本页双评分的收益。新规则尚未做独立样本验证。

## 从公开数据构建

需要 Python 3.12 以上和 uv。按[真实观察版准备步骤](DIAGNOSIS_DEMO.md#构建真实观察版)生成同一月末的 `QUALITY_SHA` 和 `TAPE_SHA`。月报从[公开清单](DAILY_DATA_INTAKE.md#monthly-and-single-stock-research)、[年报估值](MONTHLY_VALUATION.md#public-annual)和[三年质量](FINANCIAL_QUALITY.md)生成，无需 CSMAR。首次构建或完整回放需要本机研究仓库及其上游证据。仅有股票代码的 CSV 无法替代它们。

```bash
uv sync --locked --extra postgres --extra lakehouse --extra api --extra quotes --extra events
uv run --no-sync ashare-decision diagnose market --allow-network
```

读取最后一行的 `panel` 作为 `PANEL_SHA`。默认以上海时间 15 点 30 分为日界。在此之前向前取一天，再用深交所与 BaoStock 一致的日历确认最近收盘日。也可传入 `--through YYYY-MM-DD` 指定已经结束的日期，或用 `--previous "$PANEL_SHA"` 复用此前核验过的同日历史日线。日期和收盘价都由接口返回，禁止用本机时间冒充行情时间。

```bash
uv run --no-sync ashare-decision diagnose collect 002236.SZ "$PANEL_SHA" --allow-network
uv run --no-sync ashare-decision diagnose filings "$PANEL_SHA" --allow-network
uv run --no-sync ashare-decision diagnose financing "$PANEL_SHA" --allow-network
```

将三步最终结果中的 `detail.sha`、`quarterly`、`funding` 分别记作 `DETAIL_SHA`、`QUARTERLY_SHA`、`FUNDING_SHA`。基础包可省略这些输入，独立五问建议附上季度财报。希望离线包带多只逐股核对记录时，对同一面板分别采集，构建时重复提供 `--detail`。每只股票限一份。若只准备联网查询，可以省略所有 `--detail`。

```bash
uv run --no-sync ashare-decision diagnose build \
  --quality "$QUALITY_SHA" --tape "$TAPE_SHA" --panel "$PANEL_SHA" \
  --detail "$DETAIL_SHA" --quarterly "$QUARTERLY_SHA" --funding "$FUNDING_SHA"
```

输出 `html`、`receipt` 和 `bundle`。保存 `bundle` 作为 `BUNDLE_SHA`。可选的 `--flow` 和 `--caps` 仅载入历史复盘，后者需要前者。省略 `--tape` 仍可按股票代码查询，不能交叉核实名称时会暂停判断。所有 SHA 均指向本机内容寻址的档案，真实数据不随代码分发。

### 两种打开方式

直接打开 HTML 可离线检索整个月末样本。没有预存逐股记录的股票保留基础分、风险和待补证据，缺数据不能进入模拟候选。搜索框仅覆盖这期沪深主板清单。

在工作目录启动本机联网版后，选择股票会触发查询。下列命令随机选择一个本地端口并打开浏览器。退出时在终端按 Ctrl C。

```bash
uv run --no-sync ashare-decision diagnose serve "$BUNDLE_SHA" --port 0 --allow-network --open-browser
```

- 去掉 `--allow-network` 时只提供离线内容。联网版只监听 `127.0.0.1`，独立于 [P11 只读接口](LOCAL_RESEARCH_INTERFACE.md)。只有本机同源页面带临时会话标识的请求才能查询样本内代码。输入搜索文本不会发送请求。外部行情接口会收到所需的代码、日期等查询参数，持仓和自选不参与采集。
- 同一服务内，最多同时核对两只股票。重复请求共享正在进行的采集。可用回执缓存 15 分钟。打开逐日版刚核对过的股票时，行情和图表新闻分别按原采集时间复用剩余缓存，重启不会重置这段时长。冲突、不可用或错期的回执不复用。「重新核对」可获取新回执。页面关闭后已经启动的采集可继续到完成，服务退出后内存缓存消失。使用随机端口会改变浏览器来源，跨次启动需保留自选时可改用固定端口。
- 单独使用 `serve --allow-network` 只更新旧月末范围的收盘面板。如需自动换月、更新季度财报、融资明细和记录运行结果，请启用下方的 `--daily` 模式。
- 通信失败、冲突和资料不足是三个不同状态。连接失败时页面标记已存档内容并停用当轮报告导出。数据源局部失败会生成可回放的部分结果。不同来源的争议字段会列明并暂停通过。采集日志的 `PREVIEW` 只包含成功的临时观察，失败记录标为 `FAILED`。若市场评分暂停，首页与单股页分别列出中债缺失日期、正市盈率样本不足或行情覆盖问题。

### 自动换月、更新和回退

```bash
uv run --no-sync ashare-decision diagnose update "$BUNDLE_SHA"
uv run --no-sync ashare-decision diagnose update "$BUNDLE_SHA" --allow-network --review-count 5 --watch 002236.SZ
uv run --no-sync ashare-decision diagnose history "$BUNDLE_SHA"
uv run --no-sync ashare-decision diagnose serve "$BUNDLE_SHA" --daily --allow-network --review-count 5 --watch 002236.SZ --port 0 --open-browser
```

第一行只列计划。保留同一个初始 `BUNDLE_SHA` 查阅这一组的成功与失败记录。已完成日没有证据变化时复用原档。`--watch` 可省略，表示额外核对一只股票。`--review-count` 为 0 到 25，控制新一轮优先核对的数量。`--through YYYY-MM-DD` 只接受已完成的日期，历史重建不回填最新标题。`--force` 重新核对财务和融资，市场证据失败时也重新请求。所有这些操作都不调用模型。

- `--daily` 在启动和跨过时间边界后再次打开或刷新本机页面时执行。没有常驻轮询或计划任务。关闭服务就停止联网。若更新失败，保留带日期和错误阶段的原包，打开本机首页可再试。
- 上海时间 15:30 起可以检查新收盘。数据时点由日历与提供方共同确定。换月在自然月完整结束后核对月末交易日，重新采集主板清单、年度估值、三年质量和行情底稿。1 至 4 月按前年年报，5 至 12 月按上年年报。单份底稿用同一年度。超过 31 天不开放研究入围。
- [中债收益率曲线](https://yield.chinabond.com.cn/cbweb-pbc-web/pbc/more?locale=cn_ZH)的日终发布时间为北京时间 17:30。15:30 的初次核对可能缺少当日利率、交易状态、独立收盘价或成交额。缺少必要数据就暂停相关评分或入围。
- `--daily` 的 `late-close-review.v2` 仅在开启服务或重新访问本机页面时检查这些缺口。检查时点为收盘日 17:30、19:30、22:00 和次日 08:00，后面三个为本项目的重试安排。错过多个时点只尝试一次，不在后台轮询。当天没有这些缺口时不重复采集。已固定模型、情绪或原件回执的档案和超出本次逐股数量的档案不自动补查。
- 补查保留当日股票范围，不顺延队列。只在市场来源缺失时重取面板。复用同日季度财报及融资回执，不请求模型。若同一组交易日的收盘价已经双源核对，七日公告索引、二十日成交额、量价参与、滞后融资变化和五日大单数据齐备且无冲突或隔离字段，就保留整份逐股回执和原始观测时间。其他股票重新查行情。按本轮市场面板重查图表和标题并重算全部得分。回执复用不延长联网查询的 15 分钟缓存。
- 只有缺失项严格减少、行情覆盖没有下降、已核实的量价参与、融资变化和大单指标没有缺失、当前周期图表与标题列表未整体丢失且新包能完整回放时才换档。日志的 `retainedReviews` 与 `attemptedReviews` 分列沿用和新查的逐股回执，`lostActivity` 记录本轮丢失的交易指标。无改进时记为 `UNCHANGED`，保存本次尝试的回执和原档编号。跨日或更换底稿仍走完整更新流程。
- 同时采集季度报表和融资补充。报表仅用公告和供应商更新日期早于行情日的合格记录。当前报告季重查，旧比较期最多复用 7 天。季度滚动采用上年全年加本期累计、减上年同期。年报直接使用全年。余额类字段取期末，负或零分母不报倍数。缺报与冲突保持可见。
- 融资净买入取上一交易日为止五天的买入减偿还，留存供应商日表和交易所可比点，不补到大单净额。两个市场的公开精度不同。交易所可比点冲突时隔离。利率接口失败时仅可复用来源与定盘日完全相同、数值无矛盾的已核实记录，同时保留失败时间。
- 诊断日变化会清空旧的逐股行情、标题、文档与模型判断，旧包和历史记录仍可离线回放。只有跨月、行情覆盖及新档完整复核通过后才切换。月度状态和研究仓库需要本机 PostgreSQL，不需要 CSMAR 授权。

## 本月精选和当日观察

- 「本月精选」只看月末 C 组，选择通过经营现金流、应计、杠杆与交易资料检查的公司。按（估值分 × 35 + 财务质量分 × 30）÷ 65 排序，同分按代码。旁边另列当日状态。需要将月末参考分与包含成长和行业景气的完整价值分分开看。
- 「当日观察」只使用同日逐股记录，在符合月榜资格的公司中分别展示模拟候选与等待时机。先按择时下界、再按价值分降序，最后按代码。没有合格记录时名单留空。注意分母是实际核过的范围。日榜不代表全市场推荐或预期涨幅。
- 联网版可点「核对下 5 只」逐个核对公开数据。优先核对月榜前十，再看同时进入两期前档、价值已达标、尚缺逐股证据的公司。先按未满足条件数量，再按择时下界与价值分安排。该顺序仅用于分配核对工作，不修改入选逻辑。

以下命令预览待查清单。第二行经明确允许后再采集，成功后输出新的本地包。只有需要离线查看整个月榜的价格和标题时才增加 `--monthly-charts`。流程只用公开数据，不调用付费模型。

```bash
uv run --no-sync ashare-decision diagnose shortlist "$BUNDLE_SHA" --count 5
uv run --no-sync ashare-decision diagnose shortlist "$BUNDLE_SHA" --count 5 --allow-network
```

## 价格图和新闻情绪

1. 在「诊断依据」切换日 K、月 K、年 K、均线或对比，点不同区间控制显示根数。滑动指针或在图中按方向键查看单根开高低收。红色表示收高于开，绿色表示收低于开。较前收变化另列。
2. 未复权价格图由实际开高低收绘制，不能从涨跌幅还原。腾讯日线与新浪日线交叉核实，腾讯月线与年度线在可比时复核较细周期汇总。部分报价来自单一来源，见「查来源」。最后一根月 K 或年 K 可能仍在形成。MA5 和 MA20 按所选周期计算。均线和对比标签使用基期 100 的收益链，口径不同。
3. 支撑和压力采用前一期高、低、收的[经典枢轴点](https://www.fidelity.com/learning-center/trading-investing/technical-analysis/technical-indicator-guide/pivot-points-resistance-support)。第一档已越过时检查第二档，缺数据不标。除权可能让未复权技术位失真。图形不参与研究评分。
4. 「新闻情绪」按公司代码或简称核对新浪财经、东方财富标题，合并巨潮公告索引。范围为截至收盘的七个自然日，排除当日只有日期的公告，保留最多 8 条及原始出处。结果只覆盖接口返回且匹配的标题。此版不读取新闻正文。
5. 网页查询、`update` 和 `shortlist` 在同一只股票同时缺少两组记录时，并发核对行情与图表新闻。批量模式逐只处理，行情组最多 15 秒，图表新闻组最多 12 秒。两组预览按到达时间输出，只有核对结束的回执能进入新档。任一组意外中断时不合并半份结果。付费请求只在用户预览并确认后发出。键入搜索、换页、刷新、批量核对和回放不会自动调用模型。

单独固定一只股票的公开图表和标题，可用以下命令。取最后一行的 `receipt` 作为 `CONTEXT_SHA`。在原有 `diagnose build` 参数中增加 `--context "$CONTEXT_SHA"` 可打包离线页面。必须使用同一个市场面板。

```bash
uv run --no-sync ashare-decision diagnose context 002236.SZ "$BUNDLE_SHA" --allow-network
uv run --no-sync ashare-decision diagnose sentiment 002236.SZ "$BUNDLE_SHA" "$CONTEXT_SHA"
```

第二行展示旧版标题分析预览，不调用外部模型。新版事件研究使用下方的 `agent` 命令。

## 保存判断和核对公告

进入本机联网版的「研究判断」，先看五问及反面证据。原始量化指标与独立风险结论分别保存。正常完成在线逐股复核后会在本机留下一份判断，也可手动保存。打开「历史判断」查看同一证券最近 30 条，完整记录可用命令行查询。

**核对公告原件。** 最新一期财报或新闻中存在可定位的公告时，点击「核对公告原件」。只查询巨潮资讯索引及指定域名的公开 PDF。不向模型发送原文。最多一份定期报告、三份公告，两个下载工作线程，单份上限 16 MiB。按日期、标题、证券代码和页码定位。当前只检查可识别的年内累计或全年营收、归母净利润、经营现金流、部分季报的扣非增速、合并范围提示及特定担保措辞。解析缺失与数值不一致会分开显示。正文是图片、格式不支持、超出长度或身份不匹配时请直接看原件。

`issuer-checks.v2` 起要求报告披露日的候选索引唯一，PDF 首页证券代码和报告期相符。索引含公司全称时，封面需有对应的独立全称行。索引含简称时，封面的证券简称还要与研究对象一致。处理公告时，简称以外的标题也须与正文对应。没有证券代码的法律意见书仍标为未核实。

金额核对支持行内标注元的格式，以及明确标注元、千元或万元的部分四列和八列表格。后者须同时匹配列名、列数、金额及百分比格式，按原单位换算为元后用 `Decimal` 逐项比较。调整前后的上年同期列不参与本年累计额核对。核对结果保留原件页码和金额，不填补缺失的财务字段。已存 `issuer-checks.v1` 的档案按原规则回放。

**全年金额。** 最新报告期为 12 月 31 日时，单独按证券、披露日和巨潮年报分类查找唯一的年报摘要。回执标明 `cninfo-annual-summary.v1`、分类及 PDF 摘要值。核对本年列之前先识别三年表头、单位和上年调整列。缺失或冲突时保留待核状态。页面只核对最新一期，未逐份审阅形成滚动十二个月金额的过往报表。单份原件仍限 100 页、16 MiB。旧回执按原路径回放，新闻和风险筛查继续使用七日全类别索引。

**补查未入选标题的公告。** 从 `issuer-checks.v3` 起，系统优先核对标题中已选的公告。若三份限额仍有空位，会在本次逐股回执的七日巨潮索引内补查。先查风险提示、立案、行政处罚、终止重大合同，再查业绩预告、业绩快报和日常关联交易预计。同档按日期和公告编号倒序。当天只有日期的公告暂缓。每份补查结果绑定原逐股回执、标题指纹和原文页码，沿用本地核对权限，不扩充模型输入。

部分关联交易预计表支持逐行比对。要求表头明确列出关联销售和服务、不含税、万元、预计年度、前一年已发生月份及未经审计说明，且各交易方的两列合计都与小计精确相符。页面分开列出已发生额和预计额，不计算跨期间增速。集团数据不能证明某家子公司新增了订单，更不能用于估算利润。格式不适用时只显示可核对的原文信息。

**对比两次解释。** 当标题分类和事件研究对应同一份标题指纹时，「研究判断」并排显示两个事件分布。只有成员完全相同的事件组才显示方向变化。「新闻情绪」优先使用匹配的事件研究标签，否则回退到当期标题分类或原始标题。两次输出不构成两个独立样本。

**用 DeepSeek 研究事件。** 只有实际点击并确认后才会发出请求。预览列出最多 8 条标题的名称、代码、编号、时间、类别、媒体、来源，以及最多 5 项可用非零变化指标。不会上传 PDF、链接、本地文件、私有请求地址、持仓和自选。投研、量化、风险、决策四个逻辑模块共用一次 JSON 请求。模型只做事件归并、证据选择和解释，不能给分或改仓。`deepseek-flash` 输出上限 3,600 tokens，接受[按账户计费](https://api-docs.deepseek.com/zh-cn/quick_start/pricing/)后再使用。浏览器预览与服务端拟发送内容的摘要必须相同。

- 预览、保存、切换股票、搜索、刷新和回放均不会自动付费。相同内容在成功后复用。成功取得本机凭据后、网络发送前原子登记。读取凭据失败不会发出模型请求。网络传输中断、返回不合规或强制关闭时，不自动重发。模型输出缺少合法引文，或擅自增加字段、权重、交易建议时整批作废。
- 旧版有效标题分类可以生成标为「本地复核」的事件清单。它与新版模型回执分开，不能参加新版对照。语气积极不等于新订单，担保上限不等于损失。没有事前预期、金额和履约证据就明确保留未知。
- 核对事件会显示实际用到的引文。单一平台的转载不能算独立的第二份确认。财务与市场指标只描述背景，不能把它们归因于一条新闻。风险否决优先，其次是数据不足和等待条件。

下例中选择的股票必须存在于该份快照且已附有效 `context`。可以先按上文运行 `diagnose context`，再把回执附到构建命令。命令行以 `symbol bundle` 顺序传入。`documents` 默认只显示本机拟核对清单。`agent` 默认仅展示拟发送的范围并保存一份本地判断，可能复用已有的匹配模型回执。

```bash
uv run --no-sync ashare-decision diagnose documents 002236.SZ "$BUNDLE_SHA"
uv run --no-sync ashare-decision diagnose documents 002236.SZ "$BUNDLE_SHA" --allow-network
uv run --no-sync ashare-decision diagnose agent 002236.SZ "$BUNDLE_SHA"
uv run --no-sync ashare-decision diagnose agent-history --symbol 002236.SZ
uv run --no-sync ashare-decision diagnose agent-history --receipt "$OPINION_SHA"
```

将 `documents` 最终输出中的 `documents` 作为 `--document` 参数追加到原构建命令。若选择命令行付费研究，先预览，再在同一 `agent` 命令中同时添加 `--allow-paid-call --allow-source-transmission`。任选其一会被拒绝。成功的 `evidence.sha` 可用于 `diagnose build --agent`，`history.sha` 是独立判断的回执。诊断必须固定相同的标题、财报变化和市场输入。旧版 `sentiment` 只负责标题分类，单独授权且输出上限 1,600 tokens，不需要为新版研究再运行它。

### 新闻效果怎样对照

```bash
uv run --no-sync ashare-decision diagnose agent-audit --panel "$LATER_PANEL_SHA" --as-of "$AS_OF_ISO"
uv run --no-sync ashare-decision diagnose agent-audit --receipt "$COMPARISON_SHA"
```

`LATER_PANEL_SHA` 指向晚于判断的行情面板。`AS_OF_ISO` 是带时区的实际复核时间，不能早于行情回执取得时刻或晚于当前时间。程序只看届时已保存的记录，返回 `sha` 可用于离线重放。每个有效模型回执须通过原包和引文回放。只比较同一行情日、同一上海保存日、行业与原始及复核状态相同的公司。两者价值和择时下界各差不超过 5 分。按距离最近且不重复使用的规则配对，配对过程不看未来涨跌。

从实际保存后下一个完整交易日收盘起观察 3、5、10、20 个交易日，计算方向较高一侧与两股等权的收益差，先按日再跨日平均。窗口外、未成熟和行情不完整的样本单列。面板仅覆盖最近 61 个交易日，需要选取覆盖所需日期的归档面板。没有可比结果时差值为 `null`。目前只看供应商日涨跌幅，样本选择、重叠区间、停牌、成本和成交条件仍需独立验证。任何结果都不能触发自动赋权。

### 本机凭据

密钥按环境变量、仓库根目录的私有 `.env.local`（权限 0600）、macOS 登录钥匙串的顺序查找。钥匙串服务名为 `cn.local.ashare-diagnosis.deepseek`，账户名为 `DEEPSEEK_API_KEY`。允许系统访问后才会读取。前端无密钥输入框，密钥不写入 HTML、JSON、Git 或命令行参数。原 P10 文档提取仍使用独立的明确授权入口。

macOS 用户可双击 [设置密钥窗口](../scripts/macos/setup_diagnosis_key.command)。它使用 Xcode 命令行工具编译[本机窗口](../scripts/macos/diagnosis_key.m)，只在本机钥匙串中新增或经确认替换这项密码。可以加 `--status` 仅检查是否配置。保存不验证余额。随后在联网版选择一只股票，打开「研究判断」，点击「用 DeepSeek 研究事件」，检查发送清单并确认一次。系统询问时点「允许」授权本次读取。拒绝或超时不会发送模型请求，密钥仍保留在钥匙串中。

## 一次诊断怎样产生

| 环节 | 核对内容 | 实现位置 |
|---|---|---|
| 月末底稿 | 固定主板范围、同行、年报和质量门槛 | `reporting/diagnosis_snapshot.py` |
| 每日市场 | 两份交易日历、61 个交易日的收盘与涨跌、最新总市值和证券状态、中美国债 | `data/providers/diagnosis_panel.py`、`orchestration/diagnosis_market.py` |
| 单股查询 | 逐组首个有效结果预览、跨来源核对、公告与成交历史 | `orchestration/diagnosis_detail.py`、`orchestration/diagnosis_enrichment.py`、`data/research_review.py` |
| 特征 | 诊断日市值重排同行、财报成长、行业动量、市场宽度、技术趋势 | `features/diagnosis_signals.py` |
| 判断 | 双评分、信息覆盖、否决和等待项 | `features/entry_conditions.py` |
| 观察名单和图表 | 冻结月榜、日榜及前期枢轴 | `features/diagnosis_focus.py`、`features/diagnosis_candles.py` |
| 新闻与证据 | 标题时钟、去重、结构和引文校验 | `features/diagnosis_headlines.py`、`features/headline_sentiment.py`、`orchestration/diagnosis_sentiment.py` |
| 滚动资料 | 换月、季度报表、前五交易日的融资核对 | `orchestration/diagnosis_daily.py`、`features/quarterly.py`、`orchestration/diagnosis_funding.py` |
| 事件与影响 | 受限字段、依据、反面假设与文档观察 | `features/event_research.py`、`features/document_checks.py`、`orchestration/diagnosis_agent.py` |
| 独立复核 | 五问、确定性风险、判断历史与前瞻配对 | `features/agent_diagnosis.py`、`reporting/diagnosis_opinions.py`、`features/event_comparison.py` |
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
| 事件与情绪 | 市场涨跌扩散和资金行为提供交易情绪背景。量化门槛依据巨潮七日公告索引筛查风险词，命中后暂停通过、提示核对原文。独立研究可补查同期公告，结果不自动解除风险限制。索引为空与请求失败分开显示。可选 DeepSeek 事件分析与标题分类独立展示，二者的评分权重均为零 |

同行可比样本至少 10 家，行业分位需至少 3 个行业，宽度要求连续走势覆盖至少 80% 且至少 10 家。择时共 90 份，按比例折算为百分制。缺失项计算理论上下限，已知权重不足 84 份时暂停判断。例如缺少 6 份订单数据，其他项共贡献 54 份，则区间为 60.0 到 66.7。按下界 60.0 判断，区间不代表概率。

### 风险优先级

1. 风险标记、异常交易、经营现金流非正、应计比率或资产负债率超过同行 P80、20 日成交额中位数低于 3,000 万元会触发否决。
2. 不适用普通企业口径的行业另评。关键证据缺失、少于两家来源支持收盘、公告未核或风险词命中、跨源冲突、月报过期时暂停。单项缺失仍可展示已知部分。
3. 月末和诊断日的 C 组条件均须满足。价值达到 70 分、择时下界达到 65 分、市场达到 40 分、趋势至少三项且收盘和 MA5 均不低于 MA20，才继续检查过热与异常波动。
4. 收盘高于 MA20 超过 10%、RSI 达 80、单日绝对涨跌达 9.8% 均需等待。全部条件通过仅进入模拟候选。系统不生成目标仓位、订单或预期收益。
5. 「研究判断」在上面四步之后独立复核。最新归母权益非正会否决，季报不完整、公告累计金额不符或融资对账冲突会暂停，近十二个月经营现金流为负或归母利润非正会将模拟候选降为等待。新闻模型无法解除这些限制。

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
