# -*- coding: utf-8 -*-
"""QI-DL-035：UserDB 后端选择与 PG 委托的纯单元测试（不需要 PG 实例）。

真实 PostgreSQL 17 上的读写/legacy 形状/权限见 ``test_pg_users_integration.py``（db-gates.yml）。
"""
from datetime import date, datetime, timedelta, timezone

import pytest

from auth import database as AUTH
from db.config import DBSettings
from db.errors import PermanentDBError
from db.users_pg import PgUsersStore, _jsonb_text, _legacy_row


# ------------------------------------------------------------------ 后端选择

def test_default_backend_is_sqlite(monkeypatch, tmp_path):
    monkeypatch.delenv("QI_DB_BACKEND", raising=False)
    monkeypatch.setenv("QI_USERS_DB", str(tmp_path / "users.db"))
    db = AUTH.UserDB()
    assert db.backend == "sqlite" and db._pg is None
    assert (tmp_path / "users.db").exists()


def test_postgres_backend_requires_dsn_and_never_falls_back_to_sqlite(monkeypatch, tmp_path):
    monkeypatch.setenv("QI_DB_BACKEND", "postgres")
    monkeypatch.delenv("QI_PG_DSN", raising=False)
    users_path = tmp_path / "users.db"
    monkeypatch.setenv("QI_USERS_DB", str(users_path))
    with pytest.raises(PermanentDBError):
        AUTH.UserDB()
    assert not users_path.exists()                      # 缺 DSN 明确失败，绝不静默建本地 sqlite


def test_postgres_backend_does_not_touch_sqlite_and_blocks_raw_conn(monkeypatch, tmp_path):
    monkeypatch.setenv("QI_DB_BACKEND", "postgres")
    monkeypatch.setenv("QI_PG_DSN", "postgresql://u:p@127.0.0.1:1/qi")   # 只构造不连库
    users_path = tmp_path / "users.db"
    monkeypatch.setenv("QI_USERS_DB", str(users_path))
    db = AUTH.UserDB()
    assert db.backend == "postgres" and isinstance(db._pg, PgUsersStore)
    assert not users_path.exists()                      # PG 模式不建也不写本地 users.db
    with pytest.raises(PermanentDBError):
        with db._conn():
            pass


def test_explicit_db_path_stays_sqlite_even_when_env_says_postgres(monkeypatch, tmp_path):
    monkeypatch.setenv("QI_DB_BACKEND", "postgres")
    monkeypatch.delenv("QI_PG_DSN", raising=False)
    db = AUTH.UserDB(db_path=str(tmp_path / "u" / "v.db"))
    assert db.backend == "sqlite" and db._pg is None
    assert (tmp_path / "u" / "v.db").exists()


def test_unknown_backend_raises(monkeypatch, tmp_path):
    monkeypatch.setenv("QI_DB_BACKEND", "mysql")
    monkeypatch.setenv("QI_USERS_DB", str(tmp_path / "u.db"))
    with pytest.raises(PermanentDBError):
        AUTH.UserDB()


def test_postgres_with_explicit_db_path_conflict_raises(monkeypatch, tmp_path):
    monkeypatch.setenv("QI_USERS_DB", str(tmp_path / "x.db"))
    with pytest.raises(PermanentDBError):
        AUTH.UserDB(db_path=str(tmp_path / "x.db"), backend="postgres")


def test_pg_store_requires_dsn_when_no_engine():
    with pytest.raises(PermanentDBError):
        PgUsersStore(settings=DBSettings())


# ------------------------------------------------------------------ legacy 形状 / jsonb 入参

def test_legacy_row_converts_pg_types_to_sqlite_shape():
    utc_plus8 = timezone(timedelta(hours=8))
    row = {
        "id": 1,
        "is_admin": True,
        "trial_used": False,
        "is_used": False,
        "created_at": datetime(2027, 1, 1, 12, 0, 0, tzinfo=utc_plus8),
        "day": date(2027, 1, 1),
        "last_login": None,
        "details_json": {"k": 1},
    }
    out = _legacy_row(row)
    assert out["is_admin"] == 1 and out["trial_used"] == 0 and out["is_used"] == 0
    assert type(out["is_admin"]) is int and type(out["trial_used"]) is int   # bool → 0/1（dashboard 依赖）
    assert out["created_at"] == "2027-01-01 12:00:00" and out["created_at"][:10] == "2027-01-01"
    assert out["day"] == "2027-01-01"
    assert out["last_login"] is None
    assert out["details_json"] == '{"k": 1}'


def test_legacy_row_normalizes_utc_to_shanghai_local_string():
    row = {"login_time": datetime(2027, 1, 1, 16, 30, 0, tzinfo=timezone.utc)}  # 北京 01-02 00:30
    assert _legacy_row(row)["login_time"] == "2027-01-02 00:30:00"


def test_jsonb_text_empty_valid_and_plain():
    assert _jsonb_text(None) is None
    assert _jsonb_text("") is None
    assert _jsonb_text("   ") is None
    assert _jsonb_text('{"k": 1}') == '{"k": 1}'
    assert _jsonb_text("[1, 2]") == "[1, 2]"
    assert _jsonb_text("plain text") == '"plain text"'
    assert _jsonb_text({"a": 1}) == '{"a": 1}'
