# -*- coding: utf-8 -*-
"""运行期文档状态存储后端（QI-DL-035 运行期 JSON 入 PG + 跨实例并发合并）

承载三类小型运行期状态列表：模拟盘 orders、调度 tasks、预警 alerts。原实现各自把内存列表
直接 ``write_text`` 全量覆盖本地 JSON（非原子、容器重建即丢）；本模块统一为 ``load/save`` 接口：

- ``JsonDocumentStore``（默认，``QI_RUNTIME_STATE_BACKEND=json``）：文件路径与 JSON 格式完全不变，
  改为 ``<file>.tmp`` 写入 + flush/fsync + ``os.replace`` **原子替换**，进程内多实例共享锁串行写。
  ``path_fn`` 动态求值，保持测试对模块级 ``TRADES_DIR`` 等常量的 monkeypatch 生效。
  单容器 / 单写者假设不变（跨进程并发合并见下 PG 后端）。
- ``PgDocumentStore``（``QI_RUNTIME_STATE_BACKEND=pg``）：写入 PG ``app_state.documents``
  （``PRIMARY KEY (namespace, doc_id)``，payload 为 jsonb 数组），复用进程级 ``get_engine``
  连接池（不另建池），缺 ``QI_PG_DSN`` 抛 ``PermanentDBError``，绝不静默退回临时本地 JSON。
  DDL 由 ``deploy/pg/01_schema.sql``（``qi_owner``）负责，本层不跑 DDL。

跨实例并发合并（QI-DL-035 尾项）
--------------------------------
- ``load()`` 记录本实例的基点快照 ``_base``；
- ``save()`` 已 load（基点存在）→ **三向实体合并 + 行锁串行化**：事务内
  ``SELECT … FOR UPDATE`` 取库内最新文档，按实体键
  （``orders → order_id`` / ``alerts → alert_id`` / ``tasks → task_id``；见 ``_DEFAULT_KEY_FIELDS``）
  合并 ``(base, local, stored)``：
    本地新增 / 修改 / 删除胜出；本地未触碰的实体以库内为准（远端新增保留、远端更新保留、远端删除生效）；
  再 ``UPDATE … version=version+1`` 写回并更新基点。并发写者在行锁上串行化、各自在最新版本上合并，
  消除「整份文档后写覆盖前写」的跨实例丢更新（**实体粒度 last-writer-wins，不做字段级合并**）；
- ``save()`` 未经 load（基点 ``None``）或无法按实体键索引（缺键字段 / 重复键 / 非 dict 列表）→
  保守退回整文档原子替换（单语句 ``INSERT … ON CONFLICT DO UPDATE``，与本层旧语义一致）。
- 边界（诚实口径）：合并在写入持久层时发生，不改各功能内存中的列表视图（下次 ``load()`` / 新实例可见）；
  JSON 后端仍是整文件原子替换，不做跨进程合并。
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

# 运行期文档的实体主键字段（跨实例三向合并的索引键）
_DEFAULT_KEY_FIELDS = {
    ("trade_simulator", "orders"): "order_id",
    ("alert_system", "alerts"): "alert_id",
    ("task_scheduler", "tasks"): "task_id",
}

_PG_LOAD_SQL = (
    "SELECT payload FROM app_state.documents WHERE namespace=:ns AND doc_id=:doc"
)
_PG_SAVE_SQL = (
    "INSERT INTO app_state.documents (namespace, doc_id, payload, version, updated_at) "
    "VALUES (:ns, :doc, CAST(:payload AS jsonb), 1, now()) "
    "ON CONFLICT (namespace, doc_id) DO UPDATE SET "
    "payload=excluded.payload, version=app_state.documents.version + 1, updated_at=now()"
)
# 合并写路径：事务内先锁行取最新文档，再按实体三向合并后带版本号递增写回
_PG_SELECT_FOR_UPDATE_SQL = (
    "SELECT payload FROM app_state.documents WHERE namespace=:ns AND doc_id=:doc FOR UPDATE"
)
_PG_INSERT_IF_ABSENT_SQL = (
    "INSERT INTO app_state.documents (namespace, doc_id, payload, version, updated_at) "
    "VALUES (:ns, :doc, CAST(:payload AS jsonb), 1, now()) "
    "ON CONFLICT (namespace, doc_id) DO NOTHING"
)
_PG_UPDATE_VERSIONED_SQL = (
    "UPDATE app_state.documents SET payload=CAST(:payload AS jsonb), "
    "version=app_state.documents.version + 1, updated_at=now() "
    "WHERE namespace=:ns AND doc_id=:doc"
)

_MERGE_MAX_ATTEMPTS = 3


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


# ---------------------------------------------------------------------------
# 三向实体合并（纯函数，可单测）
# ---------------------------------------------------------------------------

def _snapshot(items: list) -> list:
    """JSON 规范化深拷贝（基点快照；与 jsonb 读回形状一致）。"""
    return json.loads(json.dumps(list(items), ensure_ascii=False, default=str))


def _canon(item) -> str:
    return json.dumps(item, ensure_ascii=False, sort_keys=True, default=str)


def _same(a, b) -> bool:
    return _canon(a) == _canon(b)


def _index(items: list, key_field: Optional[str]) -> Optional[dict]:
    """按实体键建索引；缺键字段 / 重复键 / 非 list-of-dict → ``None``（调用方退回整文档替换）。"""
    if not key_field or not isinstance(items, list):
        return None
    idx: dict = {}
    for item in items:
        if not isinstance(item, dict) or key_field not in item:
            return None
        k = str(item[key_field])
        if k in idx:
            return None
        idx[k] = item
    return idx


def merge_documents(base: list, local: list, stored: list, key_field: Optional[str]) -> list:
    """三向实体合并：``base``=本实例上次看到/写出的快照，``local``=本地待写列表，``stored``=库内当前列表。

    语义（实体粒度 last-writer-wins，写入方=本地）：
    - 本地新增（local 有、base 无）→ 写入，库内同键（远端新增）被本地覆盖；
    - 本地修改（base 与 local 内容不同）→ 写入本地版本；
    - 本地删除（base 有、local 无）→ 从结果移除（本地删除胜出，即使远端改过该实体）；
    - 本地未触碰的实体 → 以 ``stored`` 为准：远端新增保留、远端更新保留、远端删除生效（不复活）。
    无法按实体键索引时保守退回整文档替换（返回 ``local`` 副本）。
    """
    local_list = list(local)
    base_map = _index(base if isinstance(base, list) else [], key_field)
    local_map = _index(local_list, key_field)
    stored_map = _index(stored if isinstance(stored, list) else [], key_field)
    if base_map is None or local_map is None or stored_map is None:
        return local_list

    result_map = dict(stored_map)
    order = list(stored_map.keys())
    # 本地删除：base 有而 local 缺失
    for k in base_map:
        if k not in local_map and k in result_map:
            del result_map[k]
            order.remove(k)
    # 本地新增 / 修改：写入本地版本（新增按 local 顺序追加）
    for k, item in local_map.items():
        changed = (k not in base_map) or (not _same(base_map[k], item))
        if changed:
            if k not in result_map:
                order.append(k)
            result_map[k] = item
    return [result_map[k] for k in order]


class PgDocumentStore:
    """PostgreSQL ``app_state.documents`` 文档存储（原子 UPSERT + 跨实例三向实体合并）。"""

    def __init__(self, namespace: str, doc_id: str, settings: Optional[DBSettings] = None, *,
                 engine=None, key_field: Optional[str] = None):
        st = settings or DBSettings.from_env()
        if engine is None and not st.pg_dsn:
            raise PermanentDBError("PgDocumentStore 需要 QI_PG_DSN（或显式注入 engine）；拒绝退回本地 JSON")
        self.settings = replace(st, backend=BACKEND_POSTGRES)
        self.namespace = namespace
        self.doc_id = doc_id
        self._engine = engine
        self.key_field = key_field if key_field is not None else _DEFAULT_KEY_FIELDS.get((namespace, doc_id))
        self._base: Optional[list] = None   # load() 后记录基点；None = 未 load，save 走整文档替换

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
            data = []
        else:
            data = row[0]
            if isinstance(data, str):
                data = json.loads(data)
            if not isinstance(data, list):
                data = []
        self._base = _snapshot(data)
        return data

    def save(self, items: list) -> None:
        from sqlalchemy import text

        local = list(items)
        eng = self._sa_engine(read_only=False)
        if self._base is None:
            # 未 load 直接 save：保持旧语义（单语句整文档 UPSERT；version 首写 1，重写 +1）
            payload = json.dumps(local, ensure_ascii=False, default=str)
            with eng.begin() as conn:
                conn.execute(text(_PG_SAVE_SQL),
                             {"ns": self.namespace, "doc": self.doc_id, "payload": payload})
            return
        merged = self._merge_save(eng, local)
        self._base = _snapshot(merged)

    def _merge_save(self, eng, local: list) -> list:
        """事务内 ``SELECT … FOR UPDATE`` 取库内最新 → 三向实体合并 → 版本递增写回。"""
        from sqlalchemy import text

        for _ in range(_MERGE_MAX_ATTEMPTS):
            with eng.begin() as conn:
                row = conn.execute(text(_PG_SELECT_FOR_UPDATE_SQL),
                                   {"ns": self.namespace, "doc": self.doc_id}).first()
                payload = json.dumps(local, ensure_ascii=False, default=str)
                if row is None:
                    res = conn.execute(text(_PG_INSERT_IF_ABSENT_SQL),
                                       {"ns": self.namespace, "doc": self.doc_id, "payload": payload})
                    if getattr(res, "rowcount", 1):
                        return local
                    continue            # 并发首写：对方已插入，重试读取后合并
                stored = row[0]
                if isinstance(stored, str):
                    stored = json.loads(stored)
                if not isinstance(stored, list):
                    stored = []
                merged = merge_documents(self._base or [], local, stored, self.key_field)
                conn.execute(text(_PG_UPDATE_VERSIONED_SQL), {
                    "ns": self.namespace, "doc": self.doc_id,
                    "payload": json.dumps(merged, ensure_ascii=False, default=str),
                })
                return merged
        raise PermanentDBError("app_state.documents 并发写入重试耗尽（跨实例合并失败）")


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
           "runtime_state_backend", "build_document_store", "merge_documents"]
