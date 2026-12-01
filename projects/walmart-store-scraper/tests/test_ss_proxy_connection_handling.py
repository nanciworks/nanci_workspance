"""
验证 SS 代理连接失败处理的非网络部分（回归修复后）：
1. SSProxyInfo.mark_fail_connection 立即冷却（保留，用于 _async_start 启动失败等确凿死代理）
2. _ss_loop_exception_handler 抑制 ConnectionResetError 噪声
3. get_proxy 不再主动连远程做健康检查（回归修复：主动连远程触发 GFW 阻断）
4. get_proxy 跳过 banned 代理（通过 available 过滤，不依赖健康检查）
5. parse_ss_uri 解析不变
"""
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from utils.ss_proxy_manager import (
    SSProxyInfo,
    SSProxyManager,
    _ss_loop_exception_handler,
    PROXY_BAN_SECONDS_CONNECTION,
    parse_ss_uri,
)


def test_mark_fail_connection_immediate_ban():
    info = SSProxyInfo("1.2.3.4", 8089, "aes-256-cfb", "pw", 10801)
    assert info.banned_until == 0.0
    info.mark_fail_connection()
    assert info.banned_until > time.time()
    assert info.fail_count == 1
    remaining = info.banned_until - time.time()
    assert 580 < remaining <= PROXY_BAN_SECONDS_CONNECTION + 5
    print(f"[OK] mark_fail_connection 立即冷却，剩余 {remaining:.0f}s")


def test_exception_handler_suppresses_connection_reset():
    calls = []

    class FakeLoop:
        def default_exception_handler(self, context):
            calls.append(("default", context))

    loop = FakeLoop()
    ctx = {"exception": ConnectionResetError("test 10054"),
           "message": "Exception in callback _ProactorBasePipeTransport._call_connection_lost()"}
    _ss_loop_exception_handler(loop, ctx)
    assert calls == [], f"ConnectionResetError 不应走 default，got {calls}"

    ctx2 = {"exception": RuntimeError("real bug"), "message": "something else"}
    _ss_loop_exception_handler(loop, ctx2)
    assert len(calls) == 1 and calls[0][0] == "default"
    print("[OK] 异常处理器抑制 ConnectionResetError，其余走 default")


def test_get_proxy_does_not_do_remote_health_check():
    """
    回归守护：get_proxy 不得主动 TCP 连远程 SS 服务器。
    主动连远程会触发 GFW 对该 IP 的阻断，导致原本可用的代理全部 ERR_PROXY_CONNECTION_FAILED。
    """
    mgr = SSProxyManager()
    mgr.load_from_uris(["ss://aes-256-cfb:pw@10.0.0.10:8089"])
    # 守护：若有人重新引入健康检查调用，这里会捕获
    hc_called = {"n": 0}

    def _should_not_be_called(info):
        hc_called["n"] += 1
        return True

    mgr._run_health_check = _should_not_be_called
    mgr._async_health_check = lambda info, **kw: _should_not_be_called(info)
    mgr._start_instance = lambda info: setattr(info, "started", True)
    mgr._ensure_loop = lambda: None

    chosen = mgr.get_proxy(strategy="round_robin")
    assert chosen is not None and chosen.remote_ip == "10.0.0.10"
    assert hc_called["n"] == 0, f"get_proxy 不应调用远程健康检查，got {hc_called['n']} 次"
    print("[OK] get_proxy 不主动连远程（回归守护）")


def test_get_proxy_skips_banned_via_available_filter():
    """captcha 冷却中的代理不应被选中（通过 available 过滤，无需健康检查）。"""
    mgr = SSProxyManager()
    mgr.load_from_uris([
        "ss://aes-256-cfb:pw@10.0.0.4:8089",  # A：标记 captcha 冷却
        "ss://aes-256-cfb:pw@10.0.0.5:8089",  # B：可用
    ])
    info_a = mgr._ip_index["10.0.0.4"]
    info_a.mark_fail_captcha()  # 2 小时冷却
    assert info_a.banned_until > time.time()

    mgr._start_instance = lambda info: setattr(info, "started", True)
    mgr._ensure_loop = lambda: None

    for i in range(5):
        chosen = mgr.get_proxy(strategy="round_robin")
        assert chosen is not None
        assert chosen.remote_ip == "10.0.0.5", f"第{i}次误选冷却中的代理 {chosen.remote_ip}"
    print("[OK] 冷却中的代理通过 available 过滤被跳过")


def test_parse_ss_uri_unchanged():
    parsed = parse_ss_uri("ss://aes-256-cfb:98236782@45.85.122.250:8089")
    assert parsed == ("45.85.122.250", 8089, "aes-256-cfb", "98236782")
    print("[OK] parse_ss_uri 解析不变")


if __name__ == "__main__":
    test_parse_ss_uri_unchanged()
    test_mark_fail_connection_immediate_ban()
    test_exception_handler_suppresses_connection_reset()
    test_get_proxy_does_not_do_remote_health_check()
    test_get_proxy_skips_banned_via_available_filter()
    print("\n✅ 所有非网络验证通过")
