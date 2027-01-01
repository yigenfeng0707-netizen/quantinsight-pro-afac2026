# -*- coding: utf-8 -*-
"""数据库配置（QI-DL-015）：``DBSettings`` + ``from_env()``（仅标准库）

路径解析复用第一波的统一入口：``features.sqlite_data_layer.resolve_db_path()`` 与
``auth.database.resolve_users_db_path()``（二者都已支持环境变量覆盖），本模块不再各自拼路径。

环境变量
=========================  ========  ==========================================================
名称                       默认      含义
=========================  ========  ==========================================================
QI_DB_BACKEND              sqlite    sqlite / postgres（本波只实现 sqlite；postgres 为枚举预留）
QI_PG_DSN                   (空)      postgres 后端的连接串（postgresql+psycopg://…，经 Studio Secrets 注入；sqlite 忽略）
QI_PG_RO_DSN                (空)      可选只读连接串（如 qi_dataagent_ro 角色）；未设则只读池复用 QI_PG_DSN（QI-DL-035）
QI_DB_BUSY_TIMEOUT_MS      5000      锁等待（busy_timeout）；QIDataDB 自身沿用历史 30s（见 from_env 参数）
QI_STMT_READ_MS            5000      只读连接的单语句预算（progress handler 近似）
QI_STMT_WRITE_MS           120000    写连接的单语句预算；0 = 关闭预算
QI_AUDIT_SINK              sqlite    sqlite / sqlite+spool / pg / null（null 仅测试环境，否则 PermanentDBError）
QI_AUDIT_DB                (空)      audit.db 路径；空则 users.db 同目录
QI_AUDIT_SPOOL_DIR         (空)      审计 spool 目录；空则 audit.db 同目录下 audit_spool/
=========================  ========  ==========================================================
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Optional

from db.errors import PermanentDBError

BACKEND_SQLITE = "sqlite"
BACKEND_POSTGRES = "postgres"
BACKENDS = (BACKEND_SQLITE, BACKEND_POSTGRES)

AUDIT_SINK_SQLITE = "sqlite"
AUDIT_SINK_COMPOSITE = "sqlite+spool"
AUDIT_SINK_PG = "pg"
AUDIT_SINK_NULL = "null"
AUDIT_SINKS = (AUDIT_SINK_SQLITE, AUDIT_SINK_COMPOSITE, AUDIT_SINK_PG, AUDIT_SINK_NULL)

DEFAULT_BUSY_TIMEOUT_MS = 5000
DEFAULT_STMT_READ_MS = 5000
DEFAULT_STMT_WRITE_MS = 120000


def _env_str(name: str, default: str = "") -> str:
    v = os.environ.get(name, "")
    return v.strip() if v.strip() else default


def _env_int(name: str, default: int) -> int:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return int(default)
    try:
        return int(raw)
    except ValueError:
        return int(default)


def resolve_audit_db_path() -> Path:
    """audit.db 路径：``QI_AUDIT_DB`` > users.db 同目录下 ``audit.db``（与持久化快照清单一致）。"""
    env = os.environ.get("QI_AUDIT_DB", "").strip()
    if env:
        return Path(os.path.abspath(os.path.expanduser(env)))
    from auth.database import resolve_users_db_path  # 延迟导入，避免 auth → db → auth 的环
    return Path(resolve_users_db_path()).with_name("audit.db")


def resolve_audit_spool_dir(audit_db_path: Optional[Path] = None) -> Path:
    env = os.environ.get("QI_AUDIT_SPOOL_DIR", "").strip()
    if env:
        return Path(os.path.abspath(os.path.expanduser(env)))
    base = Path(audit_db_path) if audit_db_path is not None else resolve_audit_db_path()
    return base.with_name("audit_spool")


@dataclass(frozen=True)
class DBSettings:
    """进程级数据库配置（不可变）。``sqlite_path`` 指 qi 库；``users_path`` 指用户库。"""

    backend: str = BACKEND_SQLITE
    sqlite_path: Optional[Path] = None
    users_path: Optional[Path] = None
    audit_db_path: Optional[Path] = None
    pg_dsn: Optional[str] = field(default=None, repr=False)   # 含口令：不进 repr（postgres 后端连接串，QI_PG_DSN）
    pg_ro_dsn: Optional[str] = field(default=None, repr=False)  # 可选只读角色 DSN（QI_PG_RO_DSN，QI-DL-035）
    audit_sink: str = AUDIT_SINK_SQLITE
    busy_timeout_ms: int = DEFAULT_BUSY_TIMEOUT_MS
    stmt_read_ms: int = DEFAULT_STMT_READ_MS
    stmt_write_ms: int = DEFAULT_STMT_WRITE_MS

    @classmethod
    def from_env(cls, *, busy_timeout_default: int = DEFAULT_BUSY_TIMEOUT_MS) -> "DBSettings":
        """从环境变量装配。``busy_timeout_default``：未设置 ``QI_DB_BUSY_TIMEOUT_MS`` 时的默认值——
        ``QIDataDB`` 传 30000 以保持其历史写路径行为不变，其余调用方用规范默认 5000。"""
        from features.sqlite_data_layer import resolve_db_path  # 延迟导入：features → db 的反向依赖
        from auth.database import resolve_users_db_path

        backend = _env_str("QI_DB_BACKEND", BACKEND_SQLITE).lower()
        if backend not in BACKENDS:
            raise PermanentDBError(
                f"未知 QI_DB_BACKEND={backend!r}（支持: {', '.join(BACKENDS)}）")
        sink = _env_str("QI_AUDIT_SINK", AUDIT_SINK_SQLITE).lower()
        return cls(
            backend=backend,
            sqlite_path=Path(resolve_db_path()),
            users_path=Path(resolve_users_db_path()),
            audit_db_path=resolve_audit_db_path(),
            pg_dsn=_env_str("QI_PG_DSN") or None,
            pg_ro_dsn=_env_str("QI_PG_RO_DSN") or None,
            audit_sink=sink,
            busy_timeout_ms=max(0, _env_int("QI_DB_BUSY_TIMEOUT_MS", busy_timeout_default)),
            stmt_read_ms=max(0, _env_int("QI_STMT_READ_MS", DEFAULT_STMT_READ_MS)),
            stmt_write_ms=max(0, _env_int("QI_STMT_WRITE_MS", DEFAULT_STMT_WRITE_MS)),
        )

    def with_sqlite_path(self, path) -> "DBSettings":
        """返回指向另一 sqlite 文件（qi 库 / users 库 / audit 库）的配置副本。"""
        return replace(self, sqlite_path=Path(path))

    def with_backend(self, backend: str) -> "DBSettings":
        return replace(self, backend=backend)


def is_test_env() -> bool:
    """是否运行在 pytest 下（``PYTEST_CURRENT_TEST``）。仅用于放行 ``QI_AUDIT_SINK=null``。"""
    return bool(os.environ.get("PYTEST_CURRENT_TEST"))


def validate_audit_sink(name: str) -> str:
    if name not in AUDIT_SINKS:
        raise PermanentDBError(
            f"未知 QI_AUDIT_SINK={name!r}（支持: {', '.join(AUDIT_SINKS)}）")
    return name
