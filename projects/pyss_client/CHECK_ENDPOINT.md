# Shadowsocks 线路检查

`check_ss.py` 会依次检查：

1. 服务端 TCP 端口是否可连接。
2. SS 密码和 `aes-256-cfb` 是否正确，并通过代理查询真实出口 IP。

在 PowerShell 中执行：

```powershell
cd E:\172.80.95.10\pyss_client
python check_ss.py --server SS_SERVER_IP --server-port 8089
```

程序会隐藏输入 SS 密码。成功示例：

```text
[1/2] Checking TCP SS_SERVER_IP:8089 ...
      TCP reachable (120.0 ms)
[2/2] Checking Shadowsocks aes-256-cfb end to end ...
      Shadowsocks usable
      Exit IP: SS_EXIT_IP
```

自动化任务可以通过环境变量传入密码：

```powershell
$env:SS_PASSWORD = Read-Host "Shadowsocks password"
python check_ss.py --server SS_SERVER_IP --server-port 8089
Remove-Item Env:SS_PASSWORD
```

退出码：

- `0`：SS 端到端可用。
- `2`：TCP 端口不可达。
- `3`：端口可达，但 SS 密码、加密方式或出口访问失败。
- `4`：指定 `--expect-exit-ip` 后，实际出口 IP 不匹配。

密码不会写入脚本或命令行。检查过程使用随机本地端口，结束后自动关闭代理。
