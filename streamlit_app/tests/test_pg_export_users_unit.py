# -*- coding: utf-8 -*-
"""QI-DL-053 遗留：pg_export_users.py（PG auth 五表 -> SQLite users.db 回滚回灌）单测 + PG 集成测试。

- 纯函数 / SQLite 部分不联网不连 PG（转换与 02_migrate.py 的 CONV 互逆锁定、覆盖写与序列续号、假 PG 摘要）；
- 集成测试需 QI_TEST_PG_DSN（db-gates pg-migration 已注入；本地跑法见 deploy/pg/README.md），否则 skip。
"""
from __future__ import annotations

import importlib.util
import json
import sqlite3
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
EXPORT_PY = REPO_ROOT / "deploy" / "pg" / "pg_export_users.py"
MIGRATE_PY = REPO_ROOT / "deploy" / "pg" / "02_migrate.py"
SH = ZoneInfo("Asia/Shanghai")


def _load(path: Path, name: str):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod          # dataclasses 需要模块已注册
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture(scope="module")
def ex():
    return _load(EXPORT_PY, "qi_pg_export_users_under_test")


@pytest.fixture(scope="module")
def mig():
    return _load(MIGRATE_PY, "qi_migrate_for_export_test")


# --------------------------------------------------------------------------- converters
def test_out_ts_formats_and_roundtrip_with_migrate(ex, mig):
    dt = datetime(2027, 1, 2, 6, 45, 12, tzinfo=timezone.utc)            # 上海 14:45:12
    assert ex.out_ts(dt) == "2027-01-02 14:45:12"
    assert mig.c_ts(ex.out_ts(dt)) == dt                      # 同一时刻（aware datetime 按时刻比较）
    dt_us = datetime(2027, 1, 2, 6, 45, 12, 123456, tzinfo=timezone.utc)
    s = ex.out_ts(dt_us)
    assert s == "2027-01-02T14:45:12.123456"                              # 02_migrate TS_FORMATS 可解析
    assert mig.c_ts(s) == dt_us
    # naive 兜底按上海时区解释
    assert ex.out_ts(datetime(2027, 1, 2, 14, 45, 12)) == "2027-01-02 14:45:12"
    assert ex.out_ts(None) is None
    # 跨日/时区：UTC 前一日 16:00 -> 上海次日 00:00
    assert ex.out_ts(datetime(2027, 1, 1, 16, 0, 0, tzinfo=timezone.utc)) == "2027-01-02 00:00:00"


def test_bool_int_json_roundtrip_with_migrate(ex, mig):
    assert ex.out_bool(True) == 1 and ex.out_bool(False) == 0 and ex.out_bool(None) is None
    assert mig.c_bool(ex.out_bool(True)) is True and mig.c_bool(ex.out_bool(False)) is False
    assert ex.out_int(5) == 5 and ex.out_int(None) is None
    assert ex.out_text("x") == "x" and ex.out_text(None) is None
    js = ex.out_json({"a": 1, "b": ["x", "中文"]})
    assert isinstance(js, str) and " " not in js.split('"')[0]                # 紧凑 JSON
    assert mig.c_json(js).obj == {"a": 1, "b": ["x", "中文"]}
    assert ex.out_json(None) is None
    assert ex.out_json("abc") == '"abc"'                                      # JSON 标量串与 c_json 互逆
    assert mig.c_json(ex.out_json("abc")).obj == "abc"


def test_convert_rows_column_kinds(ex):
    rows = [(1, "alice", "a@x", "hash", datetime(2027, 1, 1, 0, 0, 0, tzinfo=timezone.utc),
             True, False, None, True)]
    kinds = ("i8", "text", "text", "text", "ts", "bool", "bool", "ts", "bool")
    out = ex.convert_rows(rows, kinds)
    assert out == [(1, "alice", "a@x", "hash", "2027-01-01 08:00:00", 1, 0, None, 1)]


# --------------------------------------------------------------------------- SQLite write path
def test_write_rows_overwrites_and_resets_sqlite_sequence(ex, tmp_path):
    db = tmp_path / "users.db"
    conn = sqlite3.connect(str(db), isolation_level=None)
    ex.ensure_schema(conn)
    data = {
        "users": [(1, "u1", "e1", "h1", "2027-01-01 00:00:00", 0, 1, "2027-01-01 00:00:00", 1),
                  (2, "u2", "e2", "h2", "2027-01-01 00:00:01", 1, 0, None, 1)],
        "login_history": [(1, 1, "2027-01-01 00:00:02", "1.2.3.4", "UA")],
        "usage_log": [(1, 2, "act", "page", "2027-01-01 00:00:03", '{"k":1}')],
        "activation_codes": [(1, "CODE1", 1, 0, None, None, "2027-01-01 00:00:00", "note")],
        "registration_attempts": [(1, "5.6.7.8", "2027-01-01 00:00:04")],
    }
    ex.write_rows(conn, data)
    assert ex.sqlite_counts(conn) == {"users": 2, "login_history": 1, "usage_log": 1,
                                      "activation_codes": 1, "registration_attempts": 1}
    seq = dict(conn.execute("SELECT name, seq FROM sqlite_sequence").fetchall())
    assert seq == {"users": 2, "login_history": 1, "usage_log": 1, "activation_codes": 1,
                   "registration_attempts": 1}
    # AUTOINCREMENT 续号：下一次插入从 max(id)+1 开始
    conn.execute("INSERT INTO users (username, password_hash, created_at) VALUES ('u3','h3','2027-01-02 00:00:00')")
    assert conn.execute("SELECT id FROM users WHERE username='u3'").fetchone()[0] == 3

    # 覆盖写：新数据更少 -> 行数/序列同步回退（不留旧行、不跳号）
    ex.write_rows(conn, {"users": [(1, "only", "e", "h", "2027-01-02 00:00:00", 0, 0, None, 1)]})
    assert ex.sqlite_counts(conn) == {"users": 1, "login_history": 0, "usage_log": 0,
                                      "activation_codes": 0, "registration_attempts": 0}
    seq = dict(conn.execute("SELECT name, seq FROM sqlite_sequence").fetchall())
    assert seq == {"users": 1}
    conn.execute("INSERT INTO users (username, password_hash, created_at) VALUES ('u2','h','2027-01-02 00:00:00')")
    assert conn.execute("SELECT id FROM users WHERE username='u2'").fetchone()[0] == 2
    conn.close()


def test_export_users_backup_report_and_mismatch(ex, tmp_path, monkeypatch):
    db = tmp_path / "users.db"
    conn = sqlite3.connect(str(db), isolation_level=None)
    ex.ensure_schema(conn)
    conn.execute("INSERT INTO users (username, password_hash, created_at) VALUES ('old','h','2027-01-01 00:00:00')")
    conn.close()

    fake = {"users": [(1, "new", "e", "h", "2027-01-02 00:00:00", 0, 0, None, 1)]}
    monkeypatch.setattr(ex, "fetch_pg", lambda dsn: fake)
    rep = ex.export_users("postgresql://u:p@127.0.0.1:5432/qi", db, backup=True)
    assert rep["ok"] is True and rep["backup"] and Path(rep["backup"]).is_file()
    assert rep["tables"]["users"] == {"pg": 1, "sqlite": 1}
    # 旧行被覆盖、备份里仍是旧行
    conn = sqlite3.connect(str(db))
    assert conn.execute("SELECT username FROM users").fetchall() == [("new",)]
    conn.close()
    bak = sqlite3.connect(rep["backup"])
    assert bak.execute("SELECT username FROM users").fetchall() == [("old",)]
    bak.close()

    # 假 PG 数据里出现重复主键 -> 写入失败（事务回滚，目标文件保持上次内容）
    monkeypatch.setattr(ex, "fetch_pg", lambda dsn: {"users": [fake["users"][0], fake["users"][0]]})
    with pytest.raises(sqlite3.IntegrityError):
        ex.export_users("postgresql://u:p@127.0.0.1:5432/qi", db, backup=False)
    conn = sqlite3.connect(str(db))
    assert conn.execute("SELECT username FROM users").fetchall() == [("new",)]
    conn.close()


def test_cli_requires_dsn_and_never_prints_it(tmp_path, monkeypatch, capsys):
    ex = _load(EXPORT_PY, "qi_pg_export_users_cli_test")
    monkeypatch.delenv("QI_PG_DSN", raising=False)
    assert ex.main(["--users-db", str(tmp_path / "u.db")]) == 2
    assert "需要 --pg-dsn" in capsys.readouterr().err

    secret = "pw-should-not-appear-9f3a"
    orig_export = ex.export_users

    def _boom(dsn, db, backup=True):
        raise RuntimeError(f"boom dsn={dsn} pw={secret}")

    monkeypatch.setattr(ex, "export_users", _boom)
    rc = ex.main(["--pg-dsn", f"postgresql://qi_app:{secret}@127.0.0.1:5432/qi", "--users-db", str(tmp_path / "u.db")])
    out = capsys.readouterr()
    assert rc == 2 and "boom" in out.err
    assert secret not in out.err and secret not in out.out       # 口令与 DSN 都被脱敏

    # 成功路径：输出 JSON 摘要、rc=0；--no-backup 生效
    monkeypatch.setattr(ex, "export_users", orig_export)
    monkeypatch.setattr(ex, "fetch_pg", lambda dsn: {"users": [(1, "u", "e", "h", "2027-01-01 00:00:00", 0, 0, None, 1)]})
    rc = ex.main(["--pg-dsn", "postgresql://qi_app:x@127.0.0.1:5432/qi",
                  "--users-db", str(tmp_path / "ok.db"), "--no-backup"])
    cap = capsys.readouterr()
    assert rc == 0 and secret not in cap.out + cap.err
    rep = json.loads(cap.out.strip().splitlines()[-1])
    assert rep["ok"] is True and rep["backup"] is None and rep["tables"]["users"] == {"pg": 1, "sqlite": 1}


# --------------------------------------------------------------------------- PG integration
def _pg_dsn() -> str:
    import os
    return os.environ.get("QI_TEST_PG_DSN", "").strip()


@pytest.mark.skipif(not _pg_dsn(), reason="需要 QI_TEST_PG_DSN（PG 集成测试；db-gates 已注入）")
def test_export_users_against_real_pg_roundtrip(ex, tmp_path):
    import psycopg
    from psycopg import sql as pgsql

    dsn = _pg_dsn()
    out_db = tmp_path / "users_exported.db"
    rep = ex.export_users(dsn, out_db, backup=False)
    assert rep["ok"] is True

    conn = sqlite3.connect(str(out_db))
    conn.row_factory = sqlite3.Row
    with psycopg.connect(dsn) as pg:
        for table, cols, kinds in ex.TABLES:
            q = pgsql.SQL("SELECT {} FROM auth.{} ORDER BY id").format(
                pgsql.SQL(", ").join(pgsql.Identifier(c) for c in cols), pgsql.Identifier(table))
            pg_rows = [tuple(r) for r in pg.execute(q).fetchall()]
            want = ex.convert_rows(pg_rows, kinds)
            got = [tuple(r) for r in conn.execute(
                f'SELECT {", ".join(chr(34) + c + chr(34) for c in cols)} FROM "{table}" ORDER BY id').fetchall()]
            assert got == want, f"{table} rows differ"
            assert rep["tables"][table] == {"pg": len(pg_rows), "sqlite": len(pg_rows)}
    conn.close()

    # 幂等重跑：行数不变，且默认会先备份
    rep2 = ex.export_users(dsn, out_db, backup=True)
    assert rep2["ok"] is True and rep2["backup"] and Path(rep2["backup"]).is_file()
    assert {t: v["sqlite"] for t, v in rep2["tables"].items()} == {t: v["pg"] for t, v in rep["tables"].items()}

    # 导出结果可被 02_migrate.load_table 解析（即 04_reconcile 对账入口，ts/bool/json 格式兼容）
    mig = _load(MIGRATE_PY, "qi_migrate_for_export_int_test")
    c = sqlite3.connect(str(out_db))
    for t in mig.TABLES:
        if t.src_db != "users":
            continue
        rows = mig.load_table(c, t)
        assert len(rows) == rep["tables"][t.src]["pg"]
    c.close()
