"""
QuantInsight Pro - ml 特征工程（真实数据）
==========================================
从 qi_data.db 构建训练特征矩阵：
  - 技术因子：stock_history 逐码真实计算（动量/RSI/MACD/换手/波动/量比）
  - 财务因子：financials 表按"披露时点可见的最新年报"渐进对齐（防前视偏差）
  - 不可得因子：留空由训练侧中位数填充，metadata 如实标注来源

标签：前向 20 日收益（close.shift(-20)/close - 1，逐码）
"""

from __future__ import annotations

import logging
from typing import Optional

import numpy as np
import pandas as pd

from features.parquet_cache import get_stock_history_df

logger = logging.getLogger(__name__)

# builder 逻辑版本：特征构建逻辑变更时 +1（内容寻址键随之更换，旧缓存自动失效）
BUILDER_VERSION = 1

# 特征 → 数据来源（生产透明度：写进模型 metadata）
FEATURE_SOURCES = {
    "PE_TTM": "imputed", "PB": "imputed", "PS_TTM": "imputed",
    "Revenue_Growth": "financials", "NetProfit_Growth": "financials",
    "ROE": "imputed", "Gross_Margin": "financials",
    "Debt_Ratio": "imputed", "Current_Ratio": "imputed",
    "Momentum_20D": "stock_history", "Momentum_60D": "stock_history",
    "RSI_14": "stock_history", "Turnover_20D": "stock_history",
    "Volume_Ratio": "stock_history", "Float_Cap": "imputed",
    "Volatility_20D": "stock_history", "MACD_Signal": "stock_history",
}

FEATURE_COLS = list(FEATURE_SOURCES.keys())
LABEL_COL = "target_20d"

# 年报披露近似缓冲：period(X-12-31) 之后 90 天才视为可得（防前视）
DISCLOSURE_LAG_DAYS = 90


def _rsi(close: pd.Series, period: int = 14) -> pd.Series:
    """单序列 RSI（Wilder 平滑）。向量化路径见 ``_rsi_grouped``；本函数保留为逐组参考实现与单一标的调用入口。"""
    delta = close.diff()
    gain = delta.where(delta > 0, 0.0)
    loss = (-delta).where(delta < 0, 0.0)
    avg_gain = gain.ewm(alpha=1.0 / period, min_periods=period).mean()
    avg_loss = loss.ewm(alpha=1.0 / period, min_periods=period).mean()
    rs = avg_gain / avg_loss.replace(0, np.nan)
    return 100.0 - (100.0 / (1.0 + rs))


def _macd_signal(close: pd.Series) -> pd.Series:
    """单序列 MACD 信号（DIF-DEA，按收盘价归一）。向量化路径见 ``_macd_signal_grouped``。"""
    dif = close.ewm(span=12, adjust=False).mean() - close.ewm(span=26, adjust=False).mean()
    dea = dif.ewm(span=9, adjust=False).mean()
    return (dif - dea) / close  # 归一化，跨标的可比


def _aligned(res: pd.Series, index: pd.Index) -> pd.Series:
    """把 ``groupby().rolling()/ewm()`` 的 ``(code, 原索引)`` MultiIndex 结果去键层并对齐回原索引。

    输入按 code 连续时（``get_stock_history_df`` 保证 ORDER BY code, date）去层后顺序已一致，无需重排；
    否则 ``reindex`` 还原调用方给的行序——与改造前逐组 ``transform`` 的"输出保持输入行序"语义相同。
    """
    if isinstance(res.index, pd.MultiIndex):
        res = res.reset_index(level=0, drop=True)
    if not res.index.equals(index):
        res = res.reindex(index)
    return res


def _rsi_grouped(hist: pd.DataFrame, g, period: int = 14) -> pd.Series:
    """逐码 RSI，全程分组算子（QI-DL-024）：与 ``g["close"].transform(_rsi)`` 逐位相等。

    diff 在组内进行；``delta`` 为 NaN 处（组首）``where`` 同样落 0.0，与单序列实现一致。
    """
    delta = g["close"].diff()
    gain = delta.where(delta > 0, 0.0)
    loss = (-delta).where(delta < 0, 0.0)
    # gain / loss 不是 hist 的列：按同一分组键再分一次
    avg_gain = _aligned(gain.groupby(hist["code"], sort=False)
                        .ewm(alpha=1.0 / period, min_periods=period).mean(), hist.index)
    avg_loss = _aligned(loss.groupby(hist["code"], sort=False)
                        .ewm(alpha=1.0 / period, min_periods=period).mean(), hist.index)
    rs = avg_gain / avg_loss.replace(0, np.nan)
    return 100.0 - (100.0 / (1.0 + rs))


def _macd_signal_grouped(hist: pd.DataFrame, g) -> pd.Series:
    """逐码 MACD 信号，全程分组算子（QI-DL-024）：与 ``g["close"].transform(_macd_signal)`` 逐位相等。"""
    ema12 = _aligned(g["close"].ewm(span=12, adjust=False).mean(), hist.index)
    ema26 = _aligned(g["close"].ewm(span=26, adjust=False).mean(), hist.index)
    dif = ema12 - ema26
    dea = _aligned(dif.groupby(hist["code"], sort=False).ewm(span=9, adjust=False).mean(), hist.index)
    return (dif - dea) / hist["close"]  # 归一化，跨标的可比


def _technical_factors(hist: pd.DataFrame) -> pd.DataFrame:
    """逐码技术因子（in-place 新列）。

    QI-DL-024：全部改为分组算子（``groupby().pct_change()/rolling()/ewm()/shift()``），
    不再逐码回调 Python（800 只 × 每组十余次 Rolling/Series 构造）。每个算子与改造前的逐组
    ``transform`` **逐位相等**（同一 Cython 例程按组计算；见 tests/test_dl024_vectorize.py），
    任何数值差异即视为回归。
    """
    g = hist.groupby("code", sort=False)
    idx = hist.index
    hist["Momentum_20D"] = g["close"].pct_change(20)
    hist["Momentum_60D"] = g["close"].pct_change(60)
    hist["Turnover_20D"] = _aligned(g["turnover"].rolling(20, min_periods=10).mean(), idx)
    roll_mean = _aligned(g["close"].rolling(20, min_periods=10).mean(), idx)
    roll_std = _aligned(g["close"].rolling(20, min_periods=10).std(), idx)
    hist["Volatility_20D"] = roll_std / roll_mean
    vol_ma5 = _aligned(g["volume"].rolling(5, min_periods=3).mean(), idx)
    hist["Volume_Ratio"] = (hist["volume"] / vol_ma5 - 1.0).clip(-5, 5)
    hist["RSI_14"] = _rsi_grouped(hist, g)
    hist["MACD_Signal"] = _macd_signal_grouped(hist, g)
    return hist


def _financial_factors(hist: pd.DataFrame, fin: pd.DataFrame) -> pd.DataFrame:
    """财务因子：披露时点对齐（merge_asof 防前视）。缺失列补 NaN。

    QI-DL-061：``fin`` 由调用方一次读出（``db.scan_financials()`` 全表 4 列），
    供内容哈希与本函数共用同一份输入；空帧语义与旧版「读失败/无数据」一致。
    """
    out_cols = ["Revenue_Growth", "NetProfit_Growth", "Gross_Margin"]
    for c in out_cols:
        hist[c] = np.nan
    if fin is None or fin.empty:
        return hist

    fin["period_date"] = pd.to_datetime(fin["period"])
    fin["disclosure"] = fin["period_date"] + pd.Timedelta(days=DISCLOSURE_LAG_DAYS)
    annual = fin[fin["period"].str.endswith("-12-31")].sort_values(
        ["code", "period_date"])

    # 逐码逐指标标记上一期年报（YoY 分母）。QI-DL-061：必须按 (code, metric_key) 分组——
    # scan_financials 返回 ORDER BY code, period, metric_key，同一 period 下不同指标相邻，
    # 仅按 code shift 会把 gross_margin 等水平值错当 revenue 的上期值（旧读取路径靠
    # 无 ORDER BY 的行序侥幸正确；这里修正为语义正确的分组 shift）。
    annual = annual.sort_values(["code", "period_date"])
    annual["prev_value"] = annual.groupby(["code", "metric_key"])["value"].shift(1)

    metric_map = {
        "revenue": ("Revenue_Growth", "growth"),
        "net_profit_parent": ("NetProfit_Growth", "growth"),
        "gross_margin": ("Gross_Margin", "level"),
    }
    # 左表键只算一次、3 个指标共用（QI-DL-024：原每个指标重算一遍 to_datetime(16 万行)，值逐位相同）
    hist_keys = hist[["code", "date"]].assign(_d=pd.to_datetime(hist["date"])).sort_values("_d")
    for metric, (col, kind) in metric_map.items():
        sub = annual[annual["metric_key"] == metric].copy()
        if sub.empty:
            continue
        if kind == "growth":
            # 披露日可见的最新年报同比增速
            ok = sub["value"].notna() & sub["prev_value"].notna() \
                & (sub["prev_value"] != 0)
            sub = sub[ok]
            sub[col] = (sub["value"] / sub["prev_value"] - 1.0) * 100
        else:
            sub[col] = sub["value"]
        sub = sub.drop_duplicates(["code", "disclosure"])
        merged = pd.merge_asof(
            hist_keys,
            sub[["code", "disclosure", col]].rename(columns={"disclosure": "_d"})
            .sort_values("_d"),
            on="_d", by="code", direction="backward")
        hist[col] = merged[col].values
    return hist


def _forward_return_20d(hist: pd.DataFrame) -> pd.Series:
    """前向 20 日收益标签：逐码 ``close.shift(-20) / close - 1``。

    QI-DL-024：分组 ``shift``（Cython）替代逐码 ``transform(lambda s: s.shift(-20) / s - 1.0)``，逐位相等。
    """
    return hist.groupby("code", sort=False)["close"].shift(-20) / hist["close"] - 1.0


def build_from_inputs(hist: pd.DataFrame, fin: pd.DataFrame,
                      min_history: int = 120, asof: Optional[str] = None) -> pd.DataFrame:
    """由 history + financials 输入帧构建特征矩阵（纯函数；内容寻址层的 builder，QI-DL-061）。

    ``hist``：``stock_history`` 全表（SQLite parquet 缓存 / PG ``scan_history``，列序行序 dtype 确定）；
    ``fin``：``financials`` 建模列全表（可空帧）。输出与旧版 ``build_feature_matrix`` 逐位一致。
    """
    if hist is None or hist.empty:
        return pd.DataFrame(columns=["code", "date"] + FEATURE_COLS + [LABEL_COL])
    hist = hist.loc[hist["close"].notna(),
                    ["code", "date", "close", "volume", "turnover"]] \
        .reset_index(drop=True)
    if asof:
        hist = hist[hist["date"] <= asof]
    if hist.empty:
        return pd.DataFrame(columns=["code", "date"] + FEATURE_COLS + [LABEL_COL])

    hist = _technical_factors(hist)
    hist = _financial_factors(hist, fin)
    # 不可得因子建空列（训练侧中位数填充），保证 FEATURE_COLS 全在
    for c in FEATURE_COLS:
        if c not in hist.columns:
            hist[c] = np.nan
    # 前向 20 日收益标签（QI-DL-024 分组 shift）
    hist["target_20d"] = _forward_return_20d(hist)

    hist = hist.dropna(subset=["Momentum_20D", LABEL_COL])
    cnt = hist.groupby("code")["date"].transform("count")
    hist = hist[cnt >= min_history]

    cols = ["code", "date"] + FEATURE_COLS + [LABEL_COL]
    out = hist[[c for c in cols if c in hist.columns]].copy()
    out["date"] = out["date"].astype(str)
    # 名称列（SHAP 页展示用；与实体注册表同源）
    try:
        from semantic.build_entities import CORE_STOCKS
        out["name"] = out["code"].map(CORE_STOCKS).fillna("")
    except Exception:
        out["name"] = ""
    return out.reset_index(drop=True)


def build_feature_matrix_ex(db, min_history: int = 120, asof: Optional[str] = None,
                            use_cache: bool = True, refresh: bool = False) -> tuple[pd.DataFrame, dict]:
    """构建特征矩阵并返回内容寻址 meta（``snapshot_sha256`` / cache key / 命中信息）。

    QI-DL-061：``use_cache=True``（默认）走 ``ml/feature_store``——同一数据内容 + 同一参数
    直接命中 Parquet（逐位一致，落盘前有往返校验）；``use_cache=False`` 走旧路径原地构建。
    """
    if not use_cache:
        hist = get_stock_history_df(db)
        from ml.feature_store import load_financials
        fin = load_financials(db)
        df = build_from_inputs(hist, fin, min_history=min_history, asof=asof)
        meta = {"hit": False, "cached": False,
                "snapshot_sha256": None, "financials_sha256": None}
        return df, meta

    from ml.feature_store import load_or_build_feature_matrix
    df, meta = load_or_build_feature_matrix(
        db, min_history=min_history, asof=asof,
        builder=build_from_inputs, builder_version=BUILDER_VERSION,
        feature_cols=FEATURE_COLS, label_col=LABEL_COL, refresh=refresh)
    return df, meta


def build_feature_matrix(db, min_history: int = 120,
                         asof: Optional[str] = None) -> pd.DataFrame:
    """构建 (code, date) 级特征矩阵 + 前向 20 日收益标签。

    QI-DL-061：默认内容寻址缓存（同内容同参数 → Parquet 命中，逐位一致）；
    传 ``use_cache=False``（经 :func:`build_feature_matrix_ex`）可强制原地重算。
    """
    df, _meta = build_feature_matrix_ex(db, min_history=min_history, asof=asof)
    return df


def data_hash(df: pd.DataFrame) -> str:
    """数据窗口指纹（写进模型 metadata，用于一致性校验）。"""
    import hashlib
    key = (f"{df['code'].nunique()}|{df['date'].min()}|"
           f"{df['date'].max()}|{len(df)}")
    return hashlib.sha256(key.encode()).hexdigest()[:16]
