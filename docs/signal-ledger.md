# 信号事实账本（Signal Ledger）设计 v5（缩小版）

> 状态：**已实现**（`src/services/signal_ledger_service.py`、`src/services/signal_ledger_report.py`、`src/storage.py` `SentinelAlertLog`）。v1–v4 审查结论见本地 `.claude/reviews/`；v4 相对 v3 的修订见 §10，v5 相对 v4 的修订见 §11，实现与设计的差异见 §12。
>
> **行号说明**：本文中的 `文件:行号` 是设计时的位置，实现后已整体后移；以文中给出的函数名为准（如 `_build_event`、`check_once`、`_check_afterhours_shocks`、`on_position_changed`、`_build_emergency_diagnosis`）。`_build_emergency_diagnosis` 实际对 `meta["ai_fallback"]` 无条件写入 `not bool(ai_advice)`。
>
> **怎么用**：服务器上 `docker exec stock-analyzer python -m src.services.signal_ledger_report --since 2026-12-26`（只读；`--symbol`、`--days`、`--format csv`、`--sample 3`、`--output 文件` 可选）。关闭记录：`.env` 中 `SIGNAL_LEDGER_ENABLED=false`（热加载）。

## 1. 目标与边界

**目标**：把"系统说了什么"和"价格之后实际怎么走"并排列出，供用户人工核对推荐准确度。

**硬约束**

1. 只记录、不交易：不调用券商接口，不改持仓。
2. 不改变任何判断逻辑。允许的改动只有：给事件 dict 与盯盘计划 dict 追加**被动字段**（任何判断都不读取）。
3. 不新增网络请求、定时任务或线程。后续走势只读已有的 `stock_daily` 与 `backtest_results`。
4. 写入失败不影响主流程：每只股票的提醒发送完、在 `_SENTINEL_LOCK` 之外立即写入该股票的记录（经 `DatabaseManager._run_write_transaction`，沿用其 SQLite 锁冲突重试）；整轮共享一个"数据库失败"标志，首次数据库异常后本轮不再尝试，并用 warning 列出本轮跳过的条数与股票/类型；单条记录的序列化错误只跳过该条。账本相关的深拷贝、字段附加、写库全部在账本自己的 try/except 内，任何失败只放弃记录，提醒照发。
5. 只记事实，不下结论：不新增胜率等统计；现有回测（`backtest_results`）结论原样展示并注明来源与口径。

## 2. 覆盖范围（从代码枚举）

| 输出 | 来源 | 处理 |
| --- | --- | --- |
| 哨兵入场提醒 `breakout_buy`、`pullback_buy` | `src/services/intraday_sentinel_service.py:1423`（breakout）、`:1541`（pullback） | 记录 |
| 哨兵预警 `knife_intercept`、`intraday_emergency` | `:1566`、`:1614` | 记录 |
| 盘后快讯 `afterhours_flash` | `:1721`（`_check_afterhours_shocks`） | 记录 |
| 持仓提醒 `hard_stop`、`trailing_profit_exit`、`take_profit_1`、`trailing_stop_up`（三阶 `:1216` / 二阶 `:1255`）、`breakeven_guard` | `:1173`–`:1273` | 记录；持仓指用户在系统内登记的持仓（`PositionTrackerService`），不是券商真实持仓 |
| 个股分析决策（定时、Telegram 按需、Web/API） | `analysis_history` + `backtest_results`（已有） | 只读展示（§6）。**没有可靠的"用户实收原文"**：`reports/*.md` 会被同时段后续运行覆盖、不含 Telegram 按需分析，单股推送模式下内容也不同 |
| 选股晋级推送、选后监控 6 种告警（`stop_breach` 等） | `main.py:1205-1215`、`src/services/screener_monitor_service.py:116-154` | 不记录：已有独立账本 `data/screener_picks.jsonl`（`src/services/screener_learning_service.py:199`） |
| Agent 价格/量能告警 | `src/agent/events.py:443` | 不记录：独立链路 |
| 周报 | `src/services/weekly_review_service.py:262-289` | 不记录：统计汇总 |
| Telegram 按钮回执 | `bot/platforms/telegram_poller.py:472-479`、`:506-512` | 不记录：用户操作回执 |
| 大盘复盘仓位建议 | `src/market_analyzer.py` | 不记录：无结构化字段 |
| Telegram 快捷面板 | `main.py:862` 起 | 不记录：查询展示 |

## 3. 新表 `sentinel_alert_log`（模型定义在 `src/storage.py`，由 `create_all` 建表）

| 字段 | 类型 | 说明 |
| --- | --- | --- |
| `id` | Integer PK | |
| `triggered_at_utc` | DateTime | 本轮哨兵时刻（`check_once` 的 `current_et`；盘后路径新增可选参数 `now_et`，缺省取当前时间）转 UTC，naive 存储 |
| `trading_day` | String(10), index | 美东交易日 |
| `symbol` | String(32), index | `canonical_stock_code` 后的代码 |
| `kind` / `sub_kind` | String(32) | `sub_kind` 仅 `trailing_stop_up` 为 `tier2` / `tier3` |
| `price` | Float | 事件价格（本轮快照价） |
| `message` | Text | **发送前**的提醒原文（发送时还会做 Markdown 转换，失败回退纯文本） |
| `details_json` | Text | §4.2；`json.dumps(..., default=str)` |
| `watch_before_json` / `trail_before_json` | Text | 本轮评估前深拷贝的盯盘计划 / `position_trails[sym]`。注意：`_evaluate_symbol` 在判断前还会改写部分价位，**触发时实际展示的价位以 `details.shown_*` 为准** |
| `trigger_level_origin` | String(16) | 触发该提醒的**入场价位**来源：`breakout_buy` 取 `level_origin.breakout_buy`，`pullback_buy` 取 `level_origin.pullback`；值为 `analysis` / `bootstrap` / `unknown`（§4.1-5）。其他 kind 为空，止损/目标以 `details.shown_*` 为准。注意：`analysis` 表示"由分析报告挂载"，分析里的 `intraday_watch` 本身以规则兜底值为底再用模型输出覆盖（`src/core/trade_plan.py` `merged_watch`），因此价位可能是模型给的，也可能是规则算的，无法区分；`bootstrap` 表示哨兵在没有分析计划时自行按规则生成 |
| `source_query_id` | String(64) | 计划最近一次由分析挂载时的 `query_id`；关联 `analysis_history` 用 `(query_id, code)` |
| `buttons_mode` | String(32) | |
| `sent_with_keyboard` / `sent_broadcast` | Boolean, nullable | `sent_with_keyboard`：Telegram 带按钮发送成功；`sent_broadcast`：带按钮失败或无按钮时 `notifier.send` 群发成功（群发也包含 Telegram，只是没有按钮）。NULL 表示未知（例如测试替身） |
| `created_at` | DateTime | 写入时间（本地时间，仅排查用） |

不设唯一约束，重复提醒全部保留（`trailing_stop_up` 三阶最多每 45 分钟一次）。

## 4. 捕获点与改动

### 4.1 改动清单（均为被动字段）

1. `_build_event(...)` 增加可选参数 `details=None`、`sub_kind=None`，写入事件 dict。不传时返回值逐字段不变。
2. `_dispatch_alert(event)`：返回类型仍为 `None`；在 `if not msg` 之前初始化 `sent_tg = sent_other = False`，在 `finally` 中（本身再包一层 try）写 `event["sent_with_keyboard"]`、`event["sent_broadcast"]`。
3. `check_once`：
   - 调用 `_evaluate_symbol` 前，在账本 try 内深拷贝 `watch` 与 `state["position_trails"].get(sym)`。
   - 评估后在账本 try 内给该股票每个事件追加 `trading_day`、`triggered_at`、`watch_before`、`trail_before`，以及 `snap.get("regular_high")`、`snap.get("regular_low")`、`snap.get("intraday_vwap")`、`snap.get("intraday_rvol")`、`macro_banner=macro_high_risk_banner`。
   - 出锁后照常逐条 `_dispatch_alert`，然后立即 `record_sentinel_alerts(该股事件, round_state)`。
4. `_check_afterhours_shocks`：新增可选参数 `now_et`，`check_once` 调用时传 `now_et=current_et`；每条事件发送后立即记录（watch 取 `:1676` 的 `watch`）。
5. 入场价位来源（被动字段 `watch["level_origin"] = {"breakout_buy": ..., "pullback": ...}`）：
   - `register_analysis_watch`：有值的入场价位记 `analysis`，否则 `bootstrap`（挂载修正不改入场价位）；同时追加 `source_query_id = getattr(result, "query_id", None)`。
   - `_bootstrap_watch_entry`：两者均为 `bootstrap`。
   - `on_position_changed` 清仓分支（`:730-751`）：被写回的原价位沿用原来源；未写回（原值为空）的字段记 `bootstrap`；同时恢复 `source_query_id`。
   - 缺 `level_origin` 的旧计划（上线前挂载）记 `unknown`。
6. `_build_emergency_diagnosis`：增加可选出参 `meta: Optional[dict] = None`，在确定性兜底分支（`:1916` 附近）写 `meta["ai_fallback"] = True`；返回值类型不变。
7. 开关 `SIGNAL_LEDGER_ENABLED`（默认 `true`）：`Config` 增加字段与读取，并加入 `refresh_runtime_settings` 热加载（与同类开关一致）；同步 `.env.example`、`docker/env.server.example`、本文档、`docs/CHANGELOG.md`。

### 4.2 `details_json`（取自调用点已有变量）

| kind | 字段（调用点变量名） |
| --- | --- |
| `breakout_buy` / `pullback_buy` | `shown_stop=stop_ref`、`shown_target=tp_ref`、`sizing_summary`（仅 `sizing.get("ready")` 为真时取 `summary_text`，否则 null） |
| `knife_intercept` | `pullback_low=pb_low` |
| `intraday_emergency` | `ret_15m`、`headline=breaking_headline`、`ai_fallback`（经 `meta`）；按钮模式 `btn_mode` 记在独立列 `buttons_mode` |
| `afterhours_flash` | `post_price`、`reg_close`、`ah_gap_pct`、`earnings=earn`、`headline` |
| `hard_stop` / `trailing_profit_exit` | `shown_stop=hard_stop`、`avg_cost` |
| `take_profit_1` | `shown_target=tp1`、`shown_stop=watch["hard_stop"]`（更新后）、`avg_cost` |
| `trailing_stop_up` | `shown_stop=cand_stop`、`peak_price=highest_price`、`avg_cost` |
| `breakeven_guard` | `shown_stop=be_stop`、`avg_cost` |

`check_once` 路径的事件另含 §4.1 第 3 条的 `reg_high` 等快照字段。

## 5. 前视偏差规则（D0 / D1 定义）

只有日线时，D0 的最高/最低可能发生在提醒或分析之前。"D1"一律取"第一根 `date >` 参照日的日线"，不按日历推算。

| 记录 | 判定依据 | 第一根"之后"K 线 | D0 的展示 |
| --- | --- | --- | --- |
| 盘中提醒（`check_once`） | 事件来源 | D0 | 只列"提醒时已有区间 `reg_low`–`reg_high`"、"D0 全天开高低收"与"D0 收盘相对提醒价"；不判断提醒后是否创新高/新低，也不与展示止损/目标比较（见 §12） |
| `afterhours_flash` | 事件来源 | D1 | D0 不参与 |
| 盘前分析 | 直接调用 `BacktestRepository.is_premarket_analysis`（`src/repositories/backtest_repo.py:324`，与现有回测判定一致：`before_regular_open` → `market_session` → `session_label`） | D0 | 可直接比较 |
| 盘中分析 | 快照 `market_session=="trading"` | D0 | 标"D0 含分析前走势"，只陈述收盘相对分析时价格 |
| 盘后 / 休市 / 时段未知（含快照缺失） | 其余情况 | D1 | D0 不参与 |
| 快照缺少 `analysis_date` 的旧记录 | 快照无 `analysis_date` | 参照日取快照日期、`raw_result.analysis_date`、`created_at` 日期中最晚者，之后按 D1 | D0 不参与 |

D1 及以后：列开高低收；同一天同时满足"最高 ≥ 展示目标"与"最低 ≤ 展示止损"时原样列出，标"同日先后不可判定（仅有日线）"。

## 6. 决策部分（复用现有回测，不新增统计）

- 标题"系统生成的分析（不保证已推送，也不等于你收到的原文）"；列出 `id`、`report_type`、`created_at`、`query_id`。
- 不去重：同股同日多条全部列出并按 `id` 排序（`created_at` 跨容器时区不一致，不用于排序）；标注哪一条有回测结果。
- 分析日：`BacktestRepository.parse_analysis_date_from_snapshot` → `raw_result.analysis_date`（`src/analyzer.py:982`）→ `created_at.date()`（标"按写入容器本地时间推断"）。`enhanced_context.date` 回退值是最后一根 K 线日期，报表标注。
- 计划价位：报告中的 `battle_plan`（`sniper_points` / `trade_plan` / `intraday_watch`）。哨兵挂载时会修正部分价位（`register_analysis_watch` `:450-457`、`:567-585`），提醒触发时的实际价位见提醒记录的 `details.shown_*`。
- 现有回测：按 `analysis_history_id` 关联 `backtest_results`，按 `engine_version` 与 `eval_window_days` 分行，原样显示 `start_price`（起点价）、`eval_status`、`direction_correct`、`stock_return_pct`，标"来源：系统现有回测，口径见 `BacktestService`"（盘前取信号价、盘后跳空取盘后价，部分情况按次日开盘入场）。
- 提醒关联：`source_query_id` 在 `(query_id, code)` 上查不到时标"分析未入库"。

## 7. 报表模块 `src/services/signal_ledger_report.py`

- 运行：`python -m src.services.signal_ledger_report --since 2026-12-26 [--until ...] [--symbol SPCX] [--days 5] [--format md|csv] [--sample 3]`；服务器上 `docker exec stock-analyzer python -m src.services.signal_ledger_report ...`。
- 启动先 `setup_env()`，用 `create_engine` 建独立只读连接，**不**实例化 `DatabaseManager`（其初始化会执行 `create_all` 与迁移）：
  - SQLite：解析 `get_db_url()` 得到文件路径，构造 `sqlite:///file:<URL 编码的绝对路径>?mode=ro&uri=true`。
  - PostgreSQL：`create_engine(url, poolclass=NullPool).execution_options(postgresql_readonly=True)`，每个事务以 `BEGIN READ ONLY` 开始，**不**改会话默认值（避免在事务级连接池上把只读设置泄漏给主程序）；启动时执行 `SHOW transaction_read_only`，不为 `on` 则退出。
- 代码匹配：各表代码先 `canonical_stock_code`。
- 日线可信度提示（只提示，不修正）：每行显示 `data_source` 与 `updated_at`；声明 `stock_daily` 每次刷新会 upsert 近 220 天、历史 K 线可能被改写；Alpaca SIP 与 IEX 兜底都记为 `AlpacaFetcher` 无法区分；Alpaca 为拆股复权（`adjustment=split`）、yfinance 为分红复权（`auto_adjust=True`），提醒价为未复权价；复用 `BacktestService._has_suspicious_jump` 标疑似拆股窗口；盘中提醒若 D0 最高 < `reg_high` 或最低 > `reg_low`，标"日线口径不一致"。
- 缺日线原因：当日尚未收盘（盘中不写当日日线，`pipeline.py:275-285`）；股票不在 `STOCK_LIST`（仅因持仓被监控的股票不刷新日线）；数据源失败。
- `--sample N`：随机抽 N 条供人工核对。

## 8. 已知限制

1. 只有日线，盘中提醒之后当日的先后顺序不可知（§5 已规避）。
2. 日线口径与可改写性见 §7。
3. `price` 是哨兵 5 分钟一轮的快照价，不是用户成交价。
4. 上线前的历史提醒不回填。
5. 写库与每日定时分析共用调度器单线程（`src/scheduler.py:321-333`）；按股即时写入、整轮首次失败即停止可限制影响；可用 `SIGNAL_LEDGER_ENABLED=false` 关闭（热加载生效）。PostgreSQL 连接无 `connect_timeout`（`src/storage.py:818-825`）为既有情况，本次不改。
6. 个股决策没有可靠的用户实收原文（§2）；如需要，须另行存档推送内容，不在本次范围。
7. 分析时段判定依赖 `SAVE_CONTEXT_SNAPSHOT=true`（默认）；关闭后报表只能按 D1 处理全部分析，报表头部会提示该开关状态。
8. SQLite 部署下写库遇锁冲突会重试；每轮哨兵的账本写入累计超过 10 秒（`ROUND_TIME_BUDGET_S`）即停止本轮后续记录，因此同轮后续股票的提醒最多额外延迟约 10 秒加一次写入的重试时间（busy_timeout 5 秒 × 3 次）。
9. 首次部署时三个容器并发 `create_all` 可能在 PostgreSQL 上偶发建表冲突，`DatabaseManager.get_instance` 会重试；记录时的建表异常按数据库失败处理（只放弃记录）。

## 9. 测试

实际覆盖（`tests/test_signal_ledger.py`、`tests/test_signal_ledger_report.py`）：

- 走真实评估路径入账并核对"展示的止损/目标与提醒原文一致"：`breakout_buy`、`hard_stop`、`trailing_stop_up`（tier2 / tier3）、`take_profit_1`、`breakeven_guard`、`afterhours_flash`；`pullback_buy` 经替身事件入账。
- 尚未单独写入账测试：`knife_intercept`、`intraday_emergency`、`trailing_profit_exit`（其 `details` 字段已由代码审查逐一核对与提醒原文一致；`_build_emergency_diagnosis` 的 `ai_fallback` 有单测）。

设计时的测试要求：

- 10 种 kind（`trailing_stop_up` 两种 sub_kind）各至少一条：表中一行，`message`、`details`、`watch_before`、`trail_before`、`trigger_level_origin`、`source_query_id`、发送结果正确。
- `_build_event` 不传新参数时返回值逐字段不变；`check_once` 返回的事件列表长度与顺序不变（事件 dict 仅新增字段）。
- 现有测试中替换 `_dispatch_alert` 的写法（`tests/test_us_premarket_and_sentinel.py` 共 21 处）不受影响：`sent_*` 记为 NULL。
- `notifier` 构造抛异常时 `_dispatch_alert` 不再抛出新异常。
- 清仓重建后：原分析无突破价时 `level_origin.breakout_buy == "bootstrap"`，有则保留 `analysis`。
- 快照缺少 `regular_high` 等键时提醒照常发送。
- 第 2 只股票评估抛异常时，第 1 只股票的提醒已入账。
- 写库异常、序列化异常、发送异常、开关关闭：提醒照常发送，主流程无异常；序列化异常只丢该条。
- `on_position_changed` 重建 watch 后 `source_query_id` 保留。
- `_build_emergency_diagnosis` 兜底分支写 `meta["ai_fallback"]`；不传 `meta` 时行为不变。
- 报表：§5 每一行规则；D1 取第一根 `date >` 参照日的日线；同日双触及；缺数据原因；口径不一致；canonical 匹配；普通/Agent/无快照的分析日与时段解析；`backtest_results` 多版本分行；`(query_id, code)` 关联与"分析未入库"；SQLite 只读连接拒绝写入。
- 现有测试全部通过。

## 10. 相对 v3 的修订（v3 审查 5 MAJOR / 13 MINOR）

| 发现 | v4 处理 |
| --- | --- |
| M1 中途异常丢记录 | §1.4、§4.1-3：按股即时写入 |
| M2 返回 tuple 打断测试 | §4.1-2：返回 None，`finally` 写回事件 |
| M3 追溯不可靠 | §3 `watch_source` 语义；§4.1-5 恢复 `source_query_id`；§6 "分析未入库" |
| M4 时段规则不完整 | §5 按 `before_regular_open` / `market_session` 三分，缺失按 D1 |
| M5 reports 不是实收原文 | §2、§6、§8.6 |
| m6 行号 | §2 |
| m7 盘后时刻 / 行号 | §3、§4.1-4 |
| m8 只读连接写法 | §7 |
| m9 回测多版本 | §6 |
| m10 去重 | §6 不去重、按 id 排序 |
| m11 返回值措辞 | §9 |
| m12 变量名 | §4.1-3、§4.2 |
| m13 watch_before 含义 | §3 |
| m14 序列化错误 | §1.4、§3 |
| m15 复权说明 | §7 |
| m16 热加载 / 配置同步 | §4.1-7 |
| m17 缺日线原因 | §7 |
| m18 query_id 关联 | §3、§6 |

## 11. 相对 v4 的修订（v4 审查 2 MAJOR / 9 MINOR）

| 发现 | v5 处理 |
| --- | --- |
| M1 清仓重建后 `watch_source=analysis` 不成立 | §3 改为 `trigger_level_origin`；§4.1-5 逐价位记录来源 |
| M2 PostgreSQL 会话级只读不可靠且可能泄漏 | §7 改为事务级 `postgresql_readonly` + NullPool + 启动校验 |
| m3 `finally` 引用未定义变量 | §4.1-2 |
| m4 附加字段无保护、下标取值 | §1.4、§4.1-3 |
| m5 盘前判定与回测不一致 | §5 直接调用 `is_premarket_analysis` |
| m6 `sent_other` 含义 | §3 改名并写明含义 |
| m7 盘后时刻传递 | §4.1-4 |
| m8 首次失败丢记录不可见 | §1.4 复用 `_run_write_transaction`、warning 列出跳过项；§8.8 |
| m9 `SAVE_CONTEXT_SNAPSHOT` 依赖 | §8.7 |
| m10 并发建表冲突 | §8.9 |
| m11 测试数量 | §9 |

## 12. 实现与设计的差异

- 事件 dict 上的账本字段统一加 `ledger_` 前缀（`ledger_trading_day`、`ledger_triggered_at`、`ledger_watch_before`、`ledger_trail_before`），避免与现有键冲突；`details`、`sub_kind`、`buttons_mode` 只在调用方传入 `details`/`sub_kind` 时才出现在 `_build_event` 的返回值中（10 个调用点都已传入）。
- `details` 比 §4.2 多记几项调用点已有的值：`breakout_buy` 记 `breakout_trigger`；`pullback_buy` 记 `pullback_low/high` 与 `setup`（`support_stabilized` / `dip_reclaim`）；`knife_intercept` 记 `pullback_high`；`intraday_emergency` 记 `is_price_spike`、`avg_cost`；`trailing_profit_exit` 记 `peak_price`；`afterhours_flash` 记 `avg_cost`。
- `level_origin` 在分析未给出该入场价位时记 `none`（该类型不会触发，因此不会出现在提醒记录中）。
- 盘中提醒的 D0 严格按 §5：只列提醒时已有区间、D0 全天开高低收、D0 收盘相对提醒价，**不**与展示止损/目标比较（提醒时区间来自四舍五入、可能为 IEX 单一交易所口径的快照，无法据日线证明先后）；"日线口径不一致"只在差异超过 max(0.3%, 0.02 美元) 时标注。
- 快照缺少 `analysis_date` 的旧记录（2026-10-29 前）一律按 D1 处理并注明，避免把分析前一交易日当作 D0。
- 现有回测显示 `backtest_results.start_price`（起点价，口径见 `BacktestService`），不再写死"起点 = D0 收盘"。
- 报表读取 `analysis_history` 分两步：先只取 `id`/`code` 过滤美股，再逐条读取所需列，从不加载 `news_content`。
- CSV 输出把报表头部说明（数据口径、开关状态、读取失败、抽样）写成 `#` 注释行。
- 本文行号以提交时的代码为准，后续改动可能偏移。
