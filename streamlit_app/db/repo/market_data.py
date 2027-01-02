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
import os
import re
from datetime import datetime, timedelta
from typing import Optional

import pandas as pd
from sqlalchemy import text

from db.dialect import date_expr, insert_into_sql
from db.repo.base import Repository
from db.repo.meta import upsert as meta_upsert   # 写事务内刷 data_meta（同一连接）
from db.shim import apply_dict_shim, apply_frame_shim, date_to_str, json_loads_flexible, ts_to_str

logger = logging.getLogger(__name__)

# 多源日期归一（QI-DL-060）：akshare 融资融券返回 ``20261231``、宏观返回 ``2008年12月份``、直连返回
# ``2024-01-03 15:00:00`` 等；PG 的 ``date`` 列不接受非 ISO 文本，统一归一为 ``YYYY-MM-DD``，无法识别返回 None。
_YMD8_RE = re.compile(r"^(\d{4})(\d{2})(\d{2})$")
_YMD_RE = re.compile(r"^(\d{4})[-/](\d{1,2})[-/](\d{1,2})")
_YM_CN_RE = re.compile(r"^(\d{4})年(\d{1,2})月")
_YM_RE = re.compile(r"^(\d{4})[-/](\d{1,2})$")


def norm_date_str(v) -> Optional[str]:
    """把多源日期文本归一为 ISO ``YYYY-MM-DD``；空 / 不可识别返回 None。"""
    if v is None:
        return None
    if isinstance(v, datetime):
        return v.strftime("%Y-%m-%d")
    s = str(v).strip()
    if not s or s.lower() in ("nan", "nat", "none"):
        return None
    m = _YMD8_RE.match(s)
    if m:
        return f"{m.group(1)}-{m.group(2)}-{m.group(3)}"
    m = _YMD_RE.match(s)
    if m:
        return f"{m.group(1)}-{int(m.group(2)):02d}-{int(m.group(3)):02d}"
    m = _YM_CN_RE.match(s)
    if m:
        return f"{m.group(1)}-{int(m.group(2)):02d}-01"
    m = _YM_RE.match(s)
    if m:
        return f"{m.group(1)}-{int(m.group(2)):02d}-01"
    return None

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


def _read_df(conn, sql: str, params: Optional[dict] = None, *, is_pg: bool = False) -> pd.DataFrame:
    df = pd.read_sql(text(sql), conn, params=params or {})
    return apply_frame_shim(df, is_pg=is_pg)


class MarketDataRepository(Repository):

    # ------------------------------------------------------------------ 行情

    def get_stock_spot(self) -> Optional[pd.DataFrame]:
        """全 A 股实时行情缓存（按总市值降序）；空 → None。V3.13 起不再做表级新鲜度检查。"""
        try:
            with self.read() as conn:
                df = _read_df(conn, _SPOT_SQL, is_pg=self.is_pg)
        except Exception as e:
            logger.warning("读取 stock_spot 失败: %s", e)
            return None
        return None if df.empty else df

    def get_stock_history(self, code: str, days: int = 365) -> Optional[pd.DataFrame]:
        """个股历史行情（回溯 ``days`` 天，按日期升序）；空 → None。V3.11 起按 code 判断有无数据。"""
        sql = (_HISTORY_SQL if not self.is_pg else
               f"SELECT * FROM stock_history WHERE code = :code AND date >= {date_expr('start_date', True)} ORDER BY date")
        try:
            with self.read() as conn:
                df = _read_df(conn, sql, {"code": code, "start_date": _days_ago(days)}, is_pg=self.is_pg)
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
        out["last_updated"] = ts_to_str(meta["last_updated"]) if meta else None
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
                df = _read_df(conn, _SPOT_FROM_HISTORY_SQL, is_pg=self.is_pg)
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
        sql = (_NORTHBOUND_SQL if not self.is_pg else
               f"SELECT * FROM northbound_flow WHERE date >= {date_expr('start_date', True)} ORDER BY date")
        try:
            with self.read() as conn:
                df = _read_df(conn, sql, {"start_date": _days_ago(days)}, is_pg=self.is_pg)
        except Exception as e:
            logger.warning("读取 northbound_flow 失败: %s", e)
            return None
        return None if df.empty else df

    def get_sector_flow(self) -> Optional[pd.DataFrame]:
        """板块资金流（日期降序、净流入升序）；空 → None。"""
        try:
            with self.read() as conn:
                df = _read_df(conn, _SECTOR_FLOW_SQL, is_pg=self.is_pg)
        except Exception as e:
            logger.warning("读取 sector_flow 失败: %s", e)
            return None
        return None if df.empty else df

    def get_margin_trading(self) -> Optional[pd.DataFrame]:
        """融资融券（按日期升序）；空 → None。"""
        try:
            with self.read() as conn:
                df = _read_df(conn, _MARGIN_SQL, is_pg=self.is_pg)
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
            result.setdefault(row["indicator_name"], {})[date_to_str(row["date"])] = row["value"]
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
        return {date_to_str(row["date"]): {"main_flow": row["main_flow"], "retail_flow": row["retail_flow"],
                                          "north_flow": row["north_flow"]} for row in rows}

    def get_concept_board(self) -> Optional[pd.DataFrame]:
        """最新概念板块（涨跌幅降序）；空 → None。"""
        try:
            with self.read() as conn:
                df = _read_df(conn, _CONCEPT_BOARD_SQL, is_pg=self.is_pg)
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
        return apply_dict_shim(dict(row), is_pg=self.is_pg) if row is not None else None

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
        return json_loads_flexible(row["data_json"])

    # ==================================================================
    # 写侧：全量替换 / 跳过已有日期追加 / 逐行 ON CONFLICT upsert
    # 所有方法：BEGIN IMMEDIATE 单事务内"写数据 + 刷 data_meta"，失败 rollback + 记 ERROR + raise。
    # legacy 把 _update_meta 放在独立事务里（数据已提交而 meta 过期的窗口），这里并入同一事务——终态相同、更安全。
    # ==================================================================

    # ---- 列映射（akshare 中文列 / Baostock·直连 API 英文列）----

    _SPOT_COL_MAP = {
        "代码": "code", "名称": "name", "最新价": "latest_price", "涨跌幅": "change_pct",
        "市盈率-动态": "pe_ttm", "市净率": "pb", "总市值": "total_mv", "换手率": "turnover_rate",
        "成交额": "amount", "60日涨跌幅": "change_pct_60d",
    }
    _SPOT_ENGLISH_OVERRIDES = {
        "code": "code", "name": "name", "close": "latest_price", "latest_price": "latest_price",
        "change_pct": "change_pct", "pctChg": "change_pct", "turnover_rate": "turnover_rate",
        "turn": "turnover_rate", "amount": "amount", "total_mv": "total_mv",
    }
    _SPOT_COLS = ["code", "name", "latest_price", "change_pct", "pe_ttm", "pb",
                  "total_mv", "turnover_rate", "amount", "change_pct_60d", "updated_at"]

    _HISTORY_COL_MAP = {
        "日期": "date", "开盘": "open", "收盘": "close", "最高": "high", "最低": "low",
        "成交量": "volume", "成交额": "amount", "涨跌幅": "pct_change", "换手率": "turnover",
        "date": "date", "open": "open", "close": "close", "high": "high", "low": "low",
        "volume": "volume", "amount": "amount", "pct_change": "pct_change", "turnover": "turnover",
    }
    _HISTORY_COLS = ["code", "date", "open", "close", "high", "low", "volume", "amount", "pct_change", "turnover"]

    _NORTHBOUND_COL_MAP = {"日期": "date", "当日净流入": "net_flow", "当日成交净买额": "net_flow",
                           "沪股通净流入": "sh_flow", "深股通净流入": "sz_flow"}
    _NORTHBOUND_ALT_MAP = {"date": "date", "north_net": "net_flow", "sh_net": "sh_flow", "sz_net": "sz_flow"}
    _NORTHBOUND_COLS = ["date", "net_flow", "sh_flow", "sz_flow"]

    _SECTOR_COL_MAP = {"板块名称": "sector_name", "名称": "sector_name", "行业": "sector_name",
                       "涨跌幅": "change_pct", "行业-涨跌幅": "change_pct",
                       "净流入": "net_flow", "主力净流入": "net_flow", "净额": "net_flow",
                       "领涨股": "lead_stock", "领涨股票": "lead_stock"}
    _SECTOR_ALT_MAP = {"sector_name": "sector_name", "change_pct": "change_pct", "net_amount": "net_flow", "lead_stock": "lead_stock"}
    _SECTOR_COLS = ["sector_name", "change_pct", "net_flow", "lead_stock"]

    _MARGIN_COL_MAP = {"日期": "date", "信用交易日期": "date", "融资买入额": "buy_amount",
                        "融资偿还额": "sell_amount", "融资余额": "balance"}
    _MARGIN_ALT_MAP = {"date": "date", "buy_amount": "buy_amount", "sell_amount": "sell_amount", "balance": "balance"}
    _MARGIN_COLS = ["date", "buy_amount", "sell_amount", "balance"]

    _CONCEPT_COL_MAP = {"板块名称": "board_name", "名称": "board_name", "涨跌幅": "change_pct",
                        "净流入": "net_flow", "主力净流入": "net_flow", "领涨股票": "lead_stock", "领涨股": "lead_stock"}
    _CONCEPT_ALT_MAP = {"board_name": "board_name", "change_pct": "change_pct", "net_flow": "net_flow", "lead_stock": "lead_stock"}
    _CONCEPT_COLS = ["board_name", "change_pct", "net_flow", "lead_stock"]

    # ---- SQL ----

    # 写 SQL：由 insert_into_sql 统一生成 INSERT + VALUES 的 date/ts/json 方言 CAST（QI-DL-033），
    # 替代 pandas to_sql（PG 下类型推断/参数 OID 不稳，且北向 SELECT+isin 在 PG date 类型下比对失效）。
    _SPOT_UPSERT_TAIL = """ON CONFLICT(code) DO UPDATE SET
            name=excluded.name, latest_price=excluded.latest_price, change_pct=excluded.change_pct,
            pe_ttm=excluded.pe_ttm, pb=excluded.pb, total_mv=excluded.total_mv,
            turnover_rate=excluded.turnover_rate, amount=excluded.amount,
            change_pct_60d=excluded.change_pct_60d, updated_at=excluded.updated_at"""

    @staticmethod
    def _upsert_history_sql(is_pg: bool) -> str:
        d = date_expr("date", is_pg)
        return f"""INSERT INTO stock_history (code, date, open, close, high, low, volume, amount, pct_change, turnover)
        VALUES (:code, {d}, :open, :close, :high, :low, :volume, :amount, :pct_change, :turnover)
        ON CONFLICT(code, date) DO UPDATE SET
            open=COALESCE(excluded.open, stock_history.open),
            close=COALESCE(excluded.close, stock_history.close),
            high=COALESCE(excluded.high, stock_history.high),
            low=COALESCE(excluded.low, stock_history.low),
            volume=COALESCE(excluded.volume, stock_history.volume),
            amount=COALESCE(excluded.amount, stock_history.amount),
            pct_change=COALESCE(excluded.pct_change, stock_history.pct_change),
            turnover=COALESCE(excluded.turnover, stock_history.turnover)"""

    def scan_history(self) -> Optional[pd.DataFrame]:
        """全表 ``stock_history``（ORDER BY code, date，跨后端，含 dtype shim）。

        QI-DL-061 内容寻址特征层的读路径：与 ``get_stock_history_df``（SQLite parquet 缓存路径）
        的列序/行序/dtype 语义一致（shim 后 ``date`` 为 str）。空表 → ``None``。

        QI-DL-065：PG 后端默认走 psycopg3 二进制结果协议（C 实现，19 万行 ~0.9s）；
        设 ``QI_PG_COPY_BINARY=1`` 可切换为 PostgreSQL ``COPY ... (FORMAT binary)``
        协议帧加载（协议级对账路径，逐位一致；纯 Python 解码实测 ~2.1s）。
        """
        sql = "SELECT * FROM stock_history ORDER BY code, date"
        try:
            with self.read() as conn:
                if self.is_pg and os.environ.get("QI_PG_COPY_BINARY", "").strip() in ("1", "true", "yes"):
                    from db.pg_copy import read_copy_frame
                    df = read_copy_frame(conn, sql)
                else:
                    df = _read_df(conn, sql, is_pg=self.is_pg)
        except Exception as e:
            logger.warning("scan_history 失败: %s", e)
            return None
        return None if df.empty else df


    def _meta(self, conn, table: str, count: int, source: str = "akshare") -> None:
        meta_upsert(conn, table, count, source, is_pg=self.is_pg)

    # ---- 纯函数：列映射 / 清洗（无 IO，便于测试）----

    @staticmethod
    def _map_columns(df: pd.DataFrame, col_map: dict, alt_map: Optional[dict] = None,
                     required: Optional[list] = None, *, fill_missing: bool = False,
                     allow_override: bool = True) -> pd.DataFrame:
        """按 ``col_map``（中文列优先）映射，未命中则试 ``alt_map``；``fill_missing`` 把 required 里缺的列补 None。
        ``allow_override=False``：同一目标列只取第一次命中的源列（历史 upsert_stock_history 语义）。"""
        write_df = pd.DataFrame()
        mapped = False
        for src, dst in col_map.items():
            if src in df.columns and (allow_override or dst not in write_df.columns):
                write_df[dst] = df[src].values
                mapped = True
        if not mapped and alt_map:
            for src, dst in alt_map.items():
                if src in df.columns and (allow_override or dst not in write_df.columns):
                    write_df[dst] = df[src].values
        if fill_missing:
            for col in required or []:
                if col not in write_df.columns:
                    write_df[col] = None
        return write_df

    @classmethod
    def build_spot_frame(cls, df: pd.DataFrame, *, now: str, strict: bool) -> Optional[pd.DataFrame]:
        """akshare / Baostock 原始列 → stock_spot 写入列。``strict``（全量替换路径）：代码 6 位数字、最新价 >0、
        名称 ≥2 字；非 strict（增量 upsert 路径）：只过滤代码与最新价。清洗后为空 → None。"""
        write_df = cls._map_columns(df, cls._SPOT_COL_MAP, fill_missing=True, required=cls._SPOT_COLS, allow_override=False)
        for src, dst in cls._SPOT_ENGLISH_OVERRIDES.items():
            if src in df.columns:
                write_df[dst] = df[src].values
        write_df["updated_at"] = now
        if "code" in write_df.columns:
            write_df = write_df[write_df["code"].astype(str).str.match(r"^\d{6}$", na=False)]
        if "latest_price" in write_df.columns:
            write_df = write_df[write_df["latest_price"].notna() & (write_df["latest_price"] > 0)]
        if strict and "name" in write_df.columns:
            write_df = write_df[write_df["name"].notna() & (write_df["name"].astype(str).str.len() >= 2)]
        return None if write_df.empty else write_df

    @classmethod
    def build_history_rows(cls, code: str, df: pd.DataFrame) -> list:
        """OHLCV DataFrame → 参数字典列表（NaN/NA/None → None，sqlite3 不能绑定 pd.NA）。"""
        write_df = cls._map_columns(df, cls._HISTORY_COL_MAP, fill_missing=True, required=cls._HISTORY_COLS, allow_override=False)
        write_df["code"] = code
        if "date" in write_df.columns:
            write_df["date"] = write_df["date"].astype(str)
        rows = []
        for r in write_df[cls._HISTORY_COLS].itertuples(index=False, name=None):
            rows.append({c: (None if pd.isna(v) else v) for c, v in zip(cls._HISTORY_COLS, r)})
        return rows

    @staticmethod
    def _records(df: pd.DataFrame, cols: list) -> list:
        """DataFrame → [{col: val}]，NaN → None。"""
        return [{c: (None if pd.isna(v) else v) for c, v in zip(cols, r)}
                for r in df[cols].itertuples(index=False, name=None)]

    # ---- 行情 ----

    def upsert_stock_spot(self, df: Optional[pd.DataFrame], *, source: str = "akshare",
                          now: Optional[str] = None) -> int:
        """批量写入全 A 股实时行情（**全量替换**）。A6：DELETE + INSERT + data_meta 同一事务。空 / 清洗后为空 → 0。"""
        if df is None or df.empty:
            logger.warning("upsert_stock_spot: 空数据, 跳过")
            return 0
        write_df = self.build_spot_frame(df, now=now or _now_iso(), strict=True)
        if write_df is None:
            logger.warning("upsert_stock_spot: 清洗后无有效数据, 跳过")
            return 0
        payload = self._records(write_df, self._SPOT_COLS)
        try:
            with self.write() as conn:
                conn.execute(text("DELETE FROM stock_spot"))
                conn.execute(text(insert_into_sql("stock_spot", self._SPOT_COLS, self.is_pg)), payload)
                self._meta(conn, "stock_spot", len(payload), source)
            logger.info("upsert_stock_spot: 写入 %d 行", len(write_df))
            return len(write_df)
        except Exception as e:
            logger.error("upsert_stock_spot 失败: %s", e)
            raise

    def upsert_stock_spot_rows(self, df: Optional[pd.DataFrame], source: str = "qveris", *,
                               now: Optional[str] = None) -> int:
        """按行 upsert 实时行情（不清空全表），供 QVeris 等重点标的增量更新；data_meta 写表级 COUNT(*)。"""
        if df is None or df.empty:
            return 0
        write_df = self.build_spot_frame(df, now=now or _now_iso(), strict=False)
        if write_df is None:
            return 0
        payload = self._records(write_df, self._SPOT_COLS)
        try:
            with self.write() as conn:
                conn.execute(text(insert_into_sql("stock_spot", self._SPOT_COLS, self.is_pg, self._SPOT_UPSERT_TAIL)), payload)
                self._meta(conn, "stock_spot", int(conn.execute(text("SELECT COUNT(*) FROM stock_spot")).scalar()), source)
            logger.info("upsert_stock_spot_rows: 更新 %d 行 (source=%s)", len(payload), source)
            return len(payload)
        except Exception as e:
            logger.error("upsert_stock_spot_rows 失败: %s", e)
            raise

    def upsert_stock_history(self, code: str, df: Optional[pd.DataFrame]) -> int:
        """写入个股历史行情（A7：executemany 真正 upsert，``ON CONFLICT(code, date) DO UPDATE`` + COALESCE 不擦旧值）；
        data_meta 写表级 COUNT(*)（A2），与写入同一事务。"""
        if df is None or df.empty:
            return 0
        rows = self.build_history_rows(code, df)
        try:
            with self.write() as conn:
                conn.execute(text(self._upsert_history_sql(self.is_pg)), rows)
                self._meta(conn, "stock_history", int(conn.execute(text("SELECT COUNT(*) FROM stock_history")).scalar()))
            logger.info("upsert_stock_history (%s): upsert %d 行", code, len(rows))
            return len(rows)
        except Exception as e:
            logger.error("upsert_stock_history 失败 (%s): %s", code, e)
            raise

    # ---- 北向 / 板块 / 两融 ----

    def upsert_northbound_flow(self, df: Optional[pd.DataFrame]) -> int:
        """追加北向资金（跳过已有日期）；data_meta 写表级 COUNT(*)。"""
        if df is None or df.empty:
            return 0
        write_df = self._map_columns(df, self._NORTHBOUND_COL_MAP, self._NORTHBOUND_ALT_MAP,
                                     fill_missing=True, required=self._NORTHBOUND_COLS)
        write_df["date"] = write_df["date"].map(norm_date_str)
        write_df = write_df[write_df["date"].notna()]
        # 原始 hist_em 帧在 2024-08-19 后净买额未披露（三列全 NaN）：全空行不落库，避免占住 date 主键
        has_flow = write_df["net_flow"].notna() | write_df["sh_flow"].notna() | write_df["sz_flow"].notna()
        write_df = write_df[has_flow]
        cols = self._NORTHBOUND_COLS
        payload = self._records(write_df, cols)
        if not payload:
            logger.warning("upsert_northbound_flow: 无有效日期，跳过")
            return 0
        try:
            with self.write() as conn:
                # 单条 ON CONFLICT DO NOTHING 原子跳过已有日期（兼容 PG date 类型，不再把 str 与 date 比较）
                res = conn.execute(text(insert_into_sql(
                    "northbound_flow", cols, self.is_pg, "ON CONFLICT(date) DO NOTHING")), payload)
                inserted = res.rowcount if res.rowcount is not None and res.rowcount >= 0 else len(payload)
                if inserted == 0:
                    logger.debug("upsert_northbound_flow: 无新数据")
                    return 0
                self._meta(conn, "northbound_flow", int(conn.execute(text("SELECT COUNT(*) FROM northbound_flow")).scalar()))
            logger.info("upsert_northbound_flow: 追加 %d 行", inserted)
            return int(inserted)
        except Exception as e:
            logger.error("upsert_northbound_flow 失败: %s", e)
            raise

    def upsert_sector_flow(self, df: Optional[pd.DataFrame], *, today: Optional[str] = None) -> int:
        """替换今日板块资金流。A6：DELETE(今日) + data_meta + 写入同一事务（meta = 表级已有 + 本次）。"""
        if df is None or df.empty:
            return 0
        today = today or _today()
        write_df = self._map_columns(df, self._SECTOR_COL_MAP, self._SECTOR_ALT_MAP,
                                     fill_missing=True, required=self._SECTOR_COLS)
        write_df["date"] = today
        write_df = write_df[write_df["sector_name"].notna() & (write_df["sector_name"].astype(str).str.strip() != "")]
        if write_df.empty:
            logger.warning("upsert_sector_flow: 无有效板块名称，跳过")
            return 0
        cols = ["date"] + self._SECTOR_COLS
        payload = self._records(write_df, cols)
        try:
            with self.write() as conn:
                conn.execute(text(f"DELETE FROM sector_flow WHERE date = {date_expr('d', self.is_pg)}"), {"d": today})
                conn.execute(text(insert_into_sql("sector_flow", cols, self.is_pg)), payload)
                total = int(conn.execute(text("SELECT COUNT(*) FROM sector_flow")).scalar())
                self._meta(conn, "sector_flow", total)
            logger.info("upsert_sector_flow: 写入 %d 行 (日期: %s)", len(write_df), today)
            return len(write_df)
        except Exception as e:
            logger.error("upsert_sector_flow 失败: %s", e)
            raise

    def upsert_margin_trading(self, df: Optional[pd.DataFrame]) -> int:
        """写入融资融券（``ON CONFLICT(date)`` 覆盖）；date 截到 10 位，空日期跳过；data_meta 写表级 COUNT(*)。"""
        if df is None or df.empty:
            return 0
        write_df = self._map_columns(df, self._MARGIN_COL_MAP, self._MARGIN_ALT_MAP,
                                     fill_missing=True, required=self._MARGIN_COLS)
        write_df["date"] = write_df["date"].map(norm_date_str)
        payload = [r for r in self._records(write_df, self._MARGIN_COLS) if r["date"]]
        try:
            with self.write() as conn:
                if payload:
                    conn.execute(text(insert_into_sql(
                        "margin_trading", self._MARGIN_COLS, self.is_pg,
                        "ON CONFLICT(date) DO UPDATE SET buy_amount=excluded.buy_amount, "
                        "sell_amount=excluded.sell_amount, balance=excluded.balance")), payload)
                self._meta(conn, "margin_trading", int(conn.execute(text("SELECT COUNT(*) FROM margin_trading")).scalar()))
            logger.info("upsert_margin_trading: upsert %d 行", len(write_df))
            return len(payload)
        except Exception as e:
            logger.error("upsert_margin_trading 失败: %s", e)
            raise

    # ---- 宏观 / 板块 / 宽度 ----

    def upsert_fund_flow(self, data: Optional[dict]) -> int:
        """``{date: {main_flow, retail_flow, north_flow}}`` upsert；data_meta 写表级 COUNT(*)。"""
        if not data:
            return 0
        by_date = {}
        for d, v in data.items():
            d_norm = norm_date_str(d)
            if d_norm is None or not isinstance(v, dict):
                continue
            by_date[d_norm] = {"date": d_norm, "main_flow": v.get("main_flow"), "retail_flow": v.get("retail_flow"),
                               "north_flow": v.get("north_flow")}
        payload = list(by_date.values())
        if not payload:
            logger.warning("upsert_fund_flow: 无有效日期，跳过")
            return 0
        try:
            with self.write() as conn:
                conn.execute(text(insert_into_sql(
                    "fund_flow", ["date", "main_flow", "retail_flow", "north_flow"], self.is_pg,
                    "ON CONFLICT(date) DO UPDATE SET main_flow=excluded.main_flow, "
                    "retail_flow=excluded.retail_flow, north_flow=excluded.north_flow")), payload)
                self._meta(conn, "fund_flow", int(conn.execute(text("SELECT COUNT(*) FROM fund_flow")).scalar()))
            logger.info("upsert_fund_flow: 写入 %d 条", len(payload))
            return len(payload)
        except Exception as e:
            logger.error("upsert_fund_flow 失败: %s", e)
            raise

    def upsert_concept_board(self, df: Optional[pd.DataFrame], source: str = "akshare", *,
                             today: Optional[str] = None) -> int:
        """替换今日概念板块。A6：DELETE(今日) + data_meta + 写入同一事务。"""
        if df is None or df.empty:
            return 0
        today = today or _today()
        write_df = self._map_columns(df, self._CONCEPT_COL_MAP, self._CONCEPT_ALT_MAP,
                                     fill_missing=True, required=self._CONCEPT_COLS)
        write_df["date"] = today
        write_df = write_df[write_df["board_name"].notna() & (write_df["board_name"].astype(str).str.strip() != "")]
        if write_df.empty:
            logger.warning("upsert_concept_board: 无有效板块名称，跳过")
            return 0
        cols = ["date"] + self._CONCEPT_COLS
        payload = self._records(write_df, cols)
        try:
            with self.write() as conn:
                conn.execute(text(f"DELETE FROM concept_board WHERE date = {date_expr('d', self.is_pg)}"), {"d": today})
                conn.execute(text(insert_into_sql("concept_board", cols, self.is_pg)), payload)
                total = int(conn.execute(text("SELECT COUNT(*) FROM concept_board")).scalar())
                self._meta(conn, "concept_board", total, source)
            logger.info("upsert_concept_board: 写入 %d 行 (日期: %s)", len(write_df), today)
            return len(write_df)
        except Exception as e:
            logger.error("upsert_concept_board 失败: %s", e)
            raise

    def upsert_market_breadth(self, stats: Optional[dict], source: str = "computed", *,
                              today: Optional[str] = None) -> int:
        """写入/更新当日市场宽度（一行）；data_meta 写表级 COUNT(*)（跨日累积后不再固定写 1）。"""
        if not stats:
            return 0
        today = today or _today()
        payload = {"date": today, "limit_up": stats.get("limit_up"), "limit_down": stats.get("limit_down"),
                   "up_count": stats.get("up"), "down_count": stats.get("down"),
                   "flat_count": stats.get("flat"), "total": stats.get("total")}
        try:
            with self.write() as conn:
                conn.execute(text(insert_into_sql(
                    "market_breadth",
                    ["date", "limit_up", "limit_down", "up_count", "down_count", "flat_count", "total"],
                    self.is_pg,
                    "ON CONFLICT(date) DO UPDATE SET limit_up=excluded.limit_up, limit_down=excluded.limit_down, "
                    "up_count=excluded.up_count, down_count=excluded.down_count, "
                    "flat_count=excluded.flat_count, total=excluded.total")), payload)
                cnt = int(conn.execute(text("SELECT COUNT(*) FROM market_breadth")).scalar())
                self._meta(conn, "market_breadth", cnt, source)
            logger.info("upsert_market_breadth: 完成 (%s)", today)
            return 1
        except Exception as e:
            logger.error("upsert_market_breadth 失败: %s", e)
            raise

    def upsert_macro_snapshot(self, data: Optional[dict], source: str = "akshare", *,
                              today: Optional[str] = None, now: Optional[str] = None) -> int:
        """写入宏观快照 JSON（当日 upsert）；data_meta 写表级 COUNT(*)（跨日累积后不再固定写 1）。"""
        if not data:
            return 0
        today = today or _today()
        payload = {"date": today, "data_json": json.dumps(_json_safe(data), ensure_ascii=False, default=str), "updated_at": now or _now_iso()}
        try:
            with self.write() as conn:
                conn.execute(text(insert_into_sql(
                    "macro_snapshot", ["date", "data_json", "updated_at"], self.is_pg,
                    "ON CONFLICT(date) DO UPDATE SET data_json=excluded.data_json, updated_at=excluded.updated_at")), payload)
                cnt = int(conn.execute(text("SELECT COUNT(*) FROM macro_snapshot")).scalar())
                self._meta(conn, "macro_snapshot", cnt, source)
            logger.info("upsert_macro_snapshot: 完成 (%s)", today)
            return 1
        except Exception as e:
            logger.error("upsert_macro_snapshot 失败: %s", e)
            raise

    def upsert_macro_indices(self, data: Optional[dict], *, today: Optional[str] = None) -> int:
        """写入宏观指数：``{indicator_name: {date: value}}`` 或 ``{indicator_name: value}``（当日）；data_meta 写表级 COUNT(*)。"""
        if not data:
            return 0
        by_key = {}  # 归一后同一 (date, indicator) 只保留最后一条，避免 PG ON CONFLICT DO UPDATE 同行二次冲突
        for key, val in data.items():
            if isinstance(val, dict):
                for date_str, value in val.items():
                    d_norm = norm_date_str(date_str)
                    if value is not None and d_norm is not None:
                        try:
                            by_key[(d_norm, key)] = {"date": d_norm, "indicator_name": key, "value": float(value)}
                        except (ValueError, TypeError):
                            pass
            elif isinstance(val, (int, float)):
                try:
                    d_today = today or _today()
                    by_key[(d_today, key)] = {"date": d_today, "indicator_name": key, "value": float(val)}
                except (ValueError, TypeError):
                    pass
        payload = list(by_key.values())
        if not payload:
            logger.warning("upsert_macro_indices: 无有效数据")
            return 0
        try:
            with self.write() as conn:
                conn.execute(text(insert_into_sql(
                    "macro_indices", ["date", "indicator_name", "value"], self.is_pg,
                    "ON CONFLICT(date, indicator_name) DO UPDATE SET value=excluded.value")), payload)
                self._meta(conn, "macro_indices", int(conn.execute(text("SELECT COUNT(*) FROM macro_indices")).scalar()))
            logger.info("upsert_macro_indices: 写入 %d 条指标", len(payload))
            return len(payload)
        except Exception as e:
            logger.error("upsert_macro_indices 失败: %s", e)
            raise


def _now_iso() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _json_safe(obj):
    """递归把 NaN/±inf 浮点转 None。json.dumps 默认会写出 ``NaN`` 字面量（非标准 JSON），
    akshare 宏观包里大量未发布值为 NaN，PG ``json`` 列会直接拒绝（invalid input syntax for type json）。"""
    if isinstance(obj, float):
        return None if (obj != obj or obj in (_INF, -_INF)) else obj
    if isinstance(obj, dict):
        return {k: _json_safe(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [_json_safe(v) for v in obj]
    return obj


_INF = float("inf")


def _today() -> str:
    return datetime.now().strftime("%Y-%m-%d")
