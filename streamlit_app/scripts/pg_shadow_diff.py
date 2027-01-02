#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""线上影子比对（QI-DL-052 / DoD 6）：SQLite 副本 vs PostgreSQL 后端逐表双读 0 值差。

复用 QI-DL-038 的 ``db.shadow.ShadowReadRepository``（只读代理 + 行数/列/dtype/行多重集/规范化哈希
比对，浮点容差 1e-9）与 ``db.shim.apply_frame_shim``（PG → SQLite legacy 形状），对 qi_data 的
**15 张表**做一次全量双读比对：

  - 14 张表按 ``SELECT * FROM <table>`` 逐表比对（行多重集，不依赖行序）；
  - ``predictions_log`` 按 02_migrate 的 D4 书面决定（按 ``(model_id, asof_date, code)`` 保留最小 id）
    在两侧用同一 MIN(id) 规则对齐后比对（源 SQLite 3,196 → 去重 799）。

在 PG 模式下由 entrypoint 在 ``pg_bootstrap.py --start`` 之后、Streamlit 启动之前跑一次（此时 PG 为
快照还原后的静止状态），输出单行结构化日志::

    [shadow] {"ok":true,"tables":15,"diffs":0,"rows":{...},"elapsed_ms":1234}

``ok=false`` 时退出码 1（不阻断启动：entrypoint 以 ``|| echo ...`` 忽略，但日志与退出码可被工作流/探针捕获）。

用法::

    python scripts/pg_shadow_diff.py --sqlite data/qi_data.db --pg-dsn postgresql://...
    python scripts/pg_shadow_diff.py            # 缺省取 QI_PG_DSN / QI_PG_RO_DSN，sqlite 取 resolve_db_path()
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
from pathlib import Path

APP_DIR = Path(__file__).resolve().parent.parent
if str(APP_DIR) not in sys.path:
    sys.path.insert(0, str(APP_DIR))

PREFIX = "[shadow]"

TABLES = (
    "concept_board", "data_meta", "financials", "fund_flow", "macro_indices", "macro_snapshot",
    "margin_trading", "market_breadth", "northbound_flow", "predictions_log", "quality_log",
    "sector_flow", "stock_history", "stock_profile", "stock_spot",
)


def resolve_pg_dsn(explicit: "str | None" = None) -> str:
    """显式 > QI_PG_DSN > QI_PG_RO_DSN > 由 QI_PG_ADMIN_PW 拼 admin DSN。"""
    if explicit:
        return explicit
    env = os.environ
    for key in ("QI_PG_DSN", "QI_PG_RO_DSN"):
        if env.get(key):
            return env[key]
    pw = env.get("QI_PG_ADMIN_PW")
    if pw:
        port = env.get("QI_PG_PORT", "5432")
        db = env.get("QI_PG_DB", "qi")
        return f"postgresql://postgres:{pw}@127.0.0.1:{port}/{db}"
    return ""


def resolve_sqlite_path(explicit: "str | None" = None) -> str:
    if explicit:
        return explicit
    from features.sqlite_data_layer import resolve_db_path
    return str(resolve_db_path())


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
    """执行一次全量双读比对，返回结构化结果（不抛业务异常；连接错误由调用方处理）。"""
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


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="QuantInsight 线上影子比对（SQLite vs PG 逐表 0 值差）")
    ap.add_argument("--sqlite", default="", help="SQLite 库路径（缺省 resolve_db_path()）")
    ap.add_argument("--pg-dsn", default="", help="PG 连接串（缺省 QI_PG_DSN/QI_PG_RO_DSN/由 QI_PG_ADMIN_PW 拼装）")
    ap.add_argument("--json", dest="json_out", default="", help="结果另存 JSON 文件（可选）")
    args = ap.parse_args(argv)

    pg_dsn = resolve_pg_dsn(args.pg_dsn)
    if not pg_dsn:
        print(PREFIX + " " + json.dumps({"ok": False, "error": "pg_dsn_missing"}, ensure_ascii=False), flush=True)
        return 2
    sqlite_path = resolve_sqlite_path(args.sqlite or None)
    try:
        result = run_diff(sqlite_path, pg_dsn)
    except Exception as e:  # noqa: BLE001 - 连接/读取异常如实输出，不泄露连接串
        msg = str(e).replace(pg_dsn, "<dsn>")
        result = {"ok": False, "error": f"{type(e).__name__}: {msg[:300]}"}
    result.setdefault("ts", time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()))
    print(PREFIX + " " + json.dumps(result, ensure_ascii=False, separators=(",", ":")), flush=True)
    if args.json_out:
        try:
            Path(args.json_out).write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
        except OSError:
            pass
    return 0 if result.get("ok") else 1


if __name__ == "__main__":
    sys.exit(main())
