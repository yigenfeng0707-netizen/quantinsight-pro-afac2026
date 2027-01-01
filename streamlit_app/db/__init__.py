# -*- coding: utf-8 -*-
"""db/ —— 数据访问基座（QI-DL-015 / 016 / 032）

- ``DBSettings`` / ``from_env``   配置（db.config）
- ``TransientDBError`` / ``ConstraintRejected`` / ``PermanentDBError`` / ``classify``   错误分类（db.errors）
- ``connection()`` / ``transaction()``   按操作开关的裸 sqlite3 连接（db.session）
- ``get_engine()`` / ``dispose()`` / ``Engine.sa()``   引擎描述单例 + 懒建的 SQLAlchemy engine（db.engine）
- ``parse_ts()``   三种 TEXT 时间戳兼容（db.timeutil）
- ``AuditEvent`` / ``get_audit_sink()`` / sinks   审计（db.audit）
- ``db.repo``   仓库层（Repository 基类 + Meta / Predictions / Fundamentals / MarketData），**按需 import**：SQLAlchemy 只在进仓库层时加载
"""

from db.config import DBSettings, resolve_audit_db_path  # noqa: F401
from db.engine import Engine, build_sa_engine, dispose, get_engine  # noqa: F401
from db.errors import (ConstraintRejected, DBError, PermanentDBError,  # noqa: F401
                       TransientDBError, classify, is_constraint, is_transient)
from db.session import connection, transaction  # noqa: F401
from db.timeutil import age_minutes, normalize_ts, parse_ts  # noqa: F401

__all__ = [
    "DBSettings", "resolve_audit_db_path",
    "Engine", "build_sa_engine", "get_engine", "dispose",
    "DBError", "TransientDBError", "ConstraintRejected", "PermanentDBError",
    "classify", "is_transient", "is_constraint",
    "connection", "transaction",
    "parse_ts", "normalize_ts", "age_minutes",
]
