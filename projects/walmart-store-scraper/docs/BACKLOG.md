# 备用清单（BACKLOG）

> 已实现：`store / product / search / category / suggest / related / lookup` 七种 task_type。
> 下列为**记录备用**项，等需要时再实现；每项含价值 / 参数 / 产出 / 依赖 / 风控强度。

## P1 — 高价值，近期可做

### reviews 评论采集
- **价值**：差评痛点 / 关键词 / 评分分布，选品与 Listing 优化必备。
- **参数**：`item_id`、`max_pages`、`rating`（按星级过滤）、`sort`（recent/helpful）。
- **产出**：`data.reviews[]`（文本/评分/日期/verified/helpful/变体）+ 评分分布。
- **依赖**：product 解析底座；评论分页接口或详情页评论模块。
- **风控**：中（评论接口反爬强于联想词，弱于搜索）；需独立基线。

### price_monitor 价格监控（调度 + 存储业务层）
- **价值**：价格历史 / 降价告警 / Buybox 变化。**不是独立爬虫**，底层高频调 `lookup`/`product`。
- **参数**：`item_ids`/`store`、`interval`、`threshold`（变化阈值）、`callback_url`。
- **产出**：`price_history` 表 + 变化告警 webhook。
- **依赖**：`lookup` 引擎 + 调度器（定时任务）+ `price_history` 表。
- **风控**：取决于底层 lookup 频率；需每 IP 节奏与冷却保护。

### seller 卖家档案
- **价值**：卖家评分 / 反馈 / 政策 / 商品数 / 主营类目，竞品情报。
- **参数**：`seller_id`。
- **产出**：`data.seller`（评分/反馈数/政策/主营/Pro Seller）。
- **依赖**：seller 页解析。
- **风控**：低-中。

### related 商品位增强（FBT / similar / sponsored）——已实现
- **状态（2026-11-13）**：`task_type=related` + `engine=browser` 已可用：真实渲染后从 DOM 提取
  `frequently_bought_together / similar_items / sponsored / customers_also_viewed`。
- **成本**：单任务约 40~70s，由浏览器 worker 认领（HTTP worker 不抢），建议 `priority>=90`。
- **默认**：不指定 engine 仍走 HTTP（只出 `related_topics`，约 5s），批量场景不受影响。

## P2 — 中价值，按需

### compare 竞品比价
- **价值**：同 item 多卖家 / Buybox 归属 / 价格配送对比。
- **参数**：`item_id`。
- **产出**：`data.offers[]`（卖家/价格/履约/配送/Buybox 标记）。
- **依赖**：product 详情页 offer 列表解析。
- **风控**：中。

### variants / availability 变体与配送库存
- **价值**：变体全量（颜色/尺寸/各价）+ 按 zip 配送时效 / 库存。
- **参数**：`item_id`、`zip`。
- **产出**：`data.variants[]` + `data.availability`（按 zip）。
- **依赖**：product 变体解析（已有基础）+ 配送查询接口。
- **风控**：中（配送接口可能需地址上下文）。

### brand 品牌页
- **价值**：品牌商品聚合 / 品牌情报。
- **参数**：`brand_url` 或 `brand`。
- **产出**：品牌商品列表。
- **依赖**：list 引擎（复用 search/category）。
- **风控**：低-中。

## P3 — 拓展

### SEO / WMC 广告词库（Walmart Connect）
- **价值**：Listing 埋词 / Sponsored 拓词 / 蓝海利基发现。
- **参数**：`keyword`/`item_id`/`category`。
- **产出**：联想词 + 关联搜索 + 广告位竞品（suggest/related 已覆盖部分）。
- **依赖**：suggest/related + 广告位深度解析。
- **风控**：低（联想词）/ 中（广告位）。

### 跨平台编码匹配（UPC → ASIN/eBay/Target）
- **价值**：套利比价。product 已提取 UPC/GTIN/EAN/ISBN/MPN，匹配逻辑属业务层。
- **依赖**：外部平台 API / 编码库（非沃尔玛采集）。

## 基础设施待办（与模式无关）

- **api_calls 用量表**：每次请求落库（endpoint/client/token 指纹/耗时/状态）+ `/usage` 统计。
- **质量落库成列**：`quality_level/score` 列 + 索引，异常列表免读结果文件。
- **增量任务列表**：`GET /tasks?updated_after=<epoch>`。
- **文件结果 TTL 清理**：`file` 后端结果定期清理（Redis 已有 TTL）。
- **多 token / 配额**：每机独立 token + 每 token 配额。
- **验证码率指标 + 自动降速熔断**：Prometheus `captcha_rate`，滚动 >5% 自动降认领速率。
- **真实样本校准**：已完成 product/search/category/lookup/suggest/related_topics 六类（2026-11-13，10 商品 + 混合 30 任务）；仅 related 商品位依赖浏览器链路，见 P1「related 商品位增强」。
