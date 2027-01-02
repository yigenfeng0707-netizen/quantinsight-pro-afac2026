# -*- coding: utf-8 -*-
"""QI-DL-052：SQLite 副本 vs PostgreSQL 后端的全量双读比对（线上影子比对的数据访问层）。

放在 ``db/`` 内（G8 边界：sqlalchemy/read_sql 原语只许出现在 db/）；CLI 见 ``scripts/pg_shadow_diff.py``。
复用 QI-DL-038 ``db.shadow.ShadowReadRepository``（只读代理 + 行数/列/dtype/行多重集/规范化哈希比对，
浮点容差 1e-9）与 ``db.shim.apply_frame_shim``（PG → SQLite legacy 形状），对 qi_data 15 张表：

  - 14 张表按 ``SELECT * FROM <table>`` 逐表比对（行多重集，不依赖行序）；
  - ``predictions_log`` 按 02_migrate 的 D4 书面决定（按 ``(model_id, asof_date, code)`` 保留最小 id）
    在两侧用同一 MIN(id) 规则对齐后比对（源 SQLite 3,196 → 去重 799）。
"""
from __future__ import annotations

import time
from pathlib import Path

TABLES = (
    "concept_board", "data_meta", "financials", "fund_flow", "macro_indices", "macro_snapshot",
    "margin_trading", "market_breadth", "northbound_flow", "predictions_log", "quality_log",
    "sector_flow", "stock_history", "stock_profile", "stock_spot",
)


class _TableReader:
    """对同一逻辑查询分别在 SQLite / PG 上读并过 shim 的适配器（与 CI 影子测试同口径）。"""

    def __init__(self, engine, *, is_pg: bool):
        self._engine = engine
        self._is_pg = is_pg

    def _q(self, sql: str):
        import pandas as pd
        from sqlalchemy import text

        from db.shim import apply_frame_shim

        with self._engine.sa(read_only=True).connect().execution_options(isolation_level="AUTOCOMMIT") as conn:
            df = pd.read_sql(text(sql), conn)
        return apply_frame_shim(df, is_pg=self._is_pg)

    def read_table(self, table: str):
        return self._q(f"SELECT * FROM {table}")

    def read_pred_dedup(self, _table: str = "predictions_log"):
        return self._q(
            "SELECT * FROM predictions_log WHERE id IN "
            "(SELECT MIN(id) FROM predictions_log GROUP BY model_id, asof_date, code)"
        )


def run_diff(sqlite_path: str, pg_dsn: str, *, tables=TABLES) -> dict:
    """执行一次全量双读比对，返回结构化结果（连接/读取异常由调用方处理，不在此吞掉）。"""
    from db.config import BACKEND_POSTGRES, BACKEND_SQLITE, DBSettings
    from db.engine import Engine
    from db.shadow import ShadowReadRepository

    t0 = time.perf_counter()
    lite = Engine(settings=DBSettings(backend=BACKEND_SQLITE, sqlite_path=Path(sqlite_path)))
    pg = Engine(settings=DBSettings(backend=BACKEND_POSTGRES, pg_dsn=pg_dsn))
    try:
        sr = ShadowReadRepository(
            _TableReader(lite, is_pg=False), _TableReader(pg, is_pg=True),
            allowed_methods=["read_table"], float_tol=1e-9,
        )
        rows: dict = {}
        for t in tables:
            if t == "predictions_log":
                continue
            df = sr.read_table(t)
            rows[t] = int(len(df)) if df is not None else 0
        dedup_sr = ShadowReadRepository(
            _TableReader(lite, is_pg=False), _TableReader(pg, is_pg=True),
            allowed_methods=["read_pred_dedup"],
            keys_by_method={"read_pred_dedup": ["id"]}, float_tol=1e-9,
        )
        if "predictions_log" in tables:
            ddf = dedup_sr.read_pred_dedup()
            rows["predictions_log"] = int(len(ddf)) if ddf is not None else 0
        failures = list(sr.failures) + list(dedup_sr.failures)
        detail = [{
            "label": d.label,
            "rows": [d.row_count_primary, d.row_count_shadow],
            "columns_match": d.columns_match,
            "dtype_mismatches": {str(k): [str(a), str(b)] for k, (a, b) in (d.dtype_mismatches or {}).items()},
            "value_diff_count": d.value_diff_count,
            "samples": d.sample_diffs[:3],
        } for d in failures[:5]]
        return {
            "ok": not failures,
            "tables": len(tables),
            "diffs": len(failures),
            "rows": rows,
            "diff_detail": detail,
            "elapsed_ms": round((time.perf_counter() - t0) * 1000.0, 1),
        }
    finally:
        try:
            lite.dispose()
        except Exception:  # noqa: BLE001
            pass
        try:
            pg.dispose()
        except Exception:  # noqa: BLE001
            pass
