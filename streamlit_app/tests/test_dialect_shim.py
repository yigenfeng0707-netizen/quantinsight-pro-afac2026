# -*- coding: utf-8 -*-
"""QI-DL-033 方言表达式与 QI-DL-034 legacy-shape shim 纯单元测试（不需要 PG 实例）。"""
from datetime import date, datetime, timezone, timedelta

import pandas as pd
import pytest

from db.config import DBSettings
from db.dialect import date_expr, insert_into_sql, json_expr, pg_sa_url, ts_expr
from db.engine import build_sa_engine
from db.errors import PermanentDBError
from db.repo.meta import log_quality_sql, upsert_meta_sql
from db.repo.predictions import _upsert_sql
from db.shim import apply_dict_shim, apply_frame_shim, json_loads_flexible, ts_to_str


# ------------------------------------------------------------------ dialect

def test_pg_sa_url_normalizes_schemes_and_rejects_bad():
    assert pg_sa_url("postgresql://u:p@h:5432/qi") == "postgresql+psycopg://u:p@h:5432/qi"
    assert pg_sa_url("postgres://u:p@h/qi") == "postgresql+psycopg://u:p@h/qi"
    assert pg_sa_url("postgresql+psycopg://u:p@h/qi") == "postgresql+psycopg://u:p@h/qi"
    for bad in ("", "mysql://u@h/qi", "sqlite:///x.db", "postgresql://"):
        with pytest.raises(PermanentDBError):
            pg_sa_url(bad)


def test_sqlite_expressions_are_plain_binds_pg_are_casts():
    assert date_expr("d", False) == ":d" and date_expr("d", True) == "CAST(:d AS date)"
    assert ts_expr("ts", False) == ":ts" and ts_expr("ts", True) == "CAST(:ts AS timestamptz)"
    assert json_expr("j", False) == ":j"
    assert json_expr("j", True) == "CAST(:j AS json)"
    assert json_expr("j", True, jsonb=True) == "CAST(:j AS jsonb)"
    # SQLite 的 meta / predictions SQL 与 QI-DL-032 原文完全一致（共用裸 sqlite3 的契约）
    from db.repo.meta import UPSERT_META_SQL, LOG_QUALITY_SQL
    assert upsert_meta_sql(False) == UPSERT_META_SQL
    assert log_quality_sql(False) == LOG_QUALITY_SQL
    assert "CAST(" not in _upsert_sql(False) and "CAST(" in _upsert_sql(True)


def test_insert_into_sql_casts_only_pg_special_types_and_validates_identifiers():
    cols = ["code", "date", "volume", "updated_at"]
    lite = insert_into_sql("stock_history", cols, False)
    pg = insert_into_sql("stock_history", cols, True, "ON CONFLICT(code, date) DO UPDATE SET volume=excluded.volume")
    assert lite == "INSERT INTO stock_history (code, date, volume, updated_at) VALUES (:code, :date, :volume, :updated_at)"
    assert "CAST(:date AS date)" in pg and "CAST(:updated_at AS timestamptz)" in pg
    assert pg.endswith("ON CONFLICT(code, date) DO UPDATE SET volume=excluded.volume")
    with pytest.raises(ValueError):
        insert_into_sql("bad;DROP", cols, True)


# ------------------------------------------------------------------ shim

def test_shim_noop_on_sqlite():
    df = pd.DataFrame({"date": [date(2024, 1, 2)], "volume": [100]})
    assert apply_frame_shim(df, is_pg=False) is df
    d = {"date": date(2024, 1, 2)}
    assert apply_dict_shim(d, is_pg=False) == d


def test_frame_shim_converts_pg_types_to_legacy_shape():
    utc_plus8 = timezone(timedelta(hours=8))
    df = pd.DataFrame({
        "code": ["600519"],
        "date": [date(2024, 1, 2)],
        "volume": [100000],
        "updated_at": [datetime(2024, 1, 2, 15, 0, tzinfo=timezone.utc)],  # 北京 23:00
        "ts": [datetime(2024, 1, 2, 1, 0, tzinfo=utc_plus8)],               # 北京 01:00（与 UTC 转换幂等）
        "data_json": [{"b": 1, "a": "中"}],
        "details_json": [{"k": [1, 2]}],
    })
    out = apply_frame_shim(df, is_pg=True)
    assert out["date"].iloc[0] == "2024-01-02" and str(out["date"].dtype) in ("str", "object")
    assert out["volume"].dtype == "float64" and out["volume"].iloc[0] == 100000.0
    # 显式转 Asia/Shanghai，不依赖机器本地时区（即使在 UTC 机器上结果也是 23:00 / 01:00）
    assert out["updated_at"].iloc[0] == "2024-01-02 23:00:00"
    assert out["ts"].iloc[0] == "2024-01-02 01:00:00"
    assert out["data_json"].iloc[0] == '{"b": 1, "a": "中"}'   # 键序不重排
    assert json_loads_flexible(out["details_json"].iloc[0]) == {"k": [1, 2]}


def test_ts_to_str_handles_date_and_tz_and_none():
    assert ts_to_str(date(2024, 5, 6)) == "2024-05-06"
    assert ts_to_str(datetime(2024, 1, 1, 16, 30, tzinfo=timezone.utc)) == "2024-01-02 00:30:00"
    assert ts_to_str("2024-01-01 00:30:00") == "2024-01-01 00:30:00"
    assert ts_to_str(None) is None


def test_engine_wrapper_dispose_releases_cached_sa_engines(tmp_path):
    from db.engine import Engine
    s = DBSettings(backend="sqlite", sqlite_path=tmp_path / "t.db")
    e = Engine(settings=s)
    e.sa(read_only=True)
    e.sa(read_only=False)
    e.dispose()
    assert e._sa == {}
