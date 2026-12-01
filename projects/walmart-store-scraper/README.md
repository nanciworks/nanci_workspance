# 沃尔玛店铺商品采集服务（walmart-product-pool）

传一个**沃尔玛店铺页面链接**，采集该店铺**全部商品的图片链接**，通过 API 返回结果。
旧系统（1688 搜图、产品池、ERP 上传、MySQL 同步、占坑）已从工作区移除，仅保留在 git 历史中。

> 📖 完整操作手册（启动、代理池维护、监控、故障排查）：[`docs/USER_MANUAL.md`](docs/USER_MANUAL.md)
> 🔌 API 接口指南（参数/示例/错误码/容量）：[`docs/API_GUIDE.md`](docs/API_GUIDE.md) · 可复制示例：[`docs/API_EXAMPLES.md`](docs/API_EXAMPLES.md)

## 功能

- **店铺采集** — 传入店铺链接（或纯数字 seller_id），翻页采集店铺全部商品
- **双引擎** — `http`（SS 隧道直取 SSR JSON，无需 Chrome，实测 1 页约 6s）/ `browser`（真实 Chrome，非风控失败兜底）/ `auto`（HTTP 优先；验证码/bot wall 直接换 IP，仅解析/超时类回落浏览器）
- **SSR JSON 优先提取** — 优先解析页面内 `__NEXT_DATA__`（商品/价格/标签/总数），DOM JS 仅作兜底；抗前端改版，且达到店铺总数自动停止翻页
- **批量与返回模式** — `collect/batch` 批量提交/聚合状态/ndjson 导出；`view=full|compact|urls|meta` + `fields` 白名单 + `include` 块开关
- **自动校验与质量判定** — 提交前校验店铺/参数/重复/缓存（异常输入 400 拦截，dry-run 接口可先验）；任务结果自动打 `quality`（level/score/flags），异常任务列表可直接查
- **自定义模式** — `mode=custom` + 标签/排除词/价格区间/类目过滤；`resume_page` 断点续采
- **两种采集模式** — `all` 全量商品 / `tagged` 仅带促销标签商品（Clearance / Best seller / Rollback 等），可选排除服装类
- **API 服务** — 异步任务队列：提交任务立即返回 `task_id`，轮询获取商品列表（FastAPI）；支持 GET 快捷提交、`wait_seconds` 一次拿结果、webhook 回调、结果缓存复用
- **监控面板** — `/admin` 三页签：采集任务（请求参数/结果/图片墙/原始 JSON）+ 节点健康池（可用数/冷却/分段成功失败统计）+ **API 调用说明（含可复制示例）**
- **节点池管理** — 从数据库按块结构生成 SS 代理池、按块 TCP 粗筛、SS 隧道+真实沃尔玛目标精筛剪枝
- **可选图片下载** — `download=true` 时图片落地本地，结果带 `local_image_path`
- **反风控** — SS 代理池 + IP 冷却（验证码 2h / bot wall 4h）、**验证码零尝试**（检测到直接关页换 IP，默认 `WALMART_CAPTCHA_SOLVE=0`）、浏览器指纹伪装、真实 Chrome + CDP
- **节点地区标签** — 代理 IP 归属地/时区（GeoIP 缓存），采集时按 IP 时区联动浏览器（消除 IP/时区画像矛盾）
- **IP 身份绑定** — 每个 IP 固定一套环境（指纹/时区/语言 + 独立 Cookie 罐），同一 IP 复用时人设不变、令牌不串号（`python main.py ip-list` 查看）
- **调度** — IP 独占租借（两个 worker 不会撞同一 IP）+ 粘滞复用（健康 IP 跨任务续用）+ 任务优先级 / 代理池熔断延迟回队
- **实时事件流** — SSE 推送任务/代理生命周期事件，事件落库支持断线续传与面板回放；多机模式事件走 **Redis Streams**（全局 ID、离线可回放）；webhook 事务性发件箱 + 指数退避重试 + HMAC 签名
- **多机部署** — 任务队列可切换 Redis（`WALMART_QUEUE_BACKEND=redis`），API 与 worker 分离、多机共享队列；**分布式 IP 租约**（`WALMART_DISTRIBUTED_LEASES=1`）保证多台采集机不撞同一 IP
- **任务可靠性** — 原子认领 + 租约（lease_id）+ 心跳续租 + fencing：长任务不会被误重置，僵尸 worker 无法覆盖结果；崩溃后 ≤ 租约 TTL 自动回收；类型化错误码 + 重试策略 + 死信；webhook 走事务性发件箱，worker 不再被回调阻塞
- **结果分层** — 商品大结果外置 `data/results/`（或 Redis），队列只存元数据 + `result_ref`，列表接口不再随历史数据劣化
- **质量与观测** — pydantic-settings 类型化配置、结构化日志（contextvars 关联 task_id）、Prometheus `/metrics`、`/health/live` `/health/ready` 探针、双后端契约测试（SQLite / fakeredis）

## 技术栈

- 后端: Python 3.11+（建议 3.12/3.13），FastAPI + uvicorn
- 浏览器自动化: Playwright + 真实 Chrome（CDP 连接）
- 反检测: playwright-stealth + 自定义指纹伪装
- 验证码: Press & Hold 充能式处理（CDP / a11y / 鼠标轨迹多策略）
- 存储: SQLite（任务队列 `data/collect_tasks.db`）
- 网络: Shadowsocks 代理池（`config/proxies.txt`，直连会触发验证码被拒绝）

## 安装

```powershell
pip install -r requirements.txt
python main.py check-env        # 环境 / 依赖 / 端口 / Chrome 自检
```

> 注意：`onnxruntime`（ddddocr 依赖）不支持过新的 Python，建议用 Python 3.11~3.13。

## 使用

### 统一运行环境

推荐用项目自带虚拟环境（`run.bat` 会自动优先使用）：

```powershell
py -3.13 -m venv .venv
.venv\Scripts\pip install -r requirements.txt
run.bat                    # 无参数 = 启动 API 服务
run.bat collect 1234567    # 等价于 .venv\Scripts\python main.py collect 1234567
run.bat proxy-check        # 代理池抽检
```

> 注意：`onnxruntime`（ddddocr 依赖）不支持过新的 Python，请用 Python 3.11~3.13 建 venv。

### 代理池（必配，直连会被沃尔玛风控拦截）

```powershell
python main.py gen-proxies                     # 从 accounts 表按块结构生成 SS 代理池
python main.py proxy-check --scan-blocks       # ① TCP 按块粗筛（快）
python main.py proxy-check --scan-blocks --ss --check-url https://www.walmart.com/ --scan-concurrency 16 --timeout 10
                                               # ② SS 隧道 + 真实沃尔玛目标按块精筛【最终判据，推荐】
```

- 代理文件：`config/proxies.txt`（主列表）/ `config/all_ips.txt`（全量池，优先加载）
- 格式：`ss://method:password@ip:port`，也支持 `socks5://ip:port` / `ip:port:user:pass`
- 凭证来源：`config/alexa_db.json` 指向的 MySQL `accounts` 表（同段共用密码）；可用 `ALEXA_DB_*` 环境变量覆盖
- **扩展批次**：面板里其他批次的段写进 `config/extra_segments.json`，用
  `python scripts/gen_proxies_from_db.py --append-extra` 合并进池
- **新批次入库**（`scripts/add_ips.py`）：面板给的区间先写成 `ip:port:method:password` 列表，
  逐条过 SS 隧道 + `ip-api` 出口归属验证，`--write` 才落盘：
  ```powershell
  python scripts/add_ips.py --file config/batch_xxx.txt --write              # 只收美国，进主池
  python scripts/add_ips.py --file config/batch_xxx.txt --country any --write # 按实际出口国家分池
  python scripts/add_ips.py --file config/batch_xxx.txt --country DE --write  # 只收德国
  ```
  `--country any` 时非美国写入 `config/{proxies,all_ips}_<cc>.txt`（如 `all_ips_de.txt` / `all_ips_gb.txt`），
  **不污染美国主池**（`ProxyPool` 只读 `config/all_ips.txt`）。面板标"德国"不等于真德国，以出口归属为准。
- **整段补漏**（`scripts/sweep_segment.py`）：面板区间是种子，不是分配边界。
  `python scripts/sweep_segment.py --segments all` 把池内每个 /24 的 1-254 全扫一遍端口，
  把区间外的存活 IP 捞出来，再交给 `add_ips.py` 验证入库
- **段内结构（实测）**：C 段按 16-IP 块分配，块内可用尾号 `[16k+2, 16k+14]`（k=0..15）；
  **可用性也是块级**——同段内不同块密码/状态可能不同，必须按块验证
- **校验口径**：TCP 可达 ≠ 可用；以 SS 隧道 + 真实沃尔玛响应为准；
  `--scan-ips` 可逐 IP 精筛清理弱节点
- ⚠️ 勿对同一目标高频无间隔扫描（触发 GFW 阻断）；脚本按块/按段抽样并限速

### API 服务模式（供其他电脑调用）

```powershell
run.bat                                        # 或 python main.py serve，默认 0.0.0.0:8018
```

启动后 worker 后台线程自动运行。接口一览（Swagger 文档见 `/docs`）：

| 方法 | 路径 | 说明 |
|------|------|------|
| GET | `/api/walmart/collect` | **快捷提交**（query 传参，浏览器/脚本直接调） |
| POST | `/api/walmart/collect/validate` | **提交前自动校验**（店铺/参数/重复/缓存，dry-run 不发请求） |
| POST | `/api/walmart/collect` | 提交采集任务（JSON body），立即返回 `task_id` |
| GET | `/api/walmart/collect?...&wait_seconds=600` | 提交 + **阻塞等结果**（一次调用拿全量数据） |
| GET | `/api/walmart/tasks/{id}` | 查任务状态 + 商品列表结果（`wait_seconds` 长轮询） |
| GET | `/api/walmart/tasks/{id}/verdict` | 任务质量/异常判定（ok/warn/bad） |
| GET | `/api/walmart/tasks/anomalies` | 最近异常任务列表（默认 warn+bad） |
| GET | `/api/walmart/tasks/{id}/images?format=json\|txt\|csv` | **全部产品图片链接导出** |
| GET | `/api/walmart/tasks/{id}/products?limit&offset` | 商品列表分页 |
| GET | `/api/walmart/tasks` | 任务列表（`status` 过滤 / `limit` `offset` 分页 + 各状态计数） |
| DELETE | `/api/walmart/tasks/{id}` | 取消 pending 任务 |
| GET | `/api/walmart/proxies` | 节点池健康（可用/冷却/在租/分段统计 + 每 IP 身份档案） |
| GET | `/api/walmart/events/recent` | 最近事件回放（`limit` / `since_id` / `prefix`） |
| GET | `/api/walmart/events` | **SSE 实时事件流**（任务/代理生命周期，支持断线续传） |
| GET | `/api/walmart/health` | 健康检查（兼容别名） |
| GET | `/health/live` | 存活探针 |
| GET | `/health/ready` | 就绪探针（DB / worker 心跳 / 代理池可用数） |
| GET | `/metrics` | Prometheus 指标（本机或带 `X-Token`） |
| GET | `/admin` | 监控面板（任务 + 节点池，仅 loopback 可访问） |
| * | `/api/v1/{site}/collect`、`/tasks`、`/health` | v1 版本化别名（`site=walmart`） |
| POST | `/api/walmart/collect/batch`（及 `/api/v1/walmart/...`） | **批量提交**（≤500/批，defaults 合并） |
| GET | `/api/walmart/batch/{id}` | 批次聚合状态 + 每任务摘要 |
| GET | `/api/walmart/batch/{id}/results?view=compact&format=ndjson` | 批次结果导出 |
| GET | `/api/walmart/batch/{id}/images?format=txt\|csv\|json` | 全批图片链接合并去重 |
| GET | `/api/walmart/proxies/score` | IP 评分榜 |
| GET | `/api/walmart/proxies/capacity` | 容量估算（并发/耗时/验证码率假设） |
| POST/GET | `/api/walmart/proxies/census` | 限速池普查（后台执行，严格节流） |

带 `X-Token` 可查任务表、图片导出、批量、SSE、容量估算等全部接口；本地 loopback 免 token。

#### 吞吐与限流（千级/小时）

容量分三层，任何一层是瓶颈都会压住实际吞吐：

| 层 | 默认 | 建议（千级/小时） | 配置 |
|---|---|---|---|
| 提交 | 60 次/分钟/token（3600/时） | 每机独立 token，300/分钟 | `WALMART_RATE_LIMIT_PER_MIN` |
| 队列 | pending 1000 | 3000（约 2~3h 缓冲） | `WALMART_QUEUE_MAX_DEPTH` |
| 采集 | 1 个浏览器 worker（上限 2） | 16 个独立 HTTP worker + 2 浏览器回落 | `WALMART_API_WORKERS` / `WALMART_HTTP_WORKERS` |

- **HTTP worker 池**不占浏览器实例槽位，纯 HTTP 引擎、不回落浏览器；单页约 6~10s，平均 3 页任务约 25~30s。
- **任务间节奏改为「每 IP」**：同一 IP 至少休息 `WALMART_IP_REUSE_INTERVAL_SECONDS=30`，换 IP 立即干活；单 IP 人味节奏（对数正态翻页、会话预算、persona）不变。
- **验证码零尝试**：检测到即关页、IP 冷却、任务 2~5s 回队 → 新 IP **从头重采**（不续旧会话）。风控类失败不回落浏览器。
- **冷却 IP 提前解封**：封禁满 15 分钟用单请求探针验证，干净即解封（`WALMART_COOLDOWN_PROBE*`，默认 20 次/小时，失败不延长冷却）。
- 实测口径：2 页/店、16 HTTP worker 实测 **20 店 25s（≈2868/h 瞬时）**；平均 3 页约 1000~2000/h；IP 侧约 10 任务/IP/小时，243 IP 理论上限约 2400/时，验证码率是主要变量（建议 ≤3%）。
- 完整配置模板见 [`.env.example`](.env.example)；容量实时估算见 `GET /api/walmart/proxies/capacity`。

**最简调用（一次请求直接拿结果，其他电脑浏览器都能用）**：

```
GET http://<本机IP>:8018/api/walmart/collect?store_url=1234567&max_pages=1&wait_seconds=600
```

**JSON body 提交**（`store_url` 支持完整链接或纯数字 seller_id）：

```bash
curl -X POST http://<本机IP>:8018/api/walmart/collect \
  -H "Content-Type: application/json" \
  -d '{"store_url": "https://www.walmart.com/seller/1234567/cp/shopall"}'
# → {"task_id": 1, "seller_id": "1234567"}
```

可选参数（GET/POST 通用）：

| 参数 | 默认 | 说明 |
|------|------|------|
| `mode` | `all` | `all`=全部商品；`tagged`=仅带促销标签商品 |
| `exclude_clothing` | `false` | 跳过服装类商品（标题关键词判定） |
| `max_pages` | 翻到空店（上限 200） | 最多翻页数（1~200） |
| `page_wait` | 90~120s 随机 | 翻页间隔秒（5~180，加速采集用，过低有风控风险） |
| `download` | `false` | 下载商品图片到本地 |
| `callback_url` | 无 | 任务完成后回调地址（webhook，POST 结果 JSON，失败自动重试 3 次） |
| `priority` | `0` | 任务优先级（0~100，数值越大越先被认领） |
| `force` | `false` | 跳过复用，强制新建（默认复用进行中任务/近期成功结果） |
| `cache` | `true` | 是否复用近期成功结果（`WALMART_CACHE_HOURS`，默认 6 小时） |
| `wait_seconds` | 0 | >0 时阻塞等待完成直接返回结果（0~3600） |
| `engine` | `auto` | `auto`/`http`/`browser`；auto=HTTP 优先、风控失败回落浏览器 |
| `view` | `full` | 返回视图：`full`/`compact`/`urls`/`meta` |
| `fields` | 空 | 商品字段白名单（逗号分隔） |
| `include` | 空 | 结果块：`products,image_urls,missing_pages,cost,params` |
| `tags` / `exclude_keywords` | 空 | `mode=custom` 过滤条件（数组） |
| `price_min` / `price_max` | 空 | 价格区间（美元） |
| `categories` | 空 | 类目/标题关键词（数组） |
| `ip` / `segment` / `exclude_ips` | 空 | 钉住 IP / 段偏好 / 排除 IP |
| `proxy_strategy` | 空 | `random`/`round_robin`/`on_fail`/`score` |
| `resume_page` | 1 | 从第 N 页开始（断点续采） |

> 接口遵循传统异步任务模式：提交返回 **202 Accepted + Location**；结果大时可分页
> （`/products`）或直接导出全部图片链接（`/images?format=txt|csv|json`）。

**轮询取结果**：

```bash
curl http://<本机IP>:8018/api/walmart/tasks/1
```

```json
{
  "id": 1,
  "status": "success",
  "seller_id": "1234567",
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

### 客户端脚本（其他电脑拷 `client.py` 一个文件即可，零依赖）

```bash
# 一条命令采集一个店铺（提交 + 自动轮询 + 摘要输出）
python client.py collect 1234567 --server http://10.20.214.125:8018

# 限 2 页、45s 翻页间隔、结果存 JSON
python client.py collect 1234567 --server http://... --max-pages 2 --page-wait 45 --out r.json

# 只提交不等待 / 查结果 / 列表 / 健康检查
python client.py collect 1234567 --server http://... --no-wait
python client.py status 1 --server http://...
python client.py list --server http://...
python client.py health --server http://...
```

也可作为库：`from client import WalmartClient`（见文件头注释）。

### 样本采集 / 连接诊断（单页）

```bash
# 走代理池第 N 个 SS IP + 真实 Chrome，抓 DOM/SSR JSON/截图/接口响应
python scripts/capture_sample.py 101078127 --ss --ip-index 50 --wait 20

# 直连诊断（预期被 /blocked 拦截，仅用于确认风控状态）
python scripts/capture_sample.py 101078127 --wait 15
```

产物在 `samples/`，说明与实测结论见 `samples/README.md`。每次只采一页，不要高频重复。

### 双引擎 / 批量 / 返回模式（Phase 2）

```bash
# HTTP 引擎（SS 隧道直取 SSR JSON，无需 Chrome；实测 1 页约 6s）
python client.py collect 101078127 --engine http --max-pages 2 \
  --server http://... --token ... --out r.json

# 批量（读 sellers.txt，每行一个店铺）
python client.py batch sellers.txt --engine auto --max-pages 4 --wait \
  --server http://... --token ... --out batch.ndjson

# 返回模式：只要链接 / 精简字段 / 仅元数据
curl -H "X-Token: $TOKEN" "$BASE/api/walmart/tasks/12?view=urls"
curl -H "X-Token: $TOKEN" "$BASE/api/walmart/tasks/12?view=compact&fields=title,price,image_url"

# 自由选 IP / 评分调度 / 容量
curl -H "X-Token: $TOKEN" "$BASE/api/walmart/collect?store_url=101078127&ip=104.221.148.169"
curl -H "X-Token: $TOKEN" "$BASE/api/walmart/proxies/score"
curl -H "X-Token: $TOKEN" "$BASE/api/walmart/proxies/capacity"
```

实测（2026-11-12，SS 隧道）：
- HTTP 引擎：1 页 40 条 **6.4s**；2 页 80 条 **14.9s**；4 页/145 条约 **25~35s**
- 浏览器引擎：全店默认节奏 **6~8 分钟**（`page_wait=45` 约 3~4 分钟）
- 无头：同 IP 下 3.4s 即被 "Robot or human?" 拦截（有头正常 40 条）→ **默认禁用无头**

### 命令行单店采集（本机自测，不走 API）

```powershell
python main.py collect 1234567                          # 全量模式
python main.py collect 1234567 --mode tagged            # 只采带标签商品
python main.py collect 1234567 --max-pages 2 --download # 限 2 页 + 下载图片
python main.py collect 1234567 --page-wait 45           # 加速翻页间隔
python main.py collect 1234567 --exclude-clothing       # 排除服装类
```

### 常用子命令

| 命令 | 说明 |
|------|------|
| `serve` | 启动 API 服务（FastAPI + 后台 worker） |
| `collect <店铺>` | 命令行直接采集一个店铺，JSON 输出 |
| `gen-proxies` | 从 accounts 表按块结构生成 SS 代理池 |
| `proxy-geo` | 代理 IP 归属地/时区标签（时区联动数据） |
| `proxy-check --scan-blocks [--ss]` | 代理池按块粗筛 / SS+真实目标精筛 |
| `proxy-check --scan-ips --ss` | 逐 IP 精筛清理（剔除块内弱 IP） |
| `ip-list [--pool-only]` | 列出 IP 身份档案（设备指纹/时区/Cookie 热状态） |
| `ip-reset <IP> / --all` | 重置 IP 身份（重新抽指纹 + 清空该 IP Cookie 罐） |
| `ip-prune` | 清理已不在代理池中的身份档案与 Cookie 罐 |
| `worker` | 启动采集 worker（`--mode process`=每实例子进程；`--instance` 单实例） |
| `replay [--task-id N] [--status dead]` | 重放 dead/failed/cancelled 任务（重置为 pending） |
| `proxy-census [--max-ips N]` | 限速代理池普查（严格节流） |
| `clean-tasks [--keep N]` | 清理历史任务（保留最近 N 条） |
| `check-env` | 环境依赖检查 |

> 扩展批次（`config/extra_segments.json`）合并：
> `python scripts/gen_proxies_from_db.py --append-extra`

## 多机部署（Redis 队列）

单机默认 SQLite 队列；需要多台采集机并行时，用 Redis 共享任务队列：

```powershell
# 所有机器统一环境变量
$env:WALMART_QUEUE_BACKEND = "redis"
$env:WALMART_REDIS_URL = "redis://<redis-host>:6379/0"
$env:WALMART_DISTRIBUTED_LEASES = "1"      # 多机不撞同一 IP
$env:WALMART_RESULT_BACKEND = "redis"      # 结果放在共享 Redis（默认 auto 已跟随队列）

# API 机器（只提供接口，不跑浏览器）
$env:WALMART_SERVE_WORKER = "0"
python main.py serve

# 采集机器（可多台，各自跑 worker；每台要有自己的 Chrome + 代理池）
python main.py worker
```

- 任务状态存 Redis，优先级/延迟队列 + WATCH/MULTI 乐观锁原子认领，崩溃不丢任务
- 租约（lease_id）+ 心跳 + fencing：多机不会重复执行同一任务，僵尸 worker 写回被拒绝
- 分布式 IP 租约（`SET NX PX` + 续租）：多台采集机不会同时使用同一出口 IP；
  本机租约作为兜底，Redis 不可用时自动退化
- 事件走 Redis Streams（全局 ID），任意 API 实例的 `/api/walmart/events` 都能实时收到并断线回放
- 每台采集机维护自己的 `config/proxies.txt`（或共享同一份）
- 结果缓存/去重/计数在 Redis 中全局生效

## 配置

### 环境变量

| 变量 | 说明 | 默认值 |
|------|------|--------|
| `WALMART_API_HOST` / `WALMART_API_PORT` | API 监听地址/端口 | `0.0.0.0` / `8018` |
| `WALMART_API_TOKEN` | 非 loopback 访问 `/api/*`（及 `/metrics`）必须携带 `X-Token`；**未配置时非本地一律 401** | 空 |
| `WALMART_API_WORKERS` | 浏览器 worker 线程数（每个绑定一个浏览器实例） | `1` |
| `WALMART_HTTP_WORKERS` | 独立 HTTP worker 池（不占浏览器实例；0=关闭，千级/小时设 16） | `0` |
| `WALMART_IP_REUSE_INTERVAL_SECONDS` | 同一 IP 两次任务的最小间隔（秒）；换 IP 不等待 | `30` |
| `WALMART_SS_MAX_RELAYS` | SS 本地中继上限（≈ 可并发出口 IP 数） | `24` |
| `WALMART_CAPTCHA_SOLVE` | 验证码是否尝试解算；默认关=检测到直接关页换 IP | `0` |
| `WALMART_FAST_RETRY_MIN_SECONDS` / `_MAX_SECONDS` | 风控/代理类失败立即回队等待（秒） | `2` / `5` |
| `WALMART_COOLDOWN_PROBE` / `_MIN_AGE_SECONDS` / `_MAX_PER_HOUR` | 封禁 IP 提前解封探针（开关 / 最早探测 / 小时预算） | `1` / `900` / `20` |
| `WALMART_WORKER_POLL_INTERVAL` | worker 轮询间隔（秒） | `3` |
| `WALMART_STALE_TIMEOUT_MINUTES` | 仅迁移期遗留 running 行的兜底判定（新调度用租约过期） | `90` |
| `WALMART_CACHE_HOURS` | 成功结果缓存时长（同店同参数复用，0=关闭） | `6` |
| `WALMART_TASK_GAP_MIN` / `WALMART_TASK_GAP_MAX` | 浏览器 worker 任务间随机休息（秒）；HTTP worker 改由每 IP 间隔控制 | `15` / `45` |
| `WALMART_BLOCK_ASSETS` | 页面资源拦截（图片/字体/样式，减少请求数） | `1` |
| `WALMART_QUEUE_BACKEND` | 任务队列后端：`sqlite` / `redis` | `sqlite` |
| `WALMART_REDIS_URL` | Redis 连接串（redis 后端时使用） | `redis://127.0.0.1:6379/0` |
| `WALMART_SERVE_WORKER` | `serve` 是否同时启动 worker（`0`=分离部署） | `1` |
| `WALMART_PROXY_ENABLED` | 是否启用代理池 | `true` |
| `WALMART_PROXY_STRATEGY` | 代理策略（random / round_robin / on_fail） | `random` |
| `WALMART_STICKY_MAX_TASKS` / `WALMART_STICKY_TTL_SECONDS` | 同一 IP 粘滞复用上限（任务数 / 秒） | `5` / `1800` |
| `WALMART_TASK_MAX_REQUEUE` / `WALMART_TASK_REQUEUE_MAX_WAIT` | 代理池熔断时任务延迟回队次数 / 单次等待上限（秒） | `5` / `600` |
| `WALMART_CALLBACK_RETRIES` / `WALMART_CALLBACK_RETRY_BASE` | webhook 重试次数 / 退避基数（秒） | `3` / `10` |
| `WALMART_CALLBACK_SECRET` | webhook HMAC 签名密钥（`X-Signature`） | 空 |
| `WALMART_CALLBACK_ALLOW_PRIVATE` | 允许回调到内网地址（默认拒绝，SSRF 防护） | `0` |
| `WALMART_CALLBACK_TIMEOUT_SECONDS` | 单次回调超时（秒） | `10` |
| `WALMART_LEASE_TTL_SECONDS` / `WALMART_HEARTBEAT_INTERVAL_SECONDS` | 任务租约时长 / 心跳间隔（秒） | `120` / `30` |
| `WALMART_MAX_ATTEMPTS` | 任务最大尝试次数（超过进死信 `dead`） | `3` |
| `WALMART_REAPER_INTERVAL_SECONDS` | 租约过期回收扫描间隔（秒） | `30` |
| `WALMART_DRAIN_TIMEOUT_SECONDS` | 优雅停机等待当前任务的上限（秒） | `120` |
| `WALMART_BROWSER_IDLE_TTL_SECONDS` | 浏览器空闲保温时长（秒，0=立即关） | `600` |
| `WALMART_RESULT_BACKEND` | 结果存储：`auto`（跟随队列）/ `file` / `redis` | `auto` |
| `WALMART_RESULT_TTL_DAYS` | Redis 结果 TTL（天） | `7` |
| `WALMART_RATE_LIMIT_PER_MIN` | 提交接口令牌桶（次/分钟，0=不限） | `60` |
| `WALMART_QUEUE_MAX_DEPTH` | pending 队列深度上限（0=不限） | `1000` |
| `WALMART_DISTRIBUTED_LEASES` | 多机分布式 IP 租约（redis 后端时建议开启） | `0` |
| `WALMART_LOG_LEVEL` / `WALMART_LOG_JSON` | 日志级别 / JSON 行格式 | `INFO` / `0` |
| `WALMART_METRICS_ENABLED` | 启用 `/metrics` | `1` |
| `WALMART_CHROME_PATH` | Chrome 可执行文件路径（覆盖自动探测） | 空 |
| `WALMART_BROWSER_BACKEND` | 浏览器启动后端：`subprocess` / `uc` | `subprocess` |
| `WALMART_DEFAULT_ENGINE` | 默认采集引擎：`auto` / `http` / `browser` | `auto` |
| `WALMART_HEADLESS` | 无头浏览器（实测同 IP 下易被 bot wall，默认关闭） | `0` |
| `WALMART_ADAPTIVE_PACING` / `WALMART_HTTP_PAGE_WAIT` | HTTP 引擎自适应节奏 / 基准间隔（秒） | `1` / `10` |
| `WALMART_PAGE_WAIT_FLOOR` / `WALMART_PAGE_WAIT_CAP` | 节奏下限/上限（秒） | `5` / `180` |
| `WALMART_BATCH_MAX_ITEMS` | 单批最大任务数 | `500` |
| `WALMART_CENSUS_MAX_PER_HOUR` | 池普查每小时上限 | `40` |
| `WALMART_SEGMENT_BREAKER_THRESHOLD` / `WALMART_SEGMENT_BREAKER_SECONDS` | 分段熔断阈值 / 时长 | `5` / `600` |
| `WALMART_WORKER_MODE` | worker 模式：`thread` / `process`（每实例子进程） | `thread` |

### 代理池

`config/proxies.txt` / `config/all_ips.txt`：由 `python main.py gen-proxies` 生成，
`python main.py proxy-check --prune` 剔除死段。**代理池为空时采集任务不会直接判死**：
任务会延迟回队（`not_before`），等最早解封的 IP 恢复后自动重试（超过上限才判失败）。
沃尔玛直连必触发验证码，系统拒绝直连。

生成代理池的 MySQL 凭证来自 `config/alexa_db.json`（不入库）或 `ALEXA_DB_*` 环境变量。

**按国家分池**：美国线进 `config/all_ips.txt`（采集唯一加载的池）；其他国家的线
分别放 `config/all_ips_<cc>.txt`（当前有 `all_ips_de.txt` 363 IP / `all_ips_gb.txt` 211 IP）。
非美国 IP 不参与沃尔玛采集，仅作备用出口；国家标签以 `add_ips.py` 的隧道出口实测为准。

### IP 身份档案

- `data/ip_identities.json`：每个 IP 的固定设备指纹/时区/语言/统计
- `data/ip_cookies/{ip}.json`：每个 IP 独立的 Cookie 罐（_pxhd/_pxvid 令牌不串号）
- 运维命令：`ip-list` 查看 / `ip-reset <IP>` 重置（换指纹+清 Cookie）/ `ip-prune` 清理

### 鉴权说明

- 本地直连（loopback 127.0.0.1 / ::1）：所有接口放行
- 非 loopback（含隧道/局域网/公网）：`/api/*` 与 `/metrics` 必须带 `X-Token: <WALMART_API_TOKEN>`；
  **未配置 token 时非 loopback 一律 401（默认拒绝）**
- `/admin` 仅允许 loopback 访问（不再依赖隧道 header 判断）
- 健康探针 `/health/live`、`/health/ready` 对外公开（用于编排探活）
- 提交接口带令牌桶限流（默认 60/min，`WALMART_RATE_LIMIT_PER_MIN`），队列深度超限返回 429

## 采集流程

1. 客户端 POST 店铺链接 → 任务入队列（pending，可带 `priority`；按自然键去重/缓存）
2. worker 原子认领任务（running，写入 `lease_id` + 租约过期时间；心跳线程每 30s 续租），按"独占租借 + 粘滞复用"规则选 IP（健康 IP 跨任务续用；多机模式走 Redis 租约）
3. 按该 IP 的身份档案建 context（固定指纹/时区）并加载该 IP 专属 Cookie 罐，启动/复用真实 Chrome（CDP + SS 代理）
4. 访问 `https://www.walmart.com/seller/{id}/cp/shopall`，风控检测（验证码默认不解算：直接关页换 IP；bot wall 换 IP 冷却）
5. 逐页提取商品：优先解析 SSR `__NEXT_DATA__`（标题/主图/价格/标签/总数），失败时回退 DOM JS；翻页间隔 90~120s 防风控；页间响应取消/租约丢失
6. 空店态、达到 `max_pages`、SSR 总数已覆盖、或连续两页无新增时停止；跨页按 (标题, 主图) 去重，`download=true` 时下载图片；跳过的页记入 `missing_pages` 并标记 `partial`
7. 结果写入 ResultStore（`data/results/{task_id}.json` 或 Redis），任务行只存摘要 + `result_ref`；
   webhook 与终态同事务写入发件箱，由独立投递线程按退避重试（HMAC 签名、死信可查）

> 引擎选择：`engine=auto`（默认）先用 HTTP 引擎（SSR JSON，快且省资源），
> `engine=auto`（默认）先用 HTTP 引擎（SSR JSON，快且省资源）；验证码/bot wall
> 直接换 IP 快重试（不回落浏览器），仅解析失败/超时类回落；`engine=http` 纯 HTTP；
> `engine=browser` 纯真实 Chrome（仅非风控失败兜底；验证码默认不解算，`WALMART_CAPTCHA_SOLVE=1` 才尝试）。

## 项目结构

```
├── main.py                    # 统一入口（serve / collect / gen-proxies / proxy-check / ip-* / check-env）
├── run.bat                    # 一键启动（自动用 .venv，无参=启动 API 服务）
├── .env.example               # 环境变量模板（千级吞吐配置 / 多机部署 / token）
├── client.py                  # 零依赖 API 客户端（其他电脑拷这一个文件即可调用）
├── server.py                  # FastAPI 服务（任务队列 API + SSE 事件流 + 监控面板）
├── worker.py                  # 后台采集 worker（可独立部署：main.py worker）
├── task_db.py                 # 队列门面（sqlite / redis 后端切换）
├── task_db_sqlite.py          # SQLite 队列实现（单机默认，BEGIN IMMEDIATE 原子认领）
├── redis_task_db.py           # Redis 队列实现（优先级/延迟 zset + 乐观锁认领）
├── requirements.txt / requirements-dev.txt
├── core/                      # 站点无关内核
│   ├── errors.py              # 类型化错误码 + 重试策略表
│   ├── filters.py             # 自定义过滤（标签/排除词/价格/类目）
│   ├── keys.py                # 幂等/缓存自然键（参数摘要）
│   ├── models.py              # CollectOutcome / 状态常量
│   ├── pacing.py              # 自适应翻页节奏（HTTP 引擎）
│   ├── security.py            # 回调 SSRF 防护 / 常数时间比较
│   └── timeutil.py            # UTC epoch 统一时间
├── engines/
│   └── http_engine.py         # HTTP 引擎（SS 隧道 + SSR JSON，无 Chrome）
├── results/                   # 结果存储（file / redis，队列与结果解耦）
├── scheduling/
│   ├── outbox.py              # webhook 事务性发件箱投递器
│   └── cooldown_prober.py     # 封禁 IP 提前解封探针（单请求验证，严格节流）
├── observability/
│   └── metrics.py             # Prometheus 指标
├── worker_supervisor.py       # worker 进程监督（每实例子进程 + 退避重启）
├── browser/
│   ├── collect_dispatcher.py  # 引擎调度与 auto 回落
│   ├── walmart_store.py       # 沃尔玛采集核心（visit + 翻页 + 反爬/代理/验证码 + page_wait）
│   ├── product_extractor.py   # 商品卡片提取 JS（all / tagged 双模式）+ 图片下载
│   ├── captcha_handler.py     # Press & Hold 验证码处理
│   └── browser_stealth.py     # 指纹伪装选项
├── utils/
│   ├── stealth_browser.py     # 真实 Chrome + CDP 生命周期管理
│   ├── anti_detect.py         # 深度指纹伪装 / 风控检测
│   ├── ip_identity.py         # IP 身份档案（固定指纹/时区 + 各 IP 独立 Cookie 罐）
│   ├── proxy_pool.py          # SS 代理池 + IP 冷却 + 租借
│   ├── ss_proxy_manager.py    # Shadowsocks 客户端管理（LRU 中继 / 本机+分布式 IP 租约）
│   ├── proxy_geo.py           # 代理 IP 归属地/时区标签（时区联动）
│   ├── event_bus.py           # 事件总线（SQLite / Redis Streams）
│   ├── event_store.py         # 事件回放（环形保留 / Streams XRANGE）
│   └── logger.py              # 日志（contextvars 关联 / JSON 可选）
├── config/
│   ├── settings.py            # pydantic-settings 类型化配置（WALMART_* 单一来源）
│   ├── walmart_config.py      # 兼容导出（反爬参数 / 浏览器实例）
│   └── alexa_db.json          # MySQL 凭证（本地保存，不入库）
├── scripts/
│   ├── gen_proxies_from_db.py # 从 accounts 表按块结构生成 SS 代理池
│   ├── proxy_check.py          # 代理池按块粗筛 / SS+沃尔玛真实目标精筛剪枝
│   └── check_env.py            # 环境自检
├── docs/
│   ├── USER_MANUAL.md          # 完整使用手册（代理池维护/监控/故障排查）
│   ├── API_GUIDE.md            # API 接口指南（参数/示例/错误码/容量）
│   └── API_EXAMPLES.md         # 可复制调用示例（curl/PowerShell/Python/webhook/SSE）
├── tests/                     # 测试
└── data/ logs/ browser_profile_walmart_*/   # 运行产物（不入库）
```

## 许可证

MIT
