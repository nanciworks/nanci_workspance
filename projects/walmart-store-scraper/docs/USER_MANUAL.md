# 沃尔玛店铺商品采集服务 — 使用手册

> 适用版本：API 版（重构后）。旧系统（1688 / 产品池 / ERP / MySQL 同步）已从工作区移除，仅保留在 git 历史中。
> 本文面向操作人员：如何启动、如何调用、如何看监控、如何维护代理池、出问题怎么排查。

---

## 目录

1. [系统概述](#1-系统概述)
2. [环境准备](#2-环境准备)
3. [代理池（最重要的前置条件）](#3-代理池最重要的前置条件)
4. [启动服务](#4-启动服务)
5. [调用方式](#5-调用方式)
6. [监控面板](#6-监控面板)
7. [命令行单店采集](#7-命令行单店采集)
8. [任务状态与错误对照](#8-任务状态与错误对照)
9. [代理健康与风控机制](#9-代理健康与风控机制)
10. [日常维护建议](#10-日常维护建议)
11. [故障排查 FAQ](#11-故障排查-faq)
12. [文件与数据说明](#12-文件与数据说明)

---

## 1. 系统概述

```
外部调用方 ──POST/GET──▶ FastAPI 服务(8018) ──▶ SQLite 任务队列
                                              │
                                    后台 worker 认领任务
                                              │
                                    SS 代理池 ─▶ 真实 Chrome(CDP)
                                              │
                                  沃尔玛店铺页翻页提取商品卡片
                                              │
                              结果 JSON 写回任务表（商品/图片链接）
                                              │
外部调用方 ◀──轮询/长等待──── GET /api/walmart/tasks/{id}
```

核心能力：传入沃尔玛店铺链接（或 seller_id），采集该店铺全部商品的主图链接、
标题、详情页链接、价格、标签，以 JSON 返回。

**关键设计**：
- 异步任务队列（提交不阻塞、失败可查），`wait_seconds` 可一次调用等结果
- 每店采集翻页间隔默认 90~120 秒（防风控），可用 `page_wait` 参数调整
- 代理池 + IP 冷却（普通失败 5 分钟 / 验证码 2 小时 / bot wall 4 小时）
- 拒绝直连：无可用代理时任务直接失败（沃尔玛直连必触发验证码）

---

## 2. 环境准备

### 2.1 创建统一虚拟环境（只做一次）

```powershell
cd C:\Users\Administrator\Desktop\walmart-product-pool
py -3.13 -m venv .venv
.venv\Scripts\pip install -r requirements.txt
```

> Python 3.11~3.13 均可（不要用 3.14+，`onnxruntime` 没有对应安装包）。
> `run.bat` 会自动优先使用 `.venv`，之后无需手动激活。

### 2.2 环境自检

```powershell
.venv\Scripts\python main.py check-env
```

检查项：Python 版本、依赖包、Playwright 浏览器、Chrome 路径、目录可写、
`config/proxies.txt` 存在、端口（9222 / 9224 / 8018）可用、关键模块可导入。

---

## 3. 代理池（最重要的前置条件）

> 本机直连沃尔玛会被跳转 `/blocked`（IP 已被风控标记）。**必须先配好 SS 代理池。**

### 3.1 生成代理池

```powershell
python main.py gen-proxies                 # 从 accounts 表按 16-IP 块结构生成
python main.py gen-proxies --site us       # 默认就是美国站
```

- 凭证来源：`config/alexa_db.json` 中 `MYSQL_CONFIG` 字段对应的 `accounts` 表（或 `ALEXA_DB_*` 环境变量）
  （`vpn_line` / `ss_port` / `ss_pwd` / `ss_method`，同段共用密码）
- 可用环境变量覆盖：`ALEXA_DB_HOST` / `ALEXA_DB_USER` / `ALEXA_DB_PASSWORD` / `ALEXA_DB_NAME`
- 输出：`config/proxies.txt`（主列表）+ `config/all_ips.txt`（全量池，采集优先加载）

**段内结构（实测结论，很关键）**：C 段不是整段 240 个全通，而是按 16-IP 块分配，
块内可用尾号约为 `[16k+2, 16k+14]`（k=0..15，即 .2-.14 / .18-.30 / … / .242-.254）。
默认按块生成，约 13 IP/块；DB 中历史种子 IP 一定保留。

### 3.2 校验代理池（三层校验，从粗到细）

```powershell
# ① 按块 TCP 探测（快，粗筛）：每段 16 块各探 1 个代表，剔除死块
python main.py proxy-check --scan-blocks

# ② 按块 SS 隧道 + 真实目标验证（准，精筛，最终判据）
python main.py proxy-check --scan-blocks --ss --check-url https://www.walmart.com/ --scan-concurrency 16 --timeout 10

# ③ 逐 IP 精筛清理（最细，剔除块内弱 IP）
python main.py proxy-check --scan-ips --ss --check-url https://www.walmart.com/ --tries 2 --scan-concurrency 12 --timeout 12
```

**什么算"可用节点"**：TCP 端口可达 **且** SS 隧道握手成功 **且** 真实请求能拿到
沃尔玛 HTTP 响应（200/307/403 都算"通"，403 只是风控页）。

**校验方式说明（重要）**：
- TCP 可达 ≠ 代理可用。实测大量节点 TCP 通但 SS 密码失效/服务异常，隧道失败。
  所以**最终以 SS 隧道 + 真实沃尔玛目标为准**。
- 可用性是**块级**的：同一 C 段内不同 16-IP 块可能属于不同批次（密码/状态不同），
  因此校验必须按块做，按段抽样会误判。
- 每块只探 1 个代表 IP（防止对同一目标批量扫描触发 GFW 阻断）。块内个别弱 IP
  用 ③ `--scan-ips` 逐 IP 精筛清理；运行时失败也会自动冷却（5 分钟~4 小时）。
- 代理质量会随时间漂移（服务商回收/换密码）。建议每周重跑一次 ① → ③。
- **实测参考（2026-11-12）**：
  - accounts 表批次：3,000+ 段级 TCP 候选 → 150 个 TCP 活块 → 13 个 SS 可用块（169 IP），
    逐 IP 验证 **153/169 真实可用（90.5%）**；对被剪掉的块抽测 20 个 IP，漏检 0 个
  - 面板批次（密码 62974671）：104.221.0-255 全段发现 **6 段可用（78 IP）**
  - 结论：服务商"每段 240 个"是按段理论容量；当前实际路由通常只有每段 **1 个 /27 块（13 IP）**
- ⚠️ 不要对同一段/同一目标高频无间隔扫描（GFW 可能整段阻断）。脚本默认已限速。

### 3.3 扩展批次（面板 / 手工维护的段）

`config/extra_segments.json`（gitignored，含密码）用于登记面板里看到的批次段：

```json
[
  {"segment": "104.221.131", "password": "xxxx", "port": 8089,
   "method": "aes-256-cfb", "blocks": [50]}
]
```

- `blocks` = 已验证的块起始尾号（如 50 表示 .50-.62），省略则按全部 16 块生成
- 合并进现有池（不查数据库、幂等去重）：
  ```powershell
  python scripts/gen_proxies_from_db.py --append-extra
  ```
- 合并后建议跑一次 `proxy-check --scan-ips --ss` 逐 IP 精筛

### 3.3 代理文件格式

```
ss://aes-256-cfb:密码@IP:8089      # Shadowsocks（推荐，主用）
socks5://127.0.0.1:10808           # 本地 SOCKS（如 v2rayN）
ip:port                            # HTTP 代理
ip:port:user:pass                  # 带认证 HTTP 代理
```

> 若临时要用 v2rayN 的本地代理：在 `config/proxies.txt` 加一行
> `socks5://127.0.0.1:10808` 即可（注意 v2rayN 节点必须真实可用，
> 且单节点无 IP 轮换能力，长期跑建议还是用 SS 池）。

---

## 4. 启动服务

```powershell
run.bat                    # 一键启动（自动用 .venv），默认 0.0.0.0:8018
```

或等价命令：

```powershell
python main.py serve                    # 默认端口 8018
python main.py serve --port 8018 --host 0.0.0.0
```

启动后：
- ��口文档（Swagger）：`http://127.0.0.1:8018/docs`
- 监控面板：`http://127.0.0.1:8018/admin`
- 健康检查：`http://127.0.0.1:8018/api/walmart/health`

**worker 并发**：默认 1 个采集线程（其浏览器实例 walmart_a，CDP 9222）。
如需要并行采集多个店铺，设置环境变量 `WALMART_API_WORKERS=2`（最多到
`WALMART_INSTANCES` 数量，当前配置 2 个实例：9222 / 9224）。
注意：并行会叠加请求频率，风控风险上升。

---

## 5. 调用方式

> 完整接口、参数表、错误码与容量说明见 [`API_GUIDE.md`](API_GUIDE.md)，可复制示例见 [`API_EXAMPLES.md`](API_EXAMPLES.md)。本节只列常用流程。

### 5.1 最简：一条 URL（浏览器/任意电脑都能用）

```
GET http://<服务器IP>:8018/api/walmart/collect?store_url=101567244&max_pages=1&wait_seconds=600
```

`wait_seconds>0` = 阻塞等待任务完成（最长 3600 秒），直接返回最终结果。
不传 `wait_seconds` 则立即返回 `task_id`，之后轮询
`GET /api/walmart/tasks/{task_id}`。

### 5.2 JSON 提交（推荐程序调用）

```bash
curl -X POST http://<服务器IP>:8018/api/walmart/collect \
  -H "Content-Type: application/json" \
  -d '{"store_url": "https://www.walmart.com/seller/101567244/cp/shopall", "mode": "all"}'
# → {"task_id": 12, "seller_id": "101567244"}
```

轮询结果：

```bash
curl http://<服务器IP>:8018/api/walmart/tasks/12
```

### 5.3 全部请求参数

| 参数 | 默认 | 说明 |
|------|------|------|
| `store_url` | 必填 | 店铺链接或纯数字 seller_id |
| `mode` | `all` | `all`=全部商品；`tagged`=仅促销标签商品（Clearance/Best seller 等） |
| `exclude_clothing` | `false` | 跳过服装类（标题关键词判定） |
| `max_pages` | 翻到空店（上限 200） | 最多翻页数 1~200；不传则翻到"无更多商品" |
| `page_wait` | 90~120s 随机 | 翻页间隔秒数 5~180。调小提速但风控风险升高 |
| `download` | `false` | 下载商品图片到本地（结果带 `local_image_path`） |
| `callback_url` | 无 | 任务完成后回调地址（webhook，POST 结果 JSON） |
| `force` | `false` | 同店铺已有排队/执行中任务时强制新建（默认复用，返回 `reused=true`） |
| `wait_seconds` | 0 | >0 时阻塞等待完成，直接返回结果（0~3600） |

### 5.4 全部图片链接导出 / 商品分页

```bash
# 全部图片链接（纯文本，每行一条，可直接喂下载器）
curl http://<服务器IP>:8018/api/walmart/tasks/12/images?format=txt -o images.txt

# CSV（标题,图片链接,详情页链接,价格,页码）
curl http://<服务器IP>:8018/api/walmart/tasks/12/images?format=csv -o products.csv

# JSON
curl http://<服务器IP>:8018/api/walmart/tasks/12/images

# 商品列表分页（结果很大时）
curl "http://<服务器IP>:8018/api/walmart/tasks/12/products?limit=100&offset=0"
```

### 5.5 回调（webhook）

提交时带 `callback_url`，任务完成/失败后服务端会 POST 结果 JSON 到该地址：

```bash
curl -X POST http://<服务器IP>:8018/api/walmart/collect \
  -H "Content-Type: application/json" \
  -d '{"store_url":"101567244","callback_url":"http://你的服务器:9000/hook"}'
```

### 5.6 提交幂等

同一店铺已有 `pending`/`running` 任务时，再次提交默认复用已有任务（`reused: true`），
避免重复采集；需要强制新建时加 `force=true`。

### 5.7（原 5.4）返回结构

```json
{
  "id": 12,
  "status": "success",              // pending → running → success / failed / cancelled
  "seller_id": "101567244",
  "store_input": "https://www.walmart.com/seller/101567244/cp/shopall",
  "params": { "mode": "all", "max_pages": 1, ... },
  "product_count": 230,
  "result": {
    "image_urls": ["https://i5.walmartimages.com/...jpeg", "..."],
    "products": [
      {
        "title": "Mainstays ...",
        "image_url": "https://i5.walmartimages.com/...jpeg",
        "product_url": "https://www.walmart.com/ip/.../123",
        "price": "$8.46",
        "tags": ["Rollback"],
        "page": 1
      }
    ],
    "cost_seconds": 312.5
  }
}
```

只需要图片链接时直接用 `result.image_urls`。

### 5.8 client.py（其他电脑零依赖客户端）

把 `client.py` 拷贝到任意电脑（只需 Python 3.x，无第三方依赖）：

```bash
python client.py collect 101567244 --server http://10.20.214.125:8018
python client.py collect 101567244 --server http://... --mode tagged --max-pages 2 --out r.json
python client.py collect 101567244 --server http://... --no-wait        # 只提交
python client.py status 12 --server http://...                          # 查结果
python client.py list --server http://...                               # 任务列表
python client.py health --server http://...                             # 健康检查
```

也可作为库：`from client import WalmartClient`，见文件头注释。

### 5.9 鉴权（默认拒绝）

loopback（127.0.0.1 / ::1）可直连；**其他来源默认拒绝**，需要：

1. 服务端设置 `WALMART_API_TOKEN=你的密钥`（启动前设置环境变量）
2. 调用方带请求头 `X-Token: 你的密钥`

> 未设置 token 时，非 loopback 请求一律 401；`/admin` 仅允许 loopback。
> 健康探针 `/health/live`、`/health/ready` 对外公开；`/metrics` 非 loopback 需要 token。
> 若服务经反向代理暴露，请在代理层同时做来源限制与 TLS。

### 5.10 SSE 实时事件流（免轮询）

```bash
curl -N http://<服务器IP>:8018/api/walmart/events
# data: {"event":"task.created","task_id":14,"status":"pending",...}
# data: {"event":"task.running","task_id":14,...}
# data: {"event":"task.success","task_id":14,"product_count":40,"image_count":40,...}
```

- 事件：`task.created` / `task.running` / `task.success` / `task.failed` / `task.cancelled` / `task.requeued`
- 代理事件：`proxy.banned`（captcha / bot_wall / precheck / connection，带冷却秒数）/ `proxy.recovered`
- 15 秒无事件发送注释心跳（`: ping`）
- 前端面板已接入 EventSource，任务状态实时刷新（断线自动续传，`Last-Event-ID` 回放遗漏事件）
- 事件落库 `data/events.db`（最近 5000 条），`GET /api/walmart/events/recent?limit=50` 可直接回放
- 多机 Redis 模式下事件经 Pub/Sub 广播，任意 API 实例都能收到

### 5.11 多机部署（Redis 队列）

```powershell
# 所有机器
$env:WALMART_QUEUE_BACKEND = "redis"
$env:WALMART_REDIS_URL = "redis://<redis-host>:6379/0"

# API 机器（不跑浏览器）
$env:WALMART_SERVE_WORKER = "0"
python main.py serve

# 采集机器（可多台）
python main.py worker
```

任务存 Redis、多 worker 原子认领（WATCH/MULTI）不重复执行；事件走 Redis Pub/Sub；
每台采集机维护自己的代理池与 Chrome 实例。

### 5.12 IP 身份档案与调度

每个 IP 第一次被使用时生成一份固定身份档案（设备指纹/时区/语言），并拥有独立 Cookie 罐：

```powershell
python main.py ip-list                 # 查看全部身份（设备/时区/Cookie 热状态/成功率）
python main.py ip-list --pool-only     # 只看当前代理池内的 IP
python main.py ip-reset 104.221.131.50 # 重置该 IP：重抽指纹 + 清空 Cookie 罐
python main.py ip-reset --all          # 重置全部（谨慎）
python main.py ip-prune                # 清理已不在池中的身份与 Cookie
```

调度规则（无需配置，均有环境变量可调）：

1. **独占租借**：一个 IP 同时只供一个浏览器实例使用，两个 worker 不会撞同一 IP
2. **粘滞复用**：当前 IP 健康时跨任务续用（默认最多 5 个任务 / 30 分钟），减少 Chrome 重启与人设断裂
3. **熔断回队**：代理池全部冷却时任务不判失败，按最早解封时间延迟回队（默认最多 5 次）
4. **优先级**：提交任务时可带 `priority`（0~100），数值大的先被认领

---

## 6. 监控面板

浏览器打开 `http://127.0.0.1:8018/admin`（仅本机可访问），每 10 秒自动刷新，
任务事件通过 SSE 实时推送。

### 6.1 采集任务页签

- 任务列表：ID / 店铺 / 模式 / 状态 / 商品数 / 创建 / 更新时间
- 按状态过滤、分页
- 点击任务行查看详情：
  - **请求内容**：店铺输入、全部参数
  - **执行信息**：商品数、重试次数、认领/创建/更新时间、耗时、结果说明
  - **错误信息**（失败时）
  - **图片链接**：全部图片 URL，可一键复制
  - **商品卡片**：标题 + 图片 + 价格墙
  - **原始 JSON**：完整结果

### 6.2 节点健康池页签

- 汇总卡片：可用节点数 / 冷却中 / 已加载 / 池文件 IP 数 / 存活段数 / 代理开关
- 池文件路径与生成时间
- 按段表格：段 / IP 数 / 可用 / 冷却中 / 成功次数 / 失败次数 / 最长冷却

### 6.3 节点健康 API（脚本用）

```bash
curl http://127.0.0.1:8018/api/walmart/proxies
```

返回：`enabled` / `file_ips` / `loaded_total` / `available` / `cooldown` /
`segment_count` / `segments[]`（每段统计）。

### 6.4 API 调用说明页签

面板第三个页签「API 调用说明」列出全部调用模式（同步等待 / 异步轮询 / 图片导出 /
webhook 回调 / 参数与幂等 / client.py / Swagger），每条示例都可一键复制，
地址按当前面板 origin 自动生成。

---

## 7. 命令行单店采集

本机自测不走 API：

```powershell
python main.py collect 101567244                          # 全部商品
python main.py collect 101567244 --mode tagged            # 只采促销标签商品
python main.py collect 101567244 --max-pages 2 --download # 限 2 页并下载图片
python main.py collect 101567244 --page-wait 45           # 加速翻页
python main.py collect 101567244 --exclude-clothing       # 排除服装
python main.py collect 101567244 --preview 5              # 只打印前 5 条
```

结果 JSON 直接打印到标准输出。

---

## 8. 任务状态与错误对照

| 状态 | 含义 |
|------|------|
| `pending` | 排队中（worker 忙或刚提交） |
| `running` | 采集中（含代理预热、翻页，可能持续几十分钟） |
| `success` | 完成，`result.products` 有数据 |
| `failed` | 失败，`error_msg` 写明原因 |
| `cancelled` | 被手动取消（pending 立即取消；running 协作取消） |
| `dead` | 死信：超过最大尝试次数（`MAX_ATTEMPTS`），需 `python main.py replay` 重放 |

> 验证码默认**不解算**（`WALMART_CAPTCHA_SOLVE=0`）：检测到即关页、IP 冷却，
> 任务 2~5s 回队并用新 IP 从头重采。`CAPTCHA_FAILED` / `BOT_WALL` / `BLOCKED` /
> `PROXY_*` 都属于「换 IP 即可恢复」，不会长时间退避。

常见 `error_msg` 与处理：

| 错误信息 | 原因 | 处理 |
|----------|------|------|
| `服务器未启用且无可用代理，拒绝直连` / `代理池未启用且无可用代理` | 代理池为空/全部冷却 | 检查 `config/proxies.txt`，重跑 proxy-check |
| `代理不可达(IP校验失败)` | 节点确实不通 | 已自动换节点重试；仍失败则重跑代理校验 |
| `Page.goto: net::ERR_TIMED_OUT / ERR_CONNECTION_CLOSED at walmart.com` | 该节点访问沃尔玛超时/被断 | 换节点重试；确认节点真实可用（见 3.2 ②） |
| `blocked` / `captcha_skip_shop` | 风控拦截/验证码连续失败 | 节点进入冷却；系统自动换节点 |
| `BrowserType.connect_over_cdp: connect ECONNREFUSED` | Chrome 未启动或端口被占 | 关闭残留 Chrome、检查 9222 端口占用 |
| `invalid store input` | 店铺链接/ID 无法解析 | 传 `https://www.walmart.com/seller/{id}/...` 或纯数字 ID |

任务卡在 `running` 超过 90 分钟会被启动时自动重置回 `pending`（进程崩溃自愈）。

---

## 9. 代理健康与风控机制

| 场景 | 冷却时长 |
|------|----------|
| 普通失败（`report_fail`） | 5 分钟（累计 5 次才正式冷却） |
| 验证码失败 | 2 小时 |
| Please try again | 3 小时 |
| bot wall 拦截页 | 4 小时 |
| TCP 预检失败 | 4 小时 |

- 选择策略：优先"从未用过"的节点（避免反复用同一个 IP 触发风控），
  其次按失败次数升序
- **验证码零尝试**：`WALMART_CAPTCHA_SOLVE=0` 时检测到即放弃，不再 Press & Hold
- **提前解封**：冷却满 `WALMART_COOLDOWN_PROBE_MIN_AGE_SECONDS`（默认 15 分钟）后，
  用单请求探针验证；干净即解封，失败不延长冷却（默认 20 次/小时，严格节流）
- **同一 IP 复用间隔**：`WALMART_IP_REUSE_INTERVAL_SECONDS=30`，换 IP 不等待
- 冷却状态持久化在 `data/proxy_state.json`，重启服务不会丢失
- 采集过程中每页有 90~120 秒随机间隔（`page_wait` 可调）

### 9.1 风控特征一致性（降低被画像识别）

沃尔玛的风控（PerimeterX）会核对：IP 归属地 ↔ 时区 ↔ 语言 ↔ 浏览器指纹 ↔ TLS 栈。
以下特征已做对齐，勿随意改动：

| 特征 | 现状 | 说明 |
|------|------|------|
| 语言 | 强制 `en-US,en` | Chrome profile Preferences 里 `intl.accept_languages` 会被补丁为 en-US；旧 profile 的 zh-CN 已纠正 |
| 时区 | 按 GeoIP 真实归属 | 与代理 IP（美国）一致，`proxy-geo` 维护数据 |
| 时区联动 | **按代理 IP 归属地强制时区**（CDP Emulation） | 如 US-CA IP → America/Los_Angeles |
| 指纹 | 真实 GPU ANGLE 串池 | WebGL/硬件并发/语言成套匹配，不随机拼凑 |
| 浏览器 | 真实 Chrome + CDP + stealth 注入 | 非自动化模式 |
| 节奏 | 对数正态间隔（CV≈0.59）+ 任务间 15~45s 随机 | 固定/均匀抖动是机器特征 |
| 资源请求 | 拦截图片/字体/样式 | 每页请求数 100+ → 个位数 |
| IP | 代理池 + 失败冷却 + 新鲜 IP 优先 | 降低单 IP 频次 |
| TLS | persona 绑定 curl 档（chrome152） | 同 persona 浏览器与 HTTP 同源 |

### 9.1.1 persona×引擎硬绑定（2026-11-12 新增）

每个代理 IP 生成档案时固定：`ua_major`、`curl_impersonate`、`seed`。

- 同 persona 的浏览器 UA 大版本与 HTTP 引擎 TLS 档必须同源；混用=换设备
- curl_cffi 0.17 最高 `chrome152`，真机 157 时就近匹配 `chrome152`
- `seed` 派生 canvas/audio 噪声：同 persona 跨次稳定，`ip-reset` 才轮转
- 查看：`python main.py ip-list`（含 UA 大版本 / curl 档 / seed）

### 9.1.2 一致性闸门（gate）

碰目标前先在 `https://example.com` 跑探针，任一项不过直接换 IP：

- `navigator.webdriver === false`（严格 false）
- 无 CDP 窗口标记 / 9222-9230 端口不可达
- 四对齐：时区 / 语言 / UA 大版本与 persona 一致
- 真实 ANGLE 串（SwiftShader / Basic Render / llvmpipe 判 fail）
- WebRTC 不泄漏内网 IP

开关：`WALMART_GATE_REQUIRED=0` 关闭（不推荐）。有头铁律同时生效：
`WALMART_HEADLESS=1` 在闸门开启时会被拒绝（无头必产 HeadlessChrome UA）。

**前置条件（实测）**：T1+ 要求硬件 GPU。RDP 会话或只有「Microsoft 基本显示适配器」
的机器，Chrome 只能给出 `ANGLE (Microsoft, Microsoft Basic Render Driver ...)`，
`software_renderer` 必挂。此时二选一：

1. 换带 GPU 的非 RDP 主机（推荐）；
2. `WALMART_GATE_REQUIRE_GPU=0` 降级为 T2（其余检查仍全保留）。

自检命令：

```
python main.py gate                      # 直连自检（不含 persona 对齐）
python main.py gate --ip 104.195.12.50   # 按生产链路：先覆盖时区再跑探针
python scripts/check_env.py              # 会额外报告 GPU / RDP 会话
```

结果会写回 persona 档案（`last_gate`：真实渲染器 / 失败项 / 时间）。

### 9.1.3 失败阶梯与熔断（L0-L5）

| 阶梯 | 动作 |
|------|------|
| L0 | 降速（升间隔，不换 IP） |
| L1 | 清本 IP Cookie 罐，冷 10-30min |
| L2 | 同国换出口（排除已弃组合） |
| L3 | 换 persona，旧 persona 冻 24h |
| L4 | 换内核（仅记录/告警） |
| L5 | 换路径（HTTP ↔ 浏览器） |

- 同 `(seller, exit)` 连封 3 次 → 弃该组合
- 同店铺累计 3 个出口被弃 → 弃目标（`data/ladder_state.json`）
- `Arkose` / `reCAPTCHA` / 账号锁 → `HARD_STOP`，不重试不换 IP
- 状态文件：`data/ladder_state.json`；事件：`data/ladder_events.jsonl`

补充建议（需要更高强度时）：
- 同一 IP 每天采集店铺数控制在个位数，避免高频同 IP
- 代理 IP 地理位置与账号/时区保持同一区域（美国境内）
- 不要固定 `page_wait`，保持随机
- 重要店铺可错峰采集（凌晨美西时间流量低）

### 9.1.4 端到端基线与数据记录

`scripts/baseline.py` 跑真实采集并把可比较指标落盘，用于优化前后对照：

```
python scripts/baseline.py --engine http    --seller 101078127 --pages 6
python scripts/baseline.py --engine browser --seller 101078127 --pages 1
python scripts/baseline.py --engine both    --seller 101078127 --pages 1
python scripts/baseline.py --engine gate    --seller x --gate
python scripts/baseline.py --report          # 汇总为 REPORT.md
```

产物：
- `data/baseline/<ts>_<engine>_<seller>.json`：env / 出口 / persona / 各引擎结果 / 闸门
- `data/baseline/index.jsonl`：逐行索引
- `data/baseline/REPORT.md`：成功率、产品数、耗时中位数、逐次明细

首轮基线（T2，2026-11-12）：

| 引擎 | 成功率 | 产品数中位 | 耗时中位 | 单页中位 |
|---|---|---|---|---|
| http | 100%（4/4） | 60 | 12.29s | 8.02s |
| browser | 80%（4/5） | 40 | 64.35s | 64.35s |

同店同页对照：HTTP 6.79s vs 浏览器 62.25s（9.2×）；全店 145 件 HTTP 4 页 40.98s。

### 9.2 结果缓存（减少重复请求）
同一店铺 + 同 mode 在 `WALMART_CACHE_HOURS`（默认 6 小时）内已成功采集过，
再次提交会直接返回缓存结果（`cached: true`），**不产生任何沃尔玛请求**。
需要重新采集时加 `force=true` 或 `cache=false`。

---

## 10. 日常维护建议

| 频率 | 操作 |
|------|------|
| 每天 | 看一眼 `/admin` 节点池：可用数是否明显下降、失败是否集中在某段 |
| 每周 | `gen-proxies` → `proxy-check --scan-blocks` → `proxy-check --scan-blocks --ss --check-url https://www.walmart.com/ --scan-concurrency 16 --timeout 10` → `proxy-geo`（更新归属地/时区） |
| 任务连续失败 | 先看面板节点池可用数；再跑一次按块 SS 精筛确认节点质量 |
| 磁盘 | `logs/` 日志超过 10MB 自动轮转；任务历史用 `python main.py clean-tasks --keep 50` 定期清理 |

---

## 11. 故障排查 FAQ

**Q1：启动报端口被占用（8018 / 9222）**
```powershell
netstat -ano | findstr ":8018 :9222"
taskkill /F /PID <pid>
```
或直接关闭残留 Chrome。

**Q2：任务一直 pending**
worker 可能正在跑上一个任务（单线程）。看面板"运行中"任务或日志
`logs/walmart_store.log`。需要并发就设 `WALMART_API_WORKERS=2`。

**Q3：任务 failed，提示 IP 校验/沃尔玛超时**
说明当次挑到的节点不通。系统会在同一任务内换 3 个节点重试。若频繁出现：
按 3.2 ② 重新校验剪枝代理池。

**Q4：能采到商品但没有图片链接**
`image_url` 为空会被过滤。检查页面是否改版（日志 `[Extractor][Diag]` 会打印
卡片结构样本）。

**Q5：如何查看某个任务到底发生了什么**
`/admin` → 点任务 → 看"错误信息"与"原始 JSON"；日志见
`logs/walmart_store.log`，可按 `[worker] 任务 #N` 搜索。

**Q6：如何在其他电脑上调用**
把 `client.py` 拷过去，`python client.py collect <店铺> --server http://<服务器IP>:8018`
即可。或用浏览器直接打开 GET 链接（见 5.1）。

**Q7：能不能一次请求拿全部商品（不翻页）？**
不能。实测沃尔玛店铺页：每页固定 40 个商品，`ps`/`pageSize` 参数无效，
商品数据是 Next.js 服务端渲染（无独立商品 XHR 接口），
`/_next/data/...` 数据接口需要动态 buildId + 有效会话（返回 404）。
因此「全部产品」= 多页请求。已做的减请求优化：
- **结果缓存**：6 小时内同店直接复用（0 请求）
- **资源拦截**：每页图片/字体/样式请求被拦截，实际网络请求从 100+ 降到个位数
- **翻页间隔** 可调（`page_wait`），但过低会触发风控
- 任务间随机休息，避免机器节奏

---

## 12. 文件与数据说明

| 路径 | 说明 |
|------|------|
| `config/walmart_config.py` | 全局配置（反爬参数、API 端口、浏览器实例） |
| `config/proxies.txt` / `all_ips.txt` | 代理池（`gen-proxies` 生成，`proxy-check` 剪枝） |
| `data/collect_tasks.db` | 任务队列（SQLite） |
| `data/product_images/{seller_id}/` | `download=true` 时的图片落地目录 |
| `data/proxy_state.json` | 代理冷却状态持久化 |
| `data/ip_identities.json` | IP 身份档案（固定指纹/时区/语言） |
| `data/ip_cookies/{ip}.json` | 每个 IP 独立的 Cookie 罐（令牌不串号） |
| `data/events.db` | 事件库（最近 5000 条，支持 SSE 断线续传） |
| `logs/walmart_store.log` | 运行日志（10MB 轮转，保留 5 份） |
| `browser_profile_walmart_a/b/` | Chrome 用户数据目录（勿删；切换 IP 时 Cookie 由身份罐接管） |

---

## 附录：常用环境变量

| 变量 | 默认 | 说明 |
|------|------|------|
| `WALMART_API_HOST` / `WALMART_API_PORT` | `0.0.0.0` / `8018` | 服务监听 |
| `WALMART_API_TOKEN` | 空 | 非 loopback 访问所需 `X-Token`（未配置时非本地一律 401） |
| `WALMART_API_WORKERS` | `1` | 浏览器 worker 线程数（≤ 浏览器实例数） |
| `WALMART_HTTP_WORKERS` | `0` | 独立 HTTP worker 池（0=关；千级/小时设 16） |
| `WALMART_IP_REUSE_INTERVAL_SECONDS` | `30` | 同一 IP 两次任务最小间隔（换 IP 不等待） |
| `WALMART_SS_MAX_RELAYS` | `24` | SS 本地中继上限（≈并发出口 IP 数） |
| `WALMART_CAPTCHA_SOLVE` | `0` | 验证码是否尝试解算（默认关=直接换 IP） |
| `WALMART_FAST_RETRY_MIN_SECONDS` / `WALMART_FAST_RETRY_MAX_SECONDS` | `2` / `5` | 风控/代理类失败立即回队等待（秒） |
| `WALMART_COOLDOWN_PROBE` / `WALMART_COOLDOWN_PROBE_MIN_AGE_SECONDS` / `WALMART_COOLDOWN_PROBE_MAX_PER_HOUR` | `1` / `900` / `20` | 封禁 IP 提前解封探针（开关 / 最早探测 / 小时预算） |
| `WALMART_WORKER_POLL_INTERVAL` | `3` | 任务轮询间隔（秒） |
| `WALMART_STALE_TIMEOUT_MINUTES` | `90` | 仅迁移期遗留 running 行的兜底判定（新调度用租约过期） |
| `WALMART_CACHE_HOURS` | `6` | 成功结果缓存时长（同店同 mode 复用，0=关闭） |
| `WALMART_TASK_GAP_MIN` / `WALMART_TASK_GAP_MAX` | `15` / `45` | 浏览器 worker 任务间随机休息（秒）；HTTP worker 用每 IP 间隔 |
| `WALMART_BLOCK_ASSETS` | `1` | 页面资源拦截（图片/字体/样式，减少请求数） |
| `WALMART_QUEUE_BACKEND` | `sqlite` | 任务队列后端（sqlite / redis） |
| `WALMART_REDIS_URL` | `redis://127.0.0.1:6379/0` | Redis 连接串（redis 后端） |
| `WALMART_SERVE_WORKER` | `1` | serve 是否同时启动 worker（0=分离部署） |
| `WALMART_PROXY_ENABLED` | `true` | 代理开关（关闭=直连，不推荐） |
| `WALMART_PROXY_STRATEGY` | `random` | random / round_robin / on_fail |
| `WALMART_STICKY_MAX_TASKS` / `WALMART_STICKY_TTL_SECONDS` | `5` / `1800` | 同一 IP 粘滞复用上限（任务数 / 秒） |
| `WALMART_TASK_MAX_REQUEUE` / `WALMART_TASK_REQUEUE_MAX_WAIT` | `5` / `600` | 代理池熔断时延迟回队次数 / 单次等待上限 |
| `WALMART_CALLBACK_RETRIES` / `WALMART_CALLBACK_RETRY_BASE` | `3` / `10` | webhook 重试次数 / 退避基数（秒） |
| `WALMART_BROWSER_BACKEND` | `subprocess` | 浏览器启动后端（subprocess / uc） |
| `WALMART_HEADLESS` | `0` | 无头开关；`GATE_REQUIRED=1` 时无头会被拒绝（有头铁律） |
| `WALMART_PACING_SIGMA` | `0.55` | 页间隔对数正态 sigma（CV≈0.59；0=退化为均匀抖动） |
| `WALMART_PACING_CV` | `0.6` | 目标变异系数（文档口径，实际由 sigma 决定） |
| `WALMART_CURL_IMPERSONATE` | `auto` | TLS 档；auto=按本机 Chrome 大版本就近匹配 |
| `WALMART_DISABLE_QUIC` | `1` | 代理下禁 QUIC（防 UDP 直连泄真 IP） |
| `WALMART_WEBRTC_POLICY` | `disable_non_proxied_udp` | WebRTC ICE 策略 |
| `WALMART_GATE_REQUIRED` | `1` | 碰目标前跑一致性闸门（0=关，不推荐） |
| `WALMART_GATE_REQUIRE_GPU` | `1` | 闸门要求硬件 GPU；`0`=软渲染降级 T2（其余检查保留） |
| `WALMART_STEALTH_WEBGL_OVERRIDE` | `0` | 手写 WebGL 串覆写（T1+ 保持 0，用真机 ANGLE） |
| `WALMART_LADDER_COMBO_THRESHOLD` | `3` | 同(seller,exit)连封几次弃组合 |
| `WALMART_LADDER_TARGET_QUIT_EXITS` | `3` | 同店铺累计几个出口被弃则弃目标 |
| `WALMART_LADDER_PERSONA_FREEZE_HOURS` | `24` | L3 换 persona 后旧 persona 冻结时长 |
| `WALMART_SESSION_MIN_SECONDS` / `WALMART_SESSION_MAX_SECONDS` | `120` / `900` | 单会话时长预算（2-15 分钟） |
| `WALMART_SESSION_MIN_ACTIONS` / `WALMART_SESSION_MAX_ACTIONS` | `15` / `120` | 单会话动作预算 |
| `WALMART_ACTIVE_HOURS_START` / `WALMART_ACTIVE_HOURS_END` | `8` / `23` | 目标时区白天窗口（仅告警） |
| `WALMART_ACTIVE_HOURS_ENFORCE` | `0` | `1`=窗口外直接拒绝（默认只告警） |
| `WALMART_LOG_LEVEL` | `INFO` | 日志级别 |

## 维护与数据清理

### 清理任务/结果/事件

```bash
# 1) 先看要删多少（不会修改任何数据；服务在跑时会直接拒绝）
python scripts/cleanup.py --all --dry-run

# 2) 停服务后执行：清空任务/批次/结果/事件，并重置阶梯状态
#    （默认自动备份数据库与状态文件到系统临时目录 wmt_cleanup_<时间戳>）
python scripts/cleanup.py --all --events --ladder --vacuum --yes

# 3) 只按日期保留最近任务（保留 pending/running）
python scripts/cleanup.py --tasks-before 2026-11-01 --results --vacuum --yes
```

- 服务运行中会拒绝清理（避免删到运行中任务）；确需热清理加 `--allow-running`，风险自负。
- 备份路径会在输出里打印；确认无误后可手动删除。
- 结果文件默认存 `data/results/{task_id}.json`，清理任务时一并删除对应文件。

### 建议的日常维护

| 周期 | 操作 |
|---|---|
| 每天 | `cleanup.py --tasks-before <N天前> --results --vacuum --yes`（停服窗口执行） |
| 每天 | 检查 `/health/ready`、`/proxies/capacity` 的可用 IP 与冷却数 |
| 每周 | 看 `logs/walmart_store.log` 的验证码/429 比例；必要时调 `WALMART_IP_REUSE_INTERVAL_SECONDS` |
| 每月 | 校准一轮 `scripts/test_submit.py --task-type all --wait`，确认七模式产出 |

Windows 计划任务示例（每天 04:00，先停服再清理再拉起）：

```powershell
schtasks /Create /TN "WalmartCleanup" /SC DAILY /ST 04:00 /TR "powershell -NoProfile -ExecutionPolicy Bypass -File C:\path\to\scripts\cleanup_daily.ps1" /F
```
| `WALMART_TRUST_PROXY` | `0` | 反代后置 1：带转发头的请求强制 token（防 loopback 绕过） |
| `WALMART_CAPTCHA_BRAKE_ENABLED` | `1` | 全局验证码率熔断开关 |
| `WALMART_CAPTCHA_BRAKE_WINDOW_SECONDS` | `600` | 速率统计滚动窗口 |
| `WALMART_CAPTCHA_BRAKE_MIN_SAMPLES` | `20` | 触发熔断的最小样本数 |
| `WALMART_CAPTCHA_BRAKE_WARN_RATE` / `CRITICAL_RATE` | `0.05` / `0.10` | L1/L2 触发阈值 |
| `WALMART_CAPTCHA_BRAKE_WARN_DELAY` / `CRITICAL_DELAY` | `1.5` / `5.0` | 每次认领前的附加等待（秒） |
| `WALMART_CAPTCHA_BRAKE_RECOVER_SECONDS` | `300` | 速率回落后降级所需的持续时间 |
