# -*- coding: utf-8 -*-
"""QI-DL-061 内容寻址特征层：frame_sha256 / 缓存键 / 命中逐位一致 / 内容与参数失效 / 损坏自愈。

训练可复现的契约：同一数据内容 + 同一参数 → 同一缓存键 → 命中同一 Parquet
（``assert_frame_equal(check_dtype=True, check_exact=True)`` 逐位一致）。
"""
from __future__ import annotations

import json
import os
from pathlib import Path

import numpy as np
import pandas as pd
import pytest
from pandas.testing import assert_frame_equal
from sqlalchemy import text

import ml.feature_store as FS
import ml.features as MF
from features import sqlite_data_layer as SDL

PG_DSN = os.environ.get("QI_TEST_PG_DSN", "").strip()


@pytest.fixture
def db(tmp_path, monkeypatch):
    monkeypatch.setenv("QI_DATA_DB", str(tmp_path / "qi_data.db"))
    monkeypatch.setenv("QI_PARQUET_CACHE_DIR", str(tmp_path / "cache"))
    monkeypatch.setattr(SDL.QIDataDB, "_instance", None)
    inst = SDL.QIDataDB(str(tmp_path / "qi_data.db"))
    yield inst
    inst.close()


def _hist_df(days: int = 90, seed: int = 1) -> pd.DataFrame:
    rng = np.random.default_rng(seed)
    close = 100.0 + np.cumsum(rng.normal(0, 1, days))
    dates = pd.date_range("2024-01-01", periods=days).strftime("%Y-%m-%d")
    return pd.DataFrame({
        "日期": dates,
        "收盘": close,
        "成交量": rng.integers(10_000, 100_000, days).astype(float),
        "换手率": rng.uniform(0.5, 5.0, days),
        "涨跌幅": np.r_[0.0, np.diff(close) / close[:-1] * 100.0],
    })


def _seed_db(db) -> None:
    for code, seed in (("600519", 1), ("000001", 2)):
        db.upsert_stock_history(code, _hist_df(seed=seed))
    db.upsert_financials([
        {"code": "600519", "period": "2022-12-31", "metric_key": "revenue", "value": 1.1e11},
        {"code": "600519", "period": "2023-12-31", "metric_key": "revenue", "value": 1.2e11},
        {"code": "600519", "period": "2023-12-31", "metric_key": "net_profit_parent", "value": 6e10},
        {"code": "600519", "period": "2023-12-31", "metric_key": "gross_margin", "value": 91.5},
        {"code": "000001", "period": "2023-12-31", "metric_key": "revenue", "value": 1.5e11},
        {"code": "000001", "period": "2023-12-31", "metric_key": "net_profit_parent", "value": 3e10},
    ])


# ==================================================================
# 1. 内容哈希
# ==================================================================

def test_frame_sha256_stable_and_sensitive():
    df = pd.DataFrame({"a": [1.0, 2.0, 3.0], "b": ["x", "y", "z"]})
    assert FS.frame_sha256(df) == FS.frame_sha256(df.copy())
    changed = df.copy()
    changed.loc[1, "a"] = 2.5
    assert FS.frame_sha256(changed) != FS.frame_sha256(df)
    # 行序参与哈希（读路径 ORDER BY code, date 行序确定）
    assert FS.frame_sha256(df.iloc[::-1].reset_index(drop=True)) != FS.frame_sha256(df)
    # dtype 参与哈希
    assert FS.frame_sha256(df.astype({"a": "int64"})) != FS.frame_sha256(df)
    assert FS.frame_sha256(None) == FS.EMPTY_HASH
    assert FS.frame_sha256(pd.DataFrame()) == FS.EMPTY_HASH
    assert len(FS.frame_sha256(df)) == 64


def test_make_key_depends_on_all_inputs():
    base = dict(snapshot_sha256="A" * 64, financials_sha256="B" * 64,
                min_history=120, asof=None, builder_version=1,
                feature_cols=["f1"], label_col="t")
    k0 = FS.make_key(**base)
    assert len(k0) == 32
    for override in (
        {"snapshot_sha256": "C" * 64},
        {"financials_sha256": "D" * 64},
        {"min_history": 60},
        {"asof": "2024-06-01"},
        {"builder_version": 2},
        {"feature_cols": ["f2"]},
    ):
        assert FS.make_key(**{**base, **override}) != k0, override


# ==================================================================
# 2. 端到端：构建 → 命中逐位一致
# ==================================================================

def test_build_twice_second_hit_bit_identical(db):
    _seed_db(db)
    df1, m1 = MF.build_feature_matrix_ex(db, min_history=30)
    assert not df1.empty and m1["hit"] is False
    assert m1["snapshot_sha256"] == FS.frame_sha256(FS.load_history(db))
    assert m1["financials_sha256"] != FS.EMPTY_HASH
    assert Path(m1["cache_path"]).exists()

    df2, m2 = MF.build_feature_matrix_ex(db, min_history=30)
    assert m2["hit"] is True and m2["key"] == m1["key"]
    assert_frame_equal(df2, df1, check_dtype=True, check_exact=True)
    # wrapper（页面调用路径）与 ex 返回同一帧
    assert_frame_equal(MF.build_feature_matrix(db, min_history=30), df1,
                       check_dtype=True, check_exact=True)
    # sidecar 记录内容哈希
    sidecar = json.loads(Path(m1["cache_path"]).with_suffix(".meta.json").read_text(encoding="utf-8"))
    assert sidecar["snapshot_sha256"] == m1["snapshot_sha256"]
    assert sidecar["row_count"] == len(df1)


def test_legacy_path_and_cache_bit_identical(db):
    """缓存路径与 use_cache=False 旧路径必须逐位一致（行为不回归）。"""
    _seed_db(db)
    df_legacy, _ = MF.build_feature_matrix_ex(db, min_history=30, use_cache=False)
    df_cached, m = MF.build_feature_matrix_ex(db, min_history=30)
    assert_frame_equal(df_cached, df_legacy, check_dtype=True, check_exact=True)
    assert m["hit"] is False  # 与旧路径同输入 → 同内容 → 本应命中？不：旧路径不写缓存，此为首次缓存构建
    df_hit, m_hit = MF.build_feature_matrix_ex(db, min_history=30)
    assert m_hit["hit"] is True
    assert_frame_equal(df_hit, df_legacy, check_dtype=True, check_exact=True)


def test_content_and_param_changes_invalidate(db):
    _seed_db(db)
    _df1, m1 = MF.build_feature_matrix_ex(db, min_history=30)
    # 追加一根新 K 线（超出 90 天窗口的新日期）→ snapshot_sha256 / key 变化
    extra = pd.DataFrame({"日期": ["2024-04-30"], "收盘": [123.456], "成交量": [42424.0],
                          "换手率": [3.21], "涨跌幅": [1.23]})
    db.upsert_stock_history("600519", extra)
    df2, m2 = MF.build_feature_matrix_ex(db, min_history=30)
    assert m2["snapshot_sha256"] != m1["snapshot_sha256"] and m2["key"] != m1["key"]
    assert m2["hit"] is False
    # 财务内容变化 → financials_sha256 变化
    db.upsert_financials([{"code": "000001", "period": "2023-12-31",
                           "metric_key": "gross_margin", "value": 30.0}])
    _df3, m3 = MF.build_feature_matrix_ex(db, min_history=30)
    assert m3["financials_sha256"] != m2["financials_sha256"] and m3["key"] != m2["key"]
    # 参数变化 → key 变化（内容不变也换键）
    _df4, m4 = MF.build_feature_matrix_ex(db, min_history=40)
    assert m4["key"] != m3["key"]
    _df5, m5 = MF.build_feature_matrix_ex(db, min_history=30, asof="2024-02-15")
    assert m5["key"] != m3["key"] and m5["asof"] == "2024-02-15"


def test_corrupt_cache_self_heals(db):
    _seed_db(db)
    df1, m1 = MF.build_feature_matrix_ex(db, min_history=30)
    Path(m1["cache_path"]).write_bytes(b"junk-not-parquet")
    df2, m2 = MF.build_feature_matrix_ex(db, min_history=30)
    assert m2["hit"] is False
    assert_frame_equal(df2, df1, check_dtype=True, check_exact=True)


def test_refresh_forces_rebuild(db):
    _seed_db(db)
    df1, m1 = MF.build_feature_matrix_ex(db, min_history=30)
    df2, m2 = MF.build_feature_matrix_ex(db, min_history=30, refresh=True)
    assert m2["hit"] is False and m2["key"] == m1["key"]
    assert_frame_equal(df2, df1, check_dtype=True, check_exact=True)


def test_empty_inputs_build_empty_matrix(db):
    df, m = MF.build_feature_matrix_ex(db, min_history=30)
    assert df.empty and m["snapshot_sha256"] == FS.EMPTY_HASH
    assert list(df.columns)[:2] == ["code", "date"]


# ==================================================================
# 3. 跨后端读路由
# ==================================================================

def test_facade_scan_routes_on_sqlite(db):
    _seed_db(db)
    assert db.is_pg is False
    hist = db.scan_history()
    assert hist is not None and len(hist) == 180
    assert list(hist.columns) == ["code", "date", "open", "close", "high", "low",
                                  "volume", "amount", "pct_change", "turnover"]
    assert hist[["code", "date"]].duplicated().sum() == 0  # ORDER BY code, date 全序
    fin = db.scan_financials()
    assert fin is not None and len(fin) == 6
    assert list(fin.columns) == ["code", "period", "metric_key", "value"]


def test_feature_store_history_load_uses_scan_on_pg_flag(db, monkeypatch):
    """is_pg=True 时走 db.scan_history()（仓库层 shim 路径）而非 SQLite 缓存路径。"""
    _seed_db(db)
    calls = {"scan": 0}

    class PGStub:
        is_pg = True

        def scan_history(self):
            calls["scan"] += 1
            return db.scan_history()

        def scan_financials(self):
            return db.scan_financials()

    hist = FS.load_history(PGStub())
    assert calls["scan"] == 1 and len(hist) == 180
    fin = FS.load_financials(PGStub())
    assert len(fin) == 6


def test_train_writes_snapshot_sha256():
    src = (Path(MF.__file__).resolve().parent / "train.py").read_text(encoding="utf-8")
    assert "build_feature_matrix_ex" in src
    assert '"snapshot_sha256"' in src and '"financials_sha256"' in src


# ==================================================================
# 4. 真实 PG（CI db-gates / 本地 QI_TEST_PG_DSN）
# ==================================================================

@pytest.mark.skipif(not PG_DSN, reason="QI_TEST_PG_DSN 未设置（需 PG service container）")
def test_feature_store_on_real_pg(tmp_path, monkeypatch):
    monkeypatch.setenv("QI_PARQUET_CACHE_DIR", str(tmp_path / "cache"))
    monkeypatch.setattr(SDL.QIDataDB, "_instance", None)
    db = SDL.QIDataDB(pg_dsn=PG_DSN, backend="postgres")
    try:
        assert db.is_pg is True
        hist = FS.load_history(db)  # is_pg → db.scan_history()
        # 行数不断言精确值：本地/CI 的 PG 内容状态可能不同（演练残留合成行等），
        # 本测试核心是内容哈希一致性 + 二次命中 + 逐位一致
        assert hist is not None and len(hist) > 0
        df1, m1 = MF.build_feature_matrix_ex(db, min_history=120)
        assert not df1.empty and m1["snapshot_sha256"] == FS.frame_sha256(hist)
        assert m1["history_rows"] == len(hist)
        df2, m2 = MF.build_feature_matrix_ex(db, min_history=120)
        assert m2["hit"] is True
        assert_frame_equal(df2, df1, check_dtype=True, check_exact=True)
    finally:
        monkeypatch.setattr(SDL.QIDataDB, "_instance", None)
