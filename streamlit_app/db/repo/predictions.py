# -*- coding: utf-8 -*-
"""PredictionsRepository（QI-DL-032）：``predictions_log`` 模型预测日志。

从 ``QIDataDB.log_predictions_batch`` / ``get_predictions`` / ``_predictions_log_has_unique_index`` 抽出。
幂等键 ``(model_id, code, asof_date)`` 依赖唯一索引 ``ux_predictions_log_key``（A3 迁移在 ``QIDataDB._init_db`` 建）；
索引缺失（迁移被中止）时回退为追加写并告警，行为同旧实现。
"""

from __future__ import annotations

import logging
from datetime import datetime
from typing import Optional

import pandas as pd
from sqlalchemy import text

from db.dialect import date_expr, ts_expr
from db.repo.base import Repository
from db.shim import apply_frame_shim

logger = logging.getLogger(__name__)

PREDLOG_UNIQUE_INDEX = "ux_predictions_log_key"
PREDLOG_PG_CONSTRAINT = "predictions_log_uniq"   # 01_schema.sql 中的 UNIQUE (model_id, asof_date, code) 约束名


def _append_sql(is_pg: bool) -> str:
    return (f"INSERT INTO predictions_log (ts, model_id, code, asof_date, pred_20d) "
            f"VALUES ({ts_expr('ts', is_pg)}, :model_id, :code, {date_expr('asof_date', is_pg)}, :pred_20d)")


# 幂等 upsert：COALESCE 保住旧值，不因新批次的 NULL 擦掉已有预测
def _upsert_sql(is_pg: bool) -> str:
    return f"""INSERT INTO predictions_log (ts, model_id, code, asof_date, pred_20d)
    VALUES ({ts_expr('ts', is_pg)}, :model_id, :code, {date_expr('asof_date', is_pg)}, :pred_20d)
    ON CONFLICT(model_id, code, asof_date) DO UPDATE SET
        ts=excluded.ts,
        pred_20d=COALESCE(excluded.pred_20d, predictions_log.pred_20d)"""


# SQLite 专属：探测 ux_predictions_log_key 索引；PG 侧探测 01_schema.sql 建的唯一约束（同名索引自动建）
_HAS_INDEX_SQLITE = "SELECT 1 FROM sqlite_master WHERE type='index' AND name=:name"
_HAS_CONSTRAINT_PG = "SELECT 1 FROM pg_constraint WHERE conname = :name AND contype = 'u'"


def _now_iso() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def has_unique_index(conn, *, is_pg: bool = False) -> bool:
    """唯一索引/约束是否就绪（决定 upsert 还是回退追加）。默认 sqlite 保持原签名行为。"""
    sql, name = ((_HAS_CONSTRAINT_PG, PREDLOG_PG_CONSTRAINT) if is_pg
                 else (_HAS_INDEX_SQLITE, PREDLOG_UNIQUE_INDEX))
    return conn.execute(text(sql), {"name": name}).first() is not None


# QI-DL-065：PG 写侧 binary COPY 契约（TEMP staging → INSERT ... ON CONFLICT 幂等）
_COPY_COLS = ("ts", "model_id", "code", "asof_date", "pred_20d")
_COPY_KINDS = ("timestamptz", "text", "text", "date", "float8")
_COPY_MIN_ROWS = 50   # 小于此行数走 executemany，避免 TEMP 表开销


class PredictionsRepository(Repository):

    def _log_batch_copy_pg(self, payload: list[dict], ts) -> None:
        """PG binary COPY → TEMP staging → 幂等 UPSERT（单事务）。

        同样以 ``(model_id, code, asof_date)`` 为幂等键；``COALESCE`` 保住旧值
        不因新批次的 NULL 擦掉已有预测。事务退出 TEMP 表自动 DROP（ON COMMIT DROP）。
        """
        from db.pg_copy import copy_rows_binary
        with self.write() as conn:
            conn.exec_driver_sql(
                "CREATE TEMP TABLE _qi_pred_stage ("
                "ts timestamptz, model_id text, code text, asof_date date, pred_20d double precision) "
                "ON COMMIT DROP")
            rows = [(ts, p["model_id"], p["code"], p["asof_date"], p["pred_20d"])
                    for p in payload]
            copy_rows_binary(conn, "_qi_pred_stage", list(_COPY_COLS), list(_COPY_KINDS), rows)
            if not has_unique_index(conn, is_pg=True):
                logger.warning("predictions_log 缺少唯一约束 %s（A3 迁移被中止），COPY 回退追加写入 %d 行",
                               PREDLOG_PG_CONSTRAINT, len(payload))
                conn.exec_driver_sql(
                    "INSERT INTO predictions_log (ts, model_id, code, asof_date, pred_20d) "
                    "SELECT ts, model_id, code, asof_date, pred_20d FROM _qi_pred_stage")
            else:
                conn.exec_driver_sql(
                    "INSERT INTO predictions_log (ts, model_id, code, asof_date, pred_20d) "
                    "SELECT ts, model_id, code, asof_date, pred_20d FROM _qi_pred_stage "
                    "ON CONFLICT(model_id, code, asof_date) DO UPDATE SET "
                    "ts=excluded.ts, "
                    "pred_20d=COALESCE(excluded.pred_20d, predictions_log.pred_20d)")

    def log_batch(self, model_id: str, rows: list, *, now: Optional[str] = None) -> int:
        """批量落预测（A3：单事务 upsert，``ON CONFLICT(model_id, code, asof_date) DO UPDATE``）。

        docstring 原本就承诺"同 model+code+asof 覆盖"，历史实现却是裸 INSERT（每次渲染追加 800–3200 行）。
        QI-DL-065：PG 后端大批量（>=50 行）走 binary COPY → TEMP staging → 同一幂等 UPSERT；
        小批量与 SQLite 沿用 executemany。索引缺失时回退追加写并告警。
        异常只记日志不抛（门面 ``QIDataDB.log_predictions`` 的历史契约）。返回尝试写入的行数。
        """
        if not rows:
            return 0
        ts = now or _now_iso()
        payload = [{"ts": ts, "model_id": model_id, "code": c, "asof_date": d, "pred_20d": p}
                   for c, d, p in rows]
        try:
            if self.is_pg and len(payload) >= _COPY_MIN_ROWS:
                from db.shim import CN_TZ
                ts_val = datetime.now(CN_TZ) if now is None else now
                self._log_batch_copy_pg(payload, ts_val)
            else:
                with self.write() as conn:
                    if has_unique_index(conn, is_pg=self.is_pg):
                        conn.execute(text(_upsert_sql(self.is_pg)), payload)
                    else:
                        logger.warning("predictions_log 缺少唯一索引/约束（A3 迁移被中止），本次回退为追加写入 %d 行",
                                       len(payload))
                        conn.execute(text(_append_sql(self.is_pg)), payload)
        except Exception as e:
            logger.error("log_predictions 失败: %s", e)
        return len(payload)

    def get(self, model_id: Optional[str] = None, limit: int = 50000) -> Optional[pd.DataFrame]:
        """读取最近 N 条预测日志（``ORDER BY id DESC``；监控页对齐实现收益用）。空 → None。"""
        sql = "SELECT * FROM predictions_log"
        params: dict = {"limit": int(limit)}
        if model_id:
            sql += " WHERE model_id = :model_id"
            params["model_id"] = model_id
        sql += " ORDER BY id DESC LIMIT :limit"
        try:
            with self.read() as conn:
                df = pd.read_sql(text(sql), conn, params=params)
        except Exception as e:
            logger.warning("读取 predictions_log 失败: %s", e)
            return None
        df = apply_frame_shim(df, is_pg=self.is_pg)
        return None if df.empty else df
