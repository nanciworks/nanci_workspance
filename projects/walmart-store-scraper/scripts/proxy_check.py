"""代理池段级健康抽检 + 剪枝。

设计：
- 代理按 C 段分组，每段抽 1 个 IP 检测（默认取段中间 IP，--sample random 可随机）
- 默认只做 TCP 探测（快、低风险）；--full 追加 SS 隧道 + 出口 IP 验证
- 段内一个样本通过即认为段凭证有效（同段共用密码，DB 已验证）
- --prune 把失败段从 config/proxies.txt / all_ips.txt 中剔除

⚠️ 勿对同段做批量扫描（会触发 GFW 对整段阻断，历史实测踩坑）。
每段只测 1 个 + 段间隔 --gap 秒（默认 2s）。
"""
from __future__ import annotations

import argparse
import asyncio
import random
import shutil
import sys
import time
from collections import defaultdict
from pathlib import Path
from typing import Optional

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from config.walmart_config import ALL_IPS_FILE, PROXY_POOL_FILE  # noqa: E402
from utils.logger import get_logger  # noqa: E402
from utils.ss_proxy_manager import parse_ss_uri  # noqa: E402

logger = get_logger("proxy_check")

CHECK_URL = "https://api.ipify.org"


def _load_segments(path: Path) -> dict:
    """proxies.txt → {seg: [(ip, port, method, pwd), ...]}"""
    if not path.exists():
        print(f"错误：代理文件不存在: {path}")
        sys.exit(1)
    segments: dict = defaultdict(list)
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        parsed = parse_ss_uri(line)
        if parsed is None:
            continue
        ip, port, method, pwd = parsed
        seg = ".".join(ip.split(".")[:3])
        segments[seg].append((ip, int(port), method, pwd))
    return segments


async def _probe_tcp(host: str, port: int, timeout: float) -> float:
    started = time.perf_counter()
    writer = None
    try:
        _, writer = await asyncio.wait_for(
            asyncio.open_connection(host, port), timeout=timeout
        )
    except (OSError, asyncio.TimeoutError):
        raise
    finally:
        if writer is not None:
            writer.close()
            try:
                await writer.wait_closed()
            except ConnectionError:
                pass
    return (time.perf_counter() - started) * 1000


async def _probe_ss_full(host: str, port: int, pwd: str,
                         timeout: float, check_url: str = CHECK_URL) -> Optional[str]:
    """SS 隧道端到端：本地 socks + curl 请求目标。

    成功返回目标响应摘要（如 "307" / "200" / 出口IP）；失败返回 None。
    判据：curl 能拿到任意 HTTP 状态码即视为隧道可用（沃尔玛会 307 跳转/403 风控都算通）。
    """
    sys.path.insert(0, str(ROOT / "pyss_client"))
    from ssproxy.client import ShadowsocksLocal

    curl = shutil.which("curl.exe") or shutil.which("curl")
    if curl is None:
        print("  [full] curl 不在 PATH，跳过隧道验证")
        return "SKIP"
    proxy = ShadowsocksLocal(
        server_host=host, server_port=port, password=pwd,
        local_host="127.0.0.1", local_port=0,
    )
    try:
        await proxy.start()
    except Exception as e:
        logger.debug(f"[proxy-check] SS 本地中继启动失败 {host}:{port}: {e}")
        return None
    try:
        proc = await asyncio.create_subprocess_exec(
            curl, "--socks5-hostname", f"127.0.0.1:{proxy.listening_port}",
            "--connect-timeout", f"{timeout:g}", "--max-time", f"{timeout:g}",
            "--silent", "--show-error", "-o", "NUL", "-w", "%{http_code}",
            check_url,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
        )
        try:
            stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=timeout + 5)
        except asyncio.TimeoutError:
            proc.kill()
            await proc.wait()
            return None
        code = stdout.decode(errors="replace").strip()
        if code and code != "000":
            return f"HTTP {code}"
        return None
    except Exception as e:
        logger.debug(f"[proxy-check] SS 探测异常 {host}:{port}: {e}")
        return None
    finally:
        try:
            await proxy.close()
        except Exception:
            pass


def _rewrite_files(keep_segs: set, src: Path) -> tuple:
    """按保留段重写 proxies.txt / all_ips.txt，返回 (保留行数, 剔除行数)。"""
    lines_keep, lines_drop = [], 0
    for line in src.read_text(encoding="utf-8").splitlines():
        s = line.strip()
        if not s or s.startswith("#"):
            continue
        parsed = parse_ss_uri(s)
        if parsed is None:
            continue
        seg = ".".join(parsed[0].split(".")[:3])
        if seg in keep_segs:
            lines_keep.append(s)
        else:
            lines_drop += 1
    header = (
        f"# SS 代理池（proxy-check --prune 后保留 {len(keep_segs)} 段 / {len(lines_keep)} IP）\n"
        f"# 剔除时间: {time.strftime('%Y-%m-%d %H:%M:%S')}\n"
        f"# 格式: ss://method:password@ip:port\n\n"
    )
    body = header + "\n".join(lines_keep) + "\n"
    PROXY_POOL_FILE.write_text(body, encoding="utf-8")
    ALL_IPS_FILE.write_text(body, encoding="utf-8")
    return len(lines_keep), lines_drop


BLOCK_STARTS = [16 * k + 2 for k in range(16)]   # 每块代表尾号 [.2, .18, .34, ... .242]


async def _run_scan_ips(args, src: Path) -> int:
    """逐 IP 精筛：池内每个 IP 单独验证（SS+目标 或 TCP），只保留通过的。

    用于清理池内的弱 IP（块级验证通过但个别 IP 实际不通）。
    每 IP 默认 2 次尝试（--tries），并发 --scan-concurrency。
    """
    nodes = []
    for line in src.read_text(encoding="utf-8").splitlines():
        s = line.strip()
        if not s or s.startswith("#"):
            continue
        parsed = parse_ss_uri(s)
        if parsed:
            nodes.append((s, parsed))
    print(f"共 {len(nodes)} 个 IP 待逐一验证（"
          f"{'SS+目标' if args.ss else 'TCP'}，每 IP {args.tries} 次尝试）\n")

    sem = asyncio.Semaphore(max(1, args.scan_concurrency))
    keep, drop = [], []
    done = 0
    lock = asyncio.Lock()

    async def check(line: str, parsed):
        nonlocal done
        ip, port, _method, pwd = parsed
        ok = False
        async with sem:
            for _ in range(max(1, args.tries)):
                try:
                    if args.ss:
                        ok = (await _probe_ss_full(ip, port, pwd, args.timeout,
                                                   args.check_url)) is not None
                    else:
                        await _probe_tcp(ip, port, args.timeout)
                        ok = True
                except Exception:
                    ok = False
                if ok:
                    break
        async with lock:
            done += 1
            (keep if ok else drop).append(line)
            if done % 20 == 0 or done == len(nodes):
                print(f"  进度 {done}/{len(nodes)}  保留 {len(keep)}  剔除 {len(drop)}")

    await asyncio.gather(*[check(line, parsed) for line, parsed in nodes])

    header = (
        f"# SS 代理池（proxy-check --scan-ips 逐 IP 精筛：保留 {len(keep)}/{len(nodes)} IP）\n"
        f"# 清理时间: {time.strftime('%Y-%m-%d %H:%M:%S')}\n"
        f"# 格式: ss://method:password@ip:port\n\n"
    )
    body = header + "\n".join(keep) + "\n"
    PROXY_POOL_FILE.write_text(body, encoding="utf-8")
    ALL_IPS_FILE.write_text(body, encoding="utf-8")
    print(f"\n结果: 保留 {len(keep)}，剔除 {len(drop)} → {PROXY_POOL_FILE}")
    return 0 if keep else 1


async def _run_scan_blocks(args, src: Path, segments: dict) -> int:
    """按块探测：每段 16 块，每块探 1 个代表 IP（块头+2），只保留通过验证的块。

    args.ss=False（默认）：仅 TCP 探测（粗筛，快）
    args.ss=True        ：SS 隧道 + 目标 URL 真实验证（精筛，慢但准）
    块内 IP 连续分配（实测），代表通过 ≈ 整块可用。
    并发探测（--scan-concurrency，默认 8，目标互不相同无 GFW 风险）。
    """
    timeout = args.timeout
    sem = asyncio.Semaphore(max(1, args.scan_concurrency))
    mode_label = "SS+目标" if args.ss else "TCP"

    # 收集全部探测任务：(seg, block_start, rep_ip, port, pwd)
    jobs: list = []
    for seg, members_list in segments.items():
        members = {int(ip.rsplit('.', 1)[1]): (ip, port, pwd)
                   for ip, port, _m, pwd in members_list}
        for start in BLOCK_STARTS:
            rep = next(
                (members[o] for o in range(start, start + 13) if o in members),
                None,
            )
            if rep is not None:
                jobs.append((seg, start, rep[0], rep[1], rep[2]))

    print(f"共 {len(segments)} 段 / {len(jobs)} 块待探测（{mode_label}），"
          f"并发 {args.scan_concurrency}，超时 {timeout}s\n")

    alive: dict = {}          # seg -> set(block_start)
    done_count = 0
    lock = asyncio.Lock()

    async def _probe_one(seg: str, start: int, ip: str, port: int, pwd: str):
        nonlocal done_count
        async with sem:
            ok = False
            try:
                if args.ss:
                    ok = (await _probe_ss_full(ip, port, pwd, timeout,
                                               args.check_url)) is not None
                else:
                    await _probe_tcp(ip, port, timeout)
                    ok = True
            except Exception:
                pass
        async with lock:
            done_count += 1
            if ok:
                alive.setdefault(seg, set()).add(start)
            if done_count % 20 == 0 or done_count == len(jobs):
                print(f"  进度 {done_count}/{len(jobs)}，已验证块 "
                      f"{sum(len(v) for v in alive.values())}")

    await asyncio.gather(*[_probe_one(*j) for j in jobs])

    # 汇总每段存活块
    total_blocks = len(jobs)
    alive_blocks = sum(len(v) for v in alive.values())
    for idx, seg in enumerate(sorted(segments), 1):
        n = len(alive.get(seg, set()))
        print(f"[{idx:3d}/{len(segments)}] {seg}.x  存活块 {n}/16")

    # 重写文件：只保留存活块的 IP 行
    lines_keep, lines_drop = [], 0
    for line in src.read_text(encoding="utf-8").splitlines():
        s = line.strip()
        if not s or s.startswith("#"):
            continue
        parsed = parse_ss_uri(s)
        if parsed is None:
            continue
        ip = parsed[0]
        seg = ".".join(ip.split(".")[:3])
        o = int(ip.rsplit('.', 1)[1])
        blk = next((st for st in alive.get(seg, set()) if st <= o < st + 13), None)
        if blk is not None:
            lines_keep.append(s)
        else:
            lines_drop += 1
    n_seg_alive = len(alive)
    header = (
        f"# SS 代理池（proxy-check --scan-blocks 剪枝：{n_seg_alive} 段存活，"
        f"{alive_blocks}/{total_blocks} 块，{len(lines_keep)} IP）\n"
        f"# 剪枝时间: {time.strftime('%Y-%m-%d %H:%M:%S')}\n"
        f"# 格式: ss://method:password@ip:port\n\n"
    )
    body = header + "\n".join(lines_keep) + "\n"
    PROXY_POOL_FILE.write_text(body, encoding="utf-8")
    ALL_IPS_FILE.write_text(body, encoding="utf-8")
    print(f"\n结果: 存活段 {n_seg_alive}/{len(segments)}，存活块 {alive_blocks}/{total_blocks}")
    print(f"已重写: 保留 {len(lines_keep)} IP，剔除 {lines_drop} IP → {PROXY_POOL_FILE}")
    return 0 if alive_blocks > 0 else 1


async def run(args) -> int:
    src = ALL_IPS_FILE if ALL_IPS_FILE.exists() else PROXY_POOL_FILE
    segments = _load_segments(src)
    print(f"代理文件: {src}")

    if args.scan_ips:
        return await _run_scan_ips(args, src)

    if args.scan_blocks:
        return await _run_scan_blocks(args, src, segments)

    print(f"共 {len(segments)} 段 / {sum(len(v) for v in segments.values())} IP，"
          f"每段抽 {args.per_seg} 个检测（间隔 {args.gap}s）\n")

    ok_segs, fail_segs = set(), {}
    idx = 0
    for seg in sorted(segments):
        idx += 1
        members = segments[seg]
        samples = (random.sample(members, min(args.per_seg, len(members)))
                   if args.sample == "random" else [members[len(members) // 2]])
        seg_ok = True
        detail = ""
        for ip, port, method, pwd in samples:
            try:
                latency = await _probe_tcp(ip, port, args.timeout)
                detail = f"TCP {latency:.0f}ms"
            except Exception as e:
                seg_ok = False
                detail = f"TCP 失败 ({type(e).__name__})"
                break
            if args.full:
                exit_ip = await _probe_ss_full(ip, port, pwd, args.timeout, args.check_url)
                if exit_ip is None:
                    seg_ok = False
                    detail += " | SS 隧道失败"
                    break
                if exit_ip != "SKIP":
                    detail += f" | {exit_ip}"
        mark = "OK  " if seg_ok else "FAIL"
        print(f"[{idx:3d}/{len(segments)}] {mark} {seg}.x  ({len(members)} IP)  {detail}")
        if seg_ok:
            ok_segs.add(seg)
        else:
            fail_segs[seg] = detail
        if idx < len(segments):
            time.sleep(args.gap)

    print(f"\n结果: OK={len(ok_segs)}  FAIL={len(fail_segs)}")
    if fail_segs:
        for seg, d in fail_segs.items():
            print(f"  失败段 {seg}.x: {d}")

    if args.prune and fail_segs:
        keep_n, drop_n = _rewrite_files(ok_segs, src)
        print(f"\n已剪枝: 保留 {len(ok_segs)} 段 / {keep_n} IP，剔除 {drop_n} IP"
              f" → {PROXY_POOL_FILE} / {ALL_IPS_FILE}")
        print("提示：剔除的段可稍后重跑 scripts/gen_proxies_from_db.py 恢复后再检")
    return 0 if not fail_segs else 1


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="SS 代理池段级抽检")
    ap.add_argument("--per-seg", type=int, default=1, help="每段抽检 IP 数（默认 1）")
    ap.add_argument("--sample", choices=["mid", "random"], default="mid",
                    help="抽样方式：mid=段中间 IP（默认）/ random=随机")
    ap.add_argument("--timeout", type=float, default=6.0, help="探测超时秒（默认 6）")
    ap.add_argument("--gap", type=float, default=2.0, help="段间隔秒（默认 2，防 GFW）")
    ap.add_argument("--full", action="store_true",
                    help="追加 SS 隧道 + 出口 IP 端到端验证")
    ap.add_argument("--check-url", default=CHECK_URL,
                    help=f"--full 探测目标 URL（默认 {CHECK_URL}；"
                         f"可传 https://www.walmart.com/ 按真实目标验证）")
    ap.add_argument("--prune", action="store_true",
                    help="把失败段从 proxies.txt / all_ips.txt 剔除")
    ap.add_argument("--scan-blocks", action="store_true",
                    help="按块探测模式：每段 16 块各探 1 个代表，只保留存活块")
    ap.add_argument("--ss", action="store_true",
                    help="配合 --scan-blocks：用 SS 隧道 + --check-url 真实目标验证（精筛）")
    ap.add_argument("--scan-ips", action="store_true",
                    help="逐 IP 精筛：池内每个 IP 单独验证，只保留通过的（清理弱 IP）")
    ap.add_argument("--tries", type=int, default=2,
                    help="--scan-ips 每个 IP 尝试次数（默认 2）")
    ap.add_argument("--scan-concurrency", type=int, default=8,
                    help="scan-blocks 并发数（默认 8）")
    args = ap.parse_args(argv)
    return asyncio.run(run(args))


if __name__ == "__main__":
    sys.exit(main())
