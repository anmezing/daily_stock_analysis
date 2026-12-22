# 🚀 部署指南

本文档介绍如何将 A股自选股智能分析系统部署到服务器。

## 📋 部署方案对比

| 方案 | 优点 | 缺点 | 推荐场景 |
|------|------|------|----------|
| **Docker Compose** ⭐ | 一键部署、环境隔离、易迁移、易升级 | 需要安装 Docker | **推荐**：大多数场景 |
| **直接部署** | 简单直接、无额外依赖 | 环境依赖、迁移麻烦 | 临时测试 |
| **Systemd 服务** | 系统级管理、开机自启 | 配置繁琐 | 长期稳定运行 |
| **Supervisor** | 进程管理、自动重启 | 需要额外安装 | 多进程管理 |

**结论：推荐使用 Docker Compose，迁移最快最方便！**

---

## 🐳 方案一：Docker Compose 部署（推荐）

### 1. 安装 Docker

```bash
# Ubuntu/Debian
curl -fsSL https://get.docker.com | sh
sudo usermod -aG docker $USER

# CentOS
sudo yum install -y docker docker-compose
sudo systemctl start docker
sudo systemctl enable docker
```

### 2. 准备配置文件

```bash
# 克隆代码（或上传代码到服务器）
git clone <your-repo-url> /opt/stock-analyzer
cd /opt/stock-analyzer

# 复制并编辑配置文件
cp .env.example .env
vim .env  # 填入真实的 API Key 等配置
```

### 3. 一键启动

```bash
# 构建并启动（同时包含定时分析和 Web 界面服务）
docker-compose -f ./docker/docker-compose.yml up -d

# 查看日志
docker-compose -f ./docker/docker-compose.yml logs -f

# 查看运行状态
docker-compose -f ./docker/docker-compose.yml ps
```

启动成功后，在浏览器输入 `http://服务器公网IP:8000` 即可打开 Web 管理界面。如果打不开，记得先在云服务器控制台的「安全组」里放行 8000 端口。

> 不知道怎么访问？→ [云服务器 Web 界面访问指南](deploy-webui-cloud.md)

### 4. 常用管理命令

```bash
# 停止服务
docker-compose -f ./docker/docker-compose.yml down

# 重启服务
docker-compose -f ./docker/docker-compose.yml restart

# 更新代码后重新部署
git pull
docker-compose -f ./docker/docker-compose.yml build --no-cache
docker-compose -f ./docker/docker-compose.yml up -d

# 进入容器调试
docker-compose -f ./docker/docker-compose.yml exec stock-analyzer bash

# 手动执行一次分析
docker-compose -f ./docker/docker-compose.yml exec stock-analyzer python main.py --no-notify
```

### 5. 数据持久化

数据自动保存在宿主机目录：
- `./data/` - 数据库文件
- `./logs/` - 日志文件
- `./reports/` - 分析报告

> **云端数据库**：若在 `.env` 中配置了 `DATABASE_URL`（如 PostgreSQL / MySQL），数据将读写到该外部数据库，而非本地 `./data/` 下的 SQLite 文件。适用于多端分离运行时的数据同步与持久化。

---

## 🖥️ 方案二：直接部署

### 1. 安装 Python 环境

```bash
# 安装 Python 3.10+
sudo apt update
sudo apt install -y python3.10 python3.10-venv python3-pip

# 创建虚拟环境
python3.10 -m venv /opt/stock-analyzer/venv
source /opt/stock-analyzer/venv/bin/activate
```

### 2. 安装依赖

```bash
cd /opt/stock-analyzer
pip install -r requirements.txt -i https://pypi.tuna.tsinghua.edu.cn/simple
```

### 3. 配置环境变量

```bash
cp .env.example .env
vim .env  # 填入配置
```

### 4. 运行

```bash
# 单次运行
python main.py

# 定时任务模式（前台运行）
python main.py --schedule

# 后台运行（使用 nohup）
nohup python main.py --schedule > /dev/null 2>&1 &

# 启动 Web 管理界面（云服务器需先在 .env 中设置 WEBUI_HOST=0.0.0.0）
python main.py --webui-only

# 启动 Web 界面（启动时执行一次分析；需每日定时请加 --schedule 或设 SCHEDULE_ENABLED=true）
python main.py --webui
```

> 不知道怎么访问？→ [云服务器 Web 界面访问指南](deploy-webui-cloud.md)

---

## 🔧 方案三：Systemd 服务

创建 systemd 服务文件实现开机自启和自动重启：

### 1. 创建服务文件

```bash
sudo vim /etc/systemd/system/stock-analyzer.service
```

内容：
```ini
[Unit]
Description=A股自选股智能分析系统
After=network.target

[Service]
Type=simple
User=root
WorkingDirectory=/opt/stock-analyzer
Environment="PATH=/opt/stock-analyzer/venv/bin"
ExecStart=/opt/stock-analyzer/venv/bin/python main.py --schedule
Restart=always
RestartSec=30

[Install]
WantedBy=multi-user.target
```

### 2. 启动服务

```bash
# 重载配置
sudo systemctl daemon-reload

# 启动服务
sudo systemctl start stock-analyzer

# 开机自启
sudo systemctl enable stock-analyzer

# 查看状态
sudo systemctl status stock-analyzer

# 查看日志
journalctl -u stock-analyzer -f
```

---

## ⚙️ 配置说明

### 必须配置项

| 配置项 | 说明 | 获取方式 |
|--------|------|----------|
| `GEMINI_API_KEY` | AI 分析必需 | [Google AI Studio](https://aistudio.google.com/) |
| `STOCK_LIST` | 自选股列表 | 逗号分隔的股票代码 |
| `WECHAT_WEBHOOK_URL` | 微信推送 | 企业微信群机器人 |

### 可选配置项

| 配置项 | 默认值 | 说明 |
|--------|--------|------|
| `SCHEDULE_ENABLED` | `false` | 是否启用定时任务 |
| `SCHEDULE_TIME` | `18:00` | 每日执行时间（`HH:MM`，支持逗号分隔多时间点如 `08:45,16:20`） |
| `MARKET_REVIEW_ENABLED` | `true` | 是否启用大盘复盘 |
| `TAVILY_API_KEYS` | - | 新闻搜索（可选） |
| `MINIMAX_API_KEYS` | - | MiniMax 搜索（可选） |

---

## 🌐 代理配置

如果服务器在国内，访问 Gemini API 需要代理：

### Docker 方式

编辑 `docker-compose.yml`：
```yaml
environment:
  - http_proxy=http://your-proxy:port
  - https_proxy=http://your-proxy:port
```

### 直接部署方式

编辑 `main.py` 顶部：
```python
os.environ["http_proxy"] = "http://your-proxy:port"
os.environ["https_proxy"] = "http://your-proxy:port"
```

---

## 🔎 选股定时任务与 Web 页面

选股与每日分析是两条独立链路：

- `analyzer`：16:30 ET（收盘后）分析自选股，使用完整日线
- `screener`：08:30 ET 选股，独立 state/日志/报告，不修改 `STOCK_LIST`
- 选股要求候选股近 6 个月（剔除最近 1 个月）跑赢所在板块 ETF，只有 15/30 天短线上涨、中期落后板块的不入选；历史不足半年的新股不受此限制

### 部署

`docker/docker-compose.server.yml` 已包含 `screener` 服务：

```bash
docker compose -f docker/docker-compose.server.yml up -d screener
docker compose -f docker/docker-compose.server.yml logs -f --tail=100 screener
```

时间由 `.env` 控制：

```dotenv
SCREENER_SCHEDULE_TIME=08:30
SCREENER_RUN_IMMEDIATELY=false
SCREENER_PROMOTE_DAYS=5
SCREENER_PUSH_DAYS=5
SCREENER_STRONG_DAYS=10
SCREENER_ANALYZE_PROMOTED=false
```

- `SCREENER_PROMOTE_DAYS=5`：连续在池 5 个交易日才晋级“买入候选”
- `SCREENER_ANALYZE_PROMOTED=true`：每次定时选股后，对当天**新晋级**（买入候选/触发买入）的标的自动跑 LLM 深度分析，每次最多 5 只、只分析个股不做大盘复盘；会额外消耗 LLM 额度，默认关闭
- 3 天只算“观察确认”，不推送
- 10 天标记“强确认”
- 板块需在最近 5 天里至少 3 天留在 Top 3，避免“个股还在池、板块已退潮”

容器时区是 `America/New_York`，所以 `08:30` 就是美东 08:30。错过时间时，6 小时补跑窗口会自动补一次。

### 结果位置

```bash
# 最新选股 Markdown
ls -t reports/screener_*.md | head -1
cat $(ls -t reports/screener_*.md | head -1)

# 选股台账（T+5/T+10/T+20 结果会自动补）
tail -n 5 data/screener_picks.jsonl

# 自动学习状态
cat data/screener_learning.json

# 选股日志（独立前缀）
tail -f logs/screener_*.log
```

### Web 页面

登录 Web 后左侧导航新增「选股」：

```
https://<你的域名>/screener
```

对应 API：

```
GET /api/v1/screener/latest
GET /api/v1/screener/history
GET /api/v1/screener/report/YYYY-MM-DD
GET /api/v1/screener/learning
```

页面只读，展示：今日主线、Top N 表格、过滤统计、自动学习状态、股池和交易计划。不会触发分析，也不会修改自选股。

选股推送只发送“连续在池且晋级”的标的（默认连续 ≥3 天），每日新入选不推送；止损/增发/8-K/财报等风险仍单独告警。

### 手动触发

```bash
docker compose -f docker/docker-compose.server.yml run --rm -T \
  analyzer python main.py --screen --no-notify
```

---

## 📊 监控与维护

### 日志查看

```bash
# Docker 方式
docker-compose -f ./docker/docker-compose.yml logs -f --tail=100

# 直接部署
tail -f /opt/stock-analyzer/logs/stock_analysis_*.log
```

### 健康检查

```bash
# 检查进程
ps aux | grep main.py

# 检查最近的报告（美股双时段运行会按 _pre / _post 独立归档，互不覆盖）
ls -la /opt/stock-analyzer/reports/
```

### 定期维护

```bash
# 清理旧日志（保留7天）
find /opt/stock-analyzer/logs -mtime +7 -delete

# 清理旧报告（保留30天）
find /opt/stock-analyzer/reports -mtime +30 -delete
```

---

## ❓ 常见问题

### 1. Docker 构建失败

```bash
# 清理缓存重新构建
docker-compose -f ./docker/docker-compose.yml build --no-cache
```

### 2. API 访问超时

检查代理配置，确保服务器能访问 Gemini API。

### 3. 数据库锁定

```bash
# 停止服务后删除 lock 文件
rm /opt/stock-analyzer/data/*.lock
```

### 4. 内存不足

调整 `docker-compose.yml` 中的内存限制：
```yaml
deploy:
  resources:
    limits:
      memory: 1G
```

### 5. WebUI 打开后 UI 元素异常变大 / 布局错乱

**症状**：能访问 8000 端口，但页面上的文字、按钮、卡片异常放大，没有正常布局。

**根因**：`static/index.html` 存在，但 CSS/JS 资源文件缺失（`static/assets/` 为空或不存在），浏览器无法加载样式与脚本，导致裸 HTML 渲染。

**解决方法**：

- **Docker 部署**：执行以下命令重新构建镜像（确保前端已正确打包进镜像）：
  ```bash
  docker-compose -f ./docker/docker-compose.yml down
  docker-compose -f ./docker/docker-compose.yml build --no-cache
  docker-compose -f ./docker/docker-compose.yml up -d
  ```
  构建完成后刷新浏览器缓存（`Ctrl+Shift+R`）再访问。

- **直接部署（pip + python）**：先构建前端，再启动服务：
  ```bash
  # 安装 Node.js 18+（推荐 20+，如尚未安装）
  # 构建前端
  cd apps/dsa-web
  npm ci
  npm run build
  cd ../..
  # 启动服务
  python main.py --webui-only
  ```

**验证**：用浏览器开发者工具（F12 → Network）检查是否有 `/assets/index-*.js` 和 `/assets/index-*.css` 的 404 错误；如有，说明资源缺失，按上述步骤重新构建即可。

---

## 🔄 快速迁移

从一台服务器迁移到另一台：

```bash
# 源服务器：打包
cd /opt/stock-analyzer
tar -czvf stock-analyzer-backup.tar.gz .env data/ logs/ reports/

# 目标服务器：部署
mkdir -p /opt/stock-analyzer
cd /opt/stock-analyzer
git clone <your-repo-url> .
tar -xzvf stock-analyzer-backup.tar.gz
docker-compose -f ./docker/docker-compose.yml up -d
```

---

## ☁️ 方案四：GitHub Actions 部署（免服务器）

**最简单的方案！** 无需服务器，利用 GitHub 免费计算资源。

### 优势
- ✅ **完全免费**（每月 2000 分钟）
- ✅ **无需服务器**
- ✅ **自动定时执行**
- ✅ **零维护成本**

### 限制
- ⚠️ 无状态（每次运行是新环境）
- ⚠️ 定时可能有几分钟延迟
- ⚠️ 无法提供 HTTP API

### 部署步骤

#### 1. 创建 GitHub 仓库

```bash
# 初始化 git（如果还没有）
cd /path/to/daily_stock_analysis
git init
git add .
git commit -m "Initial commit"

# 创建 GitHub 仓库并推送
# 在 GitHub 网页上创建新仓库后：
git remote add origin https://github.com/你的用户名/daily_stock_analysis.git
git branch -M main
git push -u origin main
```

#### 2. 配置 Secrets（重要！）

打开仓库页面 → **Settings** → **Secrets and variables** → **Actions** → **New repository secret**

添加以下 Secrets：

| Secret 名称 | 说明 | 必填 |
|------------|------|------|
| `GEMINI_API_KEY` | Gemini AI API Key | ✅ |
| `WECHAT_WEBHOOK_URL` | 企业微信机器人 Webhook | 可选* |
| `FEISHU_WEBHOOK_URL` | 飞书机器人 Webhook | 可选* |
| `TELEGRAM_BOT_TOKEN` | Telegram Bot Token | 可选* |
| `TELEGRAM_CHAT_ID` | Telegram Chat ID | 可选* |
| `TELEGRAM_MESSAGE_THREAD_ID` | Telegram Topic ID | 可选* |
| `EMAIL_SENDER` | 发件人邮箱 | 可选* |
| `EMAIL_PASSWORD` | 邮箱授权码 | 可选* |
| `SERVERCHAN3_SENDKEY` | Server酱³ Sendkey | 可选* |
| `CUSTOM_WEBHOOK_URLS` | 自定义 Webhook（多个逗号分隔） | 可选* |
| `STOCK_LIST` | 自选股列表，如 `600519,300750` | ✅ |
| `TAVILY_API_KEYS` | Tavily 搜索 API Key | 推荐 |
| `MINIMAX_API_KEYS` | MiniMax Coding Plan Web Search | 可选 |
| `SERPAPI_API_KEYS` | SerpAPI Key | 可选 |
| `SEARXNG_BASE_URLS` | SearXNG 自建实例（无配额兜底，需在 settings.yml 启用 format: json） | 可选 |
| `TUSHARE_TOKEN` | Tushare Token | 可选 |
| `DATABASE_URL` | 云端数据库连接 (Postgres/MySQL)，用于跨环境同步数据 | 可选 |
| `GEMINI_MODEL` | 模型名称（默认 gemini-2.0-flash） | 可选 |

> *注：通知渠道至少配置一个，支持多渠道同时推送

#### 3. 验证 Workflow 文件

确保 `.github/workflows/daily_analysis.yml` 文件存在且已提交：

```bash
git add .github/workflows/daily_analysis.yml
git commit -m "Add GitHub Actions workflow"
git push
```

#### 4. 手动测试运行

1. 打开仓库页面 → **Actions** 标签
2. 选择 **"每日股票分析"** workflow
3. 点击 **"Run workflow"** 按钮
4. 选择运行模式：
   - `full` - 完整分析（股票+大盘）
   - `market-only` - 仅大盘复盘
   - `stocks-only` - 仅股票分析
5. 点击绿色 **"Run workflow"** 按钮

#### 5. 查看执行日志

- Actions 页面可以看到运行历史
- 点击具体的运行记录查看详细日志
- 分析报告会作为 Artifact 保存 30 天

### 定时说明

默认配置已改为：**按美东开盘后 30 分钟（10:00 ET）自动执行**，对应北京时间通常为**夏令时 22:00、冬令时 23:00**。GitHub Actions 可能排队延迟启动，工作流会按计划 cron 与美东夏令/冬令状态判定，避免原本的开盘后任务因实际启动较晚而误跳过。

修改时间：编辑 `.github/workflows/daily_analysis.yml` 中的 cron 表达式：

```yaml
schedule:
  - cron: '0 14 * * 1-5'  # 夏令时候选：北京时间 22:00（美东 10:00）
  - cron: '0 15 * * 1-5'  # 冬令时候选：北京时间 23:00（美东 10:00）
```

常用 cron 示例：
| 表达式 | 说明 |
|--------|------|
| `'0 14 * * 1-5'` + `'0 15 * * 1-5'` | 美东开盘后 30 分钟（10:00 ET；夏令时对应北京时间 22:00，冬令时对应 23:00；工作流按计划 cron 与美东夏令/冬令状态判断） |
| `'0 10 * * 1-5'` | 周一到周五 18:00（北京时间） |
| `'30 7 * * 1-5'` | 周一到周五 15:30（北京时间） |
| `'0 10 * * *'` | 每天 18:00（北京时间） |
| `'0 2 * * 1-5'` | 周一到周五 10:00（北京时间） |

### 修改自选股

方法一：修改仓库 Secret `STOCK_LIST`

方法二：直接修改代码后推送：
```bash
# 修改 .env.example 或在代码中设置默认值
git commit -am "Update stock list"
git push
```

### 常见问题

**Q: 为什么定时任务没有执行？**
A: GitHub Actions 定时任务可能有 5-15 分钟延迟，且仅在仓库有活动时才触发。长时间无 commit 可能导致 workflow 被禁用。

**Q: 如何查看历史报告？**
A: Actions → 选择运行记录 → Artifacts → 下载 `analysis-reports-xxx`

**Q: 免费额度够用吗？**
A: 每次运行约 2-5 分钟，一个月 22 个工作日 = 44-110 分钟，远低于 2000 分钟限制。

---

## 🌐 云服务器上部署了，但不知道怎么用浏览器访问？

详见 → [云服务器 Web 界面访问指南](deploy-webui-cloud.md)

涵盖：直接部署和 Docker 两种方式的启动与访问、安全组/防火墙配置、常见问题排查、Nginx 反向代理（可选）。

---

## 公网服务器 + 域名 + PostgreSQL

适合已经有公网 IP、域名的服务器。数据库与应用分成两个 compose 栈，互不影响升级与重建。

### 1. 架构约定

```
Internet → Caddy :443（自动 HTTPS）→ 127.0.0.1:8000（server 容器）
                                      ↕ 外部网络 dsa-net（不发布任何数据库端口）
                             db 容器（postgres:16-alpine，volume dsa-pgdata）
analyzer 容器：按计划执行分析（与 server 共用同一个库）
```

- `server` 只绑定 `127.0.0.1:8000`，不直接暴露公网；
- `db` 在 `docker/docker-compose.db.yml` 里单独运行，不发布 5432，只有 `dsa-net` 网络内的容器能连；
- 应用栈 `docker/docker-compose.server.yml` 只包含 `server` + `analyzer`；
- **不要同时保留 GitHub Actions 的定时任务**，否则同一批股票会被分析两次。

### 2. 准备数据库

一次性创建共享网络，然后启动数据库栈：

```bash
docker network create dsa-net
docker compose -f docker/docker-compose.db.yml up -d
docker compose -f docker/docker-compose.db.yml logs -f db   # 等 "ready to accept connections"
```

首次启动按 `.env` 里的 `POSTGRES_DB` / `POSTGRES_USER` / `POSTGRES_PASSWORD` 初始化：

```dotenv
POSTGRES_DB=dsa
POSTGRES_USER=dsa
POSTGRES_PASSWORD=生成一个
DATABASE_URL=postgresql+psycopg2://dsa:生成一个@db:5432/dsa
```

密码生成与一致性：**`DATABASE_URL` 里的密码必须和 `POSTGRES_PASSWORD` 完全一致**，`python scripts/check_server_env.py` 会校验。建议只用十六进制字符，避免 `@ : / # ?` 在 URL 里需要转义：

```bash
openssl rand -hex 16
```

备份与恢复（数据在 docker volume `dsa-pgdata`）：

```bash
# 备份
docker compose -f docker/docker-compose.db.yml exec -T db \
  pg_dump -U dsa dsa | gzip > dsa-$(date +%F).sql.gz

# 恢复
gunzip -c dsa-2026-10-30.sql.gz | docker compose -f docker/docker-compose.db.yml exec -T db \
  psql -U dsa -d dsa
```

单独升级数据库镜像（不影响应用栈）：

```bash
docker compose -f docker/docker-compose.db.yml pull
docker compose -f docker/docker-compose.db.yml up -d
```

#### 改成使用宿主机 PostgreSQL（可选）

不需要 `docker-compose.db.yml`，把 `.env` 的 `DATABASE_URL` 主机名换成 `host.docker.internal`：

```bash
docker compose -f docker/docker-compose.server.yml up -d --build
```

宿主机需要：

```sql
CREATE USER dsa WITH PASSWORD '换成强密码';
CREATE DATABASE dsa OWNER dsa;
```

```bash
# 允许容器通过 Docker 网桥连接
CONF=$(sudo -u postgres psql -tAc "SHOW config_file")
HBA=$(sudo -u postgres psql -tAc "SHOW hba_file")
sudo sed -i "s/^#\?listen_addresses.*/listen_addresses = '*'/" "$CONF"
echo "host    dsa    dsa    172.16.0.0/12    scram-sha-256" | sudo tee -a "$HBA"
sudo systemctl restart postgresql
```

容器通过 `extra_hosts: host.docker.internal:host-gateway` 访问宿主机；不要把 5432 暴露到公网。

### 3. 配置 `.env`

服务器部署直接用精简模板，避免从 700 行的通用模板里挑：

```bash
cp docker/env.server.example .env
vim .env          # 至少改 DATABASE_URL / GEMINI_API_KEY / STOCK_LIST
chmod 600 .env
```

模板已经包含：数据库、LLM、US/HK 行情与新闻、回测、调度、Web、认证。几个容易踩的坑：

- **`SCHEDULE_ENABLED=false`**：分容器部署时必须保持 false。`server` 容器用 `--serve-only`，`analyzer` 容器用 `--schedule`；设成 true 会让 `server` 也进入定时模式，网页就打不开了。
- **`RUN_IMMEDIATELY=false`**：只让"起 Web 且常驻"的进程跳过启动即分析。`analyzer` 容器里裸跑 `main.py` 是纯一次性命令，仍会正常执行分析，不会被这个开关静默成空转。
- **`TZ`**：`.env` 里是服务器时区；`analyzer` 容器在 compose 中固定为 `America/New_York`，所以 `SCHEDULE_TIME=16:30` 就是美股 16:30 ET（收盘后 30 分钟）。不建议设在盘中：当日 K 线不完整，均线、量比和形态判断到收盘可能已经变了。
- **`API_PORT`**：Docker 映射到宿主机的端口；Caddy 反代 `127.0.0.1:8000`。`WEBUI_PORT` 是容器内端口，两者不要混。
- **`MARKET_REVIEW_REGION`**：只做美股/港股时设为 `us` / `hk` / `hk+us` / `all`，不要留默认的 `cn`；组合写法兼容 `us/hk`、`us,hk`。
- **`REALTIME_SOURCE_PRIORITY`** 只对 A 股生效；美股/港股走各自的优先链，不需要改。
- **搜索 Key**：失效的 Tavily/Bocha Key 会拖慢整轮分析，服务器上只保留有效的。
- **LLM 免费配额**：RPD（次/天/项目）差异极大——`gemini-3-flash` / `3.8-flash` 只有 **20 次/天**，`gemini-3.1/3.5-flash-lite` 有 **500 次/天**。Agent 模式每只股票 3~6 次调用，14 只 = 50~80 次，所以模板默认用 `gemini/gemini-3.5-flash-lite` 跑量；配额打满后进程会跳过该模型并继续用 fallback，全部打满才暂停 30 分钟（此时本轮股票记为失败，不再写占位分析）。
- **`LITELLM_FALLBACK_MODELS` 必须是仍然在售的模型**：`gemini-2.5-flash` 已被 Google 下线，配它等于没有 fallback，日志会直接出现 `This model ... is no longer available`。

#### 从 GitHub Actions 迁移配置

| Actions Secret / Variable | 服务器 `.env` | 说明 |
|---|---|---|
| `DATABASE_URL` | `DATABASE_URL` | 改成 `@db:5432`（compose 内置库），不再用 Supabase |
| `GEMINI_API_KEYS` | `GEMINI_API_KEYS` | 多个 Key 逗号分隔；单个也可用 `GEMINI_API_KEY` |
| `GEMINI_MODEL` / `GEMINI_MODEL_FALLBACK` | `LITELLM_MODEL` / `LITELLM_FALLBACK_MODELS` | 服务器统一用 `LITELLM_*`，避免两套模型配置 |
| `FINNHUB_API_KEY` / `TWELVEDATA_API_KEY` / `TAVILY_API_KEYS` / `BRAVE_API_KEYS` / `SERPAPI_API_KEYS` | 同名 | 直接复制 |
| `SOCIAL_SENTIMENT_API_KEY` | 同名 | 可选；不用社交情绪可省略 |
| `TICKFLOW_API_KEY` | 同名 | **只用于 A 股大盘复盘/指数**；纯美股/港股可留空 |
| `TELEGRAM_BOT_TOKEN` / `TELEGRAM_CHAT_ID` | 同名 | 通知渠道，至少配一个 |
| `STOCK_LIST` / `MAX_WORKERS` / `REPORT_TYPE` | 同名 | `MAX_WORKERS=1` |
| `MARKET_REVIEW_ENABLED` / `MARKET_REVIEW_REGION` | 同名 | 只做美股/港股设 `us` / `hk` / `hk+us` |
| `ANALYSIS_DELAY` | `ANALYSIS_DELAY` | Actions 里是 15 秒，服务器建议 0–2 |
| `TRADING_DAY_CHECK_ENABLED` | 同名 | 保持 `true` |
| `AGENT_MODE` / `AGENT_ARCH` / `AGENT_SKILLS` | 同名 | Actions 里是 `true/multi`；标准分析链建议先 `AGENT_MODE=false`，见下 |

> **关于 Agent 模式**：`AGENT_MODE=true` 会走多 Agent 编排，和标准分析链是两套提示词/工具路径。  
> 最近的日期分离、regime、基本面入词、数值校验主要修在标准链；建议服务器先用 `AGENT_MODE=false`，确认分析结果稳定后再决定是否开 Agent。

### 4. 启动前校验 `.env`

```bash
python scripts/check_server_env.py            # 默认读 ./.env，按容器访问宿主机检查
python scripts/check_server_env.py --host     # 直接在宿主机跑（非 Docker）时用
python scripts/check_server_env.py --strict   # 警告也算失败，适合放进部署流水线
```

脚本只读、不会改文件，也不会把密钥原文打印出来。它会检查：

- `DATABASE_URL`：占位符、`postgres://` 旧前缀、仍指向 Supabase、容器里误用 `127.0.0.1`；
- LLM：没有任何 Key、Key 还是 `CHANGE_ME`、`LITELLM_MODEL` 缺少 provider 前缀、`GEMINI_MODEL` 与 `LITELLM_MODEL` 同时设置打架；
- 调度：`SCHEDULE_ENABLED=true`（分容器部署会打不开网页）、`SCHEDULE_TIME` 格式、启动即跑一轮；
- 自选股：混入 A 股代码、数量过多；
- 运行参数：`ANALYSIS_DELAY` / `MAX_WORKERS` 过大、`GEMINI_REQUEST_DELAY` 过短、`BACKTEST_EXTRA_WINDOWS` 非法；
- 安全：`ADMIN_AUTH_ENABLED=false`、`.env` 权限过于宽松、重复键、行内注释；
- 完整性：模板里哪些键还没写、`.env` 里有没有拼错的未知键。

退出码 `0` 表示无错误，`1` 表示存在 error。

首次启动会自动 `create_all` 并执行兼容迁移（新增列），不需要手工建表。

### 4. 启动

```bash
git clone <your-repo-url> /opt/stock-analysis
cd /opt/stock-analysis
cp docker/env.server.example .env && vim .env

# 1) 先起数据库栈（只需一次 network 创建）
docker network create dsa-net
docker compose -f docker/docker-compose.db.yml up -d

# 2) 再起应用栈
docker compose -f docker/docker-compose.server.yml up -d --build
docker compose -f docker/docker-compose.server.yml ps
docker compose -f docker/docker-compose.server.yml logs -f server
```

`docker/docker-compose.server.yml` 只启动 `server` 和 `analyzer`；`db` 由 `docker/docker-compose.db.yml` 单独管理。

#### 手动跑一轮 / 一次性任务

```bash
# 跑 STOCK_LIST 里的全部自选股，不推送通知
docker compose -f docker/docker-compose.server.yml run --rm -T \
  analyzer python main.py --no-notify

# 只跑指定股票
docker compose -f docker/docker-compose.server.yml run --rm -T \
  analyzer python main.py --stocks AAPL,0700.HK --no-notify
```

- `analyzer` 的 compose 环境里显式设了 `WEBUI_ENABLED=false`，裸跑 `main.py` 只做分析，不会额外起一份 Web/API；`server` 容器仍然用 `--serve-only` 提供网页。
- `-T` 关掉伪终端，避免 `docker compose run` 在非交互环境里缓冲输出；想实时看进度另开一个终端 `tail -f logs/stock_analysis_$(date +%Y%m%d).log`。
- 不要给这类一次性命令加 `| tail -40`，管道会等到进程结束才显示，看起来像卡住。
- 容器以 root 写 `reports/`，宿主机普通用户删不掉，清理测试产物时用 `sudo rm -f reports/*.md`。

#### 确认定时任务会自动执行

`analyzer` 容器的 CMD 是 `python main.py --schedule`，`restart: unless-stopped`，只要容器在跑就会按 `SCHEDULE_TIME`（`TZ=America/New_York`）触发。

启动后应当看到盘前定时与盘中盯盘哨兵挂载日志：

```
INFO | src/scheduler.py | 已设置每日定时任务，执行时间: 08:45
INFO | src/scheduler.py | [Scheduler] 已注册后台任务: us_intraday_sentinel (间隔 300s)
INFO | src/scheduler.py | 调度器开始运行... 下次执行时间: 2026-10-30 08:45:00
```

四层运行闭环：

1. **盘前深度作战分析（默认 `08:45 ET`）**：躲过 `08:30 ET` 美国重磅宏观数据（CPI/非农等）发布盲区，拉取盘前真实价格、跳空幅度、盘前 VWAP、盘前同刻量比（RVOL）、期权 Put/Call 阻力支撑墙、宏观（10Y美债/VIX/恐慌贪婪指数/FOMC与FRED宏观排雷日历/SMH半导体ETF）、Finnhub 免费机构三件套（财报预期差 Beat/Miss、华尔街评级变化、高管 MSPR 增减持）、Adanos 散户过热反指及近 24 小时新催化，结合真实持仓与同板块集中度风控生成开盘 If-Then 剧本。
2. **盘中智能哨兵与盘后财报快讯（`09:30–16:00 ET` + `16:05–17:30 ET`）**：盘中每 5 分钟执行 0-Token 量价真伪扫描（开盘 10 分钟乱战过滤、同刻量比、日内 VWAP、止损定仓建议股数、同板块超配折半控险），持仓支持跨日记忆的**三阶动态移动止盈**（`+4.5%` 移保本、`+8%` 锁 `+4%`、`+14%` 开启最高点回撤主升浪跟踪）；`16:05–17:30 ET` 自动监控财报日盘后跳空快讯；每周六上午自动推送实盘持仓与 AI 回测胜率复盘周报。
3. **Telegram 手机端双向记账与风控联动**：复用 `.env` 中的 `TELEGRAM_BOT_TOKEN` 与 `TELEGRAM_CHAT_ID`（由 `analyzer` 容器唯一轮询），可直接在推送消息下方点击快捷按钮，或发送 `买 NVDA 140.6 50`、`卖 NVDA 146.5 20`、`清 NVDA`、`持仓`、`盯盘`、`风控 200`、`资金 20000`、`周报`、`加自选 AMD`、`分析 NVDA`，实时同步数据库与盯盘防线。
4. **重启补跑与失败告警**：容器在计划时间后 6 小时内重启且当天未执行时自动补跑（状态记录在 `data/.schedule_state.json`）；整轮任务抛异常时会推送 `⚠️ 定时分析执行失败`。

每天怎么核对有没有跑：

```bash
# 看今天有没有产生分析记录（把日期换成美东当天）
docker compose -f docker/docker-compose.db.yml exec -T db psql -U dsa -d dsa -c "
select code, analysis_date, data_date, sentiment_score, operation_advice
from analysis_history
where analysis_date = current_date
order by id desc limit 20;"

# 看调度器心跳（每小时整点会打一条）
docker compose -f docker/docker-compose.server.yml logs --tail=200 analyzer | grep -E "调度器运行中|定时任务开始执行"
```

如果当天该跑没跑，先确认容器状态，再手动补一次：

```bash
docker compose -f docker/docker-compose.server.yml ps
docker compose -f docker/docker-compose.server.yml run --rm -T \
  analyzer python main.py --no-notify
```

### 5. 域名 + HTTPS（Caddy）

```bash
sudo apt install -y caddy
sudo cp docker/Caddyfile.example /etc/caddy/Caddyfile
sudo vim /etc/caddy/Caddyfile   # 把 stock.example.com 换成你的域名
sudo systemctl reload caddy
```

DNS 添加 A/AAAA 记录指向服务器；Caddy 自动申请 Let's Encrypt 证书。示例配置默认屏蔽了 `/docs`、`/redoc`、`/openapi.json`。

### 6. 防火墙

```bash
sudo ufw allow 22/tcp
sudo ufw allow 80/tcp
sudo ufw allow 443/tcp
sudo ufw deny 8000/tcp
sudo ufw deny 5432/tcp
sudo ufw enable
```

只开放 22/80/443。

### 7. 首次登录

打开 `https://你的域名`，首次会引导设置管理员密码。也可命令行重置：

```bash
docker compose -f docker/docker-compose.server.yml exec server python -m src.auth reset_password
```

### 8. 更新与备份

```bash
git pull
docker compose -f docker/docker-compose.server.yml up -d --build
```

备份 `.env`、`data/`、`logs/` 和数据库：

```bash
pg_dump -U dsa -d dsa -Fc > /backup/dsa-$(date +%F).dump
```

### 10. 甲骨文云 ARM（Ubuntu）补充

- **安全列表**：OCI 控制台 → VCN → Security List / NSG，添加入站 `22`（你的 IP）、`80`、`443`（0.0.0.0/0）；只开这三个端口。
- **保留公网 IP**：实例的临时公网 IP 在停止/启动后可能变化，绑定 Reserved Public IP 并指向域名。
- **Ubuntu 防火墙**：Oracle 的 Ubuntu 镜像默认用 iptables，末尾有一条 `REJECT`。不要只开 ufw：
  ```bash
  sudo iptables -L INPUT -n --line-numbers   # 确认 REJECT 在最后
  sudo iptables -I INPUT 1 -p tcp --dport 80 -j ACCEPT
  sudo iptables -I INPUT 1 -p tcp --dport 443 -j ACCEPT
  sudo apt install -y iptables-persistent
  sudo netfilter-persistent save
  ```
  如果系统已启用 ufw，则改用 `ufw allow 80,443/tcp`，不要两套规则混用。
- **ARM 构建**：`node:20-slim` / `python:3.11-slim-bookworm` 都有 arm64 镜像；Dockerfile 已把 `wkhtmltopdf` 改为可选，ARM 上缺失时图片推送自动回退文本，不影响构建。
- **PostgreSQL**：Ubuntu 24.04 是 16、22.04 是 14，配置路径 `/etc/postgresql/<版本>/main/`；`psycopg2-binary` 已有 arm64 wheel。
- **时区/调度**：`analyzer` 容器固定 `TZ=America/New_York`，在 `.env` 默认设 `SCHEDULE_TIME=08:45,16:20` 即可每天盘前（`08:45 ET`，`08:30 ET` 宏观数据公布后）与收盘后（`16:20 ET`，完整 SIP 日线结算后）各执行一轮完整分析，盘中由 `INTRADAY_SENTINEL_ENABLED=true` 每 5 分钟自动盯盘。

### 9. 后续从 Supabase 迁移

```bash
pg_dump "$SUPABASE_URL" -Fc -f dsa-supabase.dump
pg_restore -U dsa -d dsa --no-owner --no-privileges dsa-supabase.dump
```

当前 `analysis_history` / `backtest_results` / `backtest_summaries` 已清空，可只保留 `stock_daily`、`news_intel`、`llm_usage`、`portfolio_fx_rates` 等；迁移后启动应用会自动补列。

---

**祝部署顺利！🎉**

