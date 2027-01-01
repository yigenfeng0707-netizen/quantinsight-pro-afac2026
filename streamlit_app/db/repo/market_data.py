# -*- coding: utf-8 -*-
"""MarketDataRepository（QI-DL-032）：行情 / 资金流 / 宏观 / 市场宽度。

从 ``QIDataDB`` 的读方法（get_stock_spot / get_stock_history / get_history_stats / history_has_code /
get_spot_from_history_latest / get_northbound_flow / get_sector_flow / get_macro_indices / get_fund_flow /
get_concept_board / get_market_breadth / get_macro_snapshot / get_margin_trading）与写方法（upsert_*）抽出。

读方法统一契约：失败只记 WARNING 并返回 None（``history_has_code`` 历史上不吞异常，保留）；空表 → None。
写方法契约：``BEGIN IMMEDIATE`` 单事务内"全量替换 + 刷 data_meta"，失败 rollback + 记 ERROR + raise（见下半部分）。
所有 SQL 为 SQLite / PostgreSQL 共有语法（``ON CONFLICT … excluded``、子查询、``LIMIT :n``）。
"""

from __future__ import annotations

import json
import logging
from datetime import datetime, timedelta
from typing import Optional

import pandas as pd
from sqlalchemy import text

from db.repo.base import Repository

logger = logging.getLogger(__name__)

# ------------------------------------------------------------------ 读 SQL

_SPOT_SQL = "SELECT * FROM stock_spot ORDER BY total_mv DESC"
_HISTORY_SQL = "SELECT * FROM stock_history WHERE code = :code AND date >= :start_date ORDER BY date"
_HISTORY_STATS_SQL = (
    ("stock_count", "SELECT COUNT(DISTINCT code) FROM stock_history"),
    ("bar_count", "SELECT COUNT(*) FROM stock_history"),
)
_HISTORY_META_SQL = "SELECT last_updated, source FROM data_meta WHERE table_name = 'stock_history'"
_HAS_CODE_SQL = "SELECT 1 FROM stock_history WHERE code = :code LIMIT 1"
_SPOT_FROM_HISTORY_SQL = """
    SELECT h.code, h.close AS latest_price, h.pct_change AS change_pct,
           h.volume, h.amount, h.turnover AS turnover_rate, h.date AS updated_at
    FROM stock_history h
    INNER JOIN (
        SELECT code, MAX(date) AS max_date FROM stock_history GROUP BY code
    ) t ON h.code = t.code AND h.date = t.max_date
    ORDER BY h.code
"""
_NORTHBOUND_SQL = "SELECT * FROM northbound_flow WHERE date >= :start_date ORDER BY date"
_SECTOR_FLOW_SQL = "SELECT * FROM sector_flow ORDER BY date DESC, net_flow ASC"
_MACRO_INDICES_SQL = "SELECT date, indicator_name, value FROM macro_indices ORDER BY date"
_FUND_FLOW_SQL = "SELECT date, main_flow, retail_flow, north_flow FROM fund_flow ORDER BY date"
_CONCEPT_BOARD_SQL = ("SELECT * FROM concept_board WHERE date = (SELECT MAX(date) FROM concept_board) "
                      "ORDER BY change_pct DESC")
_MARKET_BREADTH_SQL = "SELECT * FROM market_breadth ORDER BY date DESC LIMIT 1"
_MACRO_SNAPSHOT_SQL = "SELECT data_json FROM macro_snapshot ORDER BY date DESC LIMIT 1"
_MARGIN_SQL = "SELECT * FROM margin_trading ORDER BY date"


def _days_ago(days: int) -> str:
    return (datetime.now() - timedelta(days=days)).strftime("%Y-%m-%d")


def _read_df(conn, sql: str, params: Optional[dict] = None) -> pd.DataFrame:
    return pd.read_sql(text(sql), conn, params=params or {})


class MarketDataRepository(Repository):

    # ------------------------------------------------------------------ 行情

    def get_stock_spot(self) -> Optional[pd.DataFrame]:
        """全 A 股实时行情缓存（按总市值降序）；空 → None。V3.13 起不再做表级新鲜度检查。"""
        try:
            with self.read() as conn:
                df = _read_df(conn, _SPOT_SQL)
        except Exception as e:
            logger.warning("读取 stock_spot 失败: %s", e)
            return None
        return None if df.empty else df

    def get_stock_history(self, code: str, days: int = 365) -> Optional[pd.DataFrame]:
        """个股历史行情（回溯 ``days`` 天，按日期升序）；空 → None。V3.11 起按 code 判断有无数据。"""
        try:
            with self.read() as conn:
                df = _read_df(conn, _HISTORY_SQL, {"code": code, "start_date": _days_ago(days)})
        except Exception as e:
            logger.warning("读取 stock_history 失败 (%s): %s", code, e)
            return None
        return None if df.empty else df

    def get_history_stats(self) -> dict:
        """历史 K 线库统计（HS300/ZZ500 等本地缓存）：``{stock_count, bar_count, last_updated, source}``。"""
        empty = {"stock_count": 0, "bar_count": 0, "last_updated": None, "source": None}
        try:
            with self.read() as conn:
                out = {k: int(conn.execute(text(sql)).scalar() or 0) for k, sql in _HISTORY_STATS_SQL}
                meta = conn.execute(text(_HISTORY_META_SQL)).mappings().first()
        except Exception as e:
            logger.warning("get_history_stats 失败: %s", e)
            return dict(empty)
        out["last_updated"] = meta["last_updated"] if meta else None
        out["source"] = meta["source"] if meta else "qveris"
        return out

    def history_has_code(self, code: str) -> bool:
        """该股票在 K 线库里是否有数据（历史上不吞异常，保留）。"""
        with self.read() as conn:
            return conn.execute(text(_HAS_CODE_SQL), {"code": str(code).strip()}).first() is not None

    def get_spot_from_history_latest(self) -> Optional[pd.DataFrame]:
        """用每只股票的最新一根 K 线构造行情快照（stock_spot 为空时的 UI 兜底）；空 → None。"""
        try:
            with self.read() as conn:
                df = _read_df(conn, _SPOT_FROM_HISTORY_SQL)
        except Exception as e:
            logger.warning("get_spot_from_history_latest 失败: %s", e)
            return None
        if df is None or df.empty:
            return None
        df["name"] = df["code"]
        return df

    # ------------------------------------------------------------------ 资金流 / 北向 / 两融

    def get_northbound_flow(self, days: int = 30) -> Optional[pd.DataFrame]:
        """北向资金（回溯 ``days`` 天，按日期升序）；空 → None。"""
        try:
            with self.read() as conn:
                df = _read_df(conn, _NORTHBOUND_SQL, {"start_date": _days_ago(days)})
        except Exception as e:
            logger.warning("读取 northbound_flow 失败: %s", e)
            return None
        return None if df.empty else df

    def get_sector_flow(self) -> Optional[pd.DataFrame]:
        """板块资金流（日期降序、净流入升序）；空 → None。"""
        try:
            with self.read() as conn:
                df = _read_df(conn, _SECTOR_FLOW_SQL)
        except Exception as e:
            logger.warning("读取 sector_flow 失败: %s", e)
            return None
        return None if df.empty else df

    def get_margin_trading(self) -> Optional[pd.DataFrame]:
        """融资融券（按日期升序）；空 → None。"""
        try:
            with self.read() as conn:
                df = _read_df(conn, _MARGIN_SQL)
        except Exception as e:
            logger.warning("读取 margin_trading 失败: %s", e)
            return None
        return None if df.empty else df

    # ------------------------------------------------------------------ 宏观 / 板块 / 宽度

    def get_macro_indices(self) -> Optional[dict]:
        """宏观指数：``{indicator_name: {date: value, …}, …}``；空 → None。"""
        try:
            with self.read() as conn:
                rows = conn.execute(text(_MACRO_INDICES_SQL)).mappings().all()
        except Exception as e:
            logger.warning("读取 macro_indices 失败: %s", e)
            return None
        if not rows:
            return None
        result: dict = {}
        for row in rows:
            result.setdefault(row["indicator_name"], {})[row["date"]] = row["value"]
        return result

    def get_fund_flow(self) -> Optional[dict]:
        """资金流向：``{date: {main_flow, retail_flow, north_flow}, …}``；空 → None。"""
        try:
            with self.read() as conn:
                rows = conn.execute(text(_FUND_FLOW_SQL)).mappings().all()
        except Exception as e:
            logger.warning("读取 fund_flow 失败: %s", e)
            return None
        if not rows:
            return None
        return {row["date"]: {"main_flow": row["main_flow"], "retail_flow": row["retail_flow"],
                              "north_flow": row["north_flow"]} for row in rows}

    def get_concept_board(self) -> Optional[pd.DataFrame]:
        """最新概念板块（涨跌幅降序）；空 → None。"""
        try:
            with self.read() as conn:
                df = _read_df(conn, _CONCEPT_BOARD_SQL)
        except Exception as e:
            logger.warning("读取 concept_board 失败: %s", e)
            return None
        return None if df.empty else df

    def get_market_breadth(self) -> Optional[dict]:
        """最新市场宽度统计（一行 → dict）；空 → None。"""
        try:
            with self.read() as conn:
                row = conn.execute(text(_MARKET_BREADTH_SQL)).mappings().first()
        except Exception as e:
            logger.warning("读取 market_breadth 失败: %s", e)
            return None
        return dict(row) if row is not None else None

    def get_macro_snapshot(self) -> Optional[dict]:
        """宏观快照（最新一行的 ``data_json`` 解析后）；空 / 坏 JSON → None。"""
        try:
            with self.read() as conn:
                row = conn.execute(text(_MACRO_SNAPSHOT_SQL)).mappings().first()
        except Exception as e:
            logger.warning("读取 macro_snapshot 失败: %s", e)
            return None
        if row is None:
            return None
        try:
            return json.loads(row["data_json"])
        except (json.JSONDecodeError, KeyError, TypeError):
            return None
