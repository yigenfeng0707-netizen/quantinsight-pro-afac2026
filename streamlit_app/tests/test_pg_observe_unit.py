# -*- coding: utf-8 -*-
"""QI-DL-052 / DoD 7：线上影子比对脚本（pg_shadow_diff）与运行监控脚本（pg_monitor）单测。

- 纯函数/合成输入：不依赖 PG；
- 真实 PG 集成：需 QI_TEST_PG_DSN（CI db-gates service container / 本地 docker PG），否则跳过；
- CLI 行为用子进程验证（--once / --watch --max-samples / 缺 DSN 退出码），并断言口令不落日志。
"""
from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

APP_DIR = Path(__file__).resolve().parents[1]
SCRIPTS = APP_DIR / "scripts"
MONITOR = SCRIPTS / "pg_monitor.py"
SHADOW = SCRIPTS / "pg_shadow_diff.py"
SHADOW_DB = APP_DIR / "db" / "shadow_diff.py"

PG_DSN = os.environ.get("QI_TEST_PG_DSN", "").strip()
SQLITE_DB = os.environ.get("QI_TEST_PG_SQLITE_DB", "").strip()


def _load(path: Path, name: str):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


# ---------------------------------------------------------------- pg_monitor

def test_parse_vm_rss_kb_and_missing():
    mon = _load(MONITOR, "pg_monitor_under_test_1")
    text = "Name:\tpython\nVmPeak:\t 999999 kB\nVmRSS:\t  123456 kB\nThreads:\t3\n"
    assert mon.parse_vm_rss_kb(text) == 123456
    assert mon.parse_vm_rss_kb("Name:\tpython\n") is None
    assert mon.parse_vm_rss_kb("") is None
    assert mon.read_proc_rss_kb("not-a-pid") is None
    assert mon.read_proc_rss_kb(0) is None
    assert mon.read_proc_rss_kb(-5) is None


def test_resolve_dsn_precedence(monkeypatch):
    mon = _load(MONITOR, "pg_monitor_under_test_2")
    for k in ("QI_PG_ADMIN_DSN", "QI_PG_ADMIN_PW", "QI_PG_DSN", "QI_PG_PORT", "QI_PG_DB"):
        monkeypatch.delenv(k, raising=False)
    assert mon.resolve_dsn() == ""
    monkeypatch.setenv("QI_PG_DSN", "postgresql://app@h/qi")
    assert mon.resolve_dsn() == "postgresql://app@h/qi"
    monkeypatch.setenv("QI_PG_ADMIN_PW", "pw")
    monkeypatch.setenv("QI_PG_PORT", "5433")
    monkeypatch.setenv("QI_PG_DB", "qidb")
    assert mon.resolve_dsn() == "postgresql://postgres:pw@127.0.0.1:5433/qidb"
    monkeypatch.setenv("QI_PG_ADMIN_DSN", "postgresql://postgres:x@127.0.0.1:1/qi")
    assert mon.resolve_dsn() == "postgresql://postgres:x@127.0.0.1:1/qi"
    assert mon.resolve_dsn("postgresql://explicit@h/db") == "postgresql://explicit@h/db"


def test_collect_sample_budget_and_error_propagation(monkeypatch):
    mon = _load(MONITOR, "pg_monitor_under_test_3")
    monkeypatch.setattr(mon, "read_container_memory_kb", lambda: {
        "current_kb": 1024, "peak_kb": 3 * 1024, "mem_total_kb": 16 * 1024 * 1024})
    monkeypatch.setattr(mon, "read_proc_rss_kb", lambda pid: 500)
    monkeypatch.setattr(mon, "sum_pg_rss_kb", lambda: (2048, 4))
    monkeypatch.setattr(mon, "collect_pg", lambda dsn, dbname, slow_ms, **kw: {
        "connections": {"total": 2, "active": 1, "idle": 1, "idle_in_transaction": 0, "by_state": {"active": 1, "idle": 1}},
        "max_connections": 100, "slow_ms": slow_ms, "slow_count": 0, "slow": [],
        "errors": ["pg_query: OperationalError: boom"],
    })
    over = mon.collect_sample(7, app_pid=123, dsn="dsn", dbname="qi", slow_ms=500, budget_mb=2)
    assert over["seq"] == 7 and over["app_pid"] == 123
    assert over["rss"]["app_kb"] == 500 and over["rss"]["pg_kb"] == 2048 and over["rss"]["pg_procs"] == 4
    assert over["rss"]["within_budget"] is False
    assert over["errors"] == ["pg_query: OperationalError: boom"]  # fail-open：错误只记录
    assert over["pg"]["connections"]["total"] == 2 and over["pg"]["max_connections"] == 100
    under = mon.collect_sample(8, app_pid=123, dsn="dsn", dbname="qi", slow_ms=500, budget_mb=4)
    assert under["rss"]["within_budget"] is True


def test_collect_pg_missing_or_unreachable_dsn_is_fail_open():
    mon = _load(MONITOR, "pg_monitor_under_test_4")
    out = mon.collect_pg("", "qi", 1000)
    assert out["errors"] == ["pg_dsn_missing"]
    assert out["connections"]["total"] == 0 and out["slow"] == []
    out2 = mon.collect_pg("postgresql://postgres:secretpw@127.0.0.1:1/qi", "qi", 1000, connect_timeout=1)
    assert out2["errors"]  # 连接失败如实记录，不抛异常
    assert "secretpw" not in json.dumps(out2, ensure_ascii=False)


def test_monitor_cli_once_emits_single_mon_json_line_without_secret():
    dsn = "postgresql://postgres:topsecretpw@127.0.0.1:1/qi"
    env = dict(os.environ)
    for k in ("QI_PG_ADMIN_DSN", "QI_PG_ADMIN_PW", "QI_PG_DSN", "QI_PG_RO_DSN"):
        env.pop(k, None)
    r = subprocess.run(
        [sys.executable, str(MONITOR), "--once", "--dsn", dsn, "--app-pid", str(os.getpid()), "--budget-mb", "4096"],
        capture_output=True, text=True, encoding="utf-8", timeout=60, env=env,
    )
    assert r.returncode == 0, r.stderr
    lines = [ln for ln in r.stdout.splitlines() if ln.startswith("[mon] ")]
    assert len(lines) == 1
    payload = json.loads(lines[0][len("[mon] "):])
    assert payload["seq"] == 1 and payload["app_pid"] == os.getpid()
    assert set(payload["rss"]) >= {"app_kb", "pg_kb", "container_peak_kb", "budget_mb", "within_budget"}
    assert "connections" in payload["pg"] and "slow" in payload["pg"]
    assert "topsecretpw" not in r.stdout and "topsecretpw" not in r.stderr


def test_monitor_cli_watch_max_samples_emits_samples_then_final():
    dsn = "postgresql://postgres:pw@127.0.0.1:1/qi"
    r = subprocess.run(
        [sys.executable, str(MONITOR), "--watch", "--interval", "0.1", "--max-samples", "2",
         "--dsn", dsn, "--app-pid", "999999", "--budget-mb", "4096"],
        capture_output=True, text=True, encoding="utf-8", timeout=60,
    )
    assert r.returncode == 0, r.stderr
    lines = [ln for ln in r.stdout.splitlines() if ln.startswith("[mon] ")]
    objs = [json.loads(ln[len("[mon] "):]) for ln in lines]
    samples = [o for o in objs if not o.get("final")]
    finals = [o for o in objs if o.get("final")]
    assert len(samples) == 2 and [s["seq"] for s in samples] == [1, 2]
    assert len(finals) == 1 and finals[0]["samples"] == 2
    assert set(finals[0]["peaks"]) == {"app_kb", "pg_kb", "container_peak_kb"}


@pytest.mark.skipif(not PG_DSN, reason="QI_TEST_PG_DSN 未设置（需 PG service container）")
def test_collect_pg_against_real_pg():
    mon = _load(MONITOR, "pg_monitor_under_test_5")
    out = mon.collect_pg(PG_DSN, "qi", 1, connect_timeout=5)
    assert out["errors"] == []
    assert isinstance(out["max_connections"], int) and out["max_connections"] >= 10
    conns = out["connections"]
    assert conns["total"] >= 1 and sum(conns["by_state"].values()) == conns["total"]
    assert conns["total"] <= out["max_connections"]
    assert isinstance(out["slow_count"], int) and out["slow_count"] >= 0
    assert isinstance(out["slow"], list) and len(out["slow"]) <= 5


# ------------------------------------------------------------- pg_shadow_diff

def test_shadow_diff_resolve_dsn_precedence(monkeypatch):
    sd = _load(SHADOW, "pg_shadow_diff_under_test_1")
    for k in ("QI_PG_DSN", "QI_PG_RO_DSN", "QI_PG_ADMIN_PW", "QI_PG_PORT", "QI_PG_DB"):
        monkeypatch.delenv(k, raising=False)
    assert sd.resolve_pg_dsn() == ""
    monkeypatch.setenv("QI_PG_RO_DSN", "postgresql://ro@h/qi")
    assert sd.resolve_pg_dsn() == "postgresql://ro@h/qi"
    monkeypatch.setenv("QI_PG_DSN", "postgresql://app@h/qi")
    assert sd.resolve_pg_dsn() == "postgresql://app@h/qi"
    assert sd.resolve_pg_dsn("postgresql://x@h/qi") == "postgresql://x@h/qi"
    monkeypatch.delenv("QI_PG_DSN")
    monkeypatch.delenv("QI_PG_RO_DSN")
    monkeypatch.setenv("QI_PG_ADMIN_PW", "pw")
    assert sd.resolve_pg_dsn() == "postgresql://postgres:pw@127.0.0.1:5432/qi"
    # 数据访问/比对逻辑在 db/shadow_diff.py（G8 边界：sqlalchemy/read_sql 只在 db/ 内）
    sdb = _load(SHADOW_DB, "db_shadow_diff_under_test_1")
    assert len(sdb.TABLES) == 15 and "stock_history" in sdb.TABLES and "predictions_log" in sdb.TABLES
    # 数据访问原语只在 db/ 内：由 tests/test_boundary_lint.py（G8）守卫，此处只锁 CLI 走 db.shadow_diff
    assert "from db.shadow_diff import run_diff" in SHADOW.read_text(encoding="utf-8")


def test_shadow_diff_cli_missing_dsn_rc2():
    env = dict(os.environ)
    for k in ("QI_PG_DSN", "QI_PG_RO_DSN", "QI_PG_ADMIN_PW", "QI_PG_ADMIN_DSN"):
        env.pop(k, None)
    r = subprocess.run([sys.executable, str(SHADOW), "--sqlite", str(APP_DIR / "data" / "qi_data.db")],
                       capture_output=True, text=True, encoding="utf-8", timeout=60, env=env)
    assert r.returncode == 2
    lines = [ln for ln in r.stdout.splitlines() if ln.startswith("[shadow] ")]
    assert len(lines) == 1
    payload = json.loads(lines[0][len("[shadow] "):])
    assert payload == {"ok": False, "error": "pg_dsn_missing"}


@pytest.mark.skipif(not (PG_DSN and SQLITE_DB), reason="QI_TEST_PG_DSN / QI_TEST_PG_SQLITE_DB 未设置")
def test_shadow_diff_sqlite_vs_real_pg_zero_diff():
    sdb = _load(SHADOW_DB, "db_shadow_diff_under_test_2")
    res = sdb.run_diff(SQLITE_DB, PG_DSN)
    assert res["ok"] is True, res.get("diff_detail")
    assert res["tables"] == 15 and res["diffs"] == 0
    assert res["rows"]["stock_history"] == 194145
    assert res["rows"]["predictions_log"] == 799  # D4 去重后口径
    assert len(res["rows"]) == 15
    assert res["elapsed_ms"] > 0
