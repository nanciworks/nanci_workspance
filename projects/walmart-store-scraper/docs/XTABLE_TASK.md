# 沃尔玛店铺图片下载池（xtable 提交入口）

## 分享链接

http://xtable.cc:9090/share/walmart-store-image-pool

销售打开即用：**只填 seller_id，结果自动写回同一行**。

- **批量导入**：下载导入模板 → `店铺ID (seller_id)` 列填店铺 ID → 上传
- **下载**：`成功` 行的「下载」列是 Excel 超链接，点击直接下载整店图片链接
- 新增行默认排最上；同店短时间重复提交自动跳过

## 表结构（`all_walmart_shop_image_task`，库 `yingdao`）

| 字段 | 说明 | 销售可见 |
|---|---|---|
| `id` | 编号 | 是 |
| `seller_id` | 店铺 ID，销售填 | 是 |
| `status` | 待处理 / 采集中 / 成功 / 失败 / 跳过 | 是 |
| `product_count` | 商品数 | 是 |
| `image_count` | 图片数 | 是 |
| `download_url` | **Excel 下载链接**（成功行自动生成） | 是 |
| `create_time` | 提交时间 | 是 |
| `error_message` | 备注（失败原因 / 跳过说明） | 是 |
| `image_urls` | 整店链接留档 | 否（内部） |
| `retry_count` / `last_update_date` | 内部 | 否 |

Excel 内容（竖向）：`店铺id / 序号 / 图片链接`，一行一条链接，方便直接往下用。
页面「下载」列显示蓝色店铺 ID（超链接），点击下载 `沃尔玛<店铺ID>.xlsx`。
（超链接由 `t_xtable_field.data_format = http://files.hitb.pro:20008/d/{seller_id}` 生成，单元格本身只存 seller_id。）

> 为什么不用"图片链接1/2/3..."或单元格塞全部链接：Excel 单格上限 32767 字符，几百条链接就超限，
> 平台导出会整个报错。改成"文件下载链接"后，导出选择和页面都不再受长度限制。

## 下载文件服务

- 单个下载：任务行「下载」列（蓝色店铺 ID）→ `沃尔玛<店铺ID>.xlsx`
- **管理页**：http://files.hitb.pro:20008/walmart-store-image-pool/share （根路径自动跳转）
  搜索店铺ID / 批量导入 Excel / 打包下载所选 / 分页 / 删除 / 重新获取
- 打包接口：`/zip?ids=103208888,102839663`
- 生成目录：`data/exports/{seller_id}.xlsx`
- 下载文件名：`沃尔玛<seller_id>.xlsx`（Content-Disposition 指定）
- 本地服务：`run-exports-server.bat`（`scripts/serve_exports.py`，只读、禁目录列表）
- frp 配置：`frp-tunnel/frp/frpc.toml` 中 `walmart-files` 代理

管理页接口：
- `GET  /api/rows?q=&page=&size=` 行数据
- `POST /api/import` 上传 xlsx（表头含 `seller_id`）
- `POST /api/delete` 删除行 + 明细 + 文件
- `POST /api/refetch` 重新获取（置待处理 + `force_rerun=1`，桥接跳过去重窗口重采）

> 平台分享页的「导出选择」是 xtable 前端固定逻辑，只能导出表格行数据，无法触发文件下载；
> 批量拿 Excel 走下载页。

三个后台件：
1. `main.py serve`（采集 API，8018）
2. `run-xtable-bridge.bat`（任务桥接，轮询→采集→写回）
3. `run-exports-server.bat`（Excel 下载，8021）

## 桥接程序

```powershell
python main.py xtable-bridge          # 常驻（run-xtable-bridge.bat 无窗口启动）
python main.py xtable-bridge --once   # 只处理一个（测试）
```

流程：`待处理` → 原子认领 `采集中` → 提交采集 → 轮询结果 →
写回计数/`image_urls`/`download_url`，并生成 Excel。失败自动重排（`retry_count < 3`），**重试改用真实浏览器引擎**绕开 robot wall；
认领超 60 分钟无心跳自动回收。

并发：桥接默认 **4 个任务同时跑**（`XTABLE_CONCURRENCY`）。服务端 `.env` 已配
`WALMART_HTTP_WORKERS=16` + `WALMART_API_WORKERS=2`。

| 环境变量 | 默认 | 说明 |
|---|---|---|
| `WALMART_API_BASE` | `http://127.0.0.1:8018` | 采集服务地址 |
| `WALMART_API_TOKEN` | 空 | 采集服务 token（同机可空） |
| `XTABLE_FILES_BASE` | `http://files.hitb.pro:20008` | Excel 下载地址前缀 |
| `XTABLE_POLL_SECONDS` | 5 | 空闲轮询间隔 |
| `XTABLE_MAX_RETRY` | 3 | 失败重试上限 |
| `XTABLE_STALE_MINUTES` | 60 | 认领超时回收分钟数 |
| `XTABLE_TASK_TIMEOUT_MINUTES` | 120 | 单任务等待上限 |
| `XTABLE_DUP_WINDOW_MINUTES` | 60 | 同店重复提交去重窗口（窗口外=重新采集） |
| `XTABLE_CONCURRENCY` | 4 | 桥接并发任务数（对齐采集服务的 HTTP worker 数） |
| `XTABLE_MAX_PAGES` | 5 | 单店最多采集页数（新提交与重新获取一致） |
| `XTABLE_DB_CONFIG` | `config/yingdao_db.json` | 数据库配置路径 |

## 去重规则

不做同店去重：每次新提交都会采集，各自成行、各自结果（Excel 文件按店铺保存为最新一份）。
同店并发提交由采集服务自然键去重兜底（返回同一个任务）。

## 初始化 / 重建

```powershell
python scripts/xtable_setup.py
```

幂等：建表 → 注册 `t_xtable` / `t_xtable_field` → 刷新任务分享（固定链接）。
明细表 `all_walmart_store_image_link` 仅内部留档，不对分享。

## 注意

新表 `/apijson/*` 在 xtable Java 服务重启前返回 `metadata cannot found`（启动时缓存表元数据）；
分享页与 `/api/records` 直查库不受影响。
