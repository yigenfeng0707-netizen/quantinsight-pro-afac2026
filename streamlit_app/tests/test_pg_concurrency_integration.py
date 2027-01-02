# -*- coding: utf-8 -*-
"""QI-DL-043 后半项：真实 PostgreSQL 17 上的 50 并发会话连接压测。

模拟 50 个并发会话（线程），共享与线上相同的进程级单例（QIDataDB + UserDB/PgUsersStore → 同一 rw QueuePool），
每个会话执行一组代表性读/写：
  * 鉴权读：UserDB.verify_user（auth.users，rw 池）
  * 业务读：QIDataDB.get_stock_history（ro 池）/ get_freshness / grounding().latest_history
  * 写：UserDB.log_login（auth.login_history，rw 池）

断言：50 会话 × 每会话多轮全部成功、零异常；结束后 ro/rw 池 checkedout()==0（连接全部归还）。
未设置 QI_TEST_PG_DSN 时整模块 skip；清理需要 QI_TEST_PG_ADMIN_DSN（qi_app 无 users DELETE 权限）。
"""
from __future__ import annotations

import os
import statistics
import threading
import time
import uuid

import psycopg
import pytest

PG_DSN = os.environ.get("QI_TEST_PG_DSN", "").strip()
ADMIN_DSN = os.environ.get("QI_TEST_PG_ADMIN_DSN", "").strip()
pytestmark = [pytest.mark.skipif(
    not PG_DSN or not ADMIN_DSN,
    reason="QI_TEST_PG_DSN / QI_TEST_PG_ADMIN_DSN 未设置（需 PG service container）")]

from db import audit as AUDIT  # noqa: E402
from db import engine as ENG  # noqa: E402

N_SESSIONS = 50          # 并发会话数
ROUNDS_PER_SESSION = 3   # 每个会话重复轮数


def _cleanup(tag: str) -> None:
    like = tag + "%"
    with psycopg.connect(ADMIN_DSN, autocommit=True) as conn:
        conn.execute(
            "DELETE FROM auth.login_history WHERE user_id IN "
            "(SELECT id FROM auth.users WHERE username LIKE %s)", (like,))
        conn.execute("DELETE FROM auth.users WHERE username LIKE %s", (like,))


@pytest.fixture
def pg_env(monkeypatch):
    """PG 后端 + NullSink 审计；结束后重置单例并清理夹具用户。"""
    tag = "pgstress_it_" + uuid.uuid4().hex[:8]
    monkeypatch.setenv("QI_DB_BACKEND", "postgres")
    monkeypatch.setenv("QI_PG_DSN", PG_DSN)
    monkeypatch.setenv("QI_AUDIT_SINK", "null")
    from features import sqlite_data_layer as SDL
    SDL.QIDataDB._instance = None
    ENG.dispose()
    AUDIT.reset_audit_sink()
    try:
        yield tag
    finally:
        SDL.QIDataDB._instance = None
        AUDIT.reset_audit_sink()
        ENG.dispose()
        _cleanup(tag)


def test_50_concurrent_sessions_mixed_read_write(pg_env):
    from auth.database import UserDB
    from features.sqlite_data_layer import QIDataDB

    tag = pg_env
    username = tag + "_user"
    password = "stress-pass-123"

    # 夹具用户（写一次，属于准备阶段，不计入并发统计）
    udb_setup = UserDB(backend="postgres")
    res = udb_setup.create_user(username, password)
    assert res.get("ok"), f"创建压测用户失败: {res}"
    user_id = res["user_id"]

    db = QIDataDB(backend="postgres", pg_dsn=PG_DSN)
    # 确认 PG 已迁移（stock_history 非空），否则本测试无意义
    hist0 = db.get_stock_history("600519", days=30000)
    assert hist0 is not None and len(hist0) > 0, "PG stock_history 为空（迁移未完成？）"

    barrier = threading.Barrier(N_SESSIONS)
    lock = threading.Lock()
    errors: list[str] = []
    latencies: list[float] = []          # 每个会话总耗时（秒）
    ok_ops = [0]

    def session(idx: int) -> None:
        try:
            # 每个会话一个 UserDB 实例（等价于 Streamlit 每个会话的 UserDB()），共享进程级 rw 池
            udb = UserDB(backend="postgres")
            barrier.wait(timeout=30)     # 让 50 个会话尽量同时起跑
            t0 = time.perf_counter()
            for r in range(ROUNDS_PER_SESSION):
                # 1) 鉴权读（rw 池）
                u = udb.verify_user(username, password)
                if not u or u.get("id") != user_id:
                    raise AssertionError(f"verify_user 失败: {u!r}")
                # 2) 业务读（ro 池）
                hist = db.get_stock_history("600519", days=30000)
                if hist is None or len(hist) == 0:
                    raise AssertionError("get_stock_history 返回空")
                fresh = db.get_freshness("stock_history")
                if not isinstance(fresh, dict):
                    raise AssertionError(f"get_freshness 形状异常: {fresh!r}")
                latest = db.grounding().latest_history("600519")
                if latest is None:
                    raise AssertionError("grounding.latest_history 返回 None")
                # 3) 写（rw 池）：登录历史
                udb.log_login(user_id, ip=f"itip-{tag}-{idx}", ua=f"stress/{idx}/{r}")
            dt = time.perf_counter() - t0
            with lock:
                latencies.append(dt)
                ok_ops[0] += ROUNDS_PER_SESSION
        except Exception as exc:  # noqa: BLE001 - 汇总所有线程异常
            with lock:
                errors.append(f"session#{idx}: {type(exc).__name__}: {exc}")

    threads = [threading.Thread(target=session, args=(i,), daemon=True) for i in range(N_SESSIONS)]
    wall0 = time.perf_counter()
    for t in threads:
        t.start()
    for t in threads:
        t.join(120)
    wall = time.perf_counter() - wall0

    alive = [t for t in threads if t.is_alive()]
    assert not alive, f"{len(alive)} 个会话线程在 120s 内未结束（疑似连接池耗尽/死锁）"
    assert not errors, f"并发会话出现 {len(errors)} 个异常（前 5 个）: {errors[:5]}"
    assert len(latencies) == N_SESSIONS
    assert ok_ops[0] == N_SESSIONS * ROUNDS_PER_SESSION

    # 连接全部归还：ro / rw 池 checkedout == 0
    ro_engine = ENG.get_engine().sa(read_only=True)
    rw_engine = ENG.get_engine().sa(read_only=False)
    assert ro_engine.pool.checkedout() == 0, "ro 连接池有未归还连接"
    assert rw_engine.pool.checkedout() == 0, "rw 连接池有未归还连接"

    # 每会话总耗时统计（3 轮 × 5 次操作）
    lat_sorted = sorted(latencies)
    p50 = statistics.median(lat_sorted)
    p95 = lat_sorted[max(0, int(len(lat_sorted) * 0.95) - 1)]
    print(f"\n[QI-DL-043] {N_SESSIONS} 并发会话 × {ROUNDS_PER_SESSION} 轮 "
          f"wall={wall:.2f}s 会话耗时 p50={p50:.2f}s p95={p95:.2f}s max={lat_sorted[-1]:.2f}s")
    # 预算：50 并发下每会话 3 轮 ≤ 30s（pool_timeout=5s；超时即抛错，上面已断言零异常）
    assert p95 <= 30.0, f"p95 会话耗时 {p95:.2f}s > 30s 预算"

    # 落库核对：50 会话 × 3 轮 = 150 条 login_history
    with psycopg.connect(ADMIN_DSN, autocommit=True) as conn:
        n = conn.execute(
            "SELECT count(*) FROM auth.login_history WHERE user_id = %s", (user_id,)).fetchone()[0]
    assert n == N_SESSIONS * ROUNDS_PER_SESSION, f"login_history 行数 {n} != {N_SESSIONS * ROUNDS_PER_SESSION}"
