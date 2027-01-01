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
    """对同一逻辑查询 ``SELECT * FROM <table>`` 分别在 SQLite / PG 上读并过 shim 的适配器。"""

    def __init__(self, engine: Engine, *, is_pg: bool):
        self._engine = engine
        self._is_pg = is_pg

    def read_table(self, table: str) -> pd.DataFrame:
        with self._engine.sa(read_only=True).connect().execution_options(isolation_level="AUTOCOMMIT") as conn:
            df = pd.read_sql(text(f"SELECT * FROM {table}"), conn)
        return apply_frame_shim(df, is_pg=self._is_pg)


@pytest.fixture(scope="module")
def engines():
    lite = Engine(settings=DBSettings(backend=BACKEND_SQLITE, sqlite_path=Path(SQLITE_DB)))
    pg = Engine(settings=DBSettings(backend=BACKEND_POSTGRES, pg_dsn=PG_DSN))
    yield lite, pg
    lite.dispose()
    pg.dispose()


def test_shadow_read_all_15_tables_zero_diff(engines):
    lite, pg = engines
    sr = ShadowReadRepository(
        _TableReader(lite, is_pg=False), _TableReader(pg, is_pg=True),
        allowed_methods=["read_table"], float_tol=1e-9,
    )
    for t in _TABLES:
        sr.compare("read_table", t)
    sr.assert_no_diff()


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

    pred_sr = ShadowReadRepository(
        PredictionsRepository(engine=lite), PredictionsRepository(engine=pg),
        allowed_methods=["get"], keys_by_method={"get": ["id"]},
    )
    with lite.sa(read_only=True).connect() as c:
        mid = c.execute(text("SELECT model_id FROM predictions_log LIMIT 1")).scalar()
    pred_sr.get(model_id=mid, limit=50)
    pred_sr.assert_no_diff()
