# 沃尔玛采集测试脚本 · 使用规范

> 脚本：`scripts/test_submit.py`
> 作用：七种采集模式的小批验证 / dry-run / 结果汇总，支持人读表格与机读 JSON。

## 1. 运行前置

| 项目 | 说明 |
|---|---|
| 服务 | `python main.py serve`（默认 `127.0.0.1:8018`），脚本先查 `/health/ready`，不通直接退出 |
| 鉴权 | 本机 loopback 可不设；外机必须 `WALMART_API_TOKEN=...` |
| 环境变量 | `WALMART_API_BASE`（默认 `http://127.0.0.1:8018`）、`WALMART_API_TOKEN` |
| 依赖 | `requests`（项目 venv 已带） |

通用模板：

```bash
python scripts/test_submit.py --task-type <模式> --targets <目标...> [通用开关] [--wait]
```

## 2. 模式速查（用处 · 构造命令 · 回参）

| 模式 | 用处 | 目标格式 | 典型命令 | 回参关键字段（`result` 内） |
|---|---|---|---|---|
| `store` | 店铺商品列表（分页） | seller_id 或店铺 URL | `--task-type store --targets 101078127 --max-pages 1` | `products[]`；`data` 无（商品即 products） |
| `product` | 商品详情富字段 | item_id 或 `/ip/` 链接 | `--task-type product --targets 2175060465` | `data.product`：identifiers/badges/price/images/variants/specs/fulfillment |
| `search` | 关键词搜索 | 关键词 | `--task-type search --targets "office chair" --max-pages 2 --sort price_low` | `products[]`；`data.total/pages` |
| `category` | 类目/榜单 | preset、路径或 slug | `--task-type category --targets bestsellers --max-pages 1` | `products[]`；`data.total/pages` |
| `suggest` | 搜索联想词 | 前缀 | `--task-type suggest --targets "air fry"` | `data.suggestions[]/prefix/count`（products 为空） |
| `related` | 关联主题/商品位 | item_id | `--task-type related --targets 2175060465 [--engine browser]` | HTTP：`data.related.related_topics[]`；browser：FBT/similar/sponsored/看了又看 |
| `lookup` | 批量查价/库存 | 逗号分隔 item_id | `--task-type lookup --targets "2175060465,106259311"` | `data.items[]`：price/availability/seller/fulfillment_type |
| `all` | 七模式冒烟 | 无需 targets | `--task-type all --wait` | 8 个任务汇总（每模式 1~2 条真实目标） |

`category` preset：`bestsellers / deals / clearance / rollback / new_arrivals`
`search` sort：`best_match / price_low / price_high / rating_high / newest`

## 3. 通用开关

| 开关 | 默认 | 说明 |
|---|---|---|
| `--targets` | 各模式内置真实目标 | 空格分隔多个；lookup 用逗号拼接一个字符串 |
| `--ids-file` | — | 一行一个目标，优先于 `--targets` |
| `--engine` | 服务默认（auto） | `auto / http / browser` |
| `--max-pages` | 服务默认（store 全量、list 10） | 小批验证建议 `1` |
| `--sort` | best_match | search 排序 |
| `--country` | 轮询 | `US / DE / GB / any` |
| `--force` | false | 跳过缓存/去重，强制新任务 |
| `--validate` | false | 只走 `/collect/validate`，不建任务 |
| `--wait` | false | 提交后轮询到终态 |
| `--poll-interval` | 3 | 轮询间隔秒 |
| `--timeout` | 300 | 等待总上限秒，超时退出码 3 |
| `--format` | table | `table` 人读 / `json` 机读（stdout 只输出 JSON） |
| `--out` | — | 另存结果 JSON 文件 |
| `--base` / `--token` | 环境变量 | 覆盖服务地址/鉴权 |

## 4. 回参格式

### 4.1 提交任务 `POST /api/walmart/collect` → 202

```json
{
  "task_id": 982,
  "seller_id": "",
  "reused": false,
  "cached": false,
  "status_url": ""
}
```

### 4.2 任务详情 `GET /api/walmart/tasks/{id}`

| 字段 | 说明 |
|---|---|
| `id` / `status` | 任务号；`pending/running/success/failed/cancelled/dead` |
| `task_type` | 在 `params.task_type` |
| `product_count` | 商品数（suggest/related 为 0，看 `result.data`） |
| `partial` / `missing_pages` / `empty_store` | 部分成功 / 缺页 / 空店 |
| `retry_count` / `attempts` | 重试情况 |
| `error_code` / `error_msg` | 失败原因（如 `INVALID_INPUT`、`CAPTCHA_FAILED`） |
| `result.products[]` | 商品列表（store/search/category/lookup 含） |
| `result.data` | 模式专属载荷（product→`product`；suggest→`suggestions`；related→`related`；lookup→`items`；list→`kind/total/pages`） |
| `result.quality` | `{level: ok/warn/bad, score, flags[]}` |

### 4.3 dry-run `POST /api/walmart/collect/validate`

```json
{
  "ok": true,
  "task_type": "product",
  "store": {"input": "2175060465", "seller_id": "", "normalized_url": "2175060465"},
  "errors": [],
  "warnings": [],
  "duplicate": {"active_task_id": null, "cached_task_id": 983},
  "estimate": {"engine": "auto", "pages": 1, "seconds": 10}
}
```

### 4.4 脚本 `--format table` 输出

```
[PREFLIGHT] ready=True db=True workers=18 proxies=817
[INFO] API=http://127.0.0.1:8018 jobs=2 validate=False format=table
  [982] product:2175060465
  [983] product:106259311
[OK] 提交 2/2
  [   982] success  products=1      5.7s q=ok
  [   983] success  products=1      6.7s q=ok

[SUMMARY]
  total=2 success=2 failed=0 unfinished=0
```

### 4.5 脚本 `--format json` 输出（stdout 仅 JSON，进度在 stderr）

```json
{
  "ok": true,
  "api": "http://127.0.0.1:8018",
  "mode": "wait",
  "preflight": {"ok": true, "checks": {"db": true, "workers_alive": 18, "proxies_available": 817}},
  "summary": {"total": 2, "success": 2, "failed": 0, "unfinished": 0},
  "jobs": [
    {"label": "product:2175060465", "task_id": 982, "status": "success",
     "products": 1, "elapsed_seconds": 5.7,
     "quality": {"level": "ok", "score": 100, "flags": []},
     "error_code": null, "error_msg": null}
  ]
}
```

`mode`：`validate` / `submit` / `wait`。`--validate` 时 `jobs` 为校验条目（`label/ok/errors/warnings/estimate/duplicate`）。

## 5. 退出码

| 码 | 含义 |
|---|---|
| 0 | 全部成功（validate 模式=全部输入合法） |
| 1 | 预检失败 / 提交失败 / 无目标 |
| 2 | 存在失败任务或非法输入 |
| 3 | 等待超时（可加大 `--timeout` 或查 `--out` 里的未完任务） |
| 130 | Ctrl+C |

## 6. 常用场景

```bash
# 上线前自检：只校验，不产生采集请求
python scripts/test_submit.py --task-type all --validate

# 七模式小批（8 任务，约 20s）
python scripts/test_submit.py --task-type all --wait

# 指定商品 + 德国池 + 强制重抓
python scripts/test_submit.py --task-type product --targets 2175060465 --country DE --force --wait

# 批量查价（一次任务 5 个 ID）
python scripts/test_submit.py --task-type lookup --targets "2175060465,106259311,16136959475" --wait

# 机读：给远程程序用
python scripts/test_submit.py --task-type all --wait --format json > run.json
```

## 7. 排错

| 现象 | 原因 | 处理 |
|---|---|---|
| `PREFLIGHT FAILED` | 8018 未起 / 地址错 | 确认 `serve_detached.ps1` 已拉起、`/health/ready` 200 |
| `HTTP 401` | 外机未带 token | 设 `WALMART_API_TOKEN`，与 `WALMART_API_TOKEN` 环境变量一致 |
| `HTTP 400 invalid ...` | 目标格式不匹配模式 | 按第 2 节的目标格式传参 |
| 任务 `INVALID_INPUT` | 商品/店铺不存在（404） | 换有效 ID；该失败不重试、不罚代理 |
| `related` 商品位为空 | FBT/similar/sponsored 是延迟个性化 | 用 `related_topics`，或单独 `engine=browser` |
| `cached=...` | 命中近期结果 | 需要新数据加 `--force` |
| 超时退出 3 | `--timeout` 太短 | 加大超时，或先看 `--out` 里未完成任务 |
