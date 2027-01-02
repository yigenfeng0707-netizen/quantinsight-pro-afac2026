#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""容器运行监控（Spec §九 DoD 7：容器 RSS 峰值在预算内；连接数与慢查询有监控）。

输出为**单行结构化日志**（前缀 ``[mon] ``，后接 JSON），由 entrypoint 在 PG 模式下后台启动，
随容器日志一起被平台采集（ModelScope ``logs/run``）；不落库、不发外部请求、任何采集失败都
只记录在 ``errors`` 里，绝不让监控拖垮应用（fail-open）。

采样字段（每 tick 一条）::

    {"seq":1,"ts":"2027-01-02T07:40:20Z","app_pid":399,
     "rss":{"app_kb":..,"pg_kb":..,"pg_procs":..,"container_current_kb":..,
            "container_peak_kb":..,"mem_total_kb":..,"budget_mb":4096,"within_budget":true},
     "pg":{"connections":{"total":..,"active":..,"idle":..,"idle_in_transaction":..,"by_state":{...}},
           "max_connections":100,"slow_ms":1000,"slow_count":0,
           "slow":[{"pid":..,"state":"active","dur_ms":..,"query":".."}]},
     "errors":[]}

退出/终止时再发一条汇总 ``{"final":true,"samples":N,"peaks":{...},"uptime_s":..}``。

用法::

    python scripts/pg_monitor.py --once                     # 采一次即退（本地演练/测试）
    python scripts/pg_monitor.py --watch --app-pid 399      # entrypoint 后台守护（QI_MON_INTERVAL 默认 60s）
    python scripts/pg_monitor.py --once --dsn postgresql://... --app-pid 1 --budget-mb 512

环境变量：QI_MON_INTERVAL(60) QI_SLOW_MS(1000) QI_RSS_BUDGET_MB(4096) QI_PG_PORT(5432) QI_PG_DB(qi)
连接串：``--dsn`` > ``QI_PG_ADMIN_DSN`` > 由 ``QI_PG_ADMIN_PW`` 拼 admin DSN > ``QI_PG_DSN``；
口令绝不打印。
"""
from __future__ import annotations

import argparse
import json
import os
import re
import signal
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

PREFIX = "[mon]"
DEFAULT_INTERVAL_S = 60.0
DEFAULT_SLOW_MS = 1000
DEFAULT_BUDGET_MB = 4096
SLOW_QUERY_MAX_CHARS = 120
SLOW_QUERY_TOP_N = 5

_VM_RSS_RE = re.compile(r"^VmRSS:\s+(\d+)\s+kB\s*$", re.MULTILINE)


def _now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _read_text(path: str) -> str:
    try:
        return Path(path).read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""


def _to_int(text: str):
    try:
        return int(text.strip())
    except (ValueError, AttributeError):
        return None


def parse_vm_rss_kb(status_text: str):
    """从 /proc/<pid>/status 文本解析 VmRSS（kB）；缺失返回 None。"""
    m = _VM_RSS_RE.search(status_text or "")
    return int(m.group(1)) if m else None


def read_proc_rss_kb(pid) -> "int | None":
    """读取指定进程 RSS（kB）；进程不存在/无权限返回 None。"""
    try:
        pid = int(pid)
    except (TypeError, ValueError):
        return None
    if pid <= 0:
        return None
    return parse_vm_rss_kb(_read_text(f"/proc/{pid}/status"))


def read_container_memory_kb() -> dict:
    """cgroup 内存（v2 优先，回退 v1）与 /proc/meminfo 总量，单位 kB。"""
    cur = _to_int(_read_text("/sys/fs/cgroup/memory.current"))
    if cur is None:
        cur = _to_int(_read_text("/sys/fs/cgroup/memory/memory.usage_in_bytes"))
    peak = _to_int(_read_text("/sys/fs/cgroup/memory.peak"))
    if peak is None:
        peak = _to_int(_read_text("/sys/fs/cgroup/memory/memory.max_usage_in_bytes"))
    total = None
    m = re.search(r"^MemTotal:\s+(\d+)\s+kB", _read_text("/proc/meminfo"), re.MULTILINE)
    if m:
        total = int(m.group(1))
    return {
        "current_kb": None if cur is None else cur // 1024,
        "peak_kb": None if peak is None else peak // 1024,
        "mem_total_kb": total,
    }


def sum_pg_rss_kb() -> tuple:
    """汇总所有 postgres 进程的 RSS（kB）与进程数；/proc 不可用时返回 (None, 0)。"""
    total, count = 0, 0
    try:
        entries = os.listdir("/proc")
    except OSError:
        return None, 0
    for name in entries:
        if not name.isdigit():
            continue
        comm = _read_text(f"/proc/{name}/comm").strip()
        if comm not in ("postgres", "postgres: "):
            # 某些内核 comm 截断为 "postgres"；子进程 comm 可能为 "postgres" 或 "postmaster"
            if not comm.startswith("postgres"):
                continue
        rss = read_proc_rss_kb(name)
        if rss is not None:
            total += rss
            count += 1
    if count == 0:
        return None, 0
    return total, count


def resolve_dsn(explicit: "str | None" = None) -> str:
    """连接串解析：显式 > QI_PG_ADMIN_DSN > QI_PG_ADMIN_PW 拼装 > QI_PG_DSN。空串表示不采 PG。"""
    if explicit:
        return explicit
    env = os.environ
    if env.get("QI_PG_ADMIN_DSN"):
        return env["QI_PG_ADMIN_DSN"]
    pw = env.get("QI_PG_ADMIN_PW")
    if pw:
        port = env.get("QI_PG_PORT", "5432")
        db = env.get("QI_PG_DB", "qi")
        return f"postgresql://postgres:{pw}@127.0.0.1:{port}/{db}"
    return env.get("QI_PG_DSN", "")


def _clean_query(q) -> str:
    s = re.sub(r"\s+", " ", str(q or "")).strip()
    return s[:SLOW_QUERY_MAX_CHARS]


def collect_pg(dsn: str, dbname: str, slow_ms: int, *, connect_timeout: int = 3) -> dict:
    """采集 PG 连接数与慢查询（只读 pg_stat_activity；失败记 errors 不抛）。"""
    out = {
        "connections": {"total": 0, "active": 0, "idle": 0, "idle_in_transaction": 0, "by_state": {}},
        "max_connections": None,
        "slow_ms": int(slow_ms),
        "slow_count": 0,
        "slow": [],
        "errors": [],
    }
    if not dsn:
        out["errors"].append("pg_dsn_missing")
        return out
    try:
        import psycopg  # 延迟导入：sqlite 模式/无 psycopg 环境不报错
    except Exception as e:  # noqa: BLE001
        out["errors"].append(f"psycopg_import: {type(e).__name__}")
        return out
    try:
        with psycopg.connect(dsn, connect_timeout=connect_timeout, autocommit=True) as conn:
            with conn.cursor() as cur:
                cur.execute("SHOW max_connections")
                row = cur.fetchone()
                out["max_connections"] = int(row[0]) if row else None
                cur.execute(
                    "SELECT COALESCE(state, 'unknown') AS st, count(*) "
                    "FROM pg_stat_activity WHERE datname = %s GROUP BY 1",
                    (dbname,),
                )
                by_state = {str(r[0]): int(r[1]) for r in cur.fetchall()}
                out["connections"]["by_state"] = by_state
                out["connections"]["total"] = int(sum(by_state.values()))
                out["connections"]["active"] = int(by_state.get("active", 0))
                out["connections"]["idle"] = int(by_state.get("idle", 0))
                out["connections"]["idle_in_transaction"] = int(by_state.get("idle in transaction", 0))
                slow_where = (
                    "datname = %s AND state = 'active' AND pid <> pg_backend_pid() "
                    "AND query_start IS NOT NULL "
                    "AND clock_timestamp() - query_start > (%s * interval '1 millisecond')"
                )
                cur.execute(f"SELECT count(*) FROM pg_stat_activity WHERE {slow_where}", (dbname, slow_ms))
                row = cur.fetchone()
                out["slow_count"] = int(row[0]) if row else 0
                if out["slow_count"]:
                    cur.execute(
                        "SELECT pid, state, "
                        "EXTRACT(EPOCH FROM (clock_timestamp() - query_start)) * 1000.0 AS dur_ms, "
                        "left(query, 400) AS q "
                        f"FROM pg_stat_activity WHERE {slow_where} "
                        "ORDER BY dur_ms DESC LIMIT %s",
                        (dbname, slow_ms, SLOW_QUERY_TOP_N),
                    )
                    for pid, state, dur_ms, q in cur.fetchall():
                        out["slow"].append({
                            "pid": int(pid),
                            "state": str(state),
                            "dur_ms": round(float(dur_ms or 0.0), 1),
                            "query": _clean_query(q),
                        })
    except Exception as e:  # noqa: BLE001 - 监控 fail-open
        out["errors"].append(f"pg_query: {type(e).__name__}: {str(e)[:160]}")
    return out


def collect_sample(seq: int, *, app_pid=None, dsn: str = "", dbname: str = "qi",
                   slow_ms: int = DEFAULT_SLOW_MS, budget_mb: int = DEFAULT_BUDGET_MB) -> dict:
    """采集一次完整样本（纯只读，任何子项失败只落 errors）。"""
    errors: list = []
    mem = read_container_memory_kb()
    app_kb = read_proc_rss_kb(app_pid) if app_pid else None
    try:
        pg_kb, pg_procs = sum_pg_rss_kb()
    except Exception as e:  # noqa: BLE001
        pg_kb, pg_procs = None, 0
        errors.append(f"proc_pg_rss: {type(e).__name__}")
    within = None
    if mem.get("peak_kb") is not None and budget_mb:
        within = bool(mem["peak_kb"] <= int(budget_mb) * 1024)
    pg = collect_pg(dsn, dbname, slow_ms)
    errors.extend(pg.get("errors", []))
    return {
        "seq": int(seq),
        "ts": _now_iso(),
        "app_pid": int(app_pid) if app_pid else None,
        "rss": {
            "app_kb": app_kb,
            "pg_kb": pg_kb,
            "pg_procs": pg_procs,
            "container_current_kb": mem.get("current_kb"),
            "container_peak_kb": mem.get("peak_kb"),
            "mem_total_kb": mem.get("mem_total_kb"),
            "budget_mb": int(budget_mb),
            "within_budget": within,
        },
        "pg": {k: v for k, v in pg.items() if k != "errors"},
        "errors": errors,
    }


def emit(obj: dict) -> None:
    print(PREFIX + " " + json.dumps(obj, ensure_ascii=False, separators=(",", ":")), flush=True)


def _update_peaks(peaks: dict, sample: dict) -> None:
    rss = sample.get("rss") or {}
    for key in ("app_kb", "pg_kb", "container_peak_kb"):
        v = rss.get(key)
        if isinstance(v, (int, float)) and v > peaks.get(key, 0):
            peaks[key] = int(v)


def _watch(args, dsn: str, dbname: str) -> int:
    stop = {"flag": False}

    def _on_sig(signum, frame):  # noqa: ARG001
        stop["flag"] = True

    for sig in (signal.SIGTERM, signal.SIGINT):
        try:
            signal.signal(sig, _on_sig)
        except Exception:  # noqa: BLE001 - 非主线程/平台不支持时忽略
            pass
    peaks = {"app_kb": 0, "pg_kb": 0, "container_peak_kb": 0}
    seq = 0
    started = time.monotonic()
    interval = max(0.05, float(args.interval))
    while True:
        seq += 1
        sample = collect_sample(seq, app_pid=args.app_pid, dsn=dsn, dbname=dbname,
                                slow_ms=args.slow_ms, budget_mb=args.budget_mb)
        _update_peaks(peaks, sample)
        emit(sample)
        if args.max_samples and seq >= args.max_samples:
            break
        if stop["flag"]:
            break
        deadline = time.monotonic() + interval
        while time.monotonic() < deadline and not stop["flag"]:
            time.sleep(min(0.25, max(0.0, deadline - time.monotonic())))
        if stop["flag"]:
            break
    emit({
        "final": True,
        "samples": seq,
        "peaks": {k: (v if v else None) for k, v in peaks.items()},
        "budget_mb": int(args.budget_mb),
        "within_budget": (peaks["container_peak_kb"] <= int(args.budget_mb) * 1024
                          if peaks["container_peak_kb"] else None),
        "uptime_s": round(time.monotonic() - started, 1),
    })
    return 0


def main(argv=None) -> int:
    env = os.environ
    ap = argparse.ArgumentParser(description="QuantInsight 容器运行监控（[mon] 结构化日志，DoD 7）")
    ap.add_argument("--watch", action="store_true", help="常驻采样（entrypoint 后台守护）")
    ap.add_argument("--once", action="store_true", help="采一次即退（默认行为；显式写出便于脚本可读）")
    ap.add_argument("--interval", type=float, default=float(env.get("QI_MON_INTERVAL", DEFAULT_INTERVAL_S)),
                    help="采样间隔秒（默认 QI_MON_INTERVAL=60）")
    ap.add_argument("--slow-ms", type=int, default=int(env.get("QI_SLOW_MS", DEFAULT_SLOW_MS)),
                    help="慢查询阈值毫秒（默认 QI_SLOW_MS=1000）")
    ap.add_argument("--budget-mb", type=int, default=int(env.get("QI_RSS_BUDGET_MB", DEFAULT_BUDGET_MB)),
                    help="容器 RSS 峰值预算 MB（默认 QI_RSS_BUDGET_MB=4096）")
    ap.add_argument("--app-pid", type=int, default=_to_int(env.get("QI_APP_PID", "")),
                    help="streamlit 进程 pid（缺省取 QI_APP_PID；不可得时 app_kb=null）")
    ap.add_argument("--dsn", default="", help="PG 连接串（缺省按 QI_PG_ADMIN_DSN/QI_PG_ADMIN_PW/QI_PG_DSN 解析）")
    ap.add_argument("--db", default=env.get("QI_PG_DB", "qi"), help="要统计连接的库名（默认 qi）")
    ap.add_argument("--max-samples", type=int, default=0, help="仅 --watch：采 N 次后退出（测试/有限运行）")
    args = ap.parse_args(argv)

    dsn = resolve_dsn(args.dsn)
    if args.watch:
        return _watch(args, dsn, args.db)
    sample = collect_sample(1, app_pid=args.app_pid, dsn=dsn, dbname=args.db,
                            slow_ms=args.slow_ms, budget_mb=args.budget_mb)
    emit(sample)
    return 0


if __name__ == "__main__":
    sys.exit(main())
