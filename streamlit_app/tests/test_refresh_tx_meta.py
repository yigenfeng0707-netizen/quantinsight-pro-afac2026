# -*- coding: utf-8 -*-
"""QI-DL-035 refresh 全替换写入事务化收口：meta 表级实测行数 / source 透传 / 反向失败回滚 / 跨后端回填兜底"""
from __future__ import annotations

import pandas as pd
import pytest
from sqlalchemy import text

from features import sqlite_data_layer as SDL


SPOT = pd.DataFrame({"代码": ["600519", "000001"], "名称": ["贵州茅台", "平安银行"], "最新价": [1700.0, 10.0]})


@pytest.fixture
def db(tmp_path, monkeypatch):
    monkeypatch.setenv("QI_DATA_DB", str(tmp_path / "qi_data.db"))
    monkeypatch.setattr(SDL.QIDataDB, "_instance", None)
    inst = SDL.QIDataDB(str(tmp_path / "qi_data.db"))
    yield inst
    inst.close()


def _meta(m, table: str):
    with m.read() as conn:
        row = conn.execute(text("SELECT row_count, source FROM data_meta WHERE table_name=:t"),
                           {"t": table}).one()
    return (row[0], row[1])


def _count(m, table: str) -> int:
    with m.read() as conn:
        return int(conn.execute(text(f"SELECT COUNT(*) FROM {table}")).scalar())


def test_spot_full_replace_source_and_meta_count(db):
    m = db._market
    assert m.upsert_stock_spot(SPOT, source="eastmoney") == 2
    assert _meta(m, "stock_spot") == (2, "eastmoney") and _count(m, "stock_spot") == 2
    # QIDataDB 门面透传 source
    db.upsert_stock_spot(SPOT.iloc[[0]], source="baostock")
    assert _meta(m, "stock_spot") == (1, "baostock") and _count(m, "stock_spot") == 1


def test_meta_row_count_matches_table_count_across_dates(db):
    m = db._market
    for day in ("2024-01-02", "2024-01-03"):
        m.upsert_market_breadth({"up": 100, "down": 20, "flat": 5, "total": 125}, today=day)
        m.upsert_macro_snapshot({"cpi": 0.2}, today=day)
        assert _meta(m, "market_breadth")[0] == _count(m, "market_breadth")
        assert _meta(m, "macro_snapshot")[0] == _count(m, "macro_snapshot")
    assert _meta(m, "market_breadth")[0] == 2
    assert _meta(m, "macro_snapshot")[0] == 2
    # 同日覆盖行数不增
    m.upsert_market_breadth({"up": 200}, today="2024-01-03")
    m.upsert_macro_snapshot({"cpi": 0.3}, today="2024-01-03")
    assert _meta(m, "market_breadth")[0] == 2 and _meta(m, "macro_snapshot")[0] == 2


def test_partition_replace_meta_and_date_isolation(db):
    m = db._market
    sec1 = pd.DataFrame({"板块名称": ["白酒", "银行"], "净流入": [1.0, 2.0]})
    sec2 = pd.DataFrame({"板块名称": ["半导体"], "净流入": [3.0]})
    m.upsert_sector_flow(sec1, today="2024-02-01")
    m.upsert_sector_flow(sec2, today="2024-02-02")   # 只替换 02-02，02-01 的 2 行保留
    assert _meta(m, "sector_flow")[0] == _count(m, "sector_flow") == 3
    m.upsert_sector_flow(sec2, today="2024-02-02")   # 同日替换幂等
    assert _meta(m, "sector_flow")[0] == 3

    cb1 = pd.DataFrame({"板块名称": ["AI", "光伏"], "净流入": [1.0, 2.0]})
    cb2 = pd.DataFrame({"板块名称": ["算力"], "净流入": [4.0]})
    m.upsert_concept_board(cb1, source="eastmoney", today="2024-02-01")
    m.upsert_concept_board(cb2, source="eastmoney", today="2024-02-02")
    assert _meta(m, "concept_board") == (_count(m, "concept_board"), "eastmoney")
    assert _meta(m, "concept_board")[0] == 3


@pytest.mark.parametrize("kind", ["stock_spot", "sector_flow", "concept_board"])
def test_meta_failure_rolls_back_delete_and_insert(db, monkeypatch, kind):
    """反向注入：数据写入后 meta 更新抛错，DELETE + INSERT 也必须整体回滚（不留半表）。"""
    m = db._market
    if kind == "stock_spot":
        m.upsert_stock_spot(SPOT, source="akshare")
        df = SPOT.iloc[[0]]
        call = lambda: m.upsert_stock_spot(df, source="eastmoney")
        table = "stock_spot"
    elif kind == "sector_flow":
        m.upsert_sector_flow(pd.DataFrame({"板块名称": ["白酒"], "净流入": [1.0]}), today="2024-03-01")
        call = lambda: m.upsert_sector_flow(pd.DataFrame({"板块名称": ["银行"], "净流入": [9.0]}), today="2024-03-01")
        table = "sector_flow"
    else:
        m.upsert_concept_board(pd.DataFrame({"板块名称": ["AI"], "净流入": [1.0]}), source="x", today="2024-03-01")
        call = lambda: m.upsert_concept_board(pd.DataFrame({"板块名称": ["算力"], "净流入": [9.0]}), source="y", today="2024-03-01")
        table = "concept_board"

    before_meta = _meta(m, table)
    before_cnt = _count(m, table)

    def _boom(*a, **k):
        raise RuntimeError("injected meta failure")

    with monkeypatch.context() as mp:
        mp.setattr(m, "_meta", _boom)
        with pytest.raises(RuntimeError, match="injected meta failure"):
            call()
    assert _meta(m, table) == before_meta and _count(m, table) == before_cnt
    if kind == "stock_spot":
        with m.read() as conn:
            names = [r[0] for r in conn.execute(text("SELECT code FROM stock_spot ORDER BY code")).all()]
        assert names == ["000001", "600519"]


def test_stock_spot_backfill_uses_repositories_only(db, monkeypatch):
    import refresh_data as R

    db.upsert_stock_history("600519", pd.DataFrame({"日期": ["2024-01-02"], "收盘": [1700.0]}))
    monkeypatch.setattr(R, "QIDataDB", lambda: db)
    # 禁止任何裸 SQLite connection() 路径：一旦被调即抛错
    monkeypatch.setattr(SDL.QIDataDB, "connection", lambda *a, **k: (_ for _ in ()).throw(AssertionError("raw sqlite used")))

    res = {}
    R._ensure_stock_spot_from_history(res)
    assert res["stock_spot"] is True
    spot = db.get_stock_spot()
    assert spot is not None and len(spot) == 1
