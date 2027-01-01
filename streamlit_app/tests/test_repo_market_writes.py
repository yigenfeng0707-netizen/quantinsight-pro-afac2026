# -*- coding: utf-8 -*-
"""QI-DL-032 PR-E：MarketDataRepository 写侧（11 个 upsert）

每个方法：中文 / 英文列映射、清洗规则、全量替换 vs 增量 upsert vs 跳过已有日期、data_meta 行数语义、
A6 单事务（中途失败整体回滚、不留"表已清空而 meta 过期"）、门面委托。
"""

import json
import sqlite3

import pandas as pd
import pytest

from db.repo.market_data import MarketDataRepository
from features import sqlite_data_layer as SDL

SPOT_CN = pd.DataFrame({
    "代码": ["600519", "000001", "12", "300750", "688981"],
    "名称": ["贵州茅台", "平安银行", "坏代码", "宁德时代", "C"],
    "最新价": [1705.0, 10.1, 1.0, 200.0, 50.0],
    "涨跌幅": [0.3, -0.2, 0.0, 1.1, 0.0],
    "市盈率-动态": [25.0, 5.0, None, 30.0, 40.0],
    "市净率": [8.0, 0.6, None, 5.0, 3.0],
    "总市值": [2.1e12, 1.9e12, None, 9e11, 2e11],
    "换手率": [0.1, 0.2, None, 0.5, 0.3],
    "成交额": [1e8, 2e8, None, 3e8, 1e8],
    "60日涨跌幅": [None, None, None, None, None],
})


@pytest.fixture
def db(tmp_path, monkeypatch):
    monkeypatch.setenv("QI_DATA_DB", str(tmp_path / "qi_data.db"))   # 绝不碰已跟踪的 data/qi_data.db
    monkeypatch.setattr(SDL.QIDataDB, "_instance", None)
    inst = SDL.QIDataDB(str(tmp_path / "qi_data.db"))
    yield inst
    inst.close()


@pytest.fixture
def m(db):
    return db._market


def _raw(db, sql, params=()):
    c = sqlite3.connect(str(db._db_path))
    try:
        return c.execute(sql, params).fetchall()
    finally:
        c.close()


def _meta(db, table):
    rows = _raw(db, "SELECT row_count, source FROM data_meta WHERE table_name=?", (table,))
    return rows[0] if rows else None


# ------------------------------------------------------------------ stock_spot

def test_upsert_stock_spot_full_replace_with_cleaning(m, db):
    assert m.upsert_stock_spot(None) == 0 and m.upsert_stock_spot(pd.DataFrame()) == 0
    n = m.upsert_stock_spot(SPOT_CN, now="T1")
    # 清洗：坏代码 '12' 与单字名 'C' 被丢，剩 3 行
    assert n == 3 and sorted(m.get_stock_spot()["code"]) == ["000001", "300750", "600519"]
    assert _meta(db, "stock_spot") == (3, "akshare")
    assert _raw(db, "SELECT DISTINCT updated_at FROM stock_spot") == [("T1",)]
    # 全量替换：第二批完全覆盖
    assert m.upsert_stock_spot(SPOT_CN.iloc[[1]], now="T2") == 1
    assert m.get_stock_spot()["code"].tolist() == ["000001"] and _meta(db, "stock_spot")[0] == 1
    # 清洗后为空 → 0 且不动表
    assert m.upsert_stock_spot(SPOT_CN.iloc[[2]], now="T3") == 0
    assert m.get_stock_spot()["code"].tolist() == ["000001"]


def test_upsert_stock_spot_english_columns_and_nan_to_null(m, db):
    """英文源（Baostock / 直连 API）走非 strict 的按行 upsert：无 name 列不被过滤，缺失列为 NULL。
    strict 全量替换路径对无 name 的行会全部过滤（名称 ≥2 字规则）——与 legacy 一致，此处锁定。"""
    df = pd.DataFrame({"code": ["600519"], "close": [1705.0], "pctChg": [0.3], "turn": [0.1], "amount": [1e8], "total_mv": [2e12]})
    assert m.upsert_stock_spot(df, now="T") == 0 and m.get_stock_spot() is None       # strict：无 name → 清洗为空
    assert m.upsert_stock_spot_rows(df, now="T") == 1
    row = _raw(db, "SELECT name, latest_price, change_pct, pe_ttm, turnover_rate FROM stock_spot")
    assert row == [(None, 1705.0, 0.3, None, 0.1)]


def test_upsert_stock_spot_rows_incremental(m, db):
    m.upsert_stock_spot(SPOT_CN.iloc[[0, 1]], now="T1")
    # 增量：更新 600519、新增 300750，不删 000001；meta = COUNT(*)
    new = pd.DataFrame({"代码": ["600519", "300750"], "名称": ["贵州茅台", "宁德时代"], "最新价": [1800.0, 201.0]})
    assert m.upsert_stock_spot_rows(new, source="qveris", now="T2") == 2
    got = m.get_stock_spot().set_index("code")
    assert set(got.index) == {"000001", "300750", "600519"} and got.loc["600519", "latest_price"] == 1800.0
    assert _meta(db, "stock_spot") == (3, "qveris")
    assert m.upsert_stock_spot_rows(pd.DataFrame()) == 0


# ------------------------------------------------------------------ stock_history

def test_upsert_stock_history_mapping_coalesce_and_meta(m, db):
    cn = pd.DataFrame({"日期": ["2024-01-02", "2024-01-03"], "开盘": [1.0, 2.0], "收盘": [1.5, 2.5],
                       "最高": [1.6, None], "最低": [0.9, 2.0], "成交量": [100, 200], "成交额": [150.0, 500.0],
                       "涨跌幅": [50.0, 66.7], "换手率": [0.1, 0.2]})
    assert m.upsert_stock_history("600519", cn) == 2 and _meta(db, "stock_history")[0] == 2
    assert m.history_has_code("600519")
    # 英文列 + 同日期 upsert：新值为 NaN → COALESCE 保旧值
    en = pd.DataFrame({"date": ["2024-01-03"], "open": [2.1], "close": [None], "high": [2.6]})
    assert m.upsert_stock_history("600519", en) == 1
    rows = {r[1]: r for r in _raw(db, "SELECT code, date, open, close, high FROM stock_history")}
    assert rows["2024-01-03"][2] == 2.1 and rows["2024-01-03"][3] == 2.5 and rows["2024-01-03"][4] == 2.6
    assert _meta(db, "stock_history")[0] == 2                          # 表级 COUNT，不是单只行数
    assert m.upsert_stock_history("600519", pd.DataFrame()) == 0


# ------------------------------------------------------------------ northbound / sector / margin

def test_upsert_northbound_skips_existing_dates(m, db):
    df = pd.DataFrame({"日期": ["2024-01-02", "2024-01-03"], "当日净流入": [3.0, -0.5], "沪股通净流入": [1.0, -1.0], "深股通净流入": [2.0, 0.5]})
    assert m.upsert_northbound_flow(df) == 2 and _meta(db, "northbound_flow")[0] == 2
    df2 = pd.DataFrame({"date": ["2024-01-03", "2024-01-04"], "north_net": [9.0, 1.0], "sh_net": [0.0, 0.5], "sz_net": [0.0, 0.5]})
    assert m.upsert_northbound_flow(df2) == 1                        # 01-03 跳过，只追加 01-04
    assert _raw(db, "SELECT net_flow FROM northbound_flow WHERE date='2024-01-03'") == [(-0.5,)]
    assert _meta(db, "northbound_flow")[0] == 3
    assert m.upsert_northbound_flow(df2) == 0                        # 全部已存在


def test_upsert_sector_flow_replaces_today_only(m, db):
    c = sqlite3.connect(str(db._db_path)); c.execute("INSERT INTO sector_flow(date, sector_name, net_flow) VALUES ('2020-01-01','旧行业',1.0)"); c.commit(); c.close()
    df = pd.DataFrame({"板块名称": ["白酒", "银行", "  "], "涨跌幅": [1.0, -1.0, 0.0], "净流入": [5.0, -2.0, 0.0], "领涨股": ["茅台", "工行", None]})
    assert m.upsert_sector_flow(df, today="2024-01-03") == 2        # 空名被丢
    got = m.get_sector_flow()
    assert sorted(got["sector_name"]) == sorted(["白酒", "旧行业", "银行"])
    assert _meta(db, "sector_flow") == (3, "akshare")               # 旧行业 1 + 今日 2
    assert m.upsert_sector_flow(df, today="2024-01-03") == 2 and _meta(db, "sector_flow")[0] == 3   # 同日重跑不翻倍


def test_upsert_margin_trading_truncates_date_and_upserts(m, db):
    df = pd.DataFrame({"日期": ["2024-01-03 15:00:00", None], "融资买入额": [6.0, 1.0], "融资偿还额": [1.0, 1.0], "融资余额": [1e12, 1.0]})
    assert m.upsert_margin_trading(df) == 1                          # 空日期跳过
    assert _raw(db, "SELECT date, buy_amount FROM margin_trading") == [("2024-01-03", 6.0)]
    df2 = pd.DataFrame({"date": ["2024-01-03"], "buy_amount": [7.0], "sell_amount": [2.0], "balance": [2e12]})
    assert m.upsert_margin_trading(df2) == 1 and _meta(db, "margin_trading")[0] == 1
    assert _raw(db, "SELECT buy_amount, balance FROM margin_trading") == [(7.0, 2e12)]


# ------------------------------------------------------------------ fund_flow / concept / breadth / macro

def test_upsert_fund_flow(m, db):
    assert m.upsert_fund_flow(None) == 0
    assert m.upsert_fund_flow({"2024-01-02": {"main_flow": 1.0, "retail_flow": -1.0, "north_flow": 0.5},
                               "2024-01-03": {"main_flow": 2.0}}) == 2
    assert m.get_fund_flow()["2024-01-03"] == {"main_flow": 2.0, "retail_flow": None, "north_flow": None}
    assert m.upsert_fund_flow({"2024-01-03": {"main_flow": 9.0}}) == 1 and len(m.get_fund_flow()) == 2
    assert _meta(db, "fund_flow")[0] == 2


def test_upsert_concept_board_replaces_today(m, db):
    df = pd.DataFrame({"板块名称": ["AI", "光伏", ""], "涨跌幅": [3.0, -1.0, 0.0], "净流入": [1.0, -1.0, 0.0], "领涨股票": ["x", "y", ""]})
    assert m.upsert_concept_board(df, source="em", today="2024-01-03") == 2
    assert m.get_concept_board()["board_name"].tolist() == ["AI", "光伏"] and _meta(db, "concept_board") == (2, "em")
    assert m.upsert_concept_board(df, today="2024-01-03") == 2 and _meta(db, "concept_board")[0] == 2


def test_upsert_market_breadth_and_macro_snapshot(m, db):
    assert m.upsert_market_breadth({"up": 300, "down": 100, "flat": 50, "total": 450, "limit_up": 10, "limit_down": 2}, today="2024-01-03") == 1
    assert m.get_market_breadth()["up_count"] == 300 and _meta(db, "market_breadth") == (1, "computed")
    assert m.upsert_market_breadth({"up": 1}, today="2024-01-03") == 1 and m.get_market_breadth()["up_count"] == 1   # 同日覆盖
    assert m.upsert_macro_snapshot({"cpi": 0.2, "d": pd.Timestamp("2024-01-01")}, today="2024-01-03", now="T") == 1
    got = m.get_macro_snapshot()
    assert got["cpi"] == 0.2 and isinstance(got["d"], str) and _meta(db, "macro_snapshot") == (1, "akshare")


def test_upsert_macro_indices_both_formats_and_invalid(m, db):
    data = {"CPI": {"2024-01-02": 0.3, "2024-01-03": "bad", "2024-01-04": None}, "PMI": 49.1, "BAD": "x"}
    assert m.upsert_macro_indices(data, today="2024-01-03") == 2   # CPI 01-02 + PMI 当日；"bad"/None/"x" 跳过
    assert m.get_macro_indices() == {"CPI": {"2024-01-02": 0.3}, "PMI": {"2024-01-03": 49.1}}
    assert _meta(db, "macro_indices")[0] == 2
    assert m.upsert_macro_indices({}) == 0 and m.upsert_macro_indices({"X": "y"}) == 0


# ------------------------------------------------------------------ A6 原子性

def test_full_replace_rolls_back_atomically_on_failure(m, db, monkeypatch):
    # QI-DL-033：写路径由 to_sql 改为显式 INSERT，失败注入点改在事务内 INSERT 语句生成处
    from db.repo import market_data as md_mod

    m.upsert_sector_flow(pd.DataFrame({"板块名称": ["白酒"], "净流入": [1.0]}), today="2024-01-03")
    before = _raw(db, "SELECT date, sector_name, net_flow FROM sector_flow")
    boom = pd.DataFrame({"板块名称": ["白酒新"], "净流入": [1.0]})
    orig = md_mod.insert_into_sql

    def _fail_sector_insert(table, cols, is_pg, suffix=""):
        if table == "sector_flow":
            raise RuntimeError("disk full")
        return orig(table, cols, is_pg, suffix)

    with monkeypatch.context() as mp:
        mp.setattr(md_mod, "insert_into_sql", _fail_sector_insert)
        with pytest.raises(RuntimeError):
            m.upsert_sector_flow(boom, today="2024-01-03")
    # 表与 meta 都未变：没有留下"今日已 DELETE 而新行没写入"
    assert _raw(db, "SELECT date, sector_name, net_flow FROM sector_flow") == before
    assert _meta(db, "sector_flow")[0] == 1


# ------------------------------------------------------------------ 门面

def test_facade_delegates_all_writes(db, m):
    assert isinstance(m, MarketDataRepository) and m._engine is db._engine
    db.upsert_stock_spot(SPOT_CN.iloc[[0]])
    db.upsert_stock_spot_rows(SPOT_CN.iloc[[1]])
    db.upsert_stock_history("600519", pd.DataFrame({"date": ["2024-01-02"], "close": [1.0]}))
    db.upsert_northbound_flow(pd.DataFrame({"date": ["2024-01-02"], "north_net": [1.0]}))
    db.upsert_sector_flow(pd.DataFrame({"sector_name": ["白酒"], "net_flow": [1.0]}), )
    db.upsert_margin_trading(pd.DataFrame({"date": ["2024-01-02"], "buy_amount": [1.0]}))
    db.upsert_fund_flow({"2024-01-02": {"main_flow": 1.0}})
    db.upsert_concept_board(pd.DataFrame({"board_name": ["AI"], "net_flow": [1.0]}))
    db.upsert_market_breadth({"up": 1, "down": 1})
    db.upsert_macro_snapshot({"a": 1})
    db.upsert_macro_indices({"CPI": 1.0})
    for table in ("stock_spot", "stock_history", "northbound_flow", "sector_flow", "margin_trading",
                  "fund_flow", "concept_board", "market_breadth", "macro_snapshot", "macro_indices"):
        assert db.get_freshness(table)["row_count"] is not None, table
    assert db.get_freshness("stock_spot")["row_count"] == 2
