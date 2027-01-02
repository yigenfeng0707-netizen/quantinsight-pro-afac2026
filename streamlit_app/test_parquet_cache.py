# -*- coding: utf-8 -*-
"""
QuantInsight Pro - 渲染路径 Parquet 缓存单元测试（QI-DL-023）
=============================================================

测试覆盖:
1. test_real_db_roundtrip_and_hit_speed: 真实 qi_data.db 往返一致性
   （assert_frame_equal check_dtype=True）+ 命中耗时 vs 直读 SQLite
2. test_freshness_regenerates_on_data_meta_change: data_meta.row_count /
   last_updated 变化 → 重新生成（在临时合成库上）
3. test_stale_on_sidecar_mismatch: pandas 版本 / sidecar 版本 / 源库路径不一致 → 重建
4. test_corrupt_cache_falls_back_to_sqlite: parquet 垃圾字节 / 截断 / sidecar 损坏
   → 回退 SQLite 不抛异常，且缓存被修复
5. test_data_meta_unavailable: data_meta 缺失 → 直读且不写缓存
6. test_empty_table: 空表往返不报错
7. test_thread_safety_single_flight: 多线程并发只重建一次
8. test_refresh_forces_rebuild: refresh=True 强制重建
9. test_callers_match_legacy_sql: ml/features.py 与 ml/monitor.py 的过滤 + 列投影
   与改造前 SQL 结果完全一致；渲染路径不再出现 stock_history 全表扫
10. test_non_sqlite_backend_bypass / test_sqlite_connection_bypasses_cache /
    test_cache_dir_failure_falls_back / test_missing_pyarrow_falls_back:
    非 QIDataDB 入参或环境缺依赖时安全退化
11. test_default_cache_dir / test_atomic_write_bytes: 路径推导与原子落盘

运行: pytest test_parquet_cache.py -v
或:   python -m pytest test_parquet_cache.py -v
"""

import json
import os
import sqlite3
import sys
import threading
import time
import warnings
from contextlib import contextmanager
from datetime import datetime, timedelta
from pathlib import Path

import pandas as pd
import pytest
from pandas.testing import assert_frame_equal

# 加入父目录以便导入模块
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from features import parquet_cache as pc  # noqa: E402
from features.sqlite_data_layer import (  # noqa: E402
    _CREATE_TABLES_SQL,
    _resolve_db_path,
)
from ml import features as ml_features  # noqa: E402
from ml import monitor as ml_monitor  # noqa: E402

# 改造前 ml/features.py 与 ml/monitor.py 中的原始 SQL（只读对照基准）
LEGACY_SQL_FEATURES = ("SELECT code, date, close, volume, turnover FROM stock_history "
                       "WHERE close IS NOT NULL ORDER BY code, date")
LEGACY_SQL_MONITOR = ("SELECT code, date, close FROM stock_history WHERE close IS NOT NULL "
                      "ORDER BY code, date")

CODES = ("000001", "600000", "300750")
N_DAYS = 80
# 第 2 个 code 的第 10 个交易日 close 为 NULL，用来验证调用方的 `close IS NOT NULL` 过滤
NULL_CLOSE_KEY = (CODES[1], 10)
META_LAST_UPDATED = "2025-03-01 00:00:00"


# ============================================================================
# 夹具 / 工具
# ============================================================================

class _FakeDB:
    """与 QIDataDB 相同的鸭子接口（connection / _db_path），但可指向任意库文件。

    QIDataDB 是进程级单例，测试里直接实例化会污染全局状态，故用本类替代。
    QI-DL-019 后 parquet_cache 经 ``connection()`` 读（委托 db.session，每次开关连接）；
    ``_get_conn()`` 仅保留给测试自身做"改造前 read_sql"对照。
    """

    def __init__(self, path):
        self._db_path = Path(path)
        self._local = threading.local()
        self._all_conns = []
        self._lock = threading.Lock()

    def connection(self, *, write=False, read_only=False, timeout_ms=None, stmt_budget_ms=None):
        from db.config import DBSettings
        from db.session import connection as _session_connection
        return _session_connection(path=self._db_path, settings=DBSettings(), write=write,
                                   read_only=read_only, timeout_ms=timeout_ms,
                                   stmt_budget_ms=stmt_budget_ms)

    def _get_conn(self):
        conn = getattr(self._local, "conn", None)
        if conn is None:
            conn = sqlite3.connect(str(self._db_path), check_same_thread=False)
            conn.row_factory = sqlite3.Row
            self._local.conn = conn
            with self._lock:
                self._all_conns.append(conn)
        return conn

    def close(self):
        for conn in self._all_conns:
            conn.close()
        self._all_conns = []


def _make_synthetic_db(path, n_days=N_DAYS, codes=CODES, with_null_close=True):
    """用数据层真实建表 SQL 造一个小库：3 个 code × n_days，1 行 close 为 NULL。"""
    conn = sqlite3.connect(str(path))
    conn.executescript(_CREATE_TABLES_SQL)
    rows, d0 = [], datetime(2025, 1, 1)
    for c in codes:
        for i in range(n_days):
            close = None if (with_null_close and (c, i) == NULL_CLOSE_KEY) else 10.0 + i * 0.1
            rows.append((c, (d0 + timedelta(days=i)).strftime("%Y-%m-%d"),
                         close, close, (close or 0) + 0.5, (close or 0) - 0.5,
                         1000.0 + i, 1e6 + i, 0.5, 1.2))
    conn.executemany("INSERT INTO stock_history VALUES (?,?,?,?,?,?,?,?,?,?)", rows)
    conn.execute(
        "INSERT INTO data_meta (table_name, last_updated, row_count, source) "
        "VALUES ('stock_history', ?, ?, 'synthetic')", (META_LAST_UPDATED, len(rows)))
    conn.commit()
    conn.close()
    return len(rows)


def _read_only_conn(path):
    """与 QIDataDB._get_conn() 同样的 Row 行工厂，但只读打开真实库。"""
    conn = sqlite3.connect(Path(path).resolve().as_uri() + "?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    return conn


def _sidecar(cache_dir):
    return json.loads((Path(cache_dir) / pc.SIDECAR_NAME).read_text(encoding="utf-8"))


def _count_rebuilds(monkeypatch):
    """包一层 pc._rebuild 计数，返回 (counter, slow_seconds 可调)。"""
    calls = []
    orig = pc._rebuild

    def wrapper(*args, **kwargs):
        calls.append(threading.get_ident())
        return orig(*args, **kwargs)

    monkeypatch.setattr(pc, "_rebuild", wrapper)
    return calls


@pytest.fixture
def cache_dir(tmp_path, monkeypatch):
    """每个测试独立的缓存目录（隔离真实 data/cache）。"""
    d = tmp_path / "cache"
    monkeypatch.setenv("QI_PARQUET_CACHE_DIR", str(d))
    return d


@pytest.fixture
def synthetic_db(tmp_path, cache_dir):
    """合成小库 + FakeDB；teardown 关闭全部连接。"""
    path = tmp_path / "qi_synth.db"
    n = _make_synthetic_db(path)
    db = _FakeDB(path)
    db.n_rows = n
    yield db
    db.close()


@pytest.fixture(scope="module")
def real_db_path():
    p = _resolve_db_path()
    if not Path(p).exists():
        pytest.skip("本地无 qi_data.db，跳过真实库往返测试")
    return Path(p)


# ============================================================================
# 1. 真实库：往返一致性 + 命中性能
# ============================================================================

def test_real_db_roundtrip_and_hit_speed(cache_dir, real_db_path):
    """缓存结果 == pd.read_sql（列序/行序/dtype），且命中明显快于直读。"""
    # 第一次：缓存缺失 → 直读 SQLite 并生成（db=None 走只读连接，绝不写库）
    t0 = time.perf_counter()
    df_miss = pc.get_stock_history_df()
    miss_ms = (time.perf_counter() - t0) * 1000
    assert (Path(cache_dir) / pc.PARQUET_NAME).exists()

    # 命中路径：先预热一次（pyarrow 首次读取有一次性开销），再取 3 次中位数
    pc.get_stock_history_df()
    hits = []
    df_hit = None
    for _ in range(3):
        t0 = time.perf_counter()
        df_hit = pc.get_stock_history_df()
        hits.append((time.perf_counter() - t0) * 1000)
    hit_ms = sorted(hits)[1]

    # 基准：与改造前完全相同的 read_sql（Row 行工厂连接）
    conn = _read_only_conn(real_db_path)
    try:
        t0 = time.perf_counter()
        expected = pd.read_sql(pc.SOURCE_QUERY, conn)
        sql_ms = (time.perf_counter() - t0) * 1000
        meta = dict(conn.execute(pc.META_QUERY, (pc.TABLE_NAME,)).fetchone())
    finally:
        conn.close()

    assert_frame_equal(df_miss, expected, check_dtype=True, check_exact=True)
    assert_frame_equal(df_hit, expected, check_dtype=True, check_exact=True)
    assert list(df_hit.columns) == ["code", "date", "open", "close", "high", "low",
                                    "volume", "amount", "pct_change", "turnover"]
    assert isinstance(df_hit.index, pd.RangeIndex) and len(df_hit) == len(expected)
    assert pd.api.types.is_string_dtype(df_hit["code"]) and pd.api.types.is_string_dtype(df_hit["date"])
    assert all(pd.api.types.is_float_dtype(df_hit[c]) for c in df_hit.columns[2:])

    # sidecar 记录了生成时的 data_meta 指纹
    sc = _sidecar(cache_dir)
    assert sc["data_meta"] == {"row_count": int(meta["row_count"]),
                               "last_updated": str(meta["last_updated"])}
    assert sc["row_count"] == len(expected)
    assert sc["pandas_version"] == pd.__version__
    assert sc["source_db"] == pc._source_key(real_db_path)
    assert isinstance(sc["source_db_sha256_16"], str) and len(sc["source_db_sha256_16"]) == 16
    assert sc["generated_at"]

    # 性能：目标 < 1/3（打印供报告引用）；断言取极宽松的「不慢于直读」避免 CI 抖动误报
    ratio = hit_ms / sql_ms
    print(f"\n[perf] pandas {pd.__version__} rows={len(expected)} | "
          f"miss {miss_ms:.0f} ms | hit {hit_ms:.0f} ms | "
          f"sqlite read_sql {sql_ms:.0f} ms | hit/sqlite={ratio:.3f} "
          f"{'<' if ratio < 1 / 3 else '>='} 1/3")
    assert hit_ms < sql_ms, f"缓存命中（{hit_ms:.0f} ms）不应慢于直读 SQLite（{sql_ms:.0f} ms）"


# ============================================================================
# 2/3. 新鲜度
# ============================================================================

def test_freshness_regenerates_on_data_meta_change(synthetic_db, cache_dir, monkeypatch):
    db = synthetic_db
    conn = db._get_conn()
    df0 = pc.get_stock_history_df(db)
    assert len(df0) == db.n_rows
    sc0 = _sidecar(cache_dir)
    assert sc0["data_meta"]["row_count"] == db.n_rows
    assert sc0["data_meta"]["last_updated"] == META_LAST_UPDATED

    # 指纹未变 → 命中，不重建
    calls = _count_rebuilds(monkeypatch)
    assert_frame_equal(pc.get_stock_history_df(db), df0)
    assert len(calls) == 0

    # 模拟 refresh_data.py --full：追加一行 + _update_meta 更新 row_count/last_updated
    w = sqlite3.connect(str(db._db_path))
    w.execute("INSERT INTO stock_history VALUES ('999999','2025-06-30',1,1,1,1,1,1,1,1)")
    w.execute("UPDATE data_meta SET row_count = row_count + 1, last_updated = '2025-06-30 23:59:59' "
              "WHERE table_name = 'stock_history'")
    w.commit()
    w.close()

    df1 = pc.get_stock_history_df(db)
    assert len(calls) == 1, "data_meta 变化必须触发重建"
    assert len(df1) == db.n_rows + 1 and (df1["code"] == "999999").sum() == 1
    sc1 = _sidecar(cache_dir)
    assert sc1["data_meta"] == {"row_count": db.n_rows + 1, "last_updated": "2025-06-30 23:59:59"}
    assert sc1["row_count"] == db.n_rows + 1
    # 与权威读取一致
    assert_frame_equal(df1, pd.read_sql(pc.SOURCE_QUERY, conn))

    # 仅 last_updated 变化（行数不变）同样视为过期
    w = sqlite3.connect(str(db._db_path))
    w.execute("UPDATE data_meta SET last_updated = '2025-07-01 00:00:00' "
              "WHERE table_name = 'stock_history'")
    w.commit()
    w.close()
    pc.get_stock_history_df(db)
    assert len(calls) == 2
    assert _sidecar(cache_dir)["data_meta"]["last_updated"] == "2025-07-01 00:00:00"


def test_stale_on_sidecar_mismatch(synthetic_db, cache_dir, monkeypatch):
    db = synthetic_db
    pc.get_stock_history_df(db)
    meta_path = Path(cache_dir) / pc.SIDECAR_NAME
    calls = _count_rebuilds(monkeypatch)

    # pandas 版本不一致 → 重建（dtype 契约以同一 pandas 版本为前提）
    sc = _sidecar(cache_dir)
    sc["pandas_version"] = "0.0.0"
    meta_path.write_text(json.dumps(sc), encoding="utf-8")
    pc.get_stock_history_df(db)
    assert len(calls) == 1 and _sidecar(cache_dir)["pandas_version"] == pd.__version__

    # sidecar 格式版本不一致 → 重建
    sc = _sidecar(cache_dir)
    sc["version"] = 999
    meta_path.write_text(json.dumps(sc), encoding="utf-8")
    pc.get_stock_history_df(db)
    assert len(calls) == 2 and _sidecar(cache_dir)["version"] == pc.CACHE_FORMAT_VERSION

    # sidecar 行数与 parquet 实际行数不一致 → 重建
    sc = _sidecar(cache_dir)
    sc["row_count"] += 1
    meta_path.write_text(json.dumps(sc), encoding="utf-8")
    pc.get_stock_history_df(db)
    assert len(calls) == 3 and _sidecar(cache_dir)["row_count"] == db.n_rows


def test_source_db_change_invalidates(synthetic_db, cache_dir, monkeypatch):
    """同一缓存目录被另一个库文件复用（source_db 不一致）→ 重建为该库的数据。"""
    db1 = synthetic_db
    df1 = pc.get_stock_history_df(db1)
    assert len(df1) == db1.n_rows

    # 复制一份并追加一行，data_meta 指纹刻意保持与 db1 相同 → 只能靠 source_db 识别
    db2_path = db1._db_path.with_name("qi_synth_2.db")
    src = sqlite3.connect(str(db1._db_path))
    dst = sqlite3.connect(str(db2_path))
    with dst:
        src.backup(dst)
    src.close()
    dst.execute("INSERT INTO stock_history VALUES ('888888','2025-06-30',1,1,1,1,1,1,1,1)")
    dst.commit()
    dst.close()
    db2 = _FakeDB(db2_path)
    try:
        calls = _count_rebuilds(monkeypatch)
        df2 = pc.get_stock_history_df(db2)
        assert len(calls) == 1
        assert len(df2) == db1.n_rows + 1 and (df2["code"] == "888888").sum() == 1
        assert _sidecar(cache_dir)["source_db"] == pc._source_key(db2_path)
        # 切回 db1 → 再次重建（不会把 db2 的缓存当成 db1 的）
        assert_frame_equal(pc.get_stock_history_df(db1), df1)
        assert len(calls) == 2
    finally:
        db2.close()


# ============================================================================
# 4/5/6. 损坏 / data_meta 不可用 / 空表
# ============================================================================

@pytest.mark.parametrize("mode", ["garbage_parquet", "truncated_parquet",
                                  "garbage_sidecar", "empty_parquet"])
def test_corrupt_cache_falls_back_to_sqlite(synthetic_db, cache_dir, monkeypatch, mode):
    db = synthetic_db
    pq_path, meta_path = Path(cache_dir) / pc.PARQUET_NAME, Path(cache_dir) / pc.SIDECAR_NAME
    expected = pc.get_stock_history_df(db)
    assert_frame_equal(expected, pd.read_sql(pc.SOURCE_QUERY, db._get_conn()))

    if mode == "garbage_parquet":
        pq_path.write_bytes(b"\x00not a parquet file at all" * 100)
    elif mode == "empty_parquet":
        pq_path.write_bytes(b"")
    elif mode == "truncated_parquet":
        pq_path.write_bytes(pq_path.read_bytes()[:100])
    else:
        meta_path.write_bytes(b"\xff\xfe{not json")

    calls = _count_rebuilds(monkeypatch)
    df = pc.get_stock_history_df(db)  # 不得抛异常
    assert_frame_equal(df, expected, check_dtype=True, check_exact=True)
    assert len(calls) == 1
    # 缓存已被修复：再次调用命中、不重建
    assert_frame_equal(pc.get_stock_history_df(db), expected)
    assert len(calls) == 1
    assert _sidecar(cache_dir)["row_count"] == db.n_rows


@pytest.mark.parametrize("how", ["drop_table", "no_row", "null_row_count"])
def test_data_meta_unavailable(tmp_path, cache_dir, how):
    """data_meta 不可用 → 视为过期：直读返回正确数据，且不写缓存（否则每次都重建更慢）。"""
    path = tmp_path / "qi_nometa.db"
    _make_synthetic_db(path)
    conn = sqlite3.connect(str(path))
    if how == "drop_table":
        conn.execute("DROP TABLE data_meta")
    elif how == "no_row":
        conn.execute("DELETE FROM data_meta WHERE table_name = 'stock_history'")
    else:
        conn.execute("UPDATE data_meta SET row_count = NULL WHERE table_name = 'stock_history'")
    conn.commit()
    conn.close()
    db = _FakeDB(path)
    try:
        expected = pd.read_sql(pc.SOURCE_QUERY, db._get_conn())
        for _ in range(2):
            assert_frame_equal(pc.get_stock_history_df(db), expected)
        assert not (Path(cache_dir) / pc.PARQUET_NAME).exists()
        assert not (Path(cache_dir) / pc.SIDECAR_NAME).exists()
    finally:
        db.close()


def test_empty_table(tmp_path, cache_dir):
    path = tmp_path / "qi_empty.db"
    conn = sqlite3.connect(str(path))
    conn.executescript(_CREATE_TABLES_SQL)
    conn.execute("INSERT INTO data_meta VALUES ('stock_history', '2025-01-01 00:00:00', 0, 't')")
    conn.commit()
    conn.close()
    db = _FakeDB(path)
    try:
        conn_ro = db._get_conn()
        conn_ro.row_factory = sqlite3.Row
        expected = pd.read_sql(pc.SOURCE_QUERY, conn_ro)
        df = pc.get_stock_history_df(db)
        assert len(df) == 0
        assert_frame_equal(df, expected)
        assert_frame_equal(pc.get_stock_history_df(db), expected)  # 命中路径同样可用
        # 调用方投影在空表上不报错
        assert len(df.loc[df["close"].notna(), ["code", "date", "close"]]) == 0
    finally:
        db.close()


# ============================================================================
# 7/8. 线程安全 / 强制刷新
# ============================================================================

def test_thread_safety_single_flight(synthetic_db, cache_dir, monkeypatch):
    """多线程同时遇到缓存缺失：只重建一次，所有线程拿到一致结果。"""
    db = synthetic_db
    expected = pc.get_stock_history_df(db)
    for f in Path(cache_dir).iterdir():  # 清空缓存，制造并发缺失
        f.unlink()
    calls = []
    orig = pc._rebuild

    def slow_rebuild(*args, **kwargs):
        calls.append(threading.get_ident())
        time.sleep(0.15)  # 拉长重建窗口，让其他线程堆在锁上
        return orig(*args, **kwargs)

    monkeypatch.setattr(pc, "_rebuild", slow_rebuild)
    results, errors = [], []
    n = 8
    barrier = threading.Barrier(n)

    def worker():
        try:
            barrier.wait()
            results.append(pc.get_stock_history_df(db))
        except Exception as e:  # noqa: BLE001
            errors.append(e)

    threads = [threading.Thread(target=worker) for _ in range(n)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=30)
    assert not errors, errors
    assert len(results) == n
    assert len(calls) == 1, f"并发下应只重建一次，实际 {len(calls)} 次"
    for r in results:
        assert_frame_equal(r, expected)


def test_refresh_forces_rebuild(synthetic_db, cache_dir, monkeypatch):
    db = synthetic_db
    expected = pc.get_stock_history_df(db)
    calls = _count_rebuilds(monkeypatch)
    assert_frame_equal(pc.get_stock_history_df(db, refresh=True), expected)
    assert len(calls) == 1
    assert_frame_equal(pc.get_stock_history_df(db), expected)
    assert len(calls) == 1


# ============================================================================
# 9. 调用方（ml/features.py、ml/monitor.py）
# ============================================================================

def test_callers_match_legacy_sql(synthetic_db, cache_dir):
    """过滤 + 列投影与改造前 SQL 结果完全一致（含 NULL close 行被剔除）。"""
    db = synthetic_db
    conn = db._get_conn()
    full = pc.get_stock_history_df(db)
    assert len(full) == db.n_rows and full["close"].isna().sum() == 1  # 缓存本身保留 NULL 行

    # 与 ml/features.py 中 build_feature_matrix 的投影一致
    hist_f = full.loc[full["close"].notna(),
                      ["code", "date", "close", "volume", "turnover"]].reset_index(drop=True)
    assert_frame_equal(hist_f, pd.read_sql(LEGACY_SQL_FEATURES, conn), check_dtype=True)
    assert len(hist_f) == db.n_rows - 1 and isinstance(hist_f.index, pd.RangeIndex)

    # 与 ml/monitor.py 中 evaluate_predictions 的投影一致
    hist_m = full.loc[full["close"].notna(), ["code", "date", "close"]].reset_index(drop=True)
    assert_frame_equal(hist_m, pd.read_sql(LEGACY_SQL_MONITOR, conn), check_dtype=True)
    assert list(hist_m.columns) == ["code", "date", "close"]

    # 端到端：两个公共函数在合成库上可运行且结果结构正确
    fm = ml_features.build_feature_matrix(db, min_history=10)
    assert len(fm) > 0
    assert all(c in fm.columns for c in ml_features.FEATURE_COLS + [ml_features.LABEL_COL, "name"])
    assert fm["target_20d"].notna().all()
    assert fm["date"].map(type).eq(str).all()  # date 保持字符串

    # 合成 60 条已兑现预测（第 1 个 code 的前 60 个交易日，均有 20 日前向收益）
    seg = hist_m[hist_m["code"] == CODES[0]].iloc[:60]
    db.get_predictions = lambda: pd.DataFrame({
        "code": seg["code"].values, "asof_date": seg["date"].values,
        "pred_20d": [0.01 if i % 2 else -0.01 for i in range(len(seg))],
        "ts": "2025-06-01 10:00:00", "model_id": "unit-test"})
    mon = ml_monitor.evaluate_predictions(db, min_pred=10)
    assert mon is not None and mon["n_realized"] == 60 and mon["model_id"] == "unit-test"
    assert {"hit_rate", "ic", "monthly_ic", "asof_range", "n_predictions"} <= set(mon)


def test_render_path_has_no_full_table_scan():
    """QI-DL-023 守卫（QI-DL-061 语义演进）：ml/features.py 与 ml/monitor.py 的渲染路径
    不再直接全表扫 stock_history。

    QI-DL-061：``build_feature_matrix`` 委托 ``build_feature_matrix_ex`` → feature_store
    内容寻址层（SQLite 经 parquet 缓存、PG 经 scan_history 仓库层），本函数源码
    不再直接出现 ``get_stock_history_df(db)``，改为断言委托链与缓存命中路径。
    """
    import inspect
    for fn in (ml_features.build_feature_matrix, ml_monitor.evaluate_predictions):
        src = inspect.getsource(fn)
        assert "FROM stock_history" not in src, f"{fn.__name__} 不应直接 read_sql 全表扫"
    src = inspect.getsource(ml_features.build_feature_matrix)
    assert "build_feature_matrix_ex" in src, "build_feature_matrix 应委托 ex 入口"
    fs_src = (Path(ml_features.__file__).parent / "feature_store.py").read_text(encoding="utf-8")
    assert "get_stock_history_df" in fs_src, "feature_store SQLite 路径应经 parquet 缓存读取"


# ============================================================================
# 10/11. 入参退化 / 路径 / 原子写
# ============================================================================

class _NonSqliteConn:
    """DBAPI 风格但不是 sqlite3.Connection（模拟未来 PG 等后端）。"""

    def __init__(self, conn):
        self._c = conn

    def cursor(self):
        return self._c.cursor()

    def close(self):
        pass


def test_non_sqlite_backend_bypass(synthetic_db, cache_dir):
    """db.connection() 返回非 sqlite3 连接 → 缓存不介入，直接 read_sql，结果一致。"""
    db = synthetic_db
    expected = pd.read_sql(pc.SOURCE_QUERY, db._get_conn())

    @contextmanager
    def _pg_like(*, write=False, read_only=False, timeout_ms=None, stmt_budget_ms=None):
        yield _NonSqliteConn(sqlite3.connect(str(db._db_path)))

    db.connection = _pg_like
    with warnings.catch_warnings():
        # pandas 对非 sqlite3 的 DBAPI 连接会发 UserWarning（仅提示，功能正常）
        warnings.simplefilter("ignore", UserWarning)
        df = pc.get_stock_history_df(db)
        df2 = pc.get_stock_history_df(db, refresh=True)
    assert_frame_equal(df, expected)
    assert_frame_equal(df2, expected)
    assert not Path(cache_dir).exists()  # 缓存完全不介入（目录都不创建）


def test_sqlite_connection_bypasses_cache(synthetic_db, cache_dir):
    conn = sqlite3.connect(str(synthetic_db._db_path))
    try:
        df = pc.get_stock_history_df(conn)
        assert_frame_equal(df, pd.read_sql(pc.SOURCE_QUERY, conn))
        assert not Path(cache_dir).exists()
    finally:
        conn.close()


def test_default_cache_dir_derived_from_db_path(monkeypatch):
    monkeypatch.delenv("QI_PARQUET_CACHE_DIR", raising=False)
    pq_path, meta_path = pc.cache_paths()
    assert pq_path == _resolve_db_path().parent / "cache" / "stock_history.parquet"
    assert meta_path.name == "stock_history.parquet.meta.json"
    monkeypatch.setenv("QI_PARQUET_CACHE_DIR", "custom_dir")
    assert pc.cache_dir() == Path("custom_dir")


def test_cache_dir_failure_falls_back(synthetic_db, cache_dir, monkeypatch):
    """缓存目录推导抛错 → 关闭缓存，仍能直读返回正确数据，不抛异常。"""
    db = synthetic_db
    expected = pd.read_sql(pc.SOURCE_QUERY, db._get_conn())

    def boom():
        raise PermissionError("cache dir not derivable")

    monkeypatch.setattr(pc, "cache_paths", boom)
    assert_frame_equal(pc.get_stock_history_df(db), expected)
    assert_frame_equal(pc.get_stock_history_df(db, refresh=True), expected)
    assert not Path(cache_dir).exists()


def test_missing_pyarrow_falls_back(synthetic_db, cache_dir, monkeypatch):
    """pyarrow 不可用 → 缓存关闭，直读返回正确数据，不写缓存文件。"""
    db = synthetic_db
    expected = pd.read_sql(pc.SOURCE_QUERY, db._get_conn())
    monkeypatch.setattr(pc, "pa", None)
    monkeypatch.setattr(pc, "pq", None)
    assert_frame_equal(pc.get_stock_history_df(db), expected)
    assert_frame_equal(pc.get_stock_history_df(db, refresh=True), expected)
    assert not Path(cache_dir).exists()


def test_atomic_write_bytes(tmp_path, monkeypatch):
    target = tmp_path / "x.bin"
    pc._atomic_write_bytes(target, b"hello")
    assert target.read_bytes() == b"hello"
    assert [p.name for p in tmp_path.iterdir()] == ["x.bin"]  # 无 .tmp 残留

    # Windows：目标被读端占用时 os.replace 抛 PermissionError → 重试后成功
    real_replace = os.replace
    attempts = []

    def flaky_replace(src, dst):
        attempts.append(1)
        if len(attempts) < 3:
            raise PermissionError(32, "sharing violation")
        return real_replace(src, dst)

    monkeypatch.setattr(pc.os, "replace", flaky_replace)
    pc._atomic_write_bytes(target, b"world")
    assert len(attempts) == 3 and target.read_bytes() == b"world"
    assert [p.name for p in tmp_path.iterdir()] == ["x.bin"]

    # 一直失败 → 抛出并清理 .tmp
    def always_fail(src, dst):
        raise PermissionError(32, "sharing violation")

    monkeypatch.setattr(pc.os, "replace", always_fail)
    with pytest.raises(PermissionError):
        pc._atomic_write_bytes(target, b"again")
    assert [p.name for p in tmp_path.iterdir()] == ["x.bin"]
    assert target.read_bytes() == b"world"  # 旧文件完好
