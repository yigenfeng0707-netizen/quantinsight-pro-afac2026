# -*- coding: utf-8 -*-
"""仓库层基类（QI-DL-032）

读路径 ``read()``：ro engine + AUTOCOMMIT——``mode=ro`` + ``query_only``，物理上无法写入；语句预算
``stmt_read_ms``，可按次放宽（``budget_ms``，仅供已知有界的分析读）。
写路径 ``write()``：rw engine + ``begin()`` → ``BEGIN IMMEDIATE`` 先拿写锁 → 退出 commit / 异常 rollback。
两者退出都 close（SQLite 为 NullPool 每次开关；PG 归还 QueuePool 并 pre_ping，预算 ``budget_ms`` 用后复位）。
"""

from __future__ import annotations

from contextlib import contextmanager
from typing import Iterator, Optional

from db import session as _session
from db.config import BACKEND_POSTGRES
from db.engine import Engine, get_engine


class Repository:
    """基类：只负责连接来源；SQL 由各仓库以 ``text()`` 定义。"""

    def __init__(self, engine: Optional[Engine] = None):
        self._engine = engine or get_engine()

    @property
    def settings(self):
        return self._engine.settings

    @property
    def is_pg(self) -> bool:
        return self.settings.backend == BACKEND_POSTGRES

    @contextmanager
    def read(self, *, budget_ms: Optional[int] = None) -> Iterator:
        conn = self._engine.sa(read_only=True).connect().execution_options(isolation_level="AUTOCOMMIT")
        pg_overridden = False
        try:
            if budget_ms is not None and not self.is_pg:
                # engine 的 connect 事件已按 stmt_read_ms 装了预算；这里按次覆盖（重装即重置 deadline）。
                _session._install_stmt_budget(conn.connection.dbapi_connection, int(budget_ms))
            elif budget_ms is not None and int(budget_ms) > 0:
                # PG：AUTOCOMMIT 下会话级 SET 立即生效（不能 SET LOCAL——无事务块时 SET LOCAL 不生效）；
                # 退出前 RESET 恢复角色/启动期默认，避免把临时预算带回池里污染后续借用者。
                conn.exec_driver_sql(f"SET statement_timeout = {int(budget_ms)}")
                pg_overridden = True
            yield conn
        finally:
            try:
                if pg_overridden:
                    conn.exec_driver_sql("RESET statement_timeout")
            except Exception:
                pass            # 连接已坏时 close() 归还池，pool_pre_ping 会淘汰坏连接
            finally:
                conn.close()

    @contextmanager
    def write(self) -> Iterator:
        conn = self._engine.sa(read_only=False).connect()
        try:
            with conn.begin():           # begin 事件 → BEGIN IMMEDIATE；退出 commit，异常 rollback
                yield conn
        finally:
            conn.close()
