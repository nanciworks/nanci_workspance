# 长期运行手册（2026-11-30）

## 1. 链路

```
前端页面 8021 (/walmart-store-image-pool/share)
   │  导入/新增/重新获取 → MySQL all_walmart_shop_image_task（待处理）
   ▼
xtable_bridge（轮询 + 唤醒事件）
   │  POST /api/walmart/collect
   ▼
API 8018（FastAPI + 18 个 worker 线程：16 HTTP + 2 浏览器）
   │  认领 → 采集 → 结果写 data/results、data/exports
   ▼
桥接写回 MySQL（成功/失败 + 图片链接）→ 页面 /d/<seller_id> 下载
```

外网：`frpc` 把本机 8018/8021 映射到 `walmart.hitb.pro:20008` / `files.hitb.pro:20008`。

## 2. “长时间没任务，来任务立刻跑”是怎么做到的

三层，缺一不可：

1. **线程唤醒（毫秒级）**：任务入库后 `server._signal_workers()` → `worker.wake_workers()`，
   打断 worker 的空闲等待。worker 连续空转时会把轮询从 3s 逐步退到 15s，
   所以长期空闲几乎不查库，但唤醒是即时的。
2. **桥接唤醒（毫秒级）**：8021 页面提交/导入/重新获取后 set Windows 命名事件
   `Local\WalmartPoolXtableWake`，桥接 4 个 worker 立即醒来认领，不必等满 5s。
3. **轮询兜底**：直接往 MySQL 写行的外部来源、跨进程/跨机任务，仍靠
   `XTABLE_POLL_SECONDS`（默认 5s）和 worker 轮询（≤15s）捡起来。

实测：空闲 45s 后提交，任务 0.6s 内被认领；页面新增店铺到桥接提交 <1s。

## 3. 自愈拓扑

| 层 | 守护者 | 频率 | 行为 |
|---|---|---|---|
| API 进程 | `scripts/autostart_api.ps1`（任务 WalmartPool-API） | 常驻循环 | 8018 没监听就拉起；进程退出 10s 后重启 |
| frpc | `scripts/autostart_frp.ps1`（任务 WalmartPool-FRP） | 常驻循环 | 进程消失即重启 |
| 全局健康 | `scripts/watchdog.py`（任务 WalmartPoolWatchdog） | 每 10 分钟 | 补缺、收敛重复进程、frp 端口连通性、日志/心跳检查 |
| 周维护 | `scripts/maintenance.py`（任务 WalmartPoolMaintenance） | 每周日 04:00 | 队列空闲才重启 API（清重定向日志/回收内存），两个库 WAL checkpoint |

单实例保护：

- `scripts/serve_exports.py`：命名互斥体 + `SO_EXCLUSIVEADDRUSE`，重复启动直接退出，
  不会再出现同一端口 13 个监听（历史事故）。
- `xtable_bridge.py`：命名互斥体 + 文件锁双层，启动竞态也只留一个。
- 注意：venv 的 `python.exe/pythonw.exe` 是 trampoline，一个逻辑进程会显示为
  父(4MB)+子(40MB) 两行 command line，`watchdog.list_procs()` 已按父子关系去重。

## 4. 日志与磁盘

| 文件 | 轮转 |
|---|---|
| `logs/api_stdout.log` / `api_stderr.log` | API 重启时重建；>20MB 先改名 `.1` |
| `logs/walmart_store.log` | 代码内 RotatingFileHandler（10MB×5） |
| `logs/xtable_bridge.log` | 5MB×2 |
| `logs/serve_exports.log` | 5MB×1 |
| `logs/watchdog.log` / `maintenance.log` | 5MB / 2MB 改名 `.1` |
| `data/*.db-wal` | 每周 checkpoint(TRUNCATE)，平时 SQLite 自动复用 |

## 5. 长期运行的硬约束

1. **保持 Administrator 会话处于登录状态**。浏览器引擎是有头 Chrome，注销后
   （不是断开 RDP）进程会一起退出，只能等下次登录触发 ONLOGON 任务。
   RDP 请用“断开连接”，不要“注销”。
2. 已关闭 AC 睡眠/休眠/硬盘休眠（`powercfg -change ...`），机器不会因为空闲挂起。
3. 已设置 `NoAutoRebootWithLoggedOnUsers=1`，Windows Update 在有用户登录时不会自动重启。
   真要重启，重启后需要登录一次才会拉起全部服务。
4. **浏览器引擎在本机不可用**：RDP/无 GPU 会话被 stealth gate 判定
   `software_renderer` 直接失败。任务请保持 `engine=auto`（走 HTTP）。
   桥接的重试引擎默认 `auto`；有 GPU 的机器可设 `XTABLE_RETRY_ENGINE=browser`。

## 6. 常用命令

```bat
:: 全量自检
.venv\Scripts\python.exe scripts\watchdog.py

:: 看状态
curl http://127.0.0.1:8018/health/ready
curl "http://127.0.0.1:8021/api/rows?page=1&size=5"

:: 端口占用（应各只有 1 个 PID）
netstat -ano -p TCP | findstr ":8018 :8021"

:: 手工重启 API（自愈脚本 60s 内会拉起）
taskkill /F /PID <8018 的 PID>
```

## 7. 关键环境变量（.env）

| 变量 | 默认 | 说明 |
|---|---|---|
| `WALMART_HTTP_WORKERS` | 16 | HTTP worker 数 |
| `WALMART_WORKER_POLL_INTERVAL` | 3 | 空闲轮询起点（有唤醒，不影响响应速度） |
| `XTABLE_POLL_SECONDS` | 5 | 桥接兜底轮询 |
| `XTABLE_RETRY_ENGINE` | auto | 失败重试引擎；本机保持 auto |
| `XTABLE_CONCURRENCY` | 4 | 桥接并发 |
| `XTABLE_MAX_PAGES` | 5 | 单店页数上限，5 页≈200 件（`run-xtable-bridge.bat` 里显式固定） |

> `XTABLE_*` 是 OS 环境变量，不是 `.env`；默认值写在 `run-xtable-bridge.bat`，
> 外部系统变量存在时以系统值为准。

## 8. 结果约定

- 采集成功：状态「成功」，写入商品数/图片数，Excel 按店铺覆盖为最新。
- **真空店**（页面明确返回 “there are no results in this store”）：状态仍为「成功」，
  商品数 0，备注列显示 **“店铺无产品”**，与普通成功区分；重新采集成功后会清空该备注。
- 输入类错误（店铺不存在/参数非法）：直接「失败」，备注保留错误信息，不再重试 3 次。
