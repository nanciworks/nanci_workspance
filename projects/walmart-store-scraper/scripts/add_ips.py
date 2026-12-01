"""候选 IP 入库脚本：逐条做 SS 隧道 + 出口 IP 归属验证，只把能用的合并进代理池。

用法：
    python scripts/add_ips.py --file config/pending_us_ips.txt           # 只验证，不改池
    python scripts/add_ips.py --file config/pending_us_ips.txt --write   # 验证 + 合并入池

候选文件格式（每行一条，`#` 开头为注释）：
    ss://aes-256-cfb:PASSWORD@IP:8089
    也可以写成 IP:PORT:METHOD:PASSWORD

判据（全部通过才算能用）：
    1. SS 本地中继能启动
    2. 隧道内 curl 拿到 ip-api 的 JSON 响应
    3. 出口 countryCode == --country（默认 US）
"""
from __future__ import annotations

import argparse
import asyncio
import json
import shutil
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from config.walmart_config import ALL_IPS_FILE, PROXY_POOL_FILE  # noqa: E402
from utils.ss_proxy_manager import parse_ss_uri  # noqa: E402

GEO_URL = "http://ip-api.com/json/?fields=status,country,countryCode,query"


def _parse_line(line: str):
    """返回 (ip, port, method, pwd) 或 None"""
    s = line.strip()
    if not s or s.startswith("#"):
        return None
    if s.startswith("ss://"):
        return parse_ss_uri(s)
    parts = s.split(":")
    if len(parts) == 4:
        ip, port, method, pwd = parts
        try:
            return ip, int(port), method, pwd
        except ValueError:
            return None
    return None


def _load_candidates(path: Path):
    out, seen = [], set()
    for line in path.read_text(encoding="utf-8").splitlines():
        parsed = _parse_line(line)
        if parsed is None:
            continue
        key = (parsed[0], parsed[1], parsed[3])
        if key in seen:
            continue
        seen.add(key)
        out.append(parsed)
    return out


async def _probe(curl: str, ip: str, port: int, pwd: str, timeout: float):
    """返回 (ok, 明细) —— 明细为出口 IP/国家，或失败原因"""
    sys.path.insert(0, str(ROOT / "pyss_client"))
    from ssproxy.client import ShadowsocksLocal

    proxy = ShadowsocksLocal(
        server_host=ip, server_port=port, password=pwd,
        local_host="127.0.0.1", local_port=0,
    )
    try:
        await proxy.start()
    except Exception as e:
        return False, f"中继启动失败 {type(e).__name__}"
    try:
        proc = await asyncio.create_subprocess_exec(
            curl, "--socks5-hostname", f"127.0.0.1:{proxy.listening_port}",
            "--connect-timeout", f"{timeout:g}", "--max-time", f"{timeout:g}",
            "--silent", "--show-error", GEO_URL,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
        )
        try:
            stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=timeout + 5)
        except asyncio.TimeoutError:
            proc.kill()
            await proc.wait()
            return False, "隧道超时"
        body = stdout.decode(errors="replace").strip()
        if not body.startswith("{"):
            err = stderr.decode(errors="replace").strip()[:60]
            return False, f"无响应 {err or 'empty'}"
        try:
            data = json.loads(body)
        except json.JSONDecodeError:
            return False, "响应非 JSON"
        if data.get("status") != "success":
            return False, f"geo 查询失败 {data.get('message', '')}"
        return True, data
    except Exception as e:
        return False, f"探测异常 {type(e).__name__}"
    finally:
        try:
            await proxy.close()
        except Exception:
            pass


async def _run(args) -> int:
    src = Path(args.file)
    if not src.is_absolute():
        src = ROOT / args.file
    if not src.exists():
        print(f"错误：候选文件不存在: {src}")
        return 2

    candidates = _load_candidates(src)
    if not candidates:
        print(f"错误：{src} 里没有可用格式的行")
        return 2

    curl = shutil.which("curl.exe") or shutil.which("curl")
    if curl is None:
        print("错误：curl 不在 PATH")
        return 2

    wanted = {c.strip().upper() for c in args.country.split(",") if c.strip()}
    want_any = "ANY" in wanted or "*" in wanted

    print(f"候选 {len(candidates)} 个 IP，并发 {args.concurrency}，超时 {args.timeout}s，"
          f"目标国家 {'任意（按实际归属分池）' if want_any else '/'.join(sorted(wanted))}\n")

    sem = asyncio.Semaphore(max(1, args.concurrency))
    ok_rows, fail_rows = [], []
    done = 0

    async def one(ip, port, method, pwd):
        nonlocal done
        result = (False, "未探测")
        async with sem:
            for _ in range(max(1, args.tries)):
                result = await _probe(curl, ip, port, pwd, args.timeout)
                if result[0]:
                    break
        done += 1
        if result[0]:
            data = result[1]
            cc = data.get("countryCode", "?")
            exit_ip = data.get("query", "?")
            good = want_any or cc.upper() in wanted
            tag = "OK  " if good else "GEO "
            print(f"  [{done}/{len(candidates)}] {tag} {ip}:{port}  出口 {exit_ip} {cc}")
            (ok_rows if good else fail_rows).append((ip, port, method, pwd, exit_ip, cc))
        else:
            print(f"  [{done}/{len(candidates)}] FAIL {ip}:{port}  {result[1]}")
            fail_rows.append((ip, port, method, pwd, "", ""))

    await asyncio.gather(*[one(*c) for c in candidates])

    print(f"\n验证结果: 可用 {len(ok_rows)} / 不可用 {len(fail_rows)} / 共 {len(candidates)}")

    if args.write and ok_rows:
        if args.pool:
            n_new, total, files = _merge_into_pool(ok_rows, pool_path=args.pool)
            print(f"已写入指定池 {args.pool}: 新增 {n_new} 个 IP，池内现有 {total} 个")
            for f in files:
                print(f"  {f}")
        else:
            groups = {}
            for row in ok_rows:
                cc = (row[5] or "XX").upper()
                groups.setdefault(None if cc == "US" else cc, []).append(row)
            for cc, rows in groups.items():
                n_new, total, files = _merge_into_pool(rows, cc)
                label = "美国池" if cc is None else f"{cc} 池"
                print(f"已写入{label}: 新增 {n_new} 个 IP，池内现有 {total} 个")
                for f in files:
                    print(f"  {f}")
    elif ok_rows:
        print("（未加 --write，代理池未改动）")

    if args.report:
        Path(args.report).write_text(
            json.dumps(
                [{"ip": r[0], "port": r[1], "method": r[2], "pwd": r[3],
                  "exit_ip": r[4], "country": r[5]} for r in ok_rows],
                ensure_ascii=False, indent=2,
            ), encoding="utf-8")
        print(f"明细已写入: {args.report}")

    return 0 if ok_rows else 1


def _merge_into_pool(rows, country=None, pool_path=None) -> tuple:
    """把通过验证的 IP 合并进对应国家的池文件（按 IP 去重，保留原行）。

    country=None → 美国主池 config/proxies.txt + config/all_ips.txt
    country="DE" → config/proxies_de.txt + config/all_ips_de.txt
    返回 (新增数, 池内总数, 写入文件列表)
    """
    cfg_dir = PROXY_POOL_FILE.parent
    if pool_path:
        targets = [Path(pool_path)]
        pool_label = Path(pool_path).stem
    elif country is None:
        targets = [PROXY_POOL_FILE, ALL_IPS_FILE]
        pool_label = "美国"
    else:
        targets = [cfg_dir / f"proxies_{country.lower()}.txt",
                   cfg_dir / f"all_ips_{country.lower()}.txt"]
        pool_label = country

    src = targets[1] if targets[1].exists() else targets[0]
    existing = {}
    if src.exists():
        for line in src.read_text(encoding="utf-8").splitlines():
            s = line.strip()
            if not s or s.startswith("#"):
                continue
            parsed = parse_ss_uri(s)
            if parsed:
                existing[parsed[0]] = s

    n_new = 0
    for ip, port, method, pwd, _exit_ip, _cc in rows:
        if ip in existing:
            continue
        existing[ip] = f"ss://{method}:{pwd}@{ip}:{port}"
        n_new += 1

    def _key(line: str):
        p = parse_ss_uri(line)[0].split(".")
        return tuple(int(x) for x in p)

    lines = sorted(set(existing.values()), key=_key)
    header = (
        f"# SS 代理池（{pool_label} · add_ips 合并后 {len(lines)} IP，隧道+出口归属已验证）\n"
        f"# 合并时间: {time.strftime('%Y-%m-%d %H:%M:%S')}\n"
        f"# 格式: ss://method:password@ip:port\n\n"
    )
    body = header + "\n".join(lines) + "\n"
    for t in targets:
        t.parent.mkdir(parents=True, exist_ok=True)
        t.write_text(body, encoding="utf-8")
    return n_new, len(lines), [str(t) for t in targets]


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="候选 IP 验证并入池")
    ap.add_argument("--file", required=True, help="候选文件（ss:// 或 ip:port:method:pwd）")
    ap.add_argument("--write", action="store_true", help="把通过验证的 IP 合并进代理池")
    ap.add_argument("--country", default="US",
                    help="要求出口国家代码，逗号分隔或 any（默认 US；any=按实际归属分池）")
    ap.add_argument("--pool", default="",
                    help="指定单一目标池文件（如 config/all_ips_de.txt）；省略则 US 进主池、其他国家进 all_ips_<cc>.txt")
    ap.add_argument("--timeout", type=float, default=8.0, help="单次探测超时秒（默认 8）")
    ap.add_argument("--tries", type=int, default=2, help="每个 IP 尝试次数（默认 2）")
    ap.add_argument("--concurrency", type=int, default=8, help="并发数（默认 8）")
    ap.add_argument("--report", default="", help="可用 IP 明细 JSON 输出路径")
    return asyncio.run(_run(ap.parse_args(argv)))


if __name__ == "__main__":
    sys.exit(main())
