# -*- coding: utf-8 -*-
"""QI-DL-019 收口（Phase 0 第三波）+ QI-DL-061 语义演进
=====================================================

QI-DL-019 时代：最后两处 ``_get_conn()`` 改走 ``db.connection(read_only=True)``。

QI-DL-061 更新：``ml/features.py`` 重构为纯 builder（``build_from_inputs``）+
内容寻址缓存（``ml/feature_store.py``），financials 读取不再直接碰连接，
统一走仓库层 ``db.scan_financials()``（SQLite 后端内部仍经
``connection(read_only=True)``——只读连接、退出即 close、默认读预算的
收口语义由 ``_SpyDB.scan_financials`` 保留验证）。

覆盖:
1. ``stmt_budget_ms``：覆盖优先于 ``stmt_read_ms`` / ``stmt_write_ms``；0 = 关闭预算
2. ``QIDataDB.connection()`` 原样透传 ``stmt_budget_ms``
3. parquet_cache：读一律经 ``connection(read_only=True)`` 且退出即 close；重建放宽预算、命中不放宽；
   真实 ``QIDataDB`` 读路径不再触发 ``DeprecationWarning``
4. ``ml/features.py``：financials 经门面 ``scan_financials()``（内部只读连接）读取；
   特征构建走 feature_store 内容寻址层；``ml/features.py`` 无任何裸 SQL 原语
"""

from __future__ import annotations

import sqlite3
import warnings
from contextlib import contextmanager
from datetime import date, timedelta
from pathlib import Path

import pandas as pd
import pytest
from pandas.testing import assert_frame_equal

from db import config as CFG
from db import session as SES
from features import parquet_cache as pc
from features import sqlite_data_layer as SDL
from ml import features as ml_features

APP_DIR = Path(__file__).resolve().parent.parent

# 有界慢查询：200 万行递归 CTE，远超 60ms 预算、又在放宽后的预算内完成（不依赖机器快慢的确定性）
_SLOW_BOUNDED = ("WITH RECURSIVE s(x) AS (SELECT 1 UNION ALL SELECT x+1 FROM s WHERE x < 2000000) "
                 "SELECT sum(x) FROM s")
_SLOW_BOUNDED_SUM = 2000000 * 2000001 // 2
_SLOW_UNBOUNDED = ("WITH RECURSIVE s(x) AS (SELECT 1 UNION ALL SELECT x+1 FROM s) "
                   "INSERT INTO t SELECT x FROM s")


# ----------------------------------------------------------------------------
# helpers
# ----------------------------------------------------------------------------

class _SpyDB:
    """与 QIDataDB 相同的鸭子接口（``connection`` / ``_db_path`` / ``is_pg`` / ``scan_financials``），
    记录每次拿连接的参数与连接对象。"""

    is_pg = False   # QI-DL-061：feature_store 读路由依据

    def __init__(self, path: Path, settings: CFG.DBSettings | None = None):
        self._db_path = Path(path)
        self._settings = settings or CFG.DBSettings()
        self.calls: list[tuple[bool, int | None]] = []   # (read_only, stmt_budget_ms)
        self.conns: list[sqlite3.Connection] = []

    @contextmanager
    def connection(self, *, write=False, read_only=False, timeout_ms=None, stmt_budget_ms=None):
        self.calls.append((read_only, stmt_budget_ms))
        with SES.connection(path=self._db_path, settings=self._settings, write=write, read_only=read_only,
                            timeout_ms=timeout_ms, stmt_budget_ms=stmt_budget_ms) as conn:
            self.conns.append(conn)
            yield conn

    def scan_financials(self):
        """镜像 ``FundamentalsRepository.scan_financials``：只读连接 + 默认读预算，
        退出即 close（QI-DL-019 收口语义在此保留）。"""
        with self.connection(read_only=True) as conn:
            df = pd.read_sql(
                "SELECT code, period, metric_key, value FROM financials "
                "ORDER BY code, period, metric_key", conn)
        return None if df.empty else df


def _make_db(path: Path, *, with_meta: bool = True, n_days: int = 80) -> int:
    """用数据层真实建表 SQL 造小库：1 只 × n_days + financials 两期年报（+ data_meta 指纹）。

    日期从 2025-04-01 起：2024 年报按 90 天披露滞后在 2025-03-31 可见，故全部行都能取到财务因子；
    n_days=80 使 20 日动量与 20 日前向收益标签都有非空窗口。
    """
    conn = sqlite3.connect(str(path))
    conn.executescript(SDL._CREATE_TABLES_SQL)
    d0 = date(2025, 4, 1)
    rows = [("600519", (d0 + timedelta(days=i)).isoformat(), 10.0, 10.0 + i * 0.1, 10.5, 9.5,
             1000.0 + i, 1e6 + i, 0.5, 1.2) for i in range(n_days)]
    conn.executemany("INSERT INTO stock_history VALUES (?,?,?,?,?,?,?,?,?,?)", rows)
    conn.executemany(
        "INSERT INTO financials (code, period, metric_key, value, unit, source, updated_at) "
        "VALUES (?,?,?,?,?,?,?)",
        [("600519", "2023-12-31", "revenue", 1.0e11, "元", "test", "2026-01-01"),
         ("600519", "2024-12-31", "revenue", 1.2e11, "元", "test", "2026-01-01"),
         ("600519", "2024-12-31", "gross_margin", 0.9, "ratio", "test", "2026-01-01")])
    if with_meta:
        conn.execute("INSERT INTO data_meta (table_name, last_updated, row_count, source) "
                     "VALUES ('stock_history', '2026-01-01 00:00:00', ?, 'test')", (len(rows),))
    conn.commit()
    conn.close()
    return len(rows)


def _assert_closed(conn: sqlite3.Connection) -> None:
    with pytest.raises(sqlite3.ProgrammingError, match="closed"):
        conn.execute("SELECT 1")


@pytest.fixture
def cache_dir(tmp_path, monkeypatch):
    monkeypatch.setenv("QI_PARQUET_CACHE_DIR", str(tmp_path / "cache"))
    return tmp_path / "cache"


@pytest.fixture
def spy_db(tmp_path):
    path = tmp_path / "qi_spy.db"
    n = _make_db(path)
    db = _SpyDB(path)
    db.n_rows = n
    yield db


# ----------------------------------------------------------------------------
# 1. db.session.connection(stmt_budget_ms=...)
# ----------------------------------------------------------------------------

def test_stmt_budget_override_relaxes_tight_default_and_zero_disables(tmp_path):
    p = tmp_path / "x.db"
    tight = CFG.DBSettings(sqlite_path=p, stmt_read_ms=60)
    with SES.connection(path=p) as c:  # 默认写预算 120s：建表
        c.execute("CREATE TABLE t(a)")

    # 默认读预算 60ms → 有界慢查询被打断（覆盖缺省时沿用 stmt_read_ms）
    with pytest.raises(sqlite3.OperationalError, match="interrupted"):
        with SES.connection(path=p, settings=tight, read_only=True) as ro:
            ro.execute(_SLOW_BOUNDED).fetchone()

    # stmt_budget_ms 覆盖：放宽后同一条语句跑完
    with SES.connection(path=p, settings=tight, read_only=True, stmt_budget_ms=10_000) as ro:
        assert ro.execute(_SLOW_BOUNDED).fetchone()[0] == _SLOW_BOUNDED_SUM

    # 覆盖也能收紧写路径（默认 stmt_write_ms 120s → 60ms）
    with pytest.raises(sqlite3.OperationalError, match="interrupted"):
        with SES.connection(path=p, settings=CFG.DBSettings(sqlite_path=p), stmt_budget_ms=60) as w:
            w.execute(_SLOW_UNBOUNDED)

    # 0 = 关闭预算（即便 settings 的读预算只有 60ms）
    with SES.connection(path=p, settings=tight, read_only=True, stmt_budget_ms=0) as ro:
        assert ro.execute(_SLOW_BOUNDED).fetchone()[0] == _SLOW_BOUNDED_SUM
    with SES.connection(path=p, read_only=True) as ro:
        assert ro.execute("SELECT COUNT(*) FROM t").fetchone()[0] == 0   # 两次 INSERT 均被回滚


# ----------------------------------------------------------------------------
# 2. QIDataDB.connection() 透传
# ----------------------------------------------------------------------------

def test_qi_db_connection_passes_stmt_budget_through(qi_db, monkeypatch):
    seen = {}
    orig = SDL._session_connection

    def spy(**kw):
        seen.clear()
        seen.update(kw)
        return orig(**kw)

    monkeypatch.setattr(SDL, "_session_connection", spy)
    with qi_db.connection(read_only=True, stmt_budget_ms=12345) as c:
        assert c.execute("SELECT 1").fetchone()[0] == 1
    assert seen["read_only"] is True and seen["write"] is False and seen["stmt_budget_ms"] == 12345
    assert seen["path"] == qi_db._db_path
    with qi_db.connection(read_only=True) as c:
        c.execute("SELECT 1").fetchone()
    assert seen["stmt_budget_ms"] is None
    with qi_db.transaction() as c:
        assert c.in_transaction
    assert seen["write"] is True and seen["stmt_budget_ms"] is None


# ----------------------------------------------------------------------------
# 3. parquet_cache：经 connection(read_only=True)，退出即 close，预算只在重建放宽
# ----------------------------------------------------------------------------

def test_parquet_cache_reads_via_connection_and_closes(spy_db, cache_dir):
    db = spy_db
    df_miss = pc.get_stock_history_df(db)          # 缓存缺失 → 重建
    assert db.calls == [(True, pc.REBUILD_STMT_BUDGET_MS)]
    assert len(db.conns) == 1 and len(df_miss) == db.n_rows
    _assert_closed(db.conns[0])

    db.calls.clear(); db.conns.clear()
    df_hit = pc.get_stock_history_df(db)           # 命中：只读 data_meta 一行，沿用默认读预算
    assert db.calls == [(True, None)]
    assert_frame_equal(df_hit, df_miss)
    assert len(db.conns) == 1
    _assert_closed(db.conns[0])

    db.calls.clear(); db.conns.clear()
    df_refresh = pc.get_stock_history_df(db, refresh=True)
    assert db.calls == [(True, pc.REBUILD_STMT_BUDGET_MS)]
    assert_frame_equal(df_refresh, df_miss)

    # 与"改造前"的 read_sql（Row 行工厂长连接）逐位一致
    legacy = sqlite3.connect(str(db._db_path))
    legacy.row_factory = sqlite3.Row
    try:
        assert_frame_equal(df_miss, pd.read_sql(pc.SOURCE_QUERY, legacy))
    finally:
        legacy.close()


def test_parquet_cache_rebuild_budget_is_wider_than_default_read_budget():
    """全表物化本机 ~2s，默认读预算 5s 在慢机器上会把它打断；重建预算必须显著更宽。"""
    assert pc.REBUILD_STMT_BUDGET_MS >= 4 * CFG.DEFAULT_STMT_READ_MS
    src = (APP_DIR / "features" / "parquet_cache.py").read_text(encoding="utf-8")
    assert src.count("stmt_budget_ms=REBUILD_STMT_BUDGET_MS") == 1          # 只有重建放宽
    assert "with _read_conn(db) as conn:" in src                            # 命中路径：默认预算


def test_parquet_cache_connection_failure_propagates(tmp_path, cache_dir):
    """db.connection() 本身抛错（如库文件缺失 → OperationalError）→ 如实上抛，不吞成空帧。"""
    db = _SpyDB(tmp_path / "missing.db")
    with pytest.raises(sqlite3.OperationalError):
        pc.get_stock_history_df(db)
    assert db.calls == [(True, pc.REBUILD_STMT_BUDGET_MS)]


def test_real_qi_db_read_path_has_no_deprecation_warning(qi_db, cache_dir, tmp_path):
    """真实 QIDataDB：命中 / 重建 / build_feature_matrix 全程不再碰 _get_conn()。"""
    n = _make_db(qi_db._db_path, with_meta=False)   # 库已由 QIDataDB 建表，这里只灌数据（data_meta 另插）
    with qi_db.transaction() as c:
        c.execute("INSERT INTO data_meta (table_name, last_updated, row_count, source) "
                  "VALUES ('stock_history', '2026-01-01 00:00:00', ?, 'test')", (n,))
    with warnings.catch_warnings():
        warnings.simplefilter("error", DeprecationWarning)
        df1 = pc.get_stock_history_df(qi_db)       # 重建
        df2 = pc.get_stock_history_df(qi_db)       # 命中
        fm = ml_features.build_feature_matrix(qi_db, min_history=1)
    assert_frame_equal(df1, df2) and len(df1) == n
    assert len(fm) > 0 and {"Revenue_Growth", "Gross_Margin"} <= set(fm.columns)
    assert fm["Revenue_Growth"].notna().any()       # financials 经只读连接读到了


# ----------------------------------------------------------------------------
# 4. ml/features.py：financials 经门面 scan_financials()（内部只读连接）；无裸 SQL 原语
# ----------------------------------------------------------------------------

def test_build_feature_matrix_reads_financials_via_read_only_connection(spy_db, cache_dir):
    fm = ml_features.build_feature_matrix(spy_db, min_history=1)
    assert len(fm) > 0
    assert all(ro is True for ro, _ in spy_db.calls)           # 全部只读
    assert (True, None) in spy_db.calls                          # financials 经 scan_financials：默认读预算
    for c in spy_db.conns:
        _assert_closed(c)
    # 财务因子确实来自 financials 表（2024 年报营收同比 = 1.2e11 / 1.0e11 - 1）
    assert ((fm["Revenue_Growth"] - 20.0).abs() < 1e-9).all()
    assert (fm["Gross_Margin"] == 0.9).all()


def test_financials_read_failure_degrades_to_nan(spy_db, cache_dir, monkeypatch):
    """scan_financials 打不开（如只读连接 disk I/O error）→ 记日志、因子列留 NaN，
    特征矩阵照常返回，不抛（QI-DL-061：失败面收敛到仓库层一个入口）。"""
    state = {"n": 0}

    def _boom():
        state["n"] += 1
        raise sqlite3.OperationalError("disk I/O error")

    monkeypatch.setattr(spy_db, "scan_financials", _boom)
    fm = ml_features.build_feature_matrix(spy_db, min_history=1)
    assert len(fm) > 0 and fm["Revenue_Growth"].isna().all() and fm["Gross_Margin"].isna().all()
    assert state["n"] >= 1                               # 确实走到了 financials 读取
    for c in spy_db.conns:                                # history 读取的连接仍正常关闭
        _assert_closed(c)


def test_build_feature_matrix_financials_values_match_legacy_read(spy_db, cache_dir):
    """收口只换拿连接的方式：scan_financials（只读连接）读出的 financials 与
    "改造前"用长连接 read_sql 的结果一致，财务因子数值一致。"""
    keys = ["code", "period", "metric_key"]
    legacy = sqlite3.connect(str(spy_db._db_path))
    legacy.row_factory = sqlite3.Row
    try:
        fin_legacy = pd.read_sql("SELECT code, period, metric_key, value FROM financials", legacy)
    finally:
        legacy.close()
    fin_new = spy_db.scan_financials()
    assert fin_new is not None
    assert_frame_equal(
        fin_new.sort_values(keys).reset_index(drop=True),
        fin_legacy.sort_values(keys).reset_index(drop=True))
    with spy_db.connection(read_only=True) as conn:
        fin_conn = pd.read_sql("SELECT code, period, metric_key, value FROM financials", conn)
    assert_frame_equal(fin_conn, fin_legacy)
    fm = ml_features.build_feature_matrix(spy_db, min_history=1)
    assert ((fm["Revenue_Growth"] - 20.0).abs() < 1e-9).all()   # 1.2e11 / 1.0e11 - 1，×100
    assert (fm["Gross_Margin"] == 0.9).all()


def test_no_get_conn_left_in_parquet_cache_or_ml_features():
    for rel in ("features/parquet_cache.py", "ml/features.py", "ml/monitor.py",
                "ml/feature_store.py"):
        src = (APP_DIR / rel).read_text(encoding="utf-8")
        assert "_get_conn(" not in src, f"{rel} 仍直接调用 _get_conn()"
    assert "open_conn(read_only=True, stmt_budget_ms=stmt_budget_ms)" in \
        (APP_DIR / "features" / "parquet_cache.py").read_text(encoding="utf-8")
    # QI-DL-061：ml/features.py 是纯 builder，无裸 SQL 原语、无直接拿连接；
    # financials 读取统一收敛到 feature_store 的 db.scan_financials() 路由
    src = (APP_DIR / "ml" / "features.py").read_text(encoding="utf-8")
    assert "read_sql" not in src, "ml/features.py 仍有裸 read_sql"
    assert "db.connection" not in src, "ml/features.py 仍直接拿连接"
    assert "load_or_build_feature_matrix" in src or "feature_store" in src
    fs_src = (APP_DIR / "ml" / "feature_store.py").read_text(encoding="utf-8")
    assert "scan_financials" in fs_src, "feature_store 未走 db.scan_financials() 路由"
