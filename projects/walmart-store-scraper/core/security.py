"""安全工具：回调地址 SSRF 防护 + 常数时间比较（优化计划书 §3.7）。"""
from __future__ import annotations

import hmac
import ipaddress
import socket
from typing import Optional, Tuple
from urllib.parse import urlparse


def constant_time_equals(a: Optional[str], b: Optional[str]) -> bool:
    if not a or not b:
        return False
    return hmac.compare_digest(str(a), str(b))


_BLOCKED_HOSTNAMES = {
    "localhost", "localhost.localdomain", "ip6-localhost",
    "metadata.google.internal", "metadata",
}

# 常见云元数据/内网服务端口不额外限制（由 IP 段判定）；这里只拦明显危险协议
_ALLOWED_SCHEMES = {"http", "https"}


def _ip_is_private(ip: ipaddress._BaseAddress) -> bool:
    return (
        ip.is_private
        or ip.is_loopback
        or ip.is_link_local
        or ip.is_multicast
        or ip.is_reserved
        or ip.is_unspecified
    )


def validate_callback_url(url: str, allow_private: bool = False,
                          resolve_dns: bool = True) -> Tuple[bool, str]:
    """校验 webhook 回调地址。

    默认拒绝：私网 / 回环 / 链路本地 / 保留 / 组播地址、localhost、元数据服务；
    allow_private=True 可放行内网回调（显式配置 WALMART_CALLBACK_ALLOW_PRIVATE=1）。
    返回 (ok, reason)。
    """
    if not url:
        return True, ""  # 未配置回调视为合法
    try:
        parsed = urlparse(url)
    except Exception as e:
        return False, f"URL 解析失败: {e}"
    if parsed.scheme.lower() not in _ALLOWED_SCHEMES:
        return False, "callback_url 必须是 http(s) 地址"
    host = (parsed.hostname or "").strip().lower()
    if not host:
        return False, "callback_url 缺少主机名"
    if not allow_private and host in _BLOCKED_HOSTNAMES:
        return False, f"回调地址不允许指向 {host}"
    if not allow_private and host.endswith(".local"):
        return False, "回调地址不允许指向 .local 域名"

    # IP 字面量直接判定，避免 DNS 解析开销
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        ip = None
    if ip is not None:
        if not allow_private and _ip_is_private(ip):
            return False, f"回调地址不允许指向内网/保留地址 {ip}"
        return True, ""

    if not allow_private and resolve_dns:
        try:
            infos = socket.getaddrinfo(host, parsed.port or 80, proto=socket.IPPROTO_TCP)
        except socket.gaierror:
            return False, f"回调地址无法解析: {host}"
        for info in infos:
            addr = info[4][0]
            try:
                rip = ipaddress.ip_address(addr)
            except ValueError:
                continue
            if _ip_is_private(rip):
                return False, f"回调地址解析到内网/保留地址 {addr}"
    return True, ""
