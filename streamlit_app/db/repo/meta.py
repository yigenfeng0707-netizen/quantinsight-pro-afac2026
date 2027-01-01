# -*- coding: utf-8 -*-
"""MetaRepository（QI-DL-032）：``data_meta`` 表级新鲜度（``last_updated`` / ``row_count`` / ``source``）
与 ``quality_log`` 质量门禁结果。

从 ``QIDataDB.get_freshness`` / ``refresh_meta`` / ``_write_meta`` / ``log_quality`` / ``get_quality_log`` 抽出。
``upsert`` 的 SQL 用 ``:name`` 参数，**裸 sqlite3 连接原生支持**，所以 ``features.sqlite_data_layer._write_meta``
（仍在其它 upsert 的事务内被调用）与仓库共用同一份 ``UPSERT_META_SQL``——迁移期不出现两份语义。

``ON CONFLICT … DO UPDATE SET x = excluded.x`` 为 SQLite 与 PostgreSQL 共有语法，本文件无需方言分支。
"""

from __future__ import annotations

import json
import logging
import re
from datetime import datetime
from typing import Optional

import pandas as pd
from sqlalchemy import Connection, text

from db.dialect import json_expr, ts_expr
from db.repo.base import Repository
from db.shim import apply_frame_shim, ts_to_str
from db.timeutil import parse_ts

logger = logging.getLogger(__name__)

# 表名是标识符、不能走参数绑定：只允许安全字符（refresh 用它拼 COUNT(*)）
_IDENTIFIER = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")

GET_FRESHNESS_SQL = "SELECT last_updated, row_count FROM data_meta WHERE table_name = :table_name"
UPSERT_META_SQL = """INSERT INTO data_meta (table_name, last_updated, row_count, source)
    VALUES (:table_name, :last_updated, :row_count, :source)
    ON CONFLICT(table_name) DO UPDATE SET
        last_updated=excluded.last_updated,
        row_count=excluded.row_count,
        source=excluded.source"""
LOG_QUALITY_SQL = "INSERT INTO quality_log (ts, overall, details_json) VALUES (:ts, :overall, :details_json)"
GET_QUALITY_LOG_SQL = "SELECT ts, overall, details_json FROM quality_log ORDER BY id DESC LIMIT :limit"


def upsert_meta_sql(is_pg: bool) -> str:
    """``is_pg=False`` 返回与裸 sqlite3 共用的 ``UPSERT_META_SQL``（逐字不变）。"""
    if not is_pg:
        return UPSERT_META_SQL
    return f"""INSERT INTO data_meta (table_name, last_updated, row_count, source)
    VALUES (:table_name, {ts_expr('last_updated', True)}, :row_count, :source)
    ON CONFLICT(table_name) DO UPDATE SET
        last_updated=excluded.last_updated,
        row_count=excluded.row_count,
        source=excluded.source"""


def log_quality_sql(is_pg: bool) -> str:
    if not is_pg:
        return LOG_QUALITY_SQL
    return (f"INSERT INTO quality_log (ts, overall, details_json) "
            f"VALUES ({ts_expr('ts', True)}, :overall, {json_expr('details_json', True, jsonb=True)})")

_EMPTY_FRESHNESS = {"last_updated": None, "row_count": None, "age_minutes": None}


def _now_iso() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def meta_params(table_name: str, row_count: int, source: str = "akshare", *,
                now: Optional[str] = None) -> dict:
    """``UPSERT_META_SQL`` 的参数字典（SA ``text()`` 与裸 sqlite3 连接通用）。"""
    return {"table_name": table_name, "last_updated": now or _now_iso(),
            "row_count": int(row_count), "source": source}


def upsert(conn: Connection, table_name: str, row_count: int, source: str = "akshare",
           *, now: Optional[str] = None, is_pg: bool = False) -> None:
    """在**调用方当前写事务内** upsert 一行 data_meta（不 commit）。``is_pg`` 默认 False 兼容既有调用。"""
    conn.execute(text(upsert_meta_sql(is_pg)), meta_params(table_name, row_count, source, now=now))


class MetaRepository(Repository):

    def get_freshness(self, table_name: str) -> dict:
        """``{"last_updated": str|None, "row_count": int|None, "age_minutes": float|None}``。

        读失败或表无记录 → 三键皆 None（门面 ``QIDataDB.get_freshness`` 的历史契约）。
        ``age_minutes`` 经 ``db.timeutil.parse_ts`` 兼容 'YYYY-MM-DD HH:MM:SS' / ISO-T / 带微秒三种 TEXT 时间戳（A1）。
        """
        try:
            with self.read() as conn:
                row = conn.execute(text(GET_FRESHNESS_SQL), {"table_name": table_name}).mappings().fetchone()
        except Exception as e:
            logger.warning("读取 data_meta 失败 (%s): %s", table_name, e)
            return dict(_EMPTY_FRESHNESS)
        if row is None:
            return dict(_EMPTY_FRESHNESS)

        last_updated_str = ts_to_str(row["last_updated"])
        age_minutes = None
        if last_updated_str:
            try:
                last_updated = parse_ts(last_updated_str)
            except (ValueError, TypeError):  # QI-DL-034：非文本时间类型/格式不炸出 get_freshness
                last_updated = None
            if last_updated is not None:
                age_minutes = (datetime.now() - last_updated).total_seconds() / 60.0
        return {"last_updated": last_updated_str, "row_count": row["row_count"], "age_minutes": age_minutes}

    def refresh(self, table_name: str, source: str = "akshare") -> int:
        """按表级 ``COUNT(*)`` 刷新 ``data_meta.row_count``（A2：行数是表级总数，不能用单只股票行数）。返回该总数。"""
        if not _IDENTIFIER.match(table_name):
            raise ValueError(f"data_meta.refresh：非法表名 {table_name!r}")
        with self.write() as conn:
            total = int(conn.execute(text(f"SELECT COUNT(*) FROM {table_name}")).scalar())
            upsert(conn, table_name, total, source, is_pg=self.is_pg)
        return total

    # ------------------------------------------------------------------ quality_log（数据质量门禁结果）

    def log_quality(self, overall: str, details: dict, *, now: Optional[str] = None) -> None:
        """写一条质量门禁结果（production_check / data_quality 调用）。失败只记日志不抛（门面历史契约）。"""
        try:
            with self.write() as conn:
                conn.execute(text(log_quality_sql(self.is_pg)),
                             {"ts": now or _now_iso(), "overall": overall,
                              "details_json": json.dumps(details, ensure_ascii=False)})
        except Exception as e:
            logger.error("log_quality 失败: %s", e)

    def get_quality_log(self, limit: int = 10) -> Optional[pd.DataFrame]:
        """最近 N 条质量门禁结果（治理页展示用）；空 → None。"""
        try:
            with self.read() as conn:
                df = pd.read_sql(text(GET_QUALITY_LOG_SQL), conn, params={"limit": int(limit)})
        except Exception as e:
            logger.warning("读取 quality_log 失败: %s", e)
            return None
        df = apply_frame_shim(df, is_pg=self.is_pg)
        return None if df.empty else df
