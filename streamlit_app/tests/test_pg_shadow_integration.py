# -*- coding: utf-8 -*-
"""QI-DL-038：SQLite vs PG 影子双读在 CI 真实 PG service 上验证 0 值差。

须排在 `test_pg_repository_integration.py` 写用例之前运行（读的是迁移后原始快照状态）。
"""
from __future__ import annotations

import os
from pathlib import Path

import pandas as pd
import pytest
from sqlalchemy import text

PG_DSN = os.environ.get("QI_TEST_PG_DSN", "").strip()
SQLITE_DB = os.environ.get("QI_TEST_PG_SQLITE_DB", "").strip()

pytestmark = pytest.mark.skipif(not PG_DSN, reason="QI_TEST_PG_DSN 未设置（需 PG service container）")

from db.config import BACKEND_POSTGRES, BACKEND_SQLITE, DBSettings  # noqa: E402
from db.engine import Engine  # noqa: E402
from db.repo.fundamentals import FundamentalsRepository  # noqa: E402
from db.repo.market_data import MarketDataRepository  # noqa: E402
from db.repo.meta import MetaRepository  # noqa: E402
from db.repo.predictions import PredictionsRepository  # noqa: E402
from db.shadow import ShadowReadRepository  # noqa: E402
from db.shim import apply_frame_shim  # noqa: E402

_TABLES = (
    "concept_board", "data_meta", "financials", "fund_flow", "macro_indices", "macro_snapshot",
    "margin_trading", "market_breadth", "northbound_flow", "predictions_log", "quality_log",
    "sector_flow", "stock_history", "stock_profile", "stock_spot",
)


class _TableReader:
    """对同一逻辑查询分别在 SQLite / PG 上读并过 shim 的适配器。"""

    def __init__(self, engine: Engine, *, is_pg: bool):
        self._engine = engine
        self._is_pg = is_pg

    def _q(self, sql: str) -> pd.DataFrame:
        with self._engine.sa(read_only=True).connect().execution_options(isolation_level="AUTOCOMMIT") as conn:
            df = pd.read_sql(text(sql), conn)
        return apply_frame_shim(df, is_pg=self._is_pg)

    def read_table(self, table: str) -> pd.DataFrame:
        return self._q(f"SELECT * FROM {table}")

    def read_pred_dedup(self, _table: str = "predictions_log") -> pd.DataFrame:
        # 对齐 02_migrate 的 D4 去重规则：按 (model_id, asof_date, code) 保留最小 id（组内 pred_20d 一致）。
        # PG 上因唯一约束已去重，同一查询幂等。
        return self._q(
            "SELECT * FROM predictions_log WHERE id IN "
            "(SELECT MIN(id) FROM predictions_log GROUP BY model_id, asof_date, code)"
        )


@pytest.fixture(scope="module")
def engines():
    lite = Engine(settings=DBSettings(backend=BACKEND_SQLITE, sqlite_path=Path(SQLITE_DB)))
    pg = Engine(settings=DBSettings(backend=BACKEND_POSTGRES, pg_dsn=PG_DSN))
    yield lite, pg
    lite.dispose()
    pg.dispose()


def test_shadow_read_all_15_tables_zero_diff(engines):
    lite, pg = engines
    # 其余 14 表：源 SQLite 与 PG 原始全量 0 diff
    sr = ShadowReadRepository(
        _TableReader(lite, is_pg=False), _TableReader(pg, is_pg=True),
        allowed_methods=["read_table"], float_tol=1e-9,
    )
    for t in _TABLES:
        if t != "predictions_log":
            sr.compare("read_table", t)
    sr.assert_no_diff()

    # predictions_log：书面决定的 D4 去重（源 SQLite 3196 → PG 799）按同一 MIN(id) 规则对齐后 0 diff
    dedup_sr = ShadowReadRepository(
        _TableReader(lite, is_pg=False), _TableReader(pg, is_pg=True),
        allowed_methods=["read_pred_dedup"], keys_by_method={"read_pred_dedup": ["id"]}, float_tol=1e-9,
    )
    df = dedup_sr.read_pred_dedup()
    assert len(df) == 799  # D4 去重后目标行数硬断言（源 3,196、去重 2,397）
    dedup_sr.assert_no_diff()


def test_shadow_read_repositories_zero_diff(engines):
    lite, pg = engines

    mkt_sr = ShadowReadRepository(
        MarketDataRepository(engine=lite), MarketDataRepository(engine=pg),
        allowed_methods=["get_stock_history", "get_stock_spot", "get_northbound_flow"],
        keys_by_method={"get_stock_history": ["code", "date"], "get_northbound_flow": ["date"]},
    )
    assert mkt_sr.get_stock_history("600519", days=30000) is not None
    mkt_sr.get_stock_history("000001", days=365)
    mkt_sr.get_stock_spot()
    mkt_sr.get_northbound_flow(days=365)
    mkt_sr.assert_no_diff()

    dict_sr = ShadowReadRepository(
        MarketDataRepository(engine=lite), MarketDataRepository(engine=pg),
        allowed_methods=["get_macro_indices", "get_fund_flow", "get_macro_snapshot"],
    )
    dict_sr.get_macro_indices()
    dict_sr.get_fund_flow()
    dict_sr.get_macro_snapshot()
    dict_sr.assert_no_diff()

    fund_sr = ShadowReadRepository(
        FundamentalsRepository(engine=lite), FundamentalsRepository(engine=pg),
        allowed_methods=["get_financials", "get_profile"],
        keys_by_method={"get_financials": ["code", "period", "metric_key"]},
    )
    fund_sr.get_financials("600519", limit=100)
    with lite.sa(read_only=True).connect() as c:
        pcode = c.execute(text("SELECT code FROM stock_profile LIMIT 1")).scalar()
    fund_sr.get_profile(pcode)
    fund_sr.assert_no_diff()

    # 不指定排序键时按全列多重集规范化排序，规避同秒 ts 并列排序歧义
    meta_sr = ShadowReadRepository(
        MetaRepository(engine=lite), MetaRepository(engine=pg),
        allowed_methods=["get_quality_log"],
    )
    meta_sr.get_quality_log(limit=10)
    meta_sr.assert_no_diff()

    # PredictionsRepository.get 按 id DESC LIMIT 取最近 N 条：源库含未去重重复行，先落一份去重后的临时 SQLite 基准库
    import sqlite3

    from db.shim import apply_frame_shim as _shim
    dedup_df = _TableReader(lite, is_pg=False).read_pred_dedup()
    tmp_db = Path(os.environ.get("QI_TEST_TMP_DIR", str(Path(SQLITE_DB).parent))) / f"_shadow_dedup_pred_{os.getpid()}.db"
    try:
        with sqlite3.connect(str(tmp_db)) as raw:
            dedup_df.to_sql("predictions_log", raw, if_exists="replace", index=False)
        lite_dedup = Engine(settings=DBSettings(backend=BACKEND_SQLITE, sqlite_path=tmp_db))
        try:
            pred_sr = ShadowReadRepository(
                PredictionsRepository(engine=lite_dedup), PredictionsRepository(engine=pg),
                allowed_methods=["get"], keys_by_method={"get": ["id"]},
            )
            with lite_dedup.sa(read_only=True).connect() as c:
                mid = c.execute(text("SELECT model_id FROM predictions_log LIMIT 1")).scalar()
            pred_sr.get(model_id=mid, limit=50)
            pred_sr.get(limit=100)
            pred_sr.assert_no_diff()
        finally:
            lite_dedup.dispose()
    finally:
        tmp_db.unlink(missing_ok=True)
