# -*- coding: utf-8 -*-
"""QI-DL-040 真实 PostgreSQL 接地 parity 集成测试（601 题确定性接地读路径）。

运行条件（CI 由 db-gates.yml 在 PG 17 service container 上注入）：
  QI_TEST_PG_DSN         应用角色（qi_app）连接串 postgresql://qi_app:...@host:5432/qi
  QI_TEST_PG_SQLITE_DB   已迁移的源 SQLite 库路径（同一份数据的 SQLite 原件）
  QI_TEST_PG_ADMIN_DSN   可选：postgres 管理员连接串（写/清理合成 macro_indices 行）

断言口径：GroundingRepository / DataGrounder 在 SQLite 与 PG 上的返回值**逐字节一致**
（含 T4 涨幅并列次序、date 字符串化、volume float 化、宏观最新值去重次序）。
未设置 QI_TEST_PG_DSN 时整模块 skip（普通 unit-tests 作业无 PG service）。
"""
from __future__ import annotations

import os
import sqlite3
from pathlib import Path

import pytest
from sqlalchemy import text

PG_DSN = os.environ.get("QI_TEST_PG_DSN", "").strip()
ADMIN_DSN = os.environ.get("QI_TEST_PG_ADMIN_DSN", "").strip()
SQLITE_DB = os.environ.get("QI_TEST_PG_SQLITE_DB", "").strip()

pytestmark = [
    pytest.mark.skipif(not PG_DSN, reason="QI_TEST_PG_DSN 未设置（需 PG service container）"),
    pytest.mark.skipif(not SQLITE_DB or not Path(SQLITE_DB).exists(),
                       reason="QI_TEST_PG_SQLITE_DB 未设置或不存在"),
]

from db import engine as ENG  # noqa: E402
from db.config import BACKEND_POSTGRES, BACKEND_SQLITE, DBSettings  # noqa: E402
from db.engine import Engine  # noqa: E402
from db.repo.grounding import GroundingRepository  # noqa: E402
from features import sqlite_data_layer as SDL  # noqa: E402


def _lite() -> sqlite3.Connection:
    return sqlite3.connect(f"file:{Path(SQLITE_DB).as_posix()}?mode=ro", uri=True)


@pytest.fixture(scope="module")
def lite_repo():
    eng = Engine(settings=DBSettings(
        backend=BACKEND_SQLITE, sqlite_path=Path(SQLITE_DB),
        stmt_read_ms=60_000, stmt_write_ms=60_000,
    ))
    yield GroundingRepository(engine=eng)
    eng.dispose()


@pytest.fixture(scope="module")
def pg_repo():
    eng = Engine(settings=DBSettings(
        backend=BACKEND_POSTGRES, pg_dsn=PG_DSN,
        stmt_read_ms=60_000, stmt_write_ms=60_000,
    ))
    yield GroundingRepository(engine=eng)
    eng.dispose()


def test_repo_reads_parity_on_real_rows(lite_repo, pg_repo):
    """点查 / 最新 K 线 / 区间行 / T4 并列 TOP N / T5 多跳行 / 截止日：SQLite == PG。"""
    with _lite() as conn:
        code = conn.execute(
            "SELECT code FROM stock_history WHERE close IS NOT NULL "
            "GROUP BY code HAVING COUNT(*) >= 200 ORDER BY code LIMIT 1").fetchone()[0]
        dates = [r[0] for r in conn.execute(
            "SELECT date FROM stock_history WHERE code=? AND close IS NOT NULL "
            "ORDER BY date", (code,))]
        # 有涨幅并列的交易日（涨停 10.0 等）
        tie_date = conn.execute(
            "SELECT date FROM (SELECT date, pct_change, COUNT(*) c FROM stock_history "
            "WHERE pct_change IS NOT NULL GROUP BY date, pct_change HAVING c > 1) "
            "GROUP BY date ORDER BY date LIMIT 1").fetchone()[0]
        win = [r[0] for r in conn.execute(
            "SELECT DISTINCT date FROM stock_history ORDER BY date LIMIT 3")]

    # 点查 & 最新 K 线
    for d in (dates[0], dates[len(dates) // 2], dates[-1]):
        a, b = lite_repo.point_history(code, d), pg_repo.point_history(code, d)
        assert a == b and a is not None, d
    assert lite_repo.point_history(code, "1990-01-01") is None
    assert pg_repo.point_history(code, "1990-01-01") is None
    assert lite_repo.latest_history(code) == pg_repo.latest_history(code)

    # T2 区间行
    a = lite_repo.range_rows(code, dates[0], dates[-1])
    b = pg_repo.range_rows(code, dates[0], dates[-1])
    assert len(a) >= 200 and a == b

    # T4 涨幅 TOP N（含并列，次序键 code ASC）
    a = lite_repo.top_gainers(tie_date, 50)
    b = pg_repo.top_gainers(tie_date, 50)
    assert a and a == b
    with _lite() as conn:
        ref = conn.execute(
            "SELECT code FROM stock_history WHERE date=? AND pct_change IS NOT NULL "
            "ORDER BY pct_change DESC, code ASC LIMIT 50", (tie_date,)).fetchall()
    assert a == [r[0] for r in ref]

    # T5 多跳窗口行
    a = lite_repo.multi_hop_rows(win[0], win[-1])
    b = pg_repo.multi_hop_rows(win[0], win[-1])
    assert a and a == b

    # 数据截止日：PG 库可能已被同库其它集成测试写入合成未来行（如 2099），
    # 因此精确对账限制在源库窗口内（date <= SQLite 截止日）
    from db.shim import date_to_str
    lite_latest = lite_repo.history_latest_date()
    assert lite_latest is not None
    assert pg_repo.history_latest_date() >= lite_latest
    with pg_repo.read() as conn:
        pg_bounded = conn.execute(
            text("SELECT MAX(date) FROM stock_history WHERE close IS NOT NULL "
                 "AND date <= CAST(:d AS date)"), {"d": lite_latest}).scalar()
    assert date_to_str(pg_bounded) == lite_latest
    # 注：macro_indices 的同库对账由 test_macro_latest_pg_with_admin_rows 覆盖——
    # 同库其它集成测试会遗留合成宏观行（如 CPI_DL033），不能直接整表相等比较


def test_grounder_templates_parity_real_questions(lite_repo, pg_repo, tmp_path):
    """DataGrounder 的 T1/T2/T4/T5/T10 接地：SQLite/PG 两套 QIDataDB 逐字节一致。"""
    import shutil
    # 用副本构造 SQLite QIDataDB（避免测试实例的幂等迁移写回被跟踪的数据文件）
    lite_copy = tmp_path / "qi_data_copy.db"
    shutil.copyfile(SQLITE_DB, lite_copy)
    with _lite() as conn:
        code, date = conn.execute(
            "SELECT code, date FROM stock_history WHERE close IS NOT NULL "
            "ORDER BY code, date LIMIT 1 OFFSET 5000").fetchone()
        code2, d0, d1 = conn.execute(
            "SELECT code, MIN(date), MAX(date) FROM stock_history WHERE close IS NOT NULL "
            "GROUP BY code HAVING COUNT(*) >= 60 ORDER BY code LIMIT 1").fetchone()
        code3 = conn.execute(
            "SELECT code FROM stock_history WHERE close IS NOT NULL "
            "GROUP BY code HAVING COUNT(*) >= 60 ORDER BY code LIMIT 1 OFFSET 1").fetchone()[0]
        top_date = conn.execute(
            "SELECT date FROM stock_history WHERE pct_change IS NOT NULL "
            "GROUP BY date ORDER BY COUNT(*) DESC, date LIMIT 1").fetchone()[0]
        win = [r[0] for r in conn.execute(
            "SELECT DISTINCT date FROM stock_history ORDER BY date LIMIT 35")]

    def _ground(qi_db):
        from ai.data_grounder import DataGrounder
        mod = DataGrounder(qi_db=qi_db)
        return {
            "T1": mod._ground_point_queries(f"{code} 在 {date} 的收盘价是多少？"),
            "T1_latest": mod._ground_point_queries(f"{code} 最新价"),
            "T2": mod._ground_computed_queries(f"{code2} 从 {d0} 到 {d1} 的区间涨跌幅"),
            "T3": mod._ground_computed_queries(
                f"{d0} 至 {d1} 区间，{code2} 与 {code3} 的区间涨跌幅之差是多少个百分点"
                f"（{code2} 减 {code3}）？"),
            "T4": mod._ground_computed_queries(f"{top_date} 涨幅最高的 20 只"),
            "T5": mod._ground_computed_queries(
                f"在 {win[0]} 至 {win[-1]} 区间内，区间涨幅排名前 1 的标的中，"
                "平均换手率最低的那只，其区间涨幅是多少"),
            "T10": mod._ground_financial_queries("贵州茅台2025年年报的营业收入是多少？"),
        }

    SDL.QIDataDB._instance = None
    ENG.dispose()
    lite_db = SDL.QIDataDB(str(lite_copy))
    try:
        out_lite = _ground(lite_db)
    finally:
        lite_db.close()
        SDL.QIDataDB._instance = None
        ENG.dispose()

    SDL.QIDataDB._instance = None
    ENG.dispose()
    pg_db = SDL.QIDataDB(backend="postgres", pg_dsn=PG_DSN)
    try:
        out_pg = _ground(pg_db)
    finally:
        pg_db.close()
        SDL.QIDataDB._instance = None
        ENG.dispose()

    assert out_lite["T1"] and out_lite["T1"] == out_pg["T1"]
    assert out_lite["T1_latest"] == out_pg["T1_latest"]
    assert out_lite["T2"] and out_lite["T2"] == out_pg["T2"]
    assert out_lite["T3"] and out_lite["T3"] == out_pg["T3"]
    assert out_lite["T4"] and out_lite["T4"] == out_pg["T4"]
    assert out_lite["T5"] and out_lite["T5"] == out_pg["T5"]
    assert out_lite["T10"] and out_lite["T10"] == out_pg["T10"]


def test_macro_latest_pg_with_admin_rows(pg_repo):
    """非空宏观数据：PG 侧最新值去重 / 空值跳过 / 同日期按 indicator_name 定序。"""
    if not ADMIN_DSN:
        pytest.skip("QI_TEST_PG_ADMIN_DSN 未设置")
    from sqlalchemy import create_engine
    admin = create_engine(ADMIN_DSN)
    prefix = "QI_DL040_TEST_"
    try:
        with admin.begin() as c:
            c.execute(text(f"DELETE FROM qi_data.macro_indices WHERE indicator_name LIKE '{prefix}%'"))
            c.execute(text(
                "INSERT INTO qi_data.macro_indices(date, indicator_name, value) VALUES "
                "(CAST('2020-01-01' AS date), :a, 10.0),"
                "(CAST('2020-01-02' AS date), :a, 11.0),"
                "(CAST('2020-01-01' AS date), :b, 2.5),"
                "(CAST('2020-01-03' AS date), :c, NULL)"),
                {"a": prefix + "A", "b": prefix + "B", "c": prefix + "C"})
        got = [(n, v) for n, v in pg_repo.macro_latest() if n.startswith(prefix)]
        # A 取 2020-01-02 的 11.0；B 取 2.5；C 最新行为 NULL → 跳过；A/B 不同日期：A(01-02) 在 B(01-01) 前
        assert got == [(prefix + "A", 11.0), (prefix + "B", 2.5)]
    finally:
        with admin.begin() as c:
            c.execute(text(f"DELETE FROM qi_data.macro_indices WHERE indicator_name LIKE '{prefix}%'"))
        admin.dispose()
