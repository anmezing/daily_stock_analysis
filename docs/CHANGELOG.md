# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.0.0/),
and this project adheres to [Semantic Versioning](https://semver.org/).

> For user-friendly release highlights, see the [GitHub Releases](https://github.com/ZhuLinsen/daily_stock_analysis/releases) page.

## [Unreleased]

<!-- 新条目格式：- [类型] 描述（类型取值：新功能/改进/修复/文档/测试/chore）-->
<!-- 每条独立一行追加到本段末尾，无需分类标题，合并时冲突最小 -->
- [修复] Pipeline Agent 5 个 K 线工具（get_daily_history / analyze_trend / calculate_ma / get_volume_analysis / analyze_pattern）改为 DB-first 加载，消除同一只股票 9x5=45 次重复 HTTP 请求 (Fixes upstream #1066)
- [修复] Pipeline Agent 执行前按需预热 240 天 K 线历史到 DB，正常情况下 K 线工具调用无需重复网络请求
- [修复] 冻结 target_date 通过 ContextVar 透传到 Pipeline Agent K 线工具线程，消除跨收盘边界时间漂移
- [新功能] 新增 `LLM_EXTRA_HEADERS` 全局配置，用于用户显式为 OpenAI 兼容中转站注入请求头；未配置时不改变官方 API 请求，渠道级 `LLM_{NAME}_EXTRA_HEADERS` 可覆盖同名字段。
- [修复] GitHub Actions 每日分析改为按计划 cron 与美东夏令/冬令状态识别 09:30-10:00 开盘后触发：夏令时对应北京时间 21:30-22:00，冬令时对应 22:30-23:00，避免 runner 排队延迟到窗口外时误跳过原本 09:30 的执行。
- [新功能] 支持通过 `DATABASE_URL` 环境变量直连外部云端数据库（如 Supabase PostgreSQL），解决本地与 GitHub Actions 之间的数据同步与持久化问题；未配置时自动回退至本地 SQLite。
- [改进] Twelve Data 实时行情接入从 `price` 升级为 `quote`，美股/港股在免开户链路下可直接返回价格、涨跌幅、成交量、开高低昨收，并基于 Twelve Data 官方 `time_series` / `statistics` 接口补算量比与换手率（计划不支持时优雅降级为 `None`）。
- [修复] 持仓管理页的持仓明细改为区分“本币现价/市值/未实现盈亏”和“基准币折算金额”，修复跨币种账户将本币现价与基准币市值混在同一口径下展示导致的误判；当缺少日线收盘价时，组合快照会优先尝试实时行情补价，并在仍无行情时明确标记“缺行情”，不再把成本价伪装成现价。
- [修复] 美股/港股实时行情链路改为支持与 A 股一致的补字段合并逻辑；当 Twelve Data 等首个成功源只返回基础价格字段时，后续 API 源仍可补充 `volume_ratio`、`turnover_rate`、估值与振幅等缺失指标，避免首个成功即提前返回导致量比等增强字段丢失。
- [修复] `DATABASE_URL` 现在会被配置层正确读取并优先用于 SQLAlchemy 连接；修复 GitHub Actions 配置了 Supabase / PostgreSQL 后仍静默回退到本地 SQLite、导致云端库没有分析历史和回测数据的问题。
- [修复] LLM 分析成功日志改为记录实际生效模型；当主模型失败并切换到 fallback 模型时，日志与用量统计不再误报为主模型成功。
- [修复] 大盘复盘链路改为使用独立的 Markdown 系统提示，不再继承个股“决策仪表盘 JSON”系统提示，避免市场复盘输出与格式要求冲突。
- [修复] 个股分析 Prompt 中今日行情、MA5/MA10/MA20 与历史 K 线价格统一保留 2 位小数，减少原始浮点噪声对报告与模型输出的干扰。
- [修复] 情报搜索全维度失败（如“余额不足”、“HTTP 403”）时不再将错误信息传给 LLM 分析 Prompt，避免浪费 token 并误导模型；所有维度均失败时改为走“无新闻”分支，仅基于技术面分析。
- [修复] 情报报告在搜索失败时保留精简错误原因；xAI X Search 等直连维度失败不再一律伪装成“未找到相关信息”。
- [修复] `industry` 维度默认排除 Wikipedia/Wikidata 等背景站点，并在 Prompt 中显式区分“近期事件”和“背景资料”，避免把旧财年百科内容误写成近7日新闻或当前业绩展望。
- [修复] YFinance 股票名称解析优先使用完整 `longName`，避免美股/港股长公司名被截断后继续污染后续搜索与报告。
- [修复] `strategy` 模式在所有策略子 Agent 失败时改为显式报错，不再静默跳过策略评估后继续输出看似正常的最终结论。
- [修复] `AGENT_MAX_STEPS` 在 orchestrator 多 Agent 模式下改为作为各子 Agent 的步数上限而非硬覆盖；TechnicalAgent 等高默认值 Agent 会被封顶，低默认值 Agent 保持原值，减少不必要的 LLM 调用膨胀与配额消耗。
- [修复] **MiniMax-M2.7 模型连接测试支持** — 修复 LLM 通道连接测试在 MiniMax-M2.7 模型下返回 "Empty response" 的问题；增加了 `max_tokens` 上限（8→256）以容纳 MiniMax 思考过程，并添加 `content_blocks` 格式解析逻辑统一处理 MiniMax 响应格式差异。
- [修复] GitHub Actions `daily_analysis.yml` 补齐 `LITELLM_FALLBACK_MODELS` 注入，仓库 Secrets / Variables 中配置的统一 fallback 模型链在云端运行时可被实际读取与生效。
- [修复] 移除 `HistoryItem` 与 `ReportSummary` 响应 Schema 中 `sentiment_score` 的 `ge=0/le=100` 约束（fixes #942）——历史库中存储的超范围负值或大于 100 的情绪评分不再触发 Pydantic ValidationError，历史列表与详情接口恢复正常返回。
- [修复] webui_frontend.py 在 static/index.html 存在但 static/assets/ 缺失时发出明确警告，避免用户因 CSS/JS 资源缺失导致页面元素异常变大却无从排查
- [文档] DEPLOY.md 和 deploy-webui-cloud.md 新增"UI 元素异常变大/布局错乱"排查步骤（重建 Docker 镜像或手动执行 npm run build）
- [修复] 报告完整性校验新增 `ideal_buy` / `secondary_buy` 非空与差异性检查，避免理想买入点与二次买入点重复时仍被判定为有效输出。
- [修复] 飞书发送链路新增 HTTP 429 与限流错误码的专项退避重试，补齐限流场景下的基础恢复能力。
- [修复] 学习校准与策略回测语义补齐策略字段序列化、策略级汇总、SQLite 轻量迁移、历史元数据过滤和 ML/策略冲突处理，避免策略画像遮蔽学习模型判断。

- [修复] 启动早期失败（如配置加载异常）时 `python main.py` 现在通过 stderr 暴露真实根因，bootstrap 阶段不再向硬编码 `logs/` 目录写入文件日志，文件日志推迟到 `config.log_dir` 可用后创建，避免健康启动在非预期路径残留日志文件
- [修复] 🐳 **Docker WebUI 运行时优先复用预构建静态资源** — `prepare_webui_frontend_assets()` 现在会先检查镜像内已有的 `static/index.html` 是否可直接复用；当容器运行时不包含 `apps/dsa-web` 源码目录且未安装 `npm` 时，也不会误报“未找到前端项目，无法自动构建”，从而恢复 Docker 部署后的 WebUI 打开能力。
- [修复] 市场复盘生成链路将 LLM `max_tokens` 从 `2048` 提升到 `8192`，降低长复盘输出因 `MAX_TOKENS` 提前截断导致内容未完成的概率。
- [改进] 🏷️ **Web 设置页新增版本信息卡片** — `apps/dsa-web` 现在会在构建时注入前端包版本与构建时间，系统设置页新增只读“版本信息”区块，展示 `WebUI 版本 / 构建标识 / 构建时间`；当 `package.json` 仍为占位版本 `0.0.0` 时，会自动回退为构建标识，方便 Docker 重建后快速确认当前静态资源是否已经生效。
- [测试] 🧪 **补充设置页版本信息回归测试** — 新增 Web 设置页版本信息渲染断言，并覆盖占位版本 `0.0.0` 自动回退为构建标识的逻辑。
- [测试] 🧪 **补充前端变更验证命令** — 对应前端资源变更同步执行 `cd apps/dsa-web && npm ci && npm run lint && npm run build`，作为版本信息展示与 Docker 重建生效验证的最小验证闭环记录。
- [修复] 内置定时调度器现在会在运行中感知 WebUI 保存后的 `SCHEDULE_TIME` 变化，并在下一轮检查时重绑 daily job，避免 `python main.py --serve --schedule` 仍固定按启动时的 `18:00` 触发；`.env.example` 也同步删除了重复的定时任务配置示例。
- [修复] 🪟 **Windows Release 渠道编辑器保留 MiniMax 模型前缀** — 渠道模式下填写 `minimax/<模型名>` 时，后端归一化与 Web 设置页运行时模型列表都会保留该值原样，不再误改写成 `openai/minimax/<模型名>`，从而恢复 MiniMax 模型在 Win 客户端里的保存、选择与使用。
- [改进] Windows 桌面安装器改为支持在安装向导中自定义安装目录，安装到非默认盘符后仍沿用现有打包态目录逻辑在安装目录旁读写 `.env`、`data/stock_analysis.db` 和 `logs/desktop.log`，同时保留 `win-unpacked` 免安装分发方式。安装器仅支持当前用户安装、已禁用管理员提权（`allowElevation: false`），并通过 NSIS `.onVerifyInstDir` 在安装器层面阻止选择 `Program Files`、`Windows` 等系统保护目录，防止运行时因权限不足写文件失败。
- [修复] 🗓️ **断点续传与 `--dry-run` 改按市场时区和交易日历判断可复用数据**（fixes #880）— 股票数据存在性检查不再直接使用服务器自然日，而是按 A 股 / 港股 / 美股各自市场时区解析“最新可复用交易日”；周末、节假日、跨时区以及盘中 / 盘后场景会统一复用最近已完成交易日，避免误判导致重复抓取或错误跳过。
- [修复] 🐳 **Docker WebUI 运行时优先复用预构建静态资源** — `prepare_webui_frontend_assets()` 现在会先检查镜像内已有的 `static/index.html` 是否可直接复用；当容器运行时不包含 `apps/dsa-web` 源码目录且未安装 `npm` 时，也不会误报“未找到前端项目，无法自动构建”，从而恢复 Docker 部署后的 WebUI 打开能力。
- [修复] 📨 **单股推送模式不再并发复用共享通知实例** — `StockAnalysisPipeline.run()` 现在会保留个股分析并发，但把 `SINGLE_STOCK_NOTIFY=true` 下的即时通知挪到结果收集侧串行发送；同时 `_send_single_stock_notification()` 为同一个 pipeline 实例补上实例级临界区，避免直接调用 `process_single_stock(..., single_stock_notify=True)` 时多个线程继续共享同一个 `NotificationService` 进入报告生成与发送链路，导致通知乱序、重复发送或状态污染。
- [修复] 🔇 **实时行情降级提示收口为单次告警** — 分析主流程获取股票名称时不再提前触发一次实时行情查询，避免每只股票重复命中 quote 链路；当某个前置实时数据源失败但后续 fallback 成功时，不再输出“实时行情获取失败”级别提示，只有在实时行情开关关闭或全部数据源都不可用时，才提示已降级为历史收盘价继续分析。
- [新功能] 集成 Longbridge OpenAPI 作为美股/港股可选数据源；配置 `LONGBRIDGE_*` 后优先使用长桥获取日线与实时行情，YFinance / AkShare 兜底；未配置时行为与此前一致。长桥联调请使用 `tests/longbridge_live_smoke.py`（手动脚本，不参与 pytest 收集）。
- [文档] 澄清 README（中/英/繁）中长桥「首选 / 兜底 / 未配置不调用」的边界；`docs/README_EN.md` / `docs/README_CHT.md` 顶部导航与完整指南链接改为 `./` 相对路径，避免在文档子目录下解析错误；`LONGBRIDGE_PRINT_QUOTE_PACKAGES` 与代码及 `.env.example` 对齐为未设置时默认关闭。
- [修复] SSE 任务流断开时 CancelledError 被静默吞掉问题 — 修复 SSE 流中断时异常未向上抛出导致故障无日志可查的问题，现在正确 re-raise CancelledError（fixes #967）
- [修复] Agent SSE 流清理阶段静默吞掉后台执行器异常 — 流结束时后台任务异常现在正确记录并上报，避免错误无法感知（fixes #969）
- [文档] 新增数据源优先级与降级策略完整文档（`docs/DATA_SOURCE_PRIORITY.md`），详细说明 A 股/美股/港股的数据源选择逻辑、故障切换机制、字段补充策略以及不同部署场景的最佳实践
- [文档] FAQ 补充 Ollama `OllamaException / APIConnectionError` 连接失败排障条目（Q12c），覆盖服务未启动、URL 配置错误、模型前缀缺失、模型未下载、远程防火墙等 5 个检查点
- [修复] 技能加载异常被静默吞没问题 — 在 ask.py、skills/aggregator.py、skills/router.py 的静默 except 块补充 logger.warning 日志，确保技能列表为空时有日志可查（fixes #970）
- [改进] Tushare 港股数据接入 — `TushareFetcher` 新增 `_convert_hk_stock_code_for_tushare` 方法（支持 HK00700/00700.HK/00700 等多格式归一为 nnnnn.HK）；`_fetch_raw_data` 对港股改用 `hk_daily` 接口；`_normalize_data` 对港股跳过 vol/amount 的「手→股/千元→元」单位缩放；`get_stock_name` 对港股使用 `hk_basic` 接口；补充配套单元测试（tests/test_tushare_fetcher_get_stock_list.py）
- [测试] 新增 `tests/test_data_tools_get_capital_flow.py` — 覆盖 `get_capital_flow` 工具的 ok/not_supported/异常/None 四种合约路径
- [改进] LiteLLM 流式输出 — `GeminiAnalyzer` 新增 `_LiteLLMStreamError`、`_dispatch_litellm_completion`、`_normalize_usage`、`_extract_stream_text`、`_consume_litellm_stream` 五个方法；`_call_litellm` 增加 `stream` 参数（优先尝试 streaming，失败自动降级 non-stream）；`analyze()` 增加 `progress_callback`/`stream_progress_callback` 参数；补充 `tests/test_analyzer_litellm_stream.py`（22 用例）
- [新功能] TickFlow API 大盘复盘增强 — 新增 `data_provider/tickflow_fetcher.py`（`TickFlowFetcher`，priority=99，市场复盘专用）；`DataFetcherManager.get_main_indices`/`get_market_stats` 优先走 TickFlow，失败降级至原有链路；`Config` 新增 `tickflow_api_key` 字段读取 `TICKFLOW_API_KEY` 环境变量（opt-in，未配置不影响现有功能）；补充 `tests/test_tickflow_fetcher.py`（28 用例）
- [新功能] 集成 Anspire Search 作为最高优先级搜索引擎 — `search_service.py` 新增 `AnspireSearchProvider`，`Config` 新增 `anspire_api_keys` 字段（读取 `ANSPIRE_API_KEYS`），未配置时不影响现有搜索链路
- [新功能] **Web 股票自动补全索引** — 新增 `stocks.index.json` 离线索引支持与 `StockAutocomplete` 组件：补全 `types/stockIndex.ts`、`utils/searchStocks.ts`、`utils/stockIndexLoader.ts`、`utils/normalizeQuery.ts`、`utils/reportLanguage.ts`、`hooks/useStockIndex.ts`、`hooks/useAutocomplete.ts`、`hooks/useDashboardLifecycle.ts`、`hooks/useHomeDashboardState.ts`、`components/StockAutocomplete/`、`components/dashboard/DashboardStateBlock.tsx`、`components/dashboard/DashboardPanelHeader.tsx` 等 17 个前端模块；新增 `scripts/generate_index_from_csv.py`（CSV → 压缩索引）和 `scripts/fetch_tushare_stock_list.py`（Tushare 股票列表获取）
- [修复] `utils/validation.ts` 补全 `isObviouslyInvalidStockQuery` 与 `looksLikeStockCode` 两个缺失的导出函数，修复 `stockPoolStore.ts` 编译报错
- [修复] LLM 请求节奏控制补齐统一限流层：新增 `LLM_MIN_INTERVAL` 配置与线程安全的全局 LLM rate limiter，并接入传统分析链与 Agent 链的真实 LiteLLM 请求出口。
- [修复] `StockAnalysisPipeline.run()` 中的 `ANALYSIS_DELAY` 改为作用于任务提交阶段，批量分析不再一次性将所有股票任务瞬时提交到线程池。
- [改进] 统一传统链与 Agent 链的 provider bucket 解析逻辑，并将 batch 提交延迟优化为 `max(ANALYSIS_DELAY - LLM_MIN_INTERVAL, 0)`，减少双重等待导致的吞吐下降。
- [新功能] 新增 `TwelveDataFetcher` 作为免开户的美股/港股 API 数据源，支持 Twelve Data `time_series` 历史日线、`price` 最新价格与 `symbol_search` symbol/name 归一。
- [改进] 美股/港股个股数据源改为配置驱动的 API 优先链：先尝试已配置且可用的 Twelve Data / Longbridge，再由 `YfinanceFetcher` 固定兜底；美股指数继续保持 YFinance 优先，A 股路由不变。
- [文档] `.env.example`、`README.md`、`docs/full-guide.md`、`docs/full-guide_EN.md`、`docs/README_EN.md`、`docs/README_CHT.md` 同步补充 Twelve Data 配置项与美股/港股 API 优先链说明。
- [测试] 补充 Twelve Data fetcher、US/HK API priority routing 与美股指数保序回归测试。
- [修复] 回测执行胜率与平均模拟收益改为只统计 long 仓位成交，卖出/观望等现金信号不再以 0% 收益率稀释指标；方向准确率仍覆盖全部记录，并在 `diagnostics.metric_scope` 标注各指标口径。
- [修复] 回测 long 仓位结果改为跟随模拟成交（止盈/止损/缺口），不再出现“先止损、期末回涨仍算赢”的口径冲突。
- [修复] 回测次日开盘跳空穿越止盈/止损时按开盘价成交（`gap_stop` / `gap_take_profit`），不再因目标价失效而丢弃止损、继续持有到窗口结束。
- [修复] 回测 `insufficient_data` / `error` 记录在后续运行中自动重试，不再必须先执行 `force` 才能重算。
- [改进] 回测引擎版本追加逻辑修订后缀（如 `v1@no-x2`），新旧指标口径的结果分开汇总，避免混算。
- [改进] GitHub Actions 每日分析改为美东开盘后 30 分钟触发（10:00 ET：夏令时北京 22:00、冬令时 23:00），避开开盘首分钟的价格噪声与尚未成型的量比/换手率。
- [文档] 补充用 OpenRouter `:free` 模型替代付费 OpenAI 的配置方式（模型 ID 需带 `openai/` 前缀），并说明 OpenCode 免费模型不对外部客户端开放（HTTP 403）。
- [改进] GitHub Actions 的 Gemini 调用节奏按免费档限流收紧：请求间隔 3s→7s（免费档约 10 RPM），重试次数 5→2，避免 429 时白等；同时说明免费额度按 Google Cloud 项目计，多 Key 需来自不同项目才能叠加。
- [修复] 修复外部 PostgreSQL/Supabase 连接在新版 SQLAlchemy 下启动失败（`No module named 'psycopg'`）：`get_db_url()` 把裸 `postgresql://` 固定为 `postgresql+psycopg2://`（显式指定驱动的不改写），并将 SQLAlchemy 版本封顶 `<2.2`，避免默认驱动随上游版本漂移。
- [修复] 学习校准只读取当前回测引擎版本（含 entry_mode 与逻辑修订后缀）的样本，避免旧口径（long 结果按期末涨跌、现金收益记 0、缺口不成交）与新口径混训导致模型学到矛盾映射。
- [修复] PostgreSQL 连接建立时自动纠正被托管连接池（如 Supabase pooler）下发的只读会话默认值，修复日志中 `cannot execute INSERT/UPDATE in a read-only transaction` 导致已分析结果、行情缓存和用量记录全部无法落库的问题；仅在检测到 `default_transaction_read_only=on` 时发送 `SET`，正常库上为空操作。
- [新功能] 新增 Finnhub 公司新闻源（复用 `FINNHUB_API_KEY`，按股票代码直查，免费档 60 次/分钟），比通用网页搜索更精准。
- [新功能] 新增 Google News RSS 兜底搜索源：免注册、无 API Key、无额度上限，默认开启（`NEWS_RSS_ENABLED=false` 可关闭），避免所有付费搜索源同时失效时情报维度全空。
- [改进] TwelveData 遇到 403/401 等套餐限制时不再重试三次，改为在进程内标记该接口 1 小时内不可用，减少每只股票约 3 秒的无谓等待。
- [新功能] Tavily 新增 `TAVILY_BASE_URL` 配置，可指向 Tavily 风格 HTTP 中转（`{base}/search`）；未配置时仍走官方 SDK，行为不变。中转请求同时携带 `Authorization` 头与 body 中的 `api_key`，兼容无法自定义 Header 的实现。
- [改进] 个股分析 Prompt 拆分为「公共约束 + 市场片段」：按标的市场只注入对应规则（A股/港股/美股），减少无关市场的规则干扰；新增"只用给定数据、缺失填 null、禁止编造"硬约束，统一各市场乖离率区间，并把筹码数据改为可选加分项（此前美港股无筹码数据导致评分无法达到"强烈买入"）。
- [改进] 美股实时行情链路改为 Finnhub 优先（免费档提供实时报价），TwelveData 退居次位；日线链路顺序不变。
- [改进] 美股/港股实时行情补充换手率：用成交量 ÷ 流通股本（缺失时退回总股本）计算，此前 yfinance/Finnhub/TwelveData 均不直接提供该字段。
- [修复] 学习校准不再使用 LLM 未参与时落库的占位结果（`model_used` 为空、固定为 `持有/震荡/50`）；生产库中该类记录占比达 70%，导致模型长期在空壳数据上训练。被跳过的样本数会写入日志。
- [修复] 统一买卖建议的语义表（`src/core/signal_semantics.py`），analyzer 与回测共用一份词表：此前 `清仓 / 增持 / 建仓 / add / reduce` 在 analyzer 侧识别为空，`止盈 / 止损` 上游判卖出、回测算成"没方向"，`持有观望` 上游说有仓位、回测算空仓。
- [改进] 观望 / 等待 / 减仓 / 止盈 / 止损 的方向语义由 `flat` 改为 `not_up`：这些是仓位管理而非看空，下跌时记为防守成功，不再因"没横盘"被判失败；回测引擎版本号同步升到 `x3`。
- [修复] 学习模型训练集切分改为**按信号日**并加隔离期：此前按 `evaluated_at` 排序，批量重跑回测后所有时间戳相同，时间切分退化成随机切分；且相邻信号日的前向窗口重叠，验证集与训练集共享同一段行情，`validation_accuracy` 必然虚高。现在训练集截止某日、验证集取该日 + 窗口长度之后，中间整段丢弃。
- [修复] 没有干净验证集（或训练集单一类别）时不再产出模型；服务端也拒绝使用 `validation_accuracy` 为空的模型，堵住"小样本无验证仍被应用"的漏洞。
- [改进] 学习标签改用**超额收益**（个股收益 − 同日横截面中位数），替代绝对收益 ±2% 的分档；此前趋势市中绝大多数样本会被标成 buy，基线被抬高、模型学不到东西。
- [修复] 回测 `next_close` 入场模式存在前视：入场发生在首根 K 线收盘，却用该 K 线的最高/最低判断止盈止损（这两个价位可能出现在入场之前）。该模式现在从第 2 根 K 线开始评估。
- [修复] 喂给大模型的输入数据不再制造假信号：筹码缺失时此前显示 `0.0% / 0.00%`（等于告诉模型"筹码极度集中"），乖离率缺失时显示 `+0.00%` 并判定"安全范围"；现在统一显示 `N/A` 且不给出判断。`None` 也不再被直接写进提示词。
- [改进] 提示词的"今日行情"表新增**数据日期**：行情取自缓存时能明确是哪个交易日，避免把两个月前的 K 线当"今日"分析；同时说明实时价与收盘价的时点差异属正常。
- [改进] 数据缺失警告改为按**实际缺失字段**动态生成（收盘价/均线/成交量/量比/换手率/筹码），不再依赖单一布尔标记；缺失字段一律要求输出 `null`。
- [修复] 盘中运行时，当日成交量只是累计值，此前直接除以 5 日均量，导致每只股票都被判成"缩量"并拿到量能满分；现在交易时段内不再判定量能形态，按中性计分，并在提示词标注"盘中累计"。
- [修复] 提示词把盘前/盘中注入的最新成交价标成"收盘价"，会让模型误以为突破/支撑已确认；现在标注为"最新价（分析时点快照，非收盘价）"。
- [修复] 提示词里的追高阈值与系统评分阈值不一致（美股提示词按 5%，评分按 15%）；两边改为共用 `resolve_market_profile()`，阈值和措辞同源。
- [修复] 回测会评估 LLM 未参与时的占位记录和 JSON 解析失败后按关键词猜方向的"文本降级"结果，把方向准确率与胜率拉向"持有/震荡/50"；现在两类记录都不再进入回测与学习集，`AnalysisResult.parse_mode` 会明确标记降级来源。
- [修复] 校准器直接比较 buy/hold/sell 的准确率，但三者衡量的不是同一件事（上涨 / 非上涨 / 下跌），牛市里 buy 天然接近满分，导致观望被机械提升为买入；现在按 `direction_expected` 分别扣除同批样本的方向基准率再比较，基准退化时退回 50% 中性先验。
- [修复] 同一只股票同一天被手动/定时重复分析时，回测与学习集会把同一条结论按多条独立样本重复加权；现在按「代码 + 信号日」去重，只保留当天最新一条。
- [改进] LLM 置信度只接受 高/中/低（兼容 high/medium/low），模型字段互相矛盾、信号被降级为观望时强制标为"低"；此前的任意字符串会原样进入报告。
- [改进] `LLM_TEMPERATURE` 默认值由 0.7 调整为 0.3：分析结论要进入回测与学习，温度过高会让同一份技术面反复给出不同方向，测出来的准确率只是采样噪声。
- [修复] 基本面聚合结果此前只写入快照、从未进入提示词：模型被要求做基本面分析，却拿不到营收增速/ROE/财报日期，只能写空话。现在把 `growth / earnings / institution` 的实际字段渲染进提示词，缺失字段不补全、不推断。
- [修复] 港股的 yfinance 比率字段只在数值 ≤1 时才乘 100，导致 150% 的营收增速显示成 1.5%、120% 的 ROE 显示成 1.2%；现在统一按小数口径换算。`dividendYield` 各版本口径不一致，改为原样输出、不再二次换算。
- [修复] 美股/港股的乖离率评分仍沿用 A 股口径：安全区固定在 2%，美股 15% 才提示追高，与系统提示词「美股 ≤5% 安全、>8% 不追 / 港股 ≤3%、>6%」互相矛盾。现在 `resolve_market_profile()` 为每个市场提供安全区、追高上限、回撤区间和支撑容差（美股 5/8%、港股 3/6%、A 股 2/5%），系统评分、提示词表格与系统提示词三处同源。
- [改进] 量能文案去掉"主力洗盘"这类 A 股叙事，改为中性表述"缩量回调，抛压减轻"；美股/港股的均线支撑容差放宽到 3%（A 股保持 2%）。
- [修复] 分析日期与行情数据日期混用：此前提示词把"最后一根 K 线的日期"写成"分析日期"，数据一过期，报告就会显示几个月前的日期（例如今天运行却写 2026-08-21）。现在两者分开，并单独展示"行情数据日期"。
- [新功能] 行情过期保护：最新日线落后目标交易日超过 `ANALYSIS_MAX_STALENESS_DAYS`（默认 7 天）时先强制刷新一次；仍过期则停止分析并返回明确错误，不再用旧 K 线生成买入/卖出建议。
- [修复] 分析结果写入数据库失败时只记录 warning，仍会推送；现在会记录 error 并在报告中注明"本次结果未写入数据库，无法参与回测校准"。
- [修复] 报告中的 `换手率 None%`、`成交额 $nan`、`筹码 None`、`乖离率 N/A%` 等空值显示统一改为 `N/A`；量比 <1 却被模型标成"放量"时记录 `volume_status_conflict`。
- [修复] 均线数据缺失时，均线形态此前一律落到"震荡整理"，等于凭空确认了盘整行情；现在返回"数据不足，无法判断"。
- [修复] Agent 提示词要求"重点关注 MA50/MA200"，但趋势工具只加载 60 天、只算到 MA60，MA200 永远拿不到；现在 `StockTrendAnalyzer` 计算 MA50/MA200，Agent 工具加载 260 天、主分析链窗口扩到 480 个自然日、日线抓取扩到 220 天，提示词均线表也补上 MA50/MA60/MA200（数据不足显示 N/A，不显示 0.00）。
- [改进] 情报报告的"行业分析"提示改为按 `NEWS_MAX_AGE_DAYS` 实际窗口表述，不再固定写"近7日"；大盘复盘的 LLM 温度改用统一的 `LLM_TEMPERATURE`，与个股分析保持一致。
- [修复] LLM 输出达到 `max_tokens` 被截断时，`json_repair` 可能"修"出一个缺字段但能解析的 JSON，此前会当成完整分析入库并进入回测；现在识别 `finish_reason=length`，先做一次"压缩输出、保完整 JSON"的重试，仍截断则标记 `parse_mode=truncated` 并排除出回测与学习集。
- [修复] 学习模型的训练特征用的是**校准后**的信号、分数和趋势，推理时拿到的却是刚解析出的原始判断，训练/推理分布不一致；现在 `calibration_info` 保存 `original_score` / `original_trend` / `original_advice`，训练统一使用校准前判断，校准器不再学习自己的调整结果。
- [新功能] 回测新增**校准归因（双轨）**：同一条分析、同一段行情，同时评估校准前原始判断与校准后结论，输出 `raw_direction_accuracy_pct`、`calibration_lift_pct`、`calibration_sample_count`。`lift <= 0` 且配对样本足够时，校准层自动暂停，避免"越校准越差"。
- [改进] 校准提升只在"校准器会改变方向结论"的样本上计算；暂停期间仍记录影子建议，避免未调整样本把 lift 稀释为 0、导致闸门永久锁死。
- [改进] 校准暂停后仍持续记录"影子建议"并参与回测：如果影子建议重新跑赢原始判断，`lift > 0` 会自动恢复校准，不会一停到底。
- [新功能] 回测加入**交易成本模型**：`BACKTEST_COMMISSION_BPS` / `BACKTEST_SLIPPAGE_BPS` 按买卖各扣一次，`simulated_return_pct` 改为净收益，同时保留 `simulated_return_pct_gross`；胜率与均值统一用净口径。
- [新功能] 回测记录新增**路径指标** `mfe_pct` / `mae_pct` / `days_to_mfe` / `days_to_mae`，汇总输出平均最大浮盈/浮亏，用于判断"方向对但中途回撤多深"。
- [新功能] 回测加入**基准对比**：自动抓取 `SPY` / `2800.HK` / `510300.SS` 并复用 `stock_daily` 缓存，记录 `benchmark_return_pct` 与 `excess_return_pct`；汇总输出平均基准收益、平均超额收益和跑赢基准比例，回答"到底是选股能力还是大盘 beta"。
- [新功能] 分析提示词新增**市场状态块**：基准指数相对 200 日均线位置、20 日波动率、risk-on/risk-off 结论；risk-off 时明确要求买入更保守。基准状态只读缓存，不阻塞分析。
- [新功能] 新增 **LLM 数值一致性校验**：对比输出里的现价/MA5/MA10/MA20 与输入数据，偏差 >1% 标记 `numeric_consistency=false`，并排除出回测与学习集；止损/目标价顺序不合理会记录 `target_order_invalid`。
- [新功能] 回测支持**多周期**：`BACKTEST_EXTRA_WINDOWS=1,5,20` 会同时按多个窗口评估同一批信号，每个窗口独立入库与汇总；`run_backtest` 返回 `windows` 与 `per_window` 明细。
- [新功能] 新增**组合层回测** `PortfolioBacktestService` 与 `POST /backtest/portfolio`：按信号日横截面排序、限制最大持仓与持有天数、逐日盯市，输出总收益/年化/最大回撤/Sharpe/Sortino/胜率/仓位暴露/基准超额与权益曲线。标的池为系统已分析过的股票。
- [新功能] 数据质量护栏：回测窗口内单日收盘价跳变超过 ±45%（拆股/并股特征）时记为 `eval_status=data_quality`，不参与收益、准确率、校准归因与学习集，也不会被反复重试。
- [改进] Web 回测页新增"Portfolio"卡片（日期/资金/持仓数/持有天数/最低分数、权益曲线）与校准提升、原始准确率、基准/超额、MFE/MAE 指标展示；顶栏显示 `Data Quality` 计数。
- [修复] 修复 Web 前端构建：补齐 `motion` / `lucide-react` 依赖与缺失的 `ParticleBackground`、`AuthSettingsCard`、`SettingsSectionCard`、`SettingsCategoryNav` 组件；为旧页面补上 `ApiErrorAlert.onDismiss`、`Badge.style`、按钮别名变体、`ReportMarkdown.reportLanguage`、`AuthContext.setupState`、`useSystemConfig.refreshAfterExternalSave`；测试文件移出应用 `tsconfig`。`npm run lint` 与 `npm run build` 均通过。
- [文档] 补充 GitHub Actions 与 Web UI 的关系：Actions 只跑定时任务，Web 页面需通过 `main.py --serve-only` 或 Docker 常驻运行，并说明本地/局域网/容器三种访问方式与认证要求。
- [改进] 启发式校准增加样本外检查：用最近约 40% 的样本复算一次，要求方向优势在近期同样成立，否则不调整；日期不足 3 个交易日的场景无法切分，保持原行为。
- [文档] 回测文档补充 `BACKTEST_ENTRY_MODE` 入场口径、缺口成交、自动重试与指标口径说明。
- [新功能] 移植上游 Finnhub 美股数据源（`FINNHUB_API_KEY`），纳入美股 API 优先链：未配置 Key 时不注册，港股链路通过 `supports_code()` 自动跳过该源。
- [新功能] 移植上游 AlphaVantage 美股数据源（`ALPHAVANTAGE_API_KEY`，优先级 3），作为 Finnhub 之后的次级兜底；同样只在配置 Key 时注册并只在美股链路生效。
- [文档] `docs/DATA_SOURCE_PRIORITY.md` 与 `.env.example` 同步补充 Finnhub、AlphaVantage 配置项与美股/港股链路差异。
- [修复] `trading_calendar.get_market_now()` 缺少 `timezone` 导入，未知市场或时区解析失败时会 `NameError`；补齐导入后美股 DST 时钟可正常返回带时区的当前时间。
- [修复] 港股实时行情不再每只股票都调用一次 `ak.stock_hk_spot_em()` 全市场快照：改为进程内缓存（20 分钟 TTL、失败结果 30 秒内不重试、并发冷启动合并为一次请求、空快照不写成功缓存），港股名称查询也会复用同一份快照。
- [修复] `YfinanceFetcher` 的美股/港股实时行情不再把 `pe_ratio` / `pb_ratio` 固定为 `None`，改为复用已获取的 `ticker.info`（`trailingPE` / `priceToBook`）填充估值字段，不额外发请求；0、负数、NaN、inf 视为无数据。
- [测试] `tests/conftest.py` 增加数据库隔离：强制测试使用临时 SQLite 并屏蔽 `.env` 中的 `DATABASE_URL`，避免本地跑测试误写线上 PostgreSQL/Supabase；同时移除 `test_tushare_fetcher_get_stock_list` 在导入期加载项目 `.env` 的副作用。
- [测试] 修复 6 条长期失败用例：`test_report_integrity` 补齐 `ideal_buy`/`secondary_buy` 并新增买点相同必须失败的用例；`test_market_analyzer_generate_text` stub 全局限流器，避免限流 sleep 打断重试退避断言；`test_search_news_freshness` 改用可耗尽队列 side_effect，兼容搜索引擎回退触发的额外查询。
- [修复] 日志降噪：控制台与常规日志只保留 LiteLLM / httpx / yfinance 等第三方库的 ERROR（调试日志仍保留全部），`LiteLLM`、`LiteLLM Router` 等独立 logger 一并压到 ERROR；yfinance 触发的 pandas `inplace` 弃用警告不再刷屏；LLM 失败日志只保留异常首行，完整 traceback 落到 DEBUG。
- [修复] pandas 3.x 的 `Pandas4Warning` 不继承 `FutureWarning`，且第三方库运行期调用 `simplefilter("always")` 会压过 `filterwarnings` 规则，导致 yfinance 的 `inplace` 警告始终刷屏；现在改为接管 `warnings.showwarning` + `logging.captureWarnings`，按消息丢弃这类警告，其余警告照常输出。
- [修复] Agent 工具结果里的 `NaN`/numpy 标量会让 LiteLLM 转 Gemini `functionResponse` 时重新解析成 float，进而在 httpx 序列化阶段报 `Out of range float values are not JSON compliant`；`serialize_tool_result` / `_convert_messages` 现在统一清洗并禁止输出 `NaN` 字面量，`get_daily_history` 直接返回 JSON 安全记录。
- [修复] LLM 请求体里的 `nan` / `inf` 会导致 httpx 在发出请求前抛 `ValueError: Out of range float values are not JSON compliant`，被 LiteLLM 包成 `APIConnectionError`、看起来像网络故障；现在调用前统一清洗非法数值并告警具体字段路径，`LLM_TEMPERATURE` 等温度配置也会拒绝 `nan`/`inf` 并回退默认值。
- [修复] `DatabaseManager.get_instance()` 在首次初始化失败（数据库尚未就绪、密码刚改完）时会留下 `_initialized=False` 的坏单例，之后所有请求都报“DatabaseManager 未正确初始化”，数据库恢复也只能重启进程；现在未初始化时会重新初始化。
- [修复] `/api/health` 与 `/api/v1/health` 现在会执行 `SELECT 1` 探活数据库，失败返回 503 且 `status=degraded`；同时移除 Dockerfile 健康检查里 `|| python -c "exit(0)"` 的永远成功兜底，`analyzer` 容器则显式 `healthcheck.disable`，避免被误标 unhealthy。
- [修复] `main.py` 的 `--stocks` / `--dry-run` / `--market-review` / `--backtest` 不再被 `WEBUI_ENABLED=true` 劫持成“只起 Web 服务、不执行分析”；`--schedule` 模式也不会再在容器内额外启动一份 Web 服务。
- [修复] `src/services/system_config_service.py` 的 f-string 在字符串内部使用同名双引号，导致 Python 3.11（Docker 镜像与 CI 版本）直接 `SyntaxError`、Web/API 无法导入；改为单引号，恢复 3.11 兼容。
- [修复] `MARKET_REVIEW_REGION` 支持显式组合 `cn+hk` / `cn+us` / `hk+us`，并兼容 `us/hk`、`us,hk` 等写法；此前这类值被配置层判为非法并回退 `cn`，而下游复盘逻辑本身已支持组合。
- [新功能] 新增 `scripts/check_server_env.py`：部署前只读校验服务器 `.env`，覆盖数据库地址/占位符/容器网络、LLM Key 与模型配置冲突、`SCHEDULE_ENABLED` 分容器语义、自选股市场混用、并发与延迟、认证开关、重复键与未知键，并列出模板中尚未填写的键；不打印密钥原文。
- [改进] PostgreSQL 拆成独立栈 `docker/docker-compose.db.yml`（postgres:16-alpine、volume `dsa-pgdata`、不发布 5432），应用栈 `docker/docker-compose.server.yml` 只保留 `server` + `analyzer`，两者通过外部网络 `dsa-net` 互通；宿主机不再需要安装或放行 PostgreSQL，仍可用 `host.docker.internal` 切回宿主机数据库。
- [修复] `analyzer` 容器里裸跑 `python main.py` 会被共享 `.env` 的 `WEBUI_ENABLED=true` 隐式拉成 Web/API 服务，且 `RUN_IMMEDIATELY=false` 让它连分析都不跑、只空转；现在 compose 给 `analyzer` 显式设置 `WEBUI_ENABLED=false`，且没有启动 Web 服务的进程不再受 `RUN_IMMEDIATELY=false` 影响，一次性命令照常执行分析。
- [修复] 美股长公司名（如 `Taiwan Semiconductor Manufacturing Company Ltd. ADR`，51 字符）超过 `analysis_history.name` / `news_intel.name` 的 `VARCHAR(50)`，PostgreSQL 抛 `StringDataRightTruncation` 后整条分析记录被丢弃；现在 `name` 列扩到 128，启动时自动迁移旧库列宽，并在写入前按列宽截断 `name` / `title` / `url` / `query` 等不可控字段。
- [修复] Agent 工具 `search_comprehensive_intel` 给 `format_intel_report()` 传了不存在的 `stock_code` 参数，导致该工具每次都报 `unexpected keyword argument`、只能退回逐个搜索工具；现在按真实函数签名调用。
- [修复] LLM 全部失败（免费档日配额打满、fallback 模型被下线）时，Agent 链与标准链都不再把"评分 50 / 观望 / 未知"的占位结果写进 `analysis_history`，避免污染 Web 历史与回测/学习样本；失败原因改为 ERROR 级日志逐只列出。
- [改进] LLM 路由记住模型健康状态：404 / `no longer available` 的模型在本进程内直接跳过；免费档每日配额打满后暂停 30 分钟内的所有 LLM 调用并快速失败，不再对剩余股票逐个重试三个模型。
- [改进] 单个模型日配额打满时只把该模型移出候选（30 分钟），同一次调用继续尝试配额独立的 fallback，不再整轮停摆。
- [改进] 默认模型改为按免费档 RPD 选型：Gemini 3 Flash / 3.8 Flash 免费档仅 20 次/天，`*-flash-lite`（3.1/3.5）为 500 次/天；`GEMINI_MODEL_FALLBACK` 默认值与服务器模板改用 `gemini-3.5-flash-lite`，模板主模型同步调整并注明质量/配额取舍。
- [新功能] 定时任务补跑：`analyzer` 容器在计划时间之后才启动（重启/重新部署）时，若当天尚未成功执行且距计划时间 ≤6 小时，启动后立即补跑一次；执行状态记录在 `data/.schedule_state.json`，日志会说明补跑原因。
- [新功能] 定时任务整体失败时通过已配置的通知渠道推送 `⚠️ 定时分析执行失败`（含原因与排查命令），不再只有日志。
- [文档] `DEPLOY.md` 新增"确认定时任务会自动执行"：启动应有的两行日志、补跑规则、每日核对 SQL 与手动补跑命令。
- [修复] 报告完整性校验不再强制 `hold`（持有/观望）结论提供 `ideal_buy` / `secondary_buy`：这两个价位只在 `buy` 结论下才有意义，硬要求只会让模型编造数字或被占位补成"待补充"；`buy` 仍要求两个不同买点，`hold` 保留 `stop_loss`。
- [改进] 失败的分析不再执行占位补全（`result.success` 为真才补），避免 LLM 全部失败时日志刷出"必填字段缺失"的假象——这些结果本来就不会入库。
- [改进] 日志统一脱敏：`RelativePathFormatter` 在输出前把 DSN 密码、URL/表单里的 `apikey`/`token`/`password` 等参数、`Authorization` 头、Telegram `bot<token>` URL 以及 `AIza`/`sk-`/`xox*`/`ghp_`/`AKIA` 前缀的 Key 替换成 `***`，第三方库与 traceback 一并覆盖；`数据库初始化完成` 也不再打印明文数据库密码。
- [改进] `AGENT_SKILLS` 陷阱提示：填写具体策略会自动启用 Agent 链（即使 `AGENT_MODE=false`），现在配置校验会在启动时明确提示；`.env.example` 与服务器模板补充了 Agent 单/多架构的调用量对比、策略清单与"标准链需清空 AGENT_SKILLS"的说明。
- [改进] 启动日志不再为"没配置的可选数据源"报警：Tushare（仅 A 股）未配置 Token、IBKR 未装 `ib_insync` 只记 DEBUG；`Config.validate()` 也只在自选股/复盘范围确实包含 A 股时才提示 Tushare。"已初始化 N 个数据源"不再把 Efinance/Tushare/Pytdx 等 A 股源列在 INFO 里（完整优先级列表移到 DEBUG）。
- [修复] TwelveData 命中 429 后进入 60 秒账号级冷却并交给下一个数据源；Finnhub `/stock/candle` 首次返回 403（免费档不含日线接口）后本进程不再尝试，不再每只美股都白跑一次。
- [改进] 不可用的数据源不再进入链路：冷却中的 TwelveData、日线被判付费专属的 Finnhub 会在组装链路时被跳过（Finnhub 实时报价仍然保留），日志从"尝试/失败/切换"三连降级为一条 DEBUG，不再把可预期的跳过打印成 ERROR。
- [改进] 美股/港股股票名称解析改为沿用实时行情链路（美股 Finnhub `/search` 优先），不再用 TwelveData 逐只查名称；TwelveData 免费档只有 8 credits/分钟，14 只股票光取名就会把额度耗掉。港股链路仍保留 Akshare 作为最后兜底。
- [新功能] Twelve Data 支持多账号轮询：新增 `TWELVEDATA_API_KEYS=key1,key2`（单数 `TWELVEDATA_API_KEY` 仍兼容）。429 只冷却当前 Key，同一次请求换下一个 Key 继续；全部 Key 冷却时该源才退出链路，日志里的 Key 一律只显示末 4 位。
- [新功能] Finnhub 同样支持多账号轮询：新增 `FINNHUB_API_KEYS=key1,key2`（单数仍兼容），行情、名称解析与公司新闻共用这套 Key；429 只冷却当前 Key，401 直接停用该 Key。
- [修复] 数据源失败日志会把 requests 异常里的完整请求 URL（含 `apikey` / `token`）原样写进日志文件，现在统一打码并截断到 240 字符。
- [修复] LiteLLM Router 的 `coroutine 'router_cooldown_event_callback' was never awaited` RuntimeWarning 在接管 `showwarning` 后开始刷屏，现一并过滤。
- [新功能] 每次个股分析新增“交易计划”（`dashboard.battle_plan.trade_plan`）：用 ATR14、均线、近 20 日高低点推算买入区间、止损、两档目标、盈亏比、时间止损，并强制模型回答“什么时候买 / 什么时候等 / 什么时候卖”。模型漏写时由规则计划补齐，报告与回测都能拿到可执行点位。
- [改进] 日报与 Web 历史详情在“狙击点位”下新增“🧭 交易计划”表格，直接展示买入触发、观望条件、卖出条件、失效条件与时间止损，不再只有一句“持有/观望”。
- [修复] 美股基本面在真实网络下长期为空：SEC 官方接口冷启动约 5 秒，而默认阶段预算只有 1.5 秒（server 模板 5 秒）必然超时。默认预算调整为 12 秒/单源 10 秒，并新增 yfinance 兜底为美股补充 PE、Forward PE、PB、PS、PEG、EV/EBITDA、利润率、Beta、52 周区间、分析师目标价与财报日；SEC 与 yfinance 的结果按块合并，任一成功都能进入提示词。
- [改进] 基本面提示词新增估值与质量字段（PE/Forward PE/PB/PS/PEG/EV-EBITDA/市值/FCF/利润率/Beta/52 周高低/负债权益比/流动比率/EPS），美股不再只有“营收同比 + ROE”两行数据。
- [修复] 美股/港股盘中量比改为按“已开市分钟数”归一化：原来拿开盘 30 分钟的累计成交量直接对比全天 5 日均量，10:00 ET 会出现 0.0041 这种数量级错误，模型会误判为极度缩量；现在按 `当前累计量 / (5日均量 × 已开市分钟/390)` 计算，并对 <0.02 或 >20 的异常值直接丢弃。盘中若无法计算则明确标注“待收盘确认”。
- [新功能] 新增“当前市场热点与板块轮动”输入：用 11 个 SPDR 行业 ETF（美股）与恒生科技/国企/A50 等主题 ETF（港股）计算 1/5/20 日收益，输出领涨前 3、领跌后 3 与 SPY/QQQ 的 risk-on/risk-off 状态，15 分钟缓存，失败不影响主流程。
- [新功能] 新增“相对强弱”输入：个股 20/60 日收益减去基准收益，输出超额收益与“强于基准/同步/跑输”判定；提示词要求价格新高但超额转负时警惕背离，不再只凭个股均线追高。
- [新功能] 美股基本面新增空头结构与内部人方向：`short_percent_float`、`short_ratio_days`、`shares_short` 环比、`insider_buy/sell_count_90d`、`insider_net_value_90d` 与 `sector`/`industry`，并在报告提示词中渲染；内部人不再只有 Form 4 笔数，能区分净买入还是净卖出。
- [新功能] 新增热门板块选股：`python main.py --screen` 从当日领涨板块出发，取板块成分股，按 15/30 日相对板块强弱、缩量回踩/突破位置、流动性与波动率打分，输出“提前布局/突破观察/不追高/回避”及参考买卖计划；`--screen-analyze` 可把 Top N 直接交给完整分析链路。
- [改进] 市场热点与选股行情增加 Twelve Data 兜底：Yahoo Finance 触发限流时自动改用已配置的 `TWELVEDATA_API_KEYS` 拉取日线，避免整个热点/选股模块因单一数据源不可用而空转。
- [改进] 选股成分股池从 Yahoo 板块前 12 扩大到 Nasdaq 公开筛选器：每个领涨板块取 8 只大盘 + 4 只中盘 + 4 只小盘（共 16 只），覆盖更多中小市值标的；Yahoo/Nasdaq 任一不可用时仍回退到内置龙头池。
- [改进] 选股新增强制过滤：财报前 3 个交易日剔除、市值 <3 亿美元剔除、营收同比 < -10% / 净利率 < -10% / 负债权益比 > 500% 剔除；基本面数据缺失时保留但降 3 分并标注。
- [改进] 选股新增相关性去重：按 60 日收益相关性 >0.85 剔除重复暴露，并限制同一板块最多 `ceil(TopN/3)` 只，避免一次选出 5 只半导体。
- [新功能] 选股新增 `--screen-backtest`：用过去约 90 个交易日做 walk-forward 检查，输出 10 日相对 SPY 的超额胜率与平均超额；结果会标注幸存者偏差和未计交易成本。
- [改进] 选股新增 `--screen-min-score`（默认 65）和评分构成 `score_parts`；板块排序改为 5 日×0.6 + 20 日×0.4，减少单日反弹噪声；risk-off 时自动扣分并提示降低仓位。
- [新功能] 选股接入自动学习闭环：每次选股写入 `data/screener_picks.jsonl`，T+5/T+10/T+20 自动计算相对 SPY / 板块的超额收益；样本达到门槛后自动给状态/板块加减分、暂停长期负超额的状态，并微调最低分。调整结果保存在 `data/screener_learning.json`，每次选股自动应用，无需手工改权重。
- [改进] 自动学习带防过拟合护栏：单组至少 20 个样本才生效，单次加减分上限 ±8，只有样本 ≥30 且 10 日平均超额 ≤-2%、胜率 ≤40% 才停用某个状态；每次调整写入时间戳与样本数，便于回滚。
- [新功能] 选股接入独立定时任务：新增 `screener` 容器（默认 08:30 ET，独立 `data/.screener_schedule_state.json`、独立 `logs/screener_*.log`），与分析任务的 10:00 ET 完全错开；错过时间有 6 小时补跑窗口。
- [新功能] Web 新增「选股」页面（`/screener`）与只读 API：今日主线、Top N 表格、过滤统计、自动学习状态和交易计划；不触发分析、不修改自选股。
- [改进] 选股新增 SEC 事件风险检查：近 30 天 `424B5/424B3`（实际增发）直接剔除，`S-3/F-3`（注册新证券）、近 14 天 `8-K`、近 60 天 `SC 13D` 标记为事件风险并扣分；SEC 不可用时 fail-open。
- [新功能] 新增选后监控：每日检查已选标的的止损/目标1、财报窗口、新增 `8-K/424B5/13D`，命中后写入 `data/screener_alerts.json` 并推送告警；止损/目标命中或持有超 30 天自动关闭跟踪。
- [改进] 选股基本面过滤补充自由现金流、现金/债务、流动比率、ROE 等字段；负 FCF、流动比率过低等进入质量备注并扣分，数据缺失保留但标注。
- [改进] 选股结果改为“股池”而不是每日替换：新标的持续加入，缺席不会立即剔除（连续 10 次未入选才移出）；同板块最多保留 2 只，强者优先，新挑战者不会因为老成员已占位而被丢掉。
- [改进] 选股相关性/板块上限不再机械丢弃更强的挑战者：若新标的评分明显更高，会替换已选中的弱标的；未进 Top N 的合格标的仍进入 `challengers` 供股池比较。
- [改进] 选股推送改为“只推持续在池且晋级”的标的：默认连续 5 个交易日、板块最近 5 天至少 3 天在 Top 3、相对强弱为正、基本面不转弱，才推送一次；3 天仅作“观察确认”，10 天标记“强确认”；每日新入选不推送，避免信息干扰。风险事件（止损/增发/8-K/财报）仍单独告警。
- [新功能] 新增 `--analyze-pool`：对当前股池中仍在跟踪的标的按需跑完整 LLM 分析；默认关闭，保持选股与分析分离。
- [改进] 选股学习与选后监控统一按交易日计数：新增 `count_trading_sessions()`，T+5 评估等待、30 天活跃窗口都不再被长周末/节假日误判；交易所日历不可用时回退工作日计数。
- [修复] 交易计划参考价：回踩买入区间过窄（仅几分钱）时按 0.3 ATR 向下放宽；突破买入路径单独给出止损与目标，避免目标 1 低于突破触发价
- [修复] 选股财报过滤窗口从 3 个自然日改为覆盖交易计划的时间止损期（10 个交易日，与 `TIME_STOP_TRADING_DAYS` 同源），并改取下一次（而非上一次）财报日，避免持仓跨财报；美股分析提示词的财报窗口同步改为同一持仓期
- [修复] 选股剔除"板块不符"的候选：成分股按 Nasdaq 板块取得，但相对强度对标 SPDR 板块 ETF；当 yfinance 给出的实际板块与对标 ETF 不一致时（如 BTI 被 Nasdaq 归入医疗、实际为必需消费）不再参与排名，报告过滤行新增"板块不符"计数
- [改进] 选股报告醒目标注"基本面未核验"的标的（数据源未返回市值/营收/利润率/负债，质量过滤未生效）：汇总行列出代码，表格状态列与交易计划中均加 ⚠️ 提示
- [改进] 选股新增中期动量门槛：候选股近 6 个月（剔除最近 1 个月）收益需跑赢所在板块 ETF，避免只靠 15/30 天短线上涨入选；历史不足半年的标的不受限，报告过滤行新增"中期动量"计数
- [改进] 服务器分容器部署的分析时间默认改为 16:30 ET（收盘后，使用完整日线），`docker/env.server.example`、compose 注释与 `docs/DEPLOY.md` 同步；GitHub Actions 定时不变
- [新功能] 新增 `SCREENER_ANALYZE_PROMOTED`（默认 false）：定时选股后自动对当天新晋级的股池标的跑 LLM 深度分析（每次最多 5 只，仅个股不做大盘复盘）
- [改进] 回测最小天龄改为按窗口分别计算（`BACKTEST_MIN_AGE_DAYS=auto`，默认）：N 交易日窗口只需 `N + 2×(N//5)` 个自然日（1→1、5→7、10→14、20→28），1 日窗口次日即可出结果，不再与 10 日窗口一起等 14 天；候选截断改按日期，且盘中不会用当天未收盘 K 线判定结果。显式填整数仍对所有窗口统一生效。
- [新功能] 新增美股盘前与盘中分时多维量化模块（`src/core/us_intraday_metrics.py`）：支持抓取 5 分钟扩展时段盘前最新价、跳空幅度、盘前/日内 VWAP、历史同刻盘前/盘中量比（RVOL）、20 日涨跌量能比与 CMF 机构吸筹指标、近期期权 Put/Call 比及 Call/Put 未平仓阻力支撑墙，并联动缓存美股宏观快照（10Y 美债/美元指数/VIX 与 SPY/QQQ 即时方向）。
- [改进] 美股情报搜索与分析师提示词防踏空升级：`SearchService` 新增每轮共享缓存的当日宏观政策与行业产业链催化检索，并对新闻标注近 24 小时新催化与非今日已定价旧闻；重构美股标准链与 Agent 链提示词及 `trade_plan.py`，支持强催化跳空跟进（Gap & Go）、趋势回踩低吸、观望与离场 4 种开盘 If-Then 剧本，消除机械要求等 MA10 回踩导致的踏空，并同步输出机器可读的 `intraday_watch` 盯盘阈值。
- [新功能] 新增美股盘中智能盯盘哨兵（`src/services/intraday_sentinel_service.py`）与持仓跟踪桥接层（`src/services/position_tracker_service.py`）：`09:30–16:00 ET` 每 5 分钟执行零 Token 量价真伪过滤（开盘 10 分钟扫单过滤、同刻量比、日内 VWAP、放量破位飞刀拦截与大盘暴跌保护），支持持仓浮盈达标自动上移保本止损，并在 15 分钟异动达 `±3%` 或出现突发重要新闻时自动唤醒单次 AI 急诊推送。
- [新功能] 新增 Telegram 双向持仓记账与盯盘交互机器人（`bot/platforms/telegram_poller.py`、`TelegramSender.send_telegram_with_keyboard`）：复用现有 `TELEGRAM_BOT_TOKEN` 与 `TELEGRAM_CHAT_ID`（带单实例租约锁与 HTTP 409 自动退避），支持通知底部快捷按钮一键确认买卖及自然语言指令（`买/卖/清/持仓/盯盘/加自选/删自选/分析`），成交记录实时写入 `PortfolioService` 数据库并即时切换盘中止损/止盈护航线；云服务器部署模板默认调度时间同步调整至美东盘前 `08:45`。
- [新功能] 美股多源机构情报与双源分时热备增强（`src/core/us_market_intelligence.py`、`src/services/social_sentiment_service.py`）：激活已有 `FINNHUB_API_KEYS` 免费机构三件套（`/calendar/earnings` 财报预期差 Beat/Miss 与盘前盘后时段、`/stock/recommendation` 华尔街投行评级共识变化、`/stock/insider-sentiment` 高管 MSPR 净增减持）与 `SOCIAL_SENTIMENT_API_KEY`（Adanos Reddit/X/Polymarket 热度及散户极度狂热反指，带 6h 榜单共享缓存与配额熔断保护）；新增可选 `ALPACA_API_KEY` 免费 IEX 实时 5m 扩展分时热备、`FRED_API_KEY`/内置 FOMC 宏观高危日历排雷、市场恐慌贪婪指数与 `SMH` 半导体 ETF 联动基准。
- [新功能] 美股实盘风控闭环升级：盘中哨兵新增跨交易日记忆的**三阶动态移动止盈**（浮盈 `+4.5%` 移保本、`+8%` 锁 `+4%`、`+14%` 开启最高价回撤主升浪跟踪并区分移动止盈落袋提醒）、同板块相关性集中度预警与单笔止损定仓股数计算器（支持 Telegram `风控 <美元>` / `资金 <美元>` 在线配置）、`16:05–17:30 ET` 盘后财报与大幅跳空专项快讯，以及每周六自动推送/Telegram `周报` 随时可查的实盘与 AI 信号回测复盘周报（`src/services/weekly_review_service.py`）。
- [改进] 美股行情数据源优先级升级（`data_provider/alpaca_fetcher.py`、`src/core/us_intraday_metrics.py`）：配置 `ALPACA_API_KEY` 与 `ALPACA_API_SECRET` 后，自动将 Alpaca 官方 API（免费档 200 次/分钟）提升为美股 5 分钟盘前/盘中/盘后扩展分时与历史复权日线第 1 优先级（`P1`），并在美股实时单点报价链中作为 `Finnhub` 之后的第 2 顺位实时源（冷门标的或未配 Key 时自动无缝回退 `TwelveData` / `yfinance` 补盲），显著降低云服务器高频巡检触发 `yfinance` / `TwelveData` 429 限流的概率。
- [修复] 修正盘前分析与回测评估全流程时序错位（`src/services/backtest_service.py`、`src/repositories/backtest_repo.py`、`src/market_analyzer.py`、`main.py`）：盘前（`pre_market`）生成的分析记录在回测评估中自动以上一交易日已结算日线为锚点、以当日开盘价作为 `next_open` 首根评估 K 线，修复此前盘前信号被延后 1 个交易日评估的偏差；美股大盘报告遵循 `REPORT_LANGUAGE=zh` 输出中文并在盘前自动切换为含 `SPY/QQQ/SMH` 盘前风向、恐慌贪婪指数与宏观排雷日历的晨报；自动回测前置至每日 Telegram 快捷面板前并附带近期次日验证胜率简报，`scripts/check_server_env.py` 同步新增 `AGENT_MODE=false` 下 `AGENT_SKILLS` 非空隐式启用 Agent 模式的检查告警。
- [修复] 美股盘前实盘报告与点位几何校准（`src/core/us_market_intelligence.py`、`src/core/us_intraday_metrics.py`、`src/core/pipeline.py`、`src/core/trade_plan.py`、`src/services/intraday_sentinel_service.py`、`src/notification.py`）：移除 FRED `release_id=101`（日频目标利率序列）导致的每日误报 FOMC 决议警报；Alpaca 5 分钟扩展行情升级为全美合并带 `SIP`（`04:00 ET` 起完整盘前量能，截至 `T-16m`）与实时 `IEX` 尾部拼接及同口径同刻量比（RVOL）计算，配合市值反推盘前真实换手率，消除 `08:00 ET` 前盘前量比/换手率缺失与 `VWAP` 退化；美股实时行情保持 `Alpaca(P1) -> Finnhub(P2)` 优先级并补齐正式行情来源显示（消除误导性的 `降级兜底`）；修复盘前/跨夜注入实时行情时昨收基准、开盘价、成交额与未开盘旧 K 线重复问题；为空仓狙击点位与盘中哨兵增加多头点位几何硬校验（杜绝低吸买点高于或等于止损位的倒挂）；美股/港股无筹码数据时自动隐藏 `筹码: ... 🚨None` 占位行。
- [改进] 美股多源配额复用与检索提速（`data_provider/base.py`、`data_provider/alpaca_fetcher.py`、`data_provider/twelvedata_fetcher.py`、`src/services/market_themes_service.py`、`src/search_service.py`）：基本面估值模块直接复用首步已获取的 `realtime_quote`，消除单股双倍重复实时行情请求；`TwelveData`/`Finnhub`/`AlphaVantage` 不再参与主源成功后的次级补字段请求，`TwelveData` 429 冷却与 403 接口记忆升级为进程级线程安全共享，且板块 ETF 兜底优先走高配额 `Alpaca`；情报检索在配置 `Tavily`/`Brave` 等高速高配额源时将低配额高延迟的 `SerpAPI`（超时收敛至 `10s`）与 `GoogleNewsRSS` 退居失败/零结果救援位，宏观与板块跨股共享缓存仅在过滤后有非空结果时写入（防止单次空结果污染整轮 14 只股票）；`SerpAPI` 对美股标的（含中文译名映射标的）自动切换美区英文检索，同时过滤 `GoogleNewsRSS` 脏模板标题与 `Alpaca` 纳秒时间戳转换警告。
- [修复] 美股盘前决策语义与情报时效校准（`src/analyzer.py`、`src/stock_analyzer.py`、`src/services/intraday_sentinel_service.py`、`src/core/us_intraday_metrics.py`、`src/search_service.py`、`src/market_analyzer.py`）：信号归一化新增实盘持仓感知与显式无冲突建议保留，杜绝将空仓股的 `观望` 强行改写为 `持有`，同时支持持仓 `40-59` 分震荡区间的 `减仓 / 止盈` 锁利语义不被误抹平；修正 `StockTrendAnalyzer` 在空头排列下误加均线回踩高分及误判 `持有` 的问题；盘中哨兵对 `wait_watch`（及低分偏空 `hold`）屏蔽左侧回踩低吸提醒，仅保留放量站上 `VWAP` 的右侧突破转多触发；期权 `上方 Call Wall / 下方 Put Wall` 严格限定相对现价方向，并补齐今日行情表 `数据日期` 回退显示；美股盘前情报窗口自动收敛至 2 个日历日（保留昨夜盘后与今日盘前，剔除 2 天前旧闻），为 `机构分析 / 业绩预期 / 行业分析` 补齐日期上限与时效警示标签，清理 HTML 内联标签、静态门户报价首页与陈旧 SEC 申报，并优化美股大盘盘前检索词。
- [改进] 支持盘前+盘后多时间点定时调度与盘中哨兵快讯降噪（`src/scheduler.py`、`src/search_service.py`、`src/services/intraday_sentinel_service.py`、`src/core/pipeline.py`、`src/analyzer.py`、`src/core/config_registry.py`、`apps/dsa-web/`、`scripts/check_server_env.py`）：`SCHEDULE_TIME` 支持逗号分隔多个每日执行时间（如服务器模板默认 `08:45,16:20` 美东盘前作战 + 盘后收盘复盘），补跑机制升级为按当日最近已到期时间槽与 `last_run_at` 精确判定；修复 `search_stock_news` / `search_stock_events` 漏传 `stock_code` 导致 `FinnhubNews` 在盘中哨兵快讯巡检报错失效并压测 `GoogleNewsRSS` 触发 429 的问题，同时清洗美港股证券登记类别后缀（如 `-CLASS A`、`-SP ADR`、` -C` 布尔排除符）并对齐 UTC 时间戳至市场时区；盘中哨兵新增早盘已读标题预热、单轮全批次已读标记、报告前旧闻时序抑制、英文触发词词边界正则（消除 `ban->bank` / `fed->federal` 误匹配）与提醒推送明细日志；补齐美股盘后复盘提示词的收盘/盘后扩展量价表格与 `Alpaca` IEX 单交易所成交量防覆盖保护。
- [修复] 修复大盘晨报/复盘生成半途截断与 Telegram 盯盘快捷面板股票数量缺失问题（`src/market_analyzer.py`、`src/analyzer.py`、`src/notification_sender/telegram_sender.py`、`main.py`、`bot/platforms/telegram_poller.py`）：为 Gemini 2.5/3 思考模型自动扩容输出 Token 预算（`8192 -> 16384`，避免内部推理 Token 挤占正文导致半句截断）并兼容 `MAX_TOKENS`/`incomplete` 截断标记；`MarketAnalyzer` 新增七章节结构与句末收尾完整性检测、断点重叠去重无缝续写及精简兜底重生成；`TelegramSender` 升级为按 UTF-16 长度校验并支持无 `---` 分隔符长报告按 `## / ### / 段落` 递归安全分块推送；移除每日美股盯盘就绪面板与自选/持仓交互面板硬编码的 `[:6]` / `<5` 截断上限，改为展示完整美股标的清单与总数徽标（已持仓置顶、其余保持 `STOCK_LIST` 配置顺序而非线程池随机完成顺序，并显式标注本轮 AI 未完成降级标的与未在自选中的实盘持仓）。
- [修复] 修复美股盘后大盘复盘与个股复盘时空错位及同日报告覆盖问题（`src/market_analyzer.py`、`src/core/market_review.py`、`src/core/pipeline.py`、`src/analyzer.py`）：美股收盘后大盘复盘与个股分析自动切换至“今日收盘 K 线总结 + 盘后异动跟踪 + 下一交易日计划”专属提示词与焦点问题（消除收盘后仍输出“上交易日收盘 / 今日 09:30 ET 开盘观察”及双正负号 `+ +` / `- -` 渲染问题），并将美股大盘与个股本地归档文件拆分为 `_pre` / `_post`（及 `_intraday`）独立保存，防止盘后运行覆盖晨报。
- [修复] 收紧美股盘中哨兵（`IntradaySentinel`）信号门禁、5分钟 K线/MACD 辅助共振与防假掉头打脸机制（`src/core/us_intraday_metrics.py`、`src/services/intraday_sentinel_service.py`）：按真实已开市分钟数与至少 2 根已完结 5 分钟 K 线校验开盘 10 分钟过滤窗口（消除 `09:36 ET` 半根 K 线抢跑）；在已完结正规盘 5 分钟序列上零额外请求补算 `EMA20`、`MACD(12,26,9)` 动能拐点（金叉/绿柱缩短止跌且校验快线斜率与收盘重心 vs 绿柱放大下杀）、K 线微观形态（锤子针/阳包阴/抬底确认/实体阳线 vs 射击之星长上影）与同口径单棒量比，拦截急跌瀑布单棒死猫跳、放量阴跌中继与射击之星假突破；重构 `观望` 标的回踩确认逻辑（支持缩量回踩支撑区出现 5m K 线企稳 + MACD 柱收敛转强的左侧拐点，以及日内回踩测试支撑后夺回日内 VWAP 与 `5m EMA20` 的右侧回踩转强，消除机械要求支撑区内同时放量站上 VWAP 的几何死区）；新增跌穿硬止损/支撑底线后的“顶底转换”水下反抽失效保护与同日止损清仓冷静锁（杜绝止损后围绕低价重算并反手再买来回打脸）；常规 15 分钟快讯巡检改为仅扫描标题、强制校验目标股票代码/品牌主体并剔除歧义词，同时要求空仓标的伴随盘中量价反应才唤醒 AI 急诊且默认挂载观察按钮。
- [改进] 升级美股五维量化先验锚定评分、日内收盘质量因子与底层行情净化（`src/analyzer.py`、`src/core/trade_plan.py`、`data_provider/alpaca_fetcher.py`、`data_provider/yfinance_fetcher.py`、`src/services/benchmark_service.py`、`src/stock_analyzer.py`、`src/services/screener_pool_service.py`、`src/services/stock_screener_service.py`）：引入确定性五维先验分 `quant_anchor_score`（趋势结构 + 相对强弱 + 资金真伪/CLV + 期权墙赔率 + 宏观平滑水位）与 `±12` 分受限微调护栏，打破 `59` 分横截面断崖扎堆；新增日内收盘位置强度 `CLV`、`Gap-and-Fade` 假跳空硬拦截及盘后回踩低吸位严格低于收盘价的几何校验；`AlpacaFetcher` 自动用当日正规盘 5 分钟区间剔除盘前盘后日线畸形针，修正美股 ADR 换手率存托股本口径与 `MACD` 状态主语文案，支持在 `BenchmarkService` / `MarketThemesService` 中拼入实时 `SPY` 价格消除假 `risk-off`；修复选股器同板块股池休眠股淘汰今日新入选标的的排序缺陷，并将高乖离缩量 `extended` 标的退入观察池。
- [修复] 美股盘前/盘中报告的行情表按时段标注（`src/analyzer.py`、`src/report_language.py`、`src/notification.py`、`src/services/history_service.py`、`src/services/report_renderer.py`、`templates/_macros.j2`、`src/core/pipeline.py`）：盘前分析的"当日行情"表此前把当日盘前时段的开高低与最新价标成"开盘/最高/最低/收盘"，容易误读成上一交易日全天行情（如 SPCX 盘前低 155.84 被当成 12-23 最低价）；现盘前表标为"盘前行情（美东 04:00 起，截至分析时点）"、盘中表标为"实时行情（截至分析时点）"，并附"上一交易日日线"；数据源未给出的开/高/低（原先用最新价或昨收合成占位）显示 N/A；数据库最近日线日期与上一交易日（取扩展快照前收所在交易日与交易所日历推算中较新者）对不上时，不展示上一交易日日线、给出数据滞后提示，并把"昨收/涨跌额"标为按未确认的数据库昨收计算；日期无法校验或收盘价与行情源前收相差超过 0.3% 时照常展示并附注说明。仅美股生效；收盘后报告、A 股/港股与旧历史记录展示不变；`market_snapshot` 仅新增 `session` / `session_window` / `prev_session` / `prev_session_warning` 字段，pipeline 上下文仅新增 `quote_ohlc_available` 标记，扩展快照仅新增 `prev_regular_session_date` 元数据，`trading_calendar` 新增 `has_exchange_calendar()`，价格数值与数据源均未改动。
- [修复] 喂给大模型的美股行情表按时段如实标注（`src/analyzer.py`，仅普通分析路径；Agent 模式未加时段标注，其提示词中原样序列化的扩展快照会多出 `prev_regular_session_date` 字段）：盘前提示词的"今日行情"改为"今日盘前行情"，开/高/低/量标明为当日盘前时段数据，盘前区间缺失时标 N/A 而不是重复最新价，另附"上一交易日日线"表（此前 12-23 盘前 14 只中 10 只的突破价直接取了稀薄的盘前最高价）；盘中标题改为"实时快照，截至分析时点"、高低点标注"截至分析时点"，缺失的开/高/低标 N/A，并同样附上一交易日日线；日线滞后时改为数据滞后提示；收盘后提示词逐字节不变。
- [新功能] 信号事实账本（`src/services/signal_ledger_service.py`、`src/services/signal_ledger_report.py`、`src/storage.py`、`src/services/intraday_sentinel_service.py`、`src/config.py`）：美股盘中哨兵每条提醒在发送后写入新表 `sentinel_alert_log`（提醒原文、提醒里展示的止损/目标/仓位、当轮评估前的盯盘计划与持仓轨迹、入场价位来源、关联分析 `query_id`、发送结果），只记录不交易，不改任何触发逻辑，写库失败不影响提醒；新增只读报表 `python -m src.services.signal_ledger_report --since YYYY-MM-DD`，把提醒与分析记录（`analysis_history`，附现有回测结论原文）和之后的日线并排列出，按盘前/盘中/盘后规则避免把信号之前的高低点算进去，只陈述事实不计算胜率；新增开关 `SIGNAL_LEDGER_ENABLED`（默认 `true`，热加载）。设计与已知限制见 `docs/signal-ledger.md`。
- [修复] 回测校准改变方向后同步重写一句话结论、持仓建议、时效和盯盘模式（`src/services/analysis_calibration_service.py`）：此前简报会同时出现校准后的“观望”和模型原文“立即买入”；模型原观点改存 `dashboard.learning_calibration.original_view`，`analysis_summary` 以“校准前原始分析：”标注保留原文；买入降为观望时盯盘模式改为 `wait_watch`，转为卖出时改为 `trim_or_exit`，价位不变；方向未变的校准不改模型文本。
- [修复] 截断、文本兜底或价格与输入不一致的分析不再挂载美股盘中盯盘入场点位（`src/core/pipeline.py`、`src/core/signal_semantics.py`、`src/repositories/backtest_repo.py`）：与回测排除条件共用 `analysis_quality_issues`，回测不评估的结果也不会发出新买点；持仓仍由哨兵按规则生成的保护单盯着；Agent 链补上与普通链相同的价格/均线数值核对。
- [修复] 盘中哨兵在最终使用处检查行情时效（`src/services/intraday_sentinel_service.py`、`src/config.py`）：正规盘最后一根 5 分钟 K 线落后超过新配置 `INTRADAY_QUOTE_MAX_AGE_MINUTES`（默认 20 分钟，热加载）时，暂停该股本轮买点与止损判断，并每天推送一次“盘中行情数据异常”提示；突破买点提醒只有明确站上 VWAP 时才写“稳居日内 VWAP 上方”，指数数据缺失时写“大盘指数数据缺失”而不是“大盘平稳”。
- [修复] 盘中哨兵提醒发送失败后不再被记为已提醒（`src/services/intraday_sentinel_service.py`）：止损、移动止盈、止盈、突破/低吸买点、低吸失效拦截和盘后快讯在下一轮按最新行情重新判断，条件仍成立才重发，过期买点不会补发；同一提醒每天最多重试 3 次，无可用通知渠道时不重试。信号账本中失败记录之后可能跟一条重试记录，见 `docs/signal-ledger.md`。
- [修复] 选后监控读取生产流水时不再漏掉全部告警（`src/services/screener_monitor_service.py`、`src/services/screener_learning_service.py`）：`record_picks` 写入的流水没有 `consecutive_days`，监控此前按 1 天处理并跳过止损、目标、财报和 SEC 告警；现按流水中该股的入选日期数判断持续入选，同股多天入选只按最新计划告警一次，SEC 新申报按该股自己的首次入选日判断（修复沿用上一只股票入选日的问题），同日重跑选股保留已写入的告警与关闭状态。
- [测试] 新增 `tests/test_intraday_sentinel_delivery.py` 与选后监控、回测校准的回归用例；`tests/test_us_premarket_and_sentinel.py` 中复用 10:05 快照、却在 10:30–14:00 评估的夹具补上对应的 K 线时间，避免被行情时效校验跳过。
- [修复] 个股回测引擎修订升级为 `x4`（`src/core/backtest_engine.py`、`src/services/backtest_service.py`）：持有期每天先判开盘跳空再判日内区间，跳空越过止损/止盈时按开盘价离场（此前次日开 80、最高 85 仍按 95 止损记 −5%）；`next_open` 缺开盘价时记为 `missing_open` 待补并自动重试，不再改用收盘价入场、也不再用当天更早的最低价触发止损；同日同时触及止损止盈记 `outcome=ambiguous`、不计胜负。版本号随之变为 `v1@no-x4`，旧结果保留但不再混入汇总与学习样本，汇总从 0 重新累计。
- [修复] 回测基准与个股共用入场/退出时点（`src/services/benchmark_service.py`、`src/services/backtest_service.py`）：`next_open` 时基准从同一根 K 线开盘算起，此前从信号日收盘算起，同一路径的超额会被算成 −10 个百分点；基准缺对应日期时超额记为空，不取相邻日期。
- [修复] 同股同信号日同时段的重复分析不再在增量回测中重复计数（`src/repositories/backtest_repo.py`、`src/services/backtest_service.py`）：先在全部可评估分析里选出最新一条再排除已完成项，新分析结算后删除旧分析在同一窗口的结果，重复运行样本数不变；同时修复 `upsert_summary` 更新已有汇总时漏掉基准、超额、MFE/MAE、毛收益等 6 个字段的问题。
- [修复] 选股学习按交易日期而不是数组下标对齐个股、SPY 与板块（`src/services/screener_learning_service.py`）：T+N 取 SPY 日历上第 N 个交易日，个股停牌取目标日前最后收盘，基准或个股未更新到目标日时等待补数；此前 SPY 多一条早期记录就会把 0 超额算成 −25%。
- [修复] `--screen-backtest` 的历史验证（`src/services/stock_screener_service.py`）：显式请求 SPY 基准（此前永远返回"基准历史不足"），按日期对齐各标的，逐日还原板块排名、15/30 日相对强弱、中期动量门槛、当日风险状态和实际入选分数线；验证未完成时在报告中写明原因。选股行情下载改为按整行删缺失并保留日期，避免收盘价与成交量错位。
- [修复] 美股/港股日线专用链遇到缺 OHLC 列、最新一根缺收盘价或落后超过 7 天的表时先尝试下一数据源，全部不理想才用它兜底（`data_provider/base.py`）；Yahoo 美股日线改为只做拆股调整（`auto_adjust=False`），与主源 Alpaca 的 `adjustment=split` 一致，A 股/港股不变（`data_provider/yfinance_fetcher.py`）。
- [修复] 未收盘的半截日线不再被旁路写入 `stock_daily`（`src/storage.py`、`src/core/pipeline.py`、`src/services/backtest_service.py`、`src/services/benchmark_service.py`）：`save_daily_data` 新增 `settled_only`，主流程、回测补数、Agent 历史预取、基准下载统一在盘前/盘中丢弃当日 K 线；收盘后若库里当日日线写入于收盘前，主流程会重新获取，不再因为 `has_today_data` 命中而跳过。
- [修复] 新闻时效标签（`src/search_service.py`）：只有带精确时间戳且在 24 小时内的条目才标"近24h新催化"，仅有日期的条目标"今日/昨日消息（仅日期）"，发布时间晚于当前的条目标"时间存疑需核实"；同一事件的转载（去掉来源后缀后标题相同）只展示一次。
- [修复] 股池"连续入选"只认紧挨着的下一个交易日（`src/services/screener_pool_service.py`），此前隔一天入选 5 次也会升到 `trigger` 并推送"连续 5 天"；同日重跑选股替换当天的评分/板块/基本面历史，不再重复追加。
- [修复] 组合回测（`src/services/portfolio_backtest_service.py`）：同一股票落在同一开盘的多条指令只执行最后可得的一条，前一日收盘后的买单不会在次日盘前卖出之后反而开仓；停牌缺价日按最后有效收盘估值（此前回到成本价，掩盖回撤），并在指标中给出 `missing_price_marks`。
- [修复] 学习标签与校准暂停判定固定使用主回测期限 `BACKTEST_EVAL_WINDOW_DAYS`（`src/services/analysis_calibration_service.py`）：同一分析的 1 日与 10 日结果不再按结算先后互相覆盖；样本按信号日排序；横截面基准按市场 × 信号日 × 时段 × 期限分组。
- [修复] 学习模型的训练/验证切分按每条训练标签实际结束的交易日隔离（`src/services/analysis_calibration_model.py`），此前按自然日加 N 天，节假日与周末会让最后一批训练标签与验证集共享行情。
- [改进] Web 回测页、Telegram 快捷面板、每周复盘统一胜率口径（`src/core/backtest_engine.py`、`main.py`、`src/services/weekly_review_service.py`、`apps/dsa-web/src/pages/BacktestPage.tsx`）：三处只看同一期限，分别展示做多正收益、区间胜率（中性/歧义不计）、方向命中及各自分母；汇总 `diagnostics.scoreboard` 新增这些计数；Web 回测明细只列当前引擎版本的记录；周报不再混合不同成熟窗口；组合回测的 Win Rate 改名为 Positive Trades。
- [改进] Telegram 盯盘快捷面板写明实际轮询范围（`main.py`）：既不在美股自选也没有持仓的标的标注"不在自选，盘中不轮询"，降级分析标注"未挂入场点位"，盘中哨兵未开启时给出提示。
- [测试] 新增 `tests/test_news_freshness.py`、`tests/test_daily_bar_settlement.py` 及回测引擎/服务、选股学习、股池、组合回测、日线路由的回归用例；`tests/test_backtest_engine.py` 夹具补上开盘价，`tests/test_daily_data_routing.py` 夹具日期改为相对今天；`tests/test_alpaca_fetcher.py` 的异常影线用例冻结时钟，不再随真实日期失效。
- [修复] 选后监控跨轮次漏报止损（`src/services/screener_monitor_service.py`）：旧流水被标为 superseded 后下一轮只剩 1 天、达不到"持续入选 2 天"门槛，标的未再入选时跌破止损不再告警；现按当前计划（未关闭 + superseded，截止到上次真正退出）的全部入选日判断，并在生效流水上记录 `plan_first_day` / `plan_runs`。
- [修复] 选后监控告警发送失败不再丢失（`src/services/screener_monitor_service.py`）：计划关闭与通知送达分开记录，未被渠道接受的告警进入 `pending_alerts`，下一轮按告警编号补发，3 天后过期；超过 20 条时分批发送而不是截断，`check()` 返回 `delivered` / `undelivered`。
- [修复] 回测校准改变方向时一并作废原交易计划（`src/services/analysis_calibration_service.py`、`src/core/trade_plan.py`）：买入降为观望/卖出时改写 `trade_plan.buy_trigger`、`position_strategy` 与 `buy_reason`，交易计划表顶部标注"原计划已因回测校准失效"，原文只保存在 `learning_calibration.original_view`；此前单股报告仍写"现在立即买入全部仓位"。
- [修复] 盘中哨兵对缺少 K 线时间或 K 线时间晚于当前的行情不再发出买点（`src/services/intraday_sentinel_service.py`）：这类行情只禁止新入场，持仓止损保护照常运行，并在"行情数据异常"提示里分别写明"缺少K线时间 / 时间晚于当前 / 落后超过阈值"。
- [修复] 发布时间晚于当前的新闻不再进入分析（`src/search_service.py`、`src/services/intraday_sentinel_service.py`）：未来时间容忍从 2 小时收紧到 5 分钟，带时间戳的未来条目在检索过滤阶段丢弃，情报正文只留"另有 N 条已隔离"的提示；盘中突发新闻检查跳过未来条目且不写入已见集合；转载合并只剥离可识别的来源后缀（媒体名或条目自身来源），"guidance - raised" 与 "guidance - cut" 不再被合并。
- [修复] 选股学习标签不再用相邻日价格代替缺失的目标日价格（`src/services/screener_learning_service.py`）：两端必须是真实收盘价，目标日缺价时在 5 个交易日内等待补数并可重算，之后记 `missing_end`；停牌按最后收盘估值并标为 `halt_last_close`、不进入学习调整；标签增加版本号 `v=2`，旧版本标签自动重算，超出历史下载范围的记为 `expired`。
- [修复] 增量回测不再被无效或被取代的分析占满批次（`src/repositories/backtest_repo.py`）：候选按时间与 ID 稳定分页，跳过占位/降级/被取代记录继续向前读取，直到凑满 limit 条有效代表或读完；入场 K 线缺开盘价时即使行数足够也会主动补数一次。
- [修复] 回测基准缺端点时补数并补算超额（`src/services/benchmark_service.py`、`src/services/backtest_service.py`）：精确计价缺端点时按 (市场, 截止日) 下载一次；每次回测运行补算已完成但基准为空的记录；美股基准改为只做拆股调整，与个股日线一致；统计口径新增基准覆盖率与信号日区间。
- [修复] 训练/验证隔离使用回测记录的真实窗口结束日（`src/storage.py`、`src/services/backtest_service.py`、`src/services/analysis_calibration_model.py`）：`backtest_results` 新增 `window_end_date`（自动迁移），个股缺 K 线时标签实际结束更晚，验证集必须晚于这一天。
- [修复] 校准模型记录训练口径（引擎修订与标签期限），口径不一致的旧模型启动时归档为 `*.stale-<时间戳>.json` 并停用，攒够新样本后重新训练；策略优先校准也固定使用主回测期限（`src/services/analysis_calibration_service.py`、`src/services/analysis_calibration_model.py`）。
- [修复] 美股/港股日线回退对每个源（含最后一个）都校验 OHLC 实际取值，列名存在但值全空也算不可用；全部源都不完整时选最新且缺值最少的一份兜底，并在 `df.attrs["data_quality_issue"]` 标注（`data_provider/base.py`）。
- [改进] 回测统计缺省期限统一为主窗口 `BACKTEST_EVAL_WINDOW_DAYS`（`src/services/backtest_service.py`、`main.py`、`src/services/weekly_review_service.py`）：Web 未指定期限时不再取"最近计算的任意窗口"，Telegram 与周报在主窗口无样本时如实说明而不是换用其他窗口。
- [测试] 新增跨轮次止损、告警补发与分批、校准后单股报告与交易计划、缺时间/未来时间行情、未来新闻隔离、缺价学习标签、回测批次分页、基准补算、窗口结束日隔离、旧模型归档、缺省期限等回归用例；新增 `tests/_sentinel_clock.py`，为不带 K 线时间的旧哨兵夹具补上"评估时刻前 5 分钟"的行情时间。
- [修复] 盘中哨兵持仓保护线在同一持仓周期内只升不降（`src/services/intraday_sentinel_service.py`）：第一止盈、重新分析、部分减仓（含在保护线下方减仓）、成本变动都不再降低已有保护线；原保护线已被击穿时保留并继续报告风险。
- [修复] 行情缺K线时间、缺交易日期或K线时间晚于当前时，持仓不再用该价格更新峰值、保护线或确认止损，低于保护线只发“持仓风险待核验”（`stop_unverified`）；持仓股连续两轮取不到当日行情时提示失联、恢复后再提示（`quote_feed`）。
- [修复] 止损分两级：首次触及保护线（含两次检查之间盘中曾跌破）发“止损线触线预警”（`stop_touch`），满足原确认条件再发正式止损；跳空跌穿移动保护线到成本下方时标明“已低于成本、未实现亏损”，不再写“锁定实盘浮盈”。
- [修复] 盘中买点按现价、扣除 `BACKTEST_COMMISSION_BPS + BACKTEST_SLIPPAGE_BPS` 后的盈亏比核对（新配置 `INTRADAY_MIN_REWARD_RISK`，默认 1.0）；目标只取计划值，不再按触发价 ×1.05 / 回踩上沿 ×1.04 外推；不足时不推送，只把候选以 `record_only` 写入信号账本供回测过滤规则本身。
- [修复] 突破触价时 5 分钟K线未收的提醒标为“触价（收线后再确认）”，收线后复核站稳与赔率，发“突破收线确认 / 未确认”；回踩低吸在跌破计划止损后不再按原支撑报买点；缺 VWAP 的突破在账本中单独标记。
- [修复] 成交登记绑定提醒（`bot/platforms/telegram_poller.py`）：买入/减半/清仓按钮带事件号，登记买入沿用该提醒展示的止损和目标并显示按成交价的盈亏比；同一提醒的同一动作重复点击只记一次，跨交易日的旧按钮提示过期、不改动持仓；旧格式按钮保持原行为。
- [修复] 异动诊断改为受约束输出：新闻检索与模型调用放到本轮所有规则风控提醒发出之后；模型只返回原因状态、证据编号、反证、计划状态、允许动作和复核条件，程序校验后写最终消息与按钮（价格必须来自输入、动作必须在允许列表、无证据不得断言资金或机构行为），不合格回退规则版并标明来源；同股同轮已有入场/退出提醒时不再另发诊断；止损仍成立时只允许离场/减仓；禁买时不带买入按钮；VWAP 未知不再写“VWAP 上方”。
- [修复] 风险提醒发送失败后可靠补报：止损、止盈、保本/阶梯上移、触线预警发送失败且条件消失时，以“此前触发、现状已变”补报（`risk_recap`，跨日保留 3 天）；买点从不补报；带按钮通道抛异常时仍走普通推送；诊断发送失败不占用冷却，冷却期内方向反转、幅度扩大或持仓股出现新利空可再次提醒。
- [修复] 盘后快讯检查盘后报价自身的时间（超过行情时效阈值不判断），方向反转、幅度再扩大一档或财报实际数据刚公布时再次提醒（每股每天最多 3 条）；盘后窗口与分时分桶按当日真实收盘（提前收盘日 13:00）计算（`src/core/trading_calendar.py`、`src/core/us_intraday_metrics.py`）。
- [修复] 突发新闻同批全部命中一起排序（公司公告/监管文件优先，其次主流媒体，同级取最新），方向相反的消息一并标出；没有发布时间的内容只作背景，不再当作突发。
- [修复] 15 分钟涨跌按真实时间戳找锚点，行情有缺口时输出未知；5 分钟K线按开始时刻判断是否收线（09:40 那根在 09:45 前视为未收）。
- [修复] 信号账本新增 `event_id` / `attempt` / `record_only`（自动迁移），重试归为同一事件，报表合并显示“第 N 次尝试”，只记录候选单独标注（`src/storage.py`、`src/services/signal_ledger_service.py`、`src/services/signal_ledger_report.py`）。
- [修复] 信号归一化（`src/analyzer.py`）：已持仓“止损/清仓”在震荡分数下保持卖出；空仓给出“清仓/止损/减仓/止盈”改为观望并注明回避；`decision_type=buy` 但文字为观望/等待时先等确认（观望）。
- [修复] 美股量化先验：盘前缩量跳空与高开低走一样转为观望并把买入禁令记入 `dashboard.entry_guard`；盘后上涨不再撤销日内假突破限制；缺 MA50 不再获得确认加分，缺数据的因子在 `missing_factors` 列出。
- [修复] 交易计划盈亏比按合并后的最终入场区、止损和第一目标重算，不继承参考计划的旧比值；价位顺序不合法时标 `plan_invalid` 并暂停该分析的盘中入场计划（`src/core/trade_plan.py`、`src/services/intraday_sentinel_service.py`）。
- [修复] 相对强度按日期去重：平收不再被当成重复日而错位一天，盘中实时价追加为当日、盘前/休市更新最近一根（`src/core/relative_strength.py`、`src/core/pipeline.py`）。
- [改进] 回测校准默认只记录、不生效（新配置 `ANALYSIS_CALIBRATION_APPLY_ENABLED`，默认 false）：记录校准前结论、候选、最终结论与原因；开启后须回测证明跑赢原始判断（汇总缺失视为未证明）、模型验证集同时跑赢多数类基准与原始信号，且不得覆盖买入禁令、已确认止损、数据质量限制和不合法入场计划（`src/services/analysis_calibration_service.py`、`src/services/analysis_calibration_model.py`）。
- [修复] 学习动作标签改为本股扣费后的绝对收益，不再在同组 ≥3 只时减横截面中位数（加入一只股票会让 −3% 从卖出变成买入）；相对表现与最大浮亏单独记录。
- [测试] 新增 `tests/test_accuracy_stage1_regressions.py`，把决策复核与盘中复核探针中的反例改为断言用例；更新相关旧用例的预期（空仓止损为观望、行情缺时间时持仓只发待核验、同批新闻排序、校准用例显式开启应用并提供回测证据）。
- [新功能] 新决策层（`src/core/decision_engine.py`，开关 `DECISION_ENGINE`，默认 `legacy`）：把趋势、强弱、持仓、数据置信度、止损状态、按现价含成本的盈亏比、买入禁令、追高、大盘环境与计划有效性分开记录，区分买入/加仓/持有/等待/回避/减仓/离场/资料不足；默认只写入 `dashboard.decision_v2` 作影子对照，`v2` 时在校准之后统一改写行动并同步报告与交易计划。
- [新功能] 提示词版本开关 `ANALYSIS_PROMPT_VERSION`（默认 `v1` 不变）：`v2` 给普通分析、单 Agent 与多 Agent 决策环节追加同一份决策规则（先判断强弱再判断现价是否值得买、持仓与风险优先、反证与预期差、证据不足可观望、数字只来自输入、收盘后只给次日条件计划）（`src/core/decision_prompt.py`）。
- [新功能] A/B/C/D 离线对照 `python -m src.services.decision_experiment_service`：同一快照、同一回测行比较旧/新提示词 × 旧/新决策层，校准作为独立变量；输出买入成功率、净收益、错误买入率、卖出避免损失、卖早率、观望错失率、期望与回撤、覆盖率、数据不足率、配对翻转与按月分折稳定性；B/D 组用 `--regenerate` 在同一快照上重跑并缓存。
- [新功能] 盘中提醒分钟级回测 `python -m src.services.intraday_signal_backtest`：入场取提醒（含推送延迟）之后第一根K线开盘，计佣金、滑点与价差，同根K线触及止损和目标标为歧义，缺K线不算对；按触价/收线、实际推送/只记录候选、退出类型分组，输出胜率、期望、假突破率、15/30/60 分钟收益、避免损失、卖早率、推送成功率与延迟、重复率。
- [新功能] 盘中 5 分钟K线归档（`INTRADAY_BAR_ARCHIVE_DIR`，默认 `data/intraday_bars`，留空关闭）：从现在开始积累分钟级回测样本；信号账本记录推送耗时 `details.dispatch_latency_s`。
- [文档] 新增 `docs/decision-experiments.md`（开关、决策层规则、提示词要点、校准开启条件、两个离线工具的口径与安全开启步骤），`docs/full-guide.md` / `docs/full-guide_EN.md` 与 `docs/signal-ledger.md` 增加链接与字段说明。
- [测试] 新增 `tests/test_decision_layer_and_experiments.py`（决策规则、影子/应用两种模式、提示词开关、分钟级回测的成交/歧义/跳空/假突破/重试合并、K线归档、A/B/C/D 指标与重跑缓存）；测试环境把K线归档指向临时目录。
- [修复] 突破收线确认后若现价已跌回触发位下方，不再发可执行买点（改为黄色“确认（暂不买入）”、仅观察按钮）；触价提醒不再同时写“收线后再确认”和“可分批右侧介入”（`src/services/intraday_sentinel_service.py`）。
- [修复] 两次轮询之间跌穿保护线的识别改为只看上次检查之后新收线的 5 分钟K线（快照新增 `completed_regular_bar_extremes` / `last_completed_bar_high`），先前的日内低点不再遮住后来的新穿越；峰值同样只取新K线与刷新的当日高点（`src/core/us_intraday_metrics.py`）。
- [修复] 提醒按钮登记成交写入持仓表时带唯一 `trade_uid`（`tg:<事件号>:<动作>`），与成交在同一事务内去重；已入账但盯盘同步失败时不再释放按钮，再点一次只补做同步，不会重复记入（`bot/platforms/telegram_poller.py`、`src/services/position_tracker_service.py`）。
- [修复] 突破未确认、低吸失效拦截与异动诊断同股同轮只给一个主结论；冷却期是否放行新利空逐条检查同批新闻，不再只看第一条。
- [修复] 盯盘每轮分两组处理：持仓股先取价、判断并推送风险提醒，再取纯自选股行情，自选股的慢请求不再拖延持仓止损；报价时效按各组实际检查时刻计算（`src/services/intraday_sentinel_service.py`）。
- [修复] 分钟级回测：被过滤的候选保存与可执行提醒相同的止损/目标/触发状态；观察、落选候选、发送失败与实际执行分组统计（只有可执行且已送达算交易）；按交易日历裁掉盘后K线、只用已收线K线；离场前缺K线（`data_gap`）、数据在收盘前结束（`incomplete`）、缺展示价位（`missing_levels`）不计胜负；不足完整 30 分钟的假突破为未知；回撤更名为等名义本金累计百分点回撤（`src/services/intraday_signal_backtest.py`）。
- [修复] A/B/C/D 对照：与 A 组只在双方都可评价的共同样本上比较（含月度分折），样本数量不同不再产生虚假优势；按决策时持仓状态分别评分（已持仓下跌不再算“避免亏损”）；按 `decision_meta` 区分提示词版本，排除失败/空载荷/缺模型记录，已应用决策层的行取改写前结论；被拦下的校准候选等同无校准；重跑缓存绑定股票、日期、快照、模型、提示词与链路指纹（`src/services/decision_experiment_service.py`）。
- [修复] 新决策层：已确认离场在归一化后仍为卖出（顶层字段先改为与动作一致，归一化后再复核）；持仓价破止损但数据不可信时为“持仓风险待核验”而不是普通持有；加入入场时机判断（回踩区间内、区间上方无收线突破确认、跌破区间下沿）（`src/core/decision_engine.py`）。
- [修复] 买入禁令按市场条件独立记录（原判为观望时也记录，附解除条件），开启校准后也不能把它升级为买入（`src/analyzer.py`）。
- [测试] 新增 `tests/test_five_stage_review_regressions.py`，把 2026-12-29 独立复核的 14 条验收检查改为断言用例；本地安装 `requirements.txt` 中的 `exchange-calendars` 后全量复测。
- [修复] 分析时记录的买入禁令（如高开低走）随计划挂到盘中盯盘：盘后登记的只管下一交易日，生效期间突破需站上 VWAP 且已收线才给买入按钮，触价或 VWAP 未知只观察；没有禁令的计划不受影响。
- [修复] 当日止损后的“高位重新突破”例外（突破位高于原成本 1% 且高于止损成交价 2.5%）由规则提醒与异动诊断共用同一标记，提醒注明例外规则；其余情况当天仍不再追入。
- [修复] 跨账户“减半仓”等按钮卖出的各账户记录在同一数据库事务中写入，第二个账户失败时第一个账户一并回滚，重试按原持仓重新分配，不再出现 10 股卖成剩 4 股（`src/services/position_tracker_service.py`、`src/repositories/portfolio_repo.py`）。
- [修复] 交易计划的盈亏比与 `plan_invalid` 在所有盘后修正（入场区、止损）完成后按最终价位重算（`src/core/trade_plan.py`）。
- [修复] 突破收线复核只看触价那根K线的收盘：错过轮询时后来的收线不再冒充原触价的确认，记为未确认并注明“重新突破”；收线站上但现价在 VWAP 下方时分别说明收线与 VWAP；跨越上次检查时刻的K线内触及止损写“具体时间待核验”。
- [修复] 分钟级回测：送达后应有的第一根K线缺失计为 `data_gap`，不拿后面的K线冒充成交；持仓后某根K线跳空开盘越过止损或目标时按开盘价成交，不再记为歧义；止损触线预警与待核验止损按假设退出（`warning`）统计，可执行提醒称“按提醒模拟执行”；买入禁令下的入场、止损后重新突破的入场与未买入的“重新突破”各自单列为对照组（`src/services/intraday_signal_backtest.py`）。
- [修复] A/B/C/D 对照：先分出数据不足（`abstain` / `risk_check`）与持仓未知，再做买入/持有评分，未知仓位不再进入买入成功率；重跑失败的样本在额度内重试，之前的失败记录保留在缓存 `failed_attempts`（`src/services/decision_experiment_service.py`）。
- [修复] 新决策层（`DECISION_ENGINE=v2`）：持仓的有效止损取计划止损、持仓保护线与哨兵已上移保护线中的最高者，不再出现决策“加仓”而盘中同价“移动止盈退出”；动作改变时通知正文的持仓/空仓建议、摘要、操作理由、买入条件与仓位策略只从最终动作生成，模型原文存入 `decision_v2.original`。默认 `legacy` 行为不变。
- [测试] 新增 `tests/test_second_review_regressions.py`，覆盖 2026-12-29 第二轮复核 R1–R17，含真实 SQLite 触发器模拟第二账户写入失败、实际渲染的单股通知正文、从 5 分钟K线到回测的完整行情链路。
- [文档] `docs/decision-experiments.md`、`docs/signal-ledger.md` 补充有效止损来源、评分顺序、重跑重试、入场缺口与跳空口径，以及 `entry_guard` / `touch_bar` / `touch_timing` / `reentry_after_stopout` 字段。
- [修复] Telegram “减半仓 / 清仓”按钮：同一提醒的同一动作只要任一账户已入账就不再按剩余仓位重新拆分；成交已提交但读取最新仓位失败时回复“已记入卖出，最新仓位待刷新”且不释放按钮，再点一次只重新查询并同步盯盘，不再出现 10 股减半后剩 3 股（`src/services/position_tracker_service.py`、`bot/platforms/telegram_poller.py`）。
- [修复] 突破收线复核：行情里缺少触价那根 5 分钟K线（或没有逐根数据且已跳过不止一根）时，不再用后来那根的收盘确认原触价，改为“突破收线待核验”只观察（`touch_bar_verified=false`）；触价那根正常到达时的收线确认不变。
- [修复] 当日止损后的高位重新突破例外改为按保存的止损成本与离场价、对当前突破位重算：同日重新分析把突破位降到原成本 1% 以内时不再沿用旧例外；规则提醒、异动诊断的可选动作与对照组读同一个结果，1% / 2.5% 门槛不变。
- [修复] 受买入禁令约束、只观察的突破触价提醒不再同时写“分批介入”和建议仓位，只保留急拉幅度等事实。
- [修复] 信号账本的盘中提醒时刻改为该股实际判断完成的时刻，另存本轮开始时刻（`round_started_et`）与 `timing_basis`；分钟回测的提醒时刻不早于所用行情那根K线的开始，旧记录无判断时刻时标 `timing_uncertain` 并按组计数，修复持仓组耗时跨过 5 分钟边界时落选候选用判断前开盘价模拟（+1.961% 实为 −4.854%）的前视偏差（`src/services/intraday_sentinel_service.py`、`src/services/intraday_signal_backtest.py`）。
- [修复] 对照组元数据（`entry_guard`、`reentry_after_stopout`）统一写入所有入场类事件，止损后重新入场的收线确认、禁令下的回踩与落选候选不再混入普通组。
- [修复] 流水线读取哨兵保护线时按持仓周期判断：清仓后重新建仓不再继承旧周期上移过的保护线（V2 曾因此对新仓给出退出），同一持仓周期内的保护线不降低。
- [修复] 新决策层（`DECISION_ENGINE=v2`）按动作语义判断是否改写正文：模型“减仓”升级为止损离场、普通观望变为数据不足时，通知正文同样改写；决策记录新增盈亏比计算依据（`reward_risk_stop` 等，只记录）。
- [改进] 移动止盈的峰值来自跨越上次检查时刻、且不高于上次已见最高价的K线时，提醒注明“具体时间待核验”并记录证据（`peak_timing`），上移算法不变。
- [测试] 新增 `tests/test_third_review_regressions.py`，覆盖 2026-12-29 第三轮复核 T1–T11 及相邻正例（正常收线确认、高位重新突破例外、正常跨账户拆分、同一持仓周期保护线）。
- [修复] 盯盘本轮耗时改为从取本轮时刻的那一刻起算，宏观请求与持仓核对的耗时也计入逐股判断时刻，修复宏观请求耗时 12 秒时落选候选提前一根K线入场（−4.854% 被算成 +1.961%）；账本新增 `timing_clock`、`tail_bar_is_partial`，分钟回测对已收线行情以K线结束时刻为下限，计时起点不全的记录标为时点不可确定（`src/services/intraday_sentinel_service.py`、`src/services/intraday_signal_backtest.py`）。
- [修复] 没有逐根数据的行情源：突破收线复核先按最后一根已收线K线的开始时刻核对是否为触价那根，时间不符时记为待核验而不是确认买入，时间相符时照常确认（`details.touch_bar_evidence`）。
- [修复] 当日止损后的禁买不再写入“已发送”去重：同日重新分析把突破位提高到满足例外时，新买点不再被旧禁令拦截；突破位降低时仍禁止，真正发出过的同一提醒仍不重发。
- [修复] 分钟级回测命令在加载 `.env` 之后才确定缺省归档目录（与归档写入同一规则），只在 `.env` 里设置 `INTRADAY_BAR_ARCHIVE_DIR` 时不再读错目录；`--archive-dir` 显式指定仍优先。
- [改进] 分钟级回测各组新增时点可核验的主样本（`timing_verified`）与剔除数（`timing_uncertain_excluded`），全量口径保留；触价收盘缺失后的再突破单列为 `re_breakout_unverified_touch`，不与触价确认失败后的再突破混组。
- [测试] 新增 `tests/test_fourth_review_regressions.py`，覆盖 2026-12-29 第四轮复核 V1–V4、O1、O2 及相邻正例；`tests/test_third_review_regressions.py` 改为通过模块引用第二轮测试类，不再重复收集 8 项旧用例（该文件实际新增 24 项）。
- [测试] `tests/conftest.py` 把哨兵状态文件（`INTRADAY_WATCH_STATE_PATH`）也指向临时目录，并在每个用例前恢复被其他用例移除的隔离变量（`DATABASE_PATH`、`ENV_FILE`、`DATABASE_URL` 等），全量测试不再改写本地 `data/stock_analysis.db` 与 `data/.intraday_watch_state.json`，也不会退回读取开发者 `.env` 中的外部数据库。
- [修复] 突破收线复核有逐根数据时只按触价那一行判断：补回更早的K线、触价那根尚未收线时继续等待，不再用旧收盘提前确认买入（11:03 确认 11:00 突破、11:05 实际收 99.50 的反例）；触价那根正常收线时照常确认（`src/services/intraday_sentinel_service.py`）。
- [修复] 分钟K线归档按K线开始时刻合并而不是整份覆盖：稀疏响应不再抹掉已归档的K线，明确返回的修订覆盖旧值；同一时刻多行保留最后一行，归档写入、回测读取与实时解析同一规则，旧文件中的重复行读取时同样处理，多来源按不同时刻数选择且不混合（`src/core/us_intraday_metrics.py`、`src/services/intraday_signal_backtest.py`）。
- [改进] 止损清仓后满足重新入场例外、只因当日已发过突破买点被去重拦下的机会，不推送、只在账本记一条候选（`dedupe_blocked_reentry`，关联原提醒、止损与新计划），回测单列为 `dedupe_blocked` 组；入场开盘已越过止损或目标的歧义样本单独计数，判定不变。
- [测试] 新增 `tests/test_fifth_review_regressions.py`，覆盖 2026-12-29 第五轮复核 W1–W3、D1 与入场开盘越界观察及相邻正例；`tests/test_screener_monitor.py` 不再改写仓库 `data/screener_alerts.json`，写文件逻辑改在临时目录验证。
- [修复] 重新入场去重候选（`dedupe_blocked_reentry`）改为单一样本定义：只有止损前已送达的突破提醒留下的去重挡住了止损后新计划的首次可执行买点才记录。同一计划已推送后的后续轮询、受买入禁令只能观察的触价或 VWAP 未知、去重标记在止损后被改写的情况不再计入；首次真正合格的那一轮才占用名额；止损前提醒没有送达回执的单列为 `dedupe_blocked_undelivered`。推送频率与买卖条件不变（`src/services/intraday_sentinel_service.py`、`src/services/intraday_signal_backtest.py`）。
- [修复] 分钟K线归档：已有文件读取失败时保持原文件、本次不写，不再用本次响应整份覆盖历史；空文件按新文件处理（`src/core/us_intraday_metrics.py`）。
- [测试] 新增 `tests/test_sixth_review_regressions.py`，覆盖 2026-12-29 第六轮复核 X1–X4 及相邻正例。
- [修复] 清仓后补同步不再丢失止损依据：按钮卖出已入账但回读持仓失败时，入账返回的前成本与成交价随待同步标记保存，补同步确认空仓后才使用；同一笔清仓的多次同步只补全缺失证据，不改止损时刻、送达回执和去重标记。修复补同步后原成本 100 被清空、100.50 出现买入按钮，以及已推送的买点在补同步后被记成错失机会（`bot/platforms/telegram_poller.py`、`src/services/intraday_sentinel_service.py`）。
- [修复] 同日重新建仓后的第二次止损独立记录（按持仓周期判断），成交价未知时保持未知，不再把第二笔成本与第一笔离场价拼在一起。
- [修复] 分钟级回测把按此前规则写入、或缺少止损时刻 / 去重标记 / 送达回执证据的重新入场候选单列为 `dedupe_blocked_legacy`并计数（`_reentry_candidates`），不再混入主对照组；候选新增样本规则版本 `candidate_rule`（`src/services/intraday_signal_backtest.py`）。
- [测试] 新增 `tests/test_seventh_review_regressions.py`，覆盖 2026-12-29 第七轮复核 Y1–Y3：回读失败后哨兵先对账再补同步、补同步早于哨兵、晚补同步、不补同步、高位重新入场、同日第二笔止损（成交回调 / 轮询 / 同成本重开）及旧候选排除。
- [修复] 新仓止损不再被旧仓去重压住：哨兵先看到空仓、再看到新开的仓时按持仓周期识别换仓，重置保护线与旧仓风险去重，新仓跌破保护线时照常推送正式止损；同一持仓的重复轮询仍去重，部分卖出不重置保护线（`src/services/intraday_sentinel_service.py`）。
- [修复] 上一笔持仓的“减半仓 / 清仓”按钮不再改动新开的仓位：按钮计划记下提醒时的持仓周期，周期已变化时拒绝执行并提示按实际成交登记；同一持仓（含跨账户）的按钮照常执行（`bot/platforms/telegram_poller.py`）。
- [修复] 按钮补同步按成交所属持仓周期与入账先后归属：旧仓清仓的迟到补同步不再覆盖较新的止损记录（修复补同步后成本 100 / 离场 94 覆盖第二笔 105.50 / 96、错误放行重新入场）；减半等部分卖出的成交价不再被当作离场价；卖出结果新增 `sold_position_epoch`，止损记录不再用成本差判断是否新清仓（`src/services/position_tracker_service.py`）。
- [测试] 新增 `tests/test_eighth_review_regressions.py`（临时 SQLite + 实际持仓服务），覆盖 2026-12-29 第八轮复核 Z1–Z4 及相邻正例。
- [修复] 止损归属无法确认时暂停当日重新入场例外，旧仓补同步不再将成本或离场价写进新仓。重新分析先发现清仓或换仓时同步更新止损记录和风险提醒去重。
- [修复] 盘中急诊与盘后卖出按钮绑定提醒时的持仓周期。已绑定的按钮在暂时无法核验当前持仓时不登记卖出，查询恢复后可重试。
- [测试] 新增 `tests/test_intraday_position_evidence.py`，通过临时 SQLite 覆盖缺失周期证据、跨仓补同步、重新分析与旧卖出按钮。
- [改进] 美股盘中回踩提醒分开展示观察与现行规则，说明阳线实体占比、MACD 负柱收缩、均线位置及两种量比。买卖条件、阈值、去重、推送频率和按钮不变。
- [新功能] [信号账本](signal-ledger.md#43-盘中回踩事件)为回踩提醒与盈亏比落选候选记录原分支、形态根、报价尾根、分源量能、跨收线标记与影子阶段。影子只记录，不参与推送决策。
- [新功能] [分钟回测](decision-experiments.md#61-查询回踩影子对照)新增逐源形态与 OHLC 核验，按角色和影子阶段列出可用与排除样本，并在原入场时刻对照仅保留确认组的少亏与错失。
- [修复] 分钟回测在重试送达行详情为空时，不再沿用失败尝试的时点、止损目标或证据，避免把不同尝试拼成一笔模拟交易。
- [修复] 回踩跨收线标记与行情解析使用相同的 5 分钟区间，尾根时间未对齐时也按所在区间的结束时刻判断，保留快照原始状态。
- [修复] 回踩归档核验排除晚于判断的快照，逐源标记目标根或前根 OHLC 无效的情况。归档覆盖按至少一源可比的事件计数，模拟收益独立统计。

## [3.11.0] - 2026-03-27
## [3.12.0] - 2026-04-01

### 发布亮点

- 📊 **回测页新增"次日验证"视图** — 可按股票与日期范围查看 AI 预测 vs 次日实际涨跌，复用历史分析与 1 日回测结果，快速验证分析准确率。
- 🔧 **LLM 接入体验简化** — 用户侧文案统一收口为"主模型 / 备选模型 / 模型渠道"，不再把 LiteLLM 当作普通用户必学概念，现有配置键保持兼容。
- 🐳 **Docker / WebUI 运行时稳态补强** — 修复系统设置保存后配置不生效、启动早期日志缺失、预构建静态资源复用等问题，降低容器化部署的运维摩擦。
- 🔒 **安全与并发稳定性同步增强** — Discord 入站 Webhook 补齐 Ed25519 验签，修复并发执行时共享状态未加锁、单股推送模式通知并发复用等问题。
- 🖥️ **桌面端与定时任务细节打磨** — Windows 安装器支持自选安装目录，内置定时调度器感知运行中 SCHEDULE_TIME 变更，断点续传改按市场时区判断。
- 🔎 **Web 自动补全 Enter 提交语义修正** — 股票自动补全在搜索命中候选时不再默认高亮第一项；候选列表展开但用户尚未用方向键或鼠标明确选中时，按 Enter 会继续提交原始输入，避免手动输入被第一条候选静默覆盖。
- 🌍 **补齐 `REPORT_LANGUAGE` 启动解析与历史展示本地化边界** — `Config` 在启动时继续遵循“真实环境变量优先、`.env` 兜底”的既有语义，并在两者冲突时输出显式告警，减少 `REPORT_LANGUAGE` 来源不清带来的误判；同时 `/api/v1/history/{id}` 英文详情响应会同步本地化 `sentiment_label`，历史 Markdown 也会正确识别英文 `bias_status` 的风险等级 emoji，避免出现 `乐观` 或 `🚨Safe` 这类中英混排/误报展示。
- 📰 **Tavily 时效新闻检索发布时间映射修复**（#782）— Tavily 在股票新闻和严格时效的情报维度中现在会显式使用 `topic="news"`，并兼容 `published_date` / `publishedDate` 两种发布时间字段；修复了 Tavily 明明返回结果却在后续硬过滤阶段被全部记为 `drop_unknown` 丢弃的问题，同时将机构分析、业绩预期、行业分析等分析型维度恢复为宽源搜索，不再被统一压缩成新闻模式。

### 新功能

- 📊 **回测页新增"次日验证 / 1 日窗口"视图** — 可按股票代码与分析日期范围查看 AI 预测、次日实际涨跌及筛选区间准确率，复用历史分析与 1 日回测结果实现。
- 🏷️ **Web 设置页新增版本信息卡片** — `apps/dsa-web` 现在会在构建时注入前端包版本与构建时间，系统设置页新增只读"版本信息"区块，展示 `WebUI 版本 / 构建标识 / 构建时间`；当 `package.json` 仍为占位版本 `0.0.0` 时，会自动回退为构建标识，方便 Docker 重建后快速确认当前静态资源是否已经生效。
- 🪟 **Windows 桌面安装器支持自选安装目录** — 安装器改为支持在安装向导中自定义安装目录，安装到非默认盘符后仍沿用现有打包态目录逻辑在安装目录旁读写 `.env`、`data/stock_analysis.db` 和 `logs/desktop.log`，同时保留 `win-unpacked` 免安装分发方式。安装器仅支持当前用户安装、已禁用管理员提权（`allowElevation: false`），并通过 NSIS `.onVerifyInstDir` 阻止选择系统保护目录。

### 改进

- 🔎 **SerpAPI 正文补抓范围收敛** — 自然搜索结果不再逐条同步抓取网页正文；现在仅对极少数高位且摘要明显不足的结果，在更短超时预算内做延迟补抓，并优先复用 SerpAPI 已返回的结构化摘要，降低搜索链路尾延迟与慢站点放大风险。
- 🤖 **LLM 接入体验简化** — 面向用户的 AI 模型接入文案已统一收口为"主模型 / Agent 主模型 / 备选模型 / 模型渠道 / 高级模型路由配置"；Web 设置页、配置元数据、校验提示与中英文文档不再把 LiteLLM 当作普通用户默认必学概念，现有 `LITELLM_*` / `LLM_CHANNELS` 配置键仍保持兼容。
### 文档

- 新增云服务器 Web 界面部署与访问教程 (Fixes #686)

### 修复

- 🚀 **启动早期失败时暴露真实根因** — `python main.py` 现在通过 stderr 暴露真实根因，bootstrap 阶段不再向硬编码 `logs/` 目录写入文件日志，文件日志推迟到 `config.log_dir` 可用后创建，避免健康启动在非预期路径残留日志文件。
- 🐳 **Docker WebUI 运行时优先复用预构建静态资源** — `prepare_webui_frontend_assets()` 现在会先检查镜像内已有的 `static/index.html` 是否可直接复用；当容器运行时不包含 `apps/dsa-web` 源码目录且未安装 `npm` 时，也不会误报"未找到前端项目，无法自动构建"，从而恢复 Docker 部署后的 WebUI 打开能力。
- 🐳 **Docker WebUI 系统设置保存后配置生效** — Docker 场景下 WebUI 保存 `STOCK_LIST`、`SCHEDULE_ENABLED`、`SCHEDULE_TIME`、`SCHEDULE_RUN_IMMEDIATELY`、`RUN_IMMEDIATELY` 后，`Config` 会优先读取持久化 `.env` 中的新值，避免被容器创建时注入的旧环境变量覆盖。
- 📈 **市场复盘 LLM max_tokens 提升** — 市场复盘生成链路将 LLM `max_tokens` 从 `2048` 提升到 `8192`，降低长复盘输出因 `MAX_TOKENS` 提前截断导致内容未完成的概率。
- ⏰ **内置定时调度器感知 SCHEDULE_TIME 运行时变更** — 调度器现在会在运行中感知 WebUI 保存后的 `SCHEDULE_TIME` 变化，并在下一轮检查时重绑 daily job。
- 🪟 **Windows Release 渠道编辑器保留 MiniMax 模型前缀** — 渠道模式下填写 `minimax/<模型名>` 时，后端归一化与 Web 设置页运行时模型列表都会保留该值原样，不再误改写成 `openai/minimax/<模型名>`。
- 🤖 **Discord 入站 Webhook 补齐 Ed25519 验签** — `DiscordPlatform` 现在会基于 `X-Signature-Ed25519`、`X-Signature-Timestamp` 和原始请求体校验 Discord Interaction 签名；缺失签名头、公钥格式非法或签名不匹配时直接拒绝请求，同时对 timestamp 做 ±5 分钟时效窗口校验以防御重放攻击。
- ⚙️ **STOCK_GROUP_N / EMAIL_GROUP_N 配置关系明确化** — 明确与 `STOCK_LIST` 的关系，并在配置校验中对超出 `STOCK_LIST` 的邮件分组给出 warning。
- 🗓️ **断点续传改按市场时区和交易日历判断**（fixes #880）— 股票数据存在性检查不再直接使用服务器自然日，而是按 A 股 / 港股 / 美股各自市场时区解析"最新可复用交易日"。
- 📨 **单股推送模式不再并发复用共享通知实例** — `StockAnalysisPipeline.run()` 现在会保留个股分析并发，但把 `SINGLE_STOCK_NOTIFY=true` 下的即时通知挪到结果收集侧串行发送。
- 🔇 **实时行情降级提示收口为单次告警** — 分析主流程获取股票名称时不再提前触发一次实时行情查询，只有在全部数据源都不可用时才提示已降级为历史收盘价继续分析。
- 🔍 **A 股中文资讯搜索恢复中文优先** — `search_stock_news()` 现在会在首个 provider 主要返回英文资讯时继续尝试后续引擎，并将同批结果中的中文资讯排到前面。
- 🔒 **并发执行时共享状态补齐统一加锁** — 修复并发执行时共享状态缺少统一加锁的问题，避免多线程场景下的数据竞争。

### 测试

- 🧪 **UI 治理与关键路径回归补强** — 补充 `SidebarNav`、`ChatPage`、`BacktestPage` 等组件测试，并新增 UI governance 守卫，持续防止交互元素重新引入原生 `title` 属性或旧 `input-terminal` 样式回流。同步更新 smoke / markdown drawer 相关验证，覆盖主题升级后的关键主链路。

- [修复] 🐳 **Docker WebUI 运行时优先复用预构建静态资源** — `prepare_webui_frontend_assets()` 现在会先检查镜像内已有的 `static/index.html` 是否可直接复用；当容器运行时不包含 `apps/dsa-web` 源码目录且未安装 `npm` 时，也不会误报“未找到前端项目，无法自动构建”，从而恢复 Docker 部署后的 WebUI 打开能力。
- [改进] 🔎 **SerpAPI 正文补抓范围收敛** — 自然搜索结果不再逐条同步抓取网页正文；现在仅对极少数高位且摘要明显不足的结果，在更短超时预算内做延迟补抓，并优先复用 SerpAPI 已返回的结构化摘要，降低搜索链路尾延迟与慢站点放大风险。
- 🧪 **补充设置页版本信息回归测试** — 新增 Web 设置页版本信息渲染断言，并覆盖占位版本 `0.0.0` 自动回退为构建标识的逻辑。
### 修复

- 🐳 **Docker WebUI 运行时优先复用预构建静态资源** — `prepare_webui_frontend_assets()` 现在会先检查镜像内已有的 `static/index.html` 是否可直接复用；当容器运行时不包含 `apps/dsa-web` 源码目录且未安装 `npm` 时，也不会误报“未找到前端项目，无法自动构建”，从而恢复 Docker 部署后的 WebUI 打开能力。
- [修复] 市场复盘生成链路将 LLM `max_tokens` 从 `2048` 提升到 `8192`，降低长复盘输出因 `MAX_TOKENS` 提前截断导致内容未完成的概率。

## [3.11.0] - 2026-03-27

### 发布亮点

- 🎨 **Web 工作台完成一轮 UI 统一与双主题升级** — 首页、问股、回测、持仓和设置页进一步收口到统一设计 token、输入表面和状态表达；新增完整浅色主题，并支持浅色 / 深色一键切换与持久化保存。
- 🤖 **Bot / Agent 能力重新补回主分支** — 恢复 `/history`、`/strategies`、`/research` 等命令，`/ask` 继续支持多股对比与组合视角；Deep Research、事件监控与 schedule 轮询链路重新接回主线能力。
- 🔒 **安全性与运行稳态同步补强** — 修复 `X-Forwarded-For` 限流绕过风险，恢复 LiteLLM 官方 PyPI 安装路径，Tushare 初始化不再依赖本地 SDK，降低 Docker、桌面打包和环境重建时的脆弱点。
- 🖥️ **日常使用细节继续打磨** — 修复首页港股自动补全提交、登录页首屏主题闪烁、历史长股票名重叠，以及 Telegram Markdown 解析失败时整条通知发送中断等问题。

### 新功能

- 🎨 **全新浅色主题与双主题切换上线** — Web 工作台新增完整浅色主题，并支持在侧边栏中一键切换浅色 / 深色模式；主题选择会持久化保存，刷新页面后仍保持当前偏好。此次升级不是局部配色微调，而是对卡片层级、边界对比、输入表面、状态提示和页面背景做了一整套 light theme 重绘。
- 🤖 **补回主分支缺失的 Agent / Bot 能力** — `#648` / `#649` 已重新补回 `main`：Bot 恢复 `/history`、`/strategies`、`/research`，`/ask` 保留多股对比与组合视角；Deep Research 与 Event Monitor 的配置重新在 Web 设置页可见并可编辑，schedule 模式也重新接入事件告警轮询。

### 改进

- 🖥️ **核心页面统一到同一套工作台视觉语言** — `Home / Chat / Backtest / Portfolio / Settings` 进一步收口到共享设计 token、`input-surface` 输入体系、空态/错误态表达和抽屉遮罩语义，减少页面之间的视觉割裂与局部私有样式漂移。
- 💬 **问股交互可达性与反馈增强** — 问股页补强了会话导出、通知发送、消息复制、历史删除与追问上下文提示；AI 回复操作不再过度依赖 hover，触屏设备和小屏场景下也能直接触达关键按钮。
- 📊 **回测与持仓页表面和状态表达继续标准化** — 回测页筛选控件、布尔状态、结果表格与汇总卡片统一到共享输入/状态原语；持仓页的导入反馈、汇率刷新提示、空态与警示信息进一步归口到共享组件，减少页面级重复实现。
- 🧭 **导航与页面壳层协同优化** — 侧边栏主题切换、问股完成角标、移动端抽屉遮罩和主内容滚动契约进一步统一，首页、问股和回测在桌面端与移动端的切页体验更稳定。

### 测试

- 🧪 **UI 治理与关键路径回归补强** — 补充 `SidebarNav`、`ChatPage`、`BacktestPage` 等组件测试，并新增 UI governance 守卫，持续防止交互元素重新引入原生 `title` 属性或旧 `input-terminal` 样式回流。同步更新 smoke / markdown drawer 相关验证，覆盖主题升级后的关键主链路。

### 修复

- 🌗 **Web 首屏默认主题预设为深色** — `apps/dsa-web/index.html` 现在会在 React 挂载前读取本地保存的主题偏好；若没有已保存值，则立即给 `<html>` 预设 `dark` 并同步 `color-scheme`，避免首页和登录页首屏先闪出浅色主题。
- 🔐 **登录页独立主题层收口** — 登录页输入框、标签、切换按钮和按钮文案现在使用独立的 `--login-*` 视觉 token，不再继承全局浅/深主题文字色；即使浏览器缓存了浅色主题，登录页仍保持稳定的深色视觉与青色密码输入表现，避免密码圆点和文案落成黑色。
- 🖥️ **首页港股代码输入修复** — Web 首页分析输入框现在可正确接受港股代码与自动完成选中的港股项，补齐 `00700.HK` / `HK00700` 等格式识别，避免提交时误报“请输入有效的股票代码或股票名称”。
- 🔒 **认证限流 X-Forwarded-For 取值修复（CWE-345）**（#841 / #842）— `get_client_ip()` 从取 `X-Forwarded-For` 最左值改为最右值，防止攻击者通过伪造首部旋转限流桶绕过暴力破解保护；仅影响 `TRUST_X_FORWARDED_FOR=true` 且单层可信反向代理的部署场景，多级代理环境需按部署文档评估配置。
- 📦 **恢复 LiteLLM 官方 PyPI 安装并锁定安全上限** — `requirements.txt` 重新使用 `pip install litellm` 的官方 PyPI 安装路径，并在保留历史最低要求 `>=1.80.10` 的同时增加 `<1.82.7` 的安全上限，避免误装已被移除的 `1.82.7` / `1.82.8` 风险版本；Windows 桌面打包脚本也同步回退到标准 `pip install -r requirements.txt` 链路，减少特殊下载分支带来的维护成本。
- 📨 **Telegram Markdown 解析失败回退纯文本**（fixes #850）— `src/notification_sender/telegram_sender.py` 现在会在 Telegram 返回 `HTTP 400` 且包含 `can't parse entities` / Markdown 解析错误时，自动去掉 `parse_mode` 后重试纯文本发送，避免 `*ST` 等正文内容直接导致整条通知失败。
- 🔢 **A 股同码实时行情保留交易所提示**（fixes #852）— `DataFetcherManager` 与 `TushareFetcher` 现在会保留 `SZ000001` / `000001.SZ` 这类显式沪深提示，旧版 Tushare 实时行情降级分支不再把深市 `000001` 误判成 `sh000001` 上证指数。
- 🎯 **多 Agent 次优买点不再盲目复制理想买点**（fixes #851）— 当多智能体结果缺少独立 `secondary_buy` 时，仪表盘现在优先展示 `N/A` 而不是把 fallback 值硬拷贝成与 `ideal_buy` 完全相同，减少误导性的双买点展示。
- 🧩 **Tushare 初始化不再强依赖本地 SDK 包** — `TushareFetcher` 现在直接使用内置 HTTP client 访问 Tushare Pro，不再在启动阶段先 `import tushare` 才能初始化；修复了 Docker、桌面打包或环境重建后因缺少 `tushare` 包而提前报 `No module named 'tushare'` 的问题，并补充对应回归测试。
- ⚙️ **`daily_analysis` 工作流补齐 `DEEPSEEK_API_KEY` 映射** — GitHub Actions 每日分析工作流现在会正确透传 `DEEPSEEK_API_KEY`，避免云端任务配置了密钥却在运行时拿不到对应环境变量。
- 🖥️ **历史列表过长股票名称截断与悬停展示**（fixes #815）— 历史列表中过长的股票名称, 现在会按字符类型自动截断（英文15/中文8/混合10字符），默认显示截断结果，悬停时展示完整名称；解决 1920x1080 分辨率下股票名称与右侧状态标签文字重叠的问题。新增 `stockName.ts` 工具函数并补充对应测试。

### 文档

- 🧾 **README 捐赠入口更新为小红书二维码** — README 及中英文说明中的赞助入口更新为小红书二维码素材，保持展示口径一致。
### 修复

- 🧩 **Tushare 初始化不再强依赖本地 SDK 包** — `TushareFetcher` 现在直接使用内置 HTTP client 访问 Tushare Pro，不再在启动阶段先 `import tushare` 才能初始化；修复了 Docker、桌面打包或环境重建后因缺少 `tushare` 包而提前报 `No module named 'tushare'` 的问题，并补充对应回归测试。

## [3.10.1] - 2026-03-24

### 新功能

- 🔔 **Web 端分析推送通知开关**（#808）— 首页分析按钮旁新增「推送通知」复选框，默认勾选；取消勾选时本次分析不发送 Telegram/企业微信等推送。API `POST /api/v1/analysis/analyze` 新增 `notify` 字段（`bool`，默认 `true`），不传时行为与修改前一致，Bot 和定时任务不受影响。

### 改进

- 🖥️ **问股 / 回测页面布局与壳层协同优化** — 统一 Chat / Backtest 页面容器、共享 UI 状态和跟随问答交互路径，移除部分硬编码高度限制，让导航框架内的填充与滚动行为更连贯。
- 🎨 **全局视觉与共享组件继续收敛** — Light theme 引入动态 HSL 阴影体系，统一侧边栏激活态、告警组件对比度和聊天气泡样式，并把部分零散内联样式收口为语义化 CSS 变量，提升一致性与可维护性。

### 修复

- 🖼️ **系统设置智能导入文件选择恢复** — 修复了“系统设置 > 基础设置 > 智能导入”模块中 “选择图片 / 选择文件” 两个按钮点击无响应的问题。
- 🖥️ **移动端滚动与交互层级修复** — 解决主题切换菜单在移动端被主内容遮挡的 z-index 冲突，并恢复首页长报告场景下的正常纵向滚动，不影响其他页面现有滚动行为。
- 🧾 **Markdown 纯文本复制清洗增强** — 改进纯文本导出算法，复制分析报告时会更稳定地清除表格分隔符等 Markdown 痕迹，提升分享和归档内容的纯净度。
- 🧠 **Trading philosophy injection 覆盖 legacy + Agent 全链路**（#810）— `GeminiAnalyzer`、单 Agent 模式和 skill-aware Prompt 现在共享同一套策略注入状态；只有隐式回落到内置默认 `bull_trend` 时才保留旧的趋势型提示，显式策略选择或自定义默认 skill 不再被偷偷叠加 `MA5>MA10>MA20` 多头基线。
- 🛠️ **后端 CI 依赖安装链路稳态化**（#835）— 拆分 backend gate 阶段、为依赖安装增加重试，并把 CI 用的 `litellm` 安装来源调整为更稳定的 GitHub 源，降低依赖解析抖动导致的 backend gate 偶发失败。
- 🪟 **Windows 桌面发版构建恢复 LiteLLM 安装兼容性** — `scripts/build-backend.ps1` 现在会先过滤 `requirements.txt` 中的 LiteLLM GitHub 源包，再下载对应 tag 的 zipball 到本地移除上游可选 `enterprise/` 目录后安装，绕过 Windows runner 上 Poetry 构建 wheel 时把目录误当文件打包导致的失败；同时补上 `pip install` 退出码检查，避免依赖安装失败后只在后续 `python-multipart` 校验阶段才暴露成次生报错。

### 测试

- 🧪 **问股 / 回测 / 智能导入回归覆盖补齐** — 同步更新 E2E 冒烟期望，补充 `DashboardStateBlock`、Chat 页、智能导入文件选择与相关交互回归断言，确保近期 UI 调整后的关键路径仍可稳定通过。

## [3.10.0] - 2026-03-24

### 发布亮点

- 🔎 **自动补全与索引工具扩展到三市场** — 补全索引生成链路现在同时覆盖 A 股、港股、美股，配套新增 Tushare 股票列表抓取工具与更完整的静态索引数据，让首页搜索入口从“能用”走向“更全、更稳”。
- 🖥️ **Dashboard 与报告查看体验继续收口** — 首页 Dashboard 面板、状态边界、字体层级和完整报告表格密度完成一轮统一；报告详情也补齐了 Markdown/纯文本复制与更可靠的按钮交互，减少历史报告查看与分享时的摩擦。
- 🤖 **Agent skill 与市场语义边界更清晰** — skill bundle、默认策略、回测汇总语义和兼容接口进一步收敛；同时分析 Prompt 不再默认写死 A 股上下文，美股和港股分析也能按各自市场规则生成更贴切的内容。
- ⏰ **定时与桌面配置能力更贴近真实使用场景** — 桌面端支持 `.env` 导入导出；`python main.py --schedule --stocks ...` 也不再把启动时股票快照错误带入后续计划执行，定时任务会跟随最新保存的 `STOCK_LIST`。
### 新功能

- 💾 **桌面端 `.env` 备份/恢复入口**（#754）— 桌面模式下的系统设置页新增 `导出 .env` / `导入 .env` 按钮，可直接备份当前已保存配置，或把备份文件中的键值合并恢复到当前桌面端 `.env`；导入沿用现有 `config_version` 冲突保护与运行时重载链路，不改变现有桌面端便携模式路径。
- 📊 **Tushare 股票列表获取工具** — 新增 `scripts/fetch_tushare_stock_list.py`，支持从 Tushare Pro 获取 A股、港股、美股列表信息并保存为 CSV，配有分页读取、智能限流、错误处理和进度提示；新增对应使用文档 `docs/TUSHARE_STOCK_LIST_GUIDE.md`。
- 🔎 **索引生成脚本多市场支持** — `generate_index_from_csv.py` 重构为支持 Tushare 和 AkShare 双数据源，同时覆盖 A股、港股、美股三个市场；新增按市场分类的别名映射（A股、港股常见别名，美股常用股票英文缩写）；添加 `--source` 参数切换数据源、`--test` 参数验证模式；严格过滤美股 DUMMY 记录。
- 🔎 **索引生成脚本增强** — `generate_stock_index.py` 新增 `--test`/`-t` 测试模式和 `--verbose`/`-v` 详细输出模式，添加市场分布统计，优化 JSON 输出格式。
- 📋 **首页完整报告支持双模式复制** — 历史报告详情头部新增“复制 Markdown 源码”和“复制纯文本”工具按钮；前者保留原始 Markdown 结构，后者去除常见 Markdown 格式符号，方便分享、归档和跨报告比对。复制按钮文案会跟随 `REPORT_LANGUAGE` 保持中英文一致，避免英文报告页出现中文固定文案。
- 🧩 **个股分析页补齐关联板块展示**（#669）— A 股分析写路径现在会把 `belong_boards` 一次性写入 `fundamental_context` / `fundamental_snapshot`，结构化报告详情同步新增 `belong_boards` 与 `sector_rankings` 字段，Web 个股分析页首屏可直接展示所属板块及其是否命中当日板块涨跌榜；无数据时保持 fail-open 隐藏，不影响现有分析主流程。

### 改进

- 🖥️ **Dashboard 面板统一化（PR7-2）** — 新增 `DashboardPanelHeader` 和 `DashboardStateBlock` 作为历史、报告、资讯、任务和透明度等面板的通用组件；统一了各面板标题层级、加载/空态/错误态和 CSS 变量 token。
- 🖥️ **HomePage 状态边界收口（PR7-2）** — 引入 `useHomeDashboardState` hook，集中 `stockPoolStore` 状态选取逻辑，移除 `HomePage` 中重复的本地状态派生和回调定义。
- 🧭 **Agent skill 统一到单一配置语义** — Multi-Agent runtime、API、Web chat 和配置元数据统一围绕 `skill` 概念收敛；`/api/v1/agent/skills` 成为主发现入口，`AGENT_SKILL_*` 成为主配置面，内置 skill 元数据也开始声明默认启用、排序优先级、market regime tag 等信息，减少默认策略散落在代码里的隐式耦合。
- 🔎 **自动补全索引数据更新** — 重新生成 `stocks.index.json`，涵盖 A股、港股、美股三个市场，提升自动补全覆盖率。
- 🧾 **Dashboard 字体与完整报告表格密度微调** — 收敛首页侧栏、空状态、历史操作区的字体层级，并将完整 Markdown 报告表格 `th/td` 的内边距调整到更紧凑的 4-6px 区间，让信息密度与现有 Dashboard 视觉节奏更一致。

### 修复

- ⏰ **定时模式不再锁定启动时 CLI 股票快照** — `python main.py --schedule --stocks ...` 现在不会让后续计划执行沿用启动时的旧股票列表；定时任务每次触发前都会重新读取最新保存的 `STOCK_LIST`，确保 WebUI 或 `.env` 更新后的自选股配置能参与后续推送。
- 🌍 **LLM Prompt 按股票市场动态注入上下文** — 分析链路不再把市场规则写死成 A 股；系统 Prompt 会根据股票代码识别 A 股、港股或美股，并注入对应的角色描述与交易规则提示，减少跨市场分析出现口径错位或结论失真的问题。
- 🔎 **美股自动补全复用 ticker 去重** — `generate_index_from_csv.py` 在导入 Tushare `us_basic` CSV 时会先按 `ts_code` 折叠复用的美股 ticker，优先保留更可能仍在使用的记录，避免 `stocks.index.json` 出现重复 `canonicalCode` 后让 Web 自动补全展示历史名称或提交歧义代码。
- 🧾 **Web 报告详情复制交互稳定性修复**（#749）— `ReportDetails` 中“原始分析结果 / 分析快照”的复制按钮补齐可点击层级，避免被下方 JSON 内容覆盖；两个面板的复制提示也改为各自独立，不再出现复制一个后两个按钮同时显示“已复制”的误导反馈。
- 📊 **Agent skill 回测与兼容接口语义收敛** — `get_skill_backtest_summary` 现在要求显式传入 `skill_id`，缺失时返回明确校验提示；仓库尚未持久化真实 skill 级汇总时会返回明确的 unsupported/info 响应，并保留 `normalized` 与 `*_pct` 兼容字段，避免沿用 overall 指标误导 Agent 或用户。
- 🔧 **Skill 默认选择与兼容层行为加固** — `allowed-tools` 会继续仅作为 `SKILL.md` bundle 元数据保留，不再泄露到运行时工具选择；`/api/v1/agent/strategies` 恢复旧 payload 形状；显式传入 `skills: []` 时会清空陈旧上下文；当用户明确选择策略 skill 时不再偷偷叠加默认 bull-trend，而在 `AGENT_SKILLS` 为空时则统一只回落到单一主默认 skill。

### 测试

- 🧪 **Dashboard 组件测试覆盖率扩展（PR7-2）** — 新增 `ReportNews` 和 `TaskPanel` 测试；对 `HistoryList`、`ReportDetails`、`HomePage`、`useDashboardLifecycle` 和 `stockPoolStore` 增强了断言覆盖，包括删除回退、移动端抽屉和任务生命周期等场景。
- 🧪 **多市场索引生成测试补齐** — 新增 `tests/test_generate_index_from_csv.py`，覆盖 Tushare/AkShare 双数据源解析、多市场判断、美股 DUMMY 过滤与重复 ticker 去重等核心路径。
- 🧪 **关联板块写入与 API 契约回归** — 新增 `tests/test_pipeline_related_boards.py`，并补充分析历史与分析接口契约测试，确保 `belong_boards` / `sector_rankings` 只做增量扩展且保持 fail-open。
- 🧪 **定时模式股票列表语义回归测试** — 新增 `tests/test_main_schedule_mode.py`，覆盖定时模式忽略启动时 `--stocks` 快照、单次运行仍保留 CLI 股票覆盖的边界场景。

### 文档

- 📘 **新增 Tushare 股票列表工具文档** — 新增 `docs/TUSHARE_STOCK_LIST_GUIDE.md`，说明股票列表抓取工具的使用方法、数据格式和常见问题。
- 🌍 **补齐定时模式与关联板块的双语说明** — `docs/full-guide.md` / `docs/full-guide_EN.md` 现在明确说明 scheduled mode 会在每次执行前重新读取 `STOCK_LIST`，并同步补充个股关联板块展示能力说明，减少配置预期偏差。
- 🧭 **调整 Agent 术语兼容文案** — README、双语文档、设置页与问股界面继续以“策略”作为用户入口主称呼，同时补充 `skill` 作为内部统一命名，降低迁移期理解成本。

## [3.9.0] - 2026-03-20

### 发布亮点

- 🤖 **模型链路与报告语言更灵活** — Agent 现在可以通过 `AGENT_LITELLM_MODEL` 独立选择模型链路，普通分析与 Agent 报告也可通过 `REPORT_LANGUAGE=zh|en` 输出统一语言，减少“英文内容 + 中文壳子”这类混排问题，并允许团队分别权衡主分析与 Agent 的成本、速度和能力。
- 🔎 **首页分析体验完成一轮闭环优化** — 首页新增 A 股自动补全，支持代码、中文名、拼音和别名检索；同时 Dashboard 状态收口到统一 store，历史、报告、新闻与 Markdown 抽屉的交互更稳定，“Ask AI” 追问也会优先携带当前报告上下文。
- 💬 **通知与检索能力继续外扩** — 新增 Slack 一等通知渠道；SearXNG 在未配置自建实例时可以自动发现公共实例并按受控轮询降级；Tavily 时效新闻链路修复后，严格时效过滤不再错误丢光有效结果。
- 💼 **持仓与市场复盘链路更稳** — A 股 market review 可选接入 TickFlow 强化指数与涨跌统计；持仓账本写入改为串行化以缩小并发超卖窗口；汇率刷新入口和禁用态提示也更加清晰，减少用户误判。

### 新功能

- 🔎 **Web 股票自动补全 MVP** — 首页分析输入框新增本地索引驱动的自动补全，支持股票代码、中文名、拼音和别名匹配；选中候选后会提交 canonical code，并透传 `stock_name`、`original_query`、`selection_source` 到分析请求、任务状态和 SSE 事件；索引加载失败时自动退回旧输入模式，不阻断原有提交流程。同步补充了静态索引加载器、索引生成脚本和前后端契约测试。分阶段进行开发，第一阶段仅支持 A 股。
- 💬 **Slack 一等通知渠道** — 新增 Slack 原生通知支持，同时支持 Bot Token 和 Incoming Webhook 两种接入方式；同时配置时优先使用 Bot API，确保文本与图片发送到同一频道；Bot Token 模式支持图片上传（raw body POST，不使用 multipart）；新增 `SLACK_BOT_TOKEN`、`SLACK_CHANNEL_ID`、`SLACK_WEBHOOK_URL` 配置项，GitHub Actions 工作流同步补齐对应 Secrets 传递。
- 🌍 **报告输出语言可配置**（Issue #758）— 新增 `REPORT_LANGUAGE=zh|en`，默认 `zh`；语言设置会同步注入普通分析与 Agent Prompt，并覆盖 Markdown/Jinja 模板、通知 fallback、历史/API `report_language` 元数据及 Web 报告页固定文案，避免“英文内容 + 中文壳子”的混合输出。
- 🚀 **Agent 与普通分析模型解耦**（Issue #692）— 新增 `AGENT_LITELLM_MODEL`（留空继承 `LITELLM_MODEL`，无前缀按 `openai/<model>` 归一）；Agent 执行链路与 `/api/v1/agent/models` 的 `is_primary/is_fallback` 标记改为基于 Agent 实际模型链路；系统配置与启动期校验补齐 `AGENT_LITELLM_MODEL` 的 `unknown_model/missing_runtime_source` 检查；Web 设置页新增 Agent 主模型选择并与渠道模式运行时配置同步。
- 🔎 **SearXNG 公共实例自动发现与受控轮询**（#752）— 新增 `SEARXNG_PUBLIC_INSTANCES_ENABLED`，在未配置 `SEARXNG_BASE_URLS` 时默认从 `searx.space` 拉取公共实例列表，并按受控轮询顺序选择实例；同次请求内遇到超时、连接错误、HTTP 非 200 或无效 JSON 会自动切换到下一个实例。已配置自建实例的用户保持原有优先级与语义不变；`daily_analysis` GitHub Actions 工作流也已支持显式透传该开关并在启动日志中展示当前状态。
- 📈 **TickFlow market review enhancement** (#632) — 新增可选 `TICKFLOW_API_KEY`；配置后，A 股大盘复盘的主要指数行情优先尝试 TickFlow；若当前 TickFlow 套餐支持标的池查询，市场涨跌统计也会优先尝试 TickFlow。失败或权限不足时立即回退到现有 `AkShare / Tushare / efinance` 链路；板块涨跌榜回退顺序保持不变。接入层同时适配了真实 SDK 契约：主指数查询按单次请求上限分批拉取，并将 TickFlow 返回的比例型 `change_pct` / `amplitude` 统一转换为项目内部的百分比口径。

### 改进

- **Dashboard state slice and workspace closure** — moved Home / Dashboard state into `stockPoolStore`, consolidated history selection, report loading, task syncing, polling refresh, and markdown drawer handling under a single state slice.
- **Dashboard panel standardization** — kept the current dashboard layout contract stable while unifying history, report, news, and markdown presentation with shared tokens, standardized states, and bounded in-panel scrolling for the history list.
- **Dashboard-to-chat follow-up bridge** — routed “Ask AI” follow-ups through report-context hydration instead of direct cross-page state coupling, while keeping chat sends usable when enriched history context is still loading.
- 💼 **持仓账本并发写入串行化**（#742）— 持仓源事件写入/删除现在会在 SQLite 下先获取串行化写锁，减少并发卖出把超售流水写入账本的窗口；直接持仓写接口在锁竞争时返回 `409 portfolio_busy`，CSV 导入保持逐条提交并把 busy 计入 `failed_count`。
- 💱 **持仓页汇率手动刷新入口补齐**（#748）— Web `/portfolio` 页面现在会在“汇率状态”卡片中展示“刷新汇率”按钮，直接调用现有 `POST /api/v1/portfolio/fx/refresh` 接口；刷新后会仅重载快照与风险数据，并以内联摘要反馈“已更新 / 仍 stale / 刷新失败”的结果，减少用户对 `fxStale` 长时间停留的误解。

### 修复

- 🔎 **Web 自动补全 Enter 提交语义修正** — 股票自动补全在搜索命中候选时不再默认高亮第一项；候选列表展开但用户尚未用方向键或鼠标明确选中时，按 Enter 会继续提交原始输入，避免手动输入被第一条候选静默覆盖。
- 🌍 **补齐 `REPORT_LANGUAGE` 启动解析与历史展示本地化边界** — `Config` 在启动时继续遵循“真实环境变量优先、`.env` 兜底”的既有语义，并在两者冲突时输出显式告警，减少 `REPORT_LANGUAGE` 来源不清带来的误判；同时 `/api/v1/history/{id}` 英文详情响应会同步本地化 `sentiment_label`，历史 Markdown 也会正确识别英文 `bias_status` 的风险等级 emoji，避免出现 `乐观` 或 `🚨Safe` 这类中英混排/误报展示。
- 📰 **Tavily 时效新闻检索发布时间映射修复**（#782）— Tavily 在股票新闻和严格时效的情报维度中现在会显式使用 `topic="news"`，并兼容 `published_date` / `publishedDate` 两种发布时间字段；修复了 Tavily 明明返回结果却在后续硬过滤阶段被全部记为 `drop_unknown` 丢弃的问题，同时将机构分析、业绩预期、行业分析等分析型维度恢复为宽源搜索，不再被统一压缩成新闻模式。
- 💱 **持仓页汇率刷新禁用语义修正**（#772）— 当 `PORTFOLIO_FX_UPDATE_ENABLED=false` 时，`POST /api/v1/portfolio/fx/refresh` 现在会返回显式 `refresh_enabled=false` 与 `disabled_reason`，Web `/portfolio` 页面会明确提示“汇率在线刷新已被禁用”，不再误报“当前范围无可刷新的汇率对”。
- 🤖 **Agent timeout and config hardening** — `AGENT_ORCHESTRATOR_TIMEOUT_S` now also protects the legacy single-agent ReAct loop, parallel tool batches stop waiting once the remaining budget is exhausted, and invalid numeric `.env` values fall back to safe defaults with warnings instead of crashing startup.
- 🌐 **CORS wildcard + credentials compatibility** — `CORS_ALLOW_ALL=true` no longer combines `allow_origins=["*"]` with credentialed requests, avoiding browser-side cross-origin failures in demo/development setups.
- 🧭 **Unavailable Agent settings hidden from Web UI** — Deep Research / Event Monitor controls are now treated as compatibility-only metadata in the current branch and are removed from the Settings page to avoid exposing non-functional toggles.

### 文档

- 新增 Ollama 本地模型配置说明，同步更新 `README.md` 与 `docs/README_EN.md`（Fixes #690）
- 完善 Ollama 配置说明：`docs/full-guide.md` / `docs/full-guide_EN.md` 环境变量表与 Note 补充 `OLLAMA_API_BASE`，避免英文用户误以为 Ollama 不能作为独立配置入口；合并重复的 `OLLAMA_API_BASE` 条目为单一条目
- 明确文档同步治理边界：补充 `README.md`、专题文档、双语文档与交付说明之间的默认同步规则，减少后续文档漂移

## [3.8.0] - 2026-03-17

### 发布亮点

- 🎨 **Web 界面完成一轮骨架升级** — 新的 App Shell、侧边导航、主题能力、登录与系统设置流程已经串成统一体验，桌面端加载背景也完成对齐。
- 📈 **分析上下文继续补强** — 美股新增社交舆情情报，A 股补齐财报与分红结构化上下文，Tushare 新接入筹码分布和行业板块涨跌数据。
- 🔒 **运行稳定性与配置兼容性提升** — 退出登录会立即让旧会话失效，定时启动兼容旧配置，运行中的 `MAX_WORKERS` 调整和新闻时效窗口反馈更清晰。
- 💼 **持仓纠错链路更完整** — 超售会被前置拦截，错误交易/资金流水/公司行为可以直接删除回滚，便于修复脏数据。

### 新功能

- 📱 **美股社交舆情情报** — 新增 Reddit / X / Polymarket 社交媒体情绪数据源，为美股分析提供实时社交热度、情绪评分和提及量等补充指标；完全可选，仅在配置 `SOCIAL_SENTIMENT_API_KEY` 后对美股生效。
- 📊 **A 股财报与分红结构化增强**（Issue #710）— `fundamental_context.earnings.data` 新增 `financial_report` 与 `dividend` 字段；分红统一按“仅现金分红、税前口径”计算，并补充 `ttm_cash_dividend_per_share` 与 `ttm_dividend_yield_pct`；分析/历史 API 的 `details` 追加 `financial_report`、`dividend_metrics` 可选字段，保持 fail-open 与向后兼容。
- 🔍 **接入 Tushare 筹码与行业板块接口** — 新增筹码分布、行业板块涨跌数据获取能力，并统一纳入配置化数据源优先级；默认按上海时间区分盘中/盘后交易日取数，优先使用 Tushare 同花顺接口，必要时降级到东财。
- 🧱 **Web UI 基础骨架升级** — 重建共享设计令牌与通用组件，新增 App Shell、Theme Provider、侧边导航，并同步调整 Electron 加载背景，为 Web / Desktop 的统一体验打底。
- 🔐 **登录与系统设置流程重做** — 重构 Login、Settings 与 Auth 管理流程，补上显式的认证 setup-state 处理，并让 Web 端与运行时认证配置 API 行为对齐。
- 🧪 **前端回归与冒烟覆盖补强** — 新增并扩展登录、首页、聊天、移动端 Shell、设置页、回测入口等关键路径的组件测试与 Playwright smoke coverage。

### 变更

- 🧭 **页面接入新 Shell 布局契约** — Home、Chat、Settings、Backtest 已统一接入新的页面容器、抽屉和滚动约定，降低 UI 迁移期间的页面行为不一致。
- 💾 **设置页状态同步更稳** — 优化草稿保留、直接保存同步与冲突处理，减少模块级保存后前后端配置状态不一致的问题。
- 🎭 **登录页视觉基线回归** — 登录页恢复到既有 `006` 分支的视觉基线，同时保留新的认证状态逻辑和统一表单交互模型。
- 🏛️ **AI 协作治理资产加固** — 收敛并加强 `AGENTS.md`、`CLAUDE.md`、Copilot 指令和校验脚本的一致性约束，降低治理资产长期漂移风险。

### Added

- **Web UI foundation refresh** — rebuilt shared design tokens and common primitives, introduced the app shell, theme provider, sidebar navigation, and Electron loading background alignment for the upgraded desktop/web experience
- **Settings and auth workflow overhaul** — rebuilt the Login, Settings, and Auth management flows, added explicit auth setup-state handling, and aligned the Web UI with the runtime auth configuration APIs
- **UI regression coverage and smoke checks** — expanded targeted frontend tests and added Playwright smoke coverage for login, home, chat, mobile shell, settings, and backtest entry flows

### Changed

- **Shell-driven page integration** — aligned Home, Chat, Settings, and Backtest with the new shell layout contract so routing, drawer behavior, and page-level scrolling are consistent during the UI migration
- **Settings state consistency** — refined draft preservation, direct-save synchronization, and conflict handling so module-level saves no longer leave the page out of sync with backend config state
- **Login visual baseline** — restored the login page visual treatment to the established `006` branch baseline while keeping the newer auth-state logic and unified form interaction model

### 修复

- ⏰ **定时启动立即执行兼容旧配置**（Issue #726）— `SCHEDULE_RUN_IMMEDIATELY` 未设置时会回退读取 `RUN_IMMEDIATELY`，修复升级后旧 `.env` 在定时模式下的兼容性问题；同时澄清 `.env.example` / README 中两个配置项的适用范围，并注明 Outlook / Exchange 强制 OAuth2 暂不支持。
- 🧵 **运行期 `MAX_WORKERS` 配置生效与可解释性增强**（#633）— 修复异步分析队列未按 `MAX_WORKERS` 同步的问题；新增任务队列并发 in-place 同步机制（空闲即时生效、繁忙延后），并在设置保存反馈与运行日志中明确输出 `profile/max/effective`，减少“参数未生效”误解。
- 🧵 **桌面端配置生效与可解释性增强**（#633）— 修复异步分析队列未按 `MAX_WORKERS` 配置同步的问题；新增任务队列并发 in-place 同步机制（空闲即时生效、繁忙延后）。同时补强新闻窗口解释：保持 `effective_days = min(profile_days, NEWS_MAX_AGE_DAYS)` 语义不变，并在设置保存反馈与运行日志中明确输出 profile/max/effective，减少"参数未生效"误解。
- 🔐 **退出登录立即失效现有会话** — `POST /api/v1/auth/logout` 现在会轮换 session secret，避免旧 cookie 在退出后仍可继续访问受保护接口；同浏览器标签页和并发页面会被同步登出。认证开启时，该接口也不再属于匿名白名单，未登录请求会返回 `401`，避免匿名请求触发全局 session 失效。
- 🧮 **Tushare 板块/筹码调用限流与跨日缓存修复** — 新增的 `trade_cal`、行业板块排行、筹码分布链路统一接入 `_check_rate_limit()`；交易日历缓存改为按自然日刷新，避免服务跨天运行后继续沿用旧交易日判断取数日期。
- 💼 **持仓超售拦截与错误流水恢复**（#718）— `POST /api/v1/portfolio/trades` 现在会在写入前校验可卖数量，超售返回 `409 portfolio_oversell`；持仓页新增交易 / 资金流水 / 公司行为删除能力，删除后会同步失效仓位缓存与未来快照，便于从错误流水中直接恢复。
- 📧 **邮件中文发件人名编码**（#708）— 邮件通知现在会对包含中文的 `EMAIL_SENDER_NAME` 自动做 RFC 2047 编码，并在异常路径补充 SMTP 连接清理，修复 GitHub Actions / QQ SMTP 下 `'ascii' codec can't encode characters` 导致的发送失败。
- 🐛 **港股 Agent 实时行情去重与快速路由** — 统一 `HK01810` / `1810.HK` / `01810` 等港股代码归一规则；港股实时行情改为直接走单次 `akshare_hk` 路径，避免按 A 股 source priority 重复触发同一失败接口；Agent 运行期对显式 `retriable=false` 的工具失败增加短路缓存，减少同轮分析中的重复失败调用。
- 📰 **新闻时效硬过滤与策略分窗**（#697）— 新增 `NEWS_STRATEGY_PROFILE`（`ultra_short/short/medium/long`）并与 `NEWS_MAX_AGE_DAYS` 统一计算有效窗口；搜索结果在返回后执行发布时间硬过滤（时间未知剔除、超窗剔除、未来仅容忍 1 天），并在历史 fallback 链路追加相同约束，避免旧闻再次进入“最新动态/风险警报”。

### 文档

- ☁️ **新增云服务器 Web 界面部署与访问教程**（Fixes #686）— 补充从云端部署到外部访问的落地说明，降低远程自托管门槛。
- 🌍 **补齐英文文档索引与协作文档** — 新增英文文档索引、贡献指南、Bot 命令文档，并补充中英双语 issue / PR 模板，方便中英文协作与外部贡献者理解项目入口。
- 🏷️ **本地化 README 补充 Trendshift badge** — 在多语言 README 中同步补上新版能力入口标识，减少中英文说明面不一致。

## [3.7.0] - 2026-03-15

### 新功能

- 💼 **持仓管理 P0 全功能上线**（#677，对应 Issue #627）
  - **核心账本与快照闭环**：新增账户、交易、现金流水、企业行为、持仓缓存、每日快照等核心数据模型与 API 端点；支持 FIFO / AVG 双成本法回放；同日事件顺序固定为 `现金 → 企业行为 → 交易`；持仓快照写入采用原子事务。
  - **券商 CSV 导入**：支持华泰 / 中信 / 招商首批适配，含列名别名兼容；两阶段接口（解析预览 + 确认提交）；`trade_uid` 优先、key-field hash 兜底的幂等去重；前导零股票代码完整保留。
  - **组合风险报告**：集中度风险（Top Positions + A 股板块口径）、历史回撤监控（支持回填缺失快照）、止损接近预警；多币种统一换算 CNY 口径；汲取失败时回退最近成功汇率并标记 stale。
  - **Web 持仓页**（`/portfolio`）：组合总览、持仓明细、集中度饼图、风险摘要、全组合 / 单账户切换；手工录入交易 / 资金流水 / 企业行为；内嵌账户创建入口；CSV 解析 + 提交闭环与券商选择器。
  - **Agent 持仓工具**：新增 `get_portfolio_snapshot` 数据工具，默认紧凑摘要，可选持仓明细与风险数据。
  - **事件查询 API**：新增 `GET /portfolio/trades`、`GET /portfolio/cash-ledger`、`GET /portfolio/corporate-actions`，支持日期过滤与分页。
  - **可扩展 Parser Registry**：应用级共享注册，支持运行时注册新券商；新增 `GET /portfolio/imports/csv/brokers` 发现接口。

- 🎨 **前端设计系统与原子组件库**（#662）
  - 引入渐进式双主题架构（HSL 变量化设计令牌），清理历史 Legacy CSS；重构 Button / Card / Badge / Collapsible / Input / Select 等 20+ 核心组件；新增 `clsx` + `tailwind-merge` 类名合并工具；提升历史记录、LLM 配置等页面可读性。

- ⚡ **分析 API 异步契约与启动优化**（#656）
  - 规范 `POST /api/v1/analysis/analyze` 异步请求的返回契约；优化服务启动辅助逻辑；修复前端报告类型联合定义与后端响应对齐问题。

### 修复

- 🔔 **Discord 环境变量向后兼容**（#659）：运行时新增 `DISCORD_CHANNEL_ID` → `DISCORD_MAIN_CHANNEL_ID` 的 fallback 读取；历史配置用户无需修改即可恢复 Discord Bot 通知；全部相关文档与 `.env.example` 对齐。
- 🔧 **GitHub Actions Node 24 升级**（#665）：将所有 GitHub 官方 actions 升级至 Node 24 兼容版本，消除 CI 日志中的 Node.js 20 deprecation warning（影响 2026-06-02 强制升级窗口）。
- 📅 **持仓页默认日期本地化**：手工录入表单默认日期改用本地时间（`getFullYear/Month/Date`），修复 UTC-N 时区用户在当天晚间出现日期偏移的问题。
- 🔁 **CSV 导入去重逻辑加固**：dedup hash 纳入行序号作为区分因子，确保同字段合法分笔成交不被误折叠；同时在 `trade_uid` 存在时也持久化 hash，防止混合来源重复写入。

### 变更

- `POST /api/v1/portfolio/trades` 在同账户内 `trade_uid` 冲突时返回 `409`。
- 持仓风险响应新增 `sector_concentration` 字段（增量扩展），原有 `concentration` 字段保持不变。
- 分析 API `analyze` 接口异步行为契约文档化；前端报告类型联合更新。

### 测试

- 新增持仓核心服务测试（FIFO / AVG 部分卖出、同日事件顺序、重复 `trade_uid` 返回 409、快照 API 契约）。
- 新增 CSV 导入幂等性、合法分笔成交不误去重、去重边界、风险阈值边界、汇率降级行为测试。
- 新增 Agent `get_portfolio_snapshot` 工具调用测试。
- 新增分析 API 异步契约回归测试。

## [3.6.0] - 2026-03-14

### Added
- 📊 **Web UI Design System** — implemented dual-theme architecture and terminal-inspired atomic UI components
- 📊 **UI Components Refactoring** — integrated `clsx` and `tailwind-merge` for robust class composition across Web UI

- 🗑️ **History batch deletion** — Web UI now supports multi-selection and batch deletion of analysis history; added `POST /api/v1/history/batch-delete` endpoint and `ConfirmDialog` component.
- 🔐 **Auth settings API** — new `POST /api/v1/auth/settings` endpoint to enable or disable Web authentication at runtime and set the initial admin password when needed
- openclaw Skill 集成指南 — 新增 [docs/openclaw-skill-integration.md](openclaw-skill-integration.md)，说明如何通过 openclaw Skill 调用 DSA API
- ⚙️ **LLM channel protocol/test UX** — `.env` and Web settings now share the same channel shape (`LLM_CHANNELS` + `LLM_<NAME>_PROTOCOL/BASE_URL/API_KEY/MODELS/ENABLED`); settings page adds per-channel connection testing, primary/fallback/vision model selection, and protocol-aware model prefixing
- 🤖 **Agent architecture Phase 0+1** — shared protocols (`AgentContext`, `AgentOpinion`, `StageResult`), extracted `run_agent_loop()` runner, `AGENT_ARCH` switch (`single`/`multi`), config registry entries
- 🔍 **Bot NL routing** — two-layer natural-language routing: cheap regex pre-filter (stock codes + finance keywords) → lightweight LLM intent parsing; controlled by `AGENT_NL_ROUTING=true`; supports multi-stock and strategy extraction
- 💬 **`/ask` multi-stock analysis** — comma or `vs` separated codes (max 5), parallel thread execution with 150s timeout (preserves partial results), Markdown comparison summary table at top
- 📋 **`/history` command** — per-user session isolation via `{platform}_{user_id}:{scope}` format (colon delimiter prevents prefix collision); lists both `/chat` and `/ask` sessions; view detail or clear
- 📊 **`/strategies` command** — lists available strategy YAML files grouped by category (趋势/形态/反转/框架) with ✅/⬜ activation status
- 🔧 **Backtest summary tools** — `get_strategy_backtest_summary` and `get_stock_backtest_summary` registered as read-only Agent tools
- ⚙️ **Agent auto-detection** — `is_agent_available()` auto-detects from `LITELLM_MODEL`; explicit `AGENT_MODE=true/false` takes full precedence
- 🏗️ **Multi-Agent orchestrator (Phase 2)** — `AgentOrchestrator` with 4 modes (`quick`/`standard`/`full`/`strategy`); drop-in replacement for `AgentExecutor` via `AGENT_ARCH=multi`; `BaseAgent` ABC with tool subset filtering, cached data injection, and structured `AgentOpinion` output
- 🧩 **Specialised agents (Phase 2-4)** — `TechnicalAgent` (8 tools, trend/MA/MACD/volume/pattern analysis), `IntelAgent` (news & sentiment, risk flag propagation), `DecisionAgent` (synthesis into Decision Dashboard JSON), `RiskAgent` (7 risk categories, two-level severity with soft/hard override)
- 📈 **Strategy system (Phase 3)** — `StrategyAgent` (per-strategy evaluation from YAML skills), `StrategyRouter` (rule-based regime detection → strategy selection), `StrategyAggregator` (weighted consensus with backtest performance factor)
- 🔬 **Deep Research agent (Phase 5)** — `ResearchAgent` with 3-phase approach (decompose → research sub-questions → synthesise report); token budget tracking; new `/research` bot command with aliases (`/深研`, `/deepsearch`)
- 🧠 **Memory & calibration (Phase 6)** — `AgentMemory` with prediction accuracy tracking, confidence calibration (activates after minimum sample threshold), strategy auto-weighting based on historical win rate
- 📊 **Portfolio Agent (Phase 7)** — `PortfolioAgent` for multi-stock portfolio analysis (position sizing, sector concentration, correlation risk, cross-market linkage, rebalance suggestions)
- 🔔 **Event-driven alerts (Phase 7)** — `EventMonitor` with `PriceAlert`, `VolumeAlert`, `SentimentAlert` rules; async checking, callback notifications, serializable persistence
- ⚙️ **New config entries** — `AGENT_ORCHESTRATOR_MODE`, `AGENT_RISK_OVERRIDE`, `AGENT_DEEP_RESEARCH_BUDGET`, `AGENT_MEMORY_ENABLED`, `AGENT_STRATEGY_AUTOWEIGHT`, `AGENT_STRATEGY_ROUTING` — all registered in `config.py` + `config_registry.py` (WebUI-configurable)

### Changed
- 🔐 **Auth password state semantics** — stored password existence is now tracked independently from auth enablement; when auth is disabled, `/api/v1/auth/status` returns `passwordSet=false` while preserving the saved password for future re-enable
- 🔐 **Auth settings re-enable hardening** — re-enabling auth with a stored password now requires `currentPassword`, and failed session creation rolls back the auth toggle to avoid lockout
- ♻️ **AgentExecutor refactored** — `_run_loop` delegates to shared `runner.run_agent_loop()`; removed duplicated serialization/parsing/thinking-label code
- ♻️ **Unified agent switch** — Bot, API, and Pipeline all use `config.is_agent_available()` instead of divergent `config.agent_mode` checks
- 📖 **README.md** — expanded Bot commands section (ask/chat/strategies/history), added NL routing note, updated agent mode description
- 📖 **.env.example** — added `AGENT_ARCH` and `AGENT_NL_ROUTING` configuration documentation
- 🔌 **Analysis API async contract** — `POST /api/v1/analysis/analyze` now documents distinct async `202` payloads for single-stock vs batch requests, and `report_type=full` is treated consistently with the existing full-report behavior

### Fixed
- 🐛 **Analysis API blank-code guardrails** — `POST /api/v1/analysis/analyze` now drops whitespace-only entries before batch enqueue and returns `400` when no valid stock code remains
- 🐛 **Bare `/api` SPA fallback** — unknown API paths now return JSON `404` consistently for both `/api/...` and the exact `/api` path
- 🎮 **Discord channel env compatibility** — runtime now accepts legacy `DISCORD_CHANNEL_ID` as a fallback for `DISCORD_MAIN_CHANNEL_ID`, and the docs/examples now use the same variable name as the actual workflow/config implementation
- 🐛 **Session secret rotation on Windows** — use atomic replace so auth toggles invalidate existing sessions even when `.session_secret` already exists
- 🐛 **Auth toggle atomicity** — persist `ADMIN_AUTH_ENABLED` before rotating session secret; on rotation failure, roll back to the previous auth state
- 🔧 **LLM runtime selection guardrails** — YAML 模式下渠道编辑器不再覆盖 `LITELLM_MODEL` / fallback / Vision；系统配置校验补上全部渠道禁用后的运行时来源检查，并修复 `vertexai/...` 这类协议别名模型被重复加前缀的问题
- 🐛 **Multi-stock `/ask` follow-up regressions** — portfolio overlay now shares the same timeout budget as the per-stock phase and is skipped on timeout instead of blocking the bot reply; `/history` now stores the readable per-stock summary instead of raw dashboard JSON; condensed multi-stock output now renders numeric `sniper_points` values
- 🐛 **Decision dashboard enum compatibility** — multi-agent `DecisionAgent` now keeps `decision_type` within the legacy `buy|hold|sell` contract and normalizes stray `strong_*` outputs before risk override, pipeline conversion, and downstream统计/通知汇总
- 🛟 **Multi-Agent partial-result fallback** — `IntelAgent` now caches parsed intel for downstream reuse, shared JSON parsing tolerates lightly malformed model output, and the orchestrator preserves/synthesizes a minimal dashboard on timeout or mid-pipeline parse failure instead of always collapsing to `50/观望/未知`
- 🐛 **Shared LiteLLM routing restored** — bot NL intent parsing and `ResearchAgent` planning/synthesis now reuse the same LiteLLM adapter / Router / fallback / `api_base` injection path as the main Agent flow, so `LLM_CHANNELS` / `LITELLM_CONFIG` / OpenAI-compatible deployments behave consistently
- 🐛 **Bot chat session backward compatibility** — `/chat` now keeps using the legacy `{platform}_{user_id}` session id when old history already exists, and `/history` can still list / view / clear those pre-migration sessions alongside the new `{platform}_{user_id}:chat` format
- 🐛 **EventMonitor unsupported rule rejection** — config validation/runtime loading now reject or skip alert types the monitor cannot actually evaluate yet, so schedule mode no longer silently accepts permanent no-op rules
- 🐛 **P0 基本面聚合稳定性修复** (#614) — 修复 `get_stock_info` 板块语义回归（新增 `belong_boards` 并保留 `boards` 兼容别名）、引入基本面上下文精简返回以控制 token、为基本面缓存增加最大条目淘汰，并补齐 ETF 总体状态聚合与 NaN 板块字段过滤，保证 fail-open 与最小入侵。
- 🔧 **GitHub Actions 搜索引擎环境变量补充** — 工作流新增 `MINIMAX_API_KEYS`、`BRAVE_API_KEYS`、`SEARXNG_BASE_URLS` 环境变量映射，使 GitHub Actions 用户可配置 MiniMax、Brave、SearXNG 搜索服务（此前 v3.5.0 已添加 provider 实现但缺少工作流配置）
- 🤖 **Multi-Agent runtime consistency** — `AGENT_MAX_STEPS` now propagates to each orchestrated sub-agent; added cooperative `AGENT_ORCHESTRATOR_TIMEOUT_S` budget to stop overlong pipelines before they cascade further
- 🔌 **Multi-Agent feature wiring** — `AGENT_RISK_OVERRIDE` now actively downgrades final dashboards on hard risk findings; `AGENT_MEMORY_ENABLED` now injects recent analysis memory + confidence calibration into specialised agents; multi-stock `/ask` now runs `PortfolioAgent` to add portfolio-level allocation and concentration guidance
- 🔔 **EventMonitor runtime wiring** — schedule mode can now load alert rules from `AGENT_EVENT_ALERT_RULES_JSON`, poll them at `AGENT_EVENT_MONITOR_INTERVAL_MINUTES`, and send triggered alerts through the existing notification service
- 🛠️ **Follow-up stability fixes** — multi-stock `/ask` now falls back to usable text output when dashboard JSON parsing fails; EventMonitor skips semantically invalid rules instead of aborting schedule startup; background alert polling now runs independently of the main scheduled analysis loop
- 🧪 **Multi-Agent regression coverage** — added orchestrator execution tests for `run()`, `chat()`, critical-stage failure, graceful degradation, and timeout handling
- 🧹 **PortfolioAgent cleanup** — `post_process()` now reuses shared JSON parsing and removed stale unused imports
- 🚦 **Bot async dispatch** — `CommandDispatcher` now exposes `dispatch_async()`; NL intent parsing and default command execution are offloaded from the event loop, DingTalk stream awaits async handlers directly, and Feishu stream processing is moved off the SDK callback thread
- 🌐 **Async webhook handler** — new `handle_webhook_async()` function in `bot/handler.py` for use from async contexts (e.g. FastAPI); calls `dispatch_async()` directly without thread bridging
- 🧵 **Feishu stream ThreadPoolExecutor** — replaced unbounded per-message `Thread` spawning with a capped `ThreadPoolExecutor(max_workers=8)` to prevent thread explosion under message bursts
- 🔒 **EventMonitor safety** — `_check_volume()` now safely handles `get_daily_data` returning `None` (no tuple-unpacking crash); `on_trigger` callbacks support both sync and async callables via `asyncio.to_thread`/`await`
- 🧹 **ResearchAgent dedup** — `_filtered_registry()` now delegates to `BaseAgent._filtered_registry()` instead of duplicating the filtering logic
- 🧹 **Bot trailing whitespace cleanup** — removed W291/W293 whitespace issues across `bot/handler.py`, `bot/dispatcher.py`, `bot/commands/base.py`, `bot/platforms/feishu_stream.py`, `bot/platforms/dingtalk_stream.py`
- 🐛 **Dispatcher `_parse_intent_via_llm` safety** — replaced fragile `'raw' in dir()` with `'raw' in locals()` for undefined-variable guard in `JSONDecodeError` handler
- 🐛 **筹码结构 LLM 未填写时兜底补全** (#589) — DeepSeek 等模型未正确填写 `chip_structure` 时，自动用数据源已获取的筹码数据补全，保证各模型展示一致；普通分析与 Agent 模式均生效
- 🐛 **历史报告狙击点位显示原始文本** (#452) — 历史详情页现优先展示 `raw_result.dashboard.battle_plan.sniper_points` 中的原始字符串，避免 `analysis_history` 数值列把区间、说明文字或复杂点位压缩成单个数字；保留原有数值列作为回退
- 🐛 **Session prefix collision** — user ID `123` could see sessions of user `1234` via `startswith`; fixed with colon delimiter in session_id format
- 🐛 **NL pre-filter false positives** — `re.IGNORECASE` caused `[A-Z]{2,5}` to match common English words like "hello"; removed global flag, use inline `(?i:...)` only for English finance keywords
- 🐛 **Dotted ticker in strategy args** — `_get_strategy_args()` didn't recognize `BRK.B` as a stock code, leaving it in strategy text; now accepts `TICKER.CLASS` format
- ⏱️ **efinance 长调用挂起修复** (#660) — 为所有 efinance API 调用引入 `_ef_call_with_timeout()` 包装（默认 30 秒，可通过 `EFINANCE_CALL_TIMEOUT` 配置）；使用 `executor.shutdown(wait=False)` 确保超时后不再阻塞主线程，彻底消除 81 分钟挂起问题
- 🛡️ **类型安全内容完整性检查** (#660) — `check_content_integrity()` 现在将非字符串类型的 `operation_advice` / `analysis_summary` 视为缺失字段，避免下游 `get_emoji()` 因 `dict.strip()` 崩溃
- 📄 **报告保存与通知解耦** (#660) — `_save_local_report()` 不再依赖 `send_notification` 标志触发，`--no-notify` 模式下本地报告照常保存
- 🔄 **operation_advice 字典归一化** (#660) — Pipeline 和 BacktestEngine 现在将 LLM 返回的 `dict` 格式 `operation_advice` 通过 `decision_type`（不区分大小写）映射为标准字符串，防止因模型输出格式变化导致崩溃
- 🛡️ **runner.py usage None 防护** (#660) — `response.usage` 为 `None` 时不再抛出 `AttributeError`，回退为 0 token 计数
- 📋 **orchestrator 静默失败改为日志警告** (#660) — `IntelAgent` / `RiskAgent` 阶段失败现在记录 `WARNING` 而非静默跳过，便于诊断

### Notes
- ⚠️ **Multi-worker auth toggles** — runtime auth updates are process-local; multi-worker deployments must restart/roll workers to keep auth state consistent

## [3.5.0] - 2026-03-12

### Added
- 📊 **Web UI full report drawer** (Fixes #214) — history page adds "Full Report" button to display the complete Markdown analysis report in a side drawer; new `GET /api/v1/history/{record_id}/markdown` endpoint
- 📊 **LLM cost tracking** — all LLM calls (analysis, agent, market review) recorded in `llm_usage` table; new `GET /api/v1/usage/summary?period=today|month|all` endpoint returns aggregated token usage by call type and model
- 🔍 **SearXNG search provider** (Fixes #550) — quota-free self-hosted search fallback; priority: Bocha > Tavily > Brave > SerpAPI > MiniMax > SearXNG
- 🔍 **MiniMax web search provider** — `MiniMaxSearchProvider` with circuit breaker (3 failures → 300s cooldown) and dual time-filtering; configured via `MINIMAX_API_KEYS`
- 🤖 **Agent models discovery API** — `GET /api/v1/agent/models` returns available model deployments (primary/fallback/source/api_base) for Web UI model selector
- 🤖 **Agent chat export & send** (#495) — export conversation to .md file; send to configured notification channels; new `POST /api/v1/agent/chat/send`
- 🤖 **Agent background execution** (#495) — analysis continues when switching pages; badge notification on completion; auto-cancel in-progress stream on session switch
- 📝 **Report Engine P0** — Pydantic schema validation for LLM JSON; Jinja2 templates (markdown/wechat/brief) with legacy fallback; content integrity checks with retry; brief mode (`REPORT_TYPE=brief`); history signal comparison
- 📦 **Smart import** — multi-source import from image/CSV/Excel/clipboard; Vision LLM extracts code+name+confidence; name→code resolver (local map + pinyin + AkShare); confidence-tiered confirmation
- ⚙️ **GitHub Actions LiteLLM config** — workflow supports `LITELLM_CONFIG`/`LITELLM_CONFIG_YAML` for flexible AI provider configuration
- ⚙️ **Config engine refactor & system API** (#602) — unified config registry, validation and API exposure
- 📖 **LLM configuration guide** — new `docs/LLM_CONFIG_GUIDE.md` covering 3-tier config, quick start, Vision/Agent/troubleshooting

### Fixed
- 🐛 **analyze_trend always reports No historical data** (#600) — now fetches from DB/DataFetcher instead of broken `get_analysis_context`
- 🐛 **Chip structure fallback when LLM omits it** (#589) — auto-fills from data source chip data for consistent display across models
- 🐛 **History sniper points show raw text** (#452) — prioritizes original strings over compressed numeric values
- 🐛 **GitHub Actions ENABLE_CHIP_DISTRIBUTION configurable** (#617) — no longer hardcoded, supports vars/secrets override
- 🐛 **`.env` save preserves comments and blank lines** — Web settings no longer destroys `.env` formatting
- 🐛 **Agent model discovery fixes** — legacy mode includes LiteLLM-native providers; source detection aligned with runtime; fallback deployments no longer expanded per-key
- 🐛 **Stooq US stock previous close semantics** — no longer misuses open price as previous close
- 🐛 **Stock name prefetch regression** — prioritizes local `STOCK_NAME_MAP` before remote queries
- 🐛 **AkShare limit-up/down calculation** (#555) — fixed market analysis statistics
- 🐛 **AkShare Tencent source field index & ETF quote mapping** (#579)
- 🐛 **Pytdx stock name cache pagination** (#573) — prevents cache overflow
- 🐛 **PushPlus oversized report chunking** (#489) — auto-segments long content
- 🐛 **Agent chat cancel & switch** (#495) — cancel no longer misreports as failure; fast switch no longer overwrites stream state
- 🐛 **MiniMax search status in `/status` command** (#587)
- 🐛 **config_registry duplicate BOCHA_API_KEYS** — removed duplicate dict entry that silently overwrote config

### Changed
- 🔎 **Fetcher failure observability** — logs record start/success/failure with elapsed time, failover transitions; Efinance/Akshare include upstream endpoint and classified failure categories
- ♻️ **Data source resilience & cleanup** (#602) — fallback chain optimization
- ♻️ **Image extract API response extension** — new `items` field (code/name/confidence); `codes` preserved for backward compatibility
- ♻️ **Import parse error messages** — specific failure reasons for Excel/CSV; improved logging with file type and size

### Docs
- 📖 LLM config guide refactored for clarity (#583)
- 📖 `image-extract-prompt.md` with full prompt documentation
- 📖 AkShare fallback cache TTL documentation
## [3.4.10] - 2026-03-07

### Fixed
- 🐛 **EfinanceFetcher ETF OHLCV data** (#541, #527) — switch `_fetch_etf_data` from `ef.fund.get_quote_history` (NAV-only, no OHLCV, no `beg`/`end` params) to `ef.stock.get_quote_history`; ETFs now return proper open/high/low/close/volume/amount instead of zeros; remove obsolete NAV column mappings from `_normalize_data`
- 🐛 **tiktoken 0.12.0 `Unknown encoding cl100k_base`** (#537) — pin `tiktoken>=0.8.0,<0.12.0` in requirements.txt to avoid plugin-registration regression introduced in 0.12.0
- 🐛 **Web UI API error classification** (#540) — frontend no longer treats every HTTP 400 as the same "server/network" failure; now distinguishes Agent disabled / missing params / model-tool incompatibility / upstream LLM errors / local connection failures
- 🐛 **北交所代码识别失败** (#491, #533) — 8/4/92 开头的 6 位代码现正确识别为北交所；Tushare/Akshare/Yfinance 等数据源支持 .BJ 或 bj 前缀；Baostock/Pytdx 对北交所代码显式切换数据源；避免误判上海 B 股 900xxx
- 🐛 **狙击点位解析错误** (#488, #532) — 理想买入/二次买入等字段在无「元」字时误提取括号内技术指标数字；现先截去第一个括号后内容再提取

### Added
- **Markdown-to-image for dashboard report** (#455, #535) — 个股日报汇总支持 markdown 转图片推送（Telegram、WeChat、Custom、Email），与大盘复盘行为一致
- **markdown-to-file engine** (#455) — `MD2IMG_ENGINE=markdown-to-file` 可选，对 emoji 支持更好，需 `npm i -g markdown-to-file`
- **PREFETCH_REALTIME_QUOTES** (#455) — 设为 `false` 可禁用实时行情预取，避免 efinance/akshare_em 全市场拉取
- **Stock name prefetch** (#455) — 分析前预取股票名称，减少报告中「股票xxxxx」占位符
- 📊 **分析报告模型标记** (#528, #534) — 在分析报告 meta、报告末尾、推送内容中展示 `model_used`（完整 LLM 模型名）；Agent 多轮调用时记录并展示每轮实际使用的模型（支持 fallback 切换）

### Changed
- **Enhanced markdown-to-image failure warning** (#455) — 转图失败时提示具体依赖（wkhtmltopdf 或 m2f）
- **WeChat-only image routing optimization** (#455) — 仅配置企业微信图片时，不再对完整报告做冗余转图，避免误导性失败日志
- **Stock name prefetch lightweight mode** (#455) — 名称预取阶段跳过 realtime quote 查询，减少额外网络开销

## [3.4.9] - 2026-03-06

### Added
- 🧠 **Structured config validation** — `ConfigIssue` dataclass and `validate_structured()` with severity-aware logging; `CONFIG_VALIDATE_MODE=strict` aborts startup on errors
- 🖼️ **Vision model config** — `VISION_MODEL` and `VISION_PROVIDER_PRIORITY` for image stock extraction; provider fallback (Gemini → Anthropic → OpenAI → DeepSeek) when primary fails
- 🚀 **CLI init wizard** — `python -m dsa init` 3-step interactive bootstrap (model → data source → notification), 9 provider presets, incremental merge by default
- 🔧 **Multi-channel LLM support** with visual channel editor (#494)

### Changed
- ♻️ **Vision extraction** — migrated from gemini-3 hardcode to `litellm.completion()` with configurable model and provider fallback; `OPENAI_VISION_MODEL` deprecated in favor of `VISION_MODEL`
- ♻️ **Market analyzer** — uses `Analyzer.generate_text()` for LLM calls; fixes bypass and Anthropic `AttributeError` when using non-Router path
- ♻️ **Config validation refinements** — test_env output format syncs with `validate_structured` (severity-aware ✓/✗/⚠/·); Vision key warning when `VISION_MODEL` set but no provider API key; market_analyzer test covers `generate_market_review` fallback when `generate_text` returns None
- ⚙️ **Auto-tag workflow defaults to NO tag** — only tags when commit message explicitly contains `#patch`, `#minor`, or `#major`
- ♻️ **Formatter and notification refactor** (#516)

### Fixed
- 🐛 **STOCK_LIST not refreshed on scheduled runs** — `.env` or WebUI changes to `STOCK_LIST` now hot-reload before each scheduled analysis (#529)
- 🐛 **WebUI fails to load with MIME type error** — SPA fallback route now resolves correct `Content-Type` for JS/CSS files (#520)
- 🐛 **AstrBot sender docstring misplaced** — `import time` placed before docstring in `_send_astrbot`, causing it to become dead code
- 🐛 **Telegram Markdown link escaping** — `_convert_to_telegram_markdown` escaped `[]()` characters, breaking all Markdown links in reports
- 🐛 **Duplicate `discord_bot_status` field** in Config dataclass — second declaration silently shadowed the first
- 🧹 **Unused imports** — removed `shutil`/`subprocess` from `main.py`
- 🔧 **Config validation and Vision key check** (#525)

### Docs
- 📝 Clarified GitHub Actions non-trading-day manual run controls (`TRADING_DAY_CHECK_ENABLED` + `force_run`) for Issue #461 / PR #466

## [3.4.8] - 2026-03-02

### Fixed
- 🐛 **Desktop exe crashes on startup with `FileNotFoundError`** — PyInstaller build was missing litellm's JSON data files (e.g. `model_prices_and_context_window_backup.json`). Added `--collect-data litellm` to both Windows and macOS build scripts so the files are correctly bundled in the executable.

### CI
- 🔧 Cache Electron binaries on macOS CI runners to prevent intermittent EOF download failures when fetching `electron-vX.Y.Z-darwin-*.zip` from GitHub CDN
- 🔧 Fix macOS DMG `hdiutil Resource busy` error during desktop packaging

### Docs
- 📝 Clarify non-trading-day manual run controls for GitHub Actions (`TRADING_DAY_CHECK_ENABLED` + `force_run`) (#474)

## [3.4.7] - 2026-02-28

### Added
- 🧠 **CN/US Market Strategy Blueprint System** (#395) — market review prompt injects region-specific strategy blueprints with position sizing and risk trigger recommendations

### Fixed
- 🐛 **`TRADING_DAY_CHECK_ENABLED` env var and `--force-run` for GitHub Actions** (#466)
- 🐛 **Agent pipeline preserved resolved stock names** (#464) — placeholder names no longer leak into reports
- 🐛 **Code cleanup** (#462, Fixes #422)
- 🐛 **WebUI auto-build on startup** (#460)
- 🐛 **ARCH_ARGS unbound variable** (#458)
- 🐛 **Time zone inconsistency & right panel flash** (#439)

### Docs
- 📝 Clarify potential ambiguities in code (#343)
- 📝 ENABLE_EASTMONEY_PATCH guidance for Issue #453 (#456)

## [3.4.0] - 2026-02-27

### Added
- 📡 **LiteLLM Direct Integration + Multi API Key Support** (#454, Fixes #421 #428)
  - Removed native SDKs (google-generativeai, google-genai, anthropic); unified through `litellm>=1.80.10`
  - New config: `LITELLM_MODEL`, `LITELLM_FALLBACK_MODELS`, `GEMINI_API_KEYS`, `ANTHROPIC_API_KEYS`, `OPENAI_API_KEYS`
  - Multi-key auto-builds LiteLLM Router (simple-shuffle) with 429 cooldown
  - **Breaking**: `.env` `GEMINI_MODEL` (no prefix) only for fallback; explicit config must include provider prefix

### Changed
- ♻️ **Notification Refactoring** (#435) — extracted 10 sender classes into `src/notification_sender/`

### Fixed
- 🐛 LLM NoneType crash, history API 422, sniper points extraction
- 🐛 Auto-build frontend on WebUI startup — `WEBUI_AUTO_BUILD` env var (default `true`)
- 🐛 Docker explicit project name (#448)
- 🐛 Bocha search SSL retry (#445, #446) — transient errors retry up to 3 times
- 🐛 Gemini google-genai SDK migration (Fixes #440, #444)
- 🐛 Mobile home page scrolling (Fixes #419, #433)
- 🐛 History list scroll reset (#431)
- 🐛 Settings save button false positive (fixes #417, #430)

## [3.3.22] - 2026-02-26

### Added
- 💬 **Chat History Persistence** (Fixes #400, #414) — `/chat` page survives refresh, sidebar session list
- 🎨 Project VI Assets — logo icon set, PSD, vector, banner (#425)
- 🚀 Desktop CI Auto-Release (#426) — Windows + macOS parallel builds

### Fixed
- 🐛 Agent Reasoning 400 & LiteLLM Proxy (fixes #409, #427)
- 🐛 Discord chunked sending (#413) — `DISCORD_MAX_WORDS` config
- 🐛 yfinance shared DataFrame (#412)
- 🐛 sniper_points parsing (#408)
- 🐛 Agent framework category missing (#406)
- 🐛 Date inconsistency & query id (fixes #322, #363)

## [3.3.12] - 2026-02-24

### Added
- 📈 **Intraday Realtime Technical Indicators** (Issue #234, #397) — MA calculated from realtime price, config: `ENABLE_REALTIME_TECHNICAL_INDICATORS`
- 🤖 **Agent Strategy Chat** (#367) — full ReAct pipeline, 11 YAML strategies, SSE streaming, multi-turn chat
- 📢 PushPlus Group Push — `PUSHPLUS_TOPIC` (#402)
- 📅 Trading Day Check (Issue #373, #375) — `TRADING_DAY_CHECK_ENABLED`, `--force-run`

### Fixed
- 🐛 DeepSeek reasoning mode (Issue #379, #386)
- 🐛 Agent news intel persistence (Fixes #396, #405)
- 🐛 Bare except clauses replaced with `except Exception` (#398)
- 🐛 UUID fallback for HTTP non-secure context (fixes #377, #381)
- 🐛 Docker DNS resolution (Fixes #372, #374)
- 🐛 Agent session/strategy bugs — multiple follow-up fixes for #367
- 🐛 yfinance parallel download data filtering

### Changed
- Market review strategy consistency — unified cn/us template
- Agent test assertions updated (`6 -> 11`)


## [3.2.11] - 2026-02-23

### 修复（#patch）
- 🐛 **StockTrendAnalyzer 从未执行** (Issue #357)
  - 根因：`get_analysis_context` 仅返回 2 天数据且无 `raw_data`，pipeline 中 `raw_data in context` 始终为 False
  - 修复：Step 3 直接调用 `get_data_range` 获取 90 日历天（约 60 交易日）历史数据用于趋势分析
  - 改善：趋势分析失败时用 `logger.warning(..., exc_info=True)` 记录完整 traceback

## [3.2.10] - 2026-02-22

### 新增
- ⚙️ 支持 `RUN_IMMEDIATELY` 配置项，设为 `true` 时定时任务触发后立即执行一次分析，无需等待首个定时点

### 修复
- 🐛 修复 Web UI 页面居中问题
- 🐛 修复 Settings 返回 500 错误

## [3.2.9] - 2026-02-22

### 修复
- 🐛 **ETF 分析仅关注指数走势**（Issue #274）
  - 美股/港股 ETF（如 VOO、QQQ）与 A 股 ETF 不再纳入基金公司层面风险（诉讼、声誉等）
  - 搜索维度：ETF/指数专用 risk_check、earnings、industry 查询，避免命中基金管理人新闻
  - AI 提示：指数型标的分析约束，`risk_alerts` 不得出现基金管理人公司经营风险

## [3.2.8] - 2026-02-21

### 修复
- 🐛 **BOT 与 WEB UI 股票代码大小写统一**（Issue #355）
  - BOT `/analyze` 与 WEB UI 触发分析的股票代码统一为大写（如 `aapl` → `AAPL`）
  - 新增 `canonical_stock_code()`，在 BOT、API、Config、CLI、task_queue 入口处规范化
  - 历史记录与任务去重逻辑可正确识别同一股票（大小写不再影响）

## [3.2.7] - 2026-02-20

### 新增
- 🔐 **Web 页面密码验证**（Issue #320, #349）
  - 支持 `ADMIN_AUTH_ENABLED=true` 启用 Web 登录保护
  - 首次访问在网页设置初始密码；支持「系统设置 > 修改密码」和 CLI `python -m src.auth reset_password` 重置

## [3.2.6] - 2026-02-20
### ⚠️ 破坏性变更（Breaking Changes）

- **历史记录 API 变更 (Issue #322)**
  - 路由变更：`GET /api/v1/history/{query_id}` → `GET /api/v1/history/{record_id}`
  - 参数变更：`query_id` (字符串) → `record_id` (整数)
  - 新闻接口变更：`GET /api/v1/history/{query_id}/news` → `GET /api/v1/history/{record_id}/news`
  - 原因：`query_id` 在批量分析时可能重复，无法唯一标识单条历史记录。改用数据库主键 `id` 确保唯一性
  - 影响范围：使用旧版历史详情 API 的所有客户端需同步更新

### 修复
- 修复美股（如 ADBE）技术指标矛盾：akshare 美股复权数据异常，统一美股历史数据源为 YFinance（Issue #311）
- 🐛 **历史记录查询和显示问题 (Issue #322)**
  - 修复历史记录列表查询中日期不一致问题：使用明天作为 endDate，确保包含今天全天的数据
  - 修复服务器 UI 报告选择问题：原因是多条记录共享同一 `query_id`，导致总是显示第一条。现改用 `analysis_history.id` 作为唯一标识
  - 历史详情、新闻接口及前端组件已全面适配 `record_id`
  - 新增后台轮询（每 30s）与页面可见性变更时静默刷新历史列表，确保 CLI 发起的分析完成后前端能及时同步，使用 `silent` 模式避免触发 loading 状态
- 🐛 **美股指数实时行情与日线数据** (Issue #273)
  - 修复 SPX、DJI、IXIC、NDX、VIX、RUT 等美股指数无法获取实时行情的问题
  - 新增 `us_index_mapping` 模块，将用户输入（如 SPX）映射为 Yahoo Finance 符号（如 ^GSPC）
  - 美股指数与美股股票日线数据直接路由至 YfinanceFetcher，避免遍历不支持的数据源
  - 消除重复的美股识别逻辑，统一使用 `is_us_stock_code()` 函数

### 优化
- 🎨 **首页输入栏与 Market Sentiment 布局对齐优化**
  - 股票代码输入框左缘与历史记录 glass-card 框左对齐
  - 分析按钮右缘与 Market Sentiment 外框右对齐
  - Market Sentiment 卡片向下拉伸填满格子，消除与 STRATEGY POINTS 之间的空隙
  - 窄屏时输入栏填满宽度，响应式对齐保持一致

## [3.2.5] - 2026-02-19

### 新增
- 🌍 **大盘复盘可选区域**（Issue #299）
  - 支持 `MARKET_REVIEW_REGION` 环境变量：`cn`（A股）、`us`（美股）、`both`（两者）
  - us 模式使用 SPX/纳斯达克/道指/VIX 等指数；both 模式可同时复盘 A 股与美股
  - 默认 `cn`，保持向后兼容

## [3.2.4] - 2026-02-18

### 修复
- 🐛 **统一美股数据源为 YFinance**（Issue #311）
  - akshare 美股复权数据异常，统一美股历史数据源为 YFinance
  - 修复 ADBE 等美股股票技术指标矛盾问题

## [3.2.3] - 2026-02-18

### 修复
- 🐛 **标普500实时数据缺失**（Issue #273）
  - 修复 SPX、DJI、IXIC、NDX、VIX、RUT 等美股指数无法获取实时行情的问题
  - 新增 `us_index_mapping` 模块，将用户输入（如 SPX）映射为 Yahoo Finance 符号（如 `^GSPC`）
  - 美股指数与美股股票日线数据直接路由至 YfinanceFetcher，避免遍历不支持的数据源

## [3.2.2] - 2026-02-16

### 新增
- 📊 **PE 指标支持**（Issue #296）
  - AI System Prompt 增加 PE 估值关注
- 📰 **新闻时效性筛查**（Issue #296）
  - `NEWS_MAX_AGE_DAYS`：新闻最大时效（天），默认 3，避免使用过时信息
- 📈 **强势趋势股乖离率放宽**（Issue #296）
  - `BIAS_THRESHOLD`：乖离率阈值（%），默认 5.0，可配置
  - 强势趋势股（多头排列且趋势强度 ≥70）自动放宽乖离率到 1.5 倍

## [3.2.1] - 2026-02-16

### 新增
- 🔧 **东财接口补丁可配置开关**
  - 支持 `EFINANCE_PATCH_ENABLED` 环境变量开关东财接口补丁（默认 `true`）
  - 补丁不可用时可降级关闭，避免影响主流程

## [3.2.0] - 2026-02-15

### 新增
- 🔒 **CI 门禁统一（P0）**
  - 新增 `scripts/ci_gate.sh` 作为后端门禁单一入口
  - 主 CI 改为 `backend-gate`、`docker-build`、`web-gate` 三段式
  - CI 触发改为所有 PR，避免 Required Checks 因路径过滤缺失而卡住合并
  - `web-gate` 支持前端路径变更按需触发
  - 新增 `network-smoke` 工作流承载非阻断网络场景回归
- 📦 **发布链路收敛（P0）**
  - `docker-publish` 调整为 tag 主触发，并增加发布前门禁校验
  - 手动发布增加 `release_tag` 输入与 semver/changelog 强校验
  - 发布前新增 Docker smoke（关键模块导入）
- 📝 **PR 模板升级（P0）**
  - 增加背景、范围、验证命令与结果、回滚方案、Issue 关联等必填项
- 🤖 **AI 审查覆盖增强（P0）**
  - `pr-review` 纳入 `.github/workflows/**` 范围
  - 新增 `AI_REVIEW_STRICT` 开关，可选将 AI 审查失败升级为阻断

## [3.1.13] - 2026-02-15

### 新增
- 📊 **仅分析结果摘要**（Issue #262）
  - 支持 `REPORT_SUMMARY_ONLY` 环境变量，设为 `true` 时只推送汇总，不含个股详情
  - 默认 `false`，多股时适合快速浏览

## [3.1.12] - 2026-02-15

### 新增
- 📧 **个股与大盘复盘合并推送**（Issue #190）
  - 支持 `MERGE_EMAIL_NOTIFICATION` 环境变量，设为 `true` 时将个股分析与大盘复盘合并为一次推送
  - 默认 `false`，减少邮件数量、降低被识别为垃圾邮件的风险

## [3.1.11] - 2026-02-15

### 新增
- 🤖 **Anthropic Claude API 支持**（Issue #257）
  - 支持 `ANTHROPIC_API_KEY`、`ANTHROPIC_MODEL`、`ANTHROPIC_TEMPERATURE`、`ANTHROPIC_MAX_TOKENS`
  - AI 分析优先级：Gemini > Anthropic > OpenAI
- 📷 **从图片识别股票代码**（Issue #257）
  - 上传自选股截图，通过 Vision LLM 自动提取股票代码
  - API: `POST /api/v1/stocks/extract-from-image`；支持 JPEG/PNG/WebP/GIF，最大 5MB
  - 支持 `OPENAI_VISION_MODEL` 单独配置图片识别模型
- ⚙️ **通达信数据源手动配置**（Issue #257）
  - 支持 `PYTDX_HOST`、`PYTDX_PORT` 或 `PYTDX_SERVERS` 配置自建通达信服务器

## [3.1.10] - 2026-02-15

### 新增
- ⚙️ **立即运行配置**（Issue #332）
  - 支持 `RUN_IMMEDIATELY` 环境变量，`true` 时定时任务启动后立即执行一次
- 🐛 修复 Docker 构建问题

## [3.1.9] - 2026-02-14

### 新增
- 🔌 **东财接口补丁机制**
  - 新增 `patch/eastmoney_patch.py` 修复 efinance 上游接口变更
  - 不影响其他数据源的正常运行

## [3.1.8] - 2026-02-14

### 新增
- 🔐 **Webhook 证书校验开关**（Issue #265）
  - 支持 `WEBHOOK_VERIFY_SSL` 环境变量，可关闭 HTTPS 证书校验以支持自签名证书
  - 默认保持校验，关闭存在 MITM 风险，仅建议在可信内网使用

## [3.1.7] - 2026-02-14

### 修复
- 🐛 修复包导入错误（package import error）

## [3.1.6] - 2026-02-13

### 修复
- 🐛 修复 `news_intel` 中 `query_id` 不一致问题

## [3.1.5] - 2026-02-13

### 新增
- 📷 **Markdown 转图片通知**（Issue #289）
  - 支持 `MARKDOWN_TO_IMAGE_CHANNELS` 配置，对 Telegram、企业微信、自定义 Webhook（Discord）、邮件发送图片格式报告
  - 邮件为内联附件，增强对不支持 HTML 客户端的兼容性
  - 需安装 `wkhtmltopdf` 和 `imgkit`

## [3.1.4] - 2026-02-12

### 新增
- 📧 **股票分组发往不同邮箱**（Issue #268）
  - 支持 `STOCK_GROUP_N` + `EMAIL_GROUP_N` 配置，不同股票组报告发送到对应邮箱
  - 大盘复盘发往所有配置的邮箱

## [3.1.3] - 2026-02-12

### 修复
- 🐛 修复 Docker 内运行时通过页面修改配置报错 `[Errno 16] Device or resource busy` 的问题

## [3.1.2] - 2026-02-11

### 修复
- 🐛 修复 Docker 一致性问题，解决关键批次处理与通知 Bug

## [3.1.1] - 2026-02-11

### 变更
- ♻️ `API_HOST` → `WEBUI_HOST`：Docker Compose 配置项统一

## [3.1.0] - 2026-02-11

### 新增
- 📊 **ETF 支持增强与代码规范化**
  - 统一各数据源 ETF 代码处理逻辑
  - 新增 `canonical_stock_code()` 统一代码格式，确保数据源路由正确

## [3.0.5] - 2026-02-08

### 修复
- 🐛 修复信号 emoji 与建议不一致的问题（复合建议如"卖出/观望"未正确映射）
- 🐛 修复 `*ST` 股票名在微信/Dashboard 中 markdown 转义问题
- 🐛 修复 `idx.amount` 为 None 时大盘复盘 TypeError
- 🐛 修复分析 API 返回 `report=None` 及 ReportStrategy 类型不一致问题
- 🐛 修复 Tushare 返回类型错误（dict → UnifiedRealtimeQuote）及 API 端点指向

### 新增
- 📊 大盘复盘报告注入结构化数据（涨跌统计、指数表格、板块排名）
- 🔍 搜索结果 TTL 缓存（500 条上限，FIFO 淘汰）
- 🔧 Tushare Token 存在时自动注入实时行情优先级
- 📰 新闻摘要截断长度 50→200 字

### 优化
- ⚡ 补充行情字段请求限制为最多 1 次，减少无效请求

## [3.0.4] - 2026-02-07

### 新增
- 📈 **回测引擎** (PR #269)
  - 新增基于历史分析记录的回测系统，支持收益率、胜率、最大回撤等指标评估
  - WebUI 集成回测结果展示

## [3.0.3] - 2026-02-07

### 修复
- 🐛 修复狙击点位数据解析错误问题 (PR #271)

## [3.0.2] - 2026-02-06

### 新增
- ✉️ 可配置邮件发送者名称 (PR #272)
- 🌐 外国股票支持英文关键词搜索

## [3.0.1] - 2026-02-06

### 修复
- 🐛 修复 ETF 实时行情获取、市场数据回退、企业微信消息分块问题
- 🔧 CI 流程简化

## [3.0.0] - 2026-02-06

### 移除
- 🗑️ **移除旧版 WebUI**
  - 删除基于 `http.server.ThreadingHTTPServer` 的旧版 WebUI（`web/` 包）
  - 旧版 WebUI 的功能已完全被 FastAPI（`api/`）+ React 前端替代
  - `--webui` / `--webui-only` 命令行参数标记为弃用，自动重定向到 `--serve` / `--serve-only`
  - `WEBUI_ENABLED` / `WEBUI_HOST` / `WEBUI_PORT` 环境变量保持兼容，自动转发到 FastAPI 服务
  - `webui.py` 保留为兼容入口，启动时直接调用 FastAPI 后端
  - Docker Compose 中移除 `webui` 服务定义，统一使用 `server` 服务

### 变更
- ♻️ **服务层重构**
  - 将 `web/services.py` 中的异步任务服务迁移至 `src/services/task_service.py`
  - Bot 分析命令（`bot/commands/analyze.py`）改为使用 `src.services.task_service`
  - Docker 环境变量 `WEBUI_HOST`/`WEBUI_PORT` 更名为 `API_HOST`/`API_PORT`（旧名仍兼容）

## [2.3.0] - 2026-02-01

### 新增
- 🇺🇸 **增强美股支持** (Issue #153)
  - 实现基于 Akshare 的美股历史数据获取 (`ak.stock_us_daily()`)
  - 实现基于 Yfinance 的美股实时行情获取（优先策略）
  - 增加对不支持数据源（Tushare/Baostock/Pytdx/Efinance）的美股代码过滤和快速降级

### 修复
- 🐛 修复 AMD 等美股代码被误识别为 A 股的问题 (Issue #153)

## [2.2.5] - 2026-02-01

### 新增
- 🤖 **AstrBot 消息推送** (PR #217)
  - 新增 AstrBot 通知渠道，支持推送到 QQ 和微信
  - 支持 HMAC SHA256 签名验证，确保通信安全
  - 通过 `ASTRBOT_URL` 和 `ASTRBOT_TOKEN` 配置

## [2.2.4] - 2026-02-01

### 新增
- ⚙️ **可配置数据源优先级** (PR #215)
  - 支持通过环境变量（如 `YFINANCE_PRIORITY=0`）动态调整数据源优先级
  - 无需修改代码即可优先使用特定数据源（如 Yahoo Finance）

## [2.2.3] - 2026-01-31

### 修复
- 📦 更新 requirements.txt，增加 `lxml_html_clean` 依赖以解决兼容性问题

## [2.2.2] - 2026-01-31

### 修复
- 🐛 修复代理配置区分大小写问题 (fixes #211)

## [2.2.1] - 2026-01-31

### 修复
- 🐛 **YFinance 兼容性修复** (PR #210, fixes #209)
  - 修复新版 yfinance 返回 MultiIndex 列名导致的数据解析错误

## [2.2.0] - 2026-01-31

### 新增
- 🔄 **多源回退策略增强**
  - 实现了更健壮的数据获取回退机制 (feat: multi-source fallback strategy)
  - 优化了数据源故障时的自动切换逻辑

### 修复
- 🐛 修复 analyzer 运行后无法通过改 .env 文件的 stock_list 内容调整跟踪的股票

## [2.1.14] - 2026-01-31

### 文档
- 📝 更新 README 和优化 auto-tag 规则

## [2.1.13] - 2026-01-31

### 修复
- 🐛 **Tushare 优先级与实时行情** (Fixed #185)
  - 修复 Tushare 数据源优先级设置问题
  - 修复 Tushare 实时行情获取功能

## [2.1.12] - 2026-01-30

### 修复
- 🌐 修复代理配置在某些情况下的区分大小写问题
- 🌐 修复本地环境禁用代理的逻辑

## [2.1.11] - 2026-01-30

### 优化
- 🚀 **飞书消息流优化** (PR #192)
  - 优化飞书 Stream 模式的消息类型处理
  - 修改 Stream 消息模式默认为关闭，防止配置错误运行时报错

## [2.1.10] - 2026-01-30

### 合并
- 📦 合并 PR #154 贡献

## [2.1.9] - 2026-01-30

### 新增
- 💬 **微信文本消息支持** (PR #137)
  - 新增微信推送的纯文本消息类型支持
  - 添加 `WECHAT_MSG_TYPE` 配置项

## [2.1.8] - 2026-01-30

### 修复
- 🐛 修正日志中 API 提供商显示错误 (PR #197)

## [2.1.7] - 2026-01-30

### 修复
- 🌐 禁用本地环境的代理设置，避免网络连接问题

## [2.1.6] - 2026-01-29

### 新增
- 📡 **Pytdx 数据源 (Priority 2)**
  - 新增通达信数据源，免费无需注册
  - 多服务器自动切换
  - 支持实时行情和历史数据
- 🏷️ **多源股票名称解析**
  - DataFetcherManager 新增 `get_stock_name()` 方法
  - 新增 `batch_get_stock_names()` 批量查询
  - 自动在多数据源间回退
  - Tushare 和 Baostock 新增股票名称/列表方法
- 🔍 **增强搜索回退**
  - 新增 `search_stock_price_fallback()` 用于数据源全部失败时
  - 新增搜索维度：市场分析、行业分析
  - 最大搜索次数从 3 增加到 5
  - 改进搜索结果格式（每维度 4 条结果）

### 改进
- 更新搜索查询模板以提高相关性
- 增强 `format_intel_report()` 输出结构

## [2.1.5] - 2026-01-29

### 新增
- 📡 新增 Pytdx 数据源和多源股票名称解析功能

## [2.1.4] - 2026-01-29

### 文档
- 📝 更新赞助商信息

## [2.1.3] - 2026-01-28

### 文档
- 📝 重构 README 布局
- 🌐 新增繁体中文翻译 (README_CHT.md)

### 修复
- 🐛 修复 WebUI 无法输入美股代码问题
  - 输入框逻辑改成所有字母都转换成大写
  - 支持 `.` 的输入（如 `BRK.B`）

## [2.1.2] - 2026-01-27

### 修复
- 🐛 修复个股分析推送失败和报告路径问题 (fixes #166)
- 🐛 修改 CR 错误，确保微信消息最大字节配置生效

## [2.1.1] - 2026-01-26

### 新增
- 🔧 添加 GitHub Actions auto-tag 工作流
- 📡 添加 yfinance 兜底数据源及数据缺失警告

### 修复
- 🐳 修复 docker-compose 路径和文档命令
- 🐳 Dockerfile 补充 copy src 文件夹 (fixes #145)

## [2.1.0] - 2026-01-25

### 新增
- 🇺🇸 **美股分析支持**
  - 支持美股代码直接输入（如 `AAPL`, `TSLA`）
  - 使用 YFinance 作为美股数据源
- 📈 **MACD 和 RSI 技术指标**
  - MACD：趋势确认、金叉死叉信号（零轴上金叉⭐、金叉✅、死叉❌）
  - RSI：超买超卖判断（超卖⭐、强势✅、超买⚠️）
  - 指标信号纳入综合评分系统
- 🎮 **Discord 推送支持** (PR #124, #125, #144)
  - 支持 Discord Webhook 和 Bot API 两种方式
  - 通过 `DISCORD_WEBHOOK_URL` 或 `DISCORD_BOT_TOKEN` + `DISCORD_MAIN_CHANNEL_ID` 配置
- 🤖 **机器人命令交互**
  - 钉钉机器人支持 `/分析 股票代码` 命令触发分析
  - 支持 Stream 长连接模式
- 🌡️ **AI 温度参数可配置** (PR #142)
  - 支持自定义 AI 模型温度参数
- 🐳 **Zeabur 部署支持**
  - 添加 Zeabur 镜像部署工作流
  - 支持 commit hash 和 latest 双标签

### 重构
- 🏗️ **项目结构优化**
  - 核心代码移至 `src/` 目录，根目录更清爽
  - 文档移至 `docs/` 目录
  - Docker 配置移至 `docker/` 目录
  - 修复所有 import 路径，保持向后兼容
- 🔄 **数据源架构升级**
  - 新增数据源熔断机制，单数据源连续失败自动切换
  - 实时行情缓存优化，批量预取减少 API 调用
  - 网络代理智能分流，国内接口自动直连
- 🤖 Discord 机器人重构为平台适配器架构

### 修复
- 🌐 **网络稳定性增强**
  - 自动检测代理配置，对国内行情接口强制直连
  - 修复 EfinanceFetcher 偶发的 `ProtocolError`
  - 增加对底层网络错误的捕获和重试机制
- 📧 **邮件渲染优化**
  - 修复邮件中表格不渲染问题 (#134)
  - 优化邮件排版，更紧凑美观
- 📢 **企业微信推送修复**
  - 修复大盘复盘推送不完整问题
  - 增强消息分割逻辑，支持更多标题格式
  - 增加分批发送间隔，避免限流丢失
- 👷 **CI/CD 修复**
  - 修复 GitHub Actions 中路径引用的错误

## [2.0.0] - 2026-01-24

### 新增
- 🇺🇸 **美股分析支持**
  - 支持美股代码直接输入（如 `AAPL`, `TSLA`）
  - 使用 YFinance 作为美股数据源
- 🤖 **机器人命令交互** (PR #113)
  - 钉钉机器人支持 `/分析 股票代码` 命令触发分析
  - 支持 Stream 长连接模式
  - 支持选择精简报告或完整报告
- 🎮 **Discord 推送支持** (PR #124)
  - 支持 Discord Webhook 推送
  - 添加 Discord 环境变量到工作流

### 修复
- 🐳 修复 WebUI 在 Docker 中绑定 0.0.0.0 (fixed #118)
- 🔔 修复飞书长连接通知问题
- 🐛 修复 `analysis_delay` 未定义错误
- 🔧 启动时 config.py 检测通知渠道，修复已配置自定义渠道情况下仍然提示未配置问题

### 改进
- 🔧 优化 Tushare 优先级判断逻辑，提升封装性
- 🔧 修复 Tushare 优先级提升后仍排在 Efinance 之后的问题
- ⚙️ 配置 TUSHARE_TOKEN 时自动提升 Tushare 数据源优先级
- ⚙️ 实现 4 个用户反馈 issue (#112, #128, #38, #119)

## [1.6.0] - 2026-01-19

### 新增
- 🖥️ WebUI 管理界面及 API 支持（PR #72）
  - 全新 Web 架构：分层设计（Server/Router/Handler/Service）
  - 核心 API：支持 `/analysis` (触发分析), `/tasks` (查询进度), `/health` (健康检查)
  - 交互界面：支持页面直接输入代码并触发分析，实时展示进度
  - 运行模式：新增 `--webui-only` 模式，仅启动 Web 服务
  - 解决了 [#70](https://github.com/ZhuLinsen/daily_stock_analysis/issues/70) 的核心需求（提供触发分析的接口）
- ⚙️ GitHub Actions 配置灵活性增强（[#79](https://github.com/ZhuLinsen/daily_stock_analysis/issues/79)）
  - 支持从 Repository Variables 读取非敏感配置（如 STOCK_LIST, GEMINI_MODEL）
  - 保持对 Secrets 的向下兼容

### 修复
- 🐛 修复企业微信/飞书报告截断问题（[#73](https://github.com/ZhuLinsen/daily_stock_analysis/issues/73)）
  - 移除 notification.py 中不必要的长度硬截断逻辑
  - 依赖底层自动分片机制处理长消息
- 🐛 修复 GitHub Workflow 环境变量缺失（[#80](https://github.com/ZhuLinsen/daily_stock_analysis/issues/80)）
  - 修复 `CUSTOM_WEBHOOK_BEARER_TOKEN` 未正确传递到 Runner 的问题

## [1.5.0] - 2026-01-17

### 新增
- 📲 单股推送模式（[#55](https://github.com/ZhuLinsen/daily_stock_analysis/issues/55)）
  - 每分析完一只股票立即推送，不用等全部分析完
  - 命令行参数：`--single-notify`
  - 环境变量：`SINGLE_STOCK_NOTIFY=true`
- 🔐 自定义 Webhook Bearer Token 认证（[#51](https://github.com/ZhuLinsen/daily_stock_analysis/issues/51)）
  - 支持需要 Token 认证的 Webhook 端点
  - 环境变量：`CUSTOM_WEBHOOK_BEARER_TOKEN`

## [1.4.0] - 2026-01-17

### 新增
- 📱 Pushover 推送支持（PR #26）
  - 支持 iOS/Android 跨平台推送
  - 通过 `PUSHOVER_USER_KEY` 和 `PUSHOVER_API_TOKEN` 配置
- 🔍 博查搜索 API 集成（PR #27）
  - 中文搜索优化，支持 AI 摘要
  - 通过 `BOCHA_API_KEYS` 配置
- 📊 Efinance 数据源支持（PR #59）
  - 新增 efinance 作为数据源选项
- 🇭🇰 港股支持（PR #17）
  - 支持 5 位代码或 HK 前缀（如 `hk00700`、`hk1810`）

### 修复
- 🔧 飞书 Markdown 渲染优化（PR #34）
  - 使用交互卡片和格式化器修复渲染问题
- ♻️ 股票列表热重载（PR #42 修复）
  - 分析前自动重载 `STOCK_LIST` 配置
- 🐛 钉钉 Webhook 20KB 限制处理
  - 长消息自动分块发送，避免被截断
- 🔄 AkShare API 重试机制增强
  - 添加失败缓存，避免重复请求失败接口

### 改进
- 📝 README 精简优化
  - 高级配置移至 `docs/full-guide.md`


## [1.3.0] - 2026-01-12

### 新增
- 🔗 自定义 Webhook 支持
  - 支持任意 POST JSON 的 Webhook 端点
  - 自动识别钉钉、Discord、Slack、Bark 等常见服务格式
  - 支持配置多个 Webhook（逗号分隔）
  - 通过 `CUSTOM_WEBHOOK_URLS` 环境变量配置

### 修复
- 📝 企业微信长消息分批发送
  - 解决自选股过多时内容超过 4096 字符限制导致推送失败的问题
  - 智能按股票分析块分割，每批添加分页标记（如 1/3, 2/3）
  - 批次间隔 1 秒，避免触发频率限制

## [1.2.0] - 2026-01-11

### 新增
- 📢 多渠道推送支持
  - 企业微信 Webhook
  - 飞书 Webhook（新增）
  - 邮件 SMTP（新增）
  - 自动识别渠道类型，配置更简单

### 改进
- 统一使用 `NOTIFICATION_URL` 配置，兼容旧的 `WECHAT_WEBHOOK_URL`
- 邮件支持 Markdown 转 HTML 渲染

## [1.1.0] - 2026-01-11

### 新增
- 🤖 OpenAI 兼容 API 支持
  - 支持 DeepSeek、通义千问、Moonshot、智谱 GLM 等
  - Gemini 和 OpenAI 格式二选一
  - 自动降级重试机制

## [1.0.0] - 2026-01-10

### 新增
- 🎯 AI 决策仪表盘分析
  - 一句话核心结论
  - 精确买入/止损/目标点位
  - 检查清单（✅⚠️❌）
  - 分持仓建议（空仓者 vs 持仓者）
- 📊 大盘复盘功能
  - 主要指数行情
  - 涨跌统计
  - 板块涨跌榜
  - AI 生成复盘报告
- 🔍 多数据源支持
  - AkShare（主数据源，免费）
  - Tushare Pro
  - Baostock
  - YFinance
- 📰 新闻搜索服务
  - Tavily API
  - SerpAPI
- 💬 企业微信机器人推送
- ⏰ 定时任务调度
- 🐳 Docker 部署支持
- 🚀 GitHub Actions 零成本部署

### 技术特性
- Gemini AI 模型（gemini-3-flash-preview）
- 429 限流自动重试 + 模型切换
- 请求间延时防封禁
- 多 API Key 负载均衡
- SQLite 本地数据存储

---

[Unreleased]: https://github.com/ZhuLinsen/daily_stock_analysis/compare/v3.11.0...HEAD
[3.11.0]: https://github.com/ZhuLinsen/daily_stock_analysis/compare/v3.10.1...v3.11.0
[3.10.1]: https://github.com/ZhuLinsen/daily_stock_analysis/compare/v3.10.0...v3.10.1
[3.10.0]: https://github.com/ZhuLinsen/daily_stock_analysis/compare/v3.9.0...v3.10.0
[3.9.0]: https://github.com/ZhuLinsen/daily_stock_analysis/compare/v3.8.0...v3.9.0
[3.8.0]: https://github.com/ZhuLinsen/daily_stock_analysis/compare/v3.7.0...v3.8.0
[3.7.0]: https://github.com/ZhuLinsen/daily_stock_analysis/compare/v3.6.0...v3.7.0
[3.6.0]: https://github.com/ZhuLinsen/daily_stock_analysis/compare/v3.5.0...v3.6.0
[3.5.0]: https://github.com/ZhuLinsen/daily_stock_analysis/compare/v3.4.10...v3.5.0
[3.4.10]: https://github.com/ZhuLinsen/daily_stock_analysis/compare/v3.4.9...v3.4.10
[3.4.9]: https://github.com/ZhuLinsen/daily_stock_analysis/compare/v3.4.8...v3.4.9
[3.4.8]: https://github.com/ZhuLinsen/daily_stock_analysis/compare/v3.4.7...v3.4.8
[3.4.7]: https://github.com/ZhuLinsen/daily_stock_analysis/compare/v3.4.0...v3.4.7
[3.4.0]: https://github.com/ZhuLinsen/daily_stock_analysis/compare/v3.3.22...v3.4.0
[3.3.22]: https://github.com/ZhuLinsen/daily_stock_analysis/compare/v3.3.12...v3.3.22
[3.3.12]: https://github.com/ZhuLinsen/daily_stock_analysis/compare/v3.2.11...v3.3.12
[3.2.11]: https://github.com/ZhuLinsen/daily_stock_analysis/compare/v3.2.10...v3.2.11
[2.3.0]: https://github.com/ZhuLinsen/daily_stock_analysis/compare/v2.2.5...v2.3.0
[2.2.5]: https://github.com/ZhuLinsen/daily_stock_analysis/compare/v2.2.4...v2.2.5
[2.2.4]: https://github.com/ZhuLinsen/daily_stock_analysis/compare/v2.2.3...v2.2.4
[2.2.3]: https://github.com/ZhuLinsen/daily_stock_analysis/compare/v2.2.2...v2.2.3
[2.2.2]: https://github.com/ZhuLinsen/daily_stock_analysis/compare/v2.2.1...v2.2.2
[2.2.1]: https://github.com/ZhuLinsen/daily_stock_analysis/compare/v2.2.0...v2.2.1
[2.2.0]: https://github.com/ZhuLinsen/daily_stock_analysis/compare/v2.1.14...v2.2.0
[2.1.14]: https://github.com/ZhuLinsen/daily_stock_analysis/compare/v2.1.13...v2.1.14
[2.1.13]: https://github.com/ZhuLinsen/daily_stock_analysis/compare/v2.1.12...v2.1.13
[2.1.12]: https://github.com/ZhuLinsen/daily_stock_analysis/compare/v2.1.11...v2.1.12
[2.1.11]: https://github.com/ZhuLinsen/daily_stock_analysis/compare/v2.1.10...v2.1.11
[2.1.10]: https://github.com/ZhuLinsen/daily_stock_analysis/compare/v2.1.9...v2.1.10
[2.1.9]: https://github.com/ZhuLinsen/daily_stock_analysis/compare/v2.1.8...v2.1.9
[2.1.8]: https://github.com/ZhuLinsen/daily_stock_analysis/compare/v2.1.7...v2.1.8
[2.1.7]: https://github.com/ZhuLinsen/daily_stock_analysis/compare/v2.1.6...v2.1.7
[2.1.6]: https://github.com/ZhuLinsen/daily_stock_analysis/compare/v2.1.5...v2.1.6
[2.1.5]: https://github.com/ZhuLinsen/daily_stock_analysis/compare/v2.1.4...v2.1.5
[2.1.4]: https://github.com/ZhuLinsen/daily_stock_analysis/compare/v2.1.3...v2.1.4
[2.1.3]: https://github.com/ZhuLinsen/daily_stock_analysis/compare/v2.1.2...v2.1.3
[2.1.2]: https://github.com/ZhuLinsen/daily_stock_analysis/compare/v2.1.1...v2.1.2
[2.1.1]: https://github.com/ZhuLinsen/daily_stock_analysis/compare/v2.1.0...v2.1.1
[2.1.0]: https://github.com/ZhuLinsen/daily_stock_analysis/compare/v2.0.0...v2.1.0
[2.0.0]: https://github.com/ZhuLinsen/daily_stock_analysis/compare/v1.6.0...v2.0.0
[1.6.0]: https://github.com/ZhuLinsen/daily_stock_analysis/compare/v1.5.0...v1.6.0
[1.5.0]: https://github.com/ZhuLinsen/daily_stock_analysis/compare/v1.4.0...v1.5.0
[1.4.0]: https://github.com/ZhuLinsen/daily_stock_analysis/compare/v1.3.0...v1.4.0
[1.3.0]: https://github.com/ZhuLinsen/daily_stock_analysis/compare/v1.2.0...v1.3.0
[1.2.0]: https://github.com/ZhuLinsen/daily_stock_analysis/compare/v1.1.0...v1.2.0
[1.1.0]: https://github.com/ZhuLinsen/daily_stock_analysis/compare/v1.0.0...v1.1.0
[1.0.0]: https://github.com/ZhuLinsen/daily_stock_analysis/releases/tag/v1.0.0
- [修复] 实时行情补充字段变量作用域问题 — 修复 `supplement_attempts` 变量在循环开始前未初始化导致的潜在 `UnboundLocalError`，确保字段补充逻辑稳定运行
- [修复] 数据源配置验证缺失 — 新增实时行情数据源配置有效性检查，无效数据源名称会在日志中明确警告并跳过，避免配置错误被静默忽略
- [改进] 异步任务元数据传递完整性 — `original_query` 和 `selection_source` 参数现在完整传递到分析服务层并包含在响应中，用于用户行为追踪和审计
- [新功能] 集成 Interactive Brokers (IBKR) 数据源 — 支持美股/港股/A股实时行情，自动计算量比（基于历史5日均量），完全免费（需要 IBKR 账户和本地运行 TWS/Gateway）
