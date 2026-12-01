# API 调用示例（可直接复制）

> 接口与参数说明见 [`API_GUIDE.md`](API_GUIDE.md)。
> 下文 `BASE=http://<服务器IP>:8018`、`TOKEN=<WALMART_API_TOKEN>`。

## 1. 一条 URL 拿结果（浏览器也能用）

```bash
curl -H "X-Token: $TOKEN" \
  "$BASE/api/walmart/collect?store_url=101078127&max_pages=1&wait_seconds=600"
```

`wait_seconds>0` 会阻塞到任务完成，直接返回任务对象（含 `result`）。

## 2. curl：提交 + 轮询

```bash
# 提交（202）
curl -s -X POST "$BASE/api/walmart/collect" \
  -H "Content-Type: application/json" \
  -H "X-Token: $TOKEN" \
  -d '{
    "store_url": "https://www.walmart.com/seller/101078127/cp/shopall",
    "engine": "http",
    "max_pages": 5,
    "priority": 10,
    "callback_url": "https://your-host/hooks/walmart"
  }'
# → {"task_id":42,"seller_id":"101078127","reused":false,"cached":false,"status_url":"/api/walmart/tasks/42"}

# 轮询（200）
curl -s "$BASE/api/walmart/tasks/42" -H "X-Token: $TOKEN" | jq '.status, .product_count'

# 只要图片链接（纯文本，每行一条）
curl -s "$BASE/api/walmart/tasks/42/images?format=txt" -H "X-Token: $TOKEN" -o images.txt
```

## 2.1 提交前校验（dry-run，不发请求）

```bash
curl -s -X POST "$BASE/api/walmart/collect/validate" \
  -H "Content-Type: application/json" -H "X-Token: $TOKEN" \
  -d '{"store_url":"https://www.walmart.com/seller/101529697/cp/shopall?utm=x","engine":"http","max_pages":2}'
# → {"ok":true,"store":{...},"warnings":["URL 查询参数已忽略"],"duplicate":{...},"estimate":{"seconds":20}}
```

## 2.2 任务状态：长轮询 / 质量 / 异常列表

```bash
# 阻塞到终态或 30s 超时，直接拿任务对象
curl -s "$BASE/api/walmart/tasks/42?wait_seconds=30&view=compact" -H "X-Token: $TOKEN"

# 质量判定（level: ok/warn/bad）
curl -s "$BASE/api/walmart/tasks/42/verdict" -H "X-Token: $TOKEN"

# 最近异常任务（默认只返回 warn+bad）
curl -s "$BASE/api/walmart/tasks/anomalies?limit=20" -H "X-Token: $TOKEN"
```

## 3. curl：批量 + ndjson 导出

```bash
cat > batch.json <<'JSON'
{
  "items": [{"store_url": "101078127"}, {"store_url": "101567244", "max_pages": 2}],
  "defaults": {"engine": "http", "priority": 5}
}
JSON

curl -s -X POST "$BASE/api/walmart/collect/batch" \
  -H "Content-Type: application/json" -H "X-Token: $TOKEN" \
  --data-binary @batch.json
# → {"batch_id":7,"submitted":2,"accepted":2,"deduped":0,"rejected":0,"total":2,"items":[...]}

# 聚合状态（完成判据：summary.finished == true，等价 done >= accepted）
curl -s "$BASE/api/walmart/batch/7" -H "X-Token: $TOKEN" | jq '.summary'
# 被拒条目原因
curl -s "$BASE/api/walmart/batch/7" -H "X-Token: $TOKEN" | jq '.rejected_items'

# 结果逐行导出（流式，适合大数据）
curl -s "$BASE/api/walmart/batch/7/results?view=compact&format=ndjson" \
  -H "X-Token: $TOKEN" -o batch.ndjson

# 全批图片合并去重
curl -s "$BASE/api/walmart/batch/7/images?format=txt" -H "X-Token: $TOKEN" -o all_images.txt
```

## 4. PowerShell

```powershell
$BASE = "http://<服务器IP>:8018"
$H = @{ "X-Token" = "<TOKEN>" }

# 提交
$body = @{ store_url = "101078127"; engine = "http"; max_pages = 1 } | ConvertTo-Json
$task = Invoke-RestMethod -Method Post -Uri "$BASE/api/walmart/collect" `
  -Headers $H -ContentType "application/json" -Body $body

# 查结果
Invoke-RestMethod -Method Get -Uri "$BASE/api/walmart/tasks/$($task.task_id)" -Headers $H
```

## 5. Python：`client.py`（零依赖，拷这一个文件即可）

```bash
python client.py collect 101078127 --server http://<服务器IP>:8018 --token <TOKEN> \
  --engine http --max-pages 2 --out result.json

python client.py batch sellers.txt --server http://<服务器IP>:8018 --token <TOKEN> \
  --engine http --max-pages 4 --wait --out batch.ndjson

python client.py status 42 --server http://<服务器IP>:8018 --token <TOKEN>
python client.py health --server http://<服务器IP>:8018
```

作为库：

```python
from client import WalmartClient

c = WalmartClient("http://<服务器IP>:8018", token="<TOKEN>")
task = c.collect("101078127", engine="http", max_pages=1, wait=True)
print(task["status"], task["product_count"])
for url in task["result"]["image_urls"]:
    print(url)
```

## 6. Python：不依赖 `client.py`（urllib）

```python
import json, time, urllib.request

BASE, TOKEN = "http://<服务器IP>:8018", "<TOKEN>"

def api(method, path, body=None):
    req = urllib.request.Request(
        BASE + path,
        data=json.dumps(body).encode() if body else None,
        method=method,
        headers={"Content-Type": "application/json", "X-Token": TOKEN},
    )
    with urllib.request.urlopen(req, timeout=30) as r:
        return json.loads(r.read().decode())

task_id = api("POST", "/api/walmart/collect", {
    "store_url": "101078127", "engine": "http", "max_pages": 1,
})["task_id"]

for _ in range(120):
    t = api("GET", f"/api/walmart/tasks/{task_id}")
    if t["status"] in ("success", "failed", "cancelled", "dead"):
        break
    time.sleep(3)

print(t["status"], t.get("product_count"), t.get("error_code"))
```

## 7. Webhook 接收端（FastAPI 最小实现）

```python
from fastapi import FastAPI, Request

app = FastAPI()

@app.post("/hooks/walmart")
async def on_done(req: Request):
    payload = await req.json()          # 任务对象（含 result）
    if payload.get("status") == "success":
        print(payload["id"], payload["product_count"])
    return {"ok": True}
```

> 回调源站必须是公网可达地址；默认拒绝内网回调（`WALMART_CALLBACK_ALLOW_PRIVATE=1` 可放开）。
> 配置 `WALMART_CALLBACK_SECRET` 后，请求头带 `X-Signature`（HMAC-SHA256）。

## 8. SSE 实时事件

```bash
curl -N -H "X-Token: $TOKEN" "$BASE/api/walmart/events"
```

```python
import json, urllib.request

req = urllib.request.Request(BASE + "/api/walmart/events",
                             headers={"X-Token": TOKEN, "Accept": "text/event-stream"})
with urllib.request.urlopen(req, timeout=0) as r:
    for raw in r:
        line = raw.decode().strip()
        if line.startswith("data: "):
            ev = json.loads(line[6:])
            if ev.get("event") in ("task.success", "task.failed"):
                print(ev["task_id"], ev["status"])
```

## 9. 错误处理

```python
import urllib.error

try:
    api("POST", "/api/walmart/collect", {"store_url": "bad-input"})
except urllib.error.HTTPError as e:
    body = json.loads(e.read().decode(errors="replace"))
    print(e.code, body.get("detail"), body.get("error", {}).get("code"))
    # 429：读 Retry-After；400/422：修正参数；401：检查 X-Token
```

## 10. 七种任务类型（task_type）

```bash
# 商品详情（UPC/GTIN/badges/fulfillment/全量图片/变体）
curl -X POST "$BASE/api/walmart/collect" -H "X-Token: $TOKEN" -H "Content-Type: application/json" \
  -d '{"task_type":"product","item_id":"123456789","wait_seconds":120}'

# 关键词搜索
curl -X POST "$BASE/api/walmart/collect" -H "X-Token: $TOKEN" -H "Content-Type: application/json" \
  -d '{"task_type":"search","keyword":"earbuds","sort":"price_low","max_pages":3}'

# 类目榜单（bestsellers/deals/clearance/rollback/new_arrivals）
curl -X POST "$BASE/api/walmart/collect" -H "X-Token: $TOKEN" -H "Content-Type: application/json" \
  -d '{"task_type":"category","category":"bestsellers","max_pages":2}'

# 搜索联想词
curl "$BASE/api/walmart/collect?task_type=suggest&prefix_keyword=ear&wait_seconds=60" -H "X-Token: $TOKEN"

# 详情页关联推荐（FBT / similar / sponsored）
curl -X POST "$BASE/api/walmart/collect" -H "X-Token: $TOKEN" -H "Content-Type: application/json" \
  -d '{"task_type":"related","item_id":"123456789","related_kind":"all"}'

# 批量轻量查价 / 库存 / Buybox
curl -X POST "$BASE/api/walmart/collect" -H "X-Token: $TOKEN" -H "Content-Type: application/json" \
  -d '{"task_type":"lookup","items":["123456789","987654321"]}'
```

非 store 模式结果在 `result.data`：product→`data.product`，suggest→`data.suggestions`，
related→`data.related`，lookup→`data.items`，search/category→`data.total/pages`（商品在 `result.products`）。

## 11. 便利脚本（七模式冒烟 / dry-run / 轮询汇总）

> 完整规范（模式/命令/回参格式/退出码/排错）见 **`docs/SCRIPT_USAGE.md`**。

```bash
set WALMART_API_TOKEN=你的token        # Windows；Linux 用 export

# 七模式冒烟：每模式 1~2 条真实目标，自动 preflight + 轮询 + 质量汇总
python scripts/test_submit.py --task-type all --wait

# 只校验不建任务（dry-run，含缓存/进行中提示）
python scripts/test_submit.py --task-type all --validate

# 单模式小批
python scripts/test_submit.py --task-type product --targets 2175060465 106259311 --force --wait
python scripts/test_submit.py --task-type search  --targets "office chair" --max-pages 2 --wait
python scripts/test_submit.py --task-type lookup  --targets 2175060465,106259311 --wait
python scripts/test_submit.py --task-type product --ids-file ids.txt --country DE --wait --out r.json

# 机读输出（stdout 只有 JSON）
python scripts/test_submit.py --task-type all --wait --format json > run.json
```

退出码：0 全成 / 1 提交失败 / 2 存在失败 / 3 等待超时；超时由 `--timeout`（默认 300s）控制。
