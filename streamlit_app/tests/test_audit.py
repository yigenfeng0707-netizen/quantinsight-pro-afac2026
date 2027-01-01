# -*- coding: utf-8 -*-
"""QI-DL-016 AuditSink：单元测试

覆盖:
1. AuditEvent: frozen / event_id 客户端 uuid4 / to_row 与表列一致 / detail 序列化
2. SqliteAuditSink: 幂等（同 event_id 两次只一行）、append-only（UPDATE/DELETE 被触发器拒绝）、
   瞬时错误（真实锁竞争）重试耗尽抛 TransientDBError、约束错误不重试（ConstraintRejected，attempts==1）
3. emit_with_retry: 瞬时 ≤3 次带退避、永久/未知立即抛
4. SpoolAuditSink: 落 <event_id>.json，不算已写；CompositeAuditSink 以 primary 为准，primary 失败 spool 仍在
5. get_audit_sink: 进程级单例 / 配置分发 / 非测试环境 null → PermanentDBError
6. 生产者：auth.login（成功/失败）/ auth.register（fail-open，审计挂了不阻断登录）；
   data_agent.guard.audit_decision（fail-closed，审计挂了必须抛）
"""

import json
import sqlite3
import threading
import uuid

import pytest

from auth import database as AUTH
from auth.session_manager import SessionManager
from data_agent import guard
from db import audit as A
from db.errors import ConstraintRejected, PermanentDBError, TransientDBError


# ----------------------------------------------------------------------------
# AuditEvent
# ----------------------------------------------------------------------------

def test_audit_event_frozen_and_row():
    ev = A.AuditEvent.create("auth.login", actor="alice", resource="page:login",
                             detail={"ip": "1.2.3.4"})
    assert uuid.UUID(hex=ev.event_id).version == 4                 # 客户端生成 uuid4
    assert ev.schema_v == A.SCHEMA_V == 1
    assert ev.to_row() == (ev.event_id, ev.ts, "alice", "auth.login", "page:login", "success",
                           '{"ip": "1.2.3.4"}', 1)
    assert ev.detail() == {"ip": "1.2.3.4"}
    assert ev.to_dict()["schema_v"] == 1
    with pytest.raises(Exception):
        ev.actor = "bob"                                             # frozen
    # 两次 create 不同 id；指定 event_id 则保留
    assert A.AuditEvent.create("x").event_id != A.AuditEvent.create("x").event_id
    assert A.AuditEvent.create("x", event_id="fixed").event_id == "fixed"
    assert A.AuditEvent.create("x", detail="raw-string").detail_json == "raw-string"


# ----------------------------------------------------------------------------
# SqliteAuditSink
# ----------------------------------------------------------------------------

def test_sqlite_sink_idempotent_same_event_id_one_row(audit_path):
    sink = A.SqliteAuditSink(path=audit_path)
    ev = A.AuditEvent.create("auth.login", actor="alice")
    assert sink.emit(ev) is True and sink.emit(ev) is True         # 同 event_id 两次
    assert sink.count() == 1                                        # 只一行
    # 不同 event_id → 两行
    sink.emit(A.AuditEvent.create("auth.login", actor="alice"))
    assert sink.count() == 2
    rows = sink.fetch(action="auth.login")
    assert {r["actor"] for r in rows} == {"alice"} and set(rows[0]) == set(A._COLUMNS)


def test_sqlite_sink_append_only(audit_path):
    sink = A.SqliteAuditSink(path=audit_path)
    sink.emit(A.AuditEvent.create("auth.login"))
    sink.emit(A.AuditEvent.create("auth.register"))
    with pytest.raises(sqlite3.IntegrityError, match="append-only"):
        with sqlite3.connect(str(audit_path)) as c:
            c.execute("UPDATE audit_event SET actor='mallory'")
    with pytest.raises(sqlite3.IntegrityError, match="append-only"):
        with sqlite3.connect(str(audit_path)) as c:
            c.execute("DELETE FROM audit_event")                    # sqlite 无 TRUNCATE；全表 DELETE 由触发器拦下
    assert sink.count() == 2
    triggers = {r[0] for r in sqlite3.connect(str(audit_path)).execute(
        "SELECT name FROM sqlite_master WHERE type='trigger'")}
    assert triggers == {"trg_audit_event_no_update", "trg_audit_event_no_delete"}


def test_sqlite_sink_transient_lock_exhausts_then_transient_error(audit_path):
    """另一连接持有写锁（BEGIN IMMEDIATE）：sink 的每次尝试都在剩余预算内等锁 → 重试耗尽 → TransientDBError"""
    sink = A.SqliteAuditSink(path=audit_path, busy_timeout_ms=40)
    sink.ensure_schema()
    sink.attempts = 0
    holder = sqlite3.connect(str(audit_path), isolation_level=None)
    holder.execute("BEGIN IMMEDIATE")
    try:
        with pytest.raises(TransientDBError) as ei:
            sink.emit(A.AuditEvent.create("auth.login"), budget_ms=600)
        assert sink.attempts == A.RETRY_MAX_ATTEMPTS == 3            # ≤3 次、同 event_id
        assert "重试耗尽" in str(ei.value)
    finally:
        holder.rollback()
        holder.close()
    assert sink.count() == 0                                        # 没写进去
    # 锁释放后同一事件可写
    ev = A.AuditEvent.create("auth.login")
    assert sink.emit(ev) is True and sink.count() == 1


def test_sqlite_sink_constraint_error_is_not_retried(audit_path):
    sink = A.SqliteAuditSink(path=audit_path)
    sink.ensure_schema()
    sink.attempts = 0
    with pytest.raises(ConstraintRejected) as ei:
        sink.emit(A.AuditEvent(action=None))                        # NOT NULL 约束
    assert sink.attempts == 1                                       # 立即抛出，不重试
    assert ei.value.sqlstate is None
    assert sink.count() == 0                                        # ON CONFLICT DO NOTHING 不吞约束错误


def test_sqlite_sink_schema_idempotent_and_wal(audit_path):
    sink = A.SqliteAuditSink(path=audit_path)
    sink.ensure_schema()
    sink.ensure_schema()                                            # 幂等
    with sqlite3.connect(str(audit_path)) as c:
        assert c.execute("PRAGMA journal_mode").fetchone()[0].lower() == "wal"
        assert c.execute("SELECT COUNT(*) FROM sqlite_master WHERE name='audit_event'").fetchone()[0] == 1
    assert audit_path.exists()


def test_sqlite_sink_sql_reads_via_read_only_connections(audit_path):
    sink = A.SqliteAuditSink(path=audit_path)
    sink.emit(A.AuditEvent.create("dataagent.sql", outcome="allow", detail={"sql": "SELECT 1"}))
    row = sink.fetch("dataagent.sql")[0]
    assert json.loads(row["detail_json"]) == {"sql": "SELECT 1"} and row["outcome"] == "allow"


# ----------------------------------------------------------------------------
# emit_with_retry
# ----------------------------------------------------------------------------

def test_emit_with_retry_transient_then_success():
    calls, sleeps = [], []

    def flaky(ev, *, budget_ms=None):
        calls.append(ev.event_id)
        if len(calls) < 3:
            raise _busy()
        return True

    ev = A.AuditEvent.create("x")
    assert A.emit_with_retry(flaky, ev, sleep=sleeps.append, rand=lambda: 0.0) is True
    assert calls == [ev.event_id] * 3                               # 同 event_id 重试
    assert sleeps == [pytest.approx(0.05), pytest.approx(0.1)]      # 50ms × 2^(n-1) 的退避


def test_emit_with_retry_exhaustion():
    calls = []

    def always_busy(ev, *, budget_ms=None):
        calls.append(1)
        raise _busy()

    with pytest.raises(TransientDBError):
        A.emit_with_retry(always_busy, A.AuditEvent.create("x"), sleep=lambda s: None, rand=lambda: 0.0)
    assert len(calls) == 3


def test_emit_with_retry_budget_exhausted_stops_early():
    calls = []

    def slow_busy(ev, *, budget_ms=None):
        calls.append(budget_ms)
        raise _busy()

    with pytest.raises(TransientDBError):
        A.emit_with_retry(slow_busy, A.AuditEvent.create("x"), budget_ms=0, sleep=lambda s: None, rand=lambda: 0.0)
    assert len(calls) == 1                                          # 预算已尽：不再重试


@pytest.mark.parametrize("exc", [
    ConstraintRejected("dup"), PermanentDBError("corrupt"), ValueError("unknown"), OSError("io"),
])
def test_emit_with_retry_permanent_or_unknown_not_retried(exc):
    calls = []

    def bad(ev, *, budget_ms=None):
        calls.append(1)
        raise exc

    with pytest.raises((ConstraintRejected, PermanentDBError)):
        A.emit_with_retry(bad, A.AuditEvent.create("x"), sleep=lambda s: None)
    assert len(calls) == 1


def _busy():
    e = sqlite3.OperationalError("database is locked")
    e.sqlite_errorcode = 5
    e.sqlite_errorname = "SQLITE_BUSY"
    return e


# ----------------------------------------------------------------------------
# Spool / Composite / Null
# ----------------------------------------------------------------------------

def test_spool_sink_writes_json_but_never_counts_as_written(tmp_path):
    spool = A.SpoolAuditSink(directory=tmp_path / "spool")
    ev = A.AuditEvent.create("auth.login", actor="alice", detail={"k": 1})
    assert spool.emit(ev) is False                                  # 仅诊断，不算已写
    p = spool.path_for(ev)
    assert p.exists() and p.name == f"{ev.event_id}.json"
    assert json.loads(p.read_text(encoding="utf-8"))["event_id"] == ev.event_id
    assert not list((tmp_path / "spool").glob("*.tmp"))             # 原子落盘后无残留


def test_spool_sink_default_dir_follows_audit_db(tmp_path, monkeypatch):
    monkeypatch.setenv("QI_AUDIT_DB", str(tmp_path / "a" / "audit.db"))
    assert A.SpoolAuditSink().directory == tmp_path / "a" / "audit_spool"
    monkeypatch.setenv("QI_AUDIT_SPOOL_DIR", str(tmp_path / "s"))
    assert A.SpoolAuditSink().directory == tmp_path / "s"


def test_composite_primary_decides_and_spool_survives_failure(audit_path, tmp_path):
    primary = A.SqliteAuditSink(path=audit_path)
    spool = A.SpoolAuditSink(directory=tmp_path / "spool")
    comp = A.CompositeAuditSink(primary, spool)
    ev = A.AuditEvent.create("auth.login")
    assert comp.emit(ev) is True and primary.count() == 1 and spool.path_for(ev).exists()

    class Broken:
        def emit(self, ev, *, budget_ms=None):
            raise PermanentDBError("disk gone")

    ev2 = A.AuditEvent.create("auth.login")
    with pytest.raises(PermanentDBError):
        A.CompositeAuditSink(Broken(), spool).emit(ev2)             # 以 primary 为准：异常透传
    assert spool.path_for(ev2).exists()                             # 但 spool 文件仍在（取证）


def test_null_sink():
    ns = A.NullSink()
    ev = A.AuditEvent.create("x")
    assert ns.emit(ev) is True and ns.events == [ev]
    assert A.NullSink(result=False).emit(ev) is False


# ----------------------------------------------------------------------------
# get_audit_sink
# ----------------------------------------------------------------------------

def test_get_audit_sink_singleton_and_reset(audit_path):
    s1 = A.get_audit_sink()
    assert isinstance(s1, A.SqliteAuditSink) and s1.path == audit_path
    assert A.get_audit_sink() is s1                                 # 进程级单例
    A.reset_audit_sink()
    assert A.get_audit_sink() is not s1


def test_get_audit_sink_build_by_config(audit_path, monkeypatch, tmp_path):
    monkeypatch.setenv("QI_AUDIT_SPOOL_DIR", str(tmp_path / "spool"))
    monkeypatch.setenv("QI_AUDIT_SINK", "sqlite+spool")
    s = A.get_audit_sink()
    assert isinstance(s, A.CompositeAuditSink) and isinstance(s.primary, A.SqliteAuditSink)
    assert s.spool.directory == tmp_path / "spool"
    monkeypatch.setenv("QI_AUDIT_SINK", "SQLITE")                  # 大小写不敏感
    assert isinstance(A.build_audit_sink(), A.SqliteAuditSink)


def test_get_audit_sink_null_only_in_test_env(audit_path, monkeypatch):
    monkeypatch.setenv("QI_AUDIT_SINK", "null")
    monkeypatch.setenv("PYTEST_CURRENT_TEST", "yes")               # 测试环境放行
    assert isinstance(A.build_audit_sink(), A.NullSink)
    monkeypatch.delenv("PYTEST_CURRENT_TEST")                      # 非测试环境 → PermanentDBError
    with pytest.raises(PermanentDBError):
        A.build_audit_sink()
    with pytest.raises(PermanentDBError):
        A.get_audit_sink()


def test_get_audit_sink_unknown_config_rejected(audit_path, monkeypatch):
    monkeypatch.setenv("QI_AUDIT_SINK", "syslog")
    with pytest.raises(PermanentDBError):
        A.build_audit_sink()


def test_emit_audit_helper(audit_path):
    assert A.emit_audit("auth.login", actor="alice", detail={"ip": "x"}) is True
    rows = A.get_audit_sink().fetch("auth.login")
    assert rows and rows[0]["actor"] == "alice"


# ----------------------------------------------------------------------------
# 生产者 1：auth（fail-open）
# ----------------------------------------------------------------------------

def test_user_create_user_emits_register(audit_path, users_db):
    res = users_db.create_user("alice", "secret123", "a@x.io")
    assert res["ok"]
    rows = A.get_audit_sink().fetch("auth.register")
    assert len(rows) == 1
    assert rows[0]["actor"] == "alice" and rows[0]["resource"] == "page:register"
    assert rows[0]["outcome"] == "success"
    assert json.loads(rows[0]["detail_json"]) == {"user_id": res["user_id"], "has_email": True}
    # 用户名重复：不发成功事件
    assert users_db.create_user("alice", "secret123")["ok"] is False
    assert len(A.get_audit_sink().fetch("auth.register")) == 1


def test_log_login_success_and_failure(audit_path, users_db):
    res = users_db.create_user("bob", "secret123")
    uid = res["user_id"]
    users_db.log_login(uid, "10.0.0.1", "UA/1.0", username="bob")
    users_db.log_login(None, "10.0.0.9", "UA/evil", outcome="failure", username="bob")
    rows = A.get_audit_sink().fetch("auth.login")
    assert len(rows) == 2
    by_outcome = {r["outcome"]: json.loads(r["detail_json"]) for r in rows}
    assert by_outcome["success"]["user_id"] == uid and by_outcome["success"]["ip"] == "10.0.0.1"
    assert by_outcome["failure"]["user_id"] is None and by_outcome["failure"]["ip"] == "10.0.0.9"
    assert {r["actor"] for r in rows} == {"bob"} and {r["resource"] for r in rows} == {"page:login"}
    # login_history 只记成功
    with users_db._conn() as c:
        assert c.execute("SELECT COUNT(*) FROM login_history").fetchone()[0] == 1
    # 不传 username：按 user_id 反查
    users_db.log_login(uid)
    assert A.get_audit_sink().fetch("auth.login")[0]["actor"] == "bob"


def test_session_manager_login_failure_is_audited(audit_path, users_db):
    class SS(dict):
        pass
    mgr = SessionManager(users_db)
    assert mgr.login(SS(), "nobody", "wrong", ip="1.1.1.1", ua="UA")["ok"] is False
    rows = A.get_audit_sink().fetch("auth.login")
    assert len(rows) == 1 and rows[0]["outcome"] == "failure" and rows[0]["actor"] == "nobody"
    with users_db._conn() as c:
        assert c.execute("SELECT COUNT(*) FROM login_history").fetchone()[0] == 0


def test_login_not_blocked_when_audit_is_broken(audit_path, users_db, monkeypatch, caplog):
    """fail-open：审计 sink 抛错 → 登录照常成功，只记日志（P1 再按 Spec 改 fail-closed）"""
    class Broken:
        def emit(self, ev, *, budget_ms=None):
            raise PermanentDBError("audit disk gone")

    monkeypatch.setattr(A, "get_audit_sink", lambda *a, **k: Broken())
    res = users_db.create_user("carol", "secret123")
    assert res["ok"]
    assert users_db.log_login(res["user_id"], "ip", "ua", username="carol") is None   # 不抛
    assert any("审计事件" in r.getMessage() for r in caplog.records)
    with users_db._conn() as c:
        assert c.execute("SELECT COUNT(*) FROM login_history").fetchone()[0] == 1


# ----------------------------------------------------------------------------
# 生产者 2：data_agent.guard（fail-closed）
# ----------------------------------------------------------------------------

def test_guard_audit_decision_records_allow_and_deny(audit_path):
    assert guard.audit_decision("SELECT 1", True, "ok") is True
    assert guard.audit_decision("DELETE FROM users", False, "禁止的关键词: DELETE", actor="bob") is False
    rows = A.get_audit_sink().fetch(guard.AUDIT_ACTION_SQL)
    assert {r["outcome"] for r in rows} == {"allow", "deny"}
    deny = next(r for r in rows if r["outcome"] == "deny")
    assert deny["actor"] == "bob" and deny["resource"] == guard.AUDIT_RESOURCE
    assert json.loads(deny["detail_json"])["reason"] == "禁止的关键词: DELETE"


def test_guard_audit_decision_truncates_sql(audit_path):
    guard.audit_decision("SELECT " + "x" * 5000, True, "ok")
    d = json.loads(A.get_audit_sink().fetch(guard.AUDIT_ACTION_SQL)[0]["detail_json"])
    assert len(d["sql"]) == 2000 and d["sql_chars"] == 5007


def test_guard_audit_decision_fail_closed():
    """审计写失败 → 异常透传（调用方必须拒绝返回数据），不吞"""
    class Broken:
        def __init__(self, exc):
            self.exc = exc

        def emit(self, ev, *, budget_ms=None):
            raise self.exc

    for exc in (TransientDBError("busy"), ConstraintRejected("dup"), PermanentDBError("disk gone")):
        with pytest.raises(type(exc)):
            guard.audit_decision("SELECT 1", True, "ok", sink=Broken(exc))


def test_guard_audit_decision_unknown_sink_error_becomes_permanent():
    class Weird:
        def emit(self, ev, *, budget_ms=None):
            raise ValueError("weird")

    with pytest.raises(PermanentDBError) as ei:
        guard.audit_decision("SELECT 1", True, "ok", sink=Weird())
    assert isinstance(ei.value.__cause__, ValueError)


def test_guard_functions_unchanged():
    assert guard.check_query_safety("select * from t") == (True, "ok")
    assert guard.check_query_safety("DROP TABLE t")[0] is False
    assert guard.check_query_safety("") == (False, "空查询")
    assert guard.MAX_ROWS == 200
    log = guard.AuditLog()
    log.log("q", "r", "m", "ts")
    assert log.get_recent() == [{"question": "q", "route": "r", "metric_key": "m", "timestamp": "ts"}]
