# -*- coding: utf-8 -*-
"""QI-DL-035 第一步：真实 PostgreSQL 17 上的连接池容量与 statement_timeout 分级集成测试。

由 db-gates.yml 注入 QI_TEST_PG_DSN（qi_app 角色）；未设置时整模块 skip。
"""
from __future__ import annotations

import os
import threading

import pytest
from sqlalchemy import text
from sqlalchemy.exc import OperationalError

PG_DSN = os.environ.get("QI_TEST_PG_DSN", "").strip()
pytestmark = [pytest.mark.skipif(not PG_DSN, reason="QI_TEST_PG_DSN 未设置（需 PG service container）")]

from db.config import BACKEND_POSTGRES, DBSettings  # noqa: E402
from db.engine import Engine, pg_pool_capacity  # noqa: E402
from db.repo.base import Repository  # noqa: E402


def _timeout_ms(conn) -> int:
    # pg_settings.setting 对 ms 单位 GUC 返回毫秒整数字符串（不受 SHOW 的人性化单位 1min/5s 影响）
    return int(conn.execute(text("SELECT setting FROM pg_settings WHERE name='statement_timeout'")).scalar_one())


def test_rw_session_timeout_capped_at_30s_and_ro_matches_budget():
    # 默认 stmt_write_ms=120000 不得把 qi_app 的 30s GUC 放大；ro 按 stmt_read_ms=6000 下发
    eng = Engine(settings=DBSettings(backend=BACKEND_POSTGRES, pg_dsn=PG_DSN, stmt_read_ms=6000, stmt_write_ms=120_000))
    try:
        with eng.sa(read_only=False).connect() as c:
            assert _timeout_ms(c) == 30_000
        with eng.sa(read_only=True).connect() as c:
            assert _timeout_ms(c) == 6_000
        # 归还池后再次借用：启动期 -c 参数随物理连接常驻，不丢设置
        with eng.sa(read_only=False).connect() as c:
            assert _timeout_ms(c) == 30_000
    finally:
        eng.dispose()


def test_concurrent_readers_never_exceed_pool_cap_and_timeouts_fire_and_reset():
    eng = Engine(settings=DBSettings(backend=BACKEND_POSTGRES, pg_dsn=PG_DSN, stmt_read_ms=20_000, stmt_write_ms=20_000))
    repo = Repository(engine=eng)
    cap = pg_pool_capacity(read_only=True)
    assert cap == 4

    lock = threading.Lock()
    errors = []
    active = [0]
    peak = [0]

    def _hold():
        try:
            with repo.read() as c:
                with lock:
                    active[0] += 1
                    peak[0] = max(peak[0], active[0])
                # 在池内并发占用一小段时间，制造真实并发借用
                c.execute(text("SELECT pg_sleep(0.15)")).scalar_one()
                with lock:
                    active[0] -= 1
        except Exception as exc:  # pragma: no cover - 失败时汇总断言
            errors.append(exc)

    threads = [threading.Thread(target=_hold) for _ in range(cap * 3)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(15)
    assert not errors
    # QueuePool 硬上限保证并发借出连接数绝不超过 ro 池容量（4）
    assert 1 <= peak[0] <= cap
    assert eng.sa(read_only=True).pool.checkedout() == 0

    # 按次 budget_ms=400ms 真实打断 pg_sleep(3s)：PG sqlstate 57014 query_canceled → SA OperationalError
    with pytest.raises(OperationalError):
        with repo.read(budget_ms=400) as c:
            assert _timeout_ms(c) == 400
            c.execute(text("SELECT pg_sleep(3)"))

    # 超时后池自动回收/复位，下一次读正常且会话超时恢复为连接默认值（20s）
    with repo.read() as c:
        assert _timeout_ms(c) == 20_000
        assert c.execute(text("SELECT 1")).scalar_one() == 1

    eng.dispose()
