# -*- coding: utf-8 -*-
"""数据库错误分类（QI-DL-015）

把驱动层异常归为三类，供重试策略 / 审计 sink / 调用方统一处理：

- ``TransientDBError``   瞬时错误（锁等待、IO 抖动、连接中断）：同一请求可重试
- ``ConstraintRejected`` 约束拒绝（唯一 / 非空 / 外键 / CHECK）：确定性失败，立即上报，不重试
- ``PermanentDBError``   永久错误（库损坏、无法打开、SQL 语法、未知）：保守起见不重试

``classify(exc)`` 返回一个新的 ``DBError`` 实例（**不抛出**），调用方 ``raise classify(e) from e``。
未知错误一律按永久处理（保守）。
"""

from __future__ import annotations

from typing import Optional


class DBError(Exception):
    """所有分类后数据库错误的基类。``cause`` 保留原始驱动异常。"""

    def __init__(self, message: str = "", *, cause: Optional[BaseException] = None):
        super().__init__(message)
        self.cause = cause


class TransientDBError(DBError):
    """瞬时错误：同一请求重试可能成功。"""


class PermanentDBError(DBError):
    """永久错误：重试无意义。"""


class ConstraintRejected(PermanentDBError):
    """约束拒绝：唯一 / 非空 / 外键 / CHECK 等。约束失败是确定性的，归入"永久"。

    ``sqlstate``：PG 为 SQLSTATE（如 23505）；sqlite 下为 ``None``。
    """

    def __init__(self, message: str = "", *, sqlstate: Optional[str] = None,
                 cause: Optional[BaseException] = None):
        super().__init__(message, cause=cause)
        self.sqlstate = sqlstate


# ----------------------------------------------------------------------------
# sqlite：按主结果码（extended code & 0xFF）映射
# ----------------------------------------------------------------------------

SQLITE_ERROR = 1
SQLITE_PERM = 3
SQLITE_BUSY = 5
SQLITE_LOCKED = 6
SQLITE_READONLY = 8
SQLITE_INTERRUPT = 9
SQLITE_IOERR = 10
SQLITE_CORRUPT = 11
SQLITE_FULL = 13
SQLITE_CANTOPEN = 14
SQLITE_CONSTRAINT = 19

# BUSY（含 BUSY_RECOVERY / BUSY_SNAPSHOT / BUSY_TIMEOUT）、LOCKED、IOERR → 瞬时
_SQLITE_TRANSIENT = frozenset({SQLITE_BUSY, SQLITE_LOCKED, SQLITE_IOERR})

# ----------------------------------------------------------------------------
# PostgreSQL：按 SQLSTATE 类别预留（本波不会走到）
# ----------------------------------------------------------------------------

# 08xxx 连接异常 / 53300 too_many_connections / 57P01 admin_shutdown /
# 40001 serialization_failure / 40P01 deadlock_detected → 瞬时
_PG_TRANSIENT_EXACT = frozenset({"53300", "57P01", "40001", "40P01"})
_PG_TRANSIENT_CLASSES = ("08",)
# 23xxx 完整性约束 → 约束拒绝
_PG_CONSTRAINT_CLASSES = ("23",)
# 28xxx 认证 / 42xxx 语法或对象不存在 / 3Dxxx 目录无效 / 3Fxxx schema 无效 → 永久
_PG_PERMANENT_CLASSES = ("28", "42", "3D", "3F")


def _sqlite_code(exc: BaseException) -> Optional[int]:
    """Python ≥ 3.11 的 ``sqlite3.Error.sqlite_errorcode``（extended result code）"""
    code = getattr(exc, "sqlite_errorcode", None)
    try:
        return int(code) if code is not None else None
    except (TypeError, ValueError):
        return None


def _sqlstate(exc: BaseException) -> Optional[str]:
    state = getattr(exc, "sqlstate", None) or getattr(exc, "pgcode", None)
    return str(state) if state else None


def classify(exc: BaseException) -> DBError:
    """把驱动异常映射为三类 ``DBError`` 之一（返回实例，不抛出）。"""
    if isinstance(exc, DBError):
        return exc

    code = _sqlite_code(exc)
    if code is not None:
        primary = code & 0xFF
        name = getattr(exc, "sqlite_errorname", None) or f"SQLITE_{primary}"
        msg = f"sqlite: {name}: {exc}"
        if primary in _SQLITE_TRANSIENT:
            return TransientDBError(msg, cause=exc)
        if primary == SQLITE_CONSTRAINT:
            return ConstraintRejected(msg, sqlstate=None, cause=exc)
        # FULL / CORRUPT / CANTOPEN / READONLY / INTERRUPT / ERROR / 其他 → 永久（保守）
        return PermanentDBError(msg, cause=exc)

    state = _sqlstate(exc)
    if state:
        cls = state[:2]
        msg = f"postgres: {state}: {exc}"
        if state in _PG_TRANSIENT_EXACT or cls in _PG_TRANSIENT_CLASSES:
            return TransientDBError(msg, cause=exc)
        if cls in _PG_CONSTRAINT_CLASSES:
            return ConstraintRejected(msg, sqlstate=state, cause=exc)
        if cls in _PG_PERMANENT_CLASSES:
            return PermanentDBError(msg, cause=exc)
        return PermanentDBError(msg, cause=exc)  # 未知 sqlstate → 永久（保守）

    return PermanentDBError(
        f"unclassified error (treated as permanent): {type(exc).__name__}: {exc}", cause=exc)


def is_transient(exc: BaseException) -> bool:
    return isinstance(classify(exc), TransientDBError)


def is_constraint(exc: BaseException) -> bool:
    return isinstance(classify(exc), ConstraintRejected)
