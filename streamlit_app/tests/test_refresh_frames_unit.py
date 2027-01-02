# -*- coding: utf-8 -*-
"""QI-DL-060 空表落库 + 调度器：多源帧构造 / 调度时点 / refresh_all 汇总与顺序（全部不触网）。

覆盖 2027-01-02 本机实测发现的数据源坑：
- akshare 两融日期是 ``YYYYMMDD`` 8 位、宏观是 ``2008年12月份``，PG date 列不接受；
- ``stock_market_fund_flow`` 前 5 列是指数价格/涨跌幅，必须按列名取，不能 iloc 按位置取；
- ``stock_hsgt_hist_em`` 2024-08-19 后净买额未披露（NaN），不得写成 0。
"""
from __future__ import annotations

import datetime as dt
import json
import sys
import types

import pandas as pd
import pytest
from sqlalchemy import text

import refresh_data as R
import features.refresh_frames as RF
from db.repo.market_data import norm_date_str
from features import sqlite_data_layer as SDL
from features.extended_data_sources import FetchResult


@pytest.fixture
def db(tmp_path, monkeypatch):
    monkeypatch.setenv("QI_DATA_DB", str(tmp_path / "qi_data.db"))
    monkeypatch.setattr(SDL.QIDataDB, "_instance", None)
    inst = SDL.QIDataDB(str(tmp_path / "qi_data.db"))
    yield inst
    inst.close()


def _count(db, table: str) -> int:
    with db._market.read() as conn:
        return int(conn.execute(text(f"SELECT COUNT(*) FROM {table}")).scalar())


def _meta(db, table: str):
    with db._market.read() as conn:
        row = conn.execute(text("SELECT row_count, source, last_updated FROM data_meta WHERE table_name=:t"),
                           {"t": table}).one()
    return row[0], row[1], row[2]


# ==================================================================
# 1. 日期归一
# ==================================================================

@pytest.mark.parametrize("raw,expected", [
    ("20261231", "2026-12-31"),
    ("2026-12-31", "2026-12-31"),
    ("2024-01-03 15:00:00", "2024-01-03"),
    ("2024/1/3", "2024-01-03"),
    ("2008年12月份", "2008-12-01"),
    ("2024-01", "2024-01-01"),
    (dt.datetime(2024, 1, 3, 15, 0), "2024-01-03"),
    (None, None),
    ("", None),
    ("nan", None),
    ("bad", None),
    (float("nan"), None),
])
def test_norm_date_str_multisource(raw, expected):
    assert norm_date_str(raw) == expected


# ==================================================================
# 2. 北向：沪 + 深 合并、丢弃未披露日期
# ==================================================================

def test_build_northbound_frame_merges_and_drops_undisclosed():
    sh = pd.DataFrame({"日期": ["2024-08-15", "2024-08-16", "2026-12-31"],
                       "当日成交净买额": [10.5, -2.0, None]})
    sz = pd.DataFrame({"日期": ["2024-08-15", "2024-08-16", "2026-12-31"],
                       "当日成交净买额": [5.0, 3.0, float("nan")]})
    frame = RF.build_northbound_frame(sh, sz)
    assert list(frame.columns) == ["日期", "当日净流入", "沪股通净流入", "深股通净流入"]
    assert frame["日期"].tolist() == ["2024-08-15", "2024-08-16"]
    assert frame["当日净流入"].tolist() == [15.5, 1.0]
    assert frame["沪股通净流入"].tolist() == [10.5, -2.0]
    assert frame["深股通净流入"].tolist() == [5.0, 3.0]


def test_build_northbound_frame_keeps_one_side_only_and_empty_is_none():
    sh = pd.DataFrame({"日期": ["2024-08-15"], "当日成交净买额": [10.5]})
    sz = pd.DataFrame({"日期": ["2024-08-16"], "当日成交净买额": [3.0]})
    frame = RF.build_northbound_frame(sh, sz)
    assert frame["日期"].tolist() == ["2024-08-15", "2024-08-16"]
    assert frame["深股通净流入"].iloc[0] is None or pd.isna(frame["深股通净流入"].iloc[0])
    assert RF.build_northbound_frame(None, None) is None
    assert RF.build_northbound_frame(pd.DataFrame(), pd.DataFrame()) is None


# ==================================================================
# 3. 大盘资金流：按列名取（列序与 iloc 语义不同）
# ==================================================================

def test_build_fund_flow_dict_reads_named_columns_not_positions():
    df = pd.DataFrame({
        "日期": ["2026-07-09", "2026-07-10", "bad"],
        "上证-收盘价": [4036.59, 3996.16, 1.0],
        "上证-涨跌幅": [1.65, -1.0, 0.0],
        "深证-收盘价": [15398.73, 15046.67, 1.0],
        "深证-涨跌幅": [3.07, -2.29, 0.0],
        "主力净流入-净额": [2.245861e10, -3.979141e10, 9.0],
        "中单净流入-净额": [-4.133029e10, 6.425596e09, 9.0],
        "小单净流入-净额": [1.887169e10, 3.336581e10, 9.0],
    })
    out = RF.build_fund_flow_dict(df)
    assert list(out) == ["2026-07-09", "2026-07-10"]
    assert out["2026-07-09"]["main_flow"] == pytest.approx(2.245861e10)
    assert out["2026-07-09"]["retail_flow"] == pytest.approx(-4.133029e10 + 1.887169e10)
    assert out["2026-07-09"]["north_flow"] is None
    assert RF.build_fund_flow_dict(None) == {}


# ==================================================================
# 4. 两融：8 位日期归一 + 融资偿还额反推
# ==================================================================

def test_build_margin_frame_normalizes_yyyymmdd_and_derives_repay():
    df = pd.DataFrame({"信用交易日期": ["20261231", "20261230"],
                       "融资余额": [110, 100], "融资买入额": [30, 20], "融券余量": [1, 1]})
    frame = RF.build_margin_frame(df)
    assert frame["日期"].tolist() == ["2026-12-30", "2026-12-31"]
    assert pd.isna(frame["融资偿还额"].iloc[0])          # 首行无前值
    assert frame["融资偿还额"].iloc[1] == pytest.approx(100 + 30 - 110)
    assert frame["融资买入额"].tolist() == [20, 30]


def test_build_margin_frame_keeps_existing_repay_column():
    df = pd.DataFrame({"日期": ["2026-01-05", "2026-01-06"],
                       "融资买入额": [10, 20], "融资偿还额": [5, 8], "融资余额": [100, 112]})
    frame = RF.build_margin_frame(df)
    assert frame["融资偿还额"].tolist() == [5, 8]  # 已有列不覆盖


# ==================================================================
# 5. 仓库层：北向全空行不落库 + data_meta 新鲜度真实化
# ==================================================================

def test_upsert_northbound_flow_drops_rows_without_any_flow(db):
    df = pd.DataFrame({"日期": ["2024-08-15", "2024-08-16", "2026-12-31", "bad"],
                       "当日净流入": [10.5, None, None, 1.0],
                       "沪股通净流入": [None, None, None, None],
                       "深股通净流入": [5.0, None, None, None]})
    written = db.upsert_northbound_flow(df)
    assert written == 1  # 仅 2024-08-15（net+sz）有效；全空行与坏日期行丢弃
    assert _count(db, "northbound_flow") == 1
    row_count, source, last_updated = _meta(db, "northbound_flow")
    assert row_count == 1 and source == "akshare" and last_updated is not None  # data_meta 新鲜度真实化


# ==================================================================
# 6. 调度时点
# ==================================================================

MON = dt.datetime(2027, 1, 4)  # Monday


def test_next_slot_quick_full_and_rollovers():
    assert R.next_slot(MON.replace(hour=9, minute=10)) == (MON.replace(hour=9, minute=30), False)
    assert R.next_slot(MON.replace(hour=9, minute=0)) == (MON.replace(hour=9, minute=30), False)
    assert R.next_slot(MON.replace(hour=15, minute=31)) == (MON.replace(hour=16, minute=0), True)
    assert R.next_slot(MON.replace(hour=16, minute=1)) == (MON + dt.timedelta(days=1, hours=9), False)
    fri = dt.datetime(2027, 1, 8, 16, 30)
    assert R.next_slot(fri) == (dt.datetime(2027, 1, 11, 9, 0), False)  # 周末顺延
    assert R.next_slot(dt.datetime(2027, 1, 2, 12, 0)) == (dt.datetime(2027, 1, 4, 9, 0), False)  # 周六
    with pytest.raises(ValueError):
        R.next_slot(MON, quick_minutes=0)


def test_next_slot_custom_quick_minutes_and_full_at():
    assert R.next_slot(MON.replace(hour=9, minute=16), quick_minutes=15) == (MON.replace(hour=9, minute=30), False)
    assert R.next_slot(MON.replace(hour=15, minute=45), full_at="15:50") == (MON.replace(hour=15, minute=50), True)


def test_run_scheduler_walks_clock_to_quick_then_full():
    clock = {"now": dt.datetime(2027, 1, 4, 15, 20)}
    calls, slept = [], []

    def sleep_fn(sec):
        slept.append(sec)
        clock["now"] += dt.timedelta(seconds=sec)

    def run_fn(full):
        calls.append(full)
        clock["now"] += dt.timedelta(seconds=5)
        return True

    runs = R.run_scheduler(max_runs=2, now_fn=lambda: clock["now"], sleep_fn=sleep_fn, run_fn=run_fn)
    assert runs == 2 and calls == [False, True]
    assert slept == [600.0, 1795.0]  # 15:20→15:30 quick；15:30:05→16:00 full


# ==================================================================
# 7. refresh_all：回填先于扩展源 + [refresh] JSON 汇总
# ==================================================================

def test_refresh_all_backfill_before_extended_and_refresh_json(db, monkeypatch, capsys):
    import features.eastmoney_direct as ED

    monkeypatch.delenv("QI_DB_BACKEND", raising=False)
    monkeypatch.setattr(R, "QIDataDB", lambda: db)
    monkeypatch.setattr(ED, "refresh_to_sqlite", lambda full=False: {"stock_spot": False, "northbound_flow": False})

    order = []

    def fake_akshare(full=False, only_steps=None, counts=None):
        order.append("akshare")
        return {"stock_spot": False, "northbound_flow": True}

    def fake_qveris(results, full=False):
        order.append("qveris")

    def fake_spot(results, counts=None):
        order.append("spot")
        results["stock_spot"] = True

    def fake_ext(counts=None):
        order.append("ext")
        return {"macro_snapshot": True}

    monkeypatch.setattr(R, "_refresh_via_akshare", fake_akshare)
    monkeypatch.setattr(R, "_refresh_qveris_fallback", fake_qveris)
    monkeypatch.setattr(R, "_ensure_stock_spot_from_history", fake_spot)
    monkeypatch.setattr(R, "_refresh_extended_sources", fake_ext)

    assert R.refresh_all(full=False) is True
    assert order.index("spot") < order.index("ext")  # spot 回填先于扩展源（市场宽度需真实 spot）
    assert order.index("akshare") < order.index("spot")

    lines = [ln for ln in capsys.readouterr().out.splitlines() if ln.startswith("[refresh] ")]
    assert len(lines) == 1
    summary = json.loads(lines[0][len("[refresh] "):])
    assert summary["ok"] is True
    assert summary["backend"] == "sqlite"
    assert summary["steps"]["stock_spot"] is True and summary["steps"]["macro_snapshot"] is True
    assert summary["rows"] == {}
    assert isinstance(summary["elapsed_s"], float) and isinstance(summary["ts"], str)


# ==================================================================
# 8. akshare 路径端到端（假 akshare 模块，全部走仓库层）
# ==================================================================

def _fake_akshare_module():
    mod = types.ModuleType("akshare")
    mod.stock_zh_a_spot_em = lambda: pd.DataFrame({
        "代码": ["600519", "000001"], "名称": ["贵州茅台", "平安银行"],
        "最新价": [1700.0, 10.0], "涨跌幅": [1.2, -0.5], "总市值": [2.0e12, 2.0e11],
    })

    def _hsgt(symbol):
        rows = {"沪股通": [10.5, -2.0], "深股通": [5.0, 3.0]}[symbol]
        return pd.DataFrame({"日期": ["2024-08-15", "2024-08-16"], "当日成交净买额": rows})

    mod.stock_hsgt_hist_em = _hsgt
    mod.stock_board_industry_name_em = lambda: (_ for _ in ()).throw(RuntimeError("proxy down"))
    mod.stock_fund_flow_industry = lambda symbol="即时": pd.DataFrame({
        "行业": ["软件开发", "IT服务"], "行业-涨跌幅": [7.71, 5.21],
        "净额": [71.66, 41.83], "领涨股": ["众诚科技", "博睿数据"],
    })
    mod.stock_market_fund_flow = lambda: pd.DataFrame({
        "日期": ["2026-07-09"], "上证-收盘价": [4036.59], "上证-涨跌幅": [1.65],
        "深证-收盘价": [15398.73], "深证-涨跌幅": [3.07],
        "主力净流入-净额": [2.2e10], "中单净流入-净额": [-4.1e10], "小单净流入-净额": [1.8e10],
    })
    mod.stock_margin_sse = lambda start_date=None, end_date=None: pd.DataFrame({
        "信用交易日期": ["20261230", "20261231"],
        "融资余额": [100, 110], "融资买入额": [20, 30],
    })
    mod.stock_individual_info_em = lambda symbol: pd.DataFrame({
        "项目": ["总股本", "行业"], "数值": ["1.25亿", "白酒"],
    })
    for name in ("macro_china_cpi_monthly", "macro_china_ppi_yearly", "macro_china_pmi",
                 "macro_china_gdp_yearly", "macro_china_money_supply"):
        setattr(mod, name, lambda: pd.DataFrame({
            "月份": ["2026年11月份", "2026年12月份"], "今值": [0.3, 0.4],
        }))
    return mod


def test_refresh_via_akshare_writes_all_tables_through_repositories(db, monkeypatch):
    import features.eastmoney_direct as ED

    monkeypatch.setitem(sys.modules, "akshare", _fake_akshare_module())
    monkeypatch.setattr(R, "QIDataDB", lambda: db)
    monkeypatch.setattr(ED, "fetch_margin_trading", lambda days=60: (_ for _ in ()).throw(RuntimeError("em down")))
    monkeypatch.setattr(R.time, "sleep", lambda *_: None)  # 跳过失败重试退避

    counts: dict = {}
    results = R._refresh_via_akshare(full=False, counts=counts)

    for step in ("stock_spot", "northbound_flow", "sector_flow", "fund_flow",
                 "margin_trading", "stock_profile", "macro_indices"):
        assert results.get(step) is True, f"{step} 应成功"
    assert counts["stock_spot"] == 2 and counts["northbound_flow"] == 2
    assert counts["sector_flow"] == 2 and counts["fund_flow"] == 1 and counts["margin_trading"] == 2
    assert counts["macro_indices"] == 10  # 5 指标 × 2 期（中文月份归一为 ISO）

    # 北向：沪 + 深合并
    with db._market.read() as conn:
        nb = conn.execute(text("SELECT date, net_flow, sh_flow, sz_flow FROM northbound_flow ORDER BY date")).all()
    assert [(r[0], round(r[1], 3), r[2], r[3]) for r in nb] == [
        ("2024-08-15", 15.5, 10.5, 5.0), ("2024-08-16", 1.0, -2.0, 3.0)]
    # 两融：8 位日期已归一
    with db._market.read() as conn:
        mg = conn.execute(text("SELECT date, buy_amount, balance FROM margin_trading ORDER BY date")).all()
    assert [(r[0], r[1], r[2]) for r in mg] == [("2026-12-30", 20, 100), ("2026-12-31", 30, 110)]
    # 资金流：主力按列名
    with db._market.read() as conn:
        ff = conn.execute(text("SELECT date, main_flow, retail_flow FROM fund_flow")).all()
    assert ff[0][0] == "2026-07-09" and ff[0][1] == pytest.approx(2.2e10)
    assert ff[0][2] == pytest.approx(-4.1e10 + 1.8e10)
    # 宏观：中文月份归一
    with db._market.read() as conn:
        mi = conn.execute(text("SELECT DISTINCT date FROM macro_indices ORDER BY 1")).all()
    assert [r[0] for r in mi] == ["2026-11-01", "2026-12-01"]
    # data_meta 全部真实化
    assert _meta(db, "northbound_flow")[:2] == (2, "akshare")
    assert _meta(db, "margin_trading")[0] == 2


def test_refresh_extended_sources_writes_four_tables_and_counts(db, monkeypatch):
    import features.extended_data_sources as EDS

    monkeypatch.setattr(EDS, "fetch_concept_boards", lambda top_n=100: FetchResult(
        True, "test", pd.DataFrame({"板块名称": ["AI"], "涨跌幅": [1.0], "净流入": [2.0], "领涨股": ["X"]})))
    monkeypatch.setattr(EDS, "fetch_limit_stats", lambda: FetchResult(
        True, "computed", {"up": 10, "down": 5, "flat": 1, "total": 16, "limit_up": 2, "limit_down": 0}))
    monkeypatch.setattr(EDS, "fetch_macro_bundle", lambda: FetchResult(True, "test", {
        "cpi": [{"日期": "2026-11-01", "今值": 0.3}],
        "m2": [{"月份": "2026年10月份", "M2-同比增长": 7.5}],
    }))

    counts: dict = {}
    res = R._refresh_extended_sources(db=db, counts=counts)
    assert res == {"concept_board": True, "market_breadth": True, "macro_snapshot": True}
    assert counts == {"concept_board": 1, "market_breadth": 1, "macro_snapshot": 1, "macro_indices": 2}
    assert _count(db, "concept_board") == 1 and _count(db, "market_breadth") == 1
    assert _count(db, "macro_snapshot") == 1 and _count(db, "macro_indices") == 2
    with db._market.read() as conn:
        dates = [r[0] for r in conn.execute(text("SELECT DISTINCT date FROM macro_indices ORDER BY 1")).all()]
    assert dates == ["2026-10-01", "2026-11-01"]  # 中文月份归一


def test_upsert_macro_snapshot_sanitizes_nan(db):
    """akshare 宏观包未发布值为 NaN：json.dumps 默认写出 ``NaN`` 字面量，PG json 列拒绝（run2 实测）；
    仓库层须递归转 None。"""
    assert db.upsert_macro_snapshot({"cpi": [{"日期": "2026-11-01", "今值": float("nan"), "前值": 0.4}],
                                     "gdp": [1.0, float("inf")]}) == 1
    snap = db.get_macro_snapshot()
    assert snap["cpi"][0]["今值"] is None and snap["cpi"][0]["前值"] == 0.4
    assert snap["gdp"] == [1.0, None]
    json.dumps(snap, ensure_ascii=False, allow_nan=False)  # 序列化结果不含 NaN


def test_qveris_refresh_spot_survives_all_null_total_mv(db, monkeypatch):
    """history 回填的 stock_spot 无 total_mv（object dtype 全 NULL）：nlargest 必崩（run3 实测），应回退 head。"""
    import features.qveris_source as QS

    db.upsert_stock_spot_rows(pd.DataFrame({
        "代码": ["600519", "000001", "300750"], "名称": ["贵州茅台", "平安银行", "宁德时代"],
        "最新价": [1700.0, 10.0, 200.0]}), source="t")
    monkeypatch.setattr(QS, "is_configured", lambda: True)
    monkeypatch.setattr(QS, "fetch_realtime_batch", lambda codes: pd.DataFrame({
        "代码": codes[:2], "名称": ["x", "y"], "最新价": [1.0, 2.0]}))
    assert QS.refresh_spot_to_sqlite(top_n=50) is True
