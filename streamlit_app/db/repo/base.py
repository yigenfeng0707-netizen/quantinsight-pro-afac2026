# -*- coding: utf-8 -*-
"""仓库层基类（QI-DL-032）

读路径 ``read()``：ro engine + AUTOCOMMIT——``mode=ro`` + ``query_only``，物理上无法写入；语句预算
``stmt_read_ms``，可按次放宽（``budget_ms``，仅供已知有界的分析读）。
写路径 ``write()``：rw engine + ``begin()`` → ``BEGIN IMMEDIATE`` 先拿写锁 → 退出 commit / 异常 rollback。
两者退出都 close（NullPool，不留长连接——与 ``db.session.connection()`` 的 A5/A9 语义一致）。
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
        try:
            if budget_ms is not None and not self.is_pg:
                # engine 的 connect 事件已按 stmt_read_ms 装了预算；这里按次覆盖（重装即重置 deadline）。
                # set_progress_handler 为 sqlite3 专有；PG 语句超时由角色 GUC statement_timeout 承担（QI-DL-035）。
                _session._install_stmt_budget(conn.connection.dbapi_connection, int(budget_ms))
            yield conn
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
