# 反向代理部署（P1）

目标：外部只经 HTTPS 访问 API，服务端口不直接暴露，并保证代理后鉴权不被绕过。

## 1. 架构

```
客户端 ──HTTPS──> Caddy/nginx :443 ──HTTP──> 127.0.0.1:8018 (uvicorn)
                                   │
                                   └─ X-Forwarded-For / X-Real-IP
```

## 2. 应用侧配置（必须）

```ini
WALMART_API_HOST=127.0.0.1      # 只让本机代理访问，不直接暴露 8018
WALMART_TRUST_PROXY=1           # 带转发头的请求一律按非本地处理（强制 token）
WALMART_API_TOKEN=<长随机串>     # 外机调用必须携带 X-Token
```

> 为什么需要 `WALMART_TRUST_PROXY=1`：
> 反代把外部请求转发到 `127.0.0.1`，应用默认把 loopback 视为可信。
> 开启后，只要出现 `X-Forwarded-For` / `X-Real-IP` / `CF-Connecting-IP`，
> 就按非本地请求校验 token，避免"反代把外部请求变成 loopback"绕过鉴权。
> 代理必须**覆盖**而不是透传客户端自带的转发头（nginx 用 `proxy_set_header X-Forwarded-For $remote_addr`）。

## 3. 代理配置

- Caddy：`deploy/Caddyfile`（自动 HTTPS、健康检查、屏蔽 /admin）
- nginx：`deploy/nginx.conf`（HTTPS、限流 60r/m、屏蔽 /admin、覆盖转发头）

启动示例：

```bash
caddy run --config deploy/Caddyfile
# 或
nginx -c deploy/nginx.conf
```

## 4. 验证

```bash
# 1) 直连 loopback 仍可用（不带 token）
curl -s http://127.0.0.1:8018/health/ready

# 2) 经代理不带 token：必须 401
curl -s -o /dev/null -w "%{http_code}\n" https://walmart-api.example.com/api/walmart/tasks

# 3) 经代理带 token：200
curl -s -H "X-Token: $WALMART_API_TOKEN" https://walmart-api.example.com/api/walmart/tasks

# 4) /admin 经代理：403
curl -s -o /dev/null -w "%{http_code}\n" https://walmart-api.example.com/admin
```

## 5. 注意事项

- 限流有两层：nginx `limit_req`（连接级）与应用 `WALMART_RATE_LIMIT_PER_MIN`（提交级）。
- 反向代理后 `/admin` 不可用是设计如此（面板仅本机直连查看）。
- Webhook 回调地址不受入站代理影响，仍由应用主动出站。
- 若使用 Cloudflare 等 CDN，开启 `WALMART_TRUST_PROXY=1` 并透传 `CF-Connecting-IP`；
  同时确认代理会剥离伪造的转发头。
