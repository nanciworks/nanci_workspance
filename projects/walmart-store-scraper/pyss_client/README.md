# Python Shadowsocks TCP 客户端

这是一个用于兼容旧版 `aes-256-cfb` Shadowsocks 服务端的最小本地客户端。
它在本机提供 SOCKS5 代理，只支持 TCP `CONNECT`。

## 安装

在 PowerShell 中执行：

```powershell
cd E:\172.80.95.10\pyss_client
py -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install --upgrade pip
python -m pip install -r requirements.txt
```

如果 PowerShell 阻止激活脚本，可以不激活环境，后续将 `python` 替换为
`.\.venv\Scripts\python.exe`。

## 启动

让服务提供方确认 Shadowsocks 服务端地址。VPN 用户名和 VPN 密码不属于本客户端配置。

```powershell
python -m ssproxy --server SS_SERVER_IP --server-port 8089
```

程序会隐藏输入 Shadowsocks 密码。也可以用环境变量提供密码，但环境变量在同一用户的
其他进程或诊断工具中可能可见：

```powershell
$env:SS_PASSWORD = Read-Host "Shadowsocks password"
python -m ssproxy --server SS_SERVER_IP --server-port 8089
Remove-Item Env:SS_PASSWORD
```

默认本地 SOCKS5 地址为 `127.0.0.1:1080`。如需更换端口：

```powershell
python -m ssproxy --server SS_SERVER_IP --server-port 8089 --local-port 1081
```

按 `Ctrl+C` 停止。

## 测试连接

保持代理窗口运行，在另一个 PowerShell 窗口执行：

```powershell
curl.exe --socks5-hostname 127.0.0.1:1080 https://api.ipify.org
```

浏览器使用时，将 SOCKS5 主机设为 `127.0.0.1`、端口设为 `1080`，并启用通过
SOCKS5 代理解析 DNS。

## 自动测试

```powershell
python -m unittest discover -s tests -v
```

测试只使用本机临时端口，不访问真实 Shadowsocks 服务端。

## 限制和安全

- 仅支持 TCP 和 SOCKS5 `CONNECT`，不支持 UDP。
- 仅支持 `aes-256-cfb`，不支持 AEAD、插件、PAC 或服务端模式。
- `aes-256-cfb` 不提供消息认证，只适合兼容已有旧服务。
- 不要将密码写入源码、命令行历史或提交到版本控制。
- 只连接和代理你有权使用的系统。生产环境应使用维护中的 Shadowsocks 实现和 AEAD 算法。
