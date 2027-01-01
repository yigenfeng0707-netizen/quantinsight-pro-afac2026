# -*- coding: utf-8 -*-
"""QI-DL-037：真实 PostgreSQL 17 上 PgAuditSink 与 audit.event_log append-only / 权限集成测试。

由 db-gates.yml 注入：
- QI_TEST_PG_DSN：qi_app 角色 DSN（经 qi_audit_writer 成员资格写审计）
- QI_TEST_PG_ADMIN_DSN：postgres 管理 DSN（只读核对正文与触发器属主视角测试）
未设置 QI_TEST_PG_DSN 时整模块 skip。
"""
from __future__ import annotations

import os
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
