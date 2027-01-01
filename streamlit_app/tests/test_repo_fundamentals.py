# -*- coding: utf-8 -*-
"""QI-DL-032 PR-C：FundamentalsRepository（stock_profile + financials）

覆盖:
1. stock_profile：upsert_profile ↔ get_profile 往返、覆盖更新、坏 JSON → None、写失败抛出
2. financials：upsert_financials 幂等（主键冲突覆盖、unit/source 缺省值与历史一致）、get_financials
   按 metric_key 过滤（IN 命名参数）/ 每指标最近 N 期 / 倒序 / 空 → None
3. SA 路径 read_sql 与裸连接 dtype / 值逐位一致（financials 为 G7 契约表之一）
4. QIDataDB 门面委托；金标路径：茅台 2024 营收读回的存储位与写入时逐位相同
"""

import json
import sqlite3

import pandas as pd
import pytest
from sqlalchemy import text

from db.repo.fundamentals import FundamentalsRepository, financials_params
from features import sqlite_data_layer as SDL

MAOTAI = "600519"
FIN_ROWS = [
    {"code": MAOTAI, "period": "2023-12-31", "metric_key": "revenue", "value": 147673000000.0},
    {"code": MAOTAI, "period": "2024-03-31", "metric_key": "revenue", "value": 45986000000.0},
    {"code": MAOTAI, "period": "2024-06-30", "metric_key": "revenue", "value": 82229000000.0},
    {"code": MAOTAI, "period": "2024-06-30", "metric_key": "net_profit_parent", "value": 41746000000.0, "unit": "元", "source": "x"},
]


@pytest.fixture
def db(tmp_path, monkeypatch):
    monkeypatch.setenv("QI_DATA_DB", str(tmp_path / "qi_data.db"))   # 绝不碰已跟踪的 data/qi_data.db
    monkeypatch.setattr(SDL.QIDataDB, "_instance", None)
    inst = SDL.QIDataDB(str(tmp_path / "qi_data.db"))
    yield inst
    inst.close()


@pytest.fixture
def fund(db):
    return db._fundamentals


def _raw(db, sql, params=()):
    c = sqlite3.connect(str(db._db_path))
    try:
        return c.execute(sql, params).fetchall()
    finally:
        c.close()


# ------------------------------------------------------------------ stock_profile

def test_profile_roundtrip_overwrite_and_bad_json(fund, db):
    assert fund.get_profile(MAOTAI) is None
    fund.upsert_profile(MAOTAI, json.dumps({"name": "贵州茅台", "industry": "白酒"}), now="2027-01-01 10:00:00")
    assert fund.get_profile(MAOTAI) == {"name": "贵州茅台", "industry": "白酒"}
    fund.upsert_profile(MAOTAI, json.dumps({"name": "贵州茅台", "industry": "白酒", "pe": 25.0}), now="2027-01-01 10:00:01")
    assert fund.get_profile(MAOTAI)["pe"] == 25.0
    assert len(_raw(db, "SELECT code FROM stock_profile")) == 1            # 覆盖而非追加
    assert _raw(db, "SELECT updated_at FROM stock_profile") == [("2027-01-01 10:00:01",)]
    # 坏 JSON / 缺列 → None 而不是抛出
    c = sqlite3.connect(str(db._db_path))
    c.execute("INSERT INTO stock_profile(code, data_json, updated_at) VALUES ('bad', '{not json', 'x')")
    c.commit()
    c.close()
    assert fund.get_profile("bad") is None
    assert fund.get_profile("nope") is None


def test_profile_upsert_failure_raises(fund, db, caplog):
    c = sqlite3.connect(str(db._db_path))
    c.execute("DROP TABLE stock_profile")
    c.commit()
    c.close()
    with pytest.raises(Exception):
        fund.upsert_profile(MAOTAI, "{}")


# ------------------------------------------------------------------ financials

def test_financials_roundtrip_filter_limit_and_defaults(fund, db):
    assert fund.get_financials(MAOTAI) is None
    assert fund.upsert_financials(FIN_ROWS, now="2027-01-01 10:00:00") == 4
    # 缺省 unit / source 与历史一致
    assert _raw(db, "SELECT DISTINCT unit, source FROM financials WHERE metric_key='revenue'") == [("元", "akshare.stock_financial_abstract")]
    assert _raw(db, "SELECT unit, source FROM financials WHERE metric_key='net_profit_parent'") == [("元", "x")]
    got = fund.get_financials(MAOTAI)
    assert list(got["metric_key"].unique()) == ["net_profit_parent", "revenue"]          # ORDER BY metric_key
    assert got.query("metric_key == 'revenue'")["period"].tolist() == ["2024-06-30", "2024-03-31", "2023-12-31"]  # 倒序
    # metric_keys 过滤（IN 命名参数）
    only = fund.get_financials(MAOTAI, metric_keys=["revenue"])
    assert set(only["metric_key"]) == {"revenue"} and len(only) == 3
    assert fund.get_financials(MAOTAI, metric_keys=["nope"]) is None
    # 每指标最近 N 期
    assert len(fund.get_financials(MAOTAI, limit=1)) == 2
    assert fund.get_financials("000001") is None


def test_financials_upsert_overwrites_on_pk_conflict(fund, db):
    fund.upsert_financials(FIN_ROWS)
    fund.upsert_financials([{"code": MAOTAI, "period": "2024-06-30", "metric_key": "revenue", "value": 1.0}], now="2027-01-01 11:00:00")
    rows = _raw(db, "SELECT value, updated_at FROM financials WHERE period='2024-06-30' AND metric_key='revenue'")
    assert rows == [(1.0, "2027-01-01 11:00:00")] and _raw(db, "SELECT count(*) FROM financials") == [(4,)]   # financials 主键是复合键，无 id 列
    assert fund.upsert_financials([]) == 0


def test_financials_upsert_failure_raises(fund, db):
    with pytest.raises(KeyError):
        fund.upsert_financials([{"code": "x"}])              # 缺 period / metric_key：参数装配即失败，不写半行
    assert _raw(db, "SELECT count(*) FROM financials") == [(0,)]

def test_financials_params_defaults():
    out = financials_params([{"code": "c", "period": "p", "metric_key": "k", "value": 1.5}], now="T")
    assert out == [{"code": "c", "period": "p", "metric_key": "k", "value": 1.5,
                    "unit": "元", "source": "akshare.stock_financial_abstract", "updated_at": "T"}]


def test_financials_get_dtype_parity_sa_vs_raw(fund, db):
    # 金标数字（茅台 2024 营收，G7 锁的断言来源）经仓库写入后逐位读回、格式化不变
    maotai_2024 = 174144069958.25
    fund.upsert_financials([{"code": MAOTAI, "period": "2024-12-31", "metric_key": "revenue", "value": maotai_2024}])
    c = sqlite3.connect(str(db._db_path))
    expected = pd.read_sql("SELECT * FROM financials ORDER BY metric_key, period DESC", c)
    c.close()
    pd.testing.assert_frame_equal(fund.get_financials(MAOTAI), expected, check_dtype=True, check_exact=True)
    assert fund.get_financials(MAOTAI)["value"].iloc[0] == maotai_2024
    assert f"{fund.get_financials(MAOTAI)['value'].iloc[0]:,.2f}" == "174,144,069,958.25"


def test_facade_delegates(db, fund):
    assert isinstance(fund, FundamentalsRepository) and fund._engine is db._engine
    db.upsert_stock_profile(MAOTAI, json.dumps({"a": 1}))
    assert db.get_stock_profile(MAOTAI) == {"a": 1}
    db.upsert_financials(FIN_ROWS)
    assert len(db.get_financials(MAOTAI, metric_keys=["revenue"], limit=2)) == 2
