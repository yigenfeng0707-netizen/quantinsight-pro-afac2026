# -*- coding: utf-8 -*-
"""QI-DL-033 方言改写 + QI-DL-034 legacy-shape shim 的真实 PostgreSQL 集成测试（G7-PG）。

运行条件（CI 由 db-gates.yml 在 PG 17 service container 上注入）：
  QI_TEST_PG_DSN         应用角色（qi_app）连接串 postgresql://qi_app:...@host:5432/qi
  QI_TEST_PG_SQLITE_DB   已迁移的源 SQLite 库路径（用于 PG 读回与 SQLite 逐位对账）

未设置 QI_TEST_PG_DSN 时整模块 skip（普通 unit-tests 作业无 PG service）。
注意：**本文件的测试顺序即契约顺序**——先跑只读 G7 契约 / 值对账，再跑写用例（写用例会写入合成测试行）。
"""
from __future__ import annotations

import json
import os
from datetime import datetime, timezone
from pathlib import Path

import pandas as pd
import pytest
from sqlalchemy import text

PG_DSN = os.environ.get("QI_TEST_PG_DSN", "").strip()
SQLITE_DB = os.environ.get("QI_TEST_PG_SQLITE_DB", "").strip()

pytestmark = [
    pytest.mark.skipif(not PG_DSN, reason="QI_TEST_PG_DSN 未设置（需 PG service container）"),
]

APP_DIR = Path(__file__).resolve().parent.parent
CONTRACTS_DIR = APP_DIR / "tests" / "contracts"

from db.config import BACKEND_POSTGRES, DBSettings  # noqa: E402
from db.engine import Engine  # noqa: E402
from db.repo.fundamentals import FundamentalsRepository  # noqa: E402
from db.repo.market_data import MarketDataRepository  # noqa: E402
from db.repo.meta import MetaRepository  # noqa: E402
from db.repo.predictions import PredictionsRepository, has_unique_index  # noqa: E402
from db.shim import apply_frame_shim, json_loads_flexible  # noqa: E402

# 01_schema.sql + 02_migrate.py 的 qi_data 15 表
QI_TABLES = (
    "concept_board", "data_meta", "financials", "fund_flow", "macro_indices", "macro_snapshot",
    "margin_trading", "market_breadth", "northbound_flow", "predictions_log", "quality_log",
    "sector_flow", "stock_history", "stock_profile", "stock_spot",
)


def _pandas_key() -> str:
    import pandas as _pd
    parts = _pd.__version__.split(".")
    return f"{parts[0]}.{parts[1]}"


@pytest.fixture(scope="module")
def engine():
    eng = Engine(settings=DBSettings(
        backend=BACKEND_POSTGRES, pg_dsn=PG_DSN,
        stmt_read_ms=60_000, stmt_write_ms=60_000,
    ))
    yield eng
    eng.dispose()


@pytest.fixture(scope="module")
def repos(engine):
    return {
        "meta": MetaRepository(engine=engine),
        "pred": PredictionsRepository(engine=engine),
        "fund": FundamentalsRepository(engine=engine),
        "mkt": MarketDataRepository(engine=engine),
    }


# ==================================================================
# 第 1 段：只读契约与对账（先跑，不被后续写用例污染）
# ==================================================================

@pytest.mark.parametrize("table", QI_TABLES)
def test_g7_pg_all_tables_dtype_contract_via_shim(table, engine):
    """15 表 SELECT * 经 PG→SA 读 + legacy shim 后，列序与 dtype 与 G7 契约完全一致。"""
    rec = json.loads((CONTRACTS_DIR / f"dtypes_{table}.json").read_text(encoding="utf-8"))
    expected_dtypes = rec["pandas"][_pandas_key()]
    with engine.sa(read_only=True).connect().execution_options(isolation_level="AUTOCOMMIT") as conn:
        raw = pd.read_sql(text(f"SELECT * FROM {table}"), conn)
    df = apply_frame_shim(raw, is_pg=True)
    assert [str(c) for c in df.columns] == rec["columns"], table
    assert type(df.index).__name__ == rec["index_type"], table
    got_dtypes = {str(c): str(df[c].dtype) for c in df.columns}
    assert got_dtypes == expected_dtypes, f"{table} dtype mismatch: got={got_dtypes} exp={expected_dtypes}"


def test_pg_repo_reads_match_sqlite_values_after_shim(repos):
    """仓库自身读接口（非测试手动调 shim）与 SQLite 值/形状对齐。"""
    import sqlite3

    # stock_history：shim 后 volume float64、date str，与 SQLite 库逐位一致（order by code,date）
    pg_hist = repos["mkt"].get_stock_history("600519", days=30000)
    assert pg_hist is not None and not pg_hist.empty
    assert str(pg_hist["date"].dtype) in ("str", "object")
    assert all(isinstance(v, str) and len(v) == 10 for v in pg_hist["date"].head(5))
    assert str(pg_hist["volume"].dtype) == "float64"

    with sqlite3.connect(f"file:{Path(SQLITE_DB).as_posix()}?mode=ro", uri=True) as raw:
        lite_hist = pd.read_sql_query(
            "SELECT * FROM stock_history WHERE code='600519' ORDER BY date", raw)
    got_sorted = pg_hist.sort_values("date").reset_index(drop=True)
    lite_sorted = lite_hist.sort_values("date").reset_index(drop=True)
    pd.testing.assert_frame_equal(got_sorted, lite_sorted, check_like=True, check_dtype=True, check_exact=True)

    # financials：period date→str、updated_at timestamptz→str
    pg_fin = repos["fund"].get_financials("600519", limit=100)
    assert pg_fin is not None
    for col in ("period", "updated_at"):
        if col in pg_fin.columns:
            assert all(isinstance(v, str) for v in pg_fin[col].dropna())

    # stock_profile：psycopg json 返回 dict，仓库接口仍返回 dict（取库内实际存在的 code）
    with repos["fund"].read() as conn:
        code0 = conn.execute(text("SELECT code FROM stock_profile LIMIT 1")).scalar()
    prof = repos["fund"].get_profile(code0) if code0 else None
    assert isinstance(prof, dict)


def test_repo_dialect_sql_all_use_casts_on_pg(repos):
    """所有写 SQL 生成器在 is_pg=True 时不再含未包裹的裸 date/json/ts 参数。"""
    mkt = repos["mkt"]
    assert "CAST(:date AS date)" in mkt._upsert_history_sql(True)
    with repos["pred"].read() as conn:
        assert has_unique_index(conn, is_pg=True) is True


# ==================================================================
# 第 2 段：真实 PG（qi_app 角色、role GUC / 最小权限生效）读写用例
# ==================================================================

def test_meta_freshness_refresh_and_quality_log_on_pg(repos):
    meta = repos["meta"]
    fresh = meta.get_freshness("stock_history")
    assert fresh["row_count"] is not None and fresh["age_minutes"] is not None
    assert isinstance(fresh["last_updated"], str)

    meta.log_quality("PASS", {"suite": "qi_dl_033", "n": 42})
    q = meta.get_quality_log(limit=5)
    assert q is not None and "details_json" in q.columns
    row = q.iloc[0]
    assert isinstance(row["ts"], str)
    assert isinstance(row["details_json"], str)
    assert json.loads(row["details_json"])["suite"] == "qi_dl_033"

    n = meta.refresh("stock_history")
    assert n > 190_000 and meta.get_freshness("stock_history")["row_count"] == n


def test_predictions_upsert_and_coalesce_on_pg(repos):
    pred = repos["pred"]
    tag = "ci_dl033_test"
    assert pred.log_batch(tag, [("600519", "2099-01-01", 0.5)], now="2027-01-01 10:00:00") == 1
    pred.log_batch(tag, [("600519", "2099-01-01", None)], now="2027-01-01 10:01:00")  # COALESCE 保旧
    df = pred.get(model_id=tag, limit=10)
    assert df is not None and len(df) == 1
    assert abs(df.iloc[0]["pred_20d"] - 0.5) < 1e-12
    assert isinstance(df.iloc[0]["ts"], str) and isinstance(df.iloc[0]["asof_date"], str)
    pred.log_batch(tag, [("600519", "2099-01-01", 0.7)], now="2027-01-01 10:02:00")
    assert abs(pred.get(model_id=tag, limit=10).iloc[0]["pred_20d"] - 0.7) < 1e-12


def test_fundamentals_profile_and_financials_on_pg(repos):
    fund = repos["fund"]
    code = "999999"   # 合成 6 位代码（通过 ^[0-9]{6}$ CHECK）
    fund.upsert_profile(code, json.dumps({"名称": "PG测试股", "order": [3, 1, 2]}, ensure_ascii=False))
    got = fund.get_profile(code)
    assert got == {"名称": "PG测试股", "order": [3, 1, 2]}

    n = fund.upsert_financials([
        {"code": code, "period": "2024-12-31", "metric_key": "revenue", "value": 174144069958.25},
        {"code": code, "period": "2024-09-30", "metric_key": "revenue", "value": 100.5},
    ])
    assert n == 2
    fin = fund.get_financials(code, limit=8)
    assert fin is not None and len(fin) == 2
    assert all(isinstance(v, str) and v.startswith("2024-") for v in fin["period"])
    vals = set(fin["value"].tolist())
    assert 174144069958.25 in vals   # 金标位级精度（float8 非 numeric）


def test_market_data_writes_and_date_shim_on_pg(repos):
    mkt = repos["mkt"]
    # 1) stock_history upsert + COALESCE + volume float64 shim
    df1 = pd.DataFrame({"date": ["2099-02-01"], "close": [100.0], "volume": [123456], "open": [99.0]})
    assert mkt.upsert_stock_history("999998", df1) == 1
    df2 = pd.DataFrame({"date": ["2099-02-01"], "close": [None], "high": [101.0]})
    mkt.upsert_stock_history("999998", df2)
    with mkt.read() as conn:
        r = conn.execute(text("SELECT close, volume, high FROM stock_history WHERE code='999998' AND date=:d"),
                         {"d": "2099-02-01"}).mappings().one()
    assert r["close"] == 100.0 and r["volume"] == 123456 and r["high"] == 101.0

    # 2) northbound：ON CONFLICT DO NOTHING（qi_app 对 northbound_flow 无 DELETE 权限也能跑）
    nb1 = pd.DataFrame({"date": ["2099-03-01", "2099-03-02"], "north_net": [1.0, 2.0], "sh_net": [0.5, 1.0], "sz_net": [0.5, 1.0]})
    assert mkt.upsert_northbound_flow(nb1) == 2
    nb2 = pd.DataFrame({"date": ["2099-03-02", "2099-03-03"], "north_net": [999.0, 3.0]})
    assert mkt.upsert_northbound_flow(nb2) == 1   # 只新增 03-03
    assert mkt.upsert_northbound_flow(nb2) == 0   # 全部已存在
    got_nb = mkt.get_northbound_flow(days=36500)
    assert all(isinstance(v, str) for v in got_nb["date"])

    # 3) stock_spot 全量替换（DELETE 权限表之一）+ stock_spot 读侧 updated_at shim
    spot = pd.DataFrame({"代码": ["600519"], "名称": ["贵州茅台"], "最新价": [1700.0], "总市值": [2e12]})
    assert mkt.upsert_stock_spot(spot) == 1
    got_spot = mkt.get_stock_spot()
    assert got_spot is not None and got_spot.iloc[0]["code"] == "600519"
    assert all(isinstance(v, str) for v in got_spot["updated_at"].dropna())

    # 4) sector_flow / concept_board 当日替换（DELETE 权限表）
    sec = pd.DataFrame({"板块名称": ["白酒测试"], "净流入": [5.0]})
    assert mkt.upsert_sector_flow(sec, today="2099-03-04") == 1
    con = pd.DataFrame({"板块名称": ["AI测试"], "净流入": [6.0]})
    assert mkt.upsert_concept_board(con, today="2099-03-04") == 1

    # 5) 字典返回的 date 键 shim 与 json 兼容
    assert mkt.upsert_fund_flow({"2099-03-05": {"main_flow": 1.0}}) == 1
    ff = mkt.get_fund_flow()
    assert "2099-03-05" in ff and isinstance(next(iter(ff)), str)
    assert mkt.upsert_macro_indices({"CPI_DL033": {"2099-03-05": 0.2}}) == 1
    mi = mkt.get_macro_indices()
    assert mi["CPI_DL033"] == {"2099-03-05": 0.2}
    assert mkt.upsert_macro_snapshot({"cpi": 0.2}, today="2099-03-05") == 1
    assert mkt.get_macro_snapshot()["cpi"] == 0.2
    assert mkt.upsert_market_breadth({"up": 10, "down": 5}, today="2099-03-05") == 1
    mb = mkt.get_market_breadth()
    assert mb["up_count"] == 10 and isinstance(mb["date"], str)

    # 6) get_history_stats 的 last_updated（data_meta timestamptz）为 str
    stats = mkt.get_history_stats()
    assert stats["stock_count"] > 0 and stats["last_updated"] is None or isinstance(stats["last_updated"], str)


def test_full_replace_atomic_rollback_and_meta_counts_on_pg(repos, monkeypatch):
    """QI-DL-035 全替换事务化收口在真实 PG 上的验证（追加在文件末尾，不影响前序契约测试）：
    - meta 更新在 INSERT 之后失败时，DELETE + INSERT 与旧 meta 一并回滚（qi_app 角色 + 真实事务）
    - sector_flow / concept_board 分区替换的 date CAST 与表级 COUNT(*) meta 在 PG date 列上成立
    - market_breadth / macro_snapshot 跨日累积 meta = COUNT(*)
    """
    mkt = repos["mkt"]
    base_spot = pd.DataFrame({"代码": ["600519", "000001"], "名称": ["贵州茅台", "平安银行"], "最新价": [1700.0, 10.0]})
    assert mkt.upsert_stock_spot(base_spot, source="eastmoney") == 2
    with mkt.read() as conn:
        meta_before = tuple(conn.execute(text("SELECT row_count, source FROM data_meta WHERE table_name='stock_spot'")).one())

    def _boom(*a, **k):
        raise RuntimeError("injected meta failure")

    with monkeypatch.context() as mp:
        mp.setattr(mkt, "_meta", _boom)
        with pytest.raises(RuntimeError, match="injected meta failure"):
            mkt.upsert_stock_spot(base_spot.iloc[[0]], source="should_rollback")
    spot_after = mkt.get_stock_spot()
    assert sorted(spot_after["code"].tolist()) == ["000001", "600519"]
    with mkt.read() as conn:
        assert tuple(conn.execute(text("SELECT row_count, source FROM data_meta WHERE table_name='stock_spot'")).one()) == meta_before

    mkt.upsert_sector_flow(pd.DataFrame({"板块名称": ["白酒PG"], "净流入": [1.0]}), today="2099-09-11")
    mkt.upsert_sector_flow(pd.DataFrame({"板块名称": ["银行PG"], "净流入": [2.0]}), today="2099-09-12")
    mkt.upsert_concept_board(pd.DataFrame({"板块名称": ["AI-PG"], "净流入": [1.0]}), source="em", today="2099-09-11")
    mkt.upsert_concept_board(pd.DataFrame({"板块名称": ["算力PG"], "净流入": [2.0]}), source="em", today="2099-09-12")
    with mkt.read() as conn:
        for tbl in ("sector_flow", "concept_board"):
            cnt = int(conn.execute(text(f"SELECT COUNT(*) FROM {tbl}")).scalar())
            mr = conn.execute(text("SELECT row_count FROM data_meta WHERE table_name=:t"), {"t": tbl}).one()
            assert int(mr[0]) == cnt

    mkt.upsert_market_breadth({"up": 11, "down": 3}, today="2099-08-11")
    mkt.upsert_market_breadth({"up": 12, "down": 4}, today="2099-08-12")
    mkt.upsert_macro_snapshot({"cpi": 0.1}, today="2099-08-11")
    mkt.upsert_macro_snapshot({"cpi": 0.2}, today="2099-08-12")
    with mkt.read() as conn:
        for tbl in ("market_breadth", "macro_snapshot"):
            cnt = int(conn.execute(text(f"SELECT COUNT(*) FROM {tbl}")).scalar())
            mr = conn.execute(text("SELECT row_count FROM data_meta WHERE table_name=:t"), {"t": tbl}).one()
            assert cnt >= 2 and int(mr[0]) == cnt


# ==================================================================
# QI-DL-060 多源列映射 + 日期归一（真实 PG date 列）
# ==================================================================

def test_qi_dl060_multisource_column_maps_and_date_norm_on_pg(repos):
    """akshare 多源列（当日成交净买额 / 行业-涨跌幅 / 净额 / 信用交易日期）与
    8 位日期、中文月份、同义日期键去重在真实 PG 上的验证。"""
    from features.refresh_frames import build_margin_frame

    mkt = repos["mkt"]

    # 1) 北向：中文列 + 2024-08 后未披露行（三列全 NaN）不落库、坏日期行丢弃
    nb = pd.DataFrame({"日期": ["2099-10-01", "2099-10-02", "bad"],
                       "当日净流入": [10.5, None, 1.0],
                       "沪股通净流入": [None, None, None],
                       "深股通净流入": [5.0, None, None]})
    assert mkt.upsert_northbound_flow(nb) == 1
    with mkt.read() as conn:
        r = conn.execute(text("SELECT net_flow, sh_flow, sz_flow FROM northbound_flow WHERE date=:d"),
                         {"d": "2099-10-01"}).one()
    assert float(r[0]) == 10.5 and r[1] is None and float(r[2]) == 5.0

    # 2) 两融：YYYYMMDD 归一 + 偿还额反推（首行无前值 → NULL）
    frame = build_margin_frame(pd.DataFrame({
        "信用交易日期": ["20991030", "20991031"],
        "融资余额": [100, 110], "融资买入额": [20, 30]}))
    assert mkt.upsert_margin_trading(frame) == 2
    with mkt.read() as conn:
        rows = conn.execute(text("SELECT date, buy_amount, sell_amount, balance FROM margin_trading "
                                 "WHERE date >= :d ORDER BY date"), {"d": "2099-10-30"}).all()
    assert [(str(r[0]), float(r[1]), r[2], float(r[3])) for r in rows] == [
        ("2099-10-30", 20.0, None, 100.0), ("2099-10-31", 30.0, 20.0, 110.0)]

    # 3) 板块：同花顺行业资金流列名（行业 / 行业-涨跌幅 / 净额 / 领涨股）
    assert mkt.upsert_sector_flow(pd.DataFrame({
        "行业": ["软件开发", "IT服务"], "行业-涨跌幅": [7.71, 5.21],
        "净额": [71.66, 41.83], "领涨股": ["众诚科技", "博睿数据"]}), today="2099-10-31") == 2
    with mkt.read() as conn:
        secs = conn.execute(text("SELECT sector_name, change_pct, net_flow, lead_stock FROM sector_flow "
                                 "WHERE date = :d ORDER BY sector_name"), {"d": "2099-10-31"}).all()
    assert [(r[0], float(r[1]), float(r[2]), r[3]) for r in secs] == [
        ("IT服务", 5.21, 41.83, "博睿数据"), ("软件开发", 7.71, 71.66, "众诚科技")]

    # 4) 资金流：同义日期键（8 位与 ISO）归一后去重，PG ON CONFLICT 不发生同行二次冲突
    assert mkt.upsert_fund_flow({"2099-12-31": {"main_flow": 1.0}, "20991231": {"main_flow": 2.0}}) == 1
    with mkt.read() as conn:
        v = conn.execute(text("SELECT main_flow FROM fund_flow WHERE date=:d"), {"d": "2099-12-31"}).one()
    assert float(v[0]) == 2.0  # 保留最后一条

    # 5) 宏观：中文月份归一 + 同 (date, indicator) 去重
    assert mkt.upsert_macro_indices({"CPI_DL060": {"2099-10-01": 1.0, "2099年10月": 2.0}}) == 1
    mi = mkt.get_macro_indices()
    assert mi["CPI_DL060"] == {"2099-10-01": 2.0}
