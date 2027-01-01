# -*- coding: utf-8 -*-
"""QI-DL-032 PR-A：SQLAlchemy 基座 + MetaRepository（仓库层样板）

覆盖:
1. db.engine.build_sa_engine：ro 物理拒写 / rw 写入持久化 / NullPool 每次 checkout 新连接 / rw begin 发 BEGIN IMMEDIATE
2. db.repo.meta.MetaRepository：refresh ↔ get_freshness 往返；无表 / 无记录返回三键 None；非法表名拒绝
3. ``:name`` 参数的 SQL 在裸 sqlite3 连接上同样可用（迁移期共用一份 SQL 的前提）
4. pd.read_sql 经 SA 连接与裸连接 dtype / 值逐位一致（G7 契约在仓库路径上的前提）
5. QIDataDB 门面委托：get_freshness / refresh_meta 走仓库；_write_meta 在裸连接事务内与仓库读回一致
6. 安全与边界：pg_dsn 不进 repr；postgres 后端的 SA engine 本波抛 PermanentDBError
"""

import sqlite3
import threading
from dataclasses import replace

import pandas as pd
import pytest
from sqlalchemy import text
from sqlalchemy.exc import OperationalError

from db.config import DBSettings
from db.engine import Engine, build_sa_engine, dispose, get_engine
from db.errors import PermanentDBError
from db.repo.meta import GET_FRESHNESS_SQL, UPSERT_META_SQL, MetaRepository, meta_params
from features import sqlite_data_layer as SDL

DDL = """
CREATE TABLE IF NOT EXISTS data_meta (
    table_name TEXT PRIMARY KEY, last_updated TEXT, row_count INTEGER, source TEXT
);
CREATE TABLE IF NOT EXISTS stock_history (code TEXT, date TEXT, close REAL);
"""


@pytest.fixture
def settings(tmp_path, monkeypatch):
    monkeypatch.setenv("QI_DATA_DB", str(tmp_path / "qi_data.db"))   # 绝不碰已跟踪的 data/qi_data.db
    return DBSettings(backend="sqlite", sqlite_path=tmp_path / "qi_data.db", busy_timeout_ms=30_000)


@pytest.fixture
def seeded(settings):
    """带 DDL 的库 + 两行 stock_history。"""
    c = sqlite3.connect(str(settings.sqlite_path))
    c.executescript(DDL)
    c.executemany("INSERT INTO stock_history VALUES (?, ?, ?)", [("600519", "2024-01-02", 1700.0), ("600519", "2024-01-03", 1710.0)])
    c.commit()
    c.close()
    return settings


@pytest.fixture
def repo(seeded):
    return MetaRepository(engine=Engine(settings=seeded))


def test_build_sa_engine_ro_refuses_write_and_rw_persists(seeded):
    ro = build_sa_engine(seeded, read_only=True)
    rw = build_sa_engine(seeded, read_only=False)
    with ro.connect().execution_options(isolation_level="AUTOCOMMIT") as conn:
        assert conn.execute(text("SELECT count(*) FROM stock_history")).scalar() == 2
        with pytest.raises(OperationalError, match="readonly"):
            conn.execute(text("INSERT INTO stock_history VALUES ('x', 'y', 1.0)"))
    with rw.begin() as conn:
        conn.execute(text("INSERT INTO stock_history VALUES (:c, :d, :p)"), {"c": "000001", "d": "2024-01-02", "p": 10.0})
    # ro 看得到 rw 已提交的行；且 ro 连接上 PRAGMA query_only 生效
    with ro.connect().execution_options(isolation_level="AUTOCOMMIT") as conn:
        assert conn.execute(text("SELECT count(*) FROM stock_history")).scalar() == 3
        assert conn.exec_driver_sql("PRAGMA query_only").scalar() == 1


def test_sa_engine_null_pool_opens_new_connection_per_checkout(seeded):
    """NullPool：每次 checkout 都触发一次 connect 事件（语句预算按次重置的前提）。
    不用 id() 判断——前一个连接被回收后 id 会被复用。"""
    from sqlalchemy import event
    eng = build_sa_engine(seeded)
    fired = []
    event.listen(eng, "connect", lambda dbapi_conn, rec: fired.append(1))
    for _ in range(3):
        with eng.connect().execution_options(isolation_level="AUTOCOMMIT") as conn:
            conn.execute(text("SELECT 1"))
    assert len(fired) == 3


def test_rw_begin_takes_immediate_lock(seeded):
    """rw engine 的 begin 事件发 BEGIN IMMEDIATE：持锁期间第二个写者（busy_timeout 50ms）被拒。"""
    eng = build_sa_engine(replace(seeded, busy_timeout_ms=50))
    outcome = {}

    def _other_writer():
        try:
            with eng.begin() as c2:
                c2.execute(text("INSERT INTO stock_history VALUES ('2', '3', 4.0)"))
            outcome["other"] = "ok"
        except OperationalError as e:
            outcome["other"] = str(e)

    with eng.begin() as c1:
        c1.execute(text("INSERT INTO stock_history VALUES ('1', '2', 3.0)"))
        t = threading.Thread(target=_other_writer)
        t.start()
        t.join()
    assert "locked" in outcome.get("other", ""), outcome


def test_meta_refresh_and_get_freshness_roundtrip(repo):
    assert repo.get_freshness("stock_history") == {"last_updated": None, "row_count": None, "age_minutes": None}
    assert repo.refresh("stock_history", source="qveris") == 2
    fresh = repo.get_freshness("stock_history")
    assert fresh["row_count"] == 2 and isinstance(fresh["row_count"], int)
    assert fresh["last_updated"] and fresh["age_minutes"] is not None and 0 <= fresh["age_minutes"] < 1
    # 再刷一次是 upsert 而非追加
    assert repo.refresh("stock_history", source="akshare") == 2
    with repo.read() as conn:
        assert conn.execute(text("SELECT count(*) FROM data_meta WHERE table_name='stock_history'")).scalar() == 1


def test_meta_get_freshness_missing_table_returns_none_dict(settings):
    # 空 DB：data_meta 不存在 → 读失败被吞成三键 None（门面历史契约），不抛
    r = MetaRepository(engine=Engine(settings=settings))
    assert r.get_freshness("nope") == {"last_updated": None, "row_count": None, "age_minutes": None}


def test_meta_refresh_rejects_bad_table_name(repo):
    for bad in ("stock_history; DROP TABLE x", "1;2", "", "with space"):
        with pytest.raises(ValueError):
            repo.refresh(bad)


def test_meta_sql_with_named_params_works_on_raw_sqlite_connection(seeded):
    """裸 sqlite3 连接原生支持 :name + dict——与仓库共用同一份 UPSERT_META_SQL。"""
    c = sqlite3.connect(str(seeded.sqlite_path))
    c.executescript(DDL)
    c.execute(UPSERT_META_SQL, meta_params("stock_history", 7, "unit", now="2027-01-01 10:00:00"))
    c.commit()
    row = c.execute(GET_FRESHNESS_SQL, {"table_name": "stock_history"}).fetchone()
    c.close()
    assert row == ("2027-01-01 10:00:00", 7)


def test_read_sql_dtype_parity_sa_vs_raw(repo):
    repo.refresh("stock_history")
    raw = sqlite3.connect(str(repo.settings.sqlite_path))
    expected = pd.read_sql(GET_FRESHNESS_SQL, raw, params={"table_name": "stock_history"})
    raw.close()
    with repo.read() as conn:
        got = pd.read_sql(text(GET_FRESHNESS_SQL), conn, params={"table_name": "stock_history"})
    pd.testing.assert_frame_equal(got, expected, check_dtype=True, check_exact=True)
    assert list(got.dtypes.astype(str)) == ["object", "int64"] or list(got.dtypes.astype(str)) == ["str", "int64"]


def test_facade_delegates_to_meta_repository(seeded, monkeypatch):
    monkeypatch.setattr(SDL.QIDataDB, "_instance", None)
    db = SDL.QIDataDB(str(seeded.sqlite_path))          # _init_db 在已有库上幂等
    assert isinstance(db._meta, MetaRepository) and db._meta.settings.sqlite_path == seeded.sqlite_path
    # 门面 refresh/get 与仓库直读一致
    assert db.refresh_meta("stock_history", source="qveris") == 2
    via_facade = db.get_freshness("stock_history")
    direct = db._meta.get_freshness("stock_history")
    assert via_facade["last_updated"] == direct["last_updated"] and via_facade["row_count"] == direct["row_count"] == 2
    assert abs(via_facade["age_minutes"] - direct["age_minutes"]) < 0.01   # 两次调用间时间在走
    # _write_meta 仍在裸连接事务内工作（其它 upsert 的 A6 原子路径），仓库能读回
    with db.transaction() as conn:
        db._write_meta(conn, "stock_history", 99, "legacy")
    after = db.get_freshness("stock_history")
    assert after["row_count"] == 99


def test_pg_dsn_not_in_repr(monkeypatch):
    monkeypatch.setenv("QI_PG_DSN", "postgresql+psycopg://u:SECRET@h/db")
    monkeypatch.setenv("QI_DATA_DB", "x.db")
    s = DBSettings.from_env()
    assert s.pg_dsn and "SECRET" not in repr(s) and "SECRET" not in str(s)
    assert "pg_dsn" not in Engine(settings=s).describe()


def test_postgres_sa_engine_requires_dsn_and_builds_psycopg_engine(settings):
    # QI-DL-033 起支持 PG：无 DSN 仍明确拒绝；有 DSN 则构建 postgresql+psycopg 引擎（此处不连库）
    with pytest.raises(PermanentDBError):
        build_sa_engine(settings.with_backend("postgres"))
    pg = settings.with_backend("postgres")
    from dataclasses import replace as _dc_replace
    pg = _dc_replace(pg, pg_dsn="postgresql://u:p@127.0.0.1:5432/qi")
    eng = build_sa_engine(pg, read_only=True)
    try:
        assert eng.dialect.name == "postgresql" and eng.dialect.driver == "psycopg"
    finally:
        eng.dispose()


def test_dispose_clears_singleton_and_disposes_sa_engines(seeded):
    dispose()
    eng = get_engine(seeded)
    sa = eng.sa()
    assert eng.sa() is sa                           # 懒建后缓存
    dispose()
    assert get_engine(seeded) is not eng            # 单例已清，重建
    dispose()
