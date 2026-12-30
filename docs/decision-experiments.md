# 决策层、提示词版本与离线对照实验

本文说明日线决策实验与盘中提醒回测。日线的三个独立开关默认保持旧行为。要复核美股盘中回踩，直接看 [§6.1 只读查询](#61-查询回踩影子对照)。回踩影子独立记录，无需切换日线策略或修改配置。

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

### 6.1 查询回踩影子对照

在仓库根目录运行。以下只读命令复用[信号账本](signal-ledger.md#7-只读查询)和已有 5 分钟归档，不补抓行情、不重发消息。日期按美东交易日计算，含首尾两天。将日期和示例代码 `DEMO` 换成查询范围，省略 `--symbol DEMO` 可汇总全部标的。

```bash
python -m src.services.intraday_signal_backtest --since 2026-06-01 --until 2026-06-05 --symbol DEMO --format md
python -m src.services.intraday_signal_backtest --since 2026-06-01 --until 2026-06-05 --symbol DEMO --format json
```

`--since` 必填，`--until` 默认美东当天。`--archive-dir` 可指定已有归档目录，优先于 `INTRADAY_BAR_ARCHIVE_DIR`，回测缺省路径为 `data/intraday_bars`。`--spread-bps` 默认 0，两边各计一半价差。比较时使用同一窗口、成本和归档版本。

1. **看覆盖**。默认 Markdown 的“回踩影子对照”按角色和阶段列数，“逐笔回踩”列出形态根、来源、量比、逐源核对与结果。区间内没有 `pullback_buy` 事件时，Markdown 不生成这一节，JSON 也没有 `summary._pullback_shadow`。
2. **查单笔**。JSON 的 `events` 中筛 `kind=pullback_buy`，看 `event_id`、`attempts`、`role`、`delivered`、`setup`、`pullback_path`。对照 [原判定和快照](signal-ledger.md#43-盘中回踩事件)中的 `pullback_evidence.bar`、`tail`、`volume`、`indicators`，再读 `pullback_shadow.stage`、`reasons` 和可用的 `metrics`。
3. **分开看归档和收益**。`pullback_check.by_source` 解释各份归档能否重现当时的形态。`execution_archive_source`、`timing_uncertain`、`status`、`ambiguous` 和 `net_return_pct` 解释模拟收益能否使用。原判定、影子阶段、归档核验与模拟成交分别回答不同问题。

回踩只统计已记录的触发与落选候选，无法估计所有轮询、未触发机会或真实成交的覆盖率。同一 `event_id` 的重试只计一个事件，缺编号按行计。分钟回测取首次送达行及其自身的 `details_json`，全部未送达才取首行。详情为空、无法解析或解析后不是对象时按空对象处理，绝不借用失败行的止损、目标、时点、发送耗时、证据或影子阶段。

**重试示例**　首次失败、第二次送达，送达行有有效账本时间和 `buttons_mode=entry_buy`，但详情为 `{}`。此时 `attempts=2`，回测仍认作一次 `executed` 事件。仅用送达行自己的 `triggered_at_utc`，按 `timing_basis=round_start` 保守标记 `timing_uncertain=true`，`dispatch_latency_s=null`。缺 `shown_stop` 和 `shown_target` 得到 `status=missing_levels`。该笔归入 `executed/missing`，计入 `delivered` 和 `excluded`，不进 `usable_returns` 或 `compared`。

### 6.2 影子阶段如何确定

`src/core/pullback_shadow.py` 用事件时的价格、`setup` 和 v1 快照独立评估。下表中的数值**只用于影子实验**。阶段不控制实盘信号、阈值、发送、重试、去重或按钮。不会等下一根 K 线，也不会用归档重算阶段。

| 阶段 | 判定 |
| --- | --- |
| `unknown` | 明确记录无法评估。常见原因有缺 v1 快照、无效价格或路径、没有已收根、未收尾根冒充已收根、OHLC 或量比无法复核、缺必要指标、评估出错。具体原因见 `reasons` |
| `observe` | 必要输入可用，未达到候选条件，例如形态弱、局部量能不足或现价跌破形态根最低价 |
| `candidate` | 满足下述形态条件，形态根成交量 ≥ 同源参照量中位数，MACD 为 `golden_cross`、`bullish` 或 `converging_up`，现价 ≥ 形态根最低价。`dip_reclaim` 另要求现价同时不低于 VWAP 和 EMA20。未达到下一级才归入此组 |
| `confirmed` | 在候选条件上，MACD 必须为 `golden_cross` 或 `bullish`，形态根成交量 ≥ 参照均值，同刻量比 ≥ 1，且现价与形态根收盘价都守住下述参考线 |
| `missing` | 报表分组标签。没有 v1 影子记录、版本不支持或阶段不识别，包括旧行。与明确记为 `unknown` 分列 |

**形态条件**要求 `bar.bullish_reversal=true`，再按已记录的 `pattern` 检查。收盘位置用 `clv`，实体和影线长度按原 OHLC 计算。

- 单根阳线 `solid_bull` 须收高于开，收盘位置 ≥ 0.60，实体不短于上影和下影中的较长者。
- 两根反转 `bullish_engulfing` 须本根收高于开，收盘位置 ≥ 0.55，实体不短于上影。
- 锤形线 `hammer` 要求收盘位置 ≥ 0.50，下影占比 ≥ 0.38，上影占比 ≤ 0.35（影线占比保留两位后比较），可为小实体或阴线。

**量价参照**使用 `volume.current` 和 3–5 个正值 `peers`，均值和中位数分别见 `metrics.peer_mean`、`peer_median`。`raw_bar_ratio` 为原始商，`bar_ratio` 为记录值，不能用显示舍入后的量比代替原量比较。两条参考线取快照 VWAP 和 EMA20（优先 `ema20_raw`）。支撑企稳 `support_stabilized` 确认时，现价和形态根收盘价须同时不低于 VWAP，或同时不低于 EMA20。回踩收复 `dip_reclaim` 确认时，两价都须不低于两条线。负柱收缩最多支持候选。

输入检查还要求全幅大于 1e-6，`clv` 和 `body_ratio` 与原价复算结果相符（容许两位小数的舍入误差），单棒量比与原始商或限幅舍入值一致。MACD 状态须已知，EMA20、VWAP、同刻量比和单棒分子均须为有效正数。缺必要输入记 `unknown`，不按弱形态计入 `observe`。这些检查与归档核验独立，缺 `asof_et` 可能有阶段却无法核验。

### 6.3 如何读分母

以下是 `summary._pullback_shadow` 的**虚构示例节选**，省略部分组和字段。

```json
{
  "events": 6, "stage_missing": 1, "stage_unknown": 1,
  "by_role_stage": {
    "executed/candidate": {
      "events": 2, "evidence_missing": 0, "archive_checked": 1,
      "timing_uncertain": 0, "ambiguous": 0, "usable_returns": 2,
      "excluded_returns": 0, "avg_net_return_pct": -0.15, "win_rate_pct": 50.0
    }
  },
  "delivered_confirmed_only": {
    "delivered": 5, "compared": 3, "excluded": 2, "kept": 1, "skipped": 2,
    "baseline_avg_net_return_pct": 0.3, "kept_avg_net_return_pct": 1.2,
    "losses_avoided": 1, "loss_avoided_pts": 0.8, "wins_missed": 1, "gain_missed_pts": 0.5
  }
}
```

- **事件覆盖**以全部回踩 `events` 为分母。示例中 6 条有 4 条阶段已知（扣除 `stage_missing` 和 `stage_unknown`）。`by_role_stage` 的斜线左边为原事件角色，右边为影子阶段。`executed/candidate` 表示已送达可执行提醒、影子判为候选。`candidate/confirmed` 仍是仅记录、未推送的候选。
- **组内覆盖**以该组 `events` 为分母。`evidence_missing` 计无 v1 证据，或核验原因为 `missing_evidence`、`missing_ohlc`、`missing_asof`、`invalid_evidence` 的事件。`archive_checked` 计至少一源可比的事件，每个事件最多计一次，包含不匹配。两者不互补，缺归档、时点不确定和歧义要分别看。
- **组内收益**只用 `timing_uncertain=false`、无歧义、`status=filled` 或 `hypothetical` 且净收益为有限数值的 `usable_returns`。其余计 `excluded_returns`。均值和胜率都以有效收益数为分母，净收益严格大于零才算赢。假设交易、`missing`、`unknown` 各自组内仍可有收益。示例组两笔分别为 −0.8% 和 +0.5%，仅一笔可核对归档，两笔都能算收益。
- **仅保留确认组**的 `delivered` 只计 `executed` 且已送达的回踩。再要求阶段已知、有效且为 `filled`，得到 `compared = kept + skipped`，其余为 `excluded`。基线均值用全部可对照样本，保留组均值只用 `confirmed`，跳过的 `observe` 和 `candidate` 不按零收益塞进保留组。示例中 5 条已送达，排除两条阶段未知或缺失的记录，其余 3 条保留 1 条、跳过 2 条。
- **少亏与错失**只在跳过组内分别统计负收益笔数与绝对值之和、正收益笔数与收益之和，零收益两项都不计。单位为等名义本金累计百分点，不代表组合收益。没有有效分母时均值或胜率显示 `null`（Markdown 为“—”），没有可对照样本时两项累计点数也为 `null`。

这个对照沿用原提醒的模拟入场时刻，只回答“当时若仅保留确认组会跳过哪些结果”。它没有模拟延迟确认再入场，也不能据此断言准确率提升。

### 6.4 逐源核验与失败语义

1. **定位**。用交易日和 `bar.start_et` 精确定位 5 分钟形态根。须满足形态根结束时间 ≤ `asof_et` ≤ 账本 `triggered_at_utc`（统一时区后比较），不能用发送延迟放宽。形态根起点未对齐 5 分钟，或该根在快照、判断任一时刻尚未收线，优先记 `not_completed`。这里不会像判断报价尾根跨收线那样向下取整。
2. **截断**。对每份归档分别截到该根，按该根结束时刻调用原解析器。缺目标根记 `missing_bar`，除 09:30 外缺紧邻前根记 `missing_previous_bar`，不借邻近根、后续尾根或其他源。无可用形态或解析异常分别记 `missing_pattern`、`replay_failed`。
3. **比较**。在 `by_source` 中，`pattern_match` 比形态码，`ohlc_match` 逐项比开高低收（绝对容差 1e-8）。两者都相符才为 `match`，可比较但有差异为 `mismatch`。重放的 `bullish_reversal` 与 `volume_ratio` 仅供参考。至少一源可比即为顶层 `checked`。无归档为 `missing_archive`，有来源但全部不可比为 `no_comparable_bar`，两者均为 `unverifiable`。
4. **解释**。归档可能修订，文件名无法证明每根的实际 feed，归档量比只按文件内成交量复算。形态相同也可能 OHLC 不同。核验没有重建全部历史指标、原买点或影子阶段，差异本身不能证明误发。成交模拟仍只选常规时段不同起点数最多的一份归档。核验失败不取消原模拟，缺止损或目标的 `missing_levels` 也可能完成形态核验。

**核验失败如何计数**　下表区分事件级 `pullback_check.reason` 与逐源的 `pullback_check.by_source[来源].reason`。有效 OHLC 要求四个价格均为有限正数，开盘和收盘均落在最低至最高价之间（含边界）。

| 原因 | 层级与含义 | 对覆盖计数的影响 |
| --- | --- | --- |
| `snapshot_after_decision` | 事件级。形态根已收，但快照 `asof_et` 晚于判断时刻。即使早于送达也无法核验 | `by_source` 为空，`archive_checked` 和 `evidence_missing` 均不增加 |
| `invalid_ohlc` | 逐源。归档中找到的目标根 OHLC 无效 | 该源不可比，不计为形态不匹配，不增加 `evidence_missing` |
| `invalid_previous_bar` | 逐源。紧邻前根存在但 OHLC 无效，无法可靠复算依赖前根的形态 | 即使目标根价格相符，该源也不可比，不增加 `evidence_missing` |
| `missing_ohlc` | 事件级。原始快照的形态根 OHLC 缺失或无效 | `evidence_missing` 增加 1，`archive_checked` 不增加 |

这些事件都留在对应组的 `events` 分母内。逐源失败时，只要另一源可比，`archive_checked` 仍增加 1。所有已加载来源都不可比时，顶层为 `unverifiable/no_comparable_bar`，该事件不计入 `archive_checked`。核验失败本身不剔除收益，也不改变仅保留确认组的筛选条件。

例如同组 4 条记录分别为原始 OHLC 无效、快照晚于判断、没有证据、归档可比。若 4 条均有时点可靠且无歧义的完整净收益，则 `evidence_missing=2`、`archive_checked=1`、`usable_returns=4`，归档可核对比例为 1/4。

旧记录照常参加原回测，缺失阶段不追补。回退本次功能时可一并恢复此前的行情解析、哨兵和分钟回测版本，保留已有 JSON 与 CSV。无需迁移或删除数据，也没有回踩影子开关。

### 6.5 通用分钟回测口径

- 数据：信号账本 `sentinel_alert_log` + `INTRADAY_BAR_ARCHIVE_DIR` 下的 5 分钟K线（从开启归档起积累，旧日期没有分钟数据会计为“数据不足”）。归档只写已收线的K线，每个来源一份 CSV，每次取数按K线开始时刻合并：本次响应里有的时刻覆盖旧值（明确修订），没有的保留（稀疏响应不会抹掉已归档的K线）；同一次响应里同一时刻有多行时保留最后一行，与实时解析同一规则。已有归档文件读取失败时保持原文件不动、本次不写（等下一次成功读取再合并），空文件按新文件处理。读取时同一时刻同样保留最后一行（兼容此前已写入重复行的旧文件），多个来源按不同时刻数选一份，不跨来源合并高低价。此前已被整份覆盖而丢失的K线无法恢复，对应样本仍计为 `data_gap`；读取时按交易日历只保留 09:30 至当日收盘（提前收盘日 13:00）之间的完整K线，盘后K线不进入日内结果；多个来源时取常规时段K线更多的一份。
- 提醒时刻（`timing_basis`）：已发送的提醒 = 账本时刻 + 推送延迟（`dispatch`）；只记录的候选 = 账本记录的判断时刻（`decision`）。账本时刻的耗时从取本轮时刻的那一刻起算，宏观请求、持仓核对、前一组取价都计入（`details.timing_clock="round_call"`）。以下记录标 `timing_uncertain=true`：既没有判断时刻也没有推送延迟、只有本轮开始时刻的旧记录（`round_start`）；有判断时刻但计时起点不含轮次前段耗时的记录（`decision_partial_clock`，以及没有 `timing_clock` 的推送记录）。任何情况下提醒时刻都不早于所用行情可得的时刻（`+quote_bound`）：尾根未收时为该K线开始 +1 秒；尾根已收线（`details.tail_bar_is_partial=false`）时收盘要到该K线结束才存在，为开始 +5 分 1 秒。
- 统计口径：各组外层为全量口径；`timing_verified` 是去掉时点不可确定记录后的主样本（成交数、胜率、错误率、平均净收益、期望、避免的损失、卖早率），剔除数在 `timing_uncertain_excluded`。比较策略时以主样本为准，全量口径只作参照。
- **模拟入场**取起点不早于提醒时刻的第一根 K 线开盘价。最晚允许到下一条 5 分钟边界（11:01 和 11:00:00 都最晚到 11:05），再晚记 `data_gap`、`gap_after=alert`，无法区分停牌和归档中断。缺提醒时刻、交易日或可用行情记 `data_insufficient`，缺展示止损或目标记 `missing_levels`，有行情但当天无后续可入场 K 线记 `unfilled`。
- **模拟离场**不跨夜。入场后的其他 K 线若开盘越过止损或目标，按开盘价成交（`gap_fill`）。无法确定同根触及止损与目标的先后时记 `ambiguous=true`，给出上下界，不计胜负。离场前缺根记 `data_gap`，未离场且行情在收盘前结束记 `incomplete`，均不计胜负。不足完整 30 分钟且未见跌回时，假突破为未知。
- 角色：`executed`（可执行且已送达）表示“按提醒模拟执行”，不是用户的真实成交；`warning`（止损触线预警 `stop_touch`、待核验止损 `stop_unverified`，文字明确尚未确认）只做假设退出，送达与否另计；`observe`（提醒明确不建议买入，如收线确认后现价已跌回）、`candidate`（被过滤的只记录候选，保存与可执行提醒相同的止损/目标/触发状态）、`undelivered`（发送失败）只做假设交易（`status=hypothetical`），各自分组。
- 成本：单边佣金 + 滑点 + 一半价差。
- 分组：按 kind、`confirmation`（触价 / 收线）、是否缺 VWAP、角色；硬止损、移动保护、触线预警、待核验止损、第一止盈分别统计。策略选择保留对照组：买入禁令下的入场（`/guard`）、止损后高位重新突破的入场（`/reentry`）单列；原触价未确认、之后才收在触发位上方的“重新突破”（`breakout_failed` 且 `re_breakout_after_failed_touch`）系统不给买点，按假设入场单列为 `breakout_failed/re_breakout/observe`，用来检验“不把重新突破当确认”这一选择；触价那根收盘缺失（`touch_bar_verified=false`）之后的再突破另列为 `breakout_failed/re_breakout_unverified_touch/observe`，不与触价确认失败后的再突破混在一起。同一次突破的触价与确认组不是独立成交，不能直接相加。重新入场去重候选（`sub_kind=dedupe_blocked_reentry`）的样本定义：假如只去掉**止损前那次已送达的突破提醒**留下的按日去重，本轮是否首次得到一个可执行的新买点。因此要求：已止损清仓、新计划满足重新入场例外；形态、盈亏比与正常提醒的可执行条件都满足（买入禁令生效时须已收线且站上 VWAP，触价或 VWAP 未知只算观察，不记、也不占用名额）；当前去重标记仍是止损那一刻的那个（止损后新计划自己的提醒改写了标记，说明这次机会已经推送过，不记）。每个突破位只在首次合格的那一轮记一条，不推送。止损前那次提醒有送达回执时单列为 `breakout_buy/…/reentry/dedupe_blocked/candidate`（关联原事件号与送达时刻），没有送达回执时另列为 `…/dedupe_blocked_undelivered/candidate`，不进入主对照组。候选带样本规则版本 `candidate_rule`；回测只把当前版本、且带止损时刻（`stopout_at_ts`）、止损时的去重标记（`original_breakout_mark_ts`）和主组所需的送达回执的行放进对照组，其余（此前版本写入、可能把已推送机会或补同步改写过的止损算进来的行）单列为 `…/dedupe_blocked_legacy/candidate` 并在 `_reentry_candidates` 中计数（`main` / `undelivered` / `legacy_excluded`），原始账本不改。这些旧行缺少可靠的持仓周期与成交记录，无法重算。入场那根开盘已在止损下方或目标上方、之后高低又跨过两线的歧义样本，另计 `ambiguous_entry_open_beyond_levels`，判定不变。累计回撤为每笔等名义本金的百分点累加，不是组合资金回撤。
- 指标：入场组为成交数、胜率、错误率、平均净收益、盈亏比、期望、等名义本金累计百分点回撤、假突破率（30 分钟内收盘跌回触发位）、15/30/60 分钟收益；退出组为避免的损失、卖早率、收回保护线比例；另有推送成功率、重试事件数、推送延迟中位数与 95 分位、同股同日同类重复率。重试按 `event_id` 只算一次。

## 7. 如何安全开启日线决策实验

1. 保持默认，积累至少一个完整的样本周期（建议数月、覆盖不同市况），并开启K线归档。
2. 运行两个离线工具，检查：新组相对 A 的买入期望与错误买入率是否改善、错失机会率是否显著上升、配对翻转是否“由错变对”多于“由对变错”、各月份折是否大多同向。
3. 先单独开启一个开关（例如 `DECISION_ENGINE=v2`），观察一段时间的信号账本与回测，再考虑下一个；不要同时切换全部开关，否则无法判断改善来自哪里。
4. 回滚：把对应开关改回默认值即可，历史记录中的影子字段不影响旧逻辑。
