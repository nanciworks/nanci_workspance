# 沃尔玛店铺采集 API — 使用指南（精简版）

> 只给接口、参数、一个实例和错误含义。完整运维手册见 [`USER_MANUAL.md`](USER_MANUAL.md)。
> 可复制示例见 [`API_EXAMPLES.md`](API_EXAMPLES.md)。七种任务类型见 [§7](#7-任务类型七模式)。

## 快速开始（一个接口就够）

**最常用的调用：传店铺，一次拿结果。** 其余接口都是可选增强。

```bash
# 1) 设 token（服务端 .env 里的 WALMART_API_TOKEN；本机 loopback 可免）
TOKEN="你的WALMART_API_TOKEN"
BASE="http://<服务器IP>:8018"

# 2) 一行调用：提交 + 阻塞等结果（wait_seconds>0 直接返回商品）
curl -H "X-Token: $TOKEN" \
  "$BASE/api/walmart/collect?store_url=101529697&wait_seconds=600"
```

- `store_url`：店铺链接或纯数字 seller_id（必填）。其余参数全部可选。
- `wait_seconds=600`：阻塞到完成直接拿结果；不传则立即返回 `task_id`，再 `GET /api/walmart/tasks/{id}` 查。
- 只要图片链接：结果里 `result.image_urls`；或 `GET /api/walmart/tasks/{id}/images?format=txt`。
- 批量/脚本：拷 `scripts/test_submit.py`，`python scripts/test_submit.py --wait`（默认 store）。

**token 怎么来**：服务端复制 `.env.example` 为 `.env`，设 `WALMART_API_TOKEN=<强随机串>` 后重启。
未配置 token 时，非本机调用一律 401。本机（127.0.0.1）免 token。

## 0. 通用约定

- **请求根地址**：`{BASE} = http://<服务器IP>:8018`（本机 `http://127.0.0.1:8018`）。
- **方法**：REST 风格，以各接口标注为准（GET/POST/DELETE），不是全 POST。
- **URL 规则**：`/api/walmart/...`；版本化别名 `/api/v1/walmart/...` 语义完全一致。
- **请求头**：
  - `Content-Type: application/json; charset=utf-8`（POST）
  - `X-Token: <WALMART_API_TOKEN>`（**非 loopback 必带**；未配置 token 时非本地一律 401）
- **响应**：直接返回业务 JSON，没有 `result/success/error` 三层外壳。
  - 成功：2xx + 业务对象
  - 失败：`{"detail": "...", "error": {"code": "INVALID_INPUT", "message": "...", "request_id": "req_...", "http_status": 400}}`
  - `error.code` 为**语义码**（见 3.1），不再回填 "400" 这类状态字符串；`http_status` 保留数值状态码
  - 鉴权/限流拒绝同样带 `error` 对象，响应头带 `X-Request-ID`（服务端生成时带 `req_` 前缀）
- **状态码**：`200` 查询成功（含 `wait_seconds` 同步拿到终态） · `202` 任务已受理 · `400` 业务校验失败（`INVALID_INPUT`） ·
  `401` 未授权 · `403` 禁止（admin） · `404` 不存在（`NOT_FOUND`） · `409` 状态冲突（`CONFLICT`） ·
  `422` 请求体结构校验失败（`VALIDATION_ERROR`，未知字段也属此类） · `429` 限流（`RATE_LIMITED`）/队列满（`QUEUE_FULL`） ·
  `503` 未就绪（`NOT_READY`）
- **任务状态**：`pending` → `running` → `success` / `failed` / `cancelled` / `dead`（死信，超过最大尝试）
- **重试建议**：`429` 按 `Retry-After` 等待；`503` 退避 5s 重试；`4xx` 不重试；`5xx` 最多 3 次。
- **超时**：提交 10s；长轮询按 `wait_seconds`；结果导出 60s。

## 1. 鉴权

| 场景 | 规则 |
|---|---|
| 本机 loopback（127.0.0.1 / ::1） | 直接放行 |
| 其他机器 / 局域网 / 公网 | 所有 `/api/*`、`/metrics` 必须带 `X-Token` |
| 公开探针 | `/health/live`、`/health/ready`、`/api/walmart/health` |
| `/admin` | 仅 loopback |

```bash
curl -H "X-Token: $TOKEN" "http://<服务器IP>:8018/api/walmart/health"
```

## 2. 接口

### 2.1 提交采集任务（推荐）

`POST /api/walmart/collect?wait_seconds=0&cache=true`

请求头：`Content-Type: application/json`、`X-Token`

| 参数 | 类型 | 必填 | 默认 | 说明 |
|---|---|---|---|---|
| `store_url` | string | 是 | — | 店铺链接或纯数字 seller_id |
| `mode` | string | 否 | `all` | `all` / `tagged` / `custom` |
| `max_pages` | int | 否 | 翻到空店 | 1~200 |
| `page_wait` | int | 否 | 90~120 随机 | 翻页间隔秒，5~180 |
| `exclude_clothing` | bool | 否 | `false` | 跳过服装类 |
| `download` | bool | 否 | `false` | 下载图片到服务器 |
| `callback_url` | string | 否 | — | 完成后 webhook（POST 结果 JSON） |
| `priority` | int | 否 | `0` | 0~100，越大越先 |
| `force` | bool | 否 | `false` | 跳过复用/缓存 |
| `engine` | string | 否 | `auto` | `auto` / `http` / `browser` |
| `view` | string | 否 | `full` | `full` / `compact` / `urls` / `meta`（`meta`=统计摘要对象，非 null） |
| `fields` | string | 否 | — | 商品字段白名单，逗号分隔 |
| `include` | string | 否 | — | `products,image_urls,missing_pages,cost,params` |
| `tags` | string[] | 否 | — | `custom` 目标标签 |
| `exclude_keywords` | string[] | 否 | — | 标题排除词 |
| `price_min` / `price_max` | float | 否 | — | 美元价格区间 |
| `categories` | string[] | 否 | — | 类目/标题关键词 |
| `ip` / `segment` / `exclude_ips` | string | 否 | — | 钉 IP / 段偏好 / 排除 IP |
| `proxy_strategy` | string | 否 | — | `random` / `round_robin` / `on_fail` / `score` |
| `resume_page` | int | 否 | `1` | 从第 N 页开始（仅首次尝试生效） |

查询参数：`wait_seconds`（0~3600，>0 阻塞到完成并直接返回任务对象）、`cache`（默认 true）。

入参示例：

```json
{
  "store_url": "https://www.walmart.com/seller/101078127/cp/shopall",
  "mode": "all",
  "max_pages": 5,
  "engine": "http",
  "priority": 10,
  "callback_url": "https://your-host/hooks/walmart"
}
```

出参 `202`：

| 字段 | 类型 | 说明 |
|---|---|---|
| `task_id` | int | 任务 ID |
| `seller_id` | string | 解析出的店铺 ID |
| `reused` | bool | 复用了进行中任务 |
| `cached` | bool | 复用了近期成功结果 |
| `status_url` | string | 查询地址 |

```json
{"task_id": 42, "seller_id": "101078127", "reused": false, "cached": false, "status_url": "/api/walmart/tasks/42"}
```

> `wait_seconds>0` 时直接返回任务对象（结构见 2.4）。

### 2.1.1 提交前校验（dry-run）

`POST /api/walmart/collect/validate?cache=true`

参数与 2.1 完全一致；**只校验，不建任务、不发沃尔玛请求**。

> 未知字段直接返回 `422 VALIDATION_ERROR`（不再静默忽略后误报"店铺输入为空"）；
> `items` 必须配合 `task_type=lookup` 使用，误用时会返回 `ok=false` 并给出精确原因。

| 出参 | 说明 |
|---|---|
| `ok` | 是否可提交 |
| `store.seller_id` / `normalized_url` | 归一化结果 |
| `errors[]` / `warnings[]` | 阻断原因 / 非阻断提示 |
| `duplicate.active_task_id` | 已有排队/执行中任务（会被复用） |
| `duplicate.cached_task_id` | 6h 内成功结果（会被复用） |
| `estimate` | 预计页数与秒数（按引擎） |

```json
{
  "ok": true,
  "store": {"input": "https://www.walmart.com/seller/101529697/cp/shopall?utm=x",
            "seller_id": "101529697",
            "normalized_url": "https://www.walmart.com/seller/101529697/cp/shopall"},
  "errors": [],
  "warnings": ["URL 查询参数已忽略"],
  "duplicate": {"active_task_id": null, "cached_task_id": 7},
  "estimate": {"engine": "http", "pages": 2, "seconds": 20}
}
```

自动校验规则（提交时同样生效，异常直接 400）：

- 只接受 `walmart.com` / `www.walmart.com` 链接或 5~12 位纯数字 seller_id
- URL 必须含 `/seller/{数字ID}`；query 参数忽略并告警
- `mode/engine/proxy_strategy` 枚举、价格区间、`custom` 过滤条件、`callback_url` SSRF
- 重复提交：同店同参数命中 `pending/running` → `reused=true`；6h 内成功 → `cached=true`

### 2.2 快捷提交（浏览器/脚本一条 URL）

`GET /api/walmart/collect?store_url=101078127&max_pages=1&wait_seconds=600`

参数同 2.1，数组用逗号分隔（`tags=Rollback,Clearance`）。出参同 2.1（`wait_seconds>0` 时直接给结果）。

```bash
curl -H "X-Token: $TOKEN" "http://<服务器IP>:8018/api/walmart/collect?store_url=101078127&max_pages=1&wait_seconds=600"
```

### 2.3 批量提交

`POST /api/walmart/collect/batch`

| 参数 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `items` | object[] | 是 | 每项至少含 `store_url`，≤500 项 |
| `defaults` | object | 否 | 所有任务的默认参数（被 item 覆盖） |
| `callback_url` | string | 否 | 整批统一回调 |
| `concurrency` | int | 否 | 建议并发（客户端自律，1~64） |
| `view` | string | 否 | 默认 `compact` |

```json
{
  "items": [{"store_url": "101078127"}, {"store_url": "101567244", "max_pages": 2}],
  "defaults": {"engine": "http", "priority": 5}
}
```

出参 `202`：

```json
{
  "batch_id": 7,
  "submitted": 2, "accepted": 2, "deduped": 0, "rejected": 0, "total": 2,
  "items": [{"task_id": 43, "seller_id": "101078127", "reused": false, "cached": false}]
}
```

口径（与 `GET /batch/{id}` 的 `summary` 完全一致）：

| 字段 | 含义 |
|---|---|
| `submitted` | 提交条数（= `items` 长度） |
| `accepted` | **去重后**成功受理的任务数（完成判据的分母；`total` 是同义别名） |
| `deduped` | 与已有任务命中同一幂等键、被合并的提交数 |
| `rejected` | 参数校验失败/被拒的条数（会落台账，可在 `rejected_items` 里查到原因） |
| `total` | = `accepted`（兼容旧客户端；**完成判据请用 `done >= accepted`**，不是 `done >= submitted`） |

恒等式：`submitted = accepted + deduped + rejected`。

> 缓存/进行中任务被复用时：`items[].reused=true`（`cached=true` 表示命中近期成功结果），任务会计入本批次的 `accepted` 与 `done`；同时补发 `task.reused` 事件，若本次提交带了新的 `callback_url` 会补挂回调投递。

### 2.4 任务详情

`GET /api/walmart/tasks/{task_id}?view=full&fields=&include=`

| 参数 | 类型 | 必填 | 默认 | 说明 |
|---|---|---|---|---|
| `view` | string | 否 | `full` | `full`/`compact`/`urls`/`meta` |
| `fields` | string | 否 | — | 商品字段白名单 |
| `include` | string | 否 | — | 结果块开关 |
| `wait_seconds` | int | 否 | 0 | >0 阻塞到终态或超时（0~300） |

出参（`view=full`）：

| 字段 | 类型 | 说明 |
|---|---|---|
| `id` | int | 任务 ID |
| `status` | string | pending/running/success/failed/cancelled/dead |
| `seller_id` | string | 店铺 ID |
| `product_count` | int | 商品数 |
| `error_code` / `error_msg` | string | 失败时的错误码与原因 |
| `attempts` | int | 已尝试次数 |
| `partial` / `missing_pages` / `empty_store` | bool/int[]/bool | 部分成功标记 / 缺页 / 空店 |
| `params` | object | 提交参数 |
| `result` | object | 结果（按 view 裁剪：`full` 全量；`compact` 保留 products 但省略 image_urls；`urls` 只回图片；`meta` 回统计摘要小对象） |
| `result.image_urls` | string[] | 图片链接（去重） |
| `result.products` | object[] | `title/image_url/product_url/price/price_value/currency/tags/promo_tags/delivery_badges/category/page` |
| `result.quality` | object | 自动质量判定（level/score/flags/filtered，见 2.4.2） |
| `callback_status` | string | webhook 投递状态 |

`view=compact` 额外含：`ok / reason / error_code / pages_done / finished_at / cost_seconds / product_count / image_count`，批量默认视图下可直接跟翻页进度。
`view=meta` 返回统计摘要：`seller_id / ok / reason / error_code / product_count / image_count / pages_done / cost_seconds / finished_at / partial / empty_store / missing_pages / quality`（不含商品明细）。

商品字段说明：

| 字段 | 说明 |
|---|---|
| `price` | 页面展示原串（保留促销前缀，如 `"Now $29.24"`，格式不统一属正常） |
| `price_value` | 数值化现价（如 `29.24`），解析失败为 `null`；**计算/排序请用这个** |
| `currency` | `USD`（无价格时为 `null`） |
| `tags` | 卡片全部徽章文案（兼容旧字段） |
| `promo_tags` | 促销类徽章（Rollback / Clearance / Save with / Black Friday Deal…） |
| `delivery_badges` | 物流/送达类文案（`Shipping, arrives` / `in 3+ days` / `Mon, Nov 16`） |

```json
{
  "id": 42, "status": "success", "seller_id": "101078127", "product_count": 145,
  "error_code": "", "attempts": 1, "partial": false, "missing_pages": [], "empty_store": false,
  "result": {
    "seller_id": "101078127", "product_count": 145,
    "image_urls": ["https://i5.walmartimages.com/...jpeg"],
    "products": [{"title": "Mainstays ...", "image_url": "https://i5.walmartimages.com/...jpeg",
      "product_url": "https://www.walmart.com/ip/.../123",
      "price": "Now $29.24", "price_value": 29.24, "currency": "USD",
      "tags": ["Rollback", "Shipping, arrives"],
      "promo_tags": ["Rollback"], "delivery_badges": ["Shipping, arrives"],
      "page": 1}],
    "cost_seconds": 41.2
  }
}
```

### 2.4.1 任务状态长轮询

`GET /api/walmart/tasks/{task_id}?wait_seconds=30`

`wait_seconds` 0~300：>0 时阻塞到任务进入终态或超时，然后返回任务对象。适合替代客户端 sleep 轮询。

```bash
curl -H "X-Token: $TOKEN" "$BASE/api/walmart/tasks/42?wait_seconds=30&view=compact"
```

### 2.4.2 任务质量/异常判定

`GET /api/walmart/tasks/{task_id}/verdict`

结果里的 `result.quality` 由 worker 落库时自动计算（历史任务在线补算）：

| 字段 | 说明 |
|---|---|
| `level` | `ok` / `warn` / `bad` |
| `score` | 0~100，越低越可疑 |
| `filtered` | 是否带过滤条件（`mode=custom` / `tags` / `exclude_keywords` / `categories` / 价格区间 / `exclude_clothing`） |
| `flags[]` | `empty_store` / `partial` / `missing_pages` / `zero_products` / `low_image_ratio` / `low_price_ratio` / `low_product_count` / `duplicate_products` / `high_retry` / `task_failed` / `task_dead` |
| `product_count` | 商品数 |
| `image_ratio` / `price_ratio` | 有图 / 有价商品占比 |

```json
{"task_id": 9, "status": "success", "ready": true,
 "quality": {"level": "warn", "score": 95, "flags": ["empty_store"], "filtered": false,
             "product_count": 0, "image_ratio": null, "price_ratio": null}}
```

判定口径：失败/死信/0 商品 → `bad`；空店、缺页、图片/价格缺失、商品过少、重试 ≥3 → `warn`；其余 `ok`。
带过滤条件的任务（`filtered=true`）不因条数少报 `low_product_count`——过滤后条数少属预期。

### 2.4.3 异常任务列表

`GET /api/walmart/tasks/anomalies?level=warn&status=&limit=50`

| 参数 | 默认 | 说明 |
|---|---|---|
| `level` | 不传 | `ok`/`warn`/`bad`；不传=只返回 warn+bad |
| `status` | 不传 | 按任务状态过滤 |
| `limit` | 50 | 1~200 |

```json
{"total": 2, "returned": 2, "counts": {"ok": 24, "warn": 2, "bad": 2},
 "items": [{"task_id": 27, "seller_id": "102727972", "status": "failed",
            "level": "bad", "score": 40, "flags": ["task_failed"],
            "product_count": 0, "error_code": "INVALID_INPUT"}]}
```

> `counts` 覆盖本次扫描的最近任务；`total` 是异常总数，`returned` 是本次返回条数。

### 2.5 任务列表

`GET /api/walmart/tasks?status=success&limit=50&offset=0`

| 参数 | 类型 | 必填 | 默认 | 说明 |
|---|---|---|---|---|
| `status` | string | 否 | — | 按状态过滤 |
| `limit` | int | 否 | 50 | 1~500 |
| `offset` | int | 否 | 0 | 偏移 |

```json
{"total": 1, "items": [{"id": 42, "status": "success", "seller_id": "101078127"}], "counts": {"success": 1, "pending": 3}}
```

### 2.6 取消任务

`DELETE /api/walmart/tasks/{task_id}`（v1 别名：`DELETE /api/v1/walmart/tasks/{task_id}`）

pending 立即取消；running 协作取消（页间检查，已采部分按 partial 保存）。

```json
{"ok": true, "task_id": 42, "state": "cancelled"}
```

### 2.7 图片链接导出

`GET /api/walmart/tasks/{task_id}/images?format=json|txt|csv`

| 参数 | 类型 | 默认 | 说明 |
|---|---|---|---|
| `format` | string | `json` | `txt` 每行一条 / `csv` 带标题价格 / `json` 数组 |

```json
{"task_id": 42, "seller_id": "101078127", "status": "success", "partial": false, "count": 145, "image_urls": ["https://i5.walmartimages.com/...jpeg"]}
```

> 任务未完成返回 `409`。

### 2.8 商品分页

`GET /api/walmart/tasks/{task_id}/products?limit=200&offset=0`

| 参数 | 类型 | 默认 | 说明 |
|---|---|---|---|
| `limit` | int | 200 | 1~1000 |
| `offset` | int | 0 | 偏移 |

```json
{"task_id": 42, "status": "success", "partial": false, "total": 145, "limit": 200, "offset": 0, "items": [{"title": "Mainstays ..."}]}
```

### 2.9 批次状态 / 结果 / 图片

- `GET /api/walmart/batch/{batch_id}?limit=500&offset=0` → `{batch_id, summary:{...}, items:[...], rejected_items:[...]}`

`summary` 字段（与提交响应同口径）：

```json
{
  "submitted": 3, "accepted": 2, "deduped": 1, "rejected": 0,
  "total": 2, "done": 2, "running": 0, "pending": 0,
  "counts": {"pending": 0, "running": 0, "success": 2, "failed": 0, "cancelled": 0, "dead": 0},
  "finished": true,
  "created_ts": 1763..., "callback_url": ""
}
```

- **完成判据：`finished == true`（等价 `done >= accepted`）**；`accepted=0` 且 `submitted>0`（全被拒）也算完成。
- `rejected_items[]`：`{seq, store_input, error, callback_url, created_ts}`——被拒提交不再无痕。
- `GET /api/walmart/batch/{batch_id}/results?view=compact&format=json|ndjson&limit=500&offset=0`
- `GET /api/walmart/batch/{batch_id}/images?format=txt|csv|json` → 全批图片合并去重（含复用任务的结果）
- `GET /api/walmart/image?u=<urlencoded walmartimages url>` → 同源图片代理（仅允许 `*.walmartimages.com`，服务端拉取并缓存 24h；`X-Image-Cache: hit|miss`）。admin 面板的商品卡片走该代理，查看端无需直连 Walmart CDN。非 loopback 需 `X-Token`。

```bash
curl -H "X-Token: $TOKEN" "http://<服务器IP>:8018/api/walmart/batch/7/results?view=compact&format=ndjson" -o batch.ndjson
```

### 2.10 节点池与容量

- `GET /api/walmart/proxies` — 健康池（5s 缓存）：`available`/`cooldown`/`leased` + 分段明细 + `sources[]`

`sources[]` 逐项列出节点来源（修复 `file_ips` 与 `loaded_total` 口径不明）：

| 字段 | 说明 |
|---|---|
| `kind` | `country_pack`（US/DE/GB 国家包）/ `all_ips` / `legacy_pool` |
| `country` / `path` / `ips` | 国家 / 文件路径 / 文件内节点数 |
| `sources_ips_total` | 全部来源文件的节点总数 |
| `loaded_total` | 实际加载到 SS 管理器快照的节点数 |
| `unattributed` | 两者差值（来自 SS 状态缓存/运行时补充，文件口径无法覆盖） |
- `GET /api/walmart/proxies/score` — IP 评分榜
- `GET /api/walmart/proxies/capacity` — 容量估算：

```json
{
  "pool": {"total": 243, "available": 228, "leased": 12, "cooling": 15, "segments": 20},
  "observed": {"success": 900, "fail": 30, "fail_ratio": 0.032},
  "assumptions": {"http_workers": 16, "browser_workers": 2, "avg_pages": 5, "observed_median_seconds": 17.6},
  "estimated_tasks_per_hour": 2868,
  "pool_capacity_per_hour": 2430,
  "effective_tasks_per_hour": 2430
}
```

- `POST /api/walmart/proxies/census?max_ips=20&per_segment=1` 启动限速普查；`GET` 查状态

### 2.11 事件

- `GET /api/walmart/events/recent?limit=100&since_id=0&prefix=task.` — 事件回放
- `GET /api/walmart/events` — SSE 实时流（`Last-Event-ID` 断线续传；连接后立即心跳，之后 ≤5s 一次 `: ping`）

事件类型：

| 事件 | 触发 |
|---|---|
| `task.created` | 新建任务 |
| `task.reused` | 提交命中进行中任务 / 近期成功缓存（含 `reused/cached/status/product_count/batch_id`） |
| `task.running` / `task.progress` / `task.requeued` | 执行中 |
| `task.success` / `task.failed` / `task.cancelled` | 终态（worker 写回） |
| `batch.created` | 批次创建（`submitted/accepted/rejected/deduped`） |
| `batch.completed` | 批次达成 `done>=accepted`（含 `summary`；跨进程只发一次） |
| `submit.rejected` | 提交校验被拒（`code/route/message`） |
| `callback.success` / `callback.failed` | webhook 投递结果 |

> 缓存/复用提交不再依赖 worker 终态：`task.reused` 立即发出；若本次提交带 `callback_url` 且与任务自身回调不同，系统会补挂一次投递（任务未终态时顺延，不消耗重试次数）。

```text
id: 123
data: {"event":"task.success","task_id":42,"status":"success","product_count":145}
```

### 2.12 健康与指标

- `GET /api/walmart/health` → `{"ok": true, "version": "1.1.0"}`（公开）
- `GET /health/live` → 存活探针
- `GET /health/ready` → 就绪探针（DB / worker 心跳 / 代理池可用数；未就绪 503）
- `GET /metrics` → Prometheus 文本（非本地需 token）
- `GET /admin` → 监控面板（仅 loopback）

## 3. 错误含义

### 3.1 HTTP 错误

| 码 | 含义 | `error.code` | 处理 |
|---|---|---|---|
| 400 | 业务校验失败（mode、engine、callback_url、店铺 ID、custom 缺过滤参数） | `INVALID_INPUT` | 修正参数，不重试 |
| 401 | 缺 `X-Token` 或 token 错误 / 服务端未配置 token | `UNAUTHORIZED` | 配 token |
| 403 | `/admin` 非本机 | `FORBIDDEN` | 本机访问 |
| 404 | 任务/批次/站点不存在 | `NOT_FOUND` | 检查 ID |
| 409 | 任务未完成时导出图片 / 状态不可取消 | `CONFLICT` | 等完成后再取 |
| 422 | 请求体结构校验失败（类型/范围/**未知字段**） | `VALIDATION_ERROR` | 按 `error.detail` 修正 |
| 429 | 提交限流（默认 60/min）→ `RATE_LIMITED`；队列满 → `QUEUE_FULL` | 同名 | 按 `Retry-After` 等待 |
| 503 | 就绪探针失败（DB/worker/代理池） | `NOT_READY` | 检查服务状态 |

> 分界：**业务输入错误 = 400 + `INVALID_INPUT`**；**结构/类型/未知字段 = 422 + `VALIDATION_ERROR`**。
> `error` 对象恒含 `{code, message, request_id, http_status}`；`request_id` 服务端生成时形如 `req_95f37d0a53de4441`（透传的 `X-Request-ID` 原样返回）。
> 提交校验被拒会同时计入 `wmt_submit_rejected_total{code,route}` 并发出 `submit.rejected` 事件；批量被拒条目落批次台账（`rejected_items`）。

### 3.2 任务级错误码（`error_code`）

| 错误码 | 含义 | 重试 |
|---|---|---|
| `INVALID_INPUT` | 店铺输入不可解析 / 店铺不存在（HTTP 404/410） | 否，不惩罚代理 |
| `POOL_EXHAUSTED` | 代理池暂无可用 IP | 延迟回队（等最早解封） |
| `PROXY_PRECHECK` / `PROXY_FAILED` | 代理预检/连接失败 | **2~5s 换 IP 重试** |
| `CAPTCHA_FAILED` | 验证码（默认不解算） | **2~5s 换 IP 新任务重试** |
| `BOT_WALL` | bot wall 拦截页 | 2~5s 换 IP 重试，IP 冷却 4h |
| `BLOCKED` | 其他拦截/429（HTTP 429 已实测可 2~4s 换 IP 恢复） | **2~5s 换 IP 重试（最多 3 次）** |
| `HARD_STOP` | Arkose/reCAPTCHA/锁号/目标被弃 | 否 |
| `PAGE_TIMEOUT` | 页面超时 | 退避重试，超 3 次死信 |
| `EXTRACT_FAILED` | 0 商品/页面结构变化 | 退避重试，auto 回落浏览器 |
| `LEASE_LOST` | worker 租约丢失 | 否（reaper 回收） |
| `CANCELLED` | 用户取消 | 否 |
| `INTERNAL` | 未知异常 | 退避重试 |
| `MAX_ATTEMPTS` | 超过最大尝试次数 | 死信，需 `main.py replay` |

## 4. 容量与并发

| 维度 | 默认 | 说明 |
|---|---|---|
| 提交限流 | 60 次/分钟/token | `WALMART_RATE_LIMIT_PER_MIN`；建议多机各自独立 token，设 300 |
| 提交上限 | 3600 次/小时/token | 批量 500 项只计 1 次 |
| 队列缓冲 | 1000 pending | `WALMART_QUEUE_MAX_DEPTH`；建议 3000 |
| 并发采集 | 1（浏览器） | `WALMART_API_WORKERS`，上限=实例数（本机 2） |
| HTTP 并发 | 0（关闭） | `WALMART_HTTP_WORKERS=16` 后单机 16 路 HTTP |
| 单机实际吞吐 | ~1000~2800 任务/时 | 16 HTTP worker、2 页任务实测 2868/h 瞬时；持续受 IP 冷却约束 |
| IP 侧容量 | ~10 任务/IP/小时 | 243 IP 理论上限约 2400/时；验证码率是变量 |

**多机提交**：每台机器独立 token；批量接口一次 ≤500；结果用 `callback_url` / SSE，不要千条长轮询。
**扩容**：Redis 队列 + `WALMART_DISTRIBUTED_LEASES=1`，API 机 `SERVE_WORKER=0`，采集机各自 10~16 HTTP worker。

## 5. 投产检查清单

1. 复制 `.env.example` 为 `.env`，设置强随机 `WALMART_API_TOKEN`。
2. 无 GPU/RDP 主机设 `WALMART_GATE_REQUIRE_GPU=0`（T2）。
3. `WALMART_HTTP_WORKERS=16`、`WALMART_SS_MAX_RELAYS=24`、`WALMART_CAPTCHA_SOLVE=0`。
4. 防火墙放行 8018；外机用 `http://<IP>:8018` + `X-Token`。
5. 启动后确认 `/health/ready` 200、`/api/walmart/proxies` 可用数 > 0。
6. 小批（1 店 1 页）验证后再放量；盯 `captcha_rate` 与 `/proxies/capacity`。

## 6. 外机调用

```bash
# 任意机器（Python 3.8+，零依赖）
python client.py collect 101078127 --server http://<服务器IP>:8018 --token <TOKEN> --max-pages 1
```

```powershell
Invoke-RestMethod -Method Get -Uri "http://<服务器IP>:8018/api/walmart/collect?store_url=101078127&max_pages=1&wait_seconds=600" -Headers @{ "X-Token" = "<TOKEN>" }
```

## 7. 任务类型（七模式）

所有模式共用 `POST /api/walmart/collect`（或 GET 快捷），用 `task_type` 区分，默认 `store`。
非 store 模式的结构化结果在 `result.data`；`store/search/category/lookup` 的商品也在 `result.products`。

| task_type | 必填参数 | 可选参数 | `result.data` |
|---|---|---|---|
| `store` | `store_url` | `mode/max_pages/...` | —（商品在 products） |
| `product` | `item_id` 或 `product_url` | — | `product`：富字段详情 |
| `search` | `keyword` | `sort/price_min/price_max/max_pages` | `kind/total/pages` |
| `category` | `category`（preset/URL/slug） | `max_pages` | `kind/total/pages` |
| `suggest` | `prefix_keyword` | `category_id` | `suggestions[]/prefix/count` |
| `related` | `item_id` 或 `product_url` | `related_kind` | `related`：FBT/similar/sponsored/…；HTTP 引擎拿不到模块时带 `degraded` 说明 |
| `lookup` | `items[]` | `engine` | `count/requested/errors[]`（明细在 `products[]`，不再重复一份；`price_value/currency` 已数值化） |

`category` preset：`bestsellers / deals / clearance / rollback / new_arrivals`（均已实测 200；完整类目路径或 `/cp/...` 直接用）。
`sort`：`best_match / price_low / price_high / rating_high / newest`。
`related_kind`：`all / frequently_bought_together / similar_items / sponsored`。
代理国家池：`country=US|DE|GB|any`（可选；默认按 `WALMART_COUNTRY_ROTATION` 三池轮询）。
调度细节见 `docs/SCHEDULING.md`（轮询/抖动/限次/段隔离）。

### 7.1 product 商品详情

```bash
curl -X POST "$BASE/api/walmart/collect" -H "X-Token: $TOKEN" -H "Content-Type: application/json" \
  -d '{"task_type":"product","item_id":"123456789","wait_seconds":120}'
```

`result.data.product` 关键字段：

| 字段 | 说明 |
|---|---|
| `identifiers` | `upc / gtin / ean / isbn / mpn`（跨平台比价匹配） |
| `badges` / `sales_velocity` | 徽章 + `{bought_recent, in_carts, window}`（"1000+ bought since yesterday"） |
| `fulfillment` / `fulfillment_type` | `1P`（自营）/ `WFS`（官仓）/ `3P`（自发货）+ `seller_badges` / `pro_seller` |
| `images` / `price` / `was_price` | 全量图片 / 现价 / 原价 |
| `variants` / `rating` / `review_count` | 变体 / 评分 / 评论数 |
| `description` / `highlights` / `specs` | 描述 / 要点 / 规格 |

### 7.2 search / category

```bash
curl -X POST "$BASE/api/walmart/collect" -H "X-Token: $TOKEN" -H "Content-Type: application/json" \
  -d '{"task_type":"search","keyword":"earbuds","sort":"price_low","max_pages":3}'
curl -X POST "$BASE/api/walmart/collect" -H "X-Token: $TOKEN" -H "Content-Type: application/json" \
  -d '{"task_type":"category","category":"bestsellers","max_pages":2}'
```

`products[]` 每条含 `sponsored: true/false`（来自 `isSponsoredFlag` / `sponsoredProduct`，实测一页 59 条中 19 条广告位）。

### 7.3 suggest 联想词

```bash
curl "$BASE/api/walmart/collect?task_type=suggest&prefix_keyword=ear&wait_seconds=60" -H "X-Token: $TOKEN"
# result.data.suggestions = ["earbuds", "ear plugs", ...]
```

### 7.4 related 关联推荐

```bash
# 默认 HTTP：只出 related_topics（快，~5s）
curl -X POST "$BASE/api/walmart/collect" -H "X-Token: $TOKEN" -H "Content-Type: application/json" \
  -d '{"task_type":"related","item_id":"123456789","related_kind":"all"}'

# 浏览器：真实渲染后抓 FBT / similar / sponsored / 看了又看（慢，~40-70s）
curl -X POST "$BASE/api/walmart/collect" -H "X-Token: $TOKEN" -H "Content-Type: application/json" \
  -d '{"task_type":"related","item_id":"123456789","engine":"browser","priority":90}'
# result.data.related = {frequently_bought_together, similar_items, sponsored, customers_also_viewed, people_also_searched, related_topics}
```

- HTTP 模式：`related_topics` 来自 `seoItemRelmData.relm`；商品位为空（athModule 只有追踪元数据）。
- 浏览器模式：渲染后从 DOM 提取，实测单个商品 3 FBT / 16 similar / 24 sponsored / 15 看了又看。
- `engine=browser` 的任务由浏览器 worker 认领（HTTP worker 不会抢），建议 `priority>=90` 优先排队。

### 7.5 lookup 批量轻量查价

```bash
curl -X POST "$BASE/api/walmart/collect" -H "X-Token: $TOKEN" -H "Content-Type: application/json" \
  -d '{"task_type":"lookup","items":["123456789","987654321"]}'
# result.data.items[] = {item_id, title, price, was_price, availability, fulfillment_type, seller_id, ...}
```

> 单任务内复用同一 SS 会话顺序刷；404 单项跳过不拖垮批量；风控类错误整任务换 IP 重试。
> `price_monitor` 是调度+存储业务层（底层调 lookup），见 [`BACKLOG.md`](BACKLOG.md)。

### 7.6 便利脚本

```bash
set WALMART_API_TOKEN=你的token
python scripts/test_submit.py --wait                                  # 默认 store
python scripts/test_submit.py --task-type product --targets 123456789 --wait
python scripts/test_submit.py --task-type lookup --targets 123456789 987654321 --wait --out r.json
```

> 七模式的真实页面 JSON 结构需小批样本校准后放量；解析器已按已知 `__NEXT_DATA__` 结构 + 递归兜底实现。
