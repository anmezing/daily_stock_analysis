# 📖 完整配置与部署指南

本文档包含 A股智能分析系统的完整配置说明，适合需要高级功能或特殊部署方式的用户。

> 💡 快速上手请参考 [README.md](../README.md)，本文档为进阶配置。

## 📁 项目结构

```
daily_stock_analysis/
├── main.py              # 主程序入口
├── src/                 # 核心业务逻辑
│   ├── analyzer.py      # AI 分析器
│   ├── config.py        # 配置管理
│   ├── notification.py  # 消息推送
│   └── ...
├── data_provider/       # 多数据源适配器
├── bot/                 # 机器人交互模块
├── api/                 # FastAPI 后端服务
├── apps/dsa-web/        # React 前端
├── docker/              # Docker 配置
├── docs/                # 项目文档
└── .github/workflows/   # GitHub Actions
```

## 📑 目录

- [项目结构](#项目结构)
- [GitHub Actions 详细配置](#github-actions-详细配置)
- [环境变量完整列表](#环境变量完整列表)
- [Docker 部署](#docker-部署)
- [本地运行详细配置](#本地运行详细配置)
- [定时任务配置](#定时任务配置)
- [通知渠道详细配置](#通知渠道详细配置)
- [数据源配置](#数据源配置)
- [高级功能](#高级功能)
- [回测功能](#回测功能)
- [本地 WebUI 管理界面](#本地-webui-管理界面)

---

## GitHub Actions 详细配置

### 1. Fork 本仓库

点击右上角 `Fork` 按钮

### 2. 配置 Secrets

进入你 Fork 的仓库 → `Settings` → `Secrets and variables` → `Actions` → `New repository secret`

<div align="center">
  <img src="../sources/secret_config.png" alt="GitHub Secrets 配置示意图" width="600">
</div>

#### AI 模型配置（二选一）

| Secret 名称 | 说明 | 必填 |
|------------|------|:----:|
| `GEMINI_API_KEY` | [Google AI Studio](https://aistudio.google.com/) 获取免费 Key | ✅* |
| `OPENAI_API_KEY` | OpenAI 兼容 API Key（支持 DeepSeek、通义千问等） | 可选 |
| `OPENAI_BASE_URL` | OpenAI 兼容 API 地址（如 `https://api.deepseek.com/v1`） | 可选 |
| `OPENAI_MODEL` | 模型名称（如 `gemini-3.1-pro-preview`、`deepseek-chat`、`gpt-5.2`） | 可选 |

> *注：`GEMINI_API_KEY` 和 `OPENAI_API_KEY` 至少配置一个

#### 通知渠道配置（可同时配置多个，全部推送）

| Secret 名称 | 说明 | 必填 |
|------------|------|:----:|
| `WECHAT_WEBHOOK_URL` | 企业微信 Webhook URL | 可选 |
| `FEISHU_WEBHOOK_URL` | 飞书 Webhook URL | 可选 |
| `TELEGRAM_BOT_TOKEN` | Telegram Bot Token（@BotFather 获取） | 可选 |
| `TELEGRAM_CHAT_ID` | Telegram Chat ID | 可选 |
| `TELEGRAM_MESSAGE_THREAD_ID` | Telegram Topic ID (用于发送到子话题) | 可选 |
| `DISCORD_WEBHOOK_URL` | Discord Webhook URL（[创建方法](https://support.discord.com/hc/en-us/articles/228383668)） | 可选 |
| `DISCORD_BOT_TOKEN` | Discord Bot Token（与 Webhook 二选一） | 可选 |
| `DISCORD_MAIN_CHANNEL_ID` | Discord Channel ID（使用 Bot 时需要） | 可选 |
| `EMAIL_SENDER` | 发件人邮箱（如 `xxx@qq.com`） | 可选 |
| `EMAIL_PASSWORD` | 邮箱授权码（非登录密码） | 可选 |
| `EMAIL_RECEIVERS` | 收件人邮箱（多个用逗号分隔，留空则发给自己） | 可选 |
| `EMAIL_SENDER_NAME` | 发件人显示名称（默认：daily_stock_analysis股票分析助手） | 可选 |
| `PUSHPLUS_TOKEN` | PushPlus Token（[获取地址](https://www.pushplus.plus)，国内推送服务） | 可选 |
| `SERVERCHAN3_SENDKEY` | Server酱³ Sendkey（[获取地址](https://sc3.ft07.com/)，手机APP推送服务） | 可选 |
| `CUSTOM_WEBHOOK_URLS` | 自定义 Webhook（支持钉钉等，多个用逗号分隔） | 可选 |
| `CUSTOM_WEBHOOK_BEARER_TOKEN` | 自定义 Webhook 的 Bearer Token（用于需要认证的 Webhook） | 可选 |
| `WEBHOOK_VERIFY_SSL` | Webhook HTTPS 证书校验（默认 true）。设为 false 可支持自签名证书。警告：关闭有严重安全风险（MITM），仅限可信内网 | 可选 |

> *注：至少配置一个渠道，配置多个则同时推送

#### 推送行为配置

| Secret 名称 | 说明 | 必填 |
|------------|------|:----:|
| `SINGLE_STOCK_NOTIFY` | 单股推送模式：设为 `true` 则每分析完一只股票立即推送 | 可选 |
| `REPORT_TYPE` | 报告类型：`simple`(精简)、`full`(完整)、`brief`(3-5句概括)，Docker环境推荐设为 `full` | 可选 |
| `REPORT_SUMMARY_ONLY` | 仅分析结果摘要：设为 `true` 时只推送汇总，不含个股详情；多股时适合快速浏览（默认 false，Issue #262） | 可选 |
| `REPORT_TEMPLATES_DIR` | Jinja2 模板目录（相对项目根，默认 `templates`） | 可选 |
| `REPORT_RENDERER_ENABLED` | 启用 Jinja2 模板渲染（默认 `false`，保证零回归） | 可选 |
| `REPORT_INTEGRITY_ENABLED` | 启用报告完整性校验，缺失必填字段时重试或占位补全（默认 `true`） | 可选 |
| `REPORT_INTEGRITY_RETRY` | 完整性校验重试次数（默认 `1`，`0` 表示仅占位不重试） | 可选 |
| `REPORT_HISTORY_COMPARE_N` | 历史信号对比条数，`0` 关闭（默认），`>0` 启用 | 可选 |
| `ANALYSIS_DELAY` | 个股分析和大盘分析之间的延迟（秒），避免API限流，如 `10` | 可选 |
| `MERGE_EMAIL_NOTIFICATION` | 个股与大盘复盘合并推送（默认 false），减少邮件数量、降低垃圾邮件风险；与 `SINGLE_STOCK_NOTIFY` 互斥（单股模式下合并不生效） | 可选 |
| `MARKDOWN_TO_IMAGE_CHANNELS` | 将 Markdown 转为图片发送的渠道（用逗号分隔）：telegram,wechat,custom,email；单股推送需同时配置且安装转图工具 | 可选 |
| `MARKDOWN_TO_IMAGE_MAX_CHARS` | 超过此长度不转图片，避免超大图片（默认 15000） | 可选 |
| `MD2IMG_ENGINE` | 转图引擎：`wkhtmltoimage`（默认，需 wkhtmltopdf）或 `markdown-to-file`（emoji 更好，需 `npm i -g markdown-to-file`） | 可选 |
| `PREFETCH_REALTIME_QUOTES` | 设为 `false` 可禁用实时行情预取，避免 efinance/akshare_em 全市场拉取（默认 true） | 可选 |

#### 其他配置

| Secret 名称 | 说明 | 必填 |
|------------|------|:----:|
| `STOCK_LIST` | 自选股代码，如 `600519,300750,002594` | ✅ |
| `TAVILY_API_KEYS` | [Tavily](https://tavily.com/) 搜索 API（新闻搜索） | 推荐 |
| `MINIMAX_API_KEYS` | [MiniMax](https://platform.minimaxi.com/) Coding Plan Web Search（结构化搜索结果） | 可选 |
| `BOCHA_API_KEYS` | [博查搜索](https://open.bocha.cn/) Web Search API（中文搜索优化，支持AI摘要，多个key用逗号分隔） | 可选 |
| `BRAVE_API_KEYS` | [Brave Search](https://brave.com/search/api/) API（隐私优先，美股优化，多个key用逗号分隔） | 可选 |
| `SERPAPI_API_KEYS` | [SerpAPI](https://serpapi.com/baidu-search-api?utm_source=github_daily_stock_analysis) 备用搜索 | 可选 |
| `XAI_API_KEYS / XAI_API_KEY` | [xAI](https://console.x.ai/) API Key（美股 `X` 社交信号补充，使用 Grok `x_search` 工具；支持多 key 轮换） | 可选 |
| `XAI_SEARCH_MODEL` | xAI `X Search` 使用的模型（默认 `grok-4-1-fast-reasoning`） | 可选 |
| `SEARXNG_BASE_URLS` | SearXNG 自建实例（无配额兜底，需在 settings.yml 启用 format: json） | 可选 |
| `TUSHARE_TOKEN` | [Tushare Pro](https://tushare.pro/weborder/#/login?reg=834638 ) Token | 可选 |
| `ENABLE_CHIP_DISTRIBUTION` | 启用筹码分布（Actions 默认 false；需筹码数据时在 Variables 中设为 true，接口可能不稳定） | 可选 |

#### ✅ 最小配置示例

如果你想快速开始，最少需要配置以下项：

1. **AI 模型**：`AIHUBMIX_KEY`（[AIHubmix](https://aihubmix.com/?aff=CfMq)，一 Key 多模型）、`GEMINI_API_KEY` 或 `OPENAI_API_KEY`
2. **通知渠道**：至少配置一个，如 `WECHAT_WEBHOOK_URL` 或 `EMAIL_SENDER` + `EMAIL_PASSWORD`
3. **股票列表**：`STOCK_LIST`（必填）
4. **搜索 API**：`TAVILY_API_KEYS`（强烈推荐，用于新闻搜索）

> 💡 配置完以上 4 项即可开始使用！

### 3. 启用 Actions

1. 进入你 Fork 的仓库
2. 点击顶部的 `Actions` 标签
3. 如果看到提示，点击 `I understand my workflows, go ahead and enable them`

### 4. 手动测试

1. 进入 `Actions` 标签
2. 左侧选择 `每日股票分析` workflow
3. 点击右侧的 `Run workflow` 按钮
4. 选择运行模式
5. 点击绿色的 `Run workflow` 确认

### 5. 完成！

默认会在 **美东开盘后 30 分钟（10:00 ET）** 自动执行，对应北京时间通常为 **夏令时 22:00，冬令时 23:00**。GitHub Actions 可能排队延迟启动，工作流会按计划 cron 与美东夏令/冬令状态判定，避免开盘后任务因实际启动较晚而误跳过。

---

## 环境变量完整列表

### AI 模型配置

> 完整说明见 [LLM 配置指南](LLM_CONFIG_GUIDE.md)（三层配置、渠道模式、Vision、Agent、排错）。

| 变量名 | 说明 | 默认值 | 必填 |
|--------|------|--------|:----:|
| `LITELLM_MODEL` | 主模型，格式 `provider/model`（如 `gemini/gemini-2.5-flash`），推荐优先使用 | - | 否 |
| `LITELLM_FALLBACK_MODELS` | 备选模型，逗号分隔 | - | 否 |
| `LLM_CHANNELS` | 渠道名称列表（逗号分隔），配合 `LLM_{NAME}_*` 使用，详见 [LLM 配置指南](LLM_CONFIG_GUIDE.md) | - | 否 |
| `LLM_EXTRA_HEADERS` | OpenAI 兼容中转站额外请求头，JSON 对象；留空则不注入，渠道级 `LLM_{NAME}_EXTRA_HEADERS` 可覆盖同名字段 | - | 否 |
| `LITELLM_CONFIG` | LiteLLM YAML 配置文件路径（高级） | - | 否 |
| `AIHUBMIX_KEY` | [AIHubmix](https://aihubmix.com/?aff=CfMq) API Key，一 Key 切换使用全系模型，无需额外配置 Base URL | - | 可选 |
| `GEMINI_API_KEY` | Google Gemini API Key | - | 可选 |
| `GEMINI_MODEL` | 主模型名称（legacy，`LITELLM_MODEL` 优先） | `gemini-3-flash-preview` | 否 |
| `GEMINI_MODEL_FALLBACK` | 备选模型（legacy） | `gemini-2.5-flash` | 否 |
| `OPENAI_API_KEY` | OpenAI 兼容 API Key | - | 可选 |
| `OPENAI_BASE_URL` | OpenAI 兼容 API 地址 | - | 可选 |
| `OPENAI_MODEL` | OpenAI 模型名称（legacy，AIHubmix 用户可填如 `gemini-3.1-pro-preview`、`gpt-5.2`） | `gpt-5.2` | 可选 |
| `ANTHROPIC_API_KEY` | Anthropic Claude API Key | - | 可选 |
| `ANTHROPIC_MODEL` | Claude 模型名称 | `claude-3-5-sonnet-20241022` | 可选 |
| `ANTHROPIC_TEMPERATURE` | Claude 温度参数（0.0-1.0） | `0.7` | 可选 |
| `ANTHROPIC_MAX_TOKENS` | Claude 响应最大 token 数 | `8192` | 可选 |

> *注：`AIHUBMIX_KEY`、`GEMINI_API_KEY`、`ANTHROPIC_API_KEY` 和 `OPENAI_API_KEY` 至少配置一个。`AIHUBMIX_KEY` 无需配置 `OPENAI_BASE_URL`，系统自动适配。

### 通知渠道配置

| 变量名 | 说明 | 必填 |
|--------|------|:----:|
| `WECHAT_WEBHOOK_URL` | 企业微信机器人 Webhook URL | 可选 |
| `FEISHU_WEBHOOK_URL` | 飞书机器人 Webhook URL | 可选 |
| `TELEGRAM_BOT_TOKEN` | Telegram Bot Token | 可选 |
| `TELEGRAM_CHAT_ID` | Telegram Chat ID | 可选 |
| `TELEGRAM_MESSAGE_THREAD_ID` | Telegram Topic ID | 可选 |
| `DISCORD_WEBHOOK_URL` | Discord Webhook URL | 可选 |
| `DISCORD_BOT_TOKEN` | Discord Bot Token（与 Webhook 二选一） | 可选 |
| `DISCORD_MAIN_CHANNEL_ID` | Discord Channel ID（使用 Bot 时需要） | 可选 |
| `DISCORD_MAX_WORDS` | Discord 最大字数限制（默认 免费服务器限制2000） | 可选 |
| `EMAIL_SENDER` | 发件人邮箱 | 可选 |
| `EMAIL_PASSWORD` | 邮箱授权码（非登录密码） | 可选 |
| `EMAIL_RECEIVERS` | 收件人邮箱（逗号分隔，留空发给自己） | 可选 |
| `EMAIL_SENDER_NAME` | 发件人显示名称 | 可选 |
| `STOCK_GROUP_N` / `EMAIL_GROUP_N` | 股票分组发往不同邮箱（Issue #268），如 `STOCK_GROUP_1=600519,300750` 与 `EMAIL_GROUP_1=user1@example.com` 配对 | 可选 |
| `CUSTOM_WEBHOOK_URLS` | 自定义 Webhook（逗号分隔） | 可选 |
| `CUSTOM_WEBHOOK_BEARER_TOKEN` | 自定义 Webhook Bearer Token | 可选 |
| `WEBHOOK_VERIFY_SSL` | Webhook HTTPS 证书校验（默认 true）。设为 false 可支持自签名。警告：关闭有严重安全风险 | 可选 |
| `PUSHOVER_USER_KEY` | Pushover 用户 Key | 可选 |
| `PUSHOVER_API_TOKEN` | Pushover API Token | 可选 |
| `PUSHPLUS_TOKEN` | PushPlus Token（国内推送服务） | 可选 |
| `SERVERCHAN3_SENDKEY` | Server酱³ Sendkey | 可选 |

#### 飞书云文档配置（可选，解决消息截断问题）

| 变量名 | 说明 | 必填 |
|--------|------|:----:|
| `FEISHU_APP_ID` | 飞书应用 ID | 可选 |
| `FEISHU_APP_SECRET` | 飞书应用 Secret | 可选 |
| `FEISHU_FOLDER_TOKEN` | 飞书云盘文件夹 Token | 可选 |

> 飞书云文档配置步骤：
> 1. 在 [飞书开发者后台](https://open.feishu.cn/app) 创建应用
> 2. 配置 GitHub Secrets
> 3. 创建群组并添加应用机器人
> 4. 在云盘文件夹中添加群组为协作者（可管理权限）

### 搜索服务配置

| 变量名 | 说明 | 必填 |
|--------|------|:----:|
| `TAVILY_API_KEYS` | Tavily 搜索 API Key（推荐） | 推荐 |
| `MINIMAX_API_KEYS` | MiniMax Coding Plan Web Search（结构化搜索结果） | 可选 |
| `BOCHA_API_KEYS` | 博查搜索 API Key（中文优化） | 可选 |
| `BRAVE_API_KEYS` | Brave Search API Key（美股优化） | 可选 |
| `SERPAPI_API_KEYS` | SerpAPI 备用搜索 | 可选 |
| `SEARXNG_BASE_URLS` | SearXNG 自建实例（无配额兜底，需在 settings.yml 启用 format: json） | 可选 |
| `NEWS_MAX_AGE_DAYS` | 新闻最大时效（天），搜索时限制结果在近期内 | 默认 `3` |
| `BIAS_THRESHOLD` | 乖离率基础阈值（%）；实际阈值取它与市场下限的较大值：A 股 5%、港股 6%、美股 8%，强势多头再乘市场系数（A 股/港股 1.5、美股 1.6） | 默认 `5.0` |

### 数据源配置

| 变量名 | 说明 | 默认值 | 必填 |
|--------|------|--------|:----:|
| `TUSHARE_TOKEN` | Tushare Pro Token | - | 可选 |
| `ENABLE_REALTIME_QUOTE` | 启用实时行情（关闭后使用历史收盘价分析） | `true` | 可选 |
| `ENABLE_REALTIME_TECHNICAL_INDICATORS` | 盘中实时技术面：启用时用实时价计算 MA5/MA10/MA20 与多头排列（Issue #234）；关闭则用昨日收盘 | `true` | 可选 |
| `ENABLE_CHIP_DISTRIBUTION` | 启用筹码分布分析（该接口不稳定，云端部署建议关闭）。GitHub Actions 用户需在 Repository Variables 中设置 `ENABLE_CHIP_DISTRIBUTION=true` 方可启用；workflow 默认关闭。 | `true` | 可选 |
| `ENABLE_EASTMONEY_PATCH` | 东财接口补丁：东财接口频繁失败（如 RemoteDisconnected、连接被关闭）时建议设为 `true`，注入 NID 令牌与随机 User-Agent 以降低被限流概率 | `false` | 可选 |
| `REALTIME_SOURCE_PRIORITY` | 实时行情数据源优先级（逗号分隔），如 `tencent,akshare_sina,efinance,akshare_em` | 见 .env.example | 可选 |
| `ENABLE_FUNDAMENTAL_PIPELINE` | 基本面聚合总开关；关闭时仅返回 `not_supported` 块，不改变原分析链路 | `true` | 可选 |
| `FUNDAMENTAL_STAGE_TIMEOUT_SECONDS` | 基本面阶段总时延预算（秒） | `12.0` | 可选 |
| `FUNDAMENTAL_FETCH_TIMEOUT_SECONDS` | 单能力源调用超时（秒） | `10.0` | 可选 |
| `FUNDAMENTAL_RETRY_MAX` | 基本面能力重试次数（含首次） | `1` | 可选 |
| `FUNDAMENTAL_CACHE_TTL_SECONDS` | 基本面聚合缓存 TTL（秒），短缓存减轻重复拉取 | `120` | 可选 |
| `FUNDAMENTAL_CACHE_MAX_ENTRIES` | 基本面缓存最大条目数（TTL 内按时间淘汰） | `256` | 可选 |

> 行为说明：
> - A 股：按 `valuation/growth/earnings/institution/capital_flow/dragon_tiger/boards` 聚合能力返回；
> - ETF：返回可得项，缺失能力标记为 `not_supported`，整体不影响原流程；
> - 美股：SEC 官方接口（财报、已披露增速、内部人/举牌申报）+ yfinance（PE/Forward PE/PB/PS/PEG/EV-EBITDA、利润率、Beta、52 周区间、分析师目标价、财报日）按块合并；
> - 港股：yfinance 结构化基本面（增速、利润率、估值、分析师目标价、财报日）；
> - 任何异常走 fail-open，仅记录错误，不影响技术面/新闻/筹码主链路。
> - 字段契约：
>   - `fundamental_context.boards.data` = `sector_rankings`（板块涨跌榜，结构 `{top, bottom}`）；
>   - `get_stock_info.belong_boards` = 个股所属板块列表；
>   - `get_stock_info.boards` 为兼容别名，值与 `belong_boards` 相同（未来仅在大版本考虑移除）；
>   - `get_stock_info.sector_rankings` 与 `fundamental_context.boards.data` 保持一致。
> - 板块涨跌榜使用固定回退顺序：`AkShare(EM->Sina) -> Tushare -> efinance`（为稳定性有意固定，不跟全局 priority 走）。
> - 超时控制为 `best-effort` 软超时：阶段会按预算快速降级继续执行，但不保证硬中断底层三方调用。
> - `FUNDAMENTAL_STAGE_TIMEOUT_SECONDS=12` 表示新增基本面阶段的目标预算，不是严格硬 SLA。美股 SEC 官方接口冷启动约 5 秒，预算过小会直接超时并让估值/增速/财报日期在提示词中缺失；慢网络可继续调大。
> - 美股基本面由 SEC（财报与已披露增速）与 yfinance（PE/Forward PE/PB/PS/PEG/EV-EBITDA、利润率、Beta、52 周区间、分析师目标价、财报日）按块合并，任一成功都会进入 `fundamental_context`。
> - 若要硬 SLA，请在后续版本升级为子进程隔离执行并在超时后强制终止。

### 其他配置

| 变量名 | 说明 | 默认值 |
|--------|------|--------|
| `STOCK_LIST` | 自选股代码（逗号分隔） | - |
| `ADMIN_AUTH_ENABLED` | Web 登录：设为 `true` 启用密码保护；首次访问在网页设置初始密码，可在「系统设置 > 修改密码」修改；忘记密码执行 `python -m src.auth reset_password` | `false` |
| `TRUST_X_FORWARDED_FOR` | 反向代理部署时设为 `true`，从 `X-Forwarded-For` 获取真实 IP（限流等）；直连公网时保持 `false` 防伪造 | `false` |
| `MAX_WORKERS` | 并发线程数 | `3` |
| `MARKET_REVIEW_ENABLED` | 启用大盘复盘 | `true` |
| `MARKET_REVIEW_REGION` | 大盘复盘市场区域：cn(A股)、us(美股)、both(两者)，us 适合仅关注美股的用户 | `cn` |
| `TRADING_DAY_CHECK_ENABLED` | 交易日检查：默认 `true`，非交易日跳过执行；设为 `false` 或使用 `--force-run` 可强制执行（Issue #373） | `true` |
| `SCHEDULE_ENABLED` | 启用定时任务 | `false` |
| `SCHEDULE_TIME` | 定时执行时间 | `18:00` |
| `LOG_DIR` | 日志目录 | `./logs` |
| `DATABASE_URL` | 外部数据库连接 URL (PostgreSQL/MySQL)。配置后优先使用，解决 GitHub Actions 与本地数据同步问题。未配置时降级使用本地 SQLite。 | - |

---

## Docker 部署

Dockerfile 使用多阶段构建，前端会在构建镜像时自动打包并内置到 `static/`。
如需覆盖静态资源，可挂载本地 `static/` 到容器内 `/app/static`。
运行中的 `server` 容器默认直接复用 `/app/static` 里的预构建产物，不要求容器内保留 `apps/dsa-web` 源码目录或运行时安装 `npm`；若 WebUI 无法打开，请优先确认 `/app/static/index.html` 是否存在。

### 快速启动

```bash
# 1. 克隆仓库
git clone https://github.com/ZhuLinsen/daily_stock_analysis.git
cd daily_stock_analysis

# 2. 配置环境变量
cp .env.example .env
vim .env  # 填入 API Key 和配置

# 3. 启动容器
docker-compose -f ./docker/docker-compose.yml up -d server     # Web 服务模式（推荐，提供 API 与 WebUI）
docker-compose -f ./docker/docker-compose.yml up -d analyzer   # 定时任务模式
docker-compose -f ./docker/docker-compose.yml up -d            # 同时启动两种模式

# 4. 访问 WebUI
# http://localhost:8000

# 5. 查看日志
docker-compose -f ./docker/docker-compose.yml logs -f server
```

### 运行模式说明

| 命令 | 说明 | 端口 |
|------|------|------|
| `docker-compose -f ./docker/docker-compose.yml up -d server` | Web 服务模式，提供 API 与 WebUI | 8000 |
| `docker-compose -f ./docker/docker-compose.yml up -d analyzer` | 定时任务模式，每日自动执行 | - |
| `docker-compose -f ./docker/docker-compose.yml up -d` | 同时启动两种模式 | 8000 |

### Docker Compose 配置

`docker-compose.yml` 使用 YAML 锚点复用配置：

```yaml
version: '3.8'

x-common: &common
  build:
    context: ..
    dockerfile: docker/Dockerfile
  restart: unless-stopped
  env_file:
    - ../.env
  environment:
    - TZ=Asia/Shanghai
  volumes:
    - ../data:/app/data
    - ../logs:/app/logs
    - ../reports:/app/reports
    - ../.env:/app/.env

services:
  # 定时任务模式
  analyzer:
    <<: *common
    container_name: stock-analyzer

  # FastAPI 模式
  server:
    <<: *common
    container_name: stock-server
    command: ["python", "main.py", "--serve-only", "--host", "0.0.0.0", "--port", "8000"]
    ports:
      - "8000:8000"
```

### 常用命令

```bash
# 查看运行状态
docker-compose -f ./docker/docker-compose.yml ps

# 查看日志
docker-compose -f ./docker/docker-compose.yml logs -f server

# 停止服务
docker-compose -f ./docker/docker-compose.yml down

# 重建镜像（代码更新后）
docker-compose -f ./docker/docker-compose.yml build --no-cache
docker-compose -f ./docker/docker-compose.yml up -d server
```

### 手动构建镜像

```bash
docker build -f docker/Dockerfile -t stock-analysis .
docker run -d --env-file .env -p 8000:8000 -v ./data:/app/data stock-analysis python main.py --serve-only --host 0.0.0.0 --port 8000
```

---

## 本地运行详细配置

### 安装依赖

```bash
# Python 3.10+ 推荐
pip install -r requirements.txt

# 或使用 conda
conda create -n stock python=3.10
conda activate stock
pip install -r requirements.txt
```

**智能导入依赖**：`pypinyin`（名称→代码拼音匹配）和 `openpyxl`（Excel .xlsx 解析）已包含在 `requirements.txt` 中，执行上述 `pip install -r requirements.txt` 时会自动安装。若使用智能导入（图片/CSV/Excel/剪贴板）功能，请确保依赖已正确安装；缺失时可能报 `ModuleNotFoundError`。

### 命令行参数

```bash
python main.py                        # 完整分析（个股 + 大盘复盘）
python main.py --market-review        # 仅大盘复盘
python main.py --no-market-review     # 仅个股分析
python main.py --stocks 600519,300750 # 指定股票
python main.py --dry-run              # 仅获取数据，不 AI 分析
python main.py --no-notify            # 不发送推送
python main.py --schedule             # 定时任务模式
python main.py --force-run            # 非交易日也强制执行（Issue #373）
python main.py --debug                # 调试模式（详细日志）
python main.py --workers 5            # 指定并发数
```

---

## 定时任务配置

### GitHub Actions 定时

编辑 `.github/workflows/daily_analysis.yml`:

```yaml
schedule:
  # GitHub Actions 仅支持 UTC；若要跟随美东夏令时/冬令时切换，
  # 需要同时声明两个 cron，再在工作流里按计划 cron 和美东时区状态判断。
  - cron: '0 14 * * 1-5'  # 夏令时：北京时间 22:00（美东 10:00）
  - cron: '0 15 * * 1-5'  # 冬令时：北京时间 23:00（美东 10:00）
```

常用固定北京时间对照：

| 北京时间 | UTC cron 表达式 |
|---------|----------------|
| 09:30 | `'30 1 * * 1-5'` |
| 12:00 | `'0 4 * * 1-5'` |
| 15:00 | `'0 7 * * 1-5'` |
| 18:00 | `'0 10 * * 1-5'` |
| 21:00 | `'0 13 * * 1-5'` |

若希望跟随美股开盘时间自动切换，推荐：

| 目标窗口 | cron 配置 | 备注 |
|---------|-----------|------|
| 美东 10:00（开盘后 30 分钟） | `'0 14 * * 1-5'` + `'0 15 * * 1-5'` | 夏令时对应北京时间 22:00，冬令时对应 23:00；工作流按计划 cron 与美东夏令/冬令状态判断，避免备用 cron 重复运行，也避免 runner 延迟启动时误跳过 |

#### GitHub Actions 非交易日手动运行（Issue #461 / #466）

`daily_analysis.yml` 支持两种控制方式：

- `TRADING_DAY_CHECK_ENABLED`：仓库级配置（`Settings → Secrets and variables → Actions`），默认 `true`
- `workflow_dispatch.force_run`：手动触发时的单次开关，默认 `false`

推荐优先级理解：

| 配置组合 | 非交易日行为 |
|---------|-------------|
| `TRADING_DAY_CHECK_ENABLED=true` + `force_run=false` | 跳过执行（默认行为） |
| `TRADING_DAY_CHECK_ENABLED=true` + `force_run=true` | 本次强制执行 |
| `TRADING_DAY_CHECK_ENABLED=false` + `force_run=false` | 始终执行（定时和手动都不检查交易日） |
| `TRADING_DAY_CHECK_ENABLED=false` + `force_run=true` | 始终执行 |

手动触发步骤：

1. 打开 `Actions → 每日股票分析 → Run workflow`
2. 选择 `mode`（`full` / `market-only` / `stocks-only`）
3. 若当天是非交易日且希望仍执行，将 `force_run` 设为 `true`
4. 点击 `Run workflow`

### 本地定时任务

内建的定时任务调度器支持每天在指定时间（默认 18:00）运行分析。

#### 命令行方式

```bash
# 启动定时模式（启动时立即执行一次，随后每天 18:00 执行）
python main.py --schedule

# 启动定时模式（启动时不执行，仅等待下次定时触发）
python main.py --schedule --no-run-immediately
```

#### 环境变量方式

你也可以通过环境变量配置定时行为（适用于 Docker 或 .env）：

| 变量名 | 说明 | 默认值 | 示例 |
|--------|------|:-------:|:-----:|
| `SCHEDULE_ENABLED` | 是否启用定时任务 | `false` | `true` |
| `SCHEDULE_TIME` | 每日执行时间 (HH:MM) | `18:00` | `09:30` |
| `SCHEDULE_RUN_IMMEDIATELY` | 启动服务时是否立即运行一次 | `true` | `false` |
| `TRADING_DAY_CHECK_ENABLED` | 交易日检查：非交易日跳过执行；设为 `false` 可强制执行 | `true` | `false` |

例如在 Docker 中配置：

```bash
# 设置启动时不立即分析
docker run -e SCHEDULE_ENABLED=true -e SCHEDULE_RUN_IMMEDIATELY=false ...
```

#### 交易日判断（Issue #373）

默认根据自选股市场（A 股 / 港股 / 美股）和 `MARKET_REVIEW_REGION` 判断是否为交易日：
- 使用 `exchange-calendars` 区分 A 股 / 港股 / 美股各自的交易日历（含节假日）
- 混合持仓时，每只股票只在其市场开市日分析，休市股票当日跳过
- 全部相关市场均为非交易日时，整体跳过执行（不启动 pipeline、不发推送）
- 覆盖方式：`TRADING_DAY_CHECK_ENABLED=false` 或 命令行 `--force-run`

#### 使用 Crontab

如果不想使用常驻进程，也可以使用系统的 Cron：

```bash
crontab -e
# 添加：0 18 * * 1-5 cd /path/to/project && python main.py
```

---

## 通知渠道详细配置

### 企业微信

1. 在企业微信群聊中添加"群机器人"
2. 复制 Webhook URL
3. 设置 `WECHAT_WEBHOOK_URL`

### 飞书

1. 在飞书群聊中添加"自定义机器人"
2. 复制 Webhook URL
3. 设置 `FEISHU_WEBHOOK_URL`

### Telegram

1. 与 @BotFather 对话创建 Bot
2. 获取 Bot Token
3. 获取 Chat ID（可通过 @userinfobot）
4. 设置 `TELEGRAM_BOT_TOKEN` 和 `TELEGRAM_CHAT_ID`
5. (可选) 如需发送到 Topic，设置 `TELEGRAM_MESSAGE_THREAD_ID` (从 Topic 链接末尾获取)

### 邮件

1. 开启邮箱的 SMTP 服务
2. 获取授权码（非登录密码）
3. 设置 `EMAIL_SENDER`、`EMAIL_PASSWORD`、`EMAIL_RECEIVERS`

支持的邮箱：
- QQ 邮箱：smtp.qq.com:465
- 163 邮箱：smtp.163.com:465
- Gmail：smtp.gmail.com:587

**股票分组发往不同邮箱**（Issue #268，可选）：
配置 `STOCK_GROUP_N` 与 `EMAIL_GROUP_N` 可实现不同股票组的报告发送到不同邮箱，例如多人共享分析时互不干扰。大盘复盘会发往所有配置的邮箱。

```bash
STOCK_GROUP_1=600519,300750
EMAIL_GROUP_1=user1@example.com
STOCK_GROUP_2=002594,AAPL
EMAIL_GROUP_2=user2@example.com
```

### 自定义 Webhook

支持任意 POST JSON 的 Webhook，包括：
- 钉钉机器人
- Discord Webhook
- Slack Webhook
- Bark（iOS 推送）
- 自建服务

设置 `CUSTOM_WEBHOOK_URLS`，多个用逗号分隔。

### Discord

Discord 支持两种方式推送：

**方式一：Webhook（推荐，简单）**

1. 在 Discord 频道设置中创建 Webhook
2. 复制 Webhook URL
3. 配置环境变量：

```bash
DISCORD_WEBHOOK_URL=https://discord.com/api/webhooks/xxx/yyy
```

**方式二：Bot API（需要更多权限）**

1. 在 [Discord Developer Portal](https://discord.com/developers/applications) 创建应用
2. 创建 Bot 并获取 Token
3. 邀请 Bot 到服务器
4. 获取频道 ID（开发者模式下右键频道复制）
5. 配置环境变量：

```bash
DISCORD_BOT_TOKEN=your_bot_token
DISCORD_MAIN_CHANNEL_ID=your_channel_id
```

### Pushover（iOS/Android 推送）

[Pushover](https://pushover.net/) 是一个跨平台的推送服务，支持 iOS 和 Android。

1. 注册 Pushover 账号并下载 App
2. 在 [Pushover Dashboard](https://pushover.net/) 获取 User Key
3. 创建 Application 获取 API Token
4. 配置环境变量：

```bash
PUSHOVER_USER_KEY=your_user_key
PUSHOVER_API_TOKEN=your_api_token
```

特点：
- 支持 iOS/Android 双平台
- 支持通知优先级和声音设置
- 免费额度足够个人使用（每月 10,000 条）
- 消息可保留 7 天

### Markdown 转图片（可选）

配置 `MARKDOWN_TO_IMAGE_CHANNELS` 可将报告以图片形式发送至不支持 Markdown 的渠道（telegram, wechat, custom, email）。

**依赖安装**：

1. **imgkit**：已包含在 `requirements.txt`，执行 `pip install -r requirements.txt` 时会自动安装
2. **wkhtmltopdf**（默认引擎）：系统级依赖，需手动安装：
   - **macOS**：`brew install wkhtmltopdf`
   - **Debian/Ubuntu**：`apt install wkhtmltopdf`
3. **markdown-to-file**（可选，emoji 支持更好）：`npm i -g markdown-to-file`，并设置 `MD2IMG_ENGINE=markdown-to-file`

未安装或安装失败时，将自动回退为 Markdown 文本发送。

**单股推送 + 图片发送**（Issue #455）：

单股推送模式（`SINGLE_STOCK_NOTIFY=true`）下，若希望 Telegram 等渠道以图片形式推送，需同时配置 `MARKDOWN_TO_IMAGE_CHANNELS=telegram` 并安装转图工具（wkhtmltopdf 或 markdown-to-file）。个股日报汇总同样支持转图，无需额外配置。

**故障排查**：若日志出现「Markdown 转图片失败，将回退为文本发送」，请检查 `MARKDOWN_TO_IMAGE_CHANNELS` 配置及转图工具是否已正确安装（`which wkhtmltoimage` 或 `which m2f`）。

---

## 数据源配置

系统默认使用 AkShare（免费），也支持其他数据源：

### AkShare（默认）
- 免费，无需配置
- 数据来源：东方财富爬虫

### Tushare Pro
- 需要注册获取 Token
- 更稳定，数据更全
- 设置 `TUSHARE_TOKEN`

### Baostock
- 免费，无需配置
- 作为备用数据源

### YFinance
- 免费，无需配置
- 支持美股/港股数据
- 在美股/港股普通个股链路中永远作为最后兜底
- 美股指数（如 `SPX`、`DJI`、`IXIC`）继续保持 YFinance 优先

### 美股/港股 API 优先策略
- 系统会先收集所有**已配置且可用**的 API 型数据源，并按 `priority` 从小到大尝试；`YfinanceFetcher` 永远固定最后兜底
- 当前支持纳入该链路的 API 型数据源：`TwelveDataFetcher`、`LongbridgeFetcher`
- 仅配置 Twelve Data 时：`TwelveDataFetcher -> YfinanceFetcher`
- 仅配置 Longbridge 时：`LongbridgeFetcher -> YfinanceFetcher`
- 同时配置 Twelve Data 与 Longbridge 时：按 `TWELVEDATA_PRIORITY` / `LONGBRIDGE_PRIORITY` 排序后，再由 `YfinanceFetcher` 兜底
- 若未配置任何 API 型数据源，则保持原有行为，仅使用 `YfinanceFetcher`
- A 股路由保持不变；本次改造不影响 `EfinanceFetcher`、`AkshareFetcher`、`TushareFetcher`、`PytdxFetcher`、`BaostockFetcher`

### Twelve Data
- 无需开户，只需配置 `TWELVEDATA_API_KEY`
- 历史日线使用 Twelve Data 官方 `time_series` 接口；实时行情使用官方 `quote` 接口
- `quote` 会直接映射价格、涨跌幅、成交量、开盘价、最高价、最低价、昨收与 52 周高低点
- 量比会基于 Twelve Data `time_series` 的最近 5 个已完成日线成交量补算；换手率会优先基于 Twelve Data `statistics.stock_statistics.float_shares` 计算，缺失时回退 `shares_outstanding`
- 若当前 Twelve Data 套餐不支持 `statistics` 或返回字段不完整，`turnover_rate` 会优雅降级为 `None`，后续仍可由其他数据源补充
- 港股代码在必要时会通过 `symbol_search` 做 symbol 归一；常用配置项：
  - `TWELVEDATA_API_KEY`
  - `TWELVEDATA_PRIORITY`（默认 `2`）
  - `TWELVEDATA_TIMEOUT_SECONDS`（默认 `10`）
  - `TWELVEDATA_US_HK_ENABLE`（默认 `true`）

### Longbridge
- 需要完整配置 `LONGBRIDGE_APP_KEY`、`LONGBRIDGE_APP_SECRET`、`LONGBRIDGE_ACCESS_TOKEN`
- 凭据完整后自动加入同一条美股/港股 API 优先链
- `LONGBRIDGE_PRIORITY` 用于控制它在 API 型数据源中的顺序；默认 `5`

### 东财接口频繁失败时的处理

若日志出现 `RemoteDisconnected`、`push2his.eastmoney.com` 连接被关闭等，多为东财限流。建议：

1. 在 `.env` 中设置 `ENABLE_EASTMONEY_PATCH=true`
2. 将 `MAX_WORKERS=1` 降低并发
3. 若已配置 Tushare，可优先使用 Tushare 数据源

---

## 高级功能

### 港股支持

使用 `hk` 前缀指定港股代码：

```bash
STOCK_LIST=600519,hk00700,hk01810
```

### ETF 与指数分析

针对指数跟踪型 ETF 和美股指数（如 VOO、QQQ、SPY、510050、SPX、DJI、IXIC），分析仅关注**指数走势、跟踪误差、市场流动性**，不纳入基金管理人/发行方的公司层面风险（诉讼、声誉、高管变动等）。风险警报与业绩预期均基于指数成分股整体表现，避免将基金公司新闻误判为标的本身利空。详见 Issue #274。

### 多模型切换

配置多个模型，系统自动切换：

```bash
# Gemini（主力）
GEMINI_API_KEY=xxx
GEMINI_MODEL=gemini-3-flash-preview

# OpenAI 兼容（备选）
OPENAI_API_KEY=xxx
OPENAI_BASE_URL=https://api.deepseek.com/v1
OPENAI_MODEL=deepseek-chat
# 思考模式：deepseek-reasoner、deepseek-r1、qwq 等自动识别；deepseek-chat 系统按模型名自动启用
```

### LiteLLM 直接集成（多模型 + 多 Key 负载均衡）

详见 [LLM 配置指南](LLM_CONFIG_GUIDE.md)。本项目通过 [LiteLLM](https://github.com/BerriAI/litellm) 统一调用所有 LLM，无需单独启动 Proxy 服务。

**两层机制**：同一模型多 Key 轮换（Router）与跨模型降级（Fallback）分层独立，互不干扰。

**多 Key + 跨模型降级配置示例**：

```env
# 主模型：3 个 Gemini Key 轮换，任一 429 时 Router 自动切换下一个 Key
GEMINI_API_KEYS=key1,key2,key3
LITELLM_MODEL=gemini/gemini-3-flash-preview

# 跨模型降级：主模型全部 Key 均失败时，按序尝试 Claude → GPT
# 需配置对应 API Key：ANTHROPIC_API_KEY、OPENAI_API_KEY
LITELLM_FALLBACK_MODELS=anthropic/claude-3-5-sonnet-20241022,openai/gpt-4o-mini
```

**预期行为**：首次请求用 `key1`；若 429，Router 下次用 `key2`；若 3 个 Key 均不可用，则切换到 Claude，再失败则切换到 GPT。

> ⚠️ `LITELLM_MODEL` 必须包含 provider 前缀（如 `gemini/`、`anthropic/`、`openai/`），
> 否则系统无法识别应使用哪组 API Key。旧格式的 `GEMINI_MODEL`（无前缀）仅用于未配置 `LITELLM_MODEL` 时的自动推断。

**依赖说明**：`requirements.txt` 中保留 `openai>=1.0.0`，因 LiteLLM 内部依赖 OpenAI SDK 作为统一接口；显式保留可确保版本兼容性，用户无需单独配置。

**视觉模型（图片提取股票代码）**：详见 [LLM 配置指南 - Vision](LLM_CONFIG_GUIDE.md#41-vision-模型图片识别股票代码)。

从图片提取股票代码（如 `/api/v1/stocks/extract-from-image`）使用 LiteLLM Vision，采用 OpenAI `image_url` 格式，支持 Gemini、Claude、OpenAI、DeepSeek 等 Vision-capable 模型。返回 `items`（code、name、confidence）及兼容的 `codes` 数组。

> 兼容性说明：`/api/v1/stocks/extract-from-image` 响应在原 `codes` 基础上新增 `items` 字段。若下游客户端使用严格 JSON Schema 且不接受未知字段，请同步更新 schema。

**智能导入**：除图片外，还支持 CSV/Excel 文件及剪贴板粘贴（`/api/v1/stocks/parse-import`），自动解析代码/名称列，名称→代码解析支持本地映射、拼音匹配及 AkShare 在线 fallback。依赖 `pypinyin`（拼音匹配）和 `openpyxl`（Excel 解析），已包含在 `requirements.txt` 中。

- **AkShare 名称解析缓存**：名称→代码解析使用 AkShare 在线 fallback 时，结果缓存 1 小时（TTL），避免频繁请求；首次调用或缓存过期后会自动刷新。
- **CSV/Excel 列名**：支持 `code`、`股票代码`、`代码`、`name`、`股票名称`、`名称` 等（不区分大小写）；无表头时默认第 1 列为代码、第 2 列为名称。
- **常见解析失败**：文件过大（>2MB）、编码非 UTF-8/GBK、Excel 工作表为空或损坏、CSV 分隔符/列数不一致时，API 会返回具体错误提示。

- **模型优先级**：`VISION_MODEL` > `LITELLM_MODEL` > 根据已有 API Key 推断（`OPENAI_VISION_MODEL` 已废弃，请改用 `VISION_MODEL`）
- **Provider 回退**：主模型失败时，按 `VISION_PROVIDER_PRIORITY`（默认 `gemini,anthropic,openai`）自动切换到下一个可用 provider
- **主模型不支持 Vision 时**：若主模型为 DeepSeek 等非 Vision 模型，可显式配置 `VISION_MODEL=openai/gpt-4o` 或 `gemini/gemini-2.0-flash` 供图片提取使用
- **配置校验**：若配置了 `VISION_MODEL` 但未配置对应 provider 的 API Key，启动时会输出 warning，图片提取功能将不可用

### 调试模式

```bash
python main.py --debug
```

日志文件位置：
- 常规日志：`logs/stock_analysis_YYYYMMDD.log`
- 调试日志：`logs/stock_analysis_debug_YYYYMMDD.log`

---

## 回测功能

回测模块自动对历史 AI 分析记录进行事后验证，评估分析建议的准确性。

### 工作原理

1. 选取已过冷却期（默认 14 天）的 `AnalysisHistory` 记录
2. 获取分析日之后的日线数据（前向 K 线）
3. 根据操作建议推断预期方向，与实际走势对比
4. 按 `BACKTEST_ENTRY_MODE` 确定入场价（默认次日开盘），评估止盈/止损命中并模拟执行收益
5. 汇总为整体和单股两个维度的表现指标

> 只有**真实、结构化**的分析会进入回测：LLM 未配置时的占位结果（`model_used` 为空）、失败记录，以及 JSON 解析失败后按关键词猜方向的文本降级结果（`parse_mode=text_fallback`）都会被跳过，避免准确率被"持有/震荡/50"稀释。
> 信号日取分析上下文里的数据日期；Agent 链路显式写入 `analysis_date`，不再依赖服务器本地时间的 `created_at`（跨时区会错一天）。

### 校准归因（双轨回测）

回测会同时评估两个结论：

| 字段 | 含义 |
|------|------|
| `direction_accuracy_pct` | 校准后（用户实际看到的）结论的方向准确率 |
| `raw_direction_accuracy_pct` | 校准前原始判断的方向准确率 |
| `calibration_lift_pct` | 校准建议与原始判断的准确率之差（百分点），只在"校准器会改变方向结论"的样本上计算 |
| `calibration_sample_count` | 参与 lift 计算的样本数（暂停校准期间仍记录"影子建议"，用于恢复判断） |

`lift > 0` 说明校准确实在提升准确率；`lift <= 0` 且配对样本数达到 `ANALYSIS_LEARNING_MIN_SAMPLES` 时，校准层会在下一次分析前自动暂停（不再改结论），等新样本证明有效后再恢复。这样"自动进化"是可被回测证伪的，而不是只靠感觉。

> **默认只记录、不生效**：`ANALYSIS_CALIBRATION_APPLY_ENABLED=false`（默认）时，训练、预测和双轨回测照常进行，校准候选写入 `calibration_info`（`pre_calibration` 校准前结论、`candidate` 候选、`final` 最终结论、`reason` 原因、`record_only=true`），但不改变买卖观望、分数、报告和盯盘计划，升级和降级都一样。
> 设为 `true` 后，还必须同时满足：① 回测汇总里配对样本达到 `ANALYSIS_LEARNING_MIN_SAMPLES` 且 `lift > 0`（汇总缺失或样本不足时视为未证明，继续只记录）；② 学习模型的验证集全局至少 12 条、分市场至少 6 条，准确率同时高于多数类基准和"不校准的原始信号"；③ 不覆盖买入禁令（如高开低走、盘前缩量跳空，记录在 `dashboard.entry_guard`）、已确认的止损/清仓、数据质量不合格和价位顺序不合法的入场计划，被拦下时 `blocked_by` 写明原因。
> 学习标签：动作标签只看本股在主窗口内**扣除往返成本后的绝对收益**（超过 ±`ANALYSIS_LEARNING_LABEL_BAND_PCT` 为 buy/sell，其余 hold），不再随同批样本数量减横截面中位数；相对基准的表现（`label_relative`，基准缺失为 `unknown`）和最大浮亏（`mae_pct`）单独记录，不直接当作交易动作。

### 新提示词、新决策层与离线对照

`ANALYSIS_PROMPT_VERSION`（默认 `v1`）、`DECISION_ENGINE`（默认 `legacy`）与 `ANALYSIS_CALIBRATION_APPLY_ENABLED`（默认 `false`）三个开关相互独立，默认都保持旧行为；新决策层的结果写入 `dashboard.decision_v2` 作影子对照。A/B/C/D 离线对照（`python -m src.services.decision_experiment_service`）与盘中提醒的分钟级回测（`python -m src.services.intraday_signal_backtest`）的口径、指标和开启条件见 [决策层与离线对照](decision-experiments.md)。

**美股盘中回踩复核**　先用 `python -m src.services.signal_ledger_report --since 2026-06-01` 查看[提醒与发送结果](signal-ledger.md#7-只读查询)，再用 `python -m src.services.intraday_signal_backtest --since 2026-06-01 --format json` 查看逐笔证据和 `summary._pullback_shadow`。两个命令只读，日期可替换。回踩影子只记录，不改变实盘条件或发送行为，无需修改配置。详见[阶段、分母和逐源核验](decision-experiments.md#61-查询回踩影子对照)。

### 成本、路径与基准

每条回测记录同时保留：

| 字段 | 含义 |
|------|------|
| `simulated_return_pct_gross` | 扣成本前的模拟收益 |
| `simulated_return_pct` | 扣佣金/滑点后的净收益（胜率/均值都用它） |
| `mfe_pct` / `mae_pct` | 窗口内最大浮盈 / 最大浮亏 |
| `days_to_mfe` / `days_to_mae` | 第几天出现最大浮盈 / 浮亏 |
| `benchmark_return_pct` | 同窗口基准收益 |
| `excess_return_pct` | 个股收益 − 基准收益 |

汇总额外输出 `avg_simulated_return_pct_gross`、`avg_mfe_pct`、`avg_mae_pct`、`avg_benchmark_return_pct`、`avg_excess_return_pct`、`excess_win_rate_pct`。

> 成本按"买卖各扣一次"计算：`round_trip = 2 × (commission_bps + slippage_bps) / 100`（百分点）。默认 5bp 滑点，100 元标的往返约 0.1%。港股用户应把印花税/征费并入 `BACKTEST_COMMISSION_BPS`。

### 多周期评估

`BACKTEST_EXTRA_WINDOWS`（默认 `1,5,20`）会让同一批信号同时按 1/5/10/20 个交易日评估，每个窗口独立写入 `backtest_results`（唯一键已包含 `eval_window_days`），分别汇总。短窗口回答"方向对不对"，长窗口回答"逻辑能不能拿住"。

### 组合层回测

`POST /api/v1/backtest/portfolio` 会按信号日做横截面排序，只买分数最高的 N 只，限制最大持仓与持有天数，逐日盯市并输出：

- 总收益 / 年化 / 最大回撤 / Sharpe / Sortino
- 交易数、胜率、平均单笔收益、平均仓位暴露
- 基准收益与超额收益
- 每日权益曲线与逐笔成交

> 组合回测的标的池仍是"系统分析过的股票"，不是全市场；横截面排序也只在当天已分析的信号里进行。

### 分析日期 vs 行情数据日期

| 字段 | 含义 |
|------|------|
| `analysis_date` | 本次判断发生的日期（按标的市场当地日期） |
| `data_date` | 技术指标使用的最后一根日线日期 |

两者不一致时报告会同时展示。若 `data_date` 落后 `analysis_date` 超过 `ANALYSIS_MAX_STALENESS_DAYS`（默认 7 天），系统会先强制刷新一次数据源；仍然过期则**停止本次分析**并返回错误，不会用旧 K 线生成买入/卖出建议。

### 数据质量护栏

回测窗口内若出现单日收盘价 ±45% 以上的跳变（拆股/并股的典型特征），该条记录会写成 `eval_status=data_quality` 并跳过收益计算，不计入方向准确率、胜率、校准归因与学习集；候选查询会把 `data_quality` 视为终态，不会每次重试。Web 回测页会显示 `Data Quality` 计数。

### 点时（PIT）纪律

- 行情与上下文：`analysis_history.context_snapshot` 保存分析当时的完整输入，回测只读取 `analysis_date <= 信号日` 的日线；
- 基本面：`fundamental_snapshot.created_at` + `query_id` 就是 as-of 时间，避免用后来重述的数据回填；
- 新闻：保留 `published_date` 与抓取时间，提示词要求以条目日期为准；
- 不要用新模型"重放"历史日期来做回测：模型的预训练知识可能包含分析日之后的事件，会造成前视。

> 入场次日开盘若已跳空穿越止盈/止损，按开盘价成交（`gap_stop` / `gap_take_profit`），不会丢弃目标价继续持有到窗口结束。
> `analysis_close` 模式用「信号日最终收盘价」入场：盘中生成的信号，收盘晚于决策时点，成交本身可实现；但止损/止盈是模型按分析时点价格给出的，若当日尾盘已越过目标，目标会被判定为失效并丢弃。默认 `next_open` 不受此影响。
> 持有期每天先看开盘：开盘已跳空越过止损/止盈时按该开盘价离场（`gap_stop` / `gap_take_profit`），再看当天高低点；不会按更有利的止损价成交。
> 默认 `next_open` 入场时若首根 K 线缺开盘价，记录写成 `eval_status=missing_open` 等待补数，下一次增量回测自动重试，不会改用收盘价入场（运行结果单独给出 `missing_open` 计数）。
> 同一天既触及止损又触及止盈、日线无法判断先后时，`outcome=ambiguous`：收益按先止损的保守口径计入平均收益，但不计入胜负（`ambiguous_rate` 单独展示）。
> 基准收益与个股共用入场与退出时点：`next_open` 时基准也从同一根 K 线的开盘算到窗口末收盘；基准缺少对应日期时超额记为空，不取相邻日期。
> 同一股票、同一信号日、同一时段只保留最新一条分析的回测结果；新分析结算后会删除旧分析在同一窗口的结果，重复运行增量回测不会改变样本数。
> 未完成记录（`insufficient_data` / `missing_open` / `error`）会在后续运行中自动重试，不需要先执行 `force`。
> 引擎写入版本号会追加逻辑修订后缀（当前为 `v1@no-x4`），旧口径结果与新口径结果不会混在同一份汇总里；升级后汇总与学习样本从 0 重新累计，旧结果保留在库中。

> 评估时基准缺对应日期会先补数一次；之后每次回测运行还会补算"已完成但基准为空"的记录。结果记录 `window_end_date`（窗口最后一根 K 线日期），学习模型按它隔离训练与验证集；模型文件记录训练口径（引擎修订与标签期限），口径变化时旧模型归档停用。

### 胜率口径（Web / Telegram / 周报一致）

三处都只看**同一个期限**（默认 `BACKTEST_EVAL_WINDOW_DAYS`，未指定期限的查询也用它；该期限暂无样本时如实显示，不换用其他窗口），并分开给出分母，同时注明基准覆盖率与信号日区间：

| 指标 | 定义 |
|------|------|
| 做多正收益 | long 模拟成交中净收益 > 0 的笔数 / long 笔数 |
| 区间胜率（`win_rate_pct`） | win /（win + loss），收益落在 ±中性带内记 `neutral`、日内歧义记 `ambiguous`，都不计胜负 |
| 方向命中 | `direction_correct=True` / 可判定笔数；落在中性带内的信号不算命中也不算失误 |

例如三笔买入净收益 +1%、+1%、−3%（中性带 2%）：做多正收益 2/3，区间胜率 0/1（另 2 笔中性）。

### 操作建议映射

| 操作建议 | 仓位推断 | 预期方向 | 方向判定（`direction_correct`） |
|---------|---------|---------|---------|
| 买入/加仓/增持/建仓/strong buy | long | up | 窗口末涨幅 ≥ 中性带 |
| 持有/hold | long | not_down | 窗口末未显著下跌 |
| **观望/等待/wait** | cash | **not_up** | 窗口末未显著上涨（空仓避开下跌即算对） |
| **减仓/止盈/止损/reduce** | cash | **not_up** | 同上（仓位管理，不要求"必须下跌"） |
| 卖出/清仓/strong sell | cash | down | 窗口末跌幅 ≥ 中性带 |

> 观望/减仓这一档的语义是**仓位管理**：只要后续没有显著上涨，就说明"降低暴露"是对的；此前用 `flat`（要求横盘 ±2%）判分，会让保守决策在下跌市里被误判为失败。

> `outcome` 与 `win_rate_pct` 只描述 **long 仓位的模拟成交结果**（含止盈止损、缺口成交）；现金信号没有成交，不参与执行胜率。
> 现金信号的建议质量由 `direction_accuracy_pct` 与 `advice_breakdown` 体现。

### 配置

在 `.env` 中设置以下变量（均有默认值，可选）：

| 变量 | 默认值 | 说明 |
|------|-------|------|
| `BACKTEST_ENABLED` | `true` | 是否在每日分析后自动运行回测 |
| `BACKTEST_EVAL_WINDOW_DAYS` | `10` | 评估窗口（交易日数） |
| `BACKTEST_EXTRA_WINDOWS` | `1,5,20` | 额外评估的窗口（逗号分隔）；留空表示只评估主窗口 |
| `BACKTEST_MIN_AGE_DAYS` | `auto` | 分析记录满 N 天才回测。`auto`/留空=按窗口分别计算（N 交易日窗口需 `N + 2×(N//5)` 个自然日：1→1、5→7、10→14、20→28，数据不足会自动次日重试）；填整数则所有窗口统一（0=不限） |
| `BACKTEST_ENGINE_VERSION` | `v1` | 引擎版本号，升级逻辑时用于区分结果 |
| `BACKTEST_ENTRY_MODE` | `next_open` | 入场价口径：`next_open` / `analysis_close` / `next_close` |
| `BACKTEST_NEUTRAL_BAND_PCT` | `2.0` | 中性区间阈值（%），±2% 内视为震荡 |
| `BACKTEST_COMMISSION_BPS` | `0` | 佣金（bps），买卖各扣一次 |
| `BACKTEST_SLIPPAGE_BPS` | `5` | 单边滑点（bps），买卖各扣一次；港股建议把税费并入佣金 |
| `BACKTEST_BENCHMARK_ENABLED` | `true` | 是否抓取并对比基准指数 |
| `BACKTEST_BENCHMARK_US` | `SPY` | 美股基准 |
| `BACKTEST_BENCHMARK_HK` | `2800.HK` | 港股基准（盈富基金） |
| `BACKTEST_BENCHMARK_CN` | `510300.SS` | A 股基准（沪深 300 ETF） |

### 自动运行

回测在每日分析流程完成后自动触发（非阻塞，失败不影响通知推送）。也可通过 API 手动触发。

### 评估指标

| 指标 | 说明 |
|------|------|
| `direction_accuracy_pct` | 方向预测准确率：全部已完成记录，按窗口末涨跌判定 |
| `win_rate_pct` | 执行胜率：仅统计 long 仓位模拟成交，不含现金信号与中性 |
| `avg_stock_return_pct` | 平均股票收益率：全部已完成记录 |
| `avg_simulated_return_pct` | 平均模拟执行收益率：仅统计 long 仓位，含止盈止损与缺口成交 |
| `stop_loss_trigger_rate` | 止损触发率（仅统计配置了止损的记录） |
| `take_profit_trigger_rate` | 止盈触发率（仅统计配置了止盈的记录） |
| `diagnostics.metric_scope` | 声明各指标的统计口径（`long_simulated` / `long_only` / `all_completed`） |

---

## FastAPI API 服务

FastAPI 提供 RESTful API 服务，支持配置管理和触发分析。

### 启动方式

| 命令 | 说明 |
|------|------|
| `python main.py --serve` | 启动 API 服务 + 执行一次完整分析 |
| `python main.py --serve-only` | 仅启动 API 服务，手动触发分析 |

### GitHub Actions 与 Web UI 的关系

GitHub Actions 只负责**定时跑分析任务**（抓数据、调 LLM、写库、发通知），它不是常驻服务器，任务结束后没有可访问的 URL。

Web UI 由 `main.py --serve-only` 启动的 FastAPI 进程提供：后端读取 `static/` 下的前端产物，并在启动时按 `WEBUI_AUTO_BUILD`（默认 `true`）自动执行 `npm ci && npm run build`。

```bash
# 本地/服务器：首次启动会自动构建前端（需要 Node/npm）
python main.py --serve-only                 # http://127.0.0.1:8000
python main.py --serve-only --host 0.0.0.0  # 局域网/手机访问

# 或用 Docker（镜像内已完成前端构建）
docker compose -f docker/docker-compose.yml up -d server
```

- UI 与 Actions 共用同一个 `DATABASE_URL`（例如 Supabase），所以在网页里能看到 Actions 刚生成的分析与回测；
- 对公网开放前务必设置 `ADMIN_AUTH_ENABLED=true`，并在首次访问时设置密码（或 `python -m src.auth reset_password`）；
- 关闭自动构建：`WEBUI_AUTO_BUILD=false`，然后手动 `cd apps/dsa-web && npm ci && npm run build`；
- 桌面端（`apps/dsa-desktop`）自带本地服务与 UI，适合单机使用。

### 功能特性

- 📝 **配置管理** - 查看/修改自选股列表
- 🚀 **快速分析** - 通过 API 接口触发分析
- 📊 **实时进度** - 分析任务状态实时更新，支持多任务并行
- 📈 **回测验证** - 评估历史分析准确率，查询方向胜率与模拟收益
- 🔗 **API 文档** - 访问 `/docs` 查看 Swagger UI

### API 接口

| 接口 | 方法 | 说明 |
|------|------|------|
| `/api/v1/analysis/analyze` | POST | 触发股票分析 |
| `/api/v1/analysis/tasks` | GET | 查询任务列表 |
| `/api/v1/analysis/status/{task_id}` | GET | 查询任务状态 |
| `/api/v1/history` | GET | 查询分析历史 |
| `/api/v1/backtest/run` | POST | 触发回测 |
| `/api/v1/backtest/results` | GET | 查询回测结果（分页） |
| `/api/v1/backtest/performance` | GET | 获取整体回测表现 |
| `/api/v1/backtest/performance/{code}` | GET | 获取单股回测表现 |
| `/api/v1/stocks/extract-from-image` | POST | 从图片提取股票代码（multipart，超时 60s） |
| `/api/v1/stocks/parse-import` | POST | 解析 CSV/Excel/剪贴板（multipart file 或 JSON `{"text":"..."}`，文件≤2MB，文本≤100KB） |
| `/api/health` | GET | 健康检查 |
| `/docs` | GET | API Swagger 文档 |

> 说明：`POST /api/v1/analysis/analyze` 在 `async_mode=false` 时仅支持单只股票；批量 `stock_codes` 需使用 `async_mode=true`。异步 `202` 响应对单股返回 `task_id`，对批量返回 `accepted` / `duplicates` 汇总结构。

**调用示例**：
```bash
# 健康检查
curl http://127.0.0.1:8000/api/health

# 触发分析（A股）
curl -X POST http://127.0.0.1:8000/api/v1/analysis/analyze \
  -H 'Content-Type: application/json' \
  -d '{"stock_code": "600519"}'

# 查询任务状态
curl http://127.0.0.1:8000/api/v1/analysis/status/<task_id>

# 触发回测（全部股票）
curl -X POST http://127.0.0.1:8000/api/v1/backtest/run \
  -H 'Content-Type: application/json' \
  -d '{"force": false}'

# 触发回测（指定股票）
curl -X POST http://127.0.0.1:8000/api/v1/backtest/run \
  -H 'Content-Type: application/json' \
  -d '{"code": "600519", "force": false}'

# 查询整体回测表现
curl http://127.0.0.1:8000/api/v1/backtest/performance

# 查询单股回测表现
curl http://127.0.0.1:8000/api/v1/backtest/performance/600519

# 分页查询回测结果
curl "http://127.0.0.1:8000/api/v1/backtest/results?page=1&limit=20"
```

### 自定义配置

修改默认端口或允许局域网访问：

```bash
python main.py --serve-only --host 0.0.0.0 --port 8888
```

### 支持的股票代码格式

| 类型 | 格式 | 示例 |
|------|------|------|
| A股 | 6位数字 | `600519`、`000001`、`300750` |
| 北交所 | 8/4/92 开头 6 位 | `920748`、`838163`、`430047` |
| 港股 | hk + 5位数字 | `hk00700`、`hk09988` |
| 美股 | 1-5 字母（可选 .X 后缀） | `AAPL`、`TSLA`、`BRK.B` |
| 美股指数 | SPX/DJI/IXIC 等 | `SPX`、`DJI`、`NASDAQ`、`VIX` |

### 注意事项

- 浏览器访问：`http://127.0.0.1:8000`（或您配置的端口）
- 在云服务器上部署后，不知道浏览器该输入什么地址？请看 [云服务器 Web 界面访问指南](deploy-webui-cloud.md)
- 分析完成后自动推送通知到配置的渠道
- 此功能在 GitHub Actions 环境中会自动禁用
- 另见 [openclaw Skill 集成指南](openclaw-skill-integration.md)

---

## 常见问题

### Q: 推送消息被截断？
A: 企业微信/飞书有消息长度限制，系统已自动分段发送。如需完整内容，可配置飞书云文档功能。

### Q: 数据获取失败？
A: AkShare 使用爬虫机制，可能被临时限流。系统已配置重试机制，一般等待几分钟后重试即可。

### Q: 如何添加自选股？
A: 修改 `STOCK_LIST` 环境变量，多个代码用逗号分隔。

### Q: GitHub Actions 没有执行？
A: 检查是否启用了 Actions，以及 cron 表达式是否正确（注意是 UTC 时间）。

---

更多问题请 [提交 Issue](https://github.com/ZhuLinsen/daily_stock_analysis/issues)

## Portfolio P0 PR1 (Core Ledger and Snapshot)

### Scope
- Core portfolio domain models:
  - account, trade, cash ledger, corporate action, position cache, lot cache, daily snapshot, fx cache
- Core service capability:
  - account CRUD
  - event writes
  - read-time replay snapshot for one account or all active accounts

### Accounting semantics
- Cost method:
  - `fifo` (default)
  - `avg`
- Same-day event ordering:
  - `cash -> corporate action -> trade`
- Corporate action effective-date rule:
  - `effective_date` is treated as effective before market trading on that day.

### Error and stability semantics
- `trade_uid` unique conflict returns `409` (API conflict semantics).
- Snapshot write path is atomic for positions/lots/daily snapshot.
- FX conversion keeps fail-open behavior (fallback 1:1 with stale marker) to avoid pipeline interruption.

### Test coverage in PR1
- FIFO/AVG partial sell replay
- Dividend and split replay
- Same-day ordering (dividend/trade, split/trade)
- API account/event/snapshot contract
- API duplicate trade_uid conflict

## Portfolio P0 PR2 (Import and Risk)

### CSV import
- Supported broker ids: `huatai`, `citic`, `cmb`.
- Unified workflow: parse CSV into normalized records, then commit into portfolio trades.
- Dedup policy:
  - First key: `trade_uid` (account-scoped)
  - Fallback key: deterministic hash of date/symbol/side/qty/price/fee/tax/currency

### Risk report
- Concentration monitoring: top position weight alert by config threshold.
- Drawdown monitoring: max/current drawdown computed from daily snapshots.
- Stop-loss proximity warning: mark near-alert and triggered items with threshold echo.

### FX fail-open
- FX refresh first tries online source (YFinance).
- On online failure, fallback to latest cached rate and mark `is_stale=true`.
- Main snapshot/risk pipeline stays available even when online FX fetch is unavailable.

## Portfolio P0 PR3 (Web + Agent Consumption)

### Web consumption page
- Added Web page route: `/portfolio` (`apps/dsa-web/src/pages/PortfolioPage.tsx`).
- Data sources:
  - `GET /api/v1/portfolio/snapshot`
  - `GET /api/v1/portfolio/risk`
- Supports:
  - full portfolio / single account switch
  - cost method switch (`fifo` / `avg`)
  - concentration pie chart (Top Positions) with Recharts
  - snapshot KPI cards and risk summary cards

### Agent tool
- Added `get_portfolio_snapshot` data tool for account-aware LLM suggestions.
- Default behavior:
  - compact summary output (token-friendly)
  - includes optional compact risk block
- Optional parameters:
  - `account_id`
  - `cost_method` (`fifo` / `avg`)
  - `as_of` (`YYYY-MM-DD`)
  - `include_positions` (default `false`)
  - `include_risk` (default `true`)

### Stability and compatibility
- New capability is additive only; no removal of existing keys/routes.
- Fail-open semantics:
  - If risk block fails, snapshot is still returned.
  - If portfolio module is unavailable, tool returns structured `not_supported`.

## Portfolio P0 PR4 (Gap Closure)

### API query closure
- Added event query endpoints:
  - `GET /api/v1/portfolio/trades`
  - `GET /api/v1/portfolio/cash-ledger`
  - `GET /api/v1/portfolio/corporate-actions`
- Unified query parameters:
  - `account_id`, `date_from`, `date_to`, `page`, `page_size`
- Trade/cash/corporate-action specific filters:
  - trades: `symbol`, `side`
  - cash-ledger: `direction`
  - corporate-actions: `symbol`, `action_type`
- Unified response shape:
  - `items`, `total`, `page`, `page_size`

### CSV import framework
- Reworked parser logic into extensible parser registry.
- Built-in adapters remain: `huatai`, `citic`, `cmb` with alias mapping.
- Added parser discovery endpoint:
  - `GET /api/v1/portfolio/imports/csv/brokers`

### Web closure
- `/portfolio` page now includes:
  - inline account creation entry with empty-state guide and auto-switch to created account
  - manual event entry forms: trade / cash / corporate action
  - CSV parse + commit operations (supports `dry_run`)
  - event list panel with filters and pagination
  - broker selector fallback to built-in brokers (`huatai/citic/cmb`) when broker list API fails or returns empty
- 持仓明细口径：
  - `现价` 优先显示标的本币价格；有日线收盘价时使用收盘价，若当天缺日线价则尝试实时行情补价
  - 当既无日线价也无实时行情时，页面会明确显示“缺行情”，不再把成本价伪装成现价
  - `市值` 与 `未实现盈亏` 优先显示标的本币金额；若账户基准币不同，会额外附一行显示折算后的基准币金额
  - API 位置字段同步补充 `last_price_source`、`market_value_local`、`unrealized_pnl_local`，避免前端把本币价格与基准币金额混在同一口径下展示

### Risk sector concentration semantics
- Added `sector_concentration` in `GET /api/v1/portfolio/risk`.
- Mapping rules:
  - CN positions try board mapping from `get_belong_boards`.
  - Non-CN or mapping failure falls back to `UNCLASSIFIED`.
  - Uses single primary board per symbol to avoid duplicate weighting.
- Fail-open:
  - board lookup errors do not interrupt risk response.
  - response returns coverage/error details for explainability.
