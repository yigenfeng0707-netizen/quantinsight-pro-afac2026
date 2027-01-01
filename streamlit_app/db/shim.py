# -*- coding: utf-8 -*-
"""读侧 legacy-shape shim（QI-DL-034）

PG schema（Spec §7.1）与 SQLite 历史存储的差异，在仓库读出口统一收敛回 SQLite 形状：
- ``date`` 列（PG ``date`` → Python ``datetime.date``）→ ``'YYYY-MM-DD'`` 字符串（非空列 dtype ``str``）；
- ``volume``（PG ``bigint`` → ``int64``）→ ``float64``（与 SQLite REAL/INTEGER 历史契约一致）；
- ``timestamptz``（PG 返回带时区 ``datetime``）→ 显式转 ``Asia/Shanghai`` 再去 tzinfo →
  ``'YYYY-MM-DD HH:MM:SS'`` 字符串（不依赖 OS ``TZ``，跨时区机器确定性一致）；
- ``json`` / ``jsonb`` 读回（psycopg3 默认已反序列化为 ``dict``/``list``）→ DataFrame 列还原为 JSON 字符串
  （``ensure_ascii=False``，不重排键序），标量 JSON 读回（``get_profile`` / ``get_macro_snapshot``）直接接受 dict。

所有函数仅在 ``is_pg=True`` 时改变数据；``is_pg=False`` 原样返回输入（SQLite 路径零回归）。
"""
from __future__ import annotations

import json
from datetime import date, datetime
from typing import Optional
from zoneinfo import ZoneInfo

import pandas as pd

CN_TZ = ZoneInfo("Asia/Shanghai")

# 只列仓库层会读出的日期 / 时间戳 / JSON 列名；列不存在时自动跳过
DATE_COLS = frozenset({"date", "period", "asof_date"})
TS_COLS = frozenset({
    "ts", "updated_at", "last_updated", "login_time", "created_at", "used_at",
    "trial_started_at", "attempt_time", "timestamp",
})
JSON_TEXT_COLS = frozenset({"data_json", "details_json"})


def date_to_str(value) -> Optional[str]:
    """``date`` / ``datetime`` / ``Timestamp`` → ``YYYY-MM-DD``；其它类型原样返回。"""
    if value is None:
        return None
    if isinstance(value, datetime):  # datetime 是 date 子类，必须先判
        return value.strftime("%Y-%m-%d")
    if isinstance(value, pd.Timestamp):
        return value.strftime("%Y-%m-%d") if not pd.isna(value) else None
    if isinstance(value, date):
        return value.isoformat()
    return value


def ts_to_str(value) -> Optional[str]:
    """带时区/naive ``datetime`` → 中国本地 ``YYYY-MM-DD HH:MM:SS``；``date`` → ``YYYY-MM-DD``；str 原样保留。"""
    if value is None:
        return None
    if isinstance(value, datetime):
        dt = value.astimezone(CN_TZ) if value.tzinfo is not None else value
        return dt.strftime("%Y-%m-%d %H:%M:%S")
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, pd.Timestamp):
        if pd.isna(value):
            return None
        py_dt = value.to_pydatetime()
        dt = py_dt.astimezone(CN_TZ) if py_dt.tzinfo is not None else py_dt
        return dt.strftime("%Y-%m-%d %H:%M:%S")
    return value


def json_loads_flexible(value) -> Optional[dict]:
    """psycopg 已把 json/jsonb 反序列化为 dict 时直接用；str 时走 json.loads；失败 → None。"""
    if value is None:
        return None
    if isinstance(value, dict):
        return value
    try:
        out = json.loads(value)
        return out if isinstance(out, dict) else None
    except (json.JSONDecodeError, TypeError, ValueError):
        return None


def _json_cell_to_str(value):
    if isinstance(value, (dict, list)):
        return json.dumps(value, ensure_ascii=False)
    return value


def _notna_all(s: pd.Series) -> bool:
    return bool(s.notna().all())


def apply_frame_shim(df: Optional[pd.DataFrame], *, is_pg: bool) -> Optional[pd.DataFrame]:
    """把 PG 读回的 DataFrame 收敛回 SQLite legacy 形状；``is_pg=False`` 原样返回。"""
    if not is_pg or df is None or df.empty:
        return df
    out = df.copy()
    for col in DATE_COLS.intersection(out.columns):
        s = out[col].map(date_to_str)
        out[col] = s.astype(str) if _notna_all(s) else s
    for col in TS_COLS.intersection(out.columns):
        s = out[col].map(ts_to_str)
        out[col] = s.astype(str) if _notna_all(s) else s
    for col in JSON_TEXT_COLS.intersection(out.columns):
        s = out[col].map(_json_cell_to_str)
        out[col] = s.astype(str) if _notna_all(s) else s
    if "volume" in out.columns and pd.api.types.is_integer_dtype(out["volume"]):
        out["volume"] = out["volume"].astype("float64")
    return out


def apply_dict_shim(d: dict, *, is_pg: bool) -> dict:
    """单行 dict 版（``get_market_breadth`` / ``get_freshness`` / ``get_history_stats``）。"""
    if not is_pg or not d:
        return d
    out = dict(d)
    for k in DATE_COLS.intersection(out):
        out[k] = date_to_str(out[k])
    for k in TS_COLS.intersection(out):
        out[k] = ts_to_str(out[k])
    for k in JSON_TEXT_COLS.intersection(out):
        out[k] = _json_cell_to_str(out[k])
    return out
