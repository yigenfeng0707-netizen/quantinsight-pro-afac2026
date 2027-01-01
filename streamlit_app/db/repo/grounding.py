# -*- coding: utf-8 -*-
"""GroundingRepository（QI-DL-040）：DataGrounder 确定性接地读路径（601 题金标口径）。

从 ``ai/data_grounder.py`` 的 3 处裸 SQL 迁入仓库层（SQLite / PostgreSQL 双后端）：
- 宏观指标最新值（``macro_indices``）
- (code, date) 点查 / 最新一根 K 线（``stock_history``）
- T2 区间统计的 ``(date, close, high)`` 行
- T4 当日涨幅 TOP N 的代码序列
- T5 多跳模板的全窗口 ``(code, date, close, turnover)`` 行
- 数据截止日（``stock_history`` 的 ``MAX(date)``，时间接地用）

口径约定（与迁移前逐字节一致）：
- SQL 一律 ``text()`` + ``:name``；PG 侧 ``date`` 参数经 ``db.dialect.date_expr`` 显式 CAST（不对列做函数）；
- 读出口收敛回 SQLite 形状：``date`` → ``'YYYY-MM-DD'`` 字符串、``volume`` → ``float``；
- 宏观指标按 ``date DESC, indicator_name ASC`` 取每个指标首个非空值（去重规则与原 pandas
  ``drop_duplicates(keep='first')`` 相同；次序键保证跨后端同日期并列时输出顺序稳定）；
- T4 排序追加 ``code ASC`` 次序键：涨幅并列（涨停 10.0 等）时 SQLite / PG 的 ``LIMIT`` 次序才能逐字节一致，
  名义仍是"按涨幅降序"；金标准集合口径（F1）不受影响。
"""
from __future__ import annotations

import math
from typing import Any, Optional

from sqlalchemy import text

from db.dialect import date_expr
from db.repo.base import Repository
from db.shim import date_to_str

_POINT_COLUMNS = (
    "code", "date", "open", "close", "high", "low",
    "volume", "pct_change", "turnover",
)
_SELECT_POINT = (
    "SELECT code, date, open, close, high, low, volume, pct_change, turnover "
)
_SQL_MACRO = (
    "SELECT indicator_name, value FROM macro_indices ORDER BY date DESC, indicator_name ASC"
)
_SQL_LATEST_DATE = "SELECT MAX(date) FROM stock_history WHERE close IS NOT NULL"


class GroundingRepository(Repository):
    """确定性接地只读查询（601 题评测路径）；读异常不吞，交由调用方日志/评测显式暴露。"""

    # ------------------------------------------------------------------ 宏观

    def macro_latest(self) -> list[tuple[str, Any]]:
        """宏观指标最新值 ``[(indicator_name, value), …]``（按日期倒序每个指标取首个，跳过空值）。"""
        with self.read() as conn:
            rows = conn.execute(text(_SQL_MACRO)).all()
        seen: set[str] = set()
        out: list[tuple[str, Any]] = []
        for name, value in rows:
            if name in seen:
                continue
            seen.add(name)
            if value is None:
                continue
            if isinstance(value, float) and math.isnan(value):
                continue
            out.append((name, value))
        return out

    # ------------------------------------------------------------------ 行情点查

    def _point_sql(self) -> str:
        return _SELECT_POINT + (
            "FROM stock_history WHERE code = :code AND date = "
            f"{date_expr('date', self.is_pg)} AND close IS NOT NULL"
        )

    @staticmethod
    def _as_point(row) -> dict:
        d = dict(row)
        out = {k: d.get(k) for k in _POINT_COLUMNS}
        out["date"] = date_to_str(out["date"])
        if out["volume"] is not None:
            out["volume"] = float(out["volume"])
        return out

    def point_history(self, code: str, date: str) -> Optional[dict]:
        """(code, date) 单行点查（``close IS NOT NULL``）；无记录 → None。"""
        with self.read() as conn:
            row = conn.execute(
                text(self._point_sql()), {"code": code, "date": date}
            ).mappings().first()
        return self._as_point(row) if row is not None else None

    def latest_history(self, code: str) -> Optional[dict]:
        """该代码最近一根有收盘价的 K 线；无记录 → None。"""
        sql = (
            _SELECT_POINT + "FROM stock_history WHERE code = :code AND close IS NOT NULL "
            "ORDER BY date DESC LIMIT 1"
        )
        with self.read() as conn:
            row = conn.execute(text(sql), {"code": code}).mappings().first()
        return self._as_point(row) if row is not None else None

    # ------------------------------------------------------------------ 确定性计算模板（T2 / T4 / T5）

    def range_rows(self, code: str, start: str, end: str) -> list[tuple]:
        """T2 区间统计行：``[(date, close, high), …]``（``close IS NOT NULL``，按日期升序）。"""
        sql = (
            "SELECT date, close, high FROM stock_history "
            "WHERE code = :code AND date >= "
            f"{date_expr('start', self.is_pg)} AND date <= {date_expr('end', self.is_pg)} "
            "AND close IS NOT NULL ORDER BY date"
        )
        with self.read() as conn:
            rows = conn.execute(
                text(sql), {"code": code, "start": start, "end": end}
            ).all()
        return [(date_to_str(r[0]), r[1], r[2]) for r in rows]

    def top_gainers(self, date: str, topn: int) -> list[str]:
        """T4 当日涨幅 TOP N 的代码序列（按 ``pct_change DESC, code ASC``，剔除空涨幅）。"""
        sql = (
            "SELECT code FROM stock_history WHERE date = "
            f"{date_expr('date', self.is_pg)} AND pct_change IS NOT NULL "
            "ORDER BY pct_change DESC, code ASC LIMIT :topn"
        )
        with self.read() as conn:
            rows = conn.execute(text(sql), {"date": date, "topn": int(topn)}).all()
        return [str(r[0]) for r in rows]

    def multi_hop_rows(self, start: str, end: str) -> list[tuple]:
        """T5 多跳模板窗口内全部行：``[(code, date, close, turnover), …]``（按 ``code, date`` 升序）。"""
        sql = (
            "SELECT code, date, close, turnover FROM stock_history "
            "WHERE date >= "
            f"{date_expr('start', self.is_pg)} AND date <= {date_expr('end', self.is_pg)} "
            "ORDER BY code, date"
        )
        with self.read() as conn:
            rows = conn.execute(text(sql), {"start": start, "end": end}).all()
        return [(str(r[0]), date_to_str(r[1]), r[2], r[3]) for r in rows]

    # ------------------------------------------------------------------ 元信息

    def history_latest_date(self) -> Optional[str]:
        """行情库数据截止日（``stock_history`` 有收盘价的最大日期，``YYYY-MM-DD``）；空库 → None。"""
        with self.read() as conn:
            value = conn.execute(text(_SQL_LATEST_DATE)).scalar()
        return date_to_str(value)
