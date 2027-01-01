# -*- coding: utf-8 -*-
"""QI-DL-037：PgAuditSink 无 PG 环境下的单元测试（工厂分发 / 参数与预算 / SQLSTATE 分类与重试）"""
from __future__ import annotations

from contextlib import contextmanager

import pytest
from sqlalchemy.exc import OperationalError, ProgrammingError

from db.config import BACKEND_POSTGRES, DBSettings
from db.errors import ConstraintRejected, PermanentDBError, TransientDBError
from db import audit as A


class _FakePgError(Exception):
    def __init__(self, sqlstate: str, msg: str = "pg err"):
        super().__init__(msg)
        self.sqlstate = sqlstate


class _FakeSAConn:
    def __init__(self, failures):
        self.failures = list(failures)
        self.calls = []

    def execute(self, clause, params=None):
        sql = str(clause)
        self.calls.append((sql, params))
        if self.failures and sql.startswith("INSERT"):
            err = self.failures.pop(0)
            if err is not None:
                raise err
        return None


class _FakeSAEngine:
    def __init__(self, failures=()):
        self.conn = _FakeSAConn(failures)
        self.begins = 0

    @contextmanager
    def begin(self):
        self.begins += 1
        yield self.conn


def _settings(dsn="postgresql://qi_app:pw@127.0.0.1:5432/qi") -> DBSettings:
    return DBSettings(backend=BACKEND_POSTGRES, pg_dsn=dsn)


def test_factory_pg_sink_requires_dsn_and_never_touches_sqlite(tmp_path, monkeypatch):
    monkeypatch.setenv("QI_AUDIT_DB", str(tmp_path / "should_not_exist.db"))
    monkeypatch.delenv("QI_PG_DSN", raising=False)
    monkeypatch.setenv("QI_AUDIT_SINK", "pg")
    with pytest.raises(PermanentDBError):
        A.build_audit_sink()
    assert not (tmp_path / "should_not_exist.db").exists()

    monkeypatch.setenv("QI_PG_DSN", "postgresql://qi_app:pw@127.0.0.1:5432/qi")
    s = A.build_audit_sink()
    assert isinstance(s, A.PgAuditSink) and s.settings.pg_dsn.endswith("/qi")
    assert s.settings.pg_dsn not in repr(s.settings)  # DSN 不进 repr
    assert not (tmp_path / "should_not_exist.db").exists()


def test_pg_sink_emit_params_budget_and_idempotent_sql():
    fake = _FakeSAEngine()
    sink = A.PgAuditSink(settings=_settings(), engine=fake)
    ev = A.AuditEvent.create("auth.login", actor="alice", resource="page:login", detail={"ip": "1.2.3.4"})
    assert sink.emit(ev, budget_ms=50_000) is True
    assert sink.attempts == 1 and fake.begins == 1
    insert_sql, params = fake.conn.calls[-1]
    assert "ON CONFLICT (event_id) DO NOTHING" in insert_sql
    assert "OR IGNORE" not in insert_sql
    assert params["event_id"] == ev.event_id and params["action"] == "auth.login"
    assert params["detail_json"] == ev.detail_json
    # budget_ms=50000 被 30s 写上限封顶，并走事务内 set_config(..., true)
    set_cfg = fake.conn.calls[0]
    assert "set_config('statement_timeout'" in set_cfg[0] and set_cfg[1] == {"ms": "30000"}


def test_pg_sink_transient_sqlstate_retried_and_unwrapped():
    # 第一次序列化失败 40001（SA 包裹 .orig）→ classify 判瞬时 → 重试第 2 次成功
    fake = _FakeSAEngine(failures=[OperationalError("INSERT", {}, _FakePgError("40001"))])
    sink = A.PgAuditSink(settings=_settings(), engine=fake)
    assert sink.emit(A.AuditEvent.create("x"), budget_ms=2000) is True
    assert sink.attempts == 2


def test_pg_sink_permanent_and_constraint_errors_not_retried():
    # append-only 触发器 42501（insufficient_privilege，class 42）→ PermanentDBError，不重试
    fake = _FakeSAEngine(failures=[ProgrammingError("UPDATE", {}, _FakePgError("42501", "append-only"))])
    sink = A.PgAuditSink(settings=_settings(), engine=fake)
    with pytest.raises(PermanentDBError) as ei:
        sink.emit(A.AuditEvent.create("x"))
    assert "42501" in str(ei.value) and sink.attempts == 1

    # NOT NULL 违反 23502（class 23）→ ConstraintRejected，不重试
    fake2 = _FakeSAEngine(failures=[ProgrammingError("INSERT", {}, _FakePgError("23502", "not null"))])
    sink2 = A.PgAuditSink(settings=_settings(), engine=fake2)
    with pytest.raises(ConstraintRejected):
        sink2.emit(A.AuditEvent.create("x"))
    assert sink2.attempts == 1


def test_pg_sink_transient_exhaustion_raises_transient():
    fake = _FakeSAEngine(failures=[_wrap_transient() for _ in range(5)])
    sink = A.PgAuditSink(settings=_settings(), engine=fake)
    with pytest.raises(TransientDBError):
        sink.emit(A.AuditEvent.create("x"), budget_ms=500)
    assert sink.attempts == A.RETRY_MAX_ATTEMPTS


def _wrap_transient():
    return OperationalError("INSERT", {}, _FakePgError("57P01", "admin_shutdown"))
