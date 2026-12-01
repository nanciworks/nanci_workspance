"""按 /24 整段扫描 SS 端口，找出面板分配范围之外的存活 IP。

背景：面板给的 `104.224.210.39-200` 是账号种子区间，不是真实分配边界。
实测 `104.224.206.x` 整段开放 97 个，而池里只有 1 个 16-IP 块（13 个），
说明池是按"段内一块"生成的，整段扫一遍能捞出大量漏掉的 IP。

用法：
    python scripts/sweep_segment.py --segments all --out config/_us_open.json
    python scripts/sweep_segment.py --segments 104.224.206,104.221.130 --port 8089

输出 JSON：{segment: [开放尾号, ...]}
"""
from __future__ import annotations

import argparse
import asyncio
import json
import sys
import time
from collections import defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from config.walmart_config import ALL_IPS_FILE  # noqa: E402
from utils.ss_proxy_manager import parse_ss_uri  # noqa: E402


def pool_segments(path: Path) -> dict:
    segs = defaultdict(list)
    if not path.exists():
        return segs
    for line in path.read_text(encoding="utf-8").splitlines():
        s = line.strip()
        if not s or s.startswith("#"):
            continue
        parsed = parse_ss_uri(s)
        if parsed:
            segs[".".join(parsed[0].split(".")[:3])].append(parsed[0])
    return segs


async def tcp_ok(ip: str, port: int, timeout: float) -> bool:
    try:
        _, w = await asyncio.wait_for(asyncio.open_connection(ip, port), timeout)
        try:
            w.close()
        except Exception:
            pass
        return True
    except Exception:
        return False


async def sweep_segment(seg: str, port: int, timeout: float, concurrency: int) -> list:
    sem = asyncio.Semaphore(concurrency)

    async def one(o: int) -> int | None:
        async with sem:
            return o if await tcp_ok(f"{seg}.{o}", port, timeout) else None

    res = await asyncio.gather(*[one(o) for o in range(1, 255)])
    return [o for o in res if o is not None]


async def run(args) -> int:
    known = pool_segments(ALL_IPS_FILE)
    segments = sorted(known) if args.segments == "all" else [
        s.strip() for s in args.segments.split(",") if s.strip()
    ]
    print(f"待扫段: {len(segments)}，端口 {args.port}，超时 {args.timeout}s，"
          f"并发 {args.concurrency}，波次 {args.wave}\n")

    out: dict = {}
    t0 = time.time()
    for i in range(0, len(segments), args.wave):
        wave = segments[i:i + args.wave]
        results = await asyncio.gather(
            *[sweep_segment(s, args.port, args.timeout, args.concurrency) for s in wave]
        )
        for seg, opens in zip(wave, results):
            out[seg] = opens
            old = {int(ip.split(".")[3]) for ip in known.get(seg, [])}
            new = [o for o in opens if o not in old]
            print(f"  {seg}.x  开放 {len(opens):3d}  池内已有 {len(old):3d}  "
                  f"未入池 {len(new):3d}   {time.time() - t0:.0f}s")
        if args.out:
            Path(args.out).write_text(json.dumps(out, indent=1), encoding="utf-8")

    total = sum(len(v) for v in out.values())
    print(f"\n合计开放 {total} 个 / {len(segments)} 段，用时 {time.time() - t0:.0f}s")
    if args.out:
        print(f"结果: {args.out}")
    return 0


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="SS 端口整段扫描")
    ap.add_argument("--segments", default="all", help="all=池内所有 /24 段，或逗号分隔的段列表")
    ap.add_argument("--port", type=int, default=8089)
    ap.add_argument("--timeout", type=float, default=5.0)
    ap.add_argument("--concurrency", type=int, default=8, help="单段内并发（默认 8）")
    ap.add_argument("--wave", type=int, default=4, help="同时扫多少段（默认 4）")
    ap.add_argument("--out", default="config/_open_scan.json")
    return asyncio.run(run(ap.parse_args(argv)))


if __name__ == "__main__":
    sys.exit(main())
