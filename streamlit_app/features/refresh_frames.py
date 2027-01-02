# -*- coding: utf-8 -*-
"""QI-DL-060 空表落库：akshare 多源 DataFrame → 仓库层写入帧的纯函数构造器（无 IO，便于单测）。

背景（2027-01-02 本机数据源实测）：
- ``ak.stock_hsgt_hist_em(symbol="沪股通"/"深股通")`` 列 ``当日成交净买额``，2024-08-16 之后交易所不再披露（NaN）；
- ``ak.stock_market_fund_flow()`` 列按名称取（``主力净流入-净额`` 等），不能按位置 iloc 取（前 5 列是指数价格/涨跌幅）；
- ``ak.stock_margin_sse()`` 列 ``信用交易日期``（``YYYYMMDD`` 8 位），且无「融资偿还额」，需按余额差反推；
- PG ``date`` 列不接受非 ISO 文本，统一经 ``db.repo.market_data.norm_date_str`` 归一。
"""
from __future__ import annotations

from typing import Optional

import pandas as pd

from db.repo.market_data import norm_date_str


def num(v):
    """任意标量 → float | None（NaN / 非数值 → None）。"""
    if v is None:
        return None
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    return None if f != f else f


def hsgt_net_series(df) -> dict:
    """沪股通 / 深股通历史 DataFrame → ``{YYYY-MM-DD: 当日成交净买额}``；无法识别列 → {}。"""
    if df is None or getattr(df, "empty", True):
        return {}
    cols = list(df.columns)
    date_col = next((c for c in ("日期", "date") if c in cols), None)
    net_col = next((c for c in ("当日成交净买额", "当日净流入", "净买额") if c in cols), None)
    if date_col is None or net_col is None:
        return {}
    out = {}
    for d, v in zip(df[date_col], df[net_col]):
        d_norm = norm_date_str(d)
        n = num(v)
        if d_norm is not None and n is not None:
            out[d_norm] = n  # 同日期后出现覆盖
    return out


def build_northbound_frame(sh_df, sz_df) -> Optional[pd.DataFrame]:
    """沪股通 + 深股通 → northbound_flow 写入帧（列：日期 / 当日净流入 / 沪股通净流入 / 深股通净流入）。
    仅保留至少一侧有净买额的日期（交易所自 2024-08-19 起不再披露北向当日净买额，近期为 NaN）。"""
    sh = hsgt_net_series(sh_df)
    sz = hsgt_net_series(sz_df)
    if not sh and not sz:
        return None
    rows = []
    for d in sorted(set(sh) | set(sz)):
        s, z = sh.get(d), sz.get(d)
        if s is None and z is None:
            continue
        rows.append({
            "日期": d,
            "当日净流入": (s if s is not None else 0.0) + (z if z is not None else 0.0),
            "沪股通净流入": s,
            "深股通净流入": z,
        })
    return pd.DataFrame(rows) if rows else None


def build_fund_flow_dict(df) -> dict:
    """``ak.stock_market_fund_flow()`` → ``{YYYY-MM-DD: {main_flow, retail_flow, north_flow}}``（单位：元）。
    主力净流入-净额 → main_flow；散户 = 中单 + 小单净流入-净额 → retail_flow；该接口无北向 → north_flow=None。"""
    if df is None or getattr(df, "empty", True):
        return {}
    cols = list(df.columns)
    date_col = next((c for c in ("日期", "date") if c in cols), None)
    main_col = next((c for c in cols if "主力净流入" in str(c) and "净额" in str(c)), None)
    mid_col = next((c for c in cols if "中单净流入" in str(c) and "净额" in str(c)), None)
    small_col = next((c for c in cols if "小单净流入" in str(c) and "净额" in str(c)), None)
    if date_col is None or main_col is None:
        return {}
    out = {}
    for _, row in df.iterrows():
        d_norm = norm_date_str(row[date_col])
        if d_norm is None:
            continue
        mid = num(row[mid_col]) if mid_col else None
        small = num(row[small_col]) if small_col else None
        retail = None
        if mid is not None or small is not None:
            retail = (mid if mid is not None else 0.0) + (small if small is not None else 0.0)
        out[d_norm] = {"main_flow": num(row[main_col]), "retail_flow": retail, "north_flow": None}
    return out


def build_margin_frame(df) -> Optional[pd.DataFrame]:
    """上交所两融汇总 → margin_trading 写入帧（列：日期 / 融资买入额 / 融资偿还额 / 融资余额）。
    上交所接口只给 融资余额 / 融资买入额，无「融资偿还额」：按 余额(上一交易日) + 买入 - 余额(当日) 反推，无前值留空。"""
    if df is None or getattr(df, "empty", True):
        return None
    cols = list(df.columns)
    date_col = next((c for c in ("信用交易日期", "日期", "date") if c in cols), None)
    buy_col = next((c for c in ("融资买入额", "buy_amount") if c in cols), None)
    bal_col = next((c for c in ("融资余额", "balance") if c in cols), None)
    if date_col is None or buy_col is None or bal_col is None:
        return None
    data = {
        "日期": [norm_date_str(v) for v in df[date_col]],
        "融资买入额": pd.to_numeric(df[buy_col], errors="coerce"),
        "融资余额": pd.to_numeric(df[bal_col], errors="coerce"),
    }
    if "融资偿还额" in cols:
        data["融资偿还额"] = pd.to_numeric(df["融资偿还额"], errors="coerce")
    out = pd.DataFrame(data)
    out = out[out["日期"].notna()].drop_duplicates(subset="日期", keep="last")
    out = out.sort_values("日期").reset_index(drop=True)
    if "融资偿还额" not in out.columns:
        out["融资偿还额"] = out["融资余额"].shift(1) + out["融资买入额"] - out["融资余额"]
    return out if not out.empty else None
