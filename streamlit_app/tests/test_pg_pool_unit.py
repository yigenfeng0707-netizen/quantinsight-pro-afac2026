# -*- coding: utf-8 -*-
"""QI-DL-035 第一步：PG 按读写/角色分池 + statement_timeout 分级（无需真实 PG 的单元测试）。"""
from __future__ import annotations

import pytest

from db.config import BACKEND_POSTGRES, DBSettings
from db.engine import (
    PG_RW_STMT_TIMEOUT_MAX_MS, Engine, build_sa_engine, pg_pool_capacity, pg_statement_timeout_ms,
)
from db.repo.base import Repository
from sqlalchemy.pool import QueuePool


def _spy_connect_args(monkeypatch) -> dict:
    """经公开入口 sqlalchemy.create_engine 包装捕获 connect_args（build_sa_engine 在函数内 import）。"""
    import sqlalchemy
    real = sqlalchemy.create_engine
    captured = {}

    def spy(*args, **kwargs):
        captured.update(kwargs.get("connect_args") or {})
        return real(*args, **kwargs)

    monkeypatch.setattr(sqlalchemy, "create_engine", spy)
    return captured


def _pg_settings(**kw) -> DBSettings:
    base = dict(backend=BACKEND_POSTGRES, pg_dsn="postgresql://u:RW_SECRET@127.0.0.1:5432/qi")
    base.update(kw)
    return DBSettings(**base)


def test_pg_rw_pool_caps_min2_max10_and_pre_ping(monkeypatch):
    captured = _spy_connect_args(monkeypatch)
    eng = build_sa_engine(_pg_settings())
    try:
        assert isinstance(eng.pool, QueuePool)
        assert eng.pool.size() == 2                          # min 常驻 2（QueuePool 公开 size()）
        assert eng.pool.size() + eng.pool._max_overflow == 10
        opts = captured["options"]
        assert opts == "-c statement_timeout=30000"           # 默认 stmt_write_ms=120s 被 30s 封顶
        assert pg_pool_capacity(read_only=False) == 10
        assert eng.pool._pre_ping is True
        assert eng.pool._timeout == pytest.approx(5.0)
        assert eng.pool._recycle == 1800
    finally:
        eng.dispose()


def test_pg_ro_pool_cap_fits_dataagent_role_connection_limit_4():
    eng = build_sa_engine(_pg_settings(), read_only=True)
    try:
        cap = eng.pool.size() + eng.pool._max_overflow
        assert cap == 4 and cap == pg_pool_capacity(read_only=True)
        # ro + rw 即使共用 qi_app（CONNECTION LIMIT 20），峰值合计也不超 20
        assert cap + pg_pool_capacity(read_only=False) <= 20
    finally:
        eng.dispose()


@pytest.mark.parametrize("read_only,expected_ms", [
    (False, PG_RW_STMT_TIMEOUT_MAX_MS),   # stmt_write_ms 默认 120s 被封顶到 30s（不放大角色 GUC）
    (True, 5_000),                         # stmt_read_ms 默认 5s
])
def test_pg_statement_timeout_tiers_via_startup_options(monkeypatch, read_only, expected_ms):
    s = _pg_settings()
    assert pg_statement_timeout_ms(s, read_only=read_only) == expected_ms
    captured = _spy_connect_args(monkeypatch)
    eng = build_sa_engine(s, read_only=read_only)
    try:
        assert captured["options"] == f"-c statement_timeout={expected_ms}"
        assert "RW_SECRET" not in captured["options"]
    finally:
        eng.dispose()


def test_pg_statement_timeout_zero_does_not_override_role_guc(monkeypatch):
    # 预算 0 = 不在启动期下发 statement_timeout，保留 01_schema.sql 角色 GUC 护栏
    s = _pg_settings(stmt_write_ms=0)
    assert pg_statement_timeout_ms(s, read_only=False) == 0
    captured = _spy_connect_args(monkeypatch)
    eng = build_sa_engine(s, read_only=False)
    try:
        assert "options" not in captured
    finally:
        eng.dispose()


def test_pg_ro_uses_dedicated_pg_ro_dsn_without_leaking_secret():
    s = _pg_settings(pg_ro_dsn="postgresql://ro:RO_SECRET@127.0.0.1:5432/qi")
    e = Engine(settings=s)
    try:
        ro, rw = e.sa(read_only=True), e.sa(read_only=False)
        assert ro is not rw                                  # 分池缓存键分离
        assert ro.url.password == "RO_SECRET"
        assert rw.url.password == "RW_SECRET"
        assert "RO_SECRET" not in repr(s) and "RO_SECRET" not in str(e.describe())
        assert "pg_ro_dsn" not in e.describe()
    finally:
        e.dispose()


class _FakeConn:
    def __init__(self):
        self.sql = []
        self.closed = False

    def execution_options(self, **_kw):
        return self

    def exec_driver_sql(self, sql):
        self.sql.append(sql)

    def close(self):
        self.closed = True


class _FakeSaEngine:
    def __init__(self, conn):
        self._conn = conn

    def connect(self):
        return self._conn


class _FakeEngine:
    settings = DBSettings(backend=BACKEND_POSTGRES, pg_dsn="postgresql://u:p@h/qi")

    def __init__(self, conn):
        self._sa_eng = _FakeSaEngine(conn)

    def sa(self, *, read_only=False):
        assert read_only is True
        return self._sa_eng


def test_repository_pg_budget_ms_sets_and_resets_statement_timeout():
    for body_budget, expect_reset in ((1500, True), (None, False), (0, False)):
        fake = _FakeConn()
        repo = Repository(engine=_FakeEngine(fake))
        with repo.read(budget_ms=body_budget) as c:
            assert c is fake
            during = list(fake.sql)
        if expect_reset:
            assert during == ["SET statement_timeout = 1500"]
            assert fake.sql == ["SET statement_timeout = 1500", "RESET statement_timeout"]
        else:
            assert fake.sql == []
        assert fake.closed is True


def test_repository_pg_budget_ms_resets_even_on_query_error():
    fake = _FakeConn()
    repo = Repository(engine=_FakeEngine(fake))
    with pytest.raises(RuntimeError):
        with repo.read(budget_ms=500):
            raise RuntimeError("boom")
    assert fake.sql == ["SET statement_timeout = 500", "RESET statement_timeout"]
    assert fake.closed is True
