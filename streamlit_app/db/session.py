# -*- coding: utf-8 -*-
"""连接会话（QI-DL-015）：每次操作打开新连接，退出时 commit / rollback 并 **close**

``connection(*, write=False, read_only=False, timeout_ms=None)`` 是上下文管理器：

- 读路径：``with db.connection(read_only=True) as conn:`` —— ``mode=ro`` URI + ``query_only=ON``，
  物理上无法写入；语句预算取 ``stmt_read_ms``。
- 普通读写：``with db.connection() as conn:`` —— 延迟 BEGIN（Python sqlite3 默认语义），预算取 ``stmt_write_ms``。
- 写事务：``with db.transaction() as conn:``（= ``connection(write=True)``）—— ``BEGIN IMMEDIATE`` 先拿写锁，
  等待受 ``busy_timeout`` 约束，避免 WAL 下"先读后写"升级时的 ``SQLITE_BUSY_SNAPSHOT``（不受 busy_timeout 保护）。

PRAGMA：``journal_mode=WAL``（已是 WAL 则不再切换，省掉一次锁）、``synchronous=NORMAL``、``busy_timeout``、
``foreign_keys=ON``；``row_factory=sqlite3.Row``。

进程级打开成本可忽略——这正是 A5 / A9（连接按操作开关）的解：没有线程本地长连接，也就没有
"重置单例后旧线程仍握旧连接"与"with conn: 提交但不关闭"的问题。
"""

from __future__ import annotations

import sqlite3
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator, Optional

from db.config import BACKEND_SQLITE, DBSettings
from db.engine import get_engine
from db.errors import PermanentDBError

# progress handler 每隔多少条 VM 指令检查一次预算（越大开销越小、粒度越粗）
_PROGRESS_EVERY_N_OPS = 2000


def _install_stmt_budget(conn: sqlite3.Connection, budget_ms: int) -> None:
    """用 ``set_progress_handler`` 近似实现单语句预算：超时后当前语句以 ``SQLITE_INTERRUPT`` 中断。

    注意是"近似"：deadline 以连接打开时刻起算，覆盖该连接上的全部语句，而非严格单条。
    ``budget_ms<=0`` 关闭。
    """
    if not budget_ms or budget_ms <= 0:
        return
    deadline = time.monotonic() + budget_ms / 1000.0

    def _handler() -> int:
        return 1 if time.monotonic() > deadline else 0

    conn.set_progress_handler(_handler, _PROGRESS_EVERY_N_OPS)


def _apply_pragmas(conn: sqlite3.Connection, *, busy_timeout_ms: int, read_only: bool) -> None:
    conn.execute(f"PRAGMA busy_timeout={int(busy_timeout_ms)}")
    if read_only:
        conn.execute("PRAGMA query_only=ON")
    else:
        mode = conn.execute("PRAGMA journal_mode").fetchone()
        if not mode or str(mode[0]).lower() != "wal":
            conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
    conn.execute("PRAGMA foreign_keys=ON")


def _open_dbapi(path: Path, *, read_only: bool, busy_ms: int,
                row_factory: Optional[type] = sqlite3.Row) -> sqlite3.Connection:
    """打开裸 sqlite3 连接并施加 PRAGMA——``connection()`` 与 SQLAlchemy 的 ``creator``
    （``db.engine.build_sa_engine``，QI-DL-032）共用这一份 URI / PRAGMA 逻辑。

    ``row_factory=None`` 供 SQLAlchemy 路径：SA 自己包装行，不需要 ``sqlite3.Row``。
    """
    if read_only:
        # 跨平台：Path.as_uri() 处理盘符 / 中文 / 空格（与 features/persistence._open_ro 一致）
        conn = sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True,
                               timeout=busy_ms / 1000.0, check_same_thread=False)
    else:
        path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(path), timeout=busy_ms / 1000.0, check_same_thread=False)
    try:
        if row_factory is not None:
            conn.row_factory = row_factory
        _apply_pragmas(conn, busy_timeout_ms=busy_ms, read_only=read_only)
    except BaseException:
        conn.close()
        raise
    return conn


@contextmanager
def connection(*, path=None, settings: Optional[DBSettings] = None, write: bool = False,
               read_only: bool = False, timeout_ms: Optional[int] = None,
               stmt_budget_ms: Optional[int] = None) -> Iterator[sqlite3.Connection]:
    """打开一个新连接；退出时 commit（异常则 rollback）并 close。

    Args:
        path: sqlite 文件路径；缺省取 ``settings.sqlite_path``（再缺省取引擎配置）
        settings: 配置；缺省取 ``get_engine().settings``
        write: True → ``BEGIN IMMEDIATE`` 立即取写锁（单事务）
        read_only: True → ``mode=ro`` + ``query_only``（与 ``write`` 互斥）
        timeout_ms: 覆盖本次连接的 ``busy_timeout``；缺省取 ``settings.busy_timeout_ms``
        stmt_budget_ms: 覆盖本次连接的语句预算；缺省按 read_only 取 ``stmt_read_ms`` / ``stmt_write_ms``。
            仅供**已知有界的分析读**放宽（如 Parquet 缓存全表物化），OLTP 路径不要动。
    """
    if write and read_only:
        raise ValueError("write 与 read_only 互斥")
    st = settings or get_engine().settings
    if st.backend != BACKEND_SQLITE:
        raise PermanentDBError(f"backend={st.backend!r} 本波未实现（仅 {BACKEND_SQLITE}；PG 为 P1）")
    db_path = Path(path) if path is not None else Path(st.sqlite_path)  # type: ignore[arg-type]
    busy_ms = int(timeout_ms) if timeout_ms is not None else int(st.busy_timeout_ms)
    busy_ms = max(0, busy_ms)
    if stmt_budget_ms is None:
        budget_ms = int(st.stmt_read_ms if read_only else st.stmt_write_ms)
    else:
        budget_ms = int(stmt_budget_ms)

    conn = _open_dbapi(db_path, read_only=read_only, busy_ms=busy_ms)
    try:
        _install_stmt_budget(conn, budget_ms)
        if write:
            conn.execute("BEGIN IMMEDIATE")
        try:
            yield conn
            conn.commit()
        except BaseException:
            try:
                conn.rollback()
            except sqlite3.Error:  # pragma: no cover - 连接已坏时 rollback 也可能失败
                pass
            raise
    finally:
        conn.close()


def transaction(**kwargs) -> Iterator[sqlite3.Connection]:
    """单事务：``connection(write=True)`` 的别名语义（``BEGIN IMMEDIATE``，退出 commit/rollback）。"""
    kwargs.pop("write", None)
    return connection(write=True, **kwargs)
