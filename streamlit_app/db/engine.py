# -*- coding: utf-8 -*-
"""引擎描述对象（QI-DL-015）

本波只有 sqlite：``Engine`` 是"路径 + PRAGMA + 预算"的载体，供 ``db.session.connection()`` 默认取用。
进程级单例（模块级变量 + 锁），**不用** ``st.cache_resource``：守护线程与脚本没有 ScriptRunContext。
P1 引入 SQLAlchemy / psycopg 时，这里换成真正的 Engine，调用方（session / audit）签名不变。
"""

from __future__ import annotations

import threading
from dataclasses import dataclass, field
from typing import Any, Dict, Optional

from db.config import BACKEND_SQLITE, DBSettings

# sqlite 连接统一 PRAGMA（见 db.session.connection）
SQLITE_PRAGMAS: Dict[str, Any] = {
    "journal_mode": "WAL",
    "synchronous": "NORMAL",
    "foreign_keys": "ON",
}


@dataclass(frozen=True)
class Engine:
    """轻量描述对象：backend + settings。"""

    settings: DBSettings = field(default_factory=DBSettings)
    pragmas: Dict[str, Any] = field(default_factory=lambda: dict(SQLITE_PRAGMAS))

    @property
    def backend(self) -> str:
        return self.settings.backend

    @property
    def is_sqlite(self) -> bool:
        return self.settings.backend == BACKEND_SQLITE

    def describe(self) -> Dict[str, Any]:
        s = self.settings
        return {
            "backend": s.backend,
            "sqlite_path": str(s.sqlite_path) if s.sqlite_path else None,
            "users_path": str(s.users_path) if s.users_path else None,
            "audit_db_path": str(s.audit_db_path) if s.audit_db_path else None,
            "pragmas": dict(self.pragmas),
            "busy_timeout_ms": s.busy_timeout_ms,
            "stmt_read_ms": s.stmt_read_ms,
            "stmt_write_ms": s.stmt_write_ms,
        }

    def connect(self, **kwargs):
        """便捷入口：等价于 ``db.session.connection(settings=self.settings, **kwargs)``。"""
        from db import session  # 延迟导入，避免 session ↔ engine 的环
        return session.connection(settings=self.settings, **kwargs)


_ENGINE: Optional[Engine] = None
_LOCK = threading.Lock()


def get_engine(settings: Optional[DBSettings] = None) -> Engine:
    """进程级单例；首次调用按 ``DBSettings.from_env()`` 装配。"""
    global _ENGINE
    with _LOCK:
        if _ENGINE is None:
            _ENGINE = Engine(settings or DBSettings.from_env())
        return _ENGINE


def dispose() -> None:
    """丢弃单例（测试 / 配置变更后重建）。sqlite 无连接池，无需关闭任何连接。"""
    global _ENGINE
    with _LOCK:
        _ENGINE = None
