# -*- coding: utf-8 -*-
"""QI-DL-013/014/019 缺陷修复：A1 / A2 / A3 / A5 / A6 / A7 / A9 / A10 + 收口回归守卫

- A1 get_freshness 兼容 ISO-T；dashboard_v2._cached_data_date 同类 workaround 改用 parse_ts
- A2 refresh_meta 表级 COUNT(*)；qveris_source 不再用单只股票行数覆盖 meta
- A3 predictions_log 幂等迁移（去重 → 唯一索引；组内不等则中止）；log_predictions 真正 upsert
- A5 eastmoney_direct 不再重置 QIDataDB 单例
- A6 "DELETE + to_sql" 全替换与 data_meta 同一事务（注入失败后 meta 与数据一致）
- A7 upsert_stock_history 真正 executemany upsert（并发两个写入者不抛 IntegrityError）
- A9/A10 UserDB._conn 上下文管理 + close + busy_timeout + foreign_keys
- QI-DL-019 非 ml 调用点不再直接拿 _get_conn()；_get_conn 标 DeprecationWarning
"""

import re
import sqlite3
import threading
import warnings
from datetime import datetime, timedelta
from pathlib import Path

import pandas as pd
import pytest

from db import config as CFG
from features import eastmoney_direct as EM
from features import sqlite_data_layer as SDL

APP_DIR = Path(__file__).resolve().parent.parent


# ----------------------------------------------------------------------------
# helpers
# ----------------------------------------------------------------------------

def _meta(db, table):
    with db.connection(read_only=True) as c:
        row = c.execute("SELECT last_updated, row_count, source FROM data_meta WHERE table_name=?", (table,)).fetchone()
    return dict(row) if row else None


def _count(db, table, where="1=1", params=()):
    with db.connection(read_only=True) as c:
        return c.execute(f"SELECT COUNT(*) FROM {table} WHERE {where}", params).fetchone()[0]


def _has_ux(db):
    with db.connection(read_only=True) as c:
        return c.execute("SELECT 1 FROM sqlite_master WHERE type='index' AND name=?", (SDL.PREDLOG_UNIQUE_INDEX,)).fetchone() is not None


def _hist(dates, close=None):
    close = close or [10.0 + i for i in range(len(dates))]
    return pd.DataFrame({"date": dates, "open": close, "close": close, "high": close, "low": close,
                         "volume": [100] * len(dates), "amount": [1000] * len(dates),
                         "pct_change": [1.0] * len(dates), "turnover": [0.5] * len(dates)})


def _spot(codes):
    return pd.DataFrame({"code": codes, "name": [f"股票{c}" for c in codes],
                         "latest_price": [10.0] * len(codes)})


@pytest.fixture
def fresh_db(tmp_path, monkeypatch):
    """未初始化的 qi 库路径 + 重置单例（用于"先播种再实例化触发迁移"的测试）"""
    db_path = tmp_path / "seed" / "qi_data.db"
    db_path.parent.mkdir(parents=True)
    monkeypatch.setattr(SDL.QIDataDB, "_instance", None)
    SDL.QIDataDB._instance = None
    yield db_path
    if SDL.QIDataDB._instance is not None:
        try:
            SDL.QIDataDB._instance.close()
        except Exception:
            pass


def _seed_predictions(db_path, groups=10, dup=4, conflict=False, null_mix=False):
    c = sqlite3.connect(str(db_path))
    c.executescript(SDL._CREATE_TABLES_SQL)
    rows = []
    rid = 0
    for g in range(groups):
        for k in range(dup):
            rid += 1
            rows.append((rid, "2026-11-23 11:51:20", "m1", f"{600000 + g:06d}", "2026-11-20", 1.5 + g))
    c.executemany("INSERT INTO predictions_log (id, ts, model_id, code, asof_date, pred_20d) VALUES (?,?,?,?,?,?)", rows)
    if conflict:   # 一组重复键但 pred_20d 不等
        c.executemany("INSERT INTO predictions_log (ts, model_id, code, asof_date, pred_20d) VALUES (?,?,?,?,?)", [
            ("t", "m1", "000001", "2026-11-20", 1.0), ("t", "m1", "000001", "2026-11-20", 2.0)])
    if null_mix:   # NULL 与非 NULL 混合也算不等
        c.executemany("INSERT INTO predictions_log (ts, model_id, code, asof_date, pred_20d) VALUES (?,?,?,?,?)", [
            ("t", "m1", "000002", "2026-11-20", None), ("t", "m1", "000002", "2026-11-20", 3.0)])
    c.commit()
    n = c.execute("SELECT COUNT(*) FROM predictions_log").fetchone()[0]
    c.close()
    return n


# ----------------------------------------------------------------------------
# A1
# ----------------------------------------------------------------------------

def test_get_freshness_parses_all_three_ts_formats(qi_db):
    with qi_db.transaction() as c:
        for t, ts in (("t_space", "2026-11-10 07:46:31"), ("t_iso", "2026-11-10T07:46:31"),
                      ("t_iso_us", "2026-11-10T07:46:31.123456")):
            c.execute("INSERT INTO data_meta(table_name,last_updated,row_count,source) VALUES (?,?,?,?) "
                      "ON CONFLICT(table_name) DO UPDATE SET last_updated=excluded.last_updated",
                      (t, ts, 7, "x"))
    for t in ("t_space", "t_iso", "t_iso_us"):
        f = qi_db.get_freshness(t)
        assert f["row_count"] == 7 and isinstance(f["age_minutes"], float)   # ISO-T 不再静默 None
    # 容差 60ms：两次调用各取一次 datetime.now()，get_freshness 自 QI-DL-032 走仓库（NullPool 每次开新连接，~2ms），
    # 不再是旧的线程缓存连接——容差须覆盖每调用延迟，但仍远小于"同一时刻"的任何真实偏差
    assert abs(qi_db.get_freshness("t_iso")["age_minutes"] - qi_db.get_freshness("t_space")["age_minutes"]) < 1e-3
    assert qi_db.get_freshness("nope")["age_minutes"] is None
    with qi_db.transaction() as c:
        c.execute("INSERT INTO data_meta(table_name,last_updated,row_count,source) VALUES ('bad','garbage',1,'x') "
                  "ON CONFLICT(table_name) DO UPDATE SET last_updated=excluded.last_updated")
    assert qi_db.get_freshness("bad") == {"last_updated": "garbage", "row_count": 1, "age_minutes": None}


def test_dashboard_v2_cached_data_date_normalizes_iso(qi_db):
    """dashboard_v2 的 'T'→' ' workaround 改用 parse_ts：三种格式都归一为 'YYYY-MM-DD HH:MM:SS'，显示口径不变"""
    from features import dashboard_v2 as D
    with qi_db.transaction() as c:
        c.execute("INSERT INTO data_meta(table_name,last_updated,row_count,source) VALUES ('stock_history',?,1,'x') "
                  "ON CONFLICT(table_name) DO UPDATE SET last_updated=excluded.last_updated",
                  ("2026-11-10T07:46:31",))
    assert D._cached_data_date() == "2026-11-10 07:46:31"          # 真实路径：只读连接 + normalize_ts
    with qi_db.transaction() as c:
        c.execute("UPDATE data_meta SET last_updated='2026-11-10 07:46:31' WHERE table_name='stock_history'")
    assert D._cached_data_date() == "2026-11-10 07:46:31"          # 旧格式输出不变

    # 微秒 / 垃圾值（不经真实库）
    class FakeRow:
        def __init__(self, v): self.v = v
        def __getitem__(self, i): return self.v

    class FakeConn:
        def __init__(self, v): self.v = v
        def execute(self, sql, *a): return self
        def fetchone(self): return FakeRow(self.v)

    class FakeDB:
        def __init__(self, v): self.v = v

        def connection(self, **kw):
            conn = FakeConn(self.v)

            class CM:
                def __enter__(self): return conn
                def __exit__(self, *a): return False
            return CM()

    orig = SDL.QIDataDB
    try:
        SDL.QIDataDB = lambda *a, **k: FakeDB("2026-11-10T07:46:31.123456")
        assert D._cached_data_date() == "2026-11-10 07:46:31"
        SDL.QIDataDB = lambda *a, **k: FakeDB("garbage")
        assert D._cached_data_date() == "garbage"                   # 无法解析 → 原样返回（不抛）
    finally:
        SDL.QIDataDB = orig


# ----------------------------------------------------------------------------
# A2
# ----------------------------------------------------------------------------

def test_refresh_meta_writes_table_level_count(qi_db):
    qi_db.upsert_stock_history("600519", _hist(["2026-11-10", "2026-11-11"]))
    qi_db.upsert_stock_history("000001", _hist(["2026-11-10", "2026-11-11", "2026-11-12"]))
    assert _meta(qi_db, "stock_history")["row_count"] == 5         # 表级总数，不是最后一只的 3
    n = qi_db.refresh_meta("stock_history", source="qveris")
    assert n == 5 and _meta(qi_db, "stock_history") == {**_meta(qi_db, "stock_history"), "row_count": 5, "source": "qveris"}


def test_qveris_no_longer_overwrites_meta_with_single_stock_rows():
    src = (APP_DIR / "features" / "qveris_source.py").read_text(encoding="utf-8")
    assert '_update_meta("stock_history", len(df)' not in src
    assert 'refresh_meta("stock_history", source="qveris")' in src


# ----------------------------------------------------------------------------
# A3
# ----------------------------------------------------------------------------

def test_a3_migration_dedups_and_creates_unique_index(fresh_db):
    n0 = _seed_predictions(fresh_db, groups=10, dup=4)
    assert n0 == 40
    db = SDL.QIDataDB(db_path=str(fresh_db))                           # 初始化触发迁移
    assert _count(db, "predictions_log") == 10                          # 40 → 10（按组去重）
    assert _has_ux(db)
    with db.connection(read_only=True) as c:
        ids = [r[0] for r in c.execute("SELECT id FROM predictions_log ORDER BY id")]
        assert ids == [1, 5, 9, 13, 17, 21, 25, 29, 33, 37]            # 每组保留 min(id)
        assert c.execute("PRAGMA integrity_check").fetchone()[0] == "ok"


def test_a3_migration_is_idempotent(fresh_db):
    _seed_predictions(fresh_db, groups=5, dup=3)
    db = SDL.QIDataDB(db_path=str(fresh_db))
    assert _count(db, "predictions_log") == 5
    db._migrate_predictions_log()                                      # 再跑一次：无变化、不抛
    db._migrate_predictions_log()
    assert _count(db, "predictions_log") == 5 and _has_ux(db)
    SDL.QIDataDB._instance = None
    db2 = SDL.QIDataDB(db_path=str(fresh_db))                          # 重新初始化（如重启）
    assert db2 is not db and _count(db2, "predictions_log") == 5 and _has_ux(db2)


def test_a3_migration_aborts_when_group_values_differ(fresh_db, caplog):
    n0 = _seed_predictions(fresh_db, groups=4, dup=3, conflict=True)
    db = SDL.QIDataDB(db_path=str(fresh_db))
    assert _count(db, "predictions_log") == n0                          # 保持原状
    assert not _has_ux(db)                                             # 不建唯一索引
    assert any("pred_20d 不一致" in r.getMessage() for r in caplog.records if r.levelname == "ERROR")
    # 无唯一索引时回退为追加写（行为同旧实现），不抛
    db.log_predictions("m1", [("600519", "2026-11-20", 9.9)])
    assert _count(db, "predictions_log") == n0 + 1


def test_a3_migration_aborts_on_null_mix(fresh_db):
    n0 = _seed_predictions(fresh_db, groups=3, dup=2, null_mix=True)
    db = SDL.QIDataDB(db_path=str(fresh_db))
    assert _count(db, "predictions_log") == n0 and not _has_ux(db)


def test_log_predictions_is_a_real_upsert(qi_db):
    rows = [("600519", "2026-11-20", 1.0), ("000001", "2026-11-20", 2.0)]
    qi_db.log_predictions("m1", rows)
    qi_db.log_predictions("m1", rows)                                  # 重复渲染
    qi_db.log_predictions_batch("m1", [("600519", "2026-11-20", 1.7)])  # 覆盖
    assert _count(qi_db, "predictions_log") == 2                        # 不膨胀
    with qi_db.connection(read_only=True) as c:
        assert c.execute("SELECT pred_20d FROM predictions_log WHERE code='600519'").fetchone()[0] == 1.7
        assert c.execute("SELECT pred_20d FROM predictions_log WHERE code='000001'").fetchone()[0] == 2.0
    qi_db.log_predictions("m1", [])
    assert _count(qi_db, "predictions_log") == 2


def test_log_predictions_batch_dedups_within_batch(qi_db):
    qi_db.log_predictions_batch("m1", [("600519", "2026-11-20", 1.0), ("600519", "2026-11-20", 1.1)])
    with qi_db.connection(read_only=True) as c:
        assert c.execute("SELECT COUNT(*), MAX(pred_20d) FROM predictions_log").fetchone()[:] == (1, 1.1)


def test_shap_explainer_uses_batch_upsert():
    src = (APP_DIR / "features" / "shap_explainer.py").read_text(encoding="utf-8")
    assert "log_predictions_batch(_mid, _rows)" in src and "log_predictions(_mid, _rows)" not in src


# ----------------------------------------------------------------------------
# A5
# ----------------------------------------------------------------------------

def test_a5_select_db_first_call_with_path_creates_singleton(tmp_path, monkeypatch):
    monkeypatch.setattr(SDL.QIDataDB, "_instance", None)
    target = tmp_path / "a" / "qi_data.db"
    db = EM._select_db_for_refresh(str(target))
    try:
        assert Path(db._db_path) == target and SDL.QIDataDB._instance is db
    finally:
        db.close()


def test_a5_select_db_never_resets_singleton(qi_db, tmp_path, caplog):
    import logging
    caplog.set_level(logging.WARNING)
    before = SDL.QIDataDB._instance
    # 同一路径：原样返回、无告警
    assert EM._select_db_for_refresh(str(qi_db._db_path)) is qi_db
    assert SDL.QIDataDB._instance is before
    assert not [r for r in caplog.records if "db_path" in r.getMessage()]
    # 不同路径：仍是同一单例、路径不变、只告警
    other = tmp_path / "other" / "qi_data.db"
    db = EM._select_db_for_refresh(str(other))
    assert db is qi_db and SDL.QIDataDB._instance is before and Path(db._db_path) != other
    assert any("不再重置单例" in r.getMessage() for r in caplog.records)
    # 单例仍可用
    qi_db.upsert_stock_history("600519", _hist(["2026-11-10"]))
    assert _count(qi_db, "stock_history") == 1


def test_a5_eastmoney_no_instance_reset_in_source():
    src = (APP_DIR / "features" / "eastmoney_direct.py").read_text(encoding="utf-8")
    code_lines = [ln for ln in src.splitlines() if not ln.lstrip().startswith("#")]
    assert not any(re.match(r"^\s*QIDataDB\._instance\s*=\s*None", ln) for ln in code_lines)


# ----------------------------------------------------------------------------
# A6
# ----------------------------------------------------------------------------

from contextlib import contextmanager


@contextmanager
def _broken_insert():
    """注入事务内 INSERT 失败（A6 原子性验证；QI-DL-033 后写路径为显式 INSERT，不再走 to_sql）"""
    from db.repo import market_data as md_mod
    orig = md_mod.insert_into_sql

    def boom(*a, **k):
        raise RuntimeError("injected insert failure")
    md_mod.insert_into_sql = boom
    try:
        yield
    finally:
        md_mod.insert_into_sql = orig


def test_a6_stock_spot_replace_is_atomic(qi_db):
    qi_db.upsert_stock_spot(_spot(["600519", "000001", "300750"]))
    meta_before = _meta(qi_db, "stock_spot")
    with _broken_insert(), pytest.raises(RuntimeError, match="injected"):
        qi_db.upsert_stock_spot(_spot(["600519"]))                   # 中途失败
    assert _count(qi_db, "stock_spot") == 3                           # 旧数据原样在
    assert _meta(qi_db, "stock_spot") == meta_before                  # meta 未过期
    # 成功路径：数据与 meta 同事务一致
    qi_db.upsert_stock_spot(_spot(["600519", "000001"]))
    assert _count(qi_db, "stock_spot") == 2 and _meta(qi_db, "stock_spot")["row_count"] == 2


def test_a6_sector_flow_replace_is_atomic(qi_db):
    yesterday = (datetime.now() - timedelta(days=1)).strftime("%Y-%m-%d")
    with qi_db.transaction() as c:
        c.executemany("INSERT INTO sector_flow(date, sector_name, net_flow) VALUES (?,?,?)",
                      [(yesterday, "旧板块", 1.0), (datetime.now().strftime("%Y-%m-%d"), "今日旧", 2.0)])
        qi_db._write_meta(c, "sector_flow", 2)
    meta_before = _meta(qi_db, "sector_flow")
    sf = pd.DataFrame({"板块名称": ["银行", "证券"], "涨跌幅": [1, 2], "净流入": [10, 20], "领涨股": ["a", "b"]})
    with _broken_insert(), pytest.raises(RuntimeError, match="injected"):
        qi_db.upsert_sector_flow(sf)
    assert _count(qi_db, "sector_flow") == 2                           # 今日旧行未被删
    assert _meta(qi_db, "sector_flow") == meta_before
    qi_db.upsert_sector_flow(sf)                                       # 成功：昨日 1 + 今日 2
    assert _count(qi_db, "sector_flow") == 3
    assert _meta(qi_db, "sector_flow")["row_count"] == 3


def test_a6_concept_board_replace_is_atomic(qi_db):
    with qi_db.transaction() as c:
        c.execute("INSERT INTO concept_board(date, board_name, net_flow) VALUES (?,?,?)",
                  (datetime.now().strftime("%Y-%m-%d"), "旧概念", 1.0))
        qi_db._write_meta(c, "concept_board", 1, source="static_demo")
    meta_before = _meta(qi_db, "concept_board")
    cb = pd.DataFrame({"板块名称": ["AI", "机器人"], "涨跌幅": [1, 2], "净流入": [10, 20], "领涨股": ["a", "b"]})
    with _broken_insert(), pytest.raises(RuntimeError, match="injected"):
        qi_db.upsert_concept_board(cb, source="eastmoney")
    assert _count(qi_db, "concept_board") == 1 and _meta(qi_db, "concept_board") == meta_before
    qi_db.upsert_concept_board(cb, source="eastmoney")
    assert _count(qi_db, "concept_board") == 2
    assert _meta(qi_db, "concept_board")["row_count"] == 2
    assert _meta(qi_db, "concept_board")["source"] == "eastmoney"


# ----------------------------------------------------------------------------
# A7
# ----------------------------------------------------------------------------

def test_a7_concurrent_writers_do_not_raise_integrity_error(qi_db):
    """两个写入者同时写同一只股票的重叠日期：旧实现（Python set 去重 + to_sql append）第二个会 IntegrityError"""
    a = _hist([f"2026-11-{d:02d}" for d in range(1, 21)])
    b = _hist([f"2026-11-{d:02d}" for d in range(10, 31)])            # 与 a 重叠 10..20
    barrier = threading.Barrier(2)
    errors = []

    def worker(df):
        try:
            barrier.wait(5)
            for _ in range(5):
                qi_db.upsert_stock_history("600519", df)
        except Exception as e:  # pragma: no cover
            errors.append(e)

    ts = [threading.Thread(target=worker, args=(df,)) for df in (a, b)]
    [t.start() for t in ts]
    [t.join(30) for t in ts]
    assert not errors, errors
    assert _count(qi_db, "stock_history") == 30                       # 30 个唯一日期
    assert _meta(qi_db, "stock_history")["row_count"] == 30           # 表级


def test_a7_upsert_updates_values_and_keeps_existing_on_null(qi_db):
    qi_db.upsert_stock_history("600519", _hist(["2026-11-10", "2026-11-11"]))
    upd = _hist(["2026-11-10", "2026-11-12"], close=[99.0, 12.0])
    upd.loc[0, "turnover"] = float("nan")                              # 新值为 NaN → 保留旧值
    qi_db.upsert_stock_history("600519", upd)
    with qi_db.connection(read_only=True) as c:
        rows = {r["date"]: r for r in c.execute("SELECT * FROM stock_history")}
    assert rows["2026-11-10"]["close"] == 99.0                         # 覆盖
    assert rows["2026-11-10"]["turnover"] == 0.5                       # 未被 NULL 擦除
    assert "2026-11-11" in rows and "2026-11-12" in rows               # 新增 + 保留
    assert _count(qi_db, "stock_history") == 3
    # 旧实现"无新数据"路径：全部已存在 → 不抛、行数不变、meta 仍被重写（parquet 缓存靠 meta 感知变更）
    qi_db.upsert_stock_history("600519", _hist(["2026-11-10"]))
    assert _count(qi_db, "stock_history") == 3
    assert _meta(qi_db, "stock_history")["row_count"] == 3


def test_a7_accepts_chinese_columns_and_missing_columns(qi_db):
    df = pd.DataFrame({"日期": ["2026-11-10"], "开盘": [1.0], "收盘": [1.1], "最高": [1.2], "最低": [1.0],
                       "成交量": [10], "成交额": [11], "涨跌幅": [1.0], "换手率": [0.1]})
    qi_db.upsert_stock_history("000002", df)
    df2 = pd.DataFrame({"date": [pd.Timestamp("2026-11-11")], "close": [2.5]})   # 缺列 → NULL
    qi_db.upsert_stock_history("000002", df2)
    with qi_db.connection(read_only=True) as c:
        assert c.execute("SELECT open, close FROM stock_history WHERE date='2026-11-10'").fetchone()[:] == (1.0, 1.1)
        assert c.execute("SELECT open, close FROM stock_history WHERE date='2026-11-11'").fetchone()[:] == (None, 2.5)


# ----------------------------------------------------------------------------
# A9 / A10 UserDB
# ----------------------------------------------------------------------------

def test_userdb_fk_enforced_and_connection_closed(users_db, tmp_path):
    with users_db._conn() as c:
        assert c.execute("PRAGMA foreign_keys").fetchone()[0] == 1     # A10：FK 真的开了
        assert c.execute("PRAGMA busy_timeout").fetchone()[0] == 5000  # A9：来自 DBSettings 默认
        assert c.execute("PRAGMA journal_mode").fetchone()[0].lower() == "wal"
        with pytest.raises(sqlite3.IntegrityError, match="FOREIGN KEY"):
            c.execute("INSERT INTO login_history(user_id, login_time) VALUES (99999, 'x')")
        with pytest.raises(sqlite3.IntegrityError, match="FOREIGN KEY"):
            c.execute("INSERT INTO usage_log(user_id, action, timestamp) VALUES (99999, 'a', 't')")
        with pytest.raises(sqlite3.IntegrityError, match="FOREIGN KEY"):
            c.execute("INSERT INTO activation_codes(code, created_by, created_at) VALUES ('C', 99999, 't')")
    with pytest.raises(sqlite3.ProgrammingError):                     # A9：with 退出即 close
        c.execute("SELECT 1")
    # 事务性：with 内失败 → rollback → 无孤儿、无半写
    with pytest.raises(RuntimeError):
        with users_db._conn() as c2:
            c2.execute("INSERT INTO users(username, password_hash, created_at) VALUES ('tmp', 'h', 't')")
            raise RuntimeError("boom")
    with users_db._conn() as c3:
        assert c3.execute("SELECT COUNT(*) FROM users").fetchone()[0] == 0
    # 失败的 FK 插入也不会让外层事务留下脏状态
    with pytest.raises(sqlite3.IntegrityError):
        users_db.log_login(424242, "ip", "ua")                        # 不存在的 user_id → FK 拒绝
    with users_db._conn() as c4:
        assert c4.execute("PRAGMA foreign_key_check").fetchall() == []


def test_userdb_busy_timeout_follows_env(tmp_path, monkeypatch):
    from auth import database as AUTH
    monkeypatch.setenv("QI_USERS_DB", str(tmp_path / "u.db"))
    monkeypatch.setenv("QI_DB_BUSY_TIMEOUT_MS", "3210")
    db = AUTH.UserDB()
    with db._conn() as c:
        assert c.execute("PRAGMA busy_timeout").fetchone()[0] == 3210


def test_userdb_each_call_opens_fresh_connection(users_db):
    with users_db._conn() as a, users_db._conn() as b:
        assert a is not b
    with users_db._conn() as c:
        assert c is not a


# ----------------------------------------------------------------------------
# QIDataDB.connection() / transaction() / _get_conn 弃用
# ----------------------------------------------------------------------------

def test_qi_db_connection_delegates_to_session(qi_db):
    with qi_db.connection() as c:
        assert c.execute("PRAGMA busy_timeout").fetchone()[0] == 30000   # 沿用本层历史 30s
        assert c.execute("PRAGMA foreign_keys").fetchone()[0] == 1
        assert c.execute("PRAGMA journal_mode").fetchone()[0].lower() == "wal"
        assert c.row_factory is sqlite3.Row
    with qi_db.connection(read_only=True) as c:
        assert c.execute("PRAGMA query_only").fetchone()[0] == 1
        with pytest.raises(sqlite3.OperationalError):
            c.execute("CREATE TABLE nope(a)")
    with qi_db.transaction(timeout_ms=1234) as c:
        assert c.in_transaction and c.execute("PRAGMA busy_timeout").fetchone()[0] == 1234
    assert qi_db._settings.busy_timeout_ms == 30000 and qi_db._settings.backend == "sqlite"


def test_get_conn_is_deprecated_but_still_works(qi_db):
    with warnings.catch_warnings(record=True) as w:
        warnings.simplefilter("always")
        c = qi_db._get_conn()
        assert c.execute("SELECT 1").fetchone()[0] == 1
        assert [x.category for x in w] == [DeprecationWarning]
    qi_db.close()


def test_qi_db_env_can_override_busy_timeout(tmp_path, monkeypatch):
    monkeypatch.setenv("QI_DB_BUSY_TIMEOUT_MS", "1500")
    p = tmp_path / "q" / "qi_data.db"
    monkeypatch.setattr(SDL.QIDataDB, "_instance", None)
    db = SDL.QIDataDB(db_path=str(p))
    with db.connection() as c:
        assert c.execute("PRAGMA busy_timeout").fetchone()[0] == 1500


def test_qi_db_survives_bad_backend_env(tmp_path, monkeypatch, caplog):
    """本层就是 sqlite：QI_DB_BACKEND 配错也不阻断数据层初始化（只记 ERROR，退回 sqlite）"""
    import logging
    caplog.set_level(logging.ERROR)
    monkeypatch.setenv("QI_DB_BACKEND", "mysql")
    p = tmp_path / "q" / "qi_data.db"
    monkeypatch.setattr(SDL.QIDataDB, "_instance", None)
    db = SDL.QIDataDB(db_path=str(p))
    assert db._settings.backend == "sqlite" and db._settings.busy_timeout_ms == 30_000
    assert any("DBSettings" in r.getMessage() for r in caplog.records)
    db.upsert_stock_history("600519", _hist(["2026-11-10"]))
    assert _count(db, "stock_history") == 1


# ----------------------------------------------------------------------------
# QI-DL-019：非 ml 调用点收口回归守卫（第三波收口后 ml 与 parquet_cache 亦已清零）
# ----------------------------------------------------------------------------

def test_no_direct_get_conn_outside_sqlite_layer():
    """外部模块不得再直接拿线程本地连接：只允许 sqlite_data_layer.py 自身（定义处）与 db/。
    测试脚本（tests/、test_*.py、_test_*.py）不在本守卫范围；ml/ 与 parquet_cache 已于第三波收口。"""
    offenders = []
    for p in APP_DIR.rglob("*.py"):
        rel = p.relative_to(APP_DIR).as_posix()
        name = p.name
        if rel.startswith(("db/", "tests/", "node_modules/", ".venv/")) \
                or name.startswith(("test_", "_test_")):
            continue
        if rel == "features/sqlite_data_layer.py":
            continue
        if "_get_conn()" in p.read_text(encoding="utf-8", errors="ignore"):
            offenders.append(rel)
    assert not offenders, f"这些文件仍直接调用 _get_conn()，请改用 db.connection(read_only=True): {offenders}"


def test_migrated_call_sites_use_read_only_connections():
    for rel, needle in [
        ("features/dashboard_v2.py", "with db.connection(read_only=True) as conn:"),
        ("features/semantic_browser.py", "with db.connection(read_only=True) as conn:"),
        ("_backfill_zz500_em.py", "with db.connection(read_only=True) as conn:"),
        # QI-DL-040：裸 SQL 已迁入 db.repo.grounding，经 QIDataDB.grounding() 门面取数（SQLite/PG 双后端）
        ("ai/data_grounder.py", "self.qi_db.grounding()"),
        ("features/parquet_cache.py", "open_conn(read_only=True, stmt_budget_ms=stmt_budget_ms)"),
        # QI-DL-061：ml/features.py 已重构为纯 builder（无裸连接/裸 SQL），
        # financials 读取统一走 feature_store → db.scan_financials()（仓库层，SQLite 内部仍只读连接）
        ("ml/feature_store.py", "scan_financials"),
    ]:
        src = (APP_DIR / rel).read_text(encoding="utf-8")
        assert needle in src, rel
    # refresh_data.py 回填兜底进一步升级为仓库层（QI-DL-035，跨后端；不再直接持有 SQLite 连接）
    rsrc = (APP_DIR / "refresh_data.py").read_text(encoding="utf-8")
    assert "db.get_stock_spot()" in rsrc and "with db.connection(" not in rsrc


def test_data_grounder_reads_work_through_connection(qi_db, monkeypatch):
    """601 题金标依赖的 SQL 与 `sqlite:` 引用标签文本一律不改，只换了拿连接的方式"""
    from ai.data_grounder import DataGrounder
    monkeypatch.delenv("QI_DISABLE_POINT_QUERY", raising=False)
    monkeypatch.delenv("QI_DISABLE_COMPUTED", raising=False)
    bars = []
    for i, code in enumerate(["600519", "000001", "300750"]):
        for d in range(1, 11):
            bars.append({"code": code, "date": f"2026-11-{d:02d}", "open": 1.0, "close": 10.0 + i + d,
                         "high": 1.0, "low": 1.0, "volume": 1.0, "pct_change": float(i + d - 1),
                         "turnover": 0.1, "amount": 1.0})
    qi_db.upsert_stock_history("600519", pd.DataFrame(bars[:10]))
    qi_db.upsert_stock_history("000001", pd.DataFrame(bars[10:20]))
    qi_db.upsert_stock_history("300750", pd.DataFrame(bars[20:]))
    g = DataGrounder(qi_db=qi_db)
    hits = g._ground_point_queries("600519 在 2026-11-03 的收盘价")
    assert len(hits) == 1 and hits[0]["code"] == "600519" and hits[0]["date"] == "2026-11-03" and hits[0]["close"] == 13.0
    latest = g._ground_point_queries("000001 最新价")
    assert latest[0]["date"] == "2026-11-10" and latest[0]["close"] == 21.0   # 10 + i(1) + d(10)
    out = g._ground_computed_queries("2026-11-05 涨幅最高的 2 只")
    assert out and out[0]["answer"] == "300750、000001"
    # 读取走只读连接：查询不改变库
    assert _count(qi_db, "stock_history") == 30
    src = (APP_DIR / "ai" / "data_grounder.py").read_text(encoding="utf-8")
    assert src.count("sqlite:") == 1 and "sqlite:" in src
