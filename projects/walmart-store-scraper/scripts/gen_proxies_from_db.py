# scripts/gen_proxies_from_db.py
"""从 MySQL accounts 表拉取 SS 代理凭证，按块结构生成全量代理池。

背景：
- 代理来源：美国站买家账号绑定的 SS 线路（同段 IP 共用同一密码/端口/加密方式）
- 段内结构（2026-11-12 实测）：C 段按 16-IP 块分配，每块可用尾号 [16k+2, 16k+14]
  （k=0..15，即 .2-.14 / .18-.30 / ... / .242-.254），并非整段 240 个全通；
  DB 种子 IP 一定保留
- 输出：config/proxies.txt（主列表）+ config/all_ips.txt（全量池，采集优先加载）

用法：
    python main.py gen-proxies                          # 默认块结构生成
    python scripts/gen_proxies_from_db.py --flat --start 2 --end 241   # 旧的扁平模式

凭证来源：config/alexa_db.json（不入库；字段 host/user/password/database/port），
找不到该文件时可用环境变量 ALEXA_DB_HOST 等覆盖。

生成后建议：python main.py proxy-check --scan-blocks --prune
（每块抽 1 个探测，剔除死块；勿对全池做无间隔批量扫描）。
"""
from __future__ import annotations

import argparse
import os
import sys
from collections import defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))


def _load_mysql_config() -> dict:
    """优先读 config/alexa_db.json；缺失时读 ALEXA_DB_* 环境变量。"""
    cfg: dict = {}
    cfg_file = ROOT / "config" / "alexa_db.json"
    if cfg_file.exists():
        try:
            import json
            cfg.update(json.loads(cfg_file.read_text(encoding="utf-8")) or {})
        except Exception as e:
            print(f"[WARN] 解析 {cfg_file} 失败: {e}")
    env_map = {
        "host": "ALEXA_DB_HOST", "user": "ALEXA_DB_USER",
        "password": "ALEXA_DB_PASSWORD", "database": "ALEXA_DB_NAME",
        "port": "ALEXA_DB_PORT",
    }
    for k, env in env_map.items():
        if os.environ.get(env):
            cfg[k] = os.environ[env]
    if not cfg.get("host"):
        print(f"错误：找不到数据库配置（需要 {cfg_file} 或 ALEXA_DB_* 环境变量）")
        sys.exit(1)
    if str(cfg.get("port", "")).isdigit():
        cfg["port"] = int(cfg["port"])
    return cfg


def _load_extra_segments(extra_file: Path) -> dict:
    """读取 config/extra_segments.json → {seg: {"creds": set, "blocks": set}}"""
    out: dict = {}
    if not extra_file.exists():
        return out
    try:
        import json
        extra = json.loads(extra_file.read_text(encoding="utf-8"))
    except Exception as e:
        print(f"[WARN] 读取 {extra_file} 失败: {e}")
        return out
    for e in extra or []:
        seg = str(e.get("segment", "")).strip()
        pwd = str(e.get("password", "")).strip()
        if not seg or not pwd:
            continue
        cred = (str(int(e.get("port", 8089))), pwd, str(e.get("method", "aes-256-cfb")))
        g = out.setdefault(seg, {"creds": set(), "blocks": set()})
        g["creds"].add(cred)
        for b in e.get("blocks", []) or []:
            g["blocks"].add(int(b))
    return out


def _append_extra() -> int:
    """把 extra_segments.json 的块 IP 追加进现有池（去重，幂等）。"""
    from config.walmart_config import ALL_IPS_FILE, PROXY_POOL_FILE
    from utils.ss_proxy_manager import parse_ss_uri

    extra = _load_extra_segments(ROOT / "config" / "extra_segments.json")
    if not extra:
        print("extra_segments.json 为空或不存在")
        return 1

    existing: dict = {}   # ip -> line
    src = ALL_IPS_FILE if ALL_IPS_FILE.exists() else PROXY_POOL_FILE
    if src.exists():
        for line in src.read_text(encoding="utf-8").splitlines():
            s = line.strip()
            if not s or s.startswith("#"):
                continue
            parsed = parse_ss_uri(s)
            if parsed:
                existing[parsed[0]] = s

    added = 0
    for seg, info in extra.items():
        port, pwd, method = sorted(info["creds"])[0]
        blocks = info["blocks"] or {16 * k + 2 for k in range(16)}
        for b in sorted(blocks):
            for o in range(int(b), int(b) + 13):
                ip = f"{seg}.{o}"
                if ip in existing:
                    continue
                existing[ip] = f"ss://{method}:{pwd}@{ip}:{port}"
                added += 1

    # 按段/尾号排序输出
    def _key(line: str):
        ip = parse_ss_uri(line)[0]
        p = ip.split(".")
        return (int(p[0]), int(p[1]), int(p[2]), int(p[3]))

    import time as _t
    lines = sorted(existing.values(), key=_key)
    header = (
        f"# SS 代理池（append-extra 合并后 {len(lines)} IP）\n"
        f"# 合并时间: {_t.strftime('%Y-%m-%d %H:%M:%S')}\n"
        f"# 格式: ss://method:password@ip:port\n\n"
    )
    body = header + "\n".join(lines) + "\n"
    PROXY_POOL_FILE.write_text(body, encoding="utf-8")
    ALL_IPS_FILE.write_text(body, encoding="utf-8")
    print(f"扩展批次合并完成: 新增 {added} 个 IP，池内共 {len(lines)} 个")
    print(f"已写入: {PROXY_POOL_FILE} / {ALL_IPS_FILE}")
    print("下一步: python main.py proxy-check --scan-ips --ss --check-url https://www.walmart.com/")
    return 0


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--site", default="us", help="账号站点过滤（默认 us，Walmart 需美国 IP）")
    ap.add_argument("--flat", action="store_true",
                    help="旧的扁平模式（尾号 start~end 全生成，默认关闭）")
    ap.add_argument("--start", type=int, default=2, help="扁平模式起始尾号（默认 2）")
    ap.add_argument("--end", type=int, default=241, help="扁平模式结束尾号（默认 241）")
    ap.add_argument("--append-extra", action="store_true",
                    help="只把 config/extra_segments.json 的块 IP 合并进现有池（不查数据库）")
    ap.add_argument("--status", default="", help="账号状态过滤（默认不过滤）")
    args = ap.parse_args(argv)

    if args.append_extra:
        return _append_extra()

    import pymysql

    cfg = _load_mysql_config()
    cfg.setdefault("port", 3306)
    cfg.setdefault("charset", "utf8mb4")
    cfg.setdefault("connect_timeout", 8)
    cfg.setdefault("read_timeout", 30)
    conn = pymysql.connect(**cfg)
    cur = conn.cursor()

    sql = (
        "SELECT vpn_line, ss_port, ss_pwd, ss_method FROM accounts "
        "WHERE site=%s AND vpn_line IS NOT NULL AND vpn_line <> '' "
        "AND ss_pwd IS NOT NULL AND ss_pwd <> ''"
    )
    params: list = [args.site]
    if args.status:
        sql += " AND status=%s"
        params.append(args.status)
    cur.execute(sql, params)
    rows = cur.fetchall()
    conn.close()
    print(f"拉取到 {len(rows)} 条 {args.site} 站 SS 线路记录")

    # 按 C 段聚合：seg -> {cred: (port, pwd, method), seeds: set(last_octet), blocks: set(block_start)}
    segments = defaultdict(lambda: {"cred": None, "creds": set(), "seeds": set(), "blocks": set()})
    bad_lines = 0
    for vpn_line, port, pwd, method in rows:
        ip = str(vpn_line).strip()
        parts = ip.split(".")
        if len(parts) != 4 or not all(p.isdigit() for p in parts):
            bad_lines += 1
            continue
        seg = ".".join(parts[:3])
        cred = (str(int(float(port or 8089))), str(pwd), str(method or "aes-256-cfb"))
        segments[seg]["creds"].add(cred)
        segments[seg]["seeds"].add(int(parts[3]))
    if bad_lines:
        print(f"[WARN] 跳过 {bad_lines} 条非法 IP 记录")

    # ---- 扩展批次：config/extra_segments.json（面板/手工维护的段凭证）----
    # 格式: [{"segment":"104.221.131","password":"xxx","port":8089,
    #         "method":"aes-256-cfb","blocks":[50]}]   blocks=块起始尾号(16k+2)，省略=全块
    extra_file = ROOT / "config" / "extra_segments.json"
    extra_seg_count = 0
    if extra_file.exists():
        try:
            import json
            extra = json.loads(extra_file.read_text(encoding="utf-8"))
            for e in extra or []:
                seg = str(e.get("segment", "")).strip()
                pwd = str(e.get("password", "")).strip()
                if not seg or not pwd:
                    continue
                cred = (str(int(e.get("port", 8089))), pwd,
                        str(e.get("method", "aes-256-cfb")))
                segments[seg]["creds"].add(cred)
                for b in e.get("blocks", []) or []:
                    segments[seg]["blocks"].add(int(b))
                extra_seg_count += 1
            print(f"已合并扩展批次: {extra_seg_count} 段（{extra_file.name}）")
        except Exception as e:
            print(f"[WARN] 读取 {extra_file} 失败: {e}")

    # 一个段出现多组凭证：取出现次数无法判断时用第一组并告警
    lines: list = []
    multi_cred = []
    for seg in sorted(segments):
        info = segments[seg]
        creds = sorted(info["creds"])
        if len(creds) > 1:
            multi_cred.append(seg)
        port, pwd, method = creds[0]
        if args.flat:
            octets = sorted(set(range(args.start, args.end + 1)) | info["seeds"])
        else:
            # 块结构：每 16 个 IP 一块，块内可用尾号 [16k+2, 16k+14]，k=0..15
            # （2026-11-12 实测 66.254.182.x 整段扫描：存活 .18-.30/.98-.110/.114-.126/.242-.254）
            if info["blocks"]:
                # 扩展批次指定了块起始尾号：只生成这些块
                block_octets = {o for b in info["blocks"] for o in range(int(b), int(b) + 13)}
            else:
                block_octets = {o for k in range(16) for o in range(16 * k + 2, 16 * k + 15)}
            octets = sorted(block_octets | info["seeds"])
        for o in octets:
            lines.append(f"ss://{method}:{pwd}@{seg}.{o}:{port}")
        info["cred"] = (port, pwd, method)

    if multi_cred:
        print(f"[WARN] {len(multi_cred)} 个段存在多组凭证（已取字典序第一组）: {multi_cred}")

    proxies_file = ROOT / "config" / "proxies.txt"
    all_ips_file = ROOT / "config" / "all_ips.txt"
    mode_note = "扁平 2~241" if args.flat else "16-IP 块结构 [16k+2,16k+14]"
    header = (
        f"# SS 代理池：由 gen_proxies_from_db.py 生成（site={args.site}，{mode_note} + DB 种子 IP）\n"
        f"# 段数: {len(segments)}  总 IP 数: {len(lines)}\n"
        f"# 建议随后执行: python main.py proxy-check --scan-blocks --prune\n"
        f"# 格式: ss://method:password@ip:port\n\n"
    )
    proxies_file.write_text(header + "\n".join(lines) + "\n", encoding="utf-8")
    all_ips_file.write_text(header + "\n".join(lines) + "\n", encoding="utf-8")

    print(f"段数: {len(segments)}，总 IP 数: {len(lines)}")
    print(f"已写入: {proxies_file}")
    print(f"已写入: {all_ips_file}")
    for seg in sorted(segments):
        port, pwd, method = segments[seg]["cred"]
        pwd_show = (pwd[:3] + "***" + pwd[-2:]) if len(pwd) > 6 else "***"
        seeds = sorted(segments[seg]["seeds"])
        print(f"  {seg}.x  port={port} pwd={pwd_show} method={method} "
              f"种子尾号={seeds[:6]}{'...' if len(seeds) > 6 else ''}")
    print("\n下一步：python main.py proxy-check --scan-blocks --prune  # 按块探测剔除死块")
    return 0


if __name__ == "__main__":
    sys.exit(main())
