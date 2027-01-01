# -*- coding: utf-8 -*-
"""GroundingRepository / QIDataDB PG 后端选择（QI-DL-040）单测。

覆盖：
1. 点查 / 最新 K 线 / 区间行 / T4 涨幅 TOP N（并列按 code 升序）/ T5 多跳行 / 数据截止日；
2. 宏观最新值：按 date DESC 每指标取首行、空值跳过、同日期按 indicator_name 定序；
3. DataGrounder 的 T2 / T4 / T5 模板经 GroundingRepository 取数（SQLite 路径回归）；
4. QIDataDB(backend='postgres') 的 DSN 必填、未知 backend 拒绝、raw connection() 拒绝。
"""
from __future__ import annotations

import pytest

from db import engine as ENG
from db.errors import PermanentDBError
from features import sqlite_data_layer as SDL


def _bar(code: str, date: str, close: float, *, high: float = None, pct=None,
         turnover: float = 1.0, volume: float = 1000.0, open_: float = None,
         low: float = None) -> tuple:
    return (
        code, date, open_ if open_ is not None else close, close,
        high if high is not None else close, low if low is not None else close,
        volume, volume * close, pct, turnover,
    )


_INSERT_BAR = (
    "INSERT INTO stock_history(code, date, open, close, high, low, volume, amount, "
    "pct_change, turnover) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)"
)


def _seed(qi_db) -> None:
    """600519：2026-11-02/03；000001 / 000002 同涨幅并列；600000 略低；000003 末日 close NULL。"""
    bars = [
        _bar("600519", "2026-11-02", 10.5, high=11.0, pct=1.2, turnover=2.3, volume=1867370.0),
        _bar("600519", "2026-11-03", 11.0, high=12.5, pct=4.76, turnover=3.1),
        # 并列：同日 pct_change 都是 10.0；插入顺序故意 000002 在前
        _bar("000002", "2026-11-03", 20.0, pct=10.0, turnover=5.0),
        _bar("000001", "2026-11-03", 10.0, pct=10.0, turnover=6.0),
        _bar("600000", "2026-11-03", 8.0, pct=9.0, turnover=1.0),
        # close 为 NULL 的行：latest / latest_date 都不应选中
        ("000003", "2026-12-01", 1.0, None, 1.0, 1.0, 10.0, 10.0, None, 0.5),
    ]
    with qi_db.transaction() as conn:
        conn.executemany(_INSERT_BAR, bars)


# ---------------------------------------------------------------------------
# 1. 行情读路径
# ---------------------------------------------------------------------------

def test_point_history_and_latest(qi_db):
    _seed(qi_db)
    repo = qi_db.grounding()
    hit = repo.point_history("600519", "2026-11-02")
    assert hit is not None
    assert set(hit) == {"code", "date", "open", "close", "high", "low",
                        "volume", "pct_change", "turnover"}
    assert hit["date"] == "2026-11-02"          # 字符串 YYYY-MM-DD（与 sqlite 行一致）
    assert hit["close"] == 10.5 and hit["high"] == 11.0 and hit["volume"] == 1867370.0
    assert isinstance(hit["volume"], float)
    assert repo.point_history("600519", "2026-11-09") is None      # 无该日
    assert repo.point_history("000003", "2026-12-01") is None      # close IS NULL 不算命中
    latest = repo.latest_history("600519")
    assert latest["date"] == "2026-11-03" and latest["close"] == 11.0
    assert repo.latest_history("999999") is None


def test_range_rows_order_and_nulls(qi_db):
    _seed(qi_db)
    rows = qi_db.grounding().range_rows("600519", "2026-11-02", "2026-11-03")
    assert rows == [("2026-11-02", 10.5, 11.0), ("2026-11-03", 11.0, 12.5)]
    assert qi_db.grounding().range_rows("600519", "2026-11-04", "2026-11-30") == []


def test_top_gainers_tie_break_by_code(qi_db):
    _seed(qi_db)
    assert qi_db.grounding().top_gainers("2026-11-03", 2) == ["000001", "000002"]
    assert qi_db.grounding().top_gainers("2026-11-03", 3) == ["000001", "000002", "600000"]
    assert qi_db.grounding().top_gainers("2026-11-02", 5) == ["600519"]


def test_multi_hop_rows_and_latest_date(qi_db):
    _seed(qi_db)
    repo = qi_db.grounding()
    rows = repo.multi_hop_rows("2026-11-02", "2026-11-03")
    # 按 code, date 升序；含同日并列；只取窗口内
    assert [r[:2] for r in rows] == [
        ("000001", "2026-11-03"), ("000002", "2026-11-03"),
        ("600000", "2026-11-03"), ("600519", "2026-11-02"), ("600519", "2026-11-03"),
    ]
    assert rows[0][2] == 10.0 and rows[0][3] == 6.0
    assert repo.history_latest_date() == "2026-11-03"    # 排除 close IS NULL 的 2026-12-01


# ---------------------------------------------------------------------------
# 2. 宏观最新值
# ---------------------------------------------------------------------------

def test_macro_latest_dedupe_and_order(qi_db):
    rows = [
        ("2026-11-01", "GDP", 10.0),
        ("2026-11-02", "GDP", 11.0),      # GDP 最新 → 11.0
        ("2026-11-03", "CPI", None),      # CPI 最新一行为空 → 整个 CPI 跳过（同旧 pandas 口径）
        ("2026-11-01", "CPI", 2.1),
        ("2026-11-02", "PMI", 50.2),      # 与 GDP 同日期：按 indicator_name 定序 GDP 在前
    ]
    with qi_db.transaction() as conn:
        conn.executemany(
            "INSERT INTO macro_indices(date, indicator_name, value) VALUES (?, ?, ?)", rows)
    out = qi_db.grounding().macro_latest()
    assert out == [("GDP", 11.0), ("PMI", 50.2)]


# ---------------------------------------------------------------------------
# 3. DataGrounder 模板经仓库取数（SQLite 路径）
# ---------------------------------------------------------------------------

def test_grounder_templates_via_repo(qi_db):
    from ai.data_grounder import DataGrounder
    days = [f"2026-10-{d:02d}" for d in range(1, 32)]
    bars = []
    for i, code in enumerate(["600519", "000001", "300750"]):
        for j, day in enumerate(days):
            close = 10.0 + i * 5 + j * 0.1
            bars.append(_bar(code, day, close, high=close + 0.5,
                             pct=float(i + (j % 3)), turnover=float(3 - i) + 0.01 * j))
    with qi_db.transaction() as conn:
        conn.executemany(_INSERT_BAR, bars)
    g = DataGrounder(qi_db=qi_db)
    t2 = g._ground_computed_queries("600519 从 2026-10-01 到 2026-10-31 的区间涨跌幅")
    assert len(t2) == 1
    expect = round((bars[30][3] / bars[0][3] - 1) * 100, 2)
    assert t2[0]["answer"] == f"{expect}"
    t3 = g._ground_computed_queries(
        "2026-10-01 至 2026-10-31 区间，600519 与 300750 的区间涨跌幅之差是多少个百分点（600519 减 300750）？")
    assert len(t3) == 1
    ret_a = (bars[30][3] / bars[0][3] - 1) * 100
    ret_b = (bars[92][3] / bars[62][3] - 1) * 100   # 300750：bars[62..92]
    assert t3[0]["answer"] == f"{round(ret_a - ret_b, 2)}"
    assert t3[0]["date"] == "2026-10-31" and "区间涨跌幅之差" in t3[0]["description"]
    t5 = g._ground_computed_queries(
        "在 2026-10-01 至 2026-10-31 区间内，区间涨幅排名前 3 的标的中，平均换手率最低的那只，其区间涨幅是多少")
    assert len(t5) == 1 and t5[0]["description"].endswith("其区间涨幅")


def test_orchestrator_passes_original_question_to_agent(monkeypatch):
    """时间接地附加文本进 task，但原始问题必须经 context 透传给子 Agent（QI-DL-040）。"""
    from ai import sub_agents as SA
    from ai.agent_orchestrator import MainAgent

    captured = {}

    class FakeAgent:
        def execute(self, task, context=None):
            captured["task"] = task
            captured["context"] = context
            return SA.AgentResult(agent_name="analysis", success=True, summary="ok")

    monkeypatch.setattr(SA, "get_agent", lambda *a, **k: FakeAgent())
    tc = "【时间基准】数据截止：2026-07-08"
    m = MainAgent(cache_manager=None, llm_config={}, qi_db=None, time_context=tc)
    q = "600519 最新价"
    m._execute({"sub_tasks": [{"agent": "analysis", "task": f"{q}\n\n{tc}"}]}, q)
    assert captured["context"]["question"] == q
    assert "2026-07-08" in captured["task"]          # LLM 仍看到时间接地文本


def test_analysis_agent_grounds_original_question(monkeypatch, qi_db):
    """AnalysisAgent 的确定性接地只用原始问题，不把数据截止日当查询日期。"""
    from ai import sub_agents as SA
    from ai.data_grounder import DataGrounder

    seen = {}

    def fake_ground(self, question):
        seen["q"] = question
        return {"context_text": "ctx", "point_hits": [], "computed": [], "financial_hits": []}

    monkeypatch.setattr(DataGrounder, "ground", fake_ground)
    monkeypatch.setattr(SA, "_call_llm", lambda messages, llm_config, temperature=0.7: '{"summary": "ok"}')
    ag = SA.AnalysisAgent(cache_manager=None, llm_config={}, qi_db=qi_db)
    q = "600519 最新价"
    res = ag.execute(f"{q}\n\n【时间基准】数据截止：2026-07-08", context={"question": q})
    assert seen["q"] == q
    assert res.success and res.summary == "ok"


# ---------------------------------------------------------------------------
# 4. QIDataDB PG 后端选择
# ---------------------------------------------------------------------------

def test_qidb_postgres_requires_dsn(monkeypatch):
    monkeypatch.setattr(SDL.QIDataDB, "_instance", None)
    monkeypatch.delenv("QI_PG_DSN", raising=False)
    monkeypatch.delenv("QI_PG_RO_DSN", raising=False)
    try:
        with pytest.raises(PermanentDBError):
            SDL.QIDataDB(backend="postgres")
    finally:
        SDL.QIDataDB._instance = None
        ENG.dispose()


def test_qidb_unknown_backend_rejected(monkeypatch):
    monkeypatch.setattr(SDL.QIDataDB, "_instance", None)
    try:
        with pytest.raises(PermanentDBError):
            SDL.QIDataDB(backend="mysql")
    finally:
        SDL.QIDataDB._instance = None
        ENG.dispose()


def test_qidb_postgres_rejects_raw_connection(monkeypatch):
    monkeypatch.setattr(SDL.QIDataDB, "_instance", None)
    try:
        db = SDL.QIDataDB(backend="postgres",
                          pg_dsn="postgresql+psycopg://u:p@127.0.0.1:1/qi")
        # 构造期不建连、不建表（PG 无 _db_path）
        assert db._db_path is None
        assert db._settings.backend == "postgres"
        assert db.grounding().is_pg is True
        with pytest.raises(PermanentDBError):
            db.connection(read_only=True)
        with pytest.raises(PermanentDBError):
            db.transaction()
    finally:
        try:
            db.close()   # PG：dispose 池（未建连，无副作用）
        except Exception:
            pass
        SDL.QIDataDB._instance = None
        ENG.dispose()
