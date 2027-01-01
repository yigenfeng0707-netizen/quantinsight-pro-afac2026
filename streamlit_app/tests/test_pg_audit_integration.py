# -*- coding: utf-8 -*-
"""QI-DL-037：真实 PostgreSQL 17 上 PgAuditSink 与 audit.event_log append-only / 权限集成测试。

由 db-gates.yml 注入：
- QI_TEST_PG_DSN：qi_app 角色 DSN（经 qi_audit_writer 成员资格写审计）
- QI_TEST_PG_ADMIN_DSN：postgres 管理 DSN（只读核对正文与触发器属主视角测试）
未设置 QI_TEST_PG_DSN 时整模块 skip。
"""
from __future__ import annotations

import os
import threading
import uuid
from datetime import datetime

import psycopg
import pytest

PG_DSN = os.environ.get("QI_TEST_PG_DSN", "").strip()
ADMIN_DSN = os.environ.get("QI_TEST_PG_ADMIN_DSN", "").strip()
pytestmark = [pytest.mark.skipif(not PG_DSN or not ADMIN_DSN,
                                 reason="QI_TEST_PG_DSN / QI_TEST_PG_ADMIN_DSN 未设置（需 PG service container）")]

from db.config import BACKEND_POSTGRES, DBSettings  # noqa: E402
from db.audit import AuditEvent, PgAuditSink  # noqa: E402
from db.errors import ConstraintRejected, PermanentDBError  # noqa: E402


def _admin_conn():
    return psycopg.connect(ADMIN_DSN, autocommit=True)


def _app_conn():
    return psycopg.connect(PG_DSN, autocommit=True)


def _expect_pg_deny(fn, expected_sqlstate: str = "42501", msg_part: str = ""):
    with pytest.raises(psycopg.Error) as ei:
        fn()
    assert ei.value.sqlstate == expected_sqlstate, f"sqlstate={ei.value.sqlstate}, err={ei.value}"
    if msg_part:
        assert msg_part in str(ei.value)


def test_emit_and_duplicate_event_id_are_idempotent_on_real_pg():
    sink = PgAuditSink(settings=DBSettings(backend=BACKEND_POSTGRES, pg_dsn=PG_DSN))
    ev = AuditEvent.create("dataagent.sql", actor="audit_it_user", resource="qi_data.stock_history",
                           outcome="allow", detail={"reason": "unit_it", "n": 1})
    before_attempts = sink.attempts
    assert sink.emit(ev, budget_ms=5000) is True
    assert sink.emit(ev, budget_ms=5000) is True  # 同 event_id 重发幂等
    assert sink.attempts - before_attempts == 2

    with _admin_conn() as conn:
        rows = conn.execute(
            "SELECT event_id, ts, actor, action, resource, outcome, detail_json, schema_v "
            "FROM audit.event_log WHERE event_id = %s", (ev.event_id,)).fetchall()
    assert len(rows) == 1  # 幂等只落 1 行
    r = rows[0]
    assert r[0] == ev.event_id and r[2] == ev.actor and r[3] == ev.action and r[4] == ev.resource
    assert r[5] == ev.outcome and r[6] == ev.detail_json and r[7] == ev.schema_v
    assert abs(r[1].timestamp() - datetime.fromisoformat(ev.ts).timestamp()) < 1e-3


def test_append_only_trigger_blocks_owner_and_app_mutations():
    sink = PgAuditSink(settings=DBSettings(backend=BACKEND_POSTGRES, pg_dsn=PG_DSN))
    ev = AuditEvent.create("audit.append_only_probe", actor="probe")
    assert sink.emit(ev) is True

    with _app_conn() as app:
        # qi_app 只有列级 INSERT（+ event_id 列 SELECT），不能 SELECT 正文列
        _expect_pg_deny(lambda: app.execute("SELECT actor FROM audit.event_log LIMIT 1").fetchall())
        _expect_pg_deny(lambda: app.execute("SELECT detail_json FROM audit.event_log LIMIT 1").fetchall())
        _expect_pg_deny(lambda: app.execute("UPDATE audit.event_log SET outcome='x'"))
        _expect_pg_deny(lambda: app.execute("DELETE FROM audit.event_log"))

    with _admin_conn() as admin:
        # 连对象属主 / 超级用户也被触发器拦下（UPDATE/DELETE/TRUNCATE）
        admin.execute("SET ROLE qi_owner")
        try:
            _expect_pg_deny(lambda: admin.execute("UPDATE audit.event_log SET outcome='x' WHERE event_id=%s", (ev.event_id,)),
                            msg_part="append-only")
            _expect_pg_deny(lambda: admin.execute("DELETE FROM audit.event_log WHERE event_id=%s", (ev.event_id,)),
                            msg_part="append-only")
            _expect_pg_deny(lambda: admin.execute("TRUNCATE audit.event_log"),
                            msg_part="append-only")
        finally:
            admin.execute("RESET ROLE")
        assert admin.execute("SELECT count(*) FROM audit.event_log WHERE event_id=%s", (ev.event_id,)).fetchone()[0] == 1


def test_not_null_constraint_maps_to_constraint_rejected_without_retry():
    sink = PgAuditSink(settings=DBSettings(backend=BACKEND_POSTGRES, pg_dsn=PG_DSN))
    bad = AuditEvent(event_id=uuid.uuid4().hex, action=None)  # type: ignore[arg-type]
    with pytest.raises(ConstraintRejected) as ei:
        sink.emit(bad)
    assert ei.value.sqlstate == "23502"
    assert sink.attempts == 1


def test_runtime_document_store_pg_upsert_version_and_feature_roundtrip(monkeypatch):
    """QI-DL-035 运行期 JSON 入 PG：app_state.documents 原子 UPSERT / version 递增 / 预警类端到端读写 PG。"""
    from db.runtime_state import PgDocumentStore
    from features import alert_system as AS

    st = DBSettings(backend=BACKEND_POSTGRES, pg_dsn=PG_DSN)
    ns = "it_runtime_" + uuid.uuid4().hex[:8]
    s1 = PgDocumentStore(ns, "alerts", settings=st)
    assert s1.load() == []
    s1.save([{"alert_id": "a1", "threshold": 10.0}])
    s2 = PgDocumentStore(ns, "alerts", settings=st)
    assert s2.load() == [{"alert_id": "a1", "threshold": 10.0}]
    s2.save([{"alert_id": "a1", "threshold": 20.0}, {"alert_id": "a2", "threshold": 5.0}])

    with _admin_conn() as conn:
        rows = conn.execute("SELECT version, payload FROM app_state.documents WHERE namespace=%s AND doc_id='alerts'",
                            (ns,)).fetchall()
    assert len(rows) == 1 and int(rows[0][0]) == 2  # 单行原子替换，version 1 -> 2
    assert len(rows[0][1]) == 2 and rows[0][1][0]["threshold"] == 20.0

    # 特征类在 PG 存储下端到端读写 PG（patch 到消费模块绑定处，不依赖本地 alerts.json）
    ns_feat = "alert_it_" + uuid.uuid4().hex[:6]
    monkeypatch.setattr(AS, "build_document_store",
                        lambda _n, _d, _p: PgDocumentStore(ns_feat, "alerts", settings=st))
    try:
        eng = AS.SmartAlertEngine()
        a = eng.parse_nl_alert("贵州茅台涨到1800元提醒")
        eng.add_alert(a)
        eng2 = AS.SmartAlertEngine()
        assert len(eng2._alerts) == 1 and eng2._alerts[0] == eng._alerts[0]  # 完整往返一致（不耦合解析器分词细节）
        eng2.remove_alert(a.alert_id)
        assert AS.SmartAlertEngine()._alerts == []
    finally:
        with _admin_conn() as conn:
            conn.execute("DELETE FROM app_state.documents WHERE namespace IN (%s, %s)", (ns, ns_feat))


def test_runtime_document_store_cross_instance_concurrent_merge_on_real_pg():
    """QI-DL-035 尾项：两个独立 PgDocumentStore 实例（各自基点）先后/并发写同一文档 →
    FOR UPDATE 行锁串行化 + 三向实体合并，不出现「整文档后写覆盖前写」的跨实例丢更新。"""
    from db.runtime_state import PgDocumentStore

    st = DBSettings(backend=BACKEND_POSTGRES, pg_dsn=PG_DSN)
    base_ns = "it_merge_" + uuid.uuid4().hex[:8]
    ns_seq, ns_conc = base_ns, base_ns + "_c"
    try:
        # ---- 场景 1：两个实例都 load 到空基线后各自追加，后写者在最新库内版本上合并 ----
        # 测试用独立 namespace（不占用 alert_system/trade_simulator 等真实 ns），显式指定实体键
        s1 = PgDocumentStore(ns_seq, "orders", settings=st, key_field="order_id")
        s2 = PgDocumentStore(ns_seq, "orders", settings=st, key_field="order_id")
        assert s1.key_field == "order_id" and s2.key_field == "order_id"
        assert s1.load() == [] and s2.load() == []
        s1.save([{"order_id": "o1", "qty": 100}])
        s2.save([{"order_id": "o2", "qty": 200}])          # 基线为空但库内已有 o1 → 合并且保留
        merged = PgDocumentStore(ns_seq, "orders", settings=st, key_field="order_id").load()
        assert {o["order_id"] for o in merged} == {"o1", "o2"}
        with _admin_conn() as conn:
            ver = conn.execute("SELECT version FROM app_state.documents "
                               "WHERE namespace=%s AND doc_id='orders'", (ns_seq,)).fetchone()[0]
        assert int(ver) == 2

        # ---- 场景 2：两线程真并发（每次写前 load 最新基点再追加一条），全部 10 条实体都要在 ----
        barrier = threading.Barrier(2)
        errors = []

        def _worker(wid: int):
            try:
                store = PgDocumentStore(ns_conc, "orders", settings=st, key_field="order_id")
                store.load()
                barrier.wait(timeout=10)
                for i in range(5):
                    cur = store.load()
                    store.save(list(cur) + [{"order_id": f"w{wid}_{i}", "qty": i}])
            except Exception as exc:                      # pragma: no cover - 失败时汇总
                errors.append(exc)

        threads = [threading.Thread(target=_worker, args=(w,)) for w in (1, 2)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(30)
        assert not errors
        final = PgDocumentStore(ns_conc, "orders", settings=st, key_field="order_id").load()
        assert {o["order_id"] for o in final} == {f"w{w}_{i}" for w in (1, 2) for i in range(5)}
        with _admin_conn() as conn:
            ver2 = conn.execute("SELECT version FROM app_state.documents "
                                "WHERE namespace=%s AND doc_id='orders'", (ns_conc,)).fetchone()[0]
        assert int(ver2) == 10                            # 10 次合并写各自 +1，无覆盖丢失
    finally:
        with _admin_conn() as conn:
            conn.execute("DELETE FROM app_state.documents WHERE namespace IN (%s, %s)",
                         (ns_seq, ns_conc))


def test_runtime_documents_qi_app_crud_and_dataagent_no_access():
    """qi_app 对 app_state.documents 有 CRUD；qi_dataagent_ro 无 app_state USAGE（权限最小化）。"""
    with _app_conn() as app:
        app.execute("INSERT INTO app_state.documents (namespace, doc_id, payload) VALUES ('perm_it','d','[1]'::jsonb)")
        assert app.execute("SELECT payload FROM app_state.documents WHERE namespace='perm_it'").fetchone()[0] == [1]
        app.execute("UPDATE app_state.documents SET payload='[2]'::jsonb WHERE namespace='perm_it'")
        app.execute("DELETE FROM app_state.documents WHERE namespace='perm_it'")

    # qi_dataagent_ro 口令由 05_guard_selfcheck 环境变量提供（ci_run 写入 ADMIN_PW/DATAAGENT_RO_PW）
    import os
    ro_pw = os.environ.get("QI_DATAAGENT_RO_PW", "")
    if ro_pw:
        import psycopg
        host_dsn = ADMIN_DSN.split("://", 1)[1]
        ro_dsn = f"postgresql://qi_dataagent_ro:{ro_pw}@{host_dsn.split('@', 1)[1]}"
        with psycopg.connect(ro_dsn, autocommit=True) as ro:
            _expect_pg_deny(lambda: ro.execute("SELECT count(*) FROM app_state.documents").fetchall())
