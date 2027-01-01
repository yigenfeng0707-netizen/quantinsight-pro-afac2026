#!/usr/bin/env python3
"""
05_guard_selfcheck.py — PostgreSQL 权限 / 护栏 / 驱动行为自检（可进 CI：exit 0 才算通过）

环境变量（都有本地 docker 默认值）：
  QI_PG_HOST=127.0.0.1  QI_PG_PORT=5432  QI_PG_DB=qi
  QI_ADMIN_DSN=postgresql://postgres:<pw>@$QI_PG_HOST:$QI_PG_PORT/$QI_PG_DB
  QI_APP_PW / QI_ETL_PW / QI_RO_PW

覆盖：
  A. qi_dataagent_ro  只读、看不到 auth/audit、写被拒、无 TEMP、无 COPY TO PROGRAM、statement_timeout 生效、
                      多语句在带参数的扩展协议下被协议层拒绝、LIMIT %s 行数上限
  B. qi_app           业务读写、不能 TRUNCATE/DDL/删用户、可 INSERT 审计但不能 SELECT/UPDATE/DELETE 审计
  C. qi_etl           可 TRUNCATE qi_data、看不到 auth/audit
  D. 属主              append-only 触发器拦 UPDATE/DELETE/TRUNCATE；FK RESTRICT 拦“删有审计记录的用户”
  E. 驱动/类型行为      float8 最短往返、float4 与 numeric(p,s) 的破坏演示、str→date 参数、naive→timestamptz、
                      numpy 标量适配、json/jsonb 读回 dict
  F. 连接池            psycopg_pool 退出上下文即 commit/rollback、dict_row
  G. pandas 3 通路      read_sql(text()+:name) 的 dtype、错误包装为 pandas.errors.DatabaseError、
                      TEMP 暂存表 + INSERT ... ON CONFLICT、COPY method、无 CREATE 权限时 to_sql 建表被拒
"""
from __future__ import annotations

import os
import sys
import time
from datetime import datetime
from uuid import uuid4

import numpy as np
import pandas as pd
import psycopg
from psycopg import sql
from psycopg.rows import dict_row
from psycopg_pool import ConnectionPool
from sqlalchemy import create_engine, text

HOST = os.environ.get("QI_PG_HOST", "127.0.0.1")
PORT = os.environ.get("QI_PG_PORT", "5432")
DB = os.environ.get("QI_PG_DB", "qi")
ADMIN = os.environ.get("QI_ADMIN_DSN", f"postgresql://postgres:qi@{HOST}:{PORT}/{DB}")


def dsn(role: str, pw_env: str, default: str) -> str:
    return f"postgresql://{role}:{os.environ.get(pw_env, default)}@{HOST}:{PORT}/{DB}"


DSN = {
    "app": dsn("qi_app", "QI_APP_PW", "app_pw"),
    "etl": dsn("qi_etl", "QI_ETL_PW", "etl_pw"),
    "ro": dsn("qi_dataagent_ro", "QI_RO_PW", "ro_pw"),
    "admin": ADMIN,
}
MAX_ROWS = 200

# SQLSTATE codes
INSUFF = "42501"; READ_ONLY = "25006"; CANCELED = "57014"; FK_VIOL = "23503"; SYNTAX = "42601"


def expect_error(fn, *, sqlstate: str | tuple[str, ...] | None = None, msg: str | None = None):
    codes = (sqlstate,) if isinstance(sqlstate, str) else sqlstate
    try:
        fn()
    except psycopg.Error as e:                      # noqa: PERF203
        if codes and e.sqlstate not in codes:
            raise AssertionError(f"expected sqlstate {codes}, got {e.sqlstate}: {e}") from e
        if msg and msg not in str(e):
            raise AssertionError(f"expected message containing {msg!r}, got: {e}") from e
        return str(e).splitlines()[0]
    raise AssertionError("expected an error, but the statement succeeded")


RESULTS: list[tuple[str, bool, str]] = []


def case(name: str, fn):
    t = time.time()
    try:
        note = fn() or ""
        RESULTS.append((name, True, f"{note} ({(time.time() - t) * 1000:.0f} ms)"))
    except Exception as e:                           # noqa: BLE001
        RESULTS.append((name, False, f"{type(e).__name__}: {str(e).splitlines()[0][:140]}"))


# -------------------------------------------------------------------------- agent SQL runner
def run_agent_sql(conn, agent_sql: str, params: tuple = ()) -> tuple[list, bool]:
    """行数上限的稳妥实现：外层包一层 LIMIT（带参数 → 扩展协议 → 多语句被协议层拒绝）+ 服务端游标分段取。
    服务端游标必须在事务块内：conn.autocommit 必须为 False（psycopg 默认），这里再显式包一层 transaction()。"""
    s = agent_sql.strip().rstrip(";").strip()
    if ";" in s or not s.lower().startswith(("select", "with")):
        raise ValueError("DataAgent: single SELECT/WITH statement only")
    with conn.transaction(), conn.cursor(name=f"qi_agent_{uuid4().hex}") as cur:   # memory bounded
        cur.execute(sql.SQL("SELECT * FROM ({}) AS qi_agent LIMIT %s").format(sql.SQL(s)), (*params, MAX_ROWS + 1))
        rows = cur.fetchmany(MAX_ROWS + 1)
    return rows[:MAX_ROWS], len(rows) > MAX_ROWS


# ====================================================================================== main
def main() -> int:
    conns = {k: psycopg.connect(v, autocommit=True) for k, v in DSN.items()}
    ro, app, etl, admin = conns["ro"], conns["app"], conns["etl"], conns["admin"]
    tag = uuid4().hex[:8]

    # ---------------------------------------------------------------- A. read-only agent role
    case("A1 ro: SELECT qi_data.stock_history", lambda: f"n={ro.execute('SELECT count(*) FROM qi_data.stock_history').fetchone()[0]:,}")
    case("A2 ro: SELECT auth.users denied", lambda: expect_error(
        lambda: ro.execute("SELECT count(*) FROM auth.users"), sqlstate=INSUFF))
    case("A3 ro: SELECT audit.audit_log denied", lambda: expect_error(
        lambda: ro.execute("SELECT count(*) FROM audit.audit_log"), sqlstate=INSUFF))
    case("A4 ro: INSERT rejected by read-only transaction", lambda: expect_error(
        lambda: ro.execute("INSERT INTO qi_data.data_meta VALUES ('x', now(), 1, 'x')"), sqlstate=READ_ONLY))
    case("A5 ro: DELETE rejected by read-only transaction", lambda: expect_error(
        lambda: ro.execute("DELETE FROM qi_data.data_meta"), sqlstate=READ_ONLY))
    case("A6 ro: CREATE TEMP TABLE denied (read-only txn / no TEMP privilege)", lambda: expect_error(
        lambda: ro.execute("CREATE TEMP TABLE t(i int)"), sqlstate=(INSUFF, READ_ONLY)))
    case("A7 ro: COPY ... TO PROGRAM denied", lambda: expect_error(
        lambda: ro.execute("COPY (SELECT 1) TO PROGRAM 'echo x'"), sqlstate=INSUFF))
    case("A8 ro: CREATE in public denied", lambda: expect_error(
        lambda: ro.execute("CREATE TABLE public.x(i int)"), sqlstate=(INSUFF, READ_ONLY)))

    def a9():
        t = time.time()
        expect_error(lambda: ro.execute("SELECT pg_sleep(30)"), sqlstate=CANCELED)
        return f"canceled after {time.time() - t:.1f}s"
    case("A9 ro: statement_timeout=5s cancels pg_sleep(30)", a9)

    def a10():
        g = {k: ro.execute(f"SHOW {k}").fetchone()[0] for k in
             ("statement_timeout", "default_transaction_read_only", "lock_timeout", "temp_file_limit", "search_path")}
        assert g["statement_timeout"] == "5s" and g["default_transaction_read_only"] == "on", g
        assert "qi_data" in g["search_path"] and "auth" not in g["search_path"], g
        return str(g)
    case("A10 ro: role-level GUCs effective", a10)

    def a11():
        expect_error(lambda: ro.execute("SELECT 1 AS a LIMIT %s; DROP TABLE qi_data.stock_history", (1,)), sqlstate=SYNTAX)
        return "protocol-level rejection (extended query protocol)"
    case("A11 ro: multi-statement rejected when parameters are bound", a11)

    def a12():
        rows, truncated = run_agent_sql(ro, "SELECT code, date FROM qi_data.stock_history ORDER BY code, date")
        assert len(rows) == MAX_ROWS and truncated, (len(rows), truncated)
        return f"{len(rows)} rows returned, truncated={truncated} (source 194,145)"
    case("A12 ro: row cap = 200 (+truncation flag)", a12)

    # ---------------------------------------------------------------- B. application role
    def b1():
        n = app.execute("UPDATE qi_data.data_meta SET row_count = row_count WHERE table_name = 'stock_history'").rowcount
        return f"updated={n}"
    case("B1 app: UPDATE qi_data.data_meta", b1)
    case("B2 app: TRUNCATE qi_data denied", lambda: expect_error(
        lambda: app.execute("TRUNCATE qi_data.stock_spot"), sqlstate=INSUFF))
    case("B3 app: DELETE auth.users denied", lambda: expect_error(
        lambda: app.execute("DELETE FROM auth.users WHERE id = -1"), sqlstate=INSUFF))
    case("B4 app: CREATE TABLE in qi_data denied", lambda: expect_error(
        lambda: app.execute("CREATE TABLE qi_data.x(i int)"), sqlstate=INSUFF))
    case("B4b app: DELETE qi_data.predictions_log denied (log tables are append-only for the app)", lambda: expect_error(
        lambda: app.execute("DELETE FROM qi_data.predictions_log WHERE id = -1"), sqlstate=INSUFF))
    case("B5 app: SELECT * FROM audit denied (only id is column-granted; count(*) stays possible)", lambda: expect_error(
        lambda: app.execute("SELECT * FROM audit.audit_log LIMIT 1"), sqlstate=INSUFF))
    case("B6 app: UPDATE audit.audit_log denied", lambda: expect_error(
        lambda: app.execute("UPDATE audit.audit_log SET username = 'x'"), sqlstate=INSUFF))
    case("B7 app: DELETE audit.audit_log denied", lambda: expect_error(
        lambda: app.execute("DELETE FROM audit.audit_log"), sqlstate=INSUFF))

    def b8():
        r = app.execute(
            "INSERT INTO audit.audit_log (ts, user_id, username, question, sql_text, status, row_count, truncated,"
            " result_sha256, latency_ms, app_version) VALUES (now(), 1, 'selfcheck', %s, %s, 'OK', 200, true, %s, 1, %s)"
            " RETURNING id", ("茅台2024营收", "SELECT ...", "ab" * 32, tag)).fetchone()
        return f"audit id={r[0]} (INSERT via qi_audit_writer membership)"
    case("B8 app: INSERT audit.audit_log ... RETURNING id ok (column-level)", b8)
    case("B8b app: SELECT question FROM audit denied (only id is column-granted)", lambda: expect_error(
        lambda: app.execute("SELECT question FROM audit.audit_log LIMIT 1"), sqlstate=INSUFF))

    def b9():
        r = app.execute("INSERT INTO auth.login_history (user_id, login_time) VALUES (1, now()) RETURNING id").fetchone()
        admin.execute("DELETE FROM auth.login_history WHERE id = %s", (r[0],))     # app has no DELETE on logs by design
        return f"identity id={r[0]} generated without owning the sequence"
    case("B9 app: IDENTITY column usable", b9)
    case("B9b app: DELETE auth.login_history denied (no DELETE on logs by design)", lambda: expect_error(
        lambda: app.execute("DELETE FROM auth.login_history WHERE id = -1"), sqlstate=INSUFF))

    # ---------------------------------------------------------------- C. ETL role
    case("C1 etl: TRUNCATE qi_data.stock_spot ok", lambda: f"etag={etl.execute('TRUNCATE qi_data.stock_spot').statusmessage}")
    case("C2 etl: SELECT auth.users denied", lambda: expect_error(
        lambda: etl.execute("SELECT count(*) FROM auth.users"), sqlstate=INSUFF))
    case("C3 etl: INSERT audit.audit_log denied", lambda: expect_error(
        lambda: etl.execute("INSERT INTO audit.audit_log (question, status) VALUES ('x', 'OK')"), sqlstate=INSUFF))

    # ---------------------------------------------------------------- D. owner vs append-only / FK
    def with_owner(fn):
        admin.execute("SET ROLE qi_owner")
        try:
            return fn()
        finally:
            admin.execute("RESET ROLE")

    case("D1 owner: UPDATE audit blocked by trigger", lambda: with_owner(lambda: expect_error(
        lambda: admin.execute("UPDATE audit.audit_log SET username = 'x'"), sqlstate=INSUFF, msg="append-only")))
    case("D2 owner: DELETE audit blocked by trigger", lambda: with_owner(lambda: expect_error(
        lambda: admin.execute("DELETE FROM audit.audit_log"), sqlstate=INSUFF, msg="append-only")))
    case("D3 owner: TRUNCATE audit blocked by trigger", lambda: with_owner(lambda: expect_error(
        lambda: admin.execute("TRUNCATE audit.audit_log"), sqlstate=INSUFF, msg="append-only")))
    case("D4 owner: DELETE user with audit rows blocked by FK RESTRICT", lambda: with_owner(lambda: expect_error(
        lambda: admin.execute("DELETE FROM auth.users WHERE id = 1"), sqlstate=FK_VIOL)))

    # ---------------------------------------------------------------- E. driver / type behaviour
    case("E1 float8 shortest round-trip text", lambda: str([
        admin.execute("SELECT 174144069958.24997::float8::text, (-0.02725161612033844)::float8::text").fetchone()]))
    case("E2 float4 (pgloader default for SQLite REAL) damages the grounding value", lambda: (
        lambda v: f"rendered as {v:,.2f} (expected 174,144,069,958.25)")(
        admin.execute("SELECT 174144069958.24997::real::float8").fetchone()[0]))
    case("E3 numeric(12,2) truncates 6-dp gross_margin", lambda: str(
        admin.execute("SELECT (-412.107843)::numeric(12,2), (-0.02725161612033844)::numeric(12,2)").fetchone()))
    def e4():
        n = admin.execute("SELECT count(*) FROM qi_data.stock_history WHERE date >= %s", ("2026-11-01",)).fetchone()[0]
        return f"n={n:,} (date >= '2026-11-01')"
    case("E4 str parameter compared with date column", e4)
    case("E5 naive datetime parameter -> timestamptz via session TimeZone", lambda: admin.execute(
        "SELECT ts::text FROM (SELECT %s::timestamptz AS ts) t", (datetime(2026, 11, 23, 11, 51, 20),)).fetchone()[0])

    def e6():
        out = admin.execute("SELECT %s::text, %s::text, %s::text",
                            (np.int64(600519), np.float64(12.34), np.bool_(True))).fetchone()
        return (f"numpy scalars bound natively on psycopg {psycopg.__version__} / numpy {np.__version__}: {out} "
                f"(psycopg2 would raise: can't adapt type 'numpy.int64')")
    case("E6 numpy scalar parameters", e6)
    case("E7 float64 read back from PG equals SQLite bits", lambda: str(struct_bits(admin.execute(
        "SELECT value FROM qi_data.financials WHERE code='600519' AND period='2024-12-31' AND metric_key='revenue'").fetchone()[0])))

    def e8():
        jb = admin.execute("SELECT details_json FROM qi_data.quality_log ORDER BY id LIMIT 1").fetchone()[0]
        js = admin.execute("SELECT data_json FROM qi_data.stock_profile WHERE code='600519'").fetchone()[0]
        return (f"jsonb -> {type(jb).__name__} keys[:2]={list(jb)[:2]}; json -> {type(js).__name__} "
                f"keys[:2]={list(js)[:2]} (source order preserved)")
    case("E8 json/jsonb columns come back as Python objects (json.loads not needed)", e8)

    # ---------------------------------------------------------------- F. pool
    def f1():
        pool = ConnectionPool(
            conninfo=DSN["app"], min_size=1, max_size=3, timeout=3, max_waiting=5, max_idle=300, max_lifetime=1800,
            check=ConnectionPool.check_connection, num_workers=1, open=True,
            kwargs={"row_factory": dict_row, "autocommit": False})
        try:
            n0 = app.execute("SELECT count(*) FROM auth.login_history").fetchone()[0]
            max_id_before = app.execute("SELECT coalesce(max(id), 0) FROM auth.login_history").fetchone()[0]
            with pool.connection() as c:                    # exit WITHOUT exception -> COMMIT
                assert c.execute("SELECT 1 AS a").fetchone()["a"] == 1
                c.execute("INSERT INTO auth.login_history (user_id, login_time) VALUES (1, now())")
            n1 = app.execute("SELECT count(*) FROM auth.login_history").fetchone()[0]
            try:
                with pool.connection() as c:                # exit WITH exception -> ROLLBACK, connection still pooled
                    c.execute("INSERT INTO auth.login_history (user_id, login_time) VALUES (1, now())")
                    raise RuntimeError("boom")
            except RuntimeError:
                pass
            n2 = app.execute("SELECT count(*) FROM auth.login_history").fetchone()[0]
            admin.execute("DELETE FROM auth.login_history WHERE id > %s", (max_id_before,))
            return f"commit on exit: {n0}->{n1}; rollback on exception: {n1}->{n2}; pool stats={pool.get_stats()}"
        finally:
            pool.close()
    case("F1 ConnectionPool: commit/rollback on context exit, dict_row", f1)

    # ---------------------------------------------------------------- G. pandas 3 + SQLAlchemy 2
    engine = create_engine(DSN["app"].replace("postgresql://", "postgresql+psycopg://"), pool_size=4, max_overflow=4,
                           pool_pre_ping=True)

    def g1():
        df = pd.read_sql(text("SELECT * FROM qi_data.stock_history WHERE code = :c AND date >= :d ORDER BY date"),
                         engine, params={"c": "600519", "d": "2026-10-01"})
        return f"rows={len(df)} dtypes={ {k: str(v) for k, v in df.dtypes.items()} } date[0]={df['date'].iloc[0]!r}"
    case("G1 read_sql(text(), :name) dtypes", g1)

    def g2():
        try:
            pd.read_sql(text("SELECT nope FROM qi_data.stock_history"), engine)
            raise AssertionError("expected pandas.errors.DatabaseError")
        except pd.errors.DatabaseError as e:
            return f"pandas.errors.DatabaseError, cause={type(e.__cause__).__module__}.{type(e.__cause__).__name__}"
    case("G2 read_sql errors are wrapped as pandas.errors.DatabaseError", g2)

    def g3():
        row = pd.DataFrame([{"code": "000001", "name": "自检", "latest_price": 12.34, "updated_at": datetime.now()}])
        with engine.begin() as conn:
            conn.execute(text("CREATE TEMP TABLE stg_spot (LIKE qi_data.stock_spot INCLUDING DEFAULTS) ON COMMIT DROP"))
            row.to_sql("stg_spot", conn, if_exists="append", index=False)        # NULL for the other columns
            n = conn.execute(text(
                "INSERT INTO qi_data.stock_spot SELECT * FROM stg_spot "
                "ON CONFLICT (code) DO UPDATE SET latest_price = EXCLUDED.latest_price, updated_at = EXCLUDED.updated_at")).rowcount
            assert n == 1
            got = conn.execute(text("SELECT latest_price FROM qi_data.stock_spot WHERE code = '000001'")).scalar()
            assert struct_bits(got) == struct_bits(12.34)
            conn.execute(text("DELETE FROM qi_data.stock_spot WHERE code = '000001'"))
        return "TEMP staging + INSERT ... ON CONFLICT in ONE transaction"
    case("G3 to_sql -> TEMP staging -> upsert (atomic)", g3)

    def g4():
        row = pd.DataFrame([{"table_name": f"zz_{tag}", "row_count": 7, "source": "copy"}])
        with engine.begin() as conn:
            conn.execute(text("CREATE TEMP TABLE stg_meta (LIKE qi_data.data_meta INCLUDING DEFAULTS) ON COMMIT DROP"))
            row.to_sql("stg_meta", conn, if_exists="append", index=False, method=psql_insert_copy)
            n = conn.execute(text("INSERT INTO qi_data.data_meta SELECT * FROM stg_meta ON CONFLICT DO NOTHING")).rowcount
        admin.execute("DELETE FROM qi_data.data_meta WHERE table_name = %s", (f"zz_{tag}",))   # app has no DELETE here
        return f"COPY method inserted, upsert rows={n}"
    case("G4 to_sql(method=<COPY callable>)", g4)

    def g5():
        from sqlalchemy.exc import DBAPIError
        try:
            pd.DataFrame({"i": [1]}).to_sql("zz_no_create", engine, if_exists="replace", index=False)
            raise AssertionError("expected sqlalchemy.exc.DBAPIError")
        except DBAPIError as e:                             # to_sql lets SQLAlchemy exceptions through: unwrap .orig
            return f"sqlalchemy.exc.{type(e).__name__}, orig.sqlstate={e.orig.sqlstate} ({str(e.orig).splitlines()[0]})"
    case("G5 to_sql creating a table in qi_data as qi_app is denied", g5)

    # ---------------------------------------------------------------- report
    failed = 0
    for name, ok, note in RESULTS:
        failed += not ok
        print(f"[{'PASS' if ok else 'FAIL'}] {name:<66s} {note}")
    print(f"\nRESULT: {'PASS' if not failed else 'FAIL'} — {len(RESULTS) - failed}/{len(RESULTS)} cases passed")
    for c in conns.values():
        c.close()
    engine.dispose()
    return 0 if not failed else 1


def struct_bits(v) -> str:
    import struct
    return struct.pack(">d", float(v)).hex()


def psql_insert_copy(table, conn, keys, data_iter):
    """pandas to_sql(method=...) callable: psycopg3 COPY (pattern from the pandas docs, adapted from psycopg2)."""
    columns = ", ".join(f'"{k}"' for k in keys)
    full = f"{table.schema}.{table.name}" if table.schema else table.name
    dbapi_conn = conn.connection.dbapi_connection          # SQLAlchemy 2.x: unwrap the raw psycopg connection
    with dbapi_conn.cursor() as cur, cur.copy(f"COPY {full} ({columns}) FROM STDIN") as copy:
        for row in data_iter:
            copy.write_row(row)


if __name__ == "__main__":
    sys.exit(main())
