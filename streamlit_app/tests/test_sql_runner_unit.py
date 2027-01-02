# -*- coding: utf-8 -*-
"""QI-DL-036 DataAgent 只读 SQL 四层护栏单测（不连 PG、不联网）。

覆盖：
  层 1 sqlglot 解析白名单：允许的 SELECT / 拒绝的 DML·DDL·多语句·越权 schema·表函数·危险函数·锁子句·INTO·占位符
  层 2 只读角色：PG 缺 QI_PG_RO_DSN 直接拒绝（绝不回落到 QI_PG_DSN）
  层 3 行数上限：LIMIT 201 + fetchmany(201) → 截断 200 行并 truncated=True
  层 4 审计 fail-closed：attempt 先写后执行；attempt 写失败 → SQL 不执行；结果写失败 → 拒绝返回数据
"""
from __future__ import annotations

import sqlite3

import pytest

from data_agent import sql_runner as R
from db.config import BACKEND_POSTGRES, BACKEND_SQLITE, DBSettings
from db.engine import Engine
from db.errors import ConstraintRejected, TransientDBError


# ---------------------------------------------------------------- 夹具 / 替身
class RecordingSink:
    """记录事件顺序的审计 sink；``fail_on`` 指定在哪个 outcome 上抛错。"""

    def __init__(self, fail_on: str | None = None, exc: BaseException | None = None):
        self.events = []
        self.fail_on = fail_on
        self.exc = exc or TransientDBError("sink down")

    def emit(self, ev, *, budget_ms=None):
        if self.fail_on is not None and ev.outcome == self.fail_on:
            raise self.exc
        self.events.append(ev)
        return True

    @property
    def outcomes(self):
        return [e.outcome for e in self.events]


@pytest.fixture
def sqlite_db(tmp_path):
    """临时 SQLite 库：stock_history(code, date, close) 3 行。"""
    path = tmp_path / "qi_small.db"
    con = sqlite3.connect(path)
    con.execute("CREATE TABLE stock_history (code TEXT, date TEXT, close REAL)")
    con.executemany("INSERT INTO stock_history VALUES (?,?,?)",
                    [("600519", "2026-11-07", 10.5), ("600519", "2026-11-09", 10.75),
                     ("000001", "2026-11-09", 9.25)])
    con.commit()
    con.close()
    return path


def _engine(path) -> Engine:
    return Engine(settings=DBSettings(backend=BACKEND_SQLITE, sqlite_path=path))


# ---------------------------------------------------------------- 层 1：解析白名单
@pytest.mark.parametrize("sql", [
    "SELECT code, date, close FROM stock_history WHERE code='600519' ORDER BY date DESC LIMIT 5",
    "select count(*), avg(close), round(avg(close), 2), max(close) from stock_history",
    "WITH x AS (SELECT code FROM stock_history) SELECT COUNT(*) FROM x",
    "SELECT code FROM stock_history UNION SELECT code FROM financials ORDER BY 1 LIMIT 3",
    "SELECT h.code, f.value FROM stock_history h JOIN financials f ON f.code = h.code "
    "WHERE h.date BETWEEN '2026-11-01' AND '2026-11-09' AND h.code LIKE '60%'",
    "SELECT code, ROW_NUMBER() OVER (PARTITION BY code ORDER BY date DESC) AS rn FROM stock_history",
    "SELECT COALESCE(NULLIF(code, ''), 'x'), CAST(close AS INTEGER), SUBSTR(code, 1, 2) FROM stock_history",
    "SELECT CASE WHEN close > 1 THEN 'a' ELSE 'b' END, IIF(close > 1, 1, 0) FROM stock_history",
    "SELECT COUNT(*) FROM stock_history WHERE EXISTS (SELECT 1 FROM financials f WHERE f.code = stock_history.code)",
    "SELECT strftime('%Y-%m', date) AS m, COUNT(*) FROM stock_history GROUP BY 1 ORDER BY 1 DESC",
    "SELECT code FROM stock_history -- 行尾注释",
    "SELECT code FROM stock_history;",  # 单条 + 尾分号
])
def test_validate_allows_safe_selects(sql):
    ok, reason = R.validate_sql(sql)
    assert ok is True, reason


@pytest.mark.parametrize("sql,needle", [
    ("", "空查询"),
    ("   ", "空查询"),
    (None, "空查询"),
    ("DELETE FROM stock_history", "只允许 SELECT"),
    ("UPDATE stock_history SET close = 0", "只允许 SELECT"),
    ("INSERT INTO stock_history VALUES ('600519','2026-11-10',1)", "只允许 SELECT"),
    ("DROP TABLE stock_history", "只允许 SELECT"),
    ("CREATE TABLE t2 AS SELECT * FROM stock_history", "只允许 SELECT"),
    ("ALTER TABLE stock_history ADD COLUMN x INT", "只允许 SELECT"),
    ("PRAGMA table_info(stock_history)", "只允许 SELECT"),
    ("ATTACH DATABASE 'x.db' AS y", "只允许 SELECT"),
    ("EXPLAIN SELECT 1", "只允许 SELECT"),
    ("SELECT 1; DELETE FROM stock_history", "单条"),
    ("SELECT 1; SELECT 2", "单条"),
    ("SELECT 1;;", "单条"),
    ("WITH x AS (SELECT 1) DELETE FROM stock_history", "只允许 SELECT"),
    ("SELECT * FROM auth.users", "schema"),
    ("SELECT * FROM audit.audit_log", "schema"),
    ("SELECT * FROM pg_catalog.pg_tables", "schema"),
    ("SELECT * FROM sqlite_master", "白名单"),
    ("SELECT * FROM users", "白名单"),
    ("SELECT * FROM stock_history FOR UPDATE", "Lock"),
    ("SELECT * INTO t2 FROM stock_history", "Into"),
    ("SELECT * FROM stock_history WHERE code = ?", "Placeholder"),
    ("SELECT * FROM stock_history WHERE code = :c", "Placeholder"),
    ("SELECT pg_sleep(10)", "函数不在白名单"),
    ("SELECT pg_read_file('/etc/passwd')", "函数不在白名单"),
    ("SELECT load_extension('x')", "函数不在白名单"),
    ("SELECT * FROM read_csv_auto('x.csv')", "表函数"),
    ("SELECT * FROM generate_series(1, 10)", "表函数"),
    ("SELECT " + "1+" * 3000 + "1", "SQL 过长"),
])
def test_validate_rejects_unsafe_sql(sql, needle):
    ok, reason = R.validate_sql(sql)
    assert ok is False
    assert needle in reason


def test_validate_pg_schema_rules_differ_by_backend():
    # SQLite 没有 qi_data schema：限定 schema 即拒绝；PG 允许 qi_data、拒绝 auth
    ok, reason = R.validate_sql("SELECT * FROM qi_data.stock_history", backend=BACKEND_SQLITE)
    assert ok is False and "schema" in reason
    ok, _ = R.validate_sql("SELECT * FROM qi_data.stock_history", backend=BACKEND_POSTGRES)
    assert ok is True
    ok, reason = R.validate_sql("SELECT * FROM auth.users", backend=BACKEND_POSTGRES)
    assert ok is False and "schema" in reason


# ---------------------------------------------------------------- 正常执行 + 审计顺序
def test_execute_returns_rows_and_audits_attempt_then_success(sqlite_db):
    sink = RecordingSink()
    res = R.execute_readonly_sql("SELECT code, close FROM stock_history ORDER BY code, date",
                                 engine=_engine(sqlite_db), sink=sink, actor="alice")
    assert res.backend == BACKEND_SQLITE
    assert res.columns == ("code", "close")
    assert res.row_count == 3 and res.truncated is False
    assert res.rows[0] == ("000001", 9.25)
    assert res.tables == ("stock_history",)
    assert sink.outcomes == ["attempt", "success"]  # 先 attempt 后执行、再 success
    att, ok_ev = sink.events
    assert att.actor == "alice" and att.resource == R.AUDIT_RESOURCE_SQLITE
    assert att.action == R.AUDIT_ACTION_SQL
    assert '"stock_history"' in att.detail_json and '"max_rows": 200' in att.detail_json
    assert '"row_count": 3' in ok_ev.detail_json and '"truncated": false' in ok_ev.detail_json
    assert res.audit_event_id == ok_ev.event_id
    assert att.ts <= ok_ev.ts


def test_execution_error_is_audited_and_raised(sqlite_db):
    sink = RecordingSink()
    with pytest.raises(R.SqlExecutionError) as ei:
        R.execute_readonly_sql("SELECT no_such_col FROM stock_history",
                               engine=_engine(sqlite_db), sink=sink)
    assert ei.value.timeout is False
    assert sink.outcomes == ["attempt", "error"]
    assert "no_such_col" in sink.events[-1].detail_json


def test_sqlite_timeout_interrupts_and_is_audited(sqlite_db):
    sink = RecordingSink()
    slow = ("WITH RECURSIVE cnt(x) AS (SELECT 1 UNION ALL SELECT x + 1 FROM cnt WHERE x < 100000000) "
            "SELECT COUNT(*) FROM cnt")
    with pytest.raises(R.SqlExecutionError) as ei:
        R.execute_readonly_sql(slow, engine=_engine(sqlite_db), sink=sink, timeout_ms=30)
    assert ei.value.timeout is True
    assert sink.outcomes == ["attempt", "error"]


# ---------------------------------------------------------------- 层 3：行数上限
def test_row_limit_truncates_at_200_and_flags(tmp_path):
    path = tmp_path / "qi_many.db"
    con = sqlite3.connect(path)
    con.execute("CREATE TABLE stock_history (code TEXT, date TEXT, close REAL)")
    con.executemany("INSERT INTO stock_history VALUES (?,?,?)",
                    [(f"{i:06d}", "2026-11-09", float(i)) for i in range(205)])
    con.commit()
    con.close()

    sink = RecordingSink()
    res = R.execute_readonly_sql("SELECT code FROM stock_history ORDER BY code",
                                 engine=_engine(path), sink=sink)
    assert res.row_count == R.MAX_ROWS == 200 and res.truncated is True
    assert res.rows[0] == ("000000",) and res.rows[-1] == ("000199",)  # 第 201 行只用于判定截断
    assert '"truncated": true' in sink.events[-1].detail_json and '"row_count": 200' in sink.events[-1].detail_json

    # 上限可收紧；精确等于上限时不算截断
    res3 = R.execute_readonly_sql("SELECT code FROM stock_history ORDER BY code",
                                  engine=_engine(path), sink=RecordingSink(), max_rows=3)
    assert res3.row_count == 3 and res3.truncated is True
    res_exact = R.execute_readonly_sql("SELECT code FROM stock_history ORDER BY code LIMIT 3",
                                       engine=_engine(path), sink=RecordingSink(), max_rows=3)
    assert res_exact.row_count == 3 and res_exact.truncated is False
    # 上限只能 ≤200：传 500 按 200 处理
    assert R.execute_readonly_sql("SELECT code FROM stock_history", engine=_engine(path),
                                  sink=RecordingSink(), max_rows=500).row_count == 200


# ---------------------------------------------------------------- 层 4：审计 fail-closed
def test_denied_sql_is_audited_and_never_executed(tmp_path):
    # 库路径不存在：若被拒绝的 SQL 真的执行了会得到 SqlExecutionError，而不是 SqlRejected
    eng = _engine(tmp_path / "no_such.db")
    sink = RecordingSink()
    with pytest.raises(R.SqlRejected) as ei:
        R.execute_readonly_sql("DELETE FROM stock_history", engine=eng, sink=sink)
    assert ei.value.layer == "parse" and "只允许 SELECT" in ei.value.reason
    assert sink.outcomes == ["deny"]
    assert "只允许 SELECT" in sink.events[0].detail_json


def test_deny_audit_failure_raises_audit_unavailable(tmp_path):
    sink = RecordingSink(fail_on="deny")
    with pytest.raises(R.AuditUnavailable):
        R.execute_readonly_sql("DROP TABLE stock_history", engine=_engine(tmp_path / "no_such.db"), sink=sink)


def test_attempt_audit_failure_blocks_execution(tmp_path):
    """先写 attempt 再执行：attempt 写失败 → AuditUnavailable，且 SQL 根本没有执行。"""
    sink = RecordingSink(fail_on="attempt", exc=TransientDBError("disk full"))
    with pytest.raises(R.AuditUnavailable):
        R.execute_readonly_sql("SELECT code FROM stock_history",
                               engine=_engine(tmp_path / "no_such.db"), sink=sink)
    assert sink.events == []


def test_result_audit_failure_refuses_to_return_data(sqlite_db):
    sink = RecordingSink(fail_on="success", exc=ConstraintRejected("audit table broken"))
    with pytest.raises(R.AuditUnavailable):
        R.execute_readonly_sql("SELECT code FROM stock_history ORDER BY code",
                               engine=_engine(sqlite_db), sink=sink)
    assert sink.outcomes == ["attempt"]  # 已执行但结果事件写失败 → 不返回数据


def test_unknown_sink_error_is_also_fail_closed(sqlite_db):
    sink = RecordingSink(fail_on="attempt", exc=RuntimeError("unexpected"))
    with pytest.raises(R.AuditUnavailable):
        R.execute_readonly_sql("SELECT code FROM stock_history", engine=_engine(sqlite_db), sink=sink)


# ---------------------------------------------------------------- 层 2：PG 只读角色强制
class _NoTouchPGEngine:
    """backend=postgres 但未配置 QI_PG_RO_DSN：若真去建连接会立刻 AssertionError。"""

    backend = BACKEND_POSTGRES
    settings = DBSettings(backend=BACKEND_POSTGRES, pg_dsn="postgresql://qi_app:pw@127.0.0.1:5432/qi")

    def sa(self, **kwargs):  # pragma: no cover - 不应被调用
        raise AssertionError("PG 缺 QI_PG_RO_DSN 时不得触碰引擎")


def test_pg_requires_ro_role_dsn_and_never_falls_back_to_rw():
    sink = RecordingSink()
    with pytest.raises(R.GuardConfigError) as ei:
        R.execute_readonly_sql("SELECT code FROM stock_history", engine=_NoTouchPGEngine(), sink=sink)
    assert "QI_PG_RO_DSN" in str(ei.value) and "qi_dataagent_ro" in str(ei.value)
    assert sink.outcomes == ["deny"] and '"layer": "role"' in sink.events[0].detail_json


def test_public_constants_match_spec():
    assert R.MAX_ROWS == 200 and R.FETCH_ROWS == 201
    assert R.STATEMENT_TIMEOUT_MS == 5000
    assert len(R.ALLOWED_TABLES) == 15
    assert {"stock_history", "financials", "predictions_log"} <= R.ALLOWED_TABLES
    assert "pg_sleep" not in R.ALLOWED_FUNCTIONS and "pg_read_file" not in R.ALLOWED_FUNCTIONS
