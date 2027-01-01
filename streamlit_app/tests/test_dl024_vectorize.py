# -*- coding: utf-8 -*-
"""QI-DL-024：``build_feature_matrix`` 向量化（分组算子替代逐码 Python 回调）

验收口径（10 号 TodoList）：**与改造前实现逐位相等**（``assert_frame_equal(check_dtype=True, check_exact=True)``，
数据哈希相同），任何数值差异即拒绝——本文件把改造前的逐组 ``transform`` 实现原样内嵌为参考实现。

覆盖:
1. ``_technical_factors`` 在合成边界数据上与参考实现逐位相等：组长 1/2/5/9/10/14/19/20/21/25/60/200、
   含 NaN volume、单边行情（只涨 → avg_loss=0 → RSI NaN；只跌）、恒定收盘（std=0）、随机游走
2. 输入行序被打乱（组不连续）时结果仍逐行对齐、保持输入行序（与逐组 transform 语义一致）
3. ``_rsi`` / ``_macd_signal`` 单序列实现 == 分组实现（按组逐段比对）
4. ``_forward_return_20d`` == 参考实现 ``transform(lambda s: s.shift(-20) / s - 1.0)``
5. 合成库上端到端 ``build_feature_matrix``：把模块内的向量化函数换成参考实现后结果逐位相等
6. 真实 ``qi_data.db``（存在时）：同上端到端逐位相等 + 数据哈希相同 + 向量化路径更快
7. 渲染路径源码守卫：``_technical_factors`` / ``_forward_return_20d`` 不再出现逐码 ``transform(lambda …)``
"""

from __future__ import annotations

import ast
import inspect
import shutil
import time
from pathlib import Path

import numpy as np
import pandas as pd
import pytest
from pandas.testing import assert_frame_equal, assert_series_equal

from ml import features as ml_features

APP_DIR = Path(__file__).resolve().parent.parent


# ----------------------------------------------------------------------------
# 参考实现：改造前（Phase 0 第三波，c6dfbb0 时点的 ml/features.py）逐组 transform，原样内嵌
# ----------------------------------------------------------------------------

def _ref_rsi(close: pd.Series, period: int = 14) -> pd.Series:
    delta = close.diff()
    gain = delta.where(delta > 0, 0.0)
    loss = (-delta).where(delta < 0, 0.0)
    avg_gain = gain.ewm(alpha=1.0 / period, min_periods=period).mean()
    avg_loss = loss.ewm(alpha=1.0 / period, min_periods=period).mean()
    rs = avg_gain / avg_loss.replace(0, np.nan)
    return 100.0 - (100.0 / (1.0 + rs))


def _ref_macd_signal(close: pd.Series) -> pd.Series:
    dif = close.ewm(span=12, adjust=False).mean() - close.ewm(span=26, adjust=False).mean()
    dea = dif.ewm(span=9, adjust=False).mean()
    return (dif - dea) / close


def _ref_technical_factors(hist: pd.DataFrame) -> pd.DataFrame:
    g = hist.groupby("code", sort=False)
    hist["Momentum_20D"] = g["close"].pct_change(20)
    hist["Momentum_60D"] = g["close"].pct_change(60)
    hist["Turnover_20D"] = g["turnover"].transform(
        lambda s: s.rolling(20, min_periods=10).mean())
    roll_mean = g["close"].transform(lambda s: s.rolling(20, min_periods=10).mean())
    roll_std = g["close"].transform(lambda s: s.rolling(20, min_periods=10).std())
    hist["Volatility_20D"] = roll_std / roll_mean
    vol_ma5 = g["volume"].transform(lambda s: s.rolling(5, min_periods=3).mean())
    hist["Volume_Ratio"] = (hist["volume"] / vol_ma5 - 1.0).clip(-5, 5)
    hist["RSI_14"] = g["close"].transform(_ref_rsi)
    hist["MACD_Signal"] = g["close"].transform(_ref_macd_signal)
    return hist


def _ref_forward_return_20d(hist: pd.DataFrame) -> pd.Series:
    return hist.groupby("code")["close"].transform(lambda s: s.shift(-20) / s - 1.0)


TECH_COLS = ["Momentum_20D", "Momentum_60D", "Turnover_20D", "Volatility_20D", "Volume_Ratio",
             "RSI_14", "MACD_Signal"]


# ----------------------------------------------------------------------------
# helpers
# ----------------------------------------------------------------------------

def _bars(code: str, n: int, *, kind: str = "walk", seed: int = 0) -> pd.DataFrame:
    """造一只的 n 根 bar。kind: walk 随机游走 / up 单边涨 / down 单边跌 / flat 恒定收盘。"""
    rng = np.random.default_rng(seed)
    base = 10.0 + seed % 7
    if kind == "walk":
        close = base + np.cumsum(rng.normal(0, 0.08, n))
    elif kind == "up":
        close = base + np.arange(n) * 0.05
    elif kind == "down":
        close = base - np.arange(n) * 0.03
    elif kind == "flat":
        close = np.full(n, base)
    else:
        raise ValueError(kind)
    dates = pd.bdate_range("2024-01-02", periods=n).strftime("%Y-%m-%d")
    return pd.DataFrame({"code": code, "date": dates, "close": close,
                         "volume": rng.integers(1000, 5000, n).astype(float),
                         "turnover": rng.uniform(0.5, 3.0, n)})


def _edge_case_frame() -> pd.DataFrame:
    frames = []
    seed = 0
    for n in (1, 2, 5, 9, 10, 14, 19, 20, 21, 25, 60, 200):
        frames.append(_bars(f"{seed:06d}", n, kind="walk", seed=seed)); seed += 1
    frames.append(_bars("900001", 80, kind="up", seed=seed))      # 只涨：avg_loss=0 → RSI NaN
    frames.append(_bars("900002", 80, kind="down", seed=seed + 1))  # 只跌：avg_gain=0 → RSI 0
    frames.append(_bars("900003", 80, kind="flat", seed=seed + 2))  # 恒定：std=0、MACD 0
    df = pd.concat(frames, ignore_index=True)
    # 一只里挖两个 NaN volume / turnover：滚动统计按 min_periods 处理 NaN
    m = df["code"] == "000009"
    df.loc[df.index[m][3], "volume"] = np.nan
    df.loc[df.index[m][7], "turnover"] = np.nan
    return df


def _code_runs(codes: np.ndarray) -> int:
    """code 列的连续段数（连续排列时 = 唯一 code 数；交错 / 打乱后远大于它）。"""
    return int((codes[1:] != codes[:-1]).sum()) + 1


def _assert_bitwise(new: pd.DataFrame, ref: pd.DataFrame, cols=TECH_COLS) -> None:
    assert list(new.columns) == list(ref.columns)
    assert_frame_equal(new[cols], ref[cols], check_dtype=True, check_exact=True)


# ----------------------------------------------------------------------------
# 1–4. 技术因子 / 标签：合成边界
# ----------------------------------------------------------------------------

def test_technical_factors_bitwise_equal_on_edge_cases():
    h = _edge_case_frame()
    ref = _ref_technical_factors(h.copy())
    new = ml_features._technical_factors(h.copy())
    _assert_bitwise(new, ref)
    # 边界语义没变：只涨 RSI 为 NaN（分母 0）、只跌 RSI 在 min_periods 之后恒为 0、恒定 Volatility 为 0
    assert new.loc[new["code"] == "900001", "RSI_14"].isna().all()
    down = new.loc[new["code"] == "900002", "RSI_14"]
    assert down.notna().any() and (down.dropna() == 0.0).all()
    assert (new.loc[new["code"] == "900003", "Volatility_20D"].fillna(0) == 0.0).all()
    # 短组（< min_periods）对应因子全 NaN；MACD（adjust=False 的 ewm）单行即为 0——与参考一致
    one = new.loc[new["code"] == "000000", TECH_COLS].iloc[0]
    assert one.drop("MACD_Signal").isna().all() and one["MACD_Signal"] == 0.0


@pytest.mark.parametrize("seed", [1, 2, 3])
def test_technical_factors_row_order_semantics_match_reference(seed):
    """行序打乱（组不连续、组内顺序也乱）：输出保持输入行序，组内按输入顺序计算——与逐组 transform 语义逐位一致。"""
    h = _edge_case_frame()
    shuffled = h.sample(frac=1.0, random_state=seed).reset_index(drop=True)
    codes = shuffled["code"].to_numpy()
    assert _code_runs(codes) > 5 * shuffled["code"].nunique()  # 确实被打散（连续排列时只有 nunique 段）
    out = ml_features._technical_factors(shuffled.copy())
    _assert_bitwise(out, _ref_technical_factors(shuffled.copy()))
    assert (out["code"].to_numpy() == codes).all() and (out["date"].to_numpy() == shuffled["date"].to_numpy()).all()


def test_technical_factors_interleaved_groups_equal_sorted_computation():
    """组不连续但组内按时间有序（按 date, code 排序使各只交错）：结果等于按 code, date 排序计算后逐行对齐。"""
    h = _edge_case_frame()
    inter = h.sort_values(["date", "code"], kind="stable").reset_index(drop=True)
    codes = inter["code"].to_numpy()
    assert _code_runs(codes) > 5 * inter["code"].nunique()  # 组确实交错（连续排列时只有 nunique 段）
    out = ml_features._technical_factors(inter.copy())
    _assert_bitwise(out, _ref_technical_factors(inter.copy()))
    sorted_ref = _ref_technical_factors(h.copy())
    merged = out[["code", "date"] + TECH_COLS].merge(
        sorted_ref[["code", "date"] + TECH_COLS], on=["code", "date"], suffixes=("_new", "_ref"), validate="one_to_one")
    assert len(merged) == len(out)
    for c in TECH_COLS:
        a, b = merged[f"{c}_new"].to_numpy(dtype=float), merged[f"{c}_ref"].to_numpy(dtype=float)
        assert ((a == b) | (np.isnan(a) & np.isnan(b))).all(), c
    # 行序仍是输入行序
    assert (out["code"].to_numpy() == codes).all()


def test_single_series_helpers_match_grouped_versions():
    h = _edge_case_frame()
    out = ml_features._technical_factors(h.copy())
    for code, grp in h.groupby("code", sort=False):
        assert_series_equal(out.loc[grp.index, "RSI_14"], ml_features._rsi(grp["close"]),
                            check_names=False, check_exact=True)
        assert_series_equal(out.loc[grp.index, "MACD_Signal"], ml_features._macd_signal(grp["close"]),
                            check_names=False, check_exact=True)


def test_forward_return_20d_matches_reference():
    h = _edge_case_frame()
    new = ml_features._forward_return_20d(h)
    ref = _ref_forward_return_20d(h)
    assert_series_equal(new, ref, check_names=False, check_exact=True)
    # 每只最后 20 行无前向收益 → NaN，其余行都有
    last = h.groupby("code").tail(20).index
    assert new.loc[last].isna().all()
    assert int(new.notna().sum()) == sum(max(n - 20, 0) for n in h.groupby("code").size())


# ----------------------------------------------------------------------------
# 5–6. 端到端：把模块内函数换成参考实现 → 逐位相等
# ----------------------------------------------------------------------------

def _run_both(db, *, min_history: int):
    """返回 (legacy, new)：legacy 用参考实现替换模块内向量化函数，new 为当前实现。"""
    orig = (ml_features._technical_factors, ml_features._forward_return_20d)
    try:
        ml_features._technical_factors = _ref_technical_factors
        ml_features._forward_return_20d = _ref_forward_return_20d
        legacy = ml_features.build_feature_matrix(db, min_history=min_history)
    finally:
        ml_features._technical_factors, ml_features._forward_return_20d = orig
    new = ml_features.build_feature_matrix(db, min_history=min_history)
    return legacy, new


def test_build_feature_matrix_end_to_end_bitwise_equal_on_synthetic_db(qi_db, tmp_path, monkeypatch):
    """合成库（3 只 × 120 日 + 2022/2023 两期年报）：端到端逐位相等、数据哈希相同、财务因子取到值。"""
    monkeypatch.setenv("QI_PARQUET_CACHE_DIR", str(tmp_path / "cache"))
    rows = []
    for k, code in enumerate(["600519", "000001", "300750"]):
        bars = _bars(code, 120, seed=k)
        rows.append(bars.assign(open=bars["close"], high=bars["close"] + 0.5, low=bars["close"] - 0.5,
                                amount=1e6, pct_change=0.5))
    df = pd.concat(rows, ignore_index=True)
    codes = list(df["code"].unique())
    with qi_db.transaction() as c:
        c.executemany("INSERT INTO stock_history VALUES (?,?,?,?,?,?,?,?,?,?)",
                      [tuple(r) for r in df[["code", "date", "open", "close", "high", "low", "volume",
                                             "amount", "pct_change", "turnover"]].itertuples(index=False)])
        # 2023 年报按 90 天披露滞后在 2024-03-30 可见 → 其后的行情行取到 Revenue_Growth
        c.executemany("INSERT INTO financials (code, period, metric_key, value, unit, source, updated_at) "
                      "VALUES (?,?,?,?,?,?,?)",
                      [(code, "2022-12-31", "revenue", 1.0e11, "元", "test", "2026-01-01") for code in codes]
                      + [(code, "2023-12-31", "revenue", 1.2e11, "元", "test", "2026-01-01") for code in codes]
                      + [(code, "2023-12-31", "gross_margin", 0.9, "ratio", "test", "2026-01-01") for code in codes])
        c.execute("INSERT INTO data_meta (table_name, last_updated, row_count, source) VALUES "
                  "('stock_history', '2026-01-01 00:00:00', ?, 'test')", (len(df),))
    legacy, new = _run_both(qi_db, min_history=30)
    assert len(new) > 0 and len(new) == len(legacy)
    assert_frame_equal(new, legacy, check_dtype=True, check_exact=True)
    assert ml_features.data_hash(new) == ml_features.data_hash(legacy)
    assert new["Revenue_Growth"].notna().any() and new["Gross_Margin"].notna().any()


def test_build_feature_matrix_end_to_end_bitwise_equal_on_real_db(tmp_path, monkeypatch):
    """真实 qi_data.db 临时副本（16 万行 × 800 只）：端到端逐位相等 + 数据哈希相同 + 向量化更快。"""
    from features import sqlite_data_layer as SDL
    src = Path(SDL.resolve_db_path())          # 先于 QI_DATA_DB 覆盖解析出仓库内真实库
    if not src.exists():
        pytest.skip("本地无 qi_data.db，跳过真实库比对")
    db_copy = tmp_path / "qi_data.db"
    shutil.copy2(src, db_copy)
    monkeypatch.setenv("QI_DATA_DB", str(db_copy))
    monkeypatch.setenv("QI_PARQUET_CACHE_DIR", str(tmp_path / "cache"))
    monkeypatch.setattr(SDL.QIDataDB, "_instance", None)
    db = SDL.QIDataDB(db_path=str(db_copy))
    try:
        ml_features.get_stock_history_df(db)   # 预热 parquet 缓存，两边读同一份
        orig = (ml_features._technical_factors, ml_features._forward_return_20d)
        try:
            ml_features._technical_factors = _ref_technical_factors
            ml_features._forward_return_20d = _ref_forward_return_20d
            t0 = time.perf_counter()
            legacy = ml_features.build_feature_matrix(db, min_history=120)
            t_legacy = time.perf_counter() - t0
        finally:
            ml_features._technical_factors, ml_features._forward_return_20d = orig
        t0 = time.perf_counter()
        new = ml_features.build_feature_matrix(db, min_history=120)
        t_new = time.perf_counter() - t0
        assert len(new) > 100_000
        assert_frame_equal(new, legacy, check_dtype=True, check_exact=True)
        assert ml_features.data_hash(new) == ml_features.data_hash(legacy)
        # 同一进程内对照（避开混合架构 CPU 的跨进程调度噪声）：本机 ~4×，CI 机器只需更快
        assert t_new < t_legacy, (t_new, t_legacy)
    finally:
        db.close()


# ----------------------------------------------------------------------------
# 7. 源码守卫
# ----------------------------------------------------------------------------

def _per_code_callback_calls(fn):
    """源码里的 ``X.transform(lambda …)`` / ``X.transform(_name)`` 调用（只看调用节点，docstring 不算）。"""
    tree = ast.parse(inspect.getsource(fn))
    hits = []
    for node in ast.walk(tree):
        if not (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                and node.func.attr == "transform" and node.args):
            continue
        arg = node.args[0]
        if isinstance(arg, ast.Lambda) or (isinstance(arg, ast.Name) and arg.id.startswith("_")):
            hits.append(node.lineno)
    return hits


def test_render_path_has_no_per_code_python_callbacks():
    for fn in (ml_features._technical_factors, ml_features._forward_return_20d,
               ml_features._rsi_grouped, ml_features._macd_signal_grouped):
        assert _per_code_callback_calls(fn) == [], fn.__name__
    # 单序列参考实现仍在（供单标的调用与测试对照）
    assert callable(ml_features._rsi) and callable(ml_features._macd_signal)
