# -*- coding: utf-8 -*-
"""QI-DL-036：真实 PostgreSQL 17 上 DataAgent 只读 SQL 四层护栏集成测试。

由 db-gates.yml 注入（与其它 PG 集成测试同一 service container，01→05 已跑完）：
- QI_TEST_PG_DSN：qi_app DSN（PgAuditSink 经 qi_audit_writer 写 audit.event_log）
- QI_TEST_PG_ADMIN_DSN：postgres 管理 DSN（只读核对审计行）
- QI_RO_PW + QI_PG_PORT（或直接 QI_TEST_PG_RO_DSN）：qi_dataagent_ro 角色 DSN
未设置时整模块 skip。
"""
from __future__ import annotations

import json
import os
import uuid

import psycopg
import pytest

PG_DSN = os.environ.get("QI_TEST_PG_DSN", "").strip()
ADMIN_DSN = os.environ.get("QI_TEST_PG_ADMIN_DSN", "").strip()
RO_PW = os.environ.get("QI_RO_PW", "").strip()
PG_PORT = os.environ.get("QI_PG_PORT", "5432").strip()
RO_DSN = os.environ.get("QI_TEST_PG_RO_DSN", "").strip() or (
    f"postgresql://qi_dataagent_ro:{RO_PW}@127.0.0.1:{PG_PORT}/qi" if RO_PW else "")

pytestmark = [pytest.mark.skipif(not (PG_DSN and ADMIN_DSN and RO_DSN),
                                 reason="QI_TEST_PG_DSN / QI_TEST_PG_ADMIN_DSN / QI_RO_PW 未设置（需 PG service container）")]

from data_agent import sql_runner as R  # noqa: E402
from db.audit import PgAuditSink  # noqa: E402
from db.config import BACKEND_POSTGRES, DBSettings  # noqa: E402
from db.engine import Engine  # noqa: E402


def _engine(*, with_ro: bool = True) -> Engine:
    settings = DBSettings(backend=BACKEND_POSTGRES, pg_dsn=PG_DSN, pg_ro_dsn=RO_DSN if with_ro else None)
    return Engine(settings=settings)


def _sink() -> PgAuditSink:
    return PgAuditSink(settings=DBSettings(backend=BACKEND_POSTGRES, pg_dsn=PG_DSN))


def _audit_rows(actor: str):
    with psycopg.connect(ADMIN_DSN, autocommit=True) as conn:
        rows = conn.execute(
            "SELECT event_id, actor, action, resource, outcome, detail_json "
            "FROM audit.event_log WHERE actor = %s ORDER BY ts, event_id", (actor,)).fetchall()
    return [(r[0], r[1], r[2], r[3], r[4], json.loads(r[5] or "{}")) for r in rows]


def _actor(tag: str) -> str:
    return f"dl036_{tag}_{uuid.uuid4().hex[:8]}"


def test_runner_reads_via_ro_role_and_audits_attempt_then_success():
    actor = _actor("read")
    eng = _engine()
    res = R.execute_readonly_sql(
        "SELECT code, date, close FROM stock_history WHERE code = '600519' ORDER BY date DESC LIMIT 3",
        engine=eng, sink=_sink(), actor=actor)
    eng.dispose()
    assert res.backend == BACKEND_POSTGRES and res.columns == ("code", "date", "close")
    assert res.row_count == 3 and res.truncated is False and res.tables == ("stock_history",)
    assert str(res.rows[0][0]) == "600519" and res.rows[0][2] is not None

    rows = _audit_rows(actor)
    assert [r[4] for r in rows] == ["attempt", "success"]  # 先 attempt 后执行，再 success
    att, ok = rows
    assert att[2] == R.AUDIT_ACTION_SQL and att[3] == R.AUDIT_RESOURCE_PG
    assert att[5]["tables"] == ["stock_history"] and att[5]["backend"] == "postgres"
    assert ok[5]["row_count"] == 3 and ok[5]["truncated"] is False
    assert ok[5]["attempt_event_id"] == att[0]
    assert res.audit_event_id == ok[0]


def test_runner_truncates_at_200_on_real_pg():
    actor = _actor("trunc")
    eng = _engine()
    res = R.execute_readonly_sql("SELECT code, date, close FROM stock_history ORDER BY code, date",
                                 engine=eng, sink=_sink(), actor=actor)
    eng.dispose()
    assert res.row_count == R.MAX_ROWS == 200 and res.truncated is True
    rows = _audit_rows(actor)
    assert [r[4] for r in rows] == ["attempt", "success"]
    assert rows[1][5]["row_count"] == 200 and rows[1][5]["truncated"] is True


def test_runner_enforces_statement_timeout_on_real_pg():
    actor = _actor("timeout")
    eng = _engine()
    slow = ("WITH RECURSIVE cnt(x) AS (SELECT 1 UNION ALL SELECT x + 1 FROM cnt WHERE x < 50000000) "
            "SELECT COUNT(*) FROM cnt")
    with pytest.raises(R.SqlExecutionError) as ei:
        R.execute_readonly_sql(slow, engine=eng, sink=_sink(), actor=actor, timeout_ms=150)
    eng.dispose()
    assert ei.value.timeout is True and "超时" in ei.value.reason
    rows = _audit_rows(actor)
    assert [r[4] for r in rows] == ["attempt", "error"]
    assert rows[1][5]["timeout"] is True


def test_runner_denies_forbidden_sql_and_audits_deny_on_pg():
    actor = _actor("deny")
    eng = _engine()
    for bad in ("SELECT * FROM auth.users", "DELETE FROM qi_data.stock_history"):
        with pytest.raises(R.SqlRejected):
            R.execute_readonly_sql(bad, engine=eng, sink=_sink(), actor=actor)
    eng.dispose()
    rows = _audit_rows(actor)
    assert [r[4] for r in rows] == ["deny", "deny"]  # 被拒绝的 SQL 不产生 attempt / 不执行
    assert all(r[3] == R.AUDIT_RESOURCE_PG for r in rows)


def test_runner_requires_ro_role_dsn_on_pg_and_denies_audited():
    actor = _actor("noro")
    eng = _engine(with_ro=False)
    with pytest.raises(R.GuardConfigError):
        R.execute_readonly_sql("SELECT code FROM stock_history", engine=eng, sink=_sink(), actor=actor)
    eng.dispose()
    rows = _audit_rows(actor)
    assert [r[4] for r in rows] == ["deny"]
    assert rows[0][5]["layer"] == "role"


def test_ro_role_is_read_only_at_database_level():
    """层 2 的底座：即便绕过 SQL 护栏，qi_dataagent_ro 在库级也写不进去（只读事务 / 权限拒绝）。"""
    with psycopg.connect(RO_DSN, connect_timeout=10) as conn:
        with pytest.raises(psycopg.Error) as ei:
            conn.execute("INSERT INTO qi_data.stock_spot (code) VALUES ('600519')")
        assert ei.value.sqlstate in ("25006", "42501"), ei.value.sqlstate
        conn.rollback()
