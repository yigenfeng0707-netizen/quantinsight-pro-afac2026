# -*- coding: utf-8 -*-
"""运行期文档状态存储后端（QI-DL-035 运行期 JSON 入 PG 的第一步可插拔层）。

承载三类小型运行期状态列表：模拟盘 orders、调度 tasks、预警 alerts。原实现各自把内存列表
直接 ``write_text`` 全量覆盖本地 JSON（非原子、容器重建即丢）；本模块统一为 ``load/save`` 接口：

- ``JsonDocumentStore``（默认，``QI_RUNTIME_STATE_BACKEND=json``）：文件路径与 JSON 格式完全不变，
  改为 ``<file>.tmp`` 写入 + flush/fsync + ``os.replace`` **原子替换**，进程内多实例共享锁串行写。
  ``path_fn`` 动态求值，保持测试对模块级 ``TRADES_DIR`` 等常量的 monkeypatch 生效。
- ``PgDocumentStore``（``QI_RUNTIME_STATE_BACKEND=pg``）：写入 PG ``app_state.documents``
  （``PRIMARY KEY (namespace, doc_id)``，payload 为 jsonb 数组），单语句
  ``INSERT … ON CONFLICT … DO UPDATE`` **原子替换整份文档**并递增 ``version``；
  复用进程级 ``get_engine`` 连接池（不另建池），缺 ``QI_PG_DSN`` 抛 ``PermanentDBError``，
  绝不静默退回临时本地 JSON。DDL 由 ``deploy/pg/01_schema.sql``（``qi_owner``）负责，本层不跑 DDL。

边界说明（诚实口径）：这一层与现有内存列表语义一致，``save`` 是整文档原子替换（非逐条行级并发合并）；
解决的是“本地文件非原子覆盖 + 重启/换后端不持久”的问题，跨实例并发丢更新留待后续逐实体 Repository。
"""
from __future__ import annotations

import json
import os
import threading
from dataclasses import replace
from pathlib import Path
from typing import Callable, Optional

from db.config import BACKEND_POSTGRES, DBSettings
from db.errors import PermanentDBError

RUNTIME_BACKEND_JSON = "json"
RUNTIME_BACKEND_PG = "pg"

_JSON_WRITE_LOCK = threading.RLock()

_PG_LOAD_SQL = (
    "SELECT payload FROM app_state.documents WHERE namespace=:ns AND doc_id=:doc"
)
_PG_SAVE_SQL = (
    "INSERT INTO app_state.documents (namespace, doc_id, payload, version, updated_at) "
    "VALUES (:ns, :doc, CAST(:payload AS jsonb), 1, now()) "
    "ON CONFLICT (namespace, doc_id) DO UPDATE SET "
    "payload=excluded.payload, version=app_state.documents.version + 1, updated_at=now()"
)


class JsonDocumentStore:
    """原子 JSON 文件文档存储（默认后端，格式与旧版一致）。"""

    def __init__(self, path_fn: Callable[[], Path]):
        self._path_fn = path_fn

    def load(self) -> list:
        path = Path(self._path_fn())
        try:
            if not path.exists():
                return []
            data = json.loads(path.read_text(encoding="utf-8"))
            return data if isinstance(data, list) else []
        except Exception:
            return []

    def save(self, items: list) -> None:
        path = Path(self._path_fn())
        with _JSON_WRITE_LOCK:
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp = path.with_name(f"{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
            try:
                with open(tmp, "w", encoding="utf-8") as f:
                    json.dump(list(items), f, ensure_ascii=False, indent=2)
                    f.flush()
                    try:
                        os.fsync(f.fileno())
                    except OSError:
                        pass
                os.replace(tmp, path)
            finally:
                try:
                    tmp.unlink(missing_ok=True)
                except OSError:
                    pass


class PgDocumentStore:
    """PostgreSQL ``app_state.documents`` 文档存储（原子 UPSERT + version 递增）。"""

    def __init__(self, namespace: str, doc_id: str, settings: Optional[DBSettings] = None, *, engine=None):
        st = settings or DBSettings.from_env()
        if engine is None and not st.pg_dsn:
            raise PermanentDBError("PgDocumentStore 需要 QI_PG_DSN（或显式注入 engine）；拒绝退回本地 JSON")
        self.settings = replace(st, backend=BACKEND_POSTGRES)
        self.namespace = namespace
        self.doc_id = doc_id
        self._engine = engine

    def _sa_engine(self, read_only: bool):
        if self._engine is not None:
            return self._engine
        from db.engine import get_engine
        return get_engine(self.settings).sa(read_only=read_only)

    def load(self) -> list:
        from sqlalchemy import text

        eng = self._sa_engine(read_only=True)
        with eng.connect() as conn:
            row = conn.execute(text(_PG_LOAD_SQL), {"ns": self.namespace, "doc": self.doc_id}).first()
        if not row:
            return []
        data = row[0]
        if isinstance(data, str):
            data = json.loads(data)
        return data if isinstance(data, list) else []

    def save(self, items: list) -> None:
        from sqlalchemy import text

        eng = self._sa_engine(read_only=False)
        payload = json.dumps(list(items), ensure_ascii=False, default=str)
        with eng.begin() as conn:
            conn.execute(text(_PG_SAVE_SQL),
                         {"ns": self.namespace, "doc": self.doc_id, "payload": payload})


def runtime_state_backend() -> str:
    return (os.environ.get("QI_RUNTIME_STATE_BACKEND", RUNTIME_BACKEND_JSON).strip().lower()
            or RUNTIME_BACKEND_JSON)


def build_document_store(namespace: str, doc_id: str, path_fn: Callable[[], Path],
                         settings: Optional[DBSettings] = None):
    """按 ``QI_RUNTIME_STATE_BACKEND`` 构造文档存储（默认 ``json``，可选 ``pg``）。"""
    b = runtime_state_backend()
    if b == RUNTIME_BACKEND_JSON:
        return JsonDocumentStore(path_fn)
    if b == RUNTIME_BACKEND_PG:
        return PgDocumentStore(namespace, doc_id, settings=settings)
    raise PermanentDBError(f"未知 QI_RUNTIME_STATE_BACKEND={b!r}，可选 json / pg")


__all__ = ["RUNTIME_BACKEND_JSON", "RUNTIME_BACKEND_PG", "JsonDocumentStore", "PgDocumentStore",
           "runtime_state_backend", "build_document_store"]
