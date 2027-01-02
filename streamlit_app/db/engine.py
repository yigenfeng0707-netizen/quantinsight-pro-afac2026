# -*- coding: utf-8 -*-
"""引擎描述对象（QI-DL-015）→ SQLAlchemy engine 工厂（QI-DL-032）

``Engine`` 仍是"配置 + PRAGMA + 预算"的载体，供 ``db.session.connection()`` 默认取用。
进程级单例（模块级变量 + 锁），**不用** ``st.cache_resource``：守护线程与脚本没有 ScriptRunContext。

QI-DL-032 起 ``Engine.sa(read_only=…)`` 懒建并缓存 SQLAlchemy Core engine，供 ``db.repo`` 仓库层使用；
``db.session.connection()`` 的裸 sqlite3 路径与签名不变（迁移期两条路径并存，SQL 用 ``:name`` 参数共享）。
SQLAlchemy 按需 import：不进仓库层的进程不为它付 import 成本。
"""

from __future__ import annotations

import threading
from dataclasses import dataclass, field
from typing import Any, Dict, Optional

from db.config import BACKEND_POSTGRES, BACKEND_SQLITE, DBSettings
from db.dialect import pg_sa_url
from db.errors import PermanentDBError

# sqlite 连接统一 PRAGMA（见 db.session.connection）
SQLITE_PRAGMAS: Dict[str, Any] = {
    "journal_mode": "WAL",
    "synchronous": "NORMAL",
    "foreign_keys": "ON",
}

# PG 按角色/读写分级连接池（QI-DL-035 第一步）：
# - 仓库层统一走 SA QueuePool，不在其上叠加 psycopg_pool（避免池上加池导致连接数翻倍）。
# - rw：min 常驻 pool_size=2，max = pool_size + max_overflow = 10（Spec min 2 / max 10）。
# - ro：pool_size=2，max = 4——兼容 01_schema.sql 中 qi_dataagent_ro 的 CONNECTION LIMIT 4；
#   即便 ro/rw 同用 qi_app 账号，峰值合计 14 也低于其 CONNECTION LIMIT 20。
PG_POOL_PROFILES: Dict[str, Dict[str, Any]] = {
    "rw": {"pool_size": 2, "max_overflow": 8, "pool_timeout": 5.0, "pool_recycle": 1800},
    "ro": {"pool_size": 2, "max_overflow": 2, "pool_timeout": 5.0, "pool_recycle": 1800},
}
# 写路径会话 statement_timeout 上限：与 01_schema.sql 的 qi_app GUC（30s）一致，
# 防止 stmt_write_ms 默认 120s 把服务端 30s 护栏放大（会话 SET 会覆盖角色 GUC）。
PG_RW_STMT_TIMEOUT_MAX_MS = 30_000


def pg_pool_capacity(read_only: bool) -> int:
    """单 Engine 对应池的最大物理连接数（pool_size + max_overflow）。"""
    p = PG_POOL_PROFILES["ro" if read_only else "rw"]
    return int(p["pool_size"] + p["max_overflow"])


def pg_statement_timeout_ms(settings: DBSettings, *, read_only: bool) -> int:
    """该池启动期下发的 ``statement_timeout``（毫秒）；≤0 表示不下发、继承角色 GUC。"""
    raw_ms = int(settings.stmt_read_ms if read_only else settings.stmt_write_ms)
    return min(raw_ms, PG_RW_STMT_TIMEOUT_MAX_MS) if not read_only else raw_ms


def build_sa_engine(settings: DBSettings, *, read_only: bool = False):
    """SQLAlchemy Core engine（QI-DL-032 仓库层的连接来源）。

    SQLite：``NullPool``——每次操作新连接，与 A5/A9 的"按操作开关"同语义，progress-handler 的语句预算
    也天然按次重置（池化连接会带着过期 deadline 误杀语句）；``creator`` 复用 ``db.session._open_dbapi``
    的 URI / PRAGMA 逻辑（Windows 中文路径已验证，不走 URL 拼接）。

    - **rw**（``read_only=False``）：``begin`` 事件发 ``BEGIN IMMEDIATE``（pysqlite 的 ``isolation_level=None``
      技法：先拿写锁再读写，等待受 busy_timeout 约束）。
    - **ro**（``read_only=True``）：``mode=ro`` + ``query_only``，物理上无法写入；不装 begin 监听
      （只读连接上 BEGIN IMMEDIATE 会失败），仓库层用 AUTOCOMMIT 读。

    PG（``QI_PG_DSN`` / ``QI_PG_RO_DSN``，QI-DL-033 + QI-DL-035）：``postgresql+psycopg://`` + QueuePool
    按读写分池（容量见 ``PG_POOL_PROFILES``）+ ``pool_pre_ping=True`` + 启动期 ``-c statement_timeout``
    分级（``stmt_read_ms`` / ``stmt_write_ms``，写封顶 ``PG_RW_STMT_TIMEOUT_MAX_MS``；预算 ≤0 时不下发，
    保留角色 GUC）。会话级 ``statement_timeout`` 会覆盖角色 GUC：调用方若把 ``pg_ro_dsn`` 指向
    ``qi_dataagent_ro`` 等带严格 GUC 的角色，需自行确保 ``stmt_read_ms`` 不放宽其预算（DataAgent 的
    5s 强制护栏已由 ``data_agent/sql_runner.py``（QI-DL-036）在事务内 ``SET LOCAL statement_timeout``
    + ``SET TRANSACTION READ ONLY`` 兜底）。ro/rw 权限由 01_schema.sql 的 GRANT/GUC 保证。
    """
    if settings.backend == BACKEND_POSTGRES:
        dsn = settings.pg_ro_dsn if (read_only and settings.pg_ro_dsn) else settings.pg_dsn
        if not dsn:
            raise PermanentDBError("backend=postgres 需要 QI_PG_DSN")
        from sqlalchemy import create_engine
        from sqlalchemy.pool import QueuePool

        profile = PG_POOL_PROFILES["ro" if read_only else "rw"]
        stmt_ms = pg_statement_timeout_ms(settings, read_only=read_only)
        connect_args: Dict[str, Any] = {}
        if stmt_ms > 0:
            connect_args["options"] = f"-c statement_timeout={stmt_ms}"
        return create_engine(
            pg_sa_url(dsn),
            poolclass=QueuePool,
            pool_size=profile["pool_size"],
            max_overflow=profile["max_overflow"],
            pool_timeout=profile["pool_timeout"],
            pool_recycle=profile["pool_recycle"],
            pool_pre_ping=True,
            connect_args=connect_args,
        )
    if settings.backend != BACKEND_SQLITE:
        raise PermanentDBError(f"backend={settings.backend!r} 不支持（支持 {BACKEND_SQLITE} / {BACKEND_POSTGRES}）")
    if settings.sqlite_path is None:
        raise PermanentDBError("sqlite backend 需要 sqlite_path")
    from sqlalchemy import create_engine, event
    from sqlalchemy.pool import NullPool
    from db import session as _session

    def _creator():
        return _session._open_dbapi(settings.sqlite_path, read_only=read_only,   # type: ignore[arg-type]
                                    busy_ms=int(settings.busy_timeout_ms), row_factory=None)

    eng = create_engine("sqlite://", poolclass=NullPool, creator=_creator)
    budget_ms = int(settings.stmt_read_ms if read_only else settings.stmt_write_ms)

    @event.listens_for(eng, "connect")
    def _on_connect(dbapi_conn, _rec):
        dbapi_conn.isolation_level = None            # pysqlite 不再自动 BEGIN，由 begin 事件决定
        _session._install_stmt_budget(dbapi_conn, budget_ms)

    if not read_only:
        @event.listens_for(eng, "begin")
        def _on_begin(sa_conn):
            sa_conn.exec_driver_sql("BEGIN IMMEDIATE")

    return eng


@dataclass(frozen=True)
class Engine:
    """轻量描述对象：backend + settings（+ 懒建的 SQLAlchemy engine 缓存）。"""

    settings: DBSettings = field(default_factory=DBSettings)
    pragmas: Dict[str, Any] = field(default_factory=lambda: dict(SQLITE_PRAGMAS))
    # 懒建缓存：{"ro": Engine, "rw": Engine}。dict 本身可变，frozen 不受影响；dispose() 释放
    _sa: Dict[str, Any] = field(default_factory=dict, compare=False, repr=False)

    @property
    def backend(self) -> str:
        return self.settings.backend

    @property
    def is_sqlite(self) -> bool:
        return self.settings.backend == BACKEND_SQLITE

    def sa(self, *, read_only: bool = False):
        """SQLAlchemy engine（懒建、缓存；``dispose()`` 释放）。语义见 ``build_sa_engine``。"""
        key = "ro" if read_only else "rw"
        with _LOCK:
            eng = self._sa.get(key)
            if eng is None:
                eng = self._sa[key] = build_sa_engine(self.settings, read_only=read_only)
            return eng

    def dispose(self) -> None:
        """释放本实例缓存的 ro/rw SQLAlchemy engine 连接池（PG pool_pre_ping / SQLite NullPool 均安全）。"""
        with _LOCK:
            cached = list(self._sa.values())
            self._sa.clear()
        for eng in cached:
            eng.dispose()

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
        # pg_dsn / pg_ro_dsn 含口令，刻意不进 describe()（有单测守卫）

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
    """丢弃单例并释放其 SQLAlchemy engine（测试 / 配置变更后重建）。
    sqlite 走 NullPool，没有需要关闭的常驻连接。"""
    global _ENGINE
    with _LOCK:
        old, _ENGINE = _ENGINE, None
    if old is not None:
        for eng in old._sa.values():
            eng.dispose()
