# -*- coding: utf-8 -*-
"""QI-DL-035 运行期 JSON 存储后端单测（默认 JSON 原子写不变格式 / PG 后端选择 / SQL 与参数）"""
from __future__ import annotations

import json
from contextlib import contextmanager
from pathlib import Path

import pytest

from db.config import DBSettings
from db.errors import PermanentDBError
from db.runtime_state import JsonDocumentStore, PgDocumentStore, build_document_store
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
    assert store.load() == [{"k": 1}]
    store.save([{"k": 2}])
    sql, params = eng.conn.calls[-1]
    assert "ON CONFLICT (namespace, doc_id) DO UPDATE" in sql and "CAST(:payload AS jsonb)" in sql
    assert params == {"ns": "alert_system", "doc": "alerts", "payload": '[{"k": 2}]'}


def test_json_store_atomic_tmp_cleanup(tmp_path):
    p = tmp_path / "sub" / "items.json"
    s = JsonDocumentStore(lambda: p)
    s.save([{"a": 1}])
    s.save([{"a": 2}])
    assert s.load() == [{"a": 2}]
    assert list(p.parent.iterdir()) == [p]
