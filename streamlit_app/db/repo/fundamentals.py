# -*- coding: utf-8 -*-
"""FundamentalsRepository（QI-DL-032）：``stock_profile``（个股基本信息 JSON）与 ``financials``（财务指标）。

从 ``QIDataDB.get_stock_profile`` / ``upsert_stock_profile`` / ``upsert_financials`` / ``get_financials`` 抽出。
``ON CONFLICT … DO UPDATE SET x = excluded.x`` 与 ``IN (:mk0, :mk1, …)`` 在 SQLite / PostgreSQL 通用，无需方言分支。
写方法失败时 **抛出**（门面 ``upsert_*`` 的历史契约：rollback + 记 ERROR + raise），与读方法"吞成 None"不同。
"""

from __future__ import annotations

import logging
from datetime import datetime
from typing import Optional

import pandas as pd
from sqlalchemy import text

from db.dialect import date_expr, json_expr, ts_expr
from db.repo.base import Repository
from db.shim import apply_frame_shim, json_loads_flexible

logger = logging.getLogger(__name__)

_GET_PROFILE_SQL = "SELECT data_json FROM stock_profile WHERE code = :code"
_FINANCIALS_SCAN_SQL = "SELECT code, period, metric_key, value FROM financials ORDER BY code, period, metric_key"


def _upsert_profile_sql(is_pg: bool) -> str:
    return f"""INSERT INTO stock_profile (code, data_json, updated_at)
    VALUES (:code, {json_expr('data_json', is_pg)}, {ts_expr('updated_at', is_pg)})
    ON CONFLICT(code) DO UPDATE SET
        data_json=excluded.data_json,
        updated_at=excluded.updated_at"""


def _upsert_financials_sql(is_pg: bool) -> str:
    return f"""INSERT INTO financials (code, period, metric_key, value, unit, source, updated_at)
    VALUES (:code, {date_expr('period', is_pg)}, :metric_key, :value, :unit, :source, {ts_expr('updated_at', is_pg)})
    ON CONFLICT(code, period, metric_key) DO UPDATE SET
        value=excluded.value, unit=excluded.unit,
        source=excluded.source, updated_at=excluded.updated_at"""

_DEFAULT_UNIT = "元"
_DEFAULT_SOURCE = "akshare.stock_financial_abstract"


def _now_iso() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def financials_params(rows: list, *, now: Optional[str] = None) -> list:
    """``[{code, period, metric_key, value, unit?, source?}, …]`` → 参数字典列表（缺省 unit/source 与历史一致）。"""
    ts = now or _now_iso()
    return [{"code": r["code"], "period": r["period"], "metric_key": r["metric_key"], "value": r["value"],
             "unit": r.get("unit", _DEFAULT_UNIT), "source": r.get("source", _DEFAULT_SOURCE), "updated_at": ts}
            for r in rows]


class FundamentalsRepository(Repository):

    # ------------------------------------------------------------------ stock_profile

    def get_profile(self, code: str) -> Optional[dict]:
        """个股基本信息（``data_json`` 解析后的 dict）；无记录 / 解析失败 → None。"""
        try:
            with self.read() as conn:
                # .mappings()：SA 的 Row 不支持 row["col"] 字符串下标（会抛 TypeError）
                row = conn.execute(text(_GET_PROFILE_SQL), {"code": code}).mappings().first()
        except Exception as e:
            logger.warning("读取 stock_profile 失败 (%s): %s", code, e)
            return None
        if row is None:
            return None
        return json_loads_flexible(row["data_json"])

    def upsert_profile(self, code: str, data_json: str, *, now: Optional[str] = None) -> None:
        """写入/更新个股基本信息；失败抛出。"""
        try:
            with self.write() as conn:
                conn.execute(text(_upsert_profile_sql(self.is_pg)),
                             {"code": code, "data_json": data_json, "updated_at": now or _now_iso()})
        except Exception as e:
            logger.error("upsert_stock_profile 失败 (%s): %s", code, e)
            raise
        logger.debug("upsert_stock_profile (%s): 完成", code)

    # ------------------------------------------------------------------ financials（语义层绑定表）

    def upsert_financials(self, rows: list, *, now: Optional[str] = None) -> int:
        """批量写入财务指标行（主键 (code, period, metric_key) 冲突即覆盖）；失败抛出。返回写入行数。"""
        if not rows:
            return 0
        payload = financials_params(rows, now=now)
        try:
            with self.write() as conn:
                conn.execute(text(_upsert_financials_sql(self.is_pg)), payload)
        except Exception as e:
            logger.error("upsert_financials 失败: %s", e)
            raise
        logger.info("upsert_financials: 写入 %d 行", len(rows))
        return len(payload)

    def scan_financials(self) -> Optional[pd.DataFrame]:
        """全表 ``financials`` 的 4 个建模列（code, period, metric_key, value；跨后端，含 shim）。

        QI-DL-061 内容寻址特征层的财务因子输入：全量行一次性读出（库内 ~4.7k 行），
        供特征层做内容哈希与披露对齐。空表 → ``None``。
        """
        try:
            with self.read() as conn:
                df = pd.read_sql(text(_FINANCIALS_SCAN_SQL), conn)
        except Exception as e:
            logger.warning("scan_financials 失败: %s", e)
            return None
        df = apply_frame_shim(df, is_pg=self.is_pg)
        return None if df.empty else df

    def get_financials(self, code: str, metric_keys: Optional[list] = None,
                       limit: int = 8) -> Optional[pd.DataFrame]:
        """个股财务指标，``ORDER BY metric_key, period DESC``，每个指标只保留最近 ``limit`` 期；空 → None。"""
        params: dict = {"code": code}
        if metric_keys:
            # 标识符不能绑定：IN 列表按位置生成命名参数（SQLite / PG 通用）
            marks = ",".join(f":mk{i}" for i in range(len(metric_keys)))
            params.update({f"mk{i}": k for i, k in enumerate(metric_keys)})
            sql = (f"SELECT * FROM financials WHERE code = :code AND metric_key IN ({marks}) "
                   "ORDER BY metric_key, period DESC")
        else:
            sql = "SELECT * FROM financials WHERE code = :code ORDER BY metric_key, period DESC"
        try:
            with self.read() as conn:
                df = pd.read_sql(text(sql), conn, params=params)
        except Exception as e:
            logger.warning("读取 financials 失败 (%s): %s", code, e)
            return None
        df = apply_frame_shim(df, is_pg=self.is_pg)
        if df.empty:
            return None
        return df.groupby("metric_key", group_keys=False).head(limit)
