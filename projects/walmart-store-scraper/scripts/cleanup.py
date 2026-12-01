"""数据清理 / 保留策略（任务、结果、事件、阶梯状态）。

设计原则：
- 默认 dry-run，只打印将删除的数量；
- 破坏性操作前自动备份数据库与状态文件到系统临时目录；
- 服务在跑时拒绝执行（避免删到运行中任务），除非显式 --allow-running；
- 可脚本化：`--tasks-before 2026-11-20 --events --results --yes`。

用法：
    python scripts/cleanup.py --all --dry-run
    python scripts/cleanup.py --all --yes
    python scripts/cleanup.py --tasks-before 2026-11-13 --results --events --yes
    python scripts/cleanup.py --ladder --yes
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import socket
import sqlite3
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from config.walmart_config import DATA_DIR, TASK_DB_FILE  # noqa: E402

RESULTS_DIR = DATA_DIR / "results"
EVENTS_DB = DATA_DIR / "events.db"
LADDER_STATE = DATA_DIR / "ladder_state.json"
LADDER_EVENTS = DATA_DIR / "ladder_events.jsonl"


def _port_open(port: int = 8018) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.settimeout(0.3)
        return s.connect_ex(("127.0.0.1", port)) == 0


def _backup(paths: list[Path]) -> Path:
    dest = Path(tempfile.gettempdir()) / f"wmt_cleanup_{time.strftime('%Y%m%d_%H%M%S')}"
    dest.mkdir(parents=True, exist_ok=True)
    for p in paths:
        if p.exists() and p.is_file():
            shutil.copy2(p, dest / p.name)
    return dest


def _task_counts(conn: sqlite3.Connection) -> tuple[int, dict]:
    total = conn.execute("select count(*) from collect_tasks").fetchone()[0]
    by = dict(conn.execute("select status,count(*) from collect_tasks group by status"))
    return total, by


def clean(args) -> int:
    if _port_open(8018) and not args.allow_running:
        print("[ABORT] 8018 仍在监听：先停服务再清理（或加 --allow-running 自行承担风险）")
        return 1
    if not TASK_DB_FILE.exists():
        print(f"[ABORT] 任务库不存在: {TASK_DB_FILE}")
        return 1

    conn = sqlite3.connect(TASK_DB_FILE)
    total, by = _task_counts(conn)
    where, params = "1=1", []
    if not args.all:
        if not args.tasks_before:
            print("[ABORT] 需要 --all 或 --tasks-before YYYY-MM-DD")
            return 1
        where = "date(created_at) < date(?) AND status NOT IN ('pending','running')"
        params = [args.tasks_before]
    n_del = conn.execute(f"select count(*) from collect_tasks where {where}", params).fetchone()[0]
    refs = [r[0] for r in conn.execute(
        f"select id from collect_tasks where {where}", params)]
    print(f"[TASKS] total={total} by_status={by} -> 删除 {n_del}（条件: {where}）")

    result_files = sorted(RESULTS_DIR.glob("*.json")) if RESULTS_DIR.exists() else []
    del_results = []
    if args.results or args.all:
        if args.all:
            del_results = result_files
        else:
            keep = {str(i) for i in refs}
            del_results = [f for f in result_files if f.stem in keep]
    print(f"[RESULTS] 现有 {len(result_files)} 个，删除 {len(del_results)} 个")

    ev_count = 0
    if EVENTS_DB.exists():
        e = sqlite3.connect(EVENTS_DB)
        ev_count = e.execute("select count(*) from events").fetchone()[0]
        e.close()
    ladder_n = 0
    if LADDER_STATE.exists():
        try:
            ladder_n = len(json.loads(LADDER_STATE.read_text(encoding="utf-8")))
        except Exception:
            ladder_n = 0
    print(f"[EVENTS] 现有 {ev_count} 条{'（将清空）' if args.events else ''}")
    print(f"[LADDER] 现有 {ladder_n} 条状态{'（将重置）' if args.ladder else ''}")

    if args.dry_run:
        print("[DRY-RUN] 未做任何修改")
        conn.close()
        return 0

    if not args.yes:
        print("[ABORT] 破坏性操作需加 --yes")
        conn.close()
        return 1

    backup_paths = [TASK_DB_FILE, EVENTS_DB, LADDER_STATE, LADDER_EVENTS]
    if not args.no_backup:
        dest = _backup(backup_paths)
        print(f"[BACKUP] -> {dest}")

    if n_del:
        conn.execute(f"delete from collect_tasks where {where}", params)
        # 台账跟随任务清理（掉的只是关联行，被拒条目不受影响）
        try:
            conn.execute("delete from batch_items where task_id is not null "
                         "and task_id not in (select id from collect_tasks)")
        except sqlite3.OperationalError:
            pass
    if args.all:
        for t in ("batch_items", "batches", "callback_outbox"):
            try:
                conn.execute(f"delete from {t}")
            except sqlite3.OperationalError:
                pass
    if args.vacuum:
        conn.commit()
        conn.execute("vacuum")
    conn.commit()
    try:
        conn.execute("delete from sqlite_sequence where name in "
                     "('collect_tasks','batches')")
        conn.commit()
    except sqlite3.OperationalError:
        pass
    conn.close()
    print(f"[TASKS] 已删除 {n_del}")

    removed = 0
    for f in del_results:
        try:
            f.unlink()
            removed += 1
        except OSError:
            pass
    print(f"[RESULTS] 已删除 {removed}")

    if args.events and EVENTS_DB.exists():
        e = sqlite3.connect(EVENTS_DB)
        e.execute("delete from events")
        e.commit()
        try:
            e.execute("delete from sqlite_sequence where name='events'")
            e.commit()
        except sqlite3.OperationalError:
            pass
        if args.vacuum:
            e.execute("vacuum")
        e.close()
        print(f"[EVENTS] 已清空 {ev_count} 条")

    if args.ladder:
        if LADDER_STATE.exists():
            LADDER_STATE.write_text("{}", encoding="utf-8")
        if LADDER_EVENTS.exists():
            LADDER_EVENTS.write_text("", encoding="utf-8")
        print("[LADDER] 已重置")
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description="清理任务/结果/事件/阶梯状态")
    ap.add_argument("--all", action="store_true", help="删除全量任务（含 batch）")
    ap.add_argument("--tasks-before", default=None,
                    help="删除该日期之前的终态任务，如 2026-11-13")
    ap.add_argument("--results", action="store_true", help="删除被删任务对应的结果文件")
    ap.add_argument("--events", action="store_true", help="清空事件库")
    ap.add_argument("--ladder", action="store_true", help="重置阶梯状态/历史")
    ap.add_argument("--vacuum", action="store_true", help="清理后 VACUUM 压缩数据库")
    ap.add_argument("--dry-run", action="store_true", help="只统计不删除")
    ap.add_argument("--yes", action="store_true", help="确认执行")
    ap.add_argument("--allow-running", action="store_true", help="服务在跑也允许（不推荐）")
    ap.add_argument("--no-backup", action="store_true", help="跳过备份")
    args = ap.parse_args()
    return clean(args)


if __name__ == "__main__":
    sys.exit(main())
