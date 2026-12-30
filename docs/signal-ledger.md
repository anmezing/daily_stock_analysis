# 信号事实账本（Signal Ledger）设计 v5（缩小版）

> 状态：**已实现**（`src/services/signal_ledger_service.py`、`src/services/signal_ledger_report.py`、`src/storage.py` `SentinelAlertLog`）。v1–v4 审查结论见本地 `.claude/reviews/`；v4 相对 v3 的修订见 §10，v5 相对 v4 的修订见 §11，实现与设计的差异见 §12。
>
> **行号说明**：本文中的 `文件:行号` 是设计时的位置，实现后已整体后移；以文中给出的函数名为准（如 `_build_event`、`check_once`、`_check_afterhours_shocks`、`on_position_changed`、`_build_emergency_diagnosis`）。`_build_emergency_diagnosis` 实际对 `meta["ai_fallback"]` 无条件写入 `not bool(ai_advice)`。
>
> **查一次回踩**　先用 [§7 的只读命令](#7-只读查询)核对发送结果，再看 [§4.3 的事件字段](#43-盘中回踩事件)与[分钟回测的逐源核验和分母](decision-experiments.md#61-查询回踩影子对照)。只需已有账本和归档，无需更改配置。

## 1. 目标与边界

**目标**：把"系统说了什么"和"价格之后实际怎么走"并排列出，供用户人工核对推荐准确度。

**硬约束**

1. 只记录、不交易：不调用券商接口，不改持仓。
2. 账本字段不参与实盘判断。回踩影子只在原规则生成事件后记录，供离线对照。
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
| `triggered_at_utc` | DateTime | 盘中逐股提醒：该股实际判断完成的时刻（本轮开始时刻 + 本轮已耗时；耗时从取本轮时刻那一刻起算，宏观请求、持仓核对和前一组取价都计入，`details.timing_clock="round_call"`），本轮开始时刻另存在 `details.round_started_et`，判断时刻在 `details.decided_et`，`details.timing_basis="decision"`，所用行情尾根是否未收在 `details.tail_bar_is_partial`；行情提示、失联提示与盘后路径仍为本轮哨兵时刻（盘后可选参数 `now_et`，缺省取当前时间）。转 UTC，naive 存储。此前的旧记录没有 `timing_basis`，为本轮开始时刻 |
| `trading_day` | String(10), index | 美东交易日 |
| `symbol` | String(32), index | `canonical_stock_code` 后的代码 |
| `kind` / `sub_kind` | String(32) | `sub_kind`：`trailing_stop_up` 为 `tier2` / `tier3`；只记录候选为 `rejected_reward_risk`；`risk_recap` 为原提醒的 kind；`afterhours_flash` 再次提醒为 `reversal` / `escalation` / `earnings_update`；`quote_feed` 为 `lost` / `recovered` / `mixed` |
| `price` | Float | 事件价格（本轮快照价） |
| `message` | Text | **发送前**的提醒原文（发送时还会做 Markdown 转换，失败回退纯文本） |
| `details_json` | Text | §4.2；`json.dumps(..., default=str)` |
| `watch_before_json` / `trail_before_json` | Text | 本轮评估前深拷贝的盯盘计划 / `position_trails[sym]`。注意：`_evaluate_symbol` 在判断前还会改写部分价位，**触发时实际展示的价位以 `details.shown_*` 为准** |
| `trigger_level_origin` | String(16) | 触发该提醒的**入场价位**来源：`breakout_buy` 取 `level_origin.breakout_buy`，`pullback_buy` 取 `level_origin.pullback`；值为 `analysis` / `bootstrap` / `unknown`（§4.1-5）。其他 kind 为空，止损/目标以 `details.shown_*` 为准。注意：`analysis` 表示"由分析报告挂载"，分析里的 `intraday_watch` 本身以规则兜底值为底再用模型输出覆盖（`src/core/trade_plan.py` `merged_watch`），因此价位可能是模型给的，也可能是规则算的，无法区分；`bootstrap` 表示哨兵在没有分析计划时自行按规则生成 |
| `source_query_id` | String(64) | 计划最近一次由分析挂载时的 `query_id`；关联 `analysis_history` 用 `(query_id, code)` |
| `buttons_mode` | String(32) | |
| `sent_with_keyboard` / `sent_broadcast` | Boolean, nullable | `sent_with_keyboard`：Telegram 带按钮发送成功；`sent_broadcast`：带按钮失败或无按钮时 `notifier.send` 群发成功（群发也包含 Telegram，只是没有按钮）。NULL 表示未知（例如测试替身） |
| `event_id` | String(16), index, nullable | 交易事件号。发送失败后重试的同一提醒沿用同一个事件号（`attempt` 递增），报表与回测按事件号合并为一个信号；带按钮提醒的按钮也带此号，登记成交时据此找回提醒展示的止损/目标 |
| `attempt` | Integer, nullable | 同一事件的第几次发送尝试（从 1 开始） |
| `record_only` | Boolean, nullable | `true`：只记录、未推送的候选（如按现价含成本盈亏比不足被拒的买点），供回测评估过滤规则本身；旧记录为 NULL |
| `created_at` | DateTime | 写入时间（本地时间，仅排查用） |

不设唯一约束，重复提醒全部保留（`trailing_stop_up` 三阶最多每 45 分钟一次）。`event_id` / `attempt` / `record_only` 三列由 `_run_schema_migrations` 追加，旧库升级后自动补列，旧记录为 NULL。

新增事件种类（2026-12 准确性复核）：

| kind | 含义 | 是否推送 |
| --- | --- | --- |
| `stop_touch` | 持仓首次触及保护线（或两次检查之间盘中曾跌破），尚未满足正式止损确认条件。`details.touch_timing`：`now`（本次报价触线）、`between_polls`（上次检查之后才开始的K线跌破）、`uncertain`（跌破发生在跨越上次检查时刻的那根K线内，可能早于上次检查，提示写“具体时间待核验”） | 推送（预警），与 `hard_stop` 分开统计；分钟回测按假设退出（`warning`）统计 |
| `stop_unverified` | 行情缺时间/时间晚于当前，报价低于保护线；系统不据此改动峰值、保护线或确认状态 | 推送（待核验） |
| `breakout_confirm` / `breakout_failed` | 突破触价那根 5 分钟K线收盘后的复核：只看**触价那根**K线自己的收盘（`details.touch_bar` / `touch_bar_close`），站稳且按现价盈亏比仍足够为确认，否则为未确认/假突破。错过轮询时，后来某根K线收在触发位上方不算原触价的确认，记为未确认并注明“重新突破”（`details.re_breakout_after_failed_touch=true`），是否按重新突破入场由之后的规则单独判断。行情里已有触价之后的K线、却没有触价那根（换源或缺数据），或没有逐根数据而已完成根数比触价时多出不止一根时，无法证明哪根收盘属于原触价：记为“突破收线待核验”（`breakout_failed`，`touch_bar_verified=false`，`touch_bar_close` 为空），只观察。有逐根数据时（全天已收线K线）只按触价那一行判断：有这一行就用它的收盘；没有这一行但已有更晚的K线为待核验；最新一行仍早于触价那根（如补回了更早的K线）说明触价那根还没收线，继续等待，补回旧数据不会产生确认。没有逐根数据时先按快照里最后一根已收线K线的开始时刻核对归属（尾根未收时为最新时刻前一根，已收线时为最新那根）：与触价那根一致才确认，更晚则待核验，更早说明触价那根还没收线、继续等待；快照也没有时间信息时才按已完成根数判断。核对依据记在 `details.touch_bar_evidence`（`bar_rows` / `bar_time` / `bar_count`）。收线站上但现价在 VWAP 下方时，收线与 VWAP 两个条件分开写明 | 推送；只有确认且盈亏比足够才带买入按钮 |
| `risk_recap` | 此前发送失败、本轮条件已不成立的风险提醒（止损、止盈、保本/阶梯上移）以“此前触发、现状已变”补报；买点从不补报 | 推送 |
| `quote_feed` | 持仓股连续两轮取不到当日行情（失联）或恢复 | 推送，不是交易信号 |
| `quote_stale` | 行情过时 / 缺K线时间 / 缺交易日期 / 时间晚于当前 | 推送，不是交易信号 |

`details.dispatch_latency_s`：账本时刻（判断时刻）到发送调用结束的秒数（含新闻检索与模型诊断的等待），分钟级回测把它加到入场时刻上，不会和判断耗时重复累加；只记录的候选没有发送，按判断时刻评估；分钟级回测命令与口径见 [决策层与离线对照](decision-experiments.md) §6。

入场类提醒的 `details.actionable`：`true` 表示带买入按钮的可执行买点；`breakout_confirm` 在现价已跌回触发位下方或盈亏比不足时为 `false`（只观察）。只观察的提醒保留事实（如 15 分钟急拉幅度、计划止损与目标），不写“分批介入”、建议仓位或一键记入持仓的指引。

对照组元数据：所有入场类事件（`breakout_buy` 触价与收线、`breakout_confirm` / `breakout_failed`、`pullback_buy`，含只记录的候选）在同一处统一写入 `details.entry_guard`（当时生效的买入禁令种类，无则为空）与 `details.reentry_after_stopout`，同一次止损后的触价与确认、禁令下的回踩都会进入对应分组。

`details.entry_guard`：分析时记录的买入禁令种类（如 `gap_and_fade`，来自 `dashboard.entry_guard`，挂载到盯盘时连同原因、解除条件与登记日期一起保存）。盘后分析登记的禁令只管下一交易日，盘中登记的只管当天；生效期间突破必须站上 VWAP 且已收线才给买入按钮，触价或 VWAP 未知只观察（`actionable=false`），回踩低吸同样需要站上 VWAP。只对带禁令的计划生效，不是全局买入门槛。

`details.reentry_after_stopout`：当日曾止损出场后再次给出的买点。须确认止损归属且突破位高于原成本 1%，已知止损成交价时还须高于该价 2.5% 才放行（盯盘记 `reentry_exception`，提醒文字注明例外规则），规则提醒、异动诊断的可选动作与对照组读同一个标记；其余情况当天仍不再追入。止损时的成本与离场价保存在盯盘的 `stopout_ref`，同日重新分析换了突破位时按新突破位和同样两项门槛重算例外，不沿用旧突破位的结论；跨到下一交易日时清除。当日已发过突破买点时，止损后满足例外的新买点仍按股按日去重不推送，但在本轮按正常提醒的条件确实可执行、且去重标记仍是止损那一刻留下的（不是止损后新计划自己已推送的提醒）时，记一条只记录候选（`breakout_buy`，`sub_kind=dedupe_blocked_reentry`），每个突破位只在首次合格时记一次。`details.blocked_by="daily_breakout_dedupe"` 表示止损前那次突破提醒有送达回执，关联 `original_breakout_event_id` 与 `original_breakout_sent_ts`；没有送达回执（发送失败或无可用渠道）时为 `daily_breakout_dedupe_undelivered`。另记 `stopout_cost` / `stopout_exit_price`、`stopout_at_ts`、`original_breakout_mark_ts` 与新计划的 `new_plan_query_id`。送达回执来自发送成功后写入盯盘状态的 `delivered_breakouts`（按股、按交易日），止损时连同当时的去重标记存进 `stopout_ref`。

一条 `stopout_ref` 对应一个持仓周期（`period`，即持仓服务的 `position_epoch`），按周期与先后归属，不用成本差或时间窗口推断：带着刚结束的持仓轨迹的清仓是新的止损，独立记录（成交价未知时保持未知，不沿用上一笔的离场价）；报告的卖出所属周期（卖出结果里的 `sold_position_epoch`）与已有记录相同时是同一笔清仓的补同步，只补全缺失的成本或成交价，不改止损时刻、送达回执与去重标记；所属周期不同且入账早于已有记录时是旧持仓的迟到同步，不覆盖较新的止损记录（记 `ignored_late_syncs`）。

按钮卖出入账后若读取持仓失败，入账返回的前成本、所属周期、入账时刻（`fill_recorded_at`）以及是否结束了这笔持仓（`closes_position`）随待同步标记保存（`event_plans[...].sync_fill`），补同步确认空仓后再使用；只有结束持仓的卖出才提供离场价与实现盈亏，减半等部分卖出只提供成本与周期，不用估算的剩余股数。

**止损归属与重新入场**　即时卖出返回的周期编号可以替代缺少归属证据的旧记录。行情源未提供编号时，若哨兵实际观察过刚结束的持仓轨迹（`trail_observed=true`），仍可使用该次止损成本。若周期编号和轨迹证据均缺失、成本缺失，或新清仓无法归属（`period_unverified=true`），当天不放行止损后的重新入场例外。重启和重新分析也不能沿用旧的放行标记。出现可核验的新止损后按新记录判断，次日照常重置。旧仓按钮补同步恰好遇到新仓清空时，不将旧成交价或成本填入新仓轨迹。

持仓周期也用于提醒按钮与风险去重：盘中规则、异动急诊和盘后提醒登记卖出按钮时都记下当时持仓的 `position_epoch`，点击“减半仓 / 清仓”时若当前持仓已是另一个周期（旧批次全部平掉后新开的仓），按钮不改动持仓，提示按实际成交单独登记；同一周期内（含另一账户加仓、部分卖出）照常执行。已绑定周期的按钮若暂时读不到当前持仓或其编号，本次不记账，恢复后可以重试。没有记下周期的旧按钮计划（本规则生效前当日已登记的）沿用原行为。重新分析如果先发现清仓，也会核对止损记录。若先发现换仓，会清理旧仓风险去重并保留新分析的保护线。空仓核对移走持仓轨迹时记下刚结束的周期（盯盘状态 `closed_epochs`），哨兵之后第一次见到不同周期的新仓时按换仓处理：保护线按新成本重置、旧仓的止损/止盈去重清除，新仓的正式止损照常推送；同一周期的重复轮询仍去重，部分卖出不重置保护线。候选另记 `candidate_rule`（样本规则版本）。禁买只记在这两个盯盘标记里，不写入“已发送”去重：重新分析把突破位提高到满足例外时新买点照常提醒，真正发出过的突破提醒仍按原去重不再重发。

`trailing_stop_up` 的 `details.peak_timing="uncertain"`（及 `peak_bar`）：本次上移所用峰值来自跨越上次检查时刻的 5 分钟K线，且不高于上次检查时已见的当日最高，高点可能早于上次检查或建仓；提示文字注明“具体时间待核验”，证据记在 `position_trails[sym].peak_timing`。上移算法暂不改变，只记录不确定性。只记录候选与可执行提醒保存同一套 `shown_stop` / `shown_target` / `breakout_trigger` / `confirmation`。

`breakout_buy` 的 `details.confirmation` 为 `touch`（5 分钟K线未收、只是触价）或 `close`（收线站上）；`details.vwap_known=false` 表示缺 VWAP 仍按原口径触发，回测时单列；`details.reward_risk` 为按现价、扣除 `BACKTEST_COMMISSION_BPS + BACKTEST_SLIPPAGE_BPS` 后的盈亏比。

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

### 4.3 盘中回踩事件

只覆盖哨兵已生成的 `kind=pullback_buy`。可执行提醒保留 `actionable=true` 和 `entry_buy` 按钮，是否送达另看回执。盈亏比未通过的候选为 `sub_kind=rejected_reward_risk`、`record_only=true`、`actionable=false`，仅记录，无消息、无按钮。未生成事件的轮询、被去重的机会和其他类型提醒不进入回踩样本。

**Telegram 文案** 将“观察”与“现行规则”分开。支撑区内和回踩后高于区间上沿分别描述。原形态码 `solid_bull` 没有实体长度下限，显示为“5m 阳线”，有数据时附实体占全幅比例。`converging_up` 显示为“负柱收缩（尚未金叉）”。按可用数据写明现价与 VWAP、5 分钟 EMA20 的关系，分别列同刻量比和单棒量比。单棒量比缺失会标明，数值不参与现行回踩放行。实盘买卖条件、阈值、去重、推送频率和按钮不变，影子阶段不随消息推送。

**先看原判定**。`sentinel_alert_log.details_json` 中的 `decision_type` 是盯盘计划的决策类型，`setup` 是形态路径，`pullback_path` 标明实际分支。以下只解释分支差别，区间、形态、风险、禁买和盈亏比等检查仍按原规则执行。

| `setup` | `pullback_path` | 分支含义 |
| --- | --- | --- |
| `support_stabilized` | `support_standard` | 支撑区内，非 `hold` 计划跳过观望专用转强检查，未统一要求现价不低于 VWAP |
| 同上 | `hold_macd_anchor` | 观望计划，MACD 转好且现价不低于 VWAP 或 EMA20，若同时符合缩量分支优先记此项 |
| 同上 | `hold_macd_low_volume_turn` | 观望计划，MACD 转好，同刻量比若已知须 ≤ 1.35。MACD 为金叉或多头时通过此项，否则还须为阳线且收盘位置 ≥ 0.60（位置缺失时只检查阳线） |
| 同上 | `hold_anchor_rvol_no_macd` | 观望计划缺 MACD，要求现价不低于 VWAP 或 EMA20，且同刻量比 ≥ 1 |
| `dip_reclaim` | `dip_reclaim` | 测试支撑后回到区间上沿以上，要求现价不低于 VWAP，EMA20 已知时也不得低于它 |

MACD 转好包括 `golden_cross`、`bullish`、`converging_up`。对照时一并查看 `pullback_low`、`pullback_high`、`shown_stop`、`shown_target`、`reward_risk` 和落选候选的 `min_reward_risk`。原判定与 `pullback_shadow.stage` 可不同。

### 4.4 快照与跨收线

`details_json.pullback_evidence` 为版本 1 的快照，按原始取值记录，缺项可为 `null`。下表中的时间均按美东交易日理解。

| 字段 | 核对方法 |
| --- | --- |
| `session_date`、`asof_et`、`source` | 交易日、解析时判断收线的截止时间、整份快照来源。缓存或合并行情时，快照标签无法说明每根 K 线的来源 |
| `bar`、`prev_bar`、`prev2_bar`、`tail` | 最近可用已收形态根、前两根、报价尾根。各自含 `start_et`、`end_et`、`feed` 和 `open/high/low/close/volume`。缺根时不能按时间倒推。首根未收且没有已收根时，`bar.start_et` 为空 |
| `bar.pattern`、`bullish_reversal`、`clv`、`body_ratio` | 形态码、看涨反转标记、收盘位置（收盘减最低再除以全幅）、实体占比（开收差绝对值除以全幅）。全幅为最高减最低 |
| `volume` | 单棒量比 `ratio` 用形态根 `current` 除以当日此前最近 3–5 个同源正成交量 `peers` 的均值。按 `peer_starts_et`、`column` 和 `feed` 核实取样，少于 3 个参照无法计算 |
| `indicators` | 尾根报价 `price`、`vwap`、`above_vwap` 可包含未收行情。5 分钟 EMA20 和 MACD 使用已收历史，记录 `ema20`、`ema20_raw`、`above_ema20`、`macd_state`、`macd_dif`、`macd_dea`、`macd_hist`、`macd_prev_hist` 及 `macd_raw` |
| `indicators.rvol`、`rvol_basis` | 同刻量比用当日常规盘截至 `cutoff_et` 的累计量 `current` 除以历史同源同期累计量 `peers` 的均值，至少两个有效历史日。以实际成功计算的 `feed` 和截止时间为准 |

两个量比都先限制在 0.05–25，再保留两位小数。Alpaca 同时刻可保留 SIP 的 OHLCV 和单独的 IEX 成交量。单棒取 `_iex_vol` 时应按该列复算，不能用 SIP 的 `Volume` 代替。单棒与同刻的来源和参照区间可能不同，不能从一个局部比值推断全市场缩量幅度。

**非整五分钟尾根示例**　假设 `asof_et` 为 11:04:50，`tail.start_et=11:03` 且 `tail.partial=true`。解析器保留原始起点 11:03，计算区间时把分钟向下取整到 5 的倍数。该尾根属于 11:00–11:05，`tail.end_et=11:05`。若 11:04:59 完成判断，`partial_tail_crossed_close=false`。从 11:05:00 起即为 `true`，无需等到 11:08。跨界只加标记，仍保留原形态根和未收状态，不用后来收盘价重判。

- `round_started_et`、`quote_fetched_et`、`decided_et` 分别为本轮启动、该股取价调用返回和判断完成时刻。返回时刻可能对应缓存。`quote_age_min` 按判断与尾根起点的时分相减，不能当作最后一笔成交的延迟。发送耗时另见 `dispatch_latency_s`。
- 原本已收或尚未跨界时标记为假，未收状态未知或未收尾根缺有效起点时为 `null`。旧快照可取平铺的 `tail_bar_is_partial`、`regular_last_time_et` 标记跨界，不用这些字段补造影子证据。归档核验仍按已收形态根的精确起点匹配。
- 采集异常可缺少整份证据。影子评估内部异常记 `unknown/evaluation_error`，哨兵调用失败或返回格式异常记 `unknown/shadow_error`（阶段与原因），保留原判断。旧事件不回填。以上字段均追加在已有 JSON 内，回退到此前代码时可保留账本与归档，无需迁表。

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

## 7. 只读查询

在仓库根目录运行，日期按美东交易日取闭区间。将示例日期和虚构代码 `DEMO` 换成已有记录的范围，省略 `--symbol DEMO` 可查全部标的。

```bash
python -m src.services.signal_ledger_report --since 2026-06-01 --until 2026-06-05 --symbol DEMO --days 3 --format md
python -m src.services.signal_ledger_report --since 2026-06-01 --until 2026-06-05 --symbol DEMO --format csv
```

1. 先看报表头有无读取失败提示。Markdown 在“哨兵提醒”中列出记录编号、时间、价格、摘要、发送结果与日线事实。`--days` 控制后续交易日数（默认 5），`--sample` 从提醒与分析合并池随机抽样，`--output` 可另存报表。
2. CSV 跳过开头的 `#` 说明行，筛 `type=alert`，看 `kind=pullback_buy` 或 `pullback_buy/rejected_reward_risk`，对照 `sent`、`shown_stop`、`shown_target`。报表按事件合并重试，保留首条摘要。`id` 是记录行号，与分钟回测的 `event_id` 含义不同。
3. 账本报表不展开 `details_json`。用相同日期和标的运行[分钟回测 JSON 查询](decision-experiments.md#61-查询回踩影子对照)查看证据、分支与影子结果。若要查 `decision_type`、`quote_fetched_et`、`partial_tail_crossed_close` 等未投影字段，需按 `event_id` 只读核对原表各次尝试的 `details_json`。

**重试时核对哪一行**　账本报表保留首条摘要，分钟回测按首次送达行取值。若首条失败而送达行详情为空，报表里首条的止损和目标不能用于送达行。回测也不沿用失败行的判断时点或发送耗时。即使有成功回执，仍可能缺价位且时点不确定，详见[重试示例](decision-experiments.md#61-查询回踩影子对照)。

- 启动先 `setup_env()`，用 `create_engine` 建独立只读连接，**不**实例化 `DatabaseManager`（其初始化会执行 `create_all` 与迁移）：
  - SQLite：解析 `get_db_url()` 得到文件路径，构造 `sqlite:///file:<URL 编码的绝对路径>?mode=ro&uri=true`。
  - PostgreSQL：`create_engine(url, poolclass=NullPool).execution_options(postgresql_readonly=True)`，每个事务以 `BEGIN READ ONLY` 开始，**不**改会话默认值（避免在事务级连接池上把只读设置泄漏给主程序）；启动时执行 `SHOW transaction_read_only`，不为 `on` 则退出。
- 代码匹配：各表代码先 `canonical_stock_code`。
- 日线可信度提示（只提示，不修正）：每行显示 `data_source` 与 `updated_at`；声明 `stock_daily` 每次刷新会 upsert 近 220 天、历史 K 线可能被改写；Alpaca SIP 与 IEX 兜底都记为 `AlpacaFetcher` 无法区分；Alpaca 为拆股复权（`adjustment=split`）、yfinance 为分红复权（`auto_adjust=True`），提醒价为未复权价；复用 `BacktestService._has_suspicious_jump` 标疑似拆股窗口；盘中提醒若 D0 最高 < `reg_high` 或最低 > `reg_low`，标"日线口径不一致"。
- 缺日线原因：当日尚未收盘（盘中不写当日日线，`pipeline.py:275-285`）；股票不在 `STOCK_LIST`（仅因持仓被监控的股票不刷新日线）；数据源失败。

## 8. 已知限制

1. 账本报表只有日线，盘中提醒之后当日的先后顺序不可知（§5 已规避）。分钟回测另读已有归档。
2. 日线口径与可改写性见 §7。
3. `price` 是哨兵 5 分钟一轮的快照价，不是用户成交价。
4. 上线前的历史提醒不回填。
5. 写库与每日定时分析共用调度器单线程（`src/scheduler.py:321-333`）；按股即时写入、整轮首次失败即停止可限制影响；可用 `SIGNAL_LEDGER_ENABLED=false` 关闭（热加载生效）。PostgreSQL 连接无 `connect_timeout`（`src/storage.py:818-825`）为既有情况，本次不改。
6. 个股决策没有可靠的用户实收原文（§2）；如需要，须另行存档推送内容，不在本次范围。
7. 分析时段判定依赖 `SAVE_CONTEXT_SNAPSHOT=true`（默认）；关闭后报表只能按 D1 处理全部分析，报表头部会提示该开关状态。
8. SQLite 部署下写库遇锁冲突会重试；每轮哨兵的账本写入累计超过 10 秒（`ROUND_TIME_BUDGET_S`）即停止本轮后续记录，因此同轮后续股票的提醒最多额外延迟约 10 秒加一次写入的重试时间（busy_timeout 5 秒 × 3 次）。
9. 首次部署时三个容器并发 `create_all` 可能在 PostgreSQL 上偶发建表冲突，`DatabaseManager.get_instance` 会重试；记录时的建表异常按数据库失败处理（只放弃记录）。
10. 发送失败的止损、止盈、买点、低吸失效拦截和盘后快讯会在下一轮按最新行情重新判断，条件仍成立才再次发送（同一去重键每天最多重试 3 次，没有任何可用通知渠道时不重试）。重试沿用原事件号：同一事件的多条记录在报表中合并为一条，显示“第 N 次尝试”，回测按 `event_id` 去重，不重复计数。风险类提醒（止损、止盈、保本/阶梯上移、触线预警）发送失败后若条件消失，会以 `risk_recap` 补报；买点从不补报。行情时间异常提示（`quote_stale`）与持仓失联提示（`quote_feed`）不是交易信号，但也写入本表，便于统计数据缺失。
11. `record_only=true` 的候选没有推送原文（`message` 为空），报表标为“仅记录，未推送（候选）”。评估“过滤规则是否有效”时，应把这些候选与实际推送的同类提醒分组比较，而不是混在一起算胜率。

## 9. 测试

回踩专项覆盖见 `tests/test_pullback_evidence.py`（行情和分源取样）、`tests/test_pullback_sentinel_integration.py`（原规则、文案、跨收线、候选和提醒入账）、`tests/test_pullback_shadow.py`（分层与缺证据）及 `tests/test_pullback_shadow_backtest.py`（逐源核对、分母和只读输出）。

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
