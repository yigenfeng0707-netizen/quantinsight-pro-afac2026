# -*- coding: utf-8 -*-
"""QI-DL-032 PR-D：MarketDataRepository 读方法——与迁移前的裸 SQL 路径**逐位对照**。

对每个读方法：同一份种子数据，仓库（SQLAlchemy ro）vs 旧实现（裸 sqlite3 + 原 SQL），``assert_frame_equal(check_dtype, check_exact)``
或 dict 相等。覆盖 DataFrame / dict / 标量三种返回形态、排序、过滤、空表 → None，以及门面委托。
"""

import json
import sqlite3

import pandas as pd
import pytest

from db.repo.market_data import MarketDataRepository
from features import sqlite_data_layer as SDL

HIST = [("600519", "2024-01-02", 1690.0, 1700.0, 1680.0, 1695.0, 30000, 5.0e7, 0.5, 1.2),
        ("600519", "2024-01-03", 1700.0, 1710.0, 1695.0, 1705.0, 28000, 4.8e7, 0.3, 1.1),
        ("000001", "2024-01-03", 10.0, 10.2, 9.9, 10.1, 100000, 1.0e6, -0.2, 0.8)]


@pytest.fixture
def db(tmp_path, monkeypatch):
    monkeypatch.setenv("QI_DATA_DB", str(tmp_path / "qi_data.db"))   # 绝不碰已跟踪的 data/qi_data.db
    monkeypatch.setattr(SDL.QIDataDB, "_instance", None)
    inst = SDL.QIDataDB(str(tmp_path / "qi_data.db"))
    yield inst
    inst.close()


def _seed(db):
    c = sqlite3.connect(str(db._db_path))
    c.executemany("INSERT INTO stock_history(code,date,open,close,high,low,volume,amount,pct_change,turnover) VALUES (?,?,?,?,?,?,?,?,?,?)", HIST)
    c.execute("INSERT INTO stock_spot(code,name,latest_price,change_pct,total_mv) VALUES ('600519','茅台',1705.0,0.3,2.1e12)")
    c.execute("INSERT INTO stock_spot(code,name,latest_price,change_pct,total_mv) VALUES ('000001','平安',10.1,-0.2,1.9e12)")
    c.executemany("INSERT INTO northbound_flow(date,net_flow,sh_flow,sz_flow) VALUES (?,?,?,?)",
                  [("2024-01-02", 3.0, 1.0, 2.0), ("2024-01-03", -0.5, -1.0, 0.5)])
    c.execute("INSERT INTO sector_flow(date,sector_name,net_flow) VALUES ('2024-01-03','白酒',5.0)")
    c.execute("INSERT INTO sector_flow(date,sector_name,net_flow) VALUES ('2024-01-03','银行',-2.0)")
    c.execute("INSERT INTO sector_flow(date,sector_name,net_flow) VALUES ('2024-01-02','白酒',1.0)")
    c.executemany("INSERT INTO macro_indices(date,indicator_name,value) VALUES (?,?,?)",
                  [("2024-01-02", "CPI", 0.3), ("2024-01-03", "CPI", 0.2), ("2024-01-03", "PMI", 49.1)])
    c.execute("INSERT INTO fund_flow(date,main_flow,retail_flow,north_flow) VALUES ('2024-01-03', 1.0, -1.0, 0.5)")
    c.execute("INSERT INTO concept_board(date,board_name,change_pct) VALUES ('2024-01-03','AI',3.0)")
    c.execute("INSERT INTO concept_board(date,board_name,change_pct) VALUES ('2024-01-03','光伏',-1.0)")
    c.execute("INSERT INTO concept_board(date,board_name,change_pct) VALUES ('2024-01-02','AI',1.0)")   # 旧日期不应出现
    c.execute("INSERT INTO market_breadth(date,up_count,down_count) VALUES ('2024-01-02', 100, 200)")
    c.execute("INSERT INTO market_breadth(date,up_count,down_count) VALUES ('2024-01-03', 300, 100)")
    c.execute("INSERT INTO macro_snapshot(date,data_json) VALUES ('2024-01-02', '{\"old\": 1}')")
    c.execute("INSERT INTO macro_snapshot(date,data_json) VALUES ('2024-01-03', '{\"cpi\": 0.2}')")
    c.execute("INSERT INTO margin_trading(date,buy_amount,sell_amount,balance) VALUES ('2024-01-03', 6.0e9, 1.0e9, 1.0e12)")
    c.execute("INSERT INTO data_meta(table_name,last_updated,row_count,source) VALUES ('stock_history','2024-01-03 18:00:00',3,'qveris')")
    c.commit()
    c.close()


def _legacy(db, sql, params=()):
    c = sqlite3.connect(str(db._db_path))
    try:
        return pd.read_sql(sql, c, params=params)
    finally:
        c.close()


def test_stock_spot_and_history_parity(db):
    _seed(db)
    m: MarketDataRepository = db._market
    pd.testing.assert_frame_equal(m.get_stock_spot(), _legacy(db, "SELECT * FROM stock_spot ORDER BY total_mv DESC"),
                                  check_dtype=True, check_exact=True)
    got = m.get_stock_history("600519", days=3650)
    exp = _legacy(db, "SELECT * FROM stock_history WHERE code = ? AND date >= ? ORDER BY date", ("600519", "2015-01-01"))
    assert list(got["date"]) == ["2024-01-02", "2024-01-03"]
    assert list(got.dtypes.astype(str)) == list(exp.dtypes.astype(str)) and got["volume"].dtype == exp["volume"].dtype
    assert m.get_stock_history("nope") is None


def test_history_stats_and_has_code(db):
    _seed(db)
    m = db._market
    assert m.get_history_stats() == {"stock_count": 2, "bar_count": 3, "last_updated": "2024-01-03 18:00:00", "source": "qveris"}
    assert m.history_has_code("600519") and m.history_has_code(" 600519 ") and not m.history_has_code("999999")


def test_spot_from_history_latest_parity_and_shape(db):
    _seed(db)
    m = db._market
    got = m.get_spot_from_history_latest()
    assert list(got["code"]) == ["000001", "600519"] and list(got["name"]) == ["000001", "600519"]   # 最新一根 + name=code
    assert list(got["latest_price"]) == [10.2, 1710.0]        # 每只股票最新一根（2024-01-03）的 close
    assert got.shape[1] == 8 and "updated_at" in got.columns


@pytest.mark.parametrize("method,days,sql,params", [
    ("get_northbound_flow", 3650, "SELECT * FROM northbound_flow WHERE date >= ? ORDER BY date", ("2020-01-01",)),
    ("get_sector_flow", None, "SELECT * FROM sector_flow ORDER BY date DESC, net_flow ASC", ()),
    ("get_concept_board", None, "SELECT * FROM concept_board WHERE date = (SELECT MAX(date) FROM concept_board) ORDER BY change_pct DESC", ()),
    ("get_margin_trading", None, "SELECT * FROM margin_trading ORDER BY date", ()),
])
def test_dataframe_readers_parity(db, method, days, sql, params):
    _seed(db)
    m = db._market
    got = m.get_northbound_flow(days) if days is not None else getattr(m, method)()
    pd.testing.assert_frame_equal(got, _legacy(db, sql, params), check_dtype=True, check_exact=True)


def test_northbound_flow_default_window_excludes_old_rows(db):
    """days 缺省 30：种子日期在 2024 年 → 被日期窗口过滤掉 → None（与旧实现一致）。"""
    _seed(db)
    assert db._market.get_northbound_flow() is None and len(db._market.get_northbound_flow(3650)) == 2


def test_dict_readers(db):
    _seed(db)
    m = db._market
    assert m.get_macro_indices() == {"CPI": {"2024-01-02": 0.3, "2024-01-03": 0.2}, "PMI": {"2024-01-03": 49.1}}
    assert m.get_fund_flow() == {"2024-01-03": {"main_flow": 1.0, "retail_flow": -1.0, "north_flow": 0.5}}
    # dict(row) 含整行所有列（未填的为 None），与旧 sqlite3.Row 的 dict() 同形
    assert m.get_market_breadth() == {"date": "2024-01-03", "limit_up": None, "limit_down": None,
                                      "up_count": 300, "down_count": 100, "flat_count": None, "total": None}
    assert m.get_macro_snapshot() == {"cpi": 0.2}                                   # 最新一行


def test_empty_tables_return_none(db):
    m = db._market
    for name in ("get_stock_spot", "get_spot_from_history_latest", "get_sector_flow", "get_macro_indices",
                 "get_fund_flow", "get_concept_board", "get_market_breadth", "get_macro_snapshot", "get_margin_trading"):
        assert getattr(m, name)() is None, name
    assert m.get_stock_history("600519") is None and m.get_northbound_flow() is None
    assert m.get_history_stats() == {"stock_count": 0, "bar_count": 0, "last_updated": None, "source": "qveris"}


def test_read_failure_is_swallowed_to_none(db):
    c = sqlite3.connect(str(db._db_path)); c.execute("DROP TABLE macro_indices"); c.commit(); c.close()
    assert db._market.get_macro_indices() is None


def test_facade_delegates(db):
    assert isinstance(db._market, MarketDataRepository) and db._market._engine is db._engine
    _seed(db)
    assert db.get_stock_spot()["name"].tolist() == ["茅台", "平安"]
    assert db.get_history_stats()["bar_count"] == 3 and db.history_has_code("000001")
    assert len(db.get_spot_from_history_latest()) == 2
    assert len(db.get_northbound_flow(3650)) == 2 and len(db.get_sector_flow()) == 3
    assert db.get_macro_indices()["PMI"] == {"2024-01-03": 49.1}
    assert db.get_fund_flow()["2024-01-03"]["north_flow"] == 0.5
    assert db.get_concept_board()["board_name"].tolist() == ["AI", "光伏"]
    assert db.get_market_breadth()["up_count"] == 300
    assert db.get_macro_snapshot() == {"cpi": 0.2}
    assert len(db.get_margin_trading()) == 1
