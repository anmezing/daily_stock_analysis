# 决策层、提示词版本与离线对照实验

本文说明 2026-12 准确性改造中新增的三个独立开关、新决策层的规则、两个离线回测工具，以及在什么证据下才应该开启新策略。三个开关默认都保持旧行为；新结果只记录、不改变推送。

## 1. 开关与默认值

| 变量 | 默认 | 作用 |
| --- | --- | --- |
| `ANALYSIS_PROMPT_VERSION` | `v1` | `v2` 时给普通分析、单 Agent、多 Agent 决策环节追加同一份决策规则（`src/core/decision_prompt.py`）；JSON 字段不变 |
| `DECISION_ENGINE` | `legacy` | `legacy` 时新决策层只把结果写入 `dashboard.decision_v2`（`applied=false`）作影子对照；`v2` 时在校准之后统一检查并改写当前行动 |
| `ANALYSIS_CALIBRATION_APPLY_ENABLED` | `false` | 校准只记录候选（`calibration_info.record_only=true`），不改变任何结论；开启条件见 §4 |
| `INTRADAY_MIN_REWARD_RISK` | `1.0` | 盘中买点与新决策层共用的最低净盈亏比（按现价、扣佣金与滑点） |
| `INTRADAY_BAR_ARCHIVE_DIR` | `data/intraday_bars` | 盘中 5 分钟K线归档目录，供分钟级回测；留空或 `off` 关闭 |

每条分析的 `dashboard.decision_meta` 记录当时的 `prompt_version`、`decision_engine` 和 `calibration_apply_enabled`，离线对照按它分组。

## 2. 新决策层（`src/core/decision_engine.py`）

对外仍是 `buy / hold / sell`。内部为每条分析生成一条决策记录，字段如下：

| 维度 | 字段 | 来源 |
| --- | --- | --- |
| 趋势方向 / 强弱 | `trend` / `strength` | 模型的 `trend_prediction` / `sentiment_score`（证据强弱，不是概率） |
| 持仓状态 | `position` | 持仓上下文：`flat` / `held` / `unknown` |
| 数据置信度 | `data_confidence` | 质量门槛（解析降级、数值不一致）、缺现价、缺数据因子数（`missing_factors`） |
| 风险 | `stop_active`、`entry_guard` | 持仓现价是否已在有效止损下方；量化先验记录的买入禁令（高开低走、盘前缩量跳空、均线倒挂贴 Call 墙） |
| 有效止损 | `stop`、`stop_source`、`protection_line` | 空仓：计划止损。已持仓：计划止损、持仓保护（`intraday_watch.hard_stop`）、同一持仓周期已上移的哨兵保护线（流水线写入 `position_context.trailing_stop`）三者取最高，来源记在 `stop_source`（`plan` / `holding_guard` / `protection_line`）。流水线读取哨兵保护线时用与哨兵轮询相同的持仓周期判断：清仓后重新建仓（期间哨兵未轮询）时，旧周期上移过的保护线不带入，改为新仓的初始保护（成本 ×0.9625，与下一轮哨兵重置的值相同）；同一持仓周期内保护线不降低 |
| 盈亏比依据 | `reward_risk_stop`、`reward_risk_stop_source`、`reward_risk_active_stop` | `reward_risk_exec` 按计划止损计算（新增仓位的风险，`reward_risk_stop_source=plan`）；持仓且有效止损不同于计划止损时，另记按有效止损计算的 `reward_risk_active_stop`，只记录、不参与判断，是否换口径需另做对照 |
| 盈亏比 | `reward_risk_exec` | 按现价、买卖各扣 `BACKTEST_COMMISSION_BPS + BACKTEST_SLIPPAGE_BPS` 计算到计划止损/第一目标 |
| 市场环境 | `broad_selloff` | 美股宏观上下文的大盘急跌标记 |
| 追高 | `over_extended` | `bias_ma5 > 8%`（沿用量化先验同一阈值） |
| 计划有效性 | `plan_valid` | 交易计划价位顺序（`plan_invalid` / `target_order_invalid`） |
| 入场时机 | `entry_timing` | 现价相对计划：`in_zone`（在回踩区间内）、`below_zone`（跌破区间下沿）、`breakout_confirmed`（在突破位上方且已有收盘后的收线确认）、`breakout_unconfirmed`、`above_zone_unconfirmed`（区间上方且无突破确认）、`no_zone` |
| 动作 | `action` | `buy / add / hold / wait / avoid / trim / exit / abstain / risk_check` |

规则（只用已有阈值，不新增可调参数）：

1. 数据置信度低 → `abstain`（显示为观望），单独计数，不当作正常观望；已持仓且现价低于计划止损但数据不可信 → `risk_check`（显示为持有并写明“持仓风险待核验”）。
2. 已持仓：现价已在有效止损下方 → `exit`，止损优先于趋势（因此不会出现决策层“加仓”、盘中哨兵同价“移动止盈退出”的矛盾）；模型给出卖出 → `trim`/`exit`；模型给出买入，只有入场条件全部满足才 `add`，否则 `hold`。保护线低于现价时不影响加仓判断，不是新的买入门槛。离线重放读决策当时保存的快照（`position_context.trailing_stop`，旧记录退回 `decision_v2.protection_line`），不拿今天的保护线重判历史。
3. 空仓或持仓未知：模型看多时，入场条件全部满足才 `buy`，否则 `wait` 并列出阻断原因（盈亏比不足、买入禁令、计划不合法、追高、大盘急跌）；空仓看空 → `avoid`（观望回避）；持仓未知看空 → `exit`（持仓者离场，空仓者回避）。
4. 强势股不会因为评分高绕过入场条件；目标只取计划值，缺目标或止损就不满足入场条件；现价在回踩区间上方且没有收线确认的突破、或已跌破区间下沿，都不满足入场时机。

`DECISION_ENGINE=v2` 改写行动时，先把顶层字段改成与动作一致（离场：`止损`/`卖出`、看空、分数 ≤39；减仓：`减仓`、≤47），再做通用归一化，并在归一化后复核最终信号，确保已确认的离场不会被原来的看多高分改回持有；同步更新 `operation_advice`、分数段、`core_conclusion.one_sentence`，并在交易计划表顶部写出“决策层：原因”（`trade_plan.decision_note`）。信号或动作语义发生变化时（含同一方向内的变化：模型“减仓”升级为止损“离场”、普通观望/持有变为数据不足 `abstain` 或风险待核验 `risk_check`），通知正文里给用户的操作文字也只从最终动作生成：持仓/空仓建议（`core_conclusion.position_advice`）、`time_sensitivity`、`analysis_summary`（“决策层：…（原模型结论“…”不再作为当前操作依据）”）、`buy_reason`、交易计划的买入条件（离场/回避：不建议买入或加仓；观望：写明回踩区间或突破位收线确认后再考虑，不追高）、仓位策略；离场/回避时盯盘模式改为 `trim_or_exit`。观望不改盯盘模式，回踩与收线确认的盘中提醒照常。分析事实（情报、数据视角、价位）不改；模型原文（含原持仓建议、摘要、买入条件、仓位策略）保存在 `dashboard.decision_v2.original` 供审计。盘中盯盘按改写后的结论挂载。

## 3. 提示词 v2 的要点

完整文本见 `src/core/decision_prompt.py` 的 `DECISION_RULES_V2`。要点：只用决策时点可得的信息；区分已披露事实、预期差、市场反应和推断，发布日期新不等于未定价；先写股票强弱（趋势、相对强弱、资金与量价、波动、关键位、多周期、市场与板块），再单独回答“按现价现在该做什么”；持仓与风险优先；收盘后只给次日条件计划；`risk_warning` 写反证、预期差与缺失数据；证据不足、行情过时、新闻冲突或盈亏比差时允许观望；价格只来自输入，缺依据填 null。分数仍与行动分段一致（买入 ≥60、观望/持有 40–59、卖出 ≤39），强弱用 `trend_prediction` 与 `key_points` 表达。

## 4. 校准：只记录，满足证据后才能开启

`ANALYSIS_CALIBRATION_APPLY_ENABLED=false` 时，训练、预测、双轨回测照常；`calibration_info` 记录 `pre_calibration`（校准前）、`candidate`（候选）、`final`（最终）与 `reason`。设为 `true` 后仍须同时满足：

- 回测汇总中配对样本 ≥ `ANALYSIS_LEARNING_MIN_SAMPLES` 且 `calibration_lift_pct > 0`；汇总缺失视为未证明；
- 模型验证集全局 ≥12 条、分市场 ≥6 条，准确率同时高于多数类基准和“不校准的原始信号”；
- 不覆盖买入禁令、已确认止损/清仓、数据质量不合格、价位顺序不合法的入场计划（被拦下时写入 `blocked_by`）。

学习标签：动作标签为本股主窗口内扣除往返成本后的绝对收益；相对基准表现（`label_relative`）与最大浮亏（`mae_pct`）单独记录。

## 5. 离线对照：A/B/C/D（日线决策）

```bash
python -m src.services.decision_experiment_service --since 2026-01-01 [--until 2026-12-31]
# B/D 组需要在同一快照上用 v2 提示词重跑模型（会调用 LLM，结果按分析 ID 缓存在 data/experiments/prompt_v2/）
python -m src.services.decision_experiment_service --since 2026-01-01 --regenerate --regenerate-limit 20
```

| 组 | 提示词 | 决策算法 | 数据来源 |
| --- | --- | --- | --- |
| A | 旧 | 旧 | 存档的校准前结论 |
| B | 新 | 旧 | `--regenerate` 在同一快照上重跑 |
| C | 旧 | 新 | 在同一存档模型输出与快照上重放决策层 |
| D | 新 | 新 | 重跑结果 + 决策层 |
| A+cal / C+cal | — | — | 决策当时记录的校准候选（不事后重算，避免用后来的回测结果） |

所有组使用同一条分析、同一快照、同一回测行（主窗口 `BACKTEST_EVAL_WINDOW_DAYS`、同一入场规则），收益扣往返成本。未结算的分析计为“不可评估”，不算对。

- 版本：按 `dashboard.decision_meta.prompt_version` 区分，用 v2 提示词产生的存档行进入 B/D，不混入 A；已应用 v2 决策层的行，A 组取 `decision_v2.original`（决策层改写前）与 `calibration_info.pre_calibration`（校准前）。
- 有效性：空载荷、`success=false`、缺模型或缺决策的行排除；重跑失败、或 Agent 链的行经普通链重跑（`decision_meta.chain` / 快照形态判断）不进入 B/D；排除原因计入 `excluded`。
- 校准组只用决策当时记录的候选；被 `blocked_by` 拦下的候选等同于无校准。
- 评分顺序：先分出 `abstain` / `risk_check`（数据不足，单独计数，计入数据不足率；持仓的 `risk_check` 未离场时窗口收益仍计入策略收益），再分出持仓未知（`unknown_buy / unknown_sell / unknown_hold`，不判对错、不进买入统计），最后才按买入/等待/持有/离场评分。
- 持仓状态：空仓比较买入与等待（错失机会、等待避免的亏损）；已持仓比较继续持有与减仓/离场（持有收益、持有错误率、离场避免的亏损、卖早率）；持仓未知单列，不判对错。
- 与 A 组比较一律用**共同样本**（双方都可评价的同一批分析），用每行策略收益（空仓买入 = 净收益，空仓等待 = 0，持有 = 窗口收益，离场 = 0，加仓 = 窗口收益 + 净收益）计算差值；月度分折同样只比较共同样本。全体原始数量仍在 `arms` 中保留。
- 重跑缓存按行绑定指纹（股票、决策日期、完整快照、原模型、提示词版本、链路），任一项变化即作废重跑。
- 重跑失败的缓存不会永久排除样本：再次 `--regenerate` 且额度够时只复用有效结果，失败行在额度内重试；之前的失败记录保留在缓存的 `failed_attempts`，实际重跑模型记在 `regenerated_model`。额度用完时失败行仍按失败排除计数。

输出指标：买入成功率、买入后净收益、错误买入率、离场避免的损失、卖早率、等待避免的亏损、等待错失机会率、持有收益与持有错误率、盈亏比与每笔期望、等名义本金累计百分点回撤（不是组合资金回撤）、覆盖率、数据不足率、观望占比，以及共同样本上的策略收益差与“由对变错 / 由错变对”数量；按信号月份分折，报告各组相对 A 的稳定性。

注意：

- 观望占比上升而错失机会率同步上升，不算改进；比较时同时看买入期望、错失机会和配对翻转。
- B/D 在线重跑时，模型的训练数据可能晚于样本期，存在模型层面的前视风险；严格对照应使用训练截止早于样本期的同一模型，并核对缓存里的 `original_model`。
- 这里没有拟合任何参数，分折只用于看稳定性；新阈值必须先作为候选在对照中验证，不直接上线。

## 6. 分钟级回测（盘中提醒）

```bash
python -m src.services.intraday_signal_backtest --since 2026-12-01 [--symbol NVDA] [--spread-bps 4] [--format md|json] [--archive-dir DIR]
```

`--archive-dir` 缺省时，在加载 `.env`（`ENV_FILE`）之后按 `INTRADAY_BAR_ARCHIVE_DIR` 确定目录，与归档写入同一规则（未设置为 `data/intraday_bars`，相对路径相对当前工作目录）；命令行显式指定优先。

- 数据：信号账本 `sentinel_alert_log` + `INTRADAY_BAR_ARCHIVE_DIR` 下的 5 分钟K线（从开启归档起积累，旧日期没有分钟数据会计为“数据不足”）。归档只写已收线的K线，每个来源一份 CSV，每次取数按K线开始时刻合并：本次响应里有的时刻覆盖旧值（明确修订），没有的保留（稀疏响应不会抹掉已归档的K线）；同一次响应里同一时刻有多行时保留最后一行，与实时解析同一规则。已有归档文件读取失败时保持原文件不动、本次不写（等下一次成功读取再合并），空文件按新文件处理。读取时同一时刻同样保留最后一行（兼容此前已写入重复行的旧文件），多个来源按不同时刻数选一份，不跨来源合并高低价。此前已被整份覆盖而丢失的K线无法恢复，对应样本仍计为 `data_gap`；读取时按交易日历只保留 09:30 至当日收盘（提前收盘日 13:00）之间的完整K线，盘后K线不进入日内结果；多个来源时取常规时段K线更多的一份。
- 提醒时刻（`timing_basis`）：已发送的提醒 = 账本时刻 + 推送延迟（`dispatch`）；只记录的候选 = 账本记录的判断时刻（`decision`）。账本时刻的耗时从取本轮时刻的那一刻起算，宏观请求、持仓核对、前一组取价都计入（`details.timing_clock="round_call"`）。以下记录标 `timing_uncertain=true`：既没有判断时刻也没有推送延迟、只有本轮开始时刻的旧记录（`round_start`）；有判断时刻但计时起点不含轮次前段耗时的记录（`decision_partial_clock`，以及没有 `timing_clock` 的推送记录）。任何情况下提醒时刻都不早于所用行情可得的时刻（`+quote_bound`）：尾根未收时为该K线开始 +1 秒；尾根已收线（`details.tail_bar_is_partial=false`）时收盘要到该K线结束才存在，为开始 +5 分 1 秒。
- 统计口径：各组外层为全量口径；`timing_verified` 是去掉时点不可确定记录后的主样本（成交数、胜率、错误率、平均净收益、期望、避免的损失、卖早率），剔除数在 `timing_uncertain_excluded`。比较策略时以主样本为准，全量口径只作参照。
- 不使用未来数据：入场取提醒时刻之后第一根K线的开盘价；该K线必须不晚于提醒时刻后的下一个 5 分钟整点（11:01 → 最晚 11:05；11:00:00 → 最晚 11:05，留一根K线余量），更晚才出现第一根K线时计为 `data_gap`（`gap_after=alert`，停牌与归档中断无法区分），不拿后面的K线冒充成交；持仓后某根K线开盘已越过止损或目标时按开盘价成交（`gap_fill`），因为开盘先于这根K线之后的高低点；开盘在区间内、同一根K线同时触及止损和目标才记为歧义并给出上下界，不计胜负；当天没有后续K线计为未成交；离场前K线有缺口计为 `data_gap`、数据在收盘前结束计为 `incomplete`，二者都不计胜负；缺少当时展示的止损或目标计为 `missing_levels`；不足完整 30 分钟且未见跌回时假突破为未知；不跨夜。
- 角色：`executed`（可执行且已送达）表示“按提醒模拟执行”，不是用户的真实成交；`warning`（止损触线预警 `stop_touch`、待核验止损 `stop_unverified`，文字明确尚未确认）只做假设退出，送达与否另计；`observe`（提醒明确不建议买入，如收线确认后现价已跌回）、`candidate`（被过滤的只记录候选，保存与可执行提醒相同的止损/目标/触发状态）、`undelivered`（发送失败）只做假设交易（`status=hypothetical`），各自分组。
- 成本：单边佣金 + 滑点 + 一半价差。
- 分组：按 kind、`confirmation`（触价 / 收线）、是否缺 VWAP、角色；硬止损、移动保护、触线预警、待核验止损、第一止盈分别统计。策略选择保留对照组：买入禁令下的入场（`/guard`）、止损后高位重新突破的入场（`/reentry`）单列；原触价未确认、之后才收在触发位上方的“重新突破”（`breakout_failed` 且 `re_breakout_after_failed_touch`）系统不给买点，按假设入场单列为 `breakout_failed/re_breakout/observe`，用来检验“不把重新突破当确认”这一选择；触价那根收盘缺失（`touch_bar_verified=false`）之后的再突破另列为 `breakout_failed/re_breakout_unverified_touch/observe`，不与触价确认失败后的再突破混在一起。同一次突破的触价与确认组不是独立成交，不能直接相加。重新入场去重候选（`sub_kind=dedupe_blocked_reentry`）的样本定义：假如只去掉**止损前那次已送达的突破提醒**留下的按日去重，本轮是否首次得到一个可执行的新买点。因此要求：已止损清仓、新计划满足重新入场例外；形态、盈亏比与正常提醒的可执行条件都满足（买入禁令生效时须已收线且站上 VWAP，触价或 VWAP 未知只算观察，不记、也不占用名额）；当前去重标记仍是止损那一刻的那个（止损后新计划自己的提醒改写了标记，说明这次机会已经推送过，不记）。每个突破位只在首次合格的那一轮记一条，不推送。止损前那次提醒有送达回执时单列为 `breakout_buy/…/reentry/dedupe_blocked/candidate`（关联原事件号与送达时刻），没有送达回执时另列为 `…/dedupe_blocked_undelivered/candidate`，不进入主对照组。候选带样本规则版本 `candidate_rule`；回测只把当前版本、且带止损时刻（`stopout_at_ts`）、止损时的去重标记（`original_breakout_mark_ts`）和主组所需的送达回执的行放进对照组，其余（此前版本写入、可能把已推送机会或补同步改写过的止损算进来的行）单列为 `…/dedupe_blocked_legacy/candidate` 并在 `_reentry_candidates` 中计数（`main` / `undelivered` / `legacy_excluded`），原始账本不改。这些旧行缺少可靠的持仓周期与成交记录，无法重算。入场那根开盘已在止损下方或目标上方、之后高低又跨过两线的歧义样本，另计 `ambiguous_entry_open_beyond_levels`，判定不变。累计回撤为每笔等名义本金的百分点累加，不是组合资金回撤。
- 指标：入场组为成交数、胜率、错误率、平均净收益、盈亏比、期望、等名义本金累计百分点回撤、假突破率（30 分钟内收盘跌回触发位）、15/30/60 分钟收益；退出组为避免的损失、卖早率、收回保护线比例；另有推送成功率、重试事件数、推送延迟中位数与 95 分位、同股同日同类重复率。重试按 `event_id` 只算一次。

## 7. 如何安全开启

1. 保持默认，积累至少一个完整的样本周期（建议数月、覆盖不同市况），并开启K线归档。
2. 运行两个离线工具，检查：新组相对 A 的买入期望与错误买入率是否改善、错失机会率是否显著上升、配对翻转是否“由错变对”多于“由对变错”、各月份折是否大多同向。
3. 先单独开启一个开关（例如 `DECISION_ENGINE=v2`），观察一段时间的信号账本与回测，再考虑下一个；不要同时切换全部开关，否则无法判断改善来自哪里。
4. 回滚：把对应开关改回默认值即可，历史记录中的影子字段不影响旧逻辑。
