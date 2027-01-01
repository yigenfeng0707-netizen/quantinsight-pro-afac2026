# -*- coding: utf-8 -*-
"""db/ —— 数据访问基座（QI-DL-015 / 016），仅标准库 sqlite3

- ``DBSettings`` / ``from_env``   配置（db.config）
- ``TransientDBError`` / ``ConstraintRejected`` / ``PermanentDBError`` / ``classify``   错误分类（db.errors）
- ``connection()`` / ``transaction()``   按操作开关的连接（db.session）
- ``get_engine()`` / ``dispose()``   引擎描述单例（db.engine）
- ``parse_ts()``   三种 TEXT 时间戳兼容（db.timeutil）
- ``AuditEvent`` / ``get_audit_sink()`` / sinks   审计（db.audit）

SQLAlchemy / psycopg 是 P1，本包不引入。
"""

from db.config import DBSettings, resolve_audit_db_path  # noqa: F401
from db.engine import Engine, dispose, get_engine  # noqa: F401
from db.errors import (ConstraintRejected, DBError, PermanentDBError,  # noqa: F401
                       TransientDBError, classify, is_constraint, is_transient)
from db.session import connection, transaction  # noqa: F401
from db.timeutil import age_minutes, normalize_ts, parse_ts  # noqa: F401

__all__ = [
    "DBSettings", "resolve_audit_db_path",
    "Engine", "get_engine", "dispose",
    "DBError", "TransientDBError", "ConstraintRejected", "PermanentDBError",
    "classify", "is_transient", "is_constraint",
    "connection", "transaction",
    "parse_ts", "normalize_ts", "age_minutes",
]
