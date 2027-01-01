# -*- coding: utf-8 -*-
"""审计 sink（QI-DL-016，engine-agnostic）

事件模型
--------
``AuditEvent``（frozen dataclass）：``event_id``（客户端生成 uuid4）、``ts``、``actor``、``action``、
``resource``、``outcome``、``detail_json``、``schema_v=1``；``to_row()`` 给出与表列一致的元组。

sink 语义（``AuditSink`` Protocol：``emit(ev, *, budget_ms=None) -> bool``）
--------------------------------------------------------------------------
- **瞬时**错误（锁 / IO / 连接抖动）：同一 ``event_id`` 有界重试 ≤ ``RETRY_MAX_ATTEMPTS`` 次，
  指数退避 + 抖动，总预算默认 ``DEFAULT_BUDGET_MS``；耗尽抛 ``TransientDBError``（调用方 fail-closed）。
- **约束 / 永久**错误：立即抛 ``ConstraintRejected`` / ``PermanentDBError``，不重试。
- 未知错误：``classify()`` 保守归为永久，同样不重试。
- 返回 ``True`` 表示事件已持久化（幂等：重复 ``event_id`` 也算已写）。

实现
----
- ``SqliteAuditSink``：独立 ``audit.db``（``QI_AUDIT_DB`` 可覆盖），表 ``audit_event``，
  ``event_id`` PRIMARY KEY 幂等；**append-only**：触发器拒绝 UPDATE / DELETE（sqlite 无 TRUNCATE 语句）。
  写入用 ``INSERT ... ON CONFLICT(event_id) DO NOTHING``——**禁 ``OR IGNORE``**，它会吞掉所有约束错误。
- ``PgAuditSink``（QI-DL-037）：PG 表 ``audit.event_log``（``deploy/pg/01_schema.sql`` 由 ``qi_owner``
  建表与触发器，sink 自身**不跑 DDL**），同样 ``ON CONFLICT (event_id) DO NOTHING`` 幂等 + append-only
  触发器拒 UPDATE/DELETE/TRUNCATE；复用进程级 ``get_engine`` 的 rw 连接池，不在其上叠池；缺 ``pg_dsn``
  直接抛 ``PermanentDBError``（绝不静默退回临时本地盘）。
  注意：PG 的 ``audit.audit_log`` 是 DataAgent 问答审计专用表（列与 FK 不同），与通用事件表分表。
- ``SpoolAuditSink``：事件 JSON 落 ``audit_spool/<event_id>.json``，仅诊断，**不算已写**。
- ``CompositeAuditSink(primary, spool)``：先 spool 再 primary，结果以 primary 为准。
- ``NullSink``：仅测试；``get_audit_sink()`` 在非测试环境遇到 ``null`` 配置抛 ``PermanentDBError``。

``get_audit_sink()`` 进程级单例（锁 + 模块级变量；不用 ``st.cache_resource``）。
"""

from __future__ import annotations

import json
import logging
import os
import random
import sqlite3  # noqa: F401 - 分类依赖 sqlite3 异常属性；保留以示意图
import threading
import time
import uuid
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, Optional, Protocol, runtime_checkable

from db.config import (AUDIT_SINK_COMPOSITE, AUDIT_SINK_NULL, AUDIT_SINK_PG, AUDIT_SINK_SQLITE,
                       BACKEND_POSTGRES, DBSettings, is_test_env, resolve_audit_db_path,
                       resolve_audit_spool_dir, validate_audit_sink)
from db.errors import ConstraintRejected, DBError, PermanentDBError, TransientDBError, classify

logger = logging.getLogger(__name__)

SCHEMA_V = 1
RETRY_MAX_ATTEMPTS = 3
DEFAULT_BUDGET_MS = 2000
_BASE_DELAY_MS = 50.0

MAX_SQL_DETAIL_CHARS = 2000  # detail 里 SQL 文本的截断长度（审计行不必完整存 SQL）

_COLUMNS = ("event_id", "ts", "actor", "action", "resource", "outcome", "detail_json", "schema_v")

_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS audit_event (
    event_id    TEXT PRIMARY KEY,
    ts          TEXT NOT NULL,
    actor       TEXT,
    action      TEXT NOT NULL,
    resource    TEXT,
    outcome     TEXT NOT NULL,
    detail_json TEXT,
    schema_v    INTEGER NOT NULL DEFAULT 1
);
CREATE INDEX IF NOT EXISTS idx_audit_event_ts ON audit_event(ts);
CREATE INDEX IF NOT EXISTS idx_audit_event_action_ts ON audit_event(action, ts);

-- append-only：拒绝任何 UPDATE / DELETE（sqlite 没有 TRUNCATE 语句，全表 DELETE 由 DELETE 触发器拦下）
CREATE TRIGGER IF NOT EXISTS trg_audit_event_no_update BEFORE UPDATE ON audit_event
BEGIN
    SELECT RAISE(ABORT, 'audit_event is append-only: UPDATE rejected');
END;
CREATE TRIGGER IF NOT EXISTS trg_audit_event_no_delete BEFORE DELETE ON audit_event
BEGIN
    SELECT RAISE(ABORT, 'audit_event is append-only: DELETE rejected');
END;
"""

# 注意：是 ON CONFLICT(event_id) DO NOTHING，不是 INSERT OR IGNORE——后者会吞掉 NOT NULL 等所有约束错误
_INSERT_SQL = (
    "INSERT INTO audit_event (event_id, ts, actor, action, resource, outcome, detail_json, schema_v) "
    "VALUES (?, ?, ?, ?, ?, ?, ?, ?) "
    "ON CONFLICT(event_id) DO NOTHING"
)


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="microseconds")


def _dumps(obj: Any) -> str:
    try:
        return json.dumps(obj, ensure_ascii=False, sort_keys=True, default=str)
    except Exception as e:  # pragma: no cover - default=str 兜底后极少发生
        logger.warning("[audit] detail_json 序列化失败，降级为字符串: %s", e)
        return json.dumps({"_unserializable": str(obj)}, ensure_ascii=False)


# ============================================================================
# 事件
# ============================================================================

@dataclass(frozen=True)
class AuditEvent:
    """一条审计事件（不可变）。``event_id`` 默认客户端生成 uuid4（hex）。"""

    event_id: str = field(default_factory=lambda: uuid.uuid4().hex)
    ts: str = field(default_factory=_utc_now_iso)
    actor: str = ""
    action: str = ""
    resource: str = ""
    outcome: str = "success"
    detail_json: str = "{}"
    schema_v: int = SCHEMA_V

    @classmethod
    def create(cls, action: str, *, actor: str = "", resource: str = "", outcome: str = "success",
               detail: Any = None, event_id: Optional[str] = None, ts: Optional[str] = None) -> "AuditEvent":
        """便捷构造：``detail`` 为任意可序列化对象，内部转为 ``detail_json``。"""
        return cls(
            event_id=event_id or uuid.uuid4().hex,
            ts=ts or _utc_now_iso(),
            actor=actor,
            action=action,
            resource=resource,
            outcome=outcome,
            detail_json=detail if isinstance(detail, str) else _dumps({} if detail is None else detail),
            schema_v=SCHEMA_V,
        )

    def to_row(self) -> tuple:
        return (self.event_id, self.ts, self.actor, self.action, self.resource,
                self.outcome, self.detail_json, int(self.schema_v))

    def to_dict(self) -> Dict[str, Any]:
        return {
            "event_id": self.event_id, "ts": self.ts, "actor": self.actor, "action": self.action,
            "resource": self.resource, "outcome": self.outcome, "detail_json": self.detail_json,
            "schema_v": self.schema_v,
        }

    def detail(self) -> Any:
        try:
            return json.loads(self.detail_json) if self.detail_json else None
        except (TypeError, ValueError):
            return self.detail_json


# ============================================================================
# 重试策略
# ============================================================================

def emit_with_retry(emit_once: Callable[..., bool], ev: AuditEvent, *, budget_ms: Optional[int] = None,
                    max_attempts: int = RETRY_MAX_ATTEMPTS, sleep: Callable[[float], None] = time.sleep,
                    rand: Callable[[], float] = random.random) -> bool:
    """执行 ``emit_once(ev, budget_ms=剩余预算)``，按 Protocol 语义处理错误。

    - 瞬时：重试到 ``max_attempts`` 或预算耗尽 → 抛 ``TransientDBError``
    - 约束 / 永久 / 未知：立即抛 ``ConstraintRejected`` / ``PermanentDBError``，不重试
    """
    budget_s = float(DEFAULT_BUDGET_MS if budget_ms is None else budget_ms) / 1000.0
    start = time.monotonic()
    attempt = 0
    while True:
        attempt += 1
        remaining_ms = int(max(0.0, (budget_s - (time.monotonic() - start)) * 1000))
        try:
            return bool(emit_once(ev, budget_ms=remaining_ms))
        except Exception as e:  # noqa: BLE001 - 下面统一分类
            err = classify(e)
            if not isinstance(err, TransientDBError):
                raise err from e
            if attempt >= max_attempts or remaining_ms <= 0:
                raise TransientDBError(
                    f"audit emit 重试耗尽（attempts={attempt}, budget_ms={int(budget_s * 1000)}）: {err}",
                    cause=e) from e
            # 指数退避 + 全抖动：50ms × 2^(n-1) × U(1, 2)
            delay_ms = min(_BASE_DELAY_MS * (2 ** (attempt - 1)) * (1.0 + rand()), remaining_ms)
            logger.warning("[audit] 瞬时错误，%d/%d 次重试（%.0fms 后）: %s", attempt, max_attempts, delay_ms, err)
            sleep(delay_ms / 1000.0)


# ============================================================================
# Sink 实现
# ============================================================================

@runtime_checkable
class AuditSink(Protocol):
    def emit(self, ev: AuditEvent, *, budget_ms: Optional[int] = None) -> bool:
        ...


class SqliteAuditSink:
    """独立 audit.db，append-only，``event_id`` 幂等。"""

    def __init__(self, path=None, *, settings: Optional[DBSettings] = None, busy_timeout_ms: Optional[int] = None):
        self.path = Path(path) if path is not None else resolve_audit_db_path()
        st = settings.with_sqlite_path(self.path) if settings is not None else DBSettings(
            backend="sqlite", sqlite_path=self.path, busy_timeout_ms=DEFAULT_BUDGET_MS)
        if busy_timeout_ms is not None:
            st = replace(st, busy_timeout_ms=int(busy_timeout_ms))
        self.settings = st
        self._schema_ready = False
        self.attempts = 0  # 诊断：累计尝试次数（测试用）

    # -- 内部 ---------------------------------------------------------------
    def _open(self, **kw):
        from db import session
        return session.connection(path=self.path, settings=self.settings, **kw)

    def ensure_schema(self) -> None:
        """建表 / 索引 / 触发器（幂等）。"""
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self._open(write=True) as conn:
            conn.executescript(_SCHEMA_SQL)
        self._schema_ready = True

    def _emit_once(self, ev: AuditEvent, *, budget_ms: Optional[int] = None) -> bool:
        self.attempts += 1
        if not self._schema_ready:
            self.ensure_schema()
        # 单次尝试的锁等待不超过剩余预算
        timeout_ms = self.settings.busy_timeout_ms
        if budget_ms is not None:
            timeout_ms = min(timeout_ms, max(1, budget_ms))
        with self._open(write=True, timeout_ms=timeout_ms) as conn:
            conn.execute(_INSERT_SQL, ev.to_row())
        return True

    # -- Protocol -----------------------------------------------------------
    def emit(self, ev: AuditEvent, *, budget_ms: Optional[int] = None) -> bool:
        return emit_with_retry(self._emit_once, ev, budget_ms=budget_ms)

    def count(self) -> int:
        with self._open(read_only=True) as conn:
            return int(conn.execute("SELECT COUNT(*) FROM audit_event").fetchone()[0])

    def fetch(self, action: Optional[str] = None, limit: int = 100) -> list:
        with self._open(read_only=True) as conn:
            if action:
                rows = conn.execute(
                    "SELECT * FROM audit_event WHERE action = ? ORDER BY ts DESC LIMIT ?", (action, limit)
                ).fetchall()
            else:
                rows = conn.execute("SELECT * FROM audit_event ORDER BY ts DESC LIMIT ?", (limit,)).fetchall()
        return [dict(r) for r in rows]


_PG_INSERT_SQL = (
    "INSERT INTO audit.event_log (event_id, ts, actor, action, resource, outcome, detail_json, schema_v) "
    "VALUES (:event_id, CAST(:ts AS timestamptz), :actor, :action, :resource, :outcome, :detail_json, :schema_v) "
    "ON CONFLICT (event_id) DO NOTHING"
)


class PgAuditSink:
    """PostgreSQL ``audit.event_log`` append-only sink（QI-DL-037）。

    - 复用进程级 ``get_engine`` 的 SA rw QueuePool（或通过 ``engine`` 显式注入测试引擎），不另建池。
    - 每次写入在事务内 ``set_config('statement_timeout', ..., true)`` 限定剩余预算（≤30s），提交后自动失效。
    - 把 SA 包裹的数据库异常还原为原始驱动异常（``.orig``）再交给 ``classify``，确保 SQLSTATE 分类准确。
    """

    def __init__(self, settings: Optional[DBSettings] = None, *, dsn: Optional[str] = None, engine=None):
        st = settings or DBSettings.from_env()
        pg_dsn = dsn or st.pg_dsn
        if engine is None and not pg_dsn:
            raise PermanentDBError("PgAuditSink 需要 QI_PG_DSN（或显式注入 engine）；拒绝退回临时本地盘审计")
        self.settings = replace(st, backend=BACKEND_POSTGRES, pg_dsn=pg_dsn)
        self._engine = engine
        self.attempts = 0

    def _sa_engine(self):
        if self._engine is None:
            from db.engine import get_engine
            self._engine = get_engine(self.settings).sa(read_only=False)
        return self._engine

    def _emit_once(self, ev: AuditEvent, *, budget_ms: Optional[int] = None) -> bool:
        from sqlalchemy import text
        from db.engine import PG_RW_STMT_TIMEOUT_MAX_MS

        self.attempts += 1
        params = dict(zip(_COLUMNS, ev.to_row()))
        try:
            with self._sa_engine().begin() as conn:
                if budget_ms is not None and int(budget_ms) > 0:
                    ms = min(int(budget_ms), PG_RW_STMT_TIMEOUT_MAX_MS)
                    conn.execute(text("SELECT set_config('statement_timeout', :ms, true)"), {"ms": str(ms)})
                conn.execute(text(_PG_INSERT_SQL), params)
            return True
        except Exception as e:  # noqa: BLE001 - 统一解包给 emit_with_retry 的 classify
            orig = getattr(e, "orig", None)
            if orig is not None:
                raise orig from e
            raise

    # -- Protocol -----------------------------------------------------------
    def emit(self, ev: AuditEvent, *, budget_ms: Optional[int] = None) -> bool:
        return emit_with_retry(self._emit_once, ev, budget_ms=budget_ms)


class SpoolAuditSink:
    """把事件 JSON 落到 ``audit_spool/<event_id>.json``。仅诊断用途：``emit`` **永远返回 False**（不算已写）。"""

    def __init__(self, directory=None, *, audit_db_path: Optional[Path] = None):
        self.directory = Path(directory) if directory is not None else resolve_audit_spool_dir(audit_db_path)

    def path_for(self, ev: AuditEvent) -> Path:
        return self.directory / f"{ev.event_id}.json"

    def emit(self, ev: AuditEvent, *, budget_ms: Optional[int] = None) -> bool:
        try:
            self.directory.mkdir(parents=True, exist_ok=True)
            tmp = self.path_for(ev).with_name(f"{ev.event_id}.json.tmp")
            tmp.write_text(json.dumps(ev.to_dict(), ensure_ascii=False, sort_keys=True), encoding="utf-8")
            os.replace(tmp, self.path_for(ev))
        except Exception as e:  # noqa: BLE001 - 诊断通道，失败只记日志
            logger.warning("[audit] spool 落盘失败（忽略）: %s", e)
        return False


class CompositeAuditSink:
    """先 spool（尽力而为，结果忽略），再 primary；返回值与异常以 primary 为准。"""

    def __init__(self, primary: AuditSink, spool: Optional[SpoolAuditSink] = None,
                 *, audit_db_path: Optional[Path] = None):
        self.primary = primary
        self.spool = spool or SpoolAuditSink(audit_db_path=audit_db_path)

    def emit(self, ev: AuditEvent, *, budget_ms: Optional[int] = None) -> bool:
        try:
            self.spool.emit(ev)
        except Exception:  # pragma: no cover - spool 自身已吞异常
            pass
        return bool(self.primary.emit(ev, budget_ms=budget_ms))


class NullSink:
    """仅测试用：什么都不写，返回配置的结果（默认 True）。"""

    def __init__(self, result: bool = True):
        self.result = result
        self.events: list = []

    def emit(self, ev: AuditEvent, *, budget_ms: Optional[int] = None) -> bool:
        self.events.append(ev)
        return self.result


# ============================================================================
# 工厂（进程级单例）
# ============================================================================

_SINK: Optional[AuditSink] = None
_SINK_LOCK = threading.Lock()


def build_audit_sink(settings: Optional[DBSettings] = None) -> AuditSink:
    """按配置装配 sink（不缓存）。"""
    st = settings or DBSettings.from_env()
    validate_audit_sink(st.audit_sink)
    if st.audit_sink == AUDIT_SINK_NULL:
        if not is_test_env():
            raise PermanentDBError(
                "QI_AUDIT_SINK=null 仅限测试环境（需 PYTEST_CURRENT_TEST）；"
                "生产必须保留审计，可选 sqlite / sqlite+spool / pg")
        return NullSink()
    if st.audit_sink == AUDIT_SINK_PG:
        return PgAuditSink(settings=st)
    primary = SqliteAuditSink(path=st.audit_db_path, settings=st)
    if st.audit_sink == AUDIT_SINK_COMPOSITE:
        return CompositeAuditSink(primary, SpoolAuditSink(audit_db_path=st.audit_db_path))
    return primary


def get_audit_sink(settings: Optional[DBSettings] = None) -> AuditSink:
    """进程级单例。配置错误（未知 sink / 非测试环境 null）抛 ``PermanentDBError``。"""
    global _SINK
    with _SINK_LOCK:
        if _SINK is None:
            _SINK = build_audit_sink(settings)
        return _SINK


def reset_audit_sink() -> None:
    """丢弃单例（测试 / 配置变更后重建）。"""
    global _SINK
    with _SINK_LOCK:
        _SINK = None


def emit_audit(action: str, *, actor: str = "", resource: str = "", outcome: str = "success",
               detail: Any = None, sink: Optional[AuditSink] = None, budget_ms: Optional[int] = None) -> bool:
    """一步到位：构造事件并写入。异常按 sink 语义原样抛出，由调用方决定 fail-closed / open。"""
    ev = AuditEvent.create(action, actor=actor, resource=resource, outcome=outcome, detail=detail)
    (sink or get_audit_sink()).emit(ev, budget_ms=budget_ms)
    return True


__all__ = [
    "SCHEMA_V", "RETRY_MAX_ATTEMPTS", "DEFAULT_BUDGET_MS",
    "AuditEvent", "AuditSink", "SqliteAuditSink", "PgAuditSink", "SpoolAuditSink", "CompositeAuditSink", "NullSink",
    "emit_with_retry", "build_audit_sink", "get_audit_sink", "reset_audit_sink", "emit_audit",
]
