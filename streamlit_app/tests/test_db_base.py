# -*- coding: utf-8 -*-
"""QI-DL-015 db/ 基座：单元测试

覆盖:
1. errors.classify: sqlite 三类映射（BUSY/LOCKED/IOERR → 瞬时；CONSTRAINT_* → 约束；FULL/CORRUPT/CANTOPEN/
   ERROR/未知 → 永久）；PG 按 sqlstate 预留分支
2. config.DBSettings.from_env: 环境变量解析 / 未知 backend 拒绝 / busy_timeout 默认与覆盖
3. timeutil.parse_ts: 三种 TEXT 格式 + 微秒 + 时区 + 空值 / 垃圾
4. session.connection: PRAGMA 生效（WAL / synchronous / busy_timeout / foreign_keys / query_only）、
   退出即 close、异常 rollback、transaction() = BEGIN IMMEDIATE、read_only 物理只读
5. engine: 进程级单例 / dispose
6. sqlite_data_layer.resolve_db_path: QI_DATA_DB 覆盖
"""

import sqlite3
import threading
import time
from datetime import datetime

import pytest

from db import config as CFG
from db import engine as ENG
from db import session as SES
from db import timeutil as TU
from db.errors import (ConstraintRejected, DBError, PermanentDBError, TransientDBError, classify,
                       is_constraint, is_transient)
from features import sqlite_data_layer as SDL


# ----------------------------------------------------------------------------
# helpers
# ----------------------------------------------------------------------------

def _sqlite_exc(code, name, msg="x", cls=sqlite3.OperationalError):
    """构造带 sqlite_errorcode / sqlite_errorname 的 sqlite3 异常（Python 3.11 属性）"""
    e = cls(msg)
    e.sqlite_errorcode = code
    e.sqlite_errorname = name
    return e


# ----------------------------------------------------------------------------
# classify
# ----------------------------------------------------------------------------

@pytest.mark.parametrize("code,name", [
    (5, "SQLITE_BUSY"), (261, "SQLITE_BUSY_RECOVERY"), (517, "SQLITE_BUSY_SNAPSHOT"),
    (773, "SQLITE_BUSY_TIMEOUT"), (6, "SQLITE_LOCKED"), (10, "SQLITE_IOERR"),
    (3338, "SQLITE_IOERR_WRITE"),
])
def test_classify_sqlite_transient(code, name):
    err = classify(_sqlite_exc(code, name, "database is locked"))
    assert isinstance(err, TransientDBError) and isinstance(err, DBError)
    assert err.cause is not None and name in str(err)


@pytest.mark.parametrize("code,name", [
    (19, "SQLITE_CONSTRAINT"), (1299, "SQLITE_CONSTRAINT_NOTNULL"), (2067, "SQLITE_CONSTRAINT_UNIQUE"),
    (787, "SQLITE_CONSTRAINT_FOREIGNKEY"), (275, "SQLITE_CONSTRAINT_CHECK"),
    (1555, "SQLITE_CONSTRAINT_PRIMARYKEY"),
])
def test_classify_sqlite_constraint(code, name):
    e = _sqlite_exc(code, name, "constraint failed", sqlite3.IntegrityError)
    err = classify(e)
    assert isinstance(err, ConstraintRejected) and isinstance(err, PermanentDBError)
    assert err.sqlstate is None                       # sqlite 下无 sqlstate
    assert err.cause is e
    assert is_constraint(e)


@pytest.mark.parametrize("code,name", [
    (13, "SQLITE_FULL"), (11, "SQLITE_CORRUPT"), (14, "SQLITE_CANTOPEN"), (8, "SQLITE_READONLY"),
    (9, "SQLITE_INTERRUPT"), (1, "SQLITE_ERROR"), (3, "SQLITE_PERM"), (21, "SQLITE_MISUSE"),
])
def test_classify_sqlite_permanent(code, name):
    err = classify(_sqlite_exc(code, name))
    assert type(err) is PermanentDBError and not isinstance(err, ConstraintRejected)
    assert not is_transient(_sqlite_exc(code, name))


def test_classify_unknown_is_permanent_conservative():
    for e in (ValueError("boom"), RuntimeError("x"), OSError("io"), Exception("?")):
        assert isinstance(classify(e), PermanentDBError)
    assert classify(PermanentDBError("already")).__class__ is PermanentDBError  # 已分类的原样返回
    assert isinstance(classify(TransientDBError("t")), TransientDBError)


def test_classify_sqlite_error_without_code_is_permanent():
    """Py<3.11 没有 sqlite_errorcode 属性 → 走 sqlstate/未知分支 → 永久"""
    assert isinstance(classify(sqlite3.OperationalError("database is locked")), PermanentDBError)


# ---- PostgreSQL 预留分支（构造带 sqlstate 的伪异常）-----------------------------

class _FakePG(Exception):
    def __init__(self, sqlstate, msg):
        super().__init__(msg)
        self.sqlstate = sqlstate


@pytest.mark.parametrize("state", ["08006", "08001", "53300", "57P01", "40001", "40P01"])
def test_classify_pg_transient_reserved(state):
    assert isinstance(classify(_FakePG(state, "pg")), TransientDBError)


@pytest.mark.parametrize("state", ["23505", "23503", "23000", "23502"])
def test_classify_pg_constraint_reserved(state):
    err = classify(_FakePG(state, "pg"))
    assert isinstance(err, ConstraintRejected) and err.sqlstate == state


@pytest.mark.parametrize("state", ["28P01", "42601", "42P01", "3D000", "3F000", "XX000"])
def test_classify_pg_permanent_reserved(state):
    assert isinstance(classify(_FakePG(state, "pg")), PermanentDBError)


def test_classify_pgcode_attribute_is_honored():
    class E(Exception):
        pgcode = "40001"
    assert isinstance(classify(E("deadlock")), TransientDBError)


# ----------------------------------------------------------------------------
# DBSettings.from_env
# ----------------------------------------------------------------------------

def test_settings_from_env_defaults(tmp_path, monkeypatch):
    for k in ("QI_DB_BACKEND", "QI_DB_BUSY_TIMEOUT_MS", "QI_STMT_READ_MS", "QI_STMT_WRITE_MS",
              "QI_AUDIT_SINK", "QI_AUDIT_DB", "QI_DATA_DB", "QI_USERS_DB"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setattr(SDL, "resolve_db_path", lambda: tmp_path / "qi_data.db")
    from auth import database as AUTH
    monkeypatch.setattr(AUTH, "resolve_users_db_path", lambda: str(tmp_path / "users.db"))
    st = CFG.DBSettings.from_env()
    assert st.backend == "sqlite" and st.audit_sink == "sqlite"
    assert st.busy_timeout_ms == 5000 and st.stmt_read_ms == 5000 and st.stmt_write_ms == 120000
    assert st.sqlite_path == tmp_path / "qi_data.db" and st.users_path == tmp_path / "users.db"
    assert st.audit_db_path == tmp_path / "audit.db"          # users.db 同目录


def test_settings_from_env_overrides(monkeypatch, tmp_path):
    monkeypatch.setenv("QI_DB_BACKEND", "Postgres")
    monkeypatch.setenv("QI_DB_BUSY_TIMEOUT_MS", "1234")
    monkeypatch.setenv("QI_STMT_READ_MS", "10")
    monkeypatch.setenv("QI_STMT_WRITE_MS", "0")
    monkeypatch.setenv("QI_AUDIT_SINK", "sqlite+spool")
    monkeypatch.setenv("QI_AUDIT_DB", str(tmp_path / "a.db"))
    monkeypatch.setattr(SDL, "resolve_db_path", lambda: tmp_path / "qi_data.db")
    st = CFG.DBSettings.from_env()
    assert st.backend == "postgres"                           # 枚举含 postgres（本波不实现）
    assert st.busy_timeout_ms == 1234 and st.stmt_read_ms == 10 and st.stmt_write_ms == 0
    assert st.audit_sink == "sqlite+spool" and st.audit_db_path == tmp_path / "a.db"
    assert CFG.resolve_audit_spool_dir(st.audit_db_path) == tmp_path / "audit_spool"


def test_settings_from_env_bad_values(monkeypatch, tmp_path):
    monkeypatch.setattr(SDL, "resolve_db_path", lambda: tmp_path / "qi_data.db")
    monkeypatch.setenv("QI_DB_BUSY_TIMEOUT_MS", "not-a-number")
    assert CFG.DBSettings.from_env().busy_timeout_ms == 5000   # 坏值回默认
    monkeypatch.setenv("QI_DB_BUSY_TIMEOUT_MS", "-5")
    assert CFG.DBSettings.from_env().busy_timeout_ms == 0
    monkeypatch.setenv("QI_DB_BACKEND", "mysql")
    with pytest.raises(PermanentDBError):
        CFG.DBSettings.from_env()


def test_settings_from_env_busy_timeout_default_for_qi_db(monkeypatch, tmp_path):
    """QIDataDB 传 busy_timeout_default=30000：未设 env 时沿用历史 30s；设了 env 以 env 为准"""
    monkeypatch.setattr(SDL, "resolve_db_path", lambda: tmp_path / "qi_data.db")
    monkeypatch.delenv("QI_DB_BUSY_TIMEOUT_MS", raising=False)
    assert CFG.DBSettings.from_env(busy_timeout_default=30_000).busy_timeout_ms == 30_000
    monkeypatch.setenv("QI_DB_BUSY_TIMEOUT_MS", "7000")
    assert CFG.DBSettings.from_env(busy_timeout_default=30_000).busy_timeout_ms == 7000


def test_settings_with_sqlite_path_is_copy(tmp_path):
    st = CFG.DBSettings()
    st2 = st.with_sqlite_path(tmp_path / "x.db")
    assert st2.sqlite_path == tmp_path / "x.db" and st.sqlite_path is None   # frozen → 返回副本


def test_resolve_audit_db_path_env_override(tmp_path, monkeypatch):
    monkeypatch.setenv("QI_AUDIT_DB", str(tmp_path / "elsewhere.db"))
    assert CFG.resolve_audit_db_path() == tmp_path / "elsewhere.db"
    monkeypatch.delenv("QI_AUDIT_DB")
    monkeypatch.setenv("QI_USERS_DB", str(tmp_path / "u" / "users.db"))
    assert CFG.resolve_audit_db_path() == tmp_path / "u" / "audit.db"


# ----------------------------------------------------------------------------
# timeutil.parse_ts
# ----------------------------------------------------------------------------

def test_parse_ts_three_formats():
    a = TU.parse_ts("2026-11-10 07:46:31")
    b = TU.parse_ts("2026-11-10T07:46:31")
    c = TU.parse_ts("2026-11-10T07:46:31.123456")
    assert a == b == datetime(2026, 11, 10, 7, 46, 31)
    assert c == datetime(2026, 11, 10, 7, 46, 31, 123456)
    assert a.tzinfo is None and c.tzinfo is None             # naive，按本地时间


def test_parse_ts_extras():
    assert TU.parse_ts("2026-11-10") == datetime(2026, 11, 10)
    assert TU.parse_ts("2026-11-10 07:46") == datetime(2026, 11, 10, 7, 46)
    # 带时区 → 转本地 naive（不抛）
    aware = TU.parse_ts("2026-11-10T07:46:31+00:00")
    assert aware.tzinfo is None and isinstance(aware, datetime)
    assert TU.parse_ts(datetime(2026, 1, 2, 3, 4, 5)) == datetime(2026, 1, 2, 3, 4, 5)
    assert TU.normalize_ts("2026-11-10T07:46:31") == "2026-11-10 07:46:31"
    now = datetime(2026, 11, 10, 8, 46, 31)
    assert TU.age_minutes("2026-11-10T07:46:31", now=now) == pytest.approx(60.0)


@pytest.mark.parametrize("bad", [None, "", "   ", "garbage", "2026-13-45", "nan", "None"])
def test_parse_ts_invalid_returns_none(bad):
    assert TU.parse_ts(bad) is None
    assert TU.normalize_ts(bad) is None and TU.age_minutes(bad) is None


# ----------------------------------------------------------------------------
# session.connection
# ----------------------------------------------------------------------------

def test_connection_pragmas_take_effect(tmp_path):
    p = tmp_path / "x.db"
    st = CFG.DBSettings(sqlite_path=p, busy_timeout_ms=4321)
    with SES.connection(path=p, settings=st) as conn:
        assert conn.row_factory is sqlite3.Row
        assert conn.execute("PRAGMA journal_mode").fetchone()[0].lower() == "wal"
        assert conn.execute("PRAGMA synchronous").fetchone()[0] == 1          # NORMAL
        assert conn.execute("PRAGMA busy_timeout").fetchone()[0] == 4321
        assert conn.execute("PRAGMA foreign_keys").fetchone()[0] == 1
        conn.execute("CREATE TABLE t(a INTEGER PRIMARY KEY, b TEXT)")
        conn.execute("INSERT INTO t VALUES (1, 'x')")
    with pytest.raises(sqlite3.ProgrammingError):
        conn.execute("SELECT 1")                                             # 退出即 close
    with SES.connection(path=p, settings=st, read_only=True) as ro:
        assert ro.execute("PRAGMA query_only").fetchone()[0] == 1
        assert ro.execute("SELECT b FROM t").fetchone()["b"] == "x"
        with pytest.raises(sqlite3.OperationalError) as ei:
            ro.execute("INSERT INTO t VALUES (2, 'y')")
        assert classify(ei.value).cause is ei.value and isinstance(classify(ei.value), PermanentDBError)


def test_connection_commit_and_rollback(tmp_path):
    p = tmp_path / "x.db"
    st = CFG.DBSettings(sqlite_path=p)
    with SES.transaction(path=p, settings=st) as conn:
        conn.execute("CREATE TABLE t(a)")
        conn.execute("INSERT INTO t VALUES (1)")
    with pytest.raises(RuntimeError):
        with SES.transaction(path=p, settings=st) as conn:
            conn.execute("INSERT INTO t VALUES (2)")
            raise RuntimeError("boom")
    with SES.connection(path=p, settings=st, read_only=True) as ro:
        assert ro.execute("SELECT COUNT(*) FROM t").fetchone()[0] == 1     # 2 已回滚


def test_transaction_is_begin_immediate(tmp_path):
    """transaction() 先取写锁：第二个事务在 busy_timeout 内等待，超时抛 BUSY（→ 瞬时）"""
    p = tmp_path / "x.db"
    st = CFG.DBSettings(sqlite_path=p)
    with SES.connection(path=p, settings=st) as c0:
        c0.execute("CREATE TABLE t(a)")
    with SES.transaction(path=p, settings=st) as first:
        assert first.in_transaction
        t0 = time.monotonic()
        with pytest.raises(sqlite3.OperationalError) as ei:
            with SES.transaction(path=p, settings=st, timeout_ms=150) as second:
                pass
        assert time.monotonic() - t0 >= 0.15
    assert isinstance(classify(ei.value), TransientDBError)
    # 第二个事务等到锁释放后能成功
    with SES.transaction(path=p, settings=st, timeout_ms=2000) as late:
        late.execute("INSERT INTO t VALUES (1)")


def test_connection_write_and_read_only_mutually_exclusive(tmp_path):
    with pytest.raises(ValueError):
        with SES.connection(path=tmp_path / "x.db", write=True, read_only=True):
            pass


def test_connection_unsupported_backend(tmp_path):
    st = CFG.DBSettings(backend="postgres", sqlite_path=tmp_path / "x.db")
    with pytest.raises(PermanentDBError):
        with SES.connection(settings=st):
            pass
    assert not (tmp_path / "x.db").exists()


def test_connection_stmt_budget_interrupts_slow_statement(tmp_path):
    """stmt 预算（progress handler 近似）：超时的语句以 SQLITE_INTERRUPT 中断；预算为 0 → 关闭"""
    p = tmp_path / "x.db"
    st = CFG.DBSettings(sqlite_path=p, stmt_write_ms=60)
    with SES.connection(path=p, settings=st) as c0:
        c0.execute("CREATE TABLE t(a)")
    t0 = time.monotonic()
    with pytest.raises(sqlite3.OperationalError, match="interrupted") as ei:
        with SES.connection(path=p, settings=st) as conn:
            conn.execute("WITH RECURSIVE s(x) AS (SELECT 1 UNION ALL SELECT x+1 FROM s) "
                         "INSERT INTO t SELECT x FROM s")      # 无界递归，直到被预算打断
    assert time.monotonic() - t0 < 5.0
    assert isinstance(classify(ei.value), PermanentDBError)    # INTERRUPT → 永久（保守）
    # 预算为 0 → 关闭，有界语句正常完成
    st0 = CFG.DBSettings(sqlite_path=p, stmt_write_ms=0)
    with SES.connection(path=p, settings=st0) as conn:
        conn.execute("WITH RECURSIVE s(x) AS (SELECT 1 UNION ALL SELECT x+1 FROM s WHERE x < 50) "
                     "INSERT INTO t SELECT x FROM s")
    with SES.connection(path=p, settings=st0, read_only=True) as ro:
        assert ro.execute("SELECT COUNT(*) FROM t").fetchone()[0] == 50


def test_connection_read_only_missing_file_is_permanent(tmp_path):
    with pytest.raises(sqlite3.OperationalError):
        with SES.connection(path=tmp_path / "missing.db", read_only=True):
            pass


def test_connection_creates_parent_dir(tmp_path):
    p = tmp_path / "deep" / "dir" / "x.db"
    with SES.connection(path=p) as conn:
        conn.execute("CREATE TABLE t(a)")
    assert p.exists()


def test_connection_is_threadsafe_across_threads(tmp_path):
    """按操作开关：不同线程各自开连接互不干扰（无线程本地长连接）"""
    p = tmp_path / "x.db"
    st = CFG.DBSettings(sqlite_path=p)
    with SES.connection(path=p, settings=st) as c0:
        c0.execute("CREATE TABLE t(a INTEGER)")
    errors = []

    def worker(i):
        try:
            for _ in range(20):
                with SES.transaction(path=p, settings=st) as c:
                    c.execute("INSERT INTO t VALUES (?)", (i,))
        except Exception as e:  # pragma: no cover
            errors.append(e)

    ts = [threading.Thread(target=worker, args=(i,)) for i in range(8)]
    [t.start() for t in ts]
    [t.join(10) for t in ts]
    assert not errors
    with SES.connection(path=p, settings=st, read_only=True) as ro:
        assert ro.execute("SELECT COUNT(*) FROM t").fetchone()[0] == 160


# ----------------------------------------------------------------------------
# engine
# ----------------------------------------------------------------------------

def test_engine_singleton_and_dispose(monkeypatch, tmp_path):
    ENG.dispose()
    monkeypatch.setattr(SDL, "resolve_db_path", lambda: tmp_path / "qi_data.db")
    e1 = ENG.get_engine()
    assert ENG.get_engine() is e1 and e1.is_sqlite
    d = e1.describe()
    assert d["backend"] == "sqlite" and d["pragmas"]["foreign_keys"] == "ON" and d["pragmas"]["journal_mode"] == "WAL"
    ENG.dispose()
    assert ENG.get_engine() is not e1
    ENG.dispose()
    # 给定 settings 时按给定值装配
    st = CFG.DBSettings(sqlite_path=tmp_path / "y.db")
    assert ENG.get_engine(st).settings is st
    ENG.dispose()


def test_engine_connect_uses_own_settings(tmp_path):
    st = CFG.DBSettings(sqlite_path=tmp_path / "y.db")
    with ENG.Engine(st).connect() as conn:
        conn.execute("CREATE TABLE t(a)")
    assert (tmp_path / "y.db").exists()


# ----------------------------------------------------------------------------
# resolve_db_path：QI_DATA_DB 覆盖
# ----------------------------------------------------------------------------

def test_resolve_db_path_env_override(tmp_path, monkeypatch):
    target = tmp_path / "elsewhere" / "qi_data.db"
    monkeypatch.setenv("QI_DATA_DB", str(target))
    assert SDL.resolve_db_path() == target
    assert target.parent.is_dir() and not target.exists()    # 只建目录，不建文件
    monkeypatch.setenv("QI_DATA_DB", "  ")
    monkeypatch.setattr(SDL, "_ECS_DATA_DIR", tmp_path / "no_such_efs" / "data")
    monkeypatch.setattr(SDL, "_LOCAL_DATA_DIR_CANDIDATES", [tmp_path / "data"])
    assert SDL.resolve_db_path() == tmp_path / "data" / "qi_data.db"      # 空值 → 回落原逻辑


# ----------------------------------------------------------------------------
# persistence 快照清单含 audit.db（与审计 sink 同路径解析）
# ----------------------------------------------------------------------------

def test_persistence_default_targets_audit_uses_resolver(tmp_path, monkeypatch):
    from features import persistence as P
    monkeypatch.setenv("QI_USERS_DB", str(tmp_path / "u" / "users.db"))
    monkeypatch.setenv("QI_AUDIT_DB", str(tmp_path / "aud" / "audit.db"))
    monkeypatch.setattr(SDL, "resolve_db_path", lambda: tmp_path / "qi_data.db")
    t = P.default_targets(include_qi=False)
    assert set(t) == {"users", "audit"}
    assert t["audit"] == tmp_path / "aud" / "audit.db"      # 跟随 QI_AUDIT_DB，而不是 users.db 同目录
    monkeypatch.delenv("QI_AUDIT_DB")
    assert P.default_targets(include_qi=False)["audit"] == tmp_path / "u" / "audit.db"
