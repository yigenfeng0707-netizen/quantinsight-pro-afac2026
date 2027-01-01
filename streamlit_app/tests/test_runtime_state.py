# -*- coding: utf-8 -*-
"""QI-DL-035 运行期 JSON 存储后端单测（默认 JSON 原子写不变格式 / PG 后端选择 / SQL 与参数）"""
from __future__ import annotations

import json
from contextlib import contextmanager
from pathlib import Path

import pytest

from db.config import DBSettings
from db.errors import PermanentDBError
from db.runtime_state import (JsonDocumentStore, PgDocumentStore, build_document_store,
                              merge_documents)
from features import alert_system as AS
from features import task_scheduler as TS
from features import trade_simulator as TR


def test_default_is_atomic_json_and_respects_dir_monkeypatch(tmp_path, monkeypatch):
    monkeypatch.delenv("QI_RUNTIME_STATE_BACKEND", raising=False)
    trades_d, alerts_d, tasks_d = tmp_path / "t", tmp_path / "a", tmp_path / "k"
    monkeypatch.setattr(TR, "TRADES_DIR", trades_d)
    monkeypatch.setattr(AS, "ALERTS_DIR", alerts_d)
    monkeypatch.setattr(TS, "TASKS_DIR", tasks_d)

    # 先建实例后再 monkeypatch 路径也应动态生效（path_fn 动态求值）
    sim = TR.TradeSimulator()
    order = sim.place_order("600519", "贵州茅台", "buy", 100, price=1700.0)
    assert order.order_id and (trades_d / "orders.json").exists()
    assert not list(trades_d.glob("*.tmp"))  # 无残留临时文件
    raw = json.loads((trades_d / "orders.json").read_text(encoding="utf-8"))
    assert isinstance(raw, list) and raw[0]["stock_code"] == "600519"
    sim2 = TR.TradeSimulator()
    assert len(sim2._orders) == 1 and sim2._orders[0].stock_code == "600519"

    # 损坏 JSON 不崩，回退空列表（与原语义一致）
    (trades_d / "orders.json").write_text("{broken", encoding="utf-8")
    assert TR.TradeSimulator()._orders == []

    eng = AS.SmartAlertEngine()
    a = eng.parse_nl_alert("贵州茅台涨到1800元提醒")
    eng.add_alert(a)
    assert len(AS.SmartAlertEngine().get_active_alerts()) == 1
    eng.remove_alert(a.alert_id)
    assert len(AS.SmartAlertEngine()._alerts) == 0

    sched = TS.ResearchTaskScheduler()
    t = sched.create_task_from_template("morning_brief")
    assert len(TS.ResearchTaskScheduler()._tasks) == 1
    assert (tasks_d / "tasks.json").exists()


def test_backend_validation_fails_closed(monkeypatch, tmp_path):
    monkeypatch.setenv("QI_RUNTIME_STATE_BACKEND", "bogus")
    with pytest.raises(PermanentDBError):
        build_document_store("ns", "doc", lambda: tmp_path / "x.json")

    monkeypatch.setenv("QI_RUNTIME_STATE_BACKEND", "pg")
    monkeypatch.delenv("QI_PG_DSN", raising=False)
    with pytest.raises(PermanentDBError):
        build_document_store("ns", "doc", lambda: tmp_path / "x.json")
    assert not (tmp_path / "x.json").exists()  # 绝不静默退回本地文件


class _FakeSAConn:
    def __init__(self, row=None):
        self.row = row
        self.calls = []

    def execute(self, clause, params=None):
        self.calls.append((str(clause), params))
        return self

    def first(self):
        return self.row


class _FakeSAEngine:
    def __init__(self, row=None):
        self.conn = _FakeSAConn(row)

    @contextmanager
    def connect(self):
        yield self.conn

    @contextmanager
    def begin(self):
        yield self.conn


def test_pg_store_sql_and_roundtrip():
    dsn = "postgresql://qi_app:pw@127.0.0.1:5432/qi"
    eng = _FakeSAEngine(row=([{"k": 1}],))
    st = DBSettings(backend="sqlite", pg_dsn=dsn)
    store = PgDocumentStore("alert_system", "alerts", settings=st, engine=eng)
    assert store.settings.backend == "postgres"  # 强制走 PG 引擎（BACKEND_POSTGRES 常量值）
    assert store.key_field == "alert_id"         # 实体键按 namespace/doc 自动推导
    assert store.load() == [{"k": 1}]
    store.save([{"k": 2}])                       # load 过（基点存在）→ 三向合并路径
    sqls = [c[0] for c in eng.conn.calls]
    assert any("SELECT payload FROM app_state.documents" in s and "FOR UPDATE" in s for s in sqls)
    sql, params = eng.conn.calls[-1]
    assert "UPDATE app_state.documents" in sql and "version=app_state.documents.version + 1" in sql
    assert params == {"ns": "alert_system", "doc": "alerts", "payload": '[{"k": 2}]'}


def test_pg_store_direct_save_without_load_keeps_whole_doc_upsert():
    """未 load 直接 save（基点 None）→ 保持旧语义：单语句整文档原子 UPSERT。"""
    dsn = "postgresql://qi_app:pw@127.0.0.1:5432/qi"
    eng = _FakeSAEngine(row=None)
    store = PgDocumentStore("alert_system", "alerts",
                            settings=DBSettings(backend="sqlite", pg_dsn=dsn), engine=eng)
    store.save([{"alert_id": "a1", "threshold": 10.0}])
    assert len(eng.conn.calls) == 1
    sql, params = eng.conn.calls[0]
    assert "ON CONFLICT (namespace, doc_id) DO UPDATE" in sql and "CAST(:payload AS jsonb)" in sql
    assert params == {"ns": "alert_system", "doc": "alerts",
                      "payload": '[{"alert_id": "a1", "threshold": 10.0}]'}
    assert store._base is None                   # 不进入合并模式，后续仍为整文档替换语义


def test_pg_store_first_merge_save_inserts_when_document_absent():
    dsn = "postgresql://qi_app:pw@127.0.0.1:5432/qi"
    eng = _FakeSAEngine(row=None)                # 库内无该文档
    store = PgDocumentStore("task_scheduler", "tasks",
                            settings=DBSettings(backend="sqlite", pg_dsn=dsn), engine=eng)
    assert store.load() == [] and store._base == []
    store.save([{"task_id": "t1", "name": "早报"}])
    sql, params = eng.conn.calls[-1]
    assert "INSERT INTO app_state.documents" in sql and "ON CONFLICT (namespace, doc_id) DO NOTHING" in sql
    assert params == {"ns": "task_scheduler", "doc": "tasks",
                      "payload": '[{"task_id": "t1", "name": "早报"}]'}
    assert store._base == [{"task_id": "t1", "name": "早报"}]


# ------------------------------------------------------------------ 三向实体合并

def test_merge_documents_three_way_entity_semantics():
    base = [{"alert_id": "a1", "v": 1}, {"alert_id": "a2", "v": 1}, {"alert_id": "a3", "v": 1}]
    # 本地：改 a1、删 a2、加 a4；a3 未触碰
    local = [{"alert_id": "a1", "v": 2}, {"alert_id": "a3", "v": 1}, {"alert_id": "a4", "v": 1}]
    # 库内当前：远端改了 a2(v9)/a3(v7)、新增 a5；a1 未变
    stored = [{"alert_id": "a1", "v": 1}, {"alert_id": "a2", "v": 9},
              {"alert_id": "a3", "v": 7}, {"alert_id": "a5", "v": 1}]
    merged = merge_documents(base, local, stored, "alert_id")
    by = {x["alert_id"]: x for x in merged}
    assert by["a1"]["v"] == 2                    # 本地修改胜出
    assert "a2" not in by                        # 本地删除胜出（即使远端改过）
    assert by["a3"]["v"] == 7                    # 本地未触碰 → 保留远端更新
    assert by["a4"]["v"] == 1                    # 本地新增保留
    assert by["a5"]["v"] == 1                    # 远端新增保留（不丢更新）
    assert [x["alert_id"] for x in merged] == ["a1", "a3", "a5", "a4"]  # stored 顺序 + 本地新增追加


def test_merge_documents_remote_delete_respected_when_local_untouched():
    base = [{"task_id": "t1", "n": 1}, {"task_id": "t2", "n": 1}]
    local = [{"task_id": "t1", "n": 1}, {"task_id": "t2", "n": 2}]   # 本地只改 t2
    stored = [{"task_id": "t2", "n": 1}]                              # 远端删了 t1
    assert merge_documents(base, local, stored, "task_id") == [{"task_id": "t2", "n": 2}]


def test_merge_documents_local_add_overrides_concurrent_same_key():
    base = []
    local = [{"order_id": "o1", "qty": 100}]
    stored = [{"order_id": "o1", "qty": 1}]      # 远端并发写入同键
    assert merge_documents(base, local, stored, "order_id") == [{"order_id": "o1", "qty": 100}]


def test_merge_documents_falls_back_to_local_when_unkeyable():
    local = [{"x": 1}]
    assert merge_documents([], local, [{"y": 2}], "alert_id") == [{"x": 1}]        # 缺键字段
    dup = [{"id": 1}, {"id": 1}]
    assert merge_documents([], dup, [{"id": 2}], "id") == dup                       # 重复键
    assert merge_documents([], local, [{"y": 2}], None) == [{"x": 1}]               # 无键配置


def test_json_store_atomic_tmp_cleanup(tmp_path):
    p = tmp_path / "sub" / "items.json"
    s = JsonDocumentStore(lambda: p)
    s.save([{"a": 1}])
    s.save([{"a": 2}])
    assert s.load() == [{"a": 2}]
    assert list(p.parent.iterdir()) == [p]
