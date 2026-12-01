# 调度架构（多国 IP 池 · 轮询分配 · 抖动限频）

> 目标：817 个美国/德国/英国出口稳定分摊任务，避免同一 IP 短时间高频访问，
> 同时保持沃尔玛真实页面可采。本文只描述实现事实与调优口径，不含压测结论。

## 1. 池结构

| 国家 | 文件 | IP 数 | 段（/24） |
|---|---|---|---|
| US | `config/all_ips.txt` | 243 | 20 |
| DE | `config/all_ips_de.txt` | 363 | 3 |
| GB | `config/all_ips_gb.txt` | 211 | 1 |
| 合计 | 由 `WALMART_PROXY_COUNTRIES` 过滤 | **817** | 24 |

- 加载时每个 URI 打上 `country` 标签（`SSProxyInfo.country`），全部进入同一个 `SSProxyManager`。
- 段 = IP 前三段（`x.y.z`）；段级熔断/隔离按段生效。

## 2. 分配流程（每次取 IP）

```
任务参数 country?
   ├─ 指定 US/DE/GB → 只在该国池中选
   └─ 未指定/any    → 按 WALMART_COUNTRY_ROTATION 轮询取一个国家
                        例：US,DE,GB → US→DE→GB→US…
                        权重：US,US,DE,GB → 50% US / 25% DE / 25% GB
        ↓
国家内过滤：冷却中、被他人租借、L3 冻结 persona、段熔断/段隔离、exclude_ips
        ↓
策略选择（WALMART_PROXY_STRATEGY）
   random       新鲜 IP 优先，其次失败少的
   round_robin  按加载顺序轮询
   score        成功率/失败数打分取最高
   on_fail      固定顺序，失败后换（默认）
        ↓
频控过滤：
   · 复用间隔：now - last_used ≥ 45s × (1 + 0.3×hash(ip,last_used))
   · 滑动窗口：最近 10 分钟内任务数 < 8
        ↓
独占租借（holder=worker 实例），按需启动本地 SS 中继（127.0.0.1:208xx）
```

- 国家轮询对所有策略生效：`random` = 国别内随机，`round_robin` = 国别内轮询，`score` = 国别内择优。
- 某国全忙时自动回退到全池（不会因单国冷却导致 worker 饿死）。
- `country` 参数（POST/GET 都支持）优先级最高，用于定向验证或客户指定出口国家。

## 3. 每 IP 频控（防短时高频）

| 机制 | 默认 | 说明 |
|---|---|---|
| 复用间隔 | 45s | 同一 IP 两次任务的最小间隔；换 IP 不等待 |
| 抖动 | 0–30% | 间隔 = 45s × (1+0.3×hash)，同一状态结果稳定，避免固定节律 |
| 滑动窗口限次 | 8 次 / 10min | 达上限的 IP 暂时跳过，窗口过期自动恢复 |
| 任务内翻页 | 对数正态 | `core/pacing.py`，CV≈0.59；L0 降速时乘 slow_factor |
| 粘滞上限 | 5 任务 / 30min | 同一 worker 连续复用同一 IP 的上限；超限换 IP |

以上参数：`WALMART_IP_REUSE_INTERVAL_SECONDS`、`WALMART_IP_REUSE_JITTER_RATIO`、
`WALMART_IP_RATE_WINDOW_SECONDS`、`WALMART_IP_RATE_MAX_TASKS`。

## 4. 国家 persona（身份一致性）

| 国家 | locale | languages | 默认时区 |
|---|---|---|---|
| US | en-US | en-US, en | America/Los_Angeles（GeoIP 优先） |
| GB | en-GB | en-GB, en | Europe/London |
| DE | de-DE | de-DE, en | Europe/Berlin |

- persona 首次创建时写入 `data/ip_identities.json`，之后该 IP 固定不变。
- HTTP 引擎 `Accept-Language` 跟随 persona locale（US `en-US,en;q=0.9`，DE `de-DE,de;q=0.9,en;q=0.8`）。
- 浏览器指纹（UA/时区/语言/seed/curl 档位）同样按 persona 注入，TLS 与 UA 同源。

## 5. 失效与恢复

| 事件 | 处理 |
|---|---|
| 验证码 | IP 冷却 2h（零尝试，不求解），任务换 IP 重试 |
| 段内验证码 ≥4 次/15min | 整段隔离 30min（成功不清零，覆盖热点段） |
| **全局验证码率 ≥5% / ≥10%** | **L1/L2 认领前降速（1.5s / 5s，±20% 抖动）** |
| 连接失败 | 冷却 10min |
| 段连续失败 ≥5 次 | 段熔断 10min |
| 冷却到期 | 冷却探针单请求验证，干净即解封（默认 20 次/小时） |
| 进程重启 | `data/proxy_state.json` 恢复冷却状态（243/817 全量持久化） |

### 5.1 全局验证码率熔断（实现细节）

- 统计：最近 `WALMART_CAPTCHA_BRAKE_WINDOW_SECONDS`（默认 600s）内完成的尝试数 vs
  `report_fail_captcha` 次数；样本 < `MIN_SAMPLES`（20）不触发。
- 分级：`rate ≥ 5%` → L1（每次认领前等 1.5s）；`rate ≥ 10%` → L2（等 5s）。
- 只降速、不停摆：不改冷却/隔离/重试逻辑，避免队列堆积与激进误判。
- 恢复：速率回落到 5% 以下且持续 `RECOVER_SECONDS`（300s），逐级回落。
- 可观测：`GET /api/walmart/proxies/capacity` → `captcha_brake`
  `{level, samples, captchas, rate, window_seconds, warn_rate, critical_rate}`。
- 层级关系：全局速率（本层）→ 段隔离 → 单 IP 冷却，先软后硬。
- 调参建议：先调 `WARN/CRITICAL_RATE` 与延迟；不要直接放宽 IP 冷却。

## 6. 调优口径

- **吞吐不足**：优先加 `WALMART_HTTP_WORKERS`，其次把权重回到 US（`WALMART_COUNTRY_ROTATION=US,US,DE,GB`）。
- **验证码率上升**：先升复用间隔（45→60），再考虑降 worker；不要直接放宽冷却。
- **某国整体变脏**：`WALMART_PROXY_COUNTRIES=US` 临时剔除，或调小该国的 rotation 权重。
- **单段异常**：段隔离/熔断自动生效；必要时 `python main.py ladder` 查看冻结 persona。
