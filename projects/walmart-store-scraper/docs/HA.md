# 多机 / 高可用部署（P3）

适用：QPS 需要超过单机、或不能接受单点故障。单机 `sqlite + file` 模式继续可用，
多机必须切到 **Redis 共享队列 + 分布式租约**。

## 1. 架构

```
                 ┌──────────── 负载均衡 (nginx/Caddy/LB) ────────────┐
                 │  health check: GET /health/ready                  │
                 └───────────┬───────────────────────┬───────────────┘
                             │                       │
                    ┌────────▼────────┐     ┌────────▼────────┐
                    │ 节点 A :8018     │     │ 节点 B :8018     │
                    │ API + workers    │     │ API + workers    │
                    │ IP 段 A          │     │ IP 段 B          │
                    └────────┬────────┘     └────────┬────────┘
                             │                       │
                    ┌────────▼───────────────────────▼────────┐
                    │ Redis：任务队列 / 事件 / 结果 / IP 租约    │
                    └──────────────────────────────────────────┘
```

- API 无状态：任务、租约、事件、结果都在 Redis，任一节点可接任意请求。
- 节点宕机：租约到期后由 reaper 回收任务并重新入队；worker 心跳缺失也会被回收。
- 长轮询 `wait_seconds` 可跨节点（任务状态在 Redis）。

## 2. 每个节点的配置

```ini
WALMART_QUEUE_BACKEND=redis
WALMART_REDIS_URL=redis://<redis-host>:6379/0
WALMART_DISTRIBUTED_LEASES=1
WALMART_RESULT_BACKEND=redis
WALMART_API_TOKEN=<所有节点一致>
WALMART_HTTP_WORKERS=16
WALMART_API_WORKERS=2
WALMART_GATE_REQUIRE_GPU=0
WALMART_IP_REUSE_INTERVAL_SECONDS=45
WALMART_PROXY_COUNTRIES=US,DE,GB
WALMART_COUNTRY_ROTATION=US,DE,GB
```

Redis 起步配置见 `deploy/docker-compose.redis.yml`（AOF 持久化 + noeviction）。

## 3. 关键约束：IP 段**按节点切分**（强烈建议）

同一 IP 在不同节点上会各自生成 persona（`data/ip_identities.json` 是节点本地文件），
如果两台机器轮流使用同一 IP，会出现"同 IP 两套设备指纹"的矛盾。

做法：把代理池按段分给节点，节点只加载自己的段：

- 节点 A：`config/all_ips.txt` 只保留 104.195.* / 104.221.131-142.*
- 节点 B：另一部分段 + DE/GB 池

或用请求参数 `segment` / `exclude_ips` 把任务定向到对应节点（LB 按参数分流）。
分布式租约保证"同一 IP 同时只被一台使用"，但不保证"历史 persona 跨机一致"。

## 4. 负载均衡

```nginx
upstream walmart_api {
    server 10.0.0.11:8018 max_fails=2 fail_timeout=10s;
    server 10.0.0.12:8018 max_fails=2 fail_timeout=10s;
    keepalive 32;
}
server {
    listen 443 ssl http2;
    location /health/ready { proxy_pass http://walmart_api; access_log off; }
    location /api/ {
        proxy_http_version 1.1;
        proxy_set_header Connection "";
        proxy_set_header X-Real-IP $remote_addr;
        proxy_set_header X-Forwarded-For $remote_addr;
        proxy_read_timeout 120s;
        proxy_pass http://walmart_api;
    }
    location /admin { return 403; }
}
```

- `/health/ready` 检查 DB（Redis）、worker、可用 IP；节点异常时 LB 摘除。
- 不要做会话粘滞（API 无状态）；长轮询由任意节点处理。
- 代理后每个节点都要 `WALMART_TRUST_PROXY=1`（见 `docs/DEPLOY_PROXY.md`）。

## 5. 故障语义

| 事件 | 行为 |
|---|---|
| 节点进程崩溃 | 心跳缺失 → 租约到期 → 任务回到 Redis 队列，由其他节点认领 |
| Redis 短暂不可用 | 认领/写入失败 → 任务不丢（已提交的仍在队列）；节点 `/health/ready` 失败被 LB 摘除 |
| 单 IP 封禁 | 冷却状态写 Redis（分布式租约开启时共享），其他节点同样跳过 |
| 结果写入 | `WALMART_RESULT_BACKEND=redis` 时结果在 Redis，任意节点可读 |

## 6. 扩容与容量

- 单节点（16 HTTP worker）实测 ~3300/h；加节点近似线性（受出口 IP、目标限流约束）。
- 817 IP / 45s 复用 + 8 次/10min 限次，IP 侧理论上限远高于 3 节点 × 16 worker。
- 先扩 worker，再扩节点；节点数 ≥ 2 时务必切 Redis 后端。

## 7. 验证

```bash
# 分布式租约/认领/回队（离线）
pytest tests/test_proxy_leases.py tests/test_task_db_contract.py -q

# 两节点联调
curl -s http://10.0.0.11:8018/health/ready
curl -s http://10.0.0.12:8018/health/ready
curl -s -H "X-Token: $WALMART_API_TOKEN" https://walmart-api.example.com/api/walmart/tasks
```
