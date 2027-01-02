# -*- coding: utf-8 -*-
"""DataAgent 只读 SQL 执行器：四层护栏（QI-DL-036，Spec §7.2「权限与护栏」）

层 1 · 解析白名单（sqlglot）
    单条语句；根节点只许 ``SELECT`` / 集合运算（UNION / INTERSECT / EXCEPT）；所有 ``exp.Table`` 必须
    是 ``qi_data`` 15 张白名单表（CTE 名放行、schema 只许空或 ``qi_data``；SQLite 只许空或 ``main``）；
    函数只许白名单；禁占位符 / 参数、``SELECT … INTO``、``FOR UPDATE/SHARE`` 锁子句、DDL/DML/PRAGMA/
    ATTACH/EXPLAIN 等。通过后按目标方言**重新生成规范 SQL**（去注释）——后续执行的就是被校验的这棵 AST。
层 2 · 只读角色
    PG：必须显式配置 ``QI_PG_RO_DSN``（指向 ``qi_dataagent_ro``，**禁止回落到 QI_PG_DSN**）；
    事务内先 ``SET TRANSACTION READ ONLY``，再 ``SET LOCAL statement_timeout``（≤5s 封顶）与
    ``SET LOCAL lock_timeout``。SQLite：``db.connection(read_only=True)``（``mode=ro`` + ``query_only``）。
层 3 · 行数上限 + 服务端游标
    外层包 ``SELECT * FROM (<sql>) AS _qi_da_q LIMIT 201``；PG 走 psycopg 命名（服务端）游标
    ``fetchmany(201)``，SQLite 走游标 ``fetchmany(201)``；取到第 201 行即 ``truncated=True`` 并截断为
    ``MAX_ROWS``（200）行。
层 4 · 审计 fail-closed（先写 attempt 再执行）
    执行**之前**写 ``dataagent.sql`` / ``outcome=attempt``——写失败抛 ``AuditUnavailable``，SQL 不执行；
    执行后写 ``success``（row_count / truncated / elapsed_ms）或 ``error``；结果事件写失败同样抛
    ``AuditUnavailable``（**拒绝返回数据**）。拒绝路径写 ``deny``。

CLI（本地实证 / 排障）::

    python -m data_agent.sql_runner "SELECT code, date, close FROM stock_history ORDER BY code, date LIMIT 5"
"""
from __future__ import annotations

import time
import uuid
from dataclasses import dataclass
from typing import Any, Iterable, Optional, Sequence, Tuple

import sqlglot
from sqlglot import exp

from db.config import BACKEND_POSTGRES, BACKEND_SQLITE
from db.errors import DBError
from db.engine import get_engine

# ---------------------------------------------------------------- 常量（Spec §7.2）
MAX_ROWS = 200                    # 行数上限（护栏层 3）
FETCH_ROWS = MAX_ROWS + 1         # 多取 1 行用于判定 truncated
STATEMENT_TIMEOUT_MS = 5000       # 单语句预算上限（= qi_dataagent_ro 角色 GUC 5s，调用方只能收紧不能放宽）
LOCK_TIMEOUT_MS = 2000            # 等锁预算上限
MAX_SQL_CHARS = 4000              # SQL 文本长度上限（防御性）

AUDIT_ACTION_SQL = "dataagent.sql"
AUDIT_RESOURCE_SQLITE = "qi_data.db"
AUDIT_RESOURCE_PG = "postgres:qi_data"
_SQL_AUDIT_MAX_CHARS = 2000       # 审计 detail 里的 SQL 截断长度

# qi_data 15 张表（与 deploy/pg/01_schema.sql 的 qi_data schema 一致）
ALLOWED_TABLES = frozenset({
    "concept_board", "data_meta", "financials", "fund_flow", "macro_indices", "macro_snapshot",
    "margin_trading", "market_breadth", "northbound_flow", "predictions_log", "quality_log",
    "sector_flow", "stock_history", "stock_profile", "stock_spot",
})

# 函数白名单（小写；键 = sqlglot 规范名 ``sql_name()`` 的小写，Anonymous 函数取其书写名小写）。
# 注意 sqlglot 会把部分方言函数映射到规范名：strftime→time_to_str、instr/strpos/position→str_position、
# lpad/rpad→pad、date_trunc→date_trunc/timestamp_trunc、to_date→str_to_date、to_timestamp→unix_to_time、
# iif→if、CASE→case；SQLite 方言下 datetime/time/julianday/to_date/to_timestamp/now 仍是 Anonymous。
ALLOWED_FUNCTIONS = frozenset({
    # 聚合
    "count", "sum", "avg", "min", "max", "total", "group_concat", "string_agg",
    "stddev", "stddev_pop", "stddev_samp", "variance", "var_pop", "variance_pop", "var_samp",
    # 窗口
    "row_number", "rank", "dense_rank", "ntile", "lag", "lead", "first_value", "last_value",
    "nth_value", "cume_dist", "percent_rank",
    # 字符串
    "lower", "upper", "length", "char_length", "character_length", "substr", "substring",
    "trim", "ltrim", "rtrim", "replace", "instr", "strpos", "position", "str_position",
    "concat", "concat_ws", "left", "right", "lpad", "rpad", "pad", "initcap", "printf",
    # 数学
    "abs", "round", "ceil", "ceiling", "floor", "sign", "power", "pow", "sqrt", "exp", "ln",
    "log", "log10", "mod", "greatest", "least", "trunc",
    # 条件 / 分支
    "coalesce", "nullif", "ifnull", "iif", "if", "case",
    # 日期 / 时间
    "strftime", "time_to_str", "ts_or_ds_to_timestamp", "date", "datetime", "time", "julianday",
    "date_trunc", "timestamp_trunc", "extract", "to_char", "to_date", "str_to_date",
    "to_timestamp", "unix_to_time", "current_date", "current_timestamp", "current_time", "now",
    # 类型
    "cast", "typeof",
})

# sqlglot 把运算符（AND / OR / = / + / BETWEEN / LIKE / IN / IS / EXISTS …）也建成 exp.Func 子类；
# 它们不是"函数调用"，函数白名单不适用于它们（其中 EXISTS 等已由子查询里的表白名单兜底）。
_OPERATOR_BASES: Tuple[type, ...] = tuple(
    getattr(exp, n) for n in ("Binary", "Unary", "Predicate") if hasattr(exp, n))

# 禁止出现的 AST 节点（DML / DDL / 会话控制 / 锁 / 占位符 …）；根节点已限定为 SELECT / 集合运算
_FORBIDDEN_NODE_NAMES = (
    "Insert", "Update", "Delete", "Drop", "Create", "Alter", "TruncateTable", "Merge", "Copy",
    "Set", "Use", "Grant", "Revoke", "Pragma", "Attach", "Detach", "Into", "Lock",
    "Placeholder", "Parameter", "Command", "Transaction", "Commit", "Rollback", "LoadData",
    "Analyze", "Comment", "Show", "Describe", "Explain", "Prepare", "Execute", "Fetch", "Declare",
)
_FORBIDDEN_NODES: Tuple[type, ...] = tuple(
    getattr(exp, n) for n in _FORBIDDEN_NODE_NAMES if hasattr(exp, n))
_ROOT_ALLOWED: Tuple[type, ...] = tuple(
    getattr(exp, n) for n in ("Select", "SetOperation") if hasattr(exp, n))


# ---------------------------------------------------------------- 异常
class SqlGuardError(Exception):
    """护栏层异常的基类。"""


class SqlRejected(SqlGuardError):
    """层 1（或层 2 的角色配置）拒绝执行：``reason`` 为可展示给用户的原因。"""

    def __init__(self, reason: str, *, layer: str = "parse"):
        super().__init__(reason)
        self.reason = reason
        self.layer = layer


class GuardConfigError(SqlGuardError):
    """护栏配置不满足（例如 PG 后端缺 ``QI_PG_RO_DSN``）：拒绝执行。"""


class AuditUnavailable(SqlGuardError):
    """审计写入失败（fail-closed）：调用方必须据此拒绝返回数据。"""


class SqlExecutionError(SqlGuardError):
    """SQL 在只读连接上执行失败（含 statement_timeout 中断）。"""

    def __init__(self, reason: str, *, timeout: bool = False, cause: Optional[BaseException] = None):
        super().__init__(reason)
        self.reason = reason
        self.timeout = timeout
        self.cause = cause


@dataclass(frozen=True)
class SqlResult:
    """只读查询结果（不可变）。``rows`` 已截断到 ``MAX_ROWS``；``truncated`` 表示还有更多行。"""

    sql: str
    backend: str
    columns: Tuple[str, ...]
    rows: Tuple[Tuple[Any, ...], ...]
    truncated: bool
    elapsed_ms: float
    tables: Tuple[str, ...]
    audit_event_id: str = ""

    @property
    def row_count(self) -> int:
        return len(self.rows)


# ---------------------------------------------------------------- 层 1：解析白名单
def _dialect(backend: str) -> str:
    return "postgres" if backend == BACKEND_POSTGRES else "sqlite"


def _func_name(node: exp.Func) -> str:
    if isinstance(node, exp.Anonymous):
        return str(node.name or "").lower()
    try:
        return str(node.sql_name() or "").lower()
    except Exception:  # pragma: no cover - 未知函数节点保守拒绝
        return ""


def _analyze(sql: Any, *, backend: str) -> Tuple[bool, str, str, Tuple[str, ...]]:
    """层 1 校验。返回 ``(allowed, reason, canonical_sql, tables)``。"""
    if not isinstance(sql, str) or not sql.strip():
        return False, "空查询", "", ()
    text = sql.strip()
    if len(text) > MAX_SQL_CHARS:
        return False, f"SQL 过长（上限 {MAX_SQL_CHARS} 字符）", "", ()

    dialect = _dialect(backend)
    try:
        parsed = sqlglot.parse(text, read=dialect)
    except Exception as e:
        return False, f"SQL 解析失败（{type(e).__name__}）", "", ()
    if len(parsed) != 1 or parsed[0] is None:
        # 多语句（`SELECT 1; DELETE …`）与空语句尾（`SELECT 1;;` → [Select, None]）都在此拦下
        return False, "只允许单条 SQL 语句", "", ()
    root = parsed[0]
    if not isinstance(root, _ROOT_ALLOWED):
        return False, f"只允许 SELECT 查询（实际为 {type(root).__name__}）", "", ()

    cte_names = {str(c.alias_or_name or "").lower() for c in root.find_all(exp.CTE)}
    allowed_schemas = {"", "qi_data"} if backend == BACKEND_POSTGRES else {"", "main"}
    tables: list[str] = []

    for node in root.walk():
        if isinstance(node, _FORBIDDEN_NODES):
            return False, f"禁止的语法：{type(node).__name__}", "", ()
        if isinstance(node, exp.Table):
            if not isinstance(node.this, exp.Identifier):
                # 表函数 / 表表达式（read_csv_auto(...)、generate_series(...)、pg_read_file(...) …）
                return False, "不允许表函数或表表达式", "", ()
            schema = str(node.db or "").lower()
            name = str(node.name or "").lower()
            if schema not in allowed_schemas:
                return False, f"禁止访问 schema：{node.db}", "", ()
            if schema == "" and name in cte_names:
                continue
            if name not in ALLOWED_TABLES:
                return False, f"表不在白名单：{node.name}", "", ()
            if name not in tables:
                tables.append(name)
        elif isinstance(node, exp.Func) and not isinstance(node, _OPERATOR_BASES):
            fname = _func_name(node)
            if fname not in ALLOWED_FUNCTIONS:
                return False, f"函数不在白名单：{fname or type(node).__name__}", "", ()

    canonical = root.sql(dialect=dialect, comments=False)
    if not canonical or ";" in canonical:
        return False, "规范化后的 SQL 非法", "", ()
    return True, "ok", canonical, tuple(tables)


def validate_sql(sql: Any, *, backend: str = BACKEND_SQLITE) -> Tuple[bool, str]:
    """层 1 解析白名单：返回 ``(allowed, reason)``；纯函数、不触碰数据库。"""
    allowed, reason, _canonical, _tables = _analyze(sql, backend=backend)
    return allowed, reason


# ---------------------------------------------------------------- 层 4：审计（fail-closed）
def _emit(sink, event, *, budget_ms: Optional[int] = None) -> None:
    """写一条审计事件；任何失败（瞬时耗尽 / 约束 / 永久 / 未知）→ ``AuditUnavailable``。"""
    try:
        sink.emit(event, budget_ms=budget_ms)
    except DBError as e:
        raise AuditUnavailable(f"审计写失败（{type(e).__name__}）：{e}") from e
    except Exception as e:  # 未知异常同样 fail-closed
        raise AuditUnavailable(f"审计写失败（{type(e).__name__}）：{e}") from e


def _audit_event(*, actor: str, resource: str, outcome: str, detail: dict):
    from db.audit import AuditEvent  # 延迟导入：validate_sql 等纯函数不在导入期依赖 db.audit
    return AuditEvent.create(
        AUDIT_ACTION_SQL, actor=actor, resource=resource, outcome=outcome, detail=detail)


def _resource(backend: str) -> str:
    return AUDIT_RESOURCE_PG if backend == BACKEND_POSTGRES else AUDIT_RESOURCE_SQLITE


# ---------------------------------------------------------------- 层 2/3：只读执行 + 行数上限
def _run_sqlite(settings, canonical: str, *, limit: int, timeout_ms: int) -> Tuple[Tuple[str, ...], list]:
    from db import session as db_session
    with db_session.connection(settings=settings, read_only=True, stmt_budget_ms=timeout_ms) as conn:
        cur = conn.execute(f"SELECT * FROM ({canonical}) AS _qi_da_q LIMIT {int(limit)}")
        columns = tuple(d[0] for d in (cur.description or ()))
        rows = cur.fetchmany(int(limit))
    return columns, list(rows)


def _run_pg(engine, canonical: str, *, limit: int, timeout_ms: int) -> Tuple[Tuple[str, ...], list]:
    sa_engine = engine.sa(read_only=True)
    with sa_engine.connect() as conn:
        conn.exec_driver_sql("SET TRANSACTION READ ONLY")
        conn.exec_driver_sql(f"SET LOCAL statement_timeout = {int(timeout_ms)}")
        conn.exec_driver_sql(f"SET LOCAL lock_timeout = {int(min(LOCK_TIMEOUT_MS, timeout_ms))}")
        raw = conn.connection.driver_connection
        cur = raw.cursor(name=f"qi_da_{uuid.uuid4().hex[:12]}")
        try:
            cur.execute(f"SELECT * FROM ({canonical}) AS _qi_da_q LIMIT {int(limit)}")
            columns = tuple(d.name for d in (cur.description or ()))
            rows = cur.fetchmany(int(limit))
        finally:
            cur.close()
        conn.rollback()
    return columns, list(rows)


def _error_chain_text(e: BaseException) -> str:
    parts: list[str] = []
    cur: Optional[BaseException] = e
    for _ in range(6):
        if cur is None:
            break
        parts.append(f"{type(cur).__name__}: {cur}")
        nxt = getattr(cur, "orig", None)
        if not isinstance(nxt, BaseException):
            nxt = cur.__cause__ or cur.__context__
        cur = nxt
    return " | ".join(parts)


def _wrap_exec_error(e: BaseException) -> SqlExecutionError:
    text = _error_chain_text(e)
    low = text.lower()
    sqlstate = getattr(e, "sqlstate", None) or getattr(getattr(e, "orig", None), "sqlstate", None)
    if sqlstate == "57014" or "statement timeout" in low or "canceling statement" in low or "interrupted" in low:
        return SqlExecutionError("查询超时（statement_timeout 中断）", timeout=True, cause=e)
    if sqlstate == "42501" or "permission denied" in low:
        return SqlExecutionError("权限拒绝（只读角色 / 只读连接）", cause=e)
    msg = text[:300]
    return SqlExecutionError(f"SQL 执行失败：{msg}", cause=e)


# ---------------------------------------------------------------- 公开入口
def execute_readonly_sql(sql: str, *, actor: str = "dataagent", sink=None, engine=None,
                         max_rows: int = MAX_ROWS, timeout_ms: int = STATEMENT_TIMEOUT_MS,
                         backend: Optional[str] = None) -> SqlResult:
    """按四层护栏执行一条只读 SQL；任何一层不通过都不返回数据（抛 ``SqlGuardError`` 子类）。

    Args:
        sql: 用户 SQL（单条 SELECT / 集合运算）
        actor: 审计里的触发者
        sink: 审计 sink（测试注入）；缺省 ``db.audit.get_audit_sink()``
        engine: ``db.engine.Engine``（测试注入）；缺省进程级单例
        max_rows: 行数上限（只能 ≤ ``MAX_ROWS``；超出按 ``MAX_ROWS`` 处理）
        timeout_ms: 单语句预算（只能 ≤ ``STATEMENT_TIMEOUT_MS``；超出按 5s 封顶）
        backend: 覆盖后端（一般不用；缺省取 ``engine.backend``）
    """
    from db.audit import get_audit_sink  # 延迟导入，避免导入期副作用

    eng = engine if engine is not None else get_engine()
    be = str(backend or getattr(eng, "backend", BACKEND_SQLITE) or BACKEND_SQLITE).lower()
    if be not in (BACKEND_SQLITE, BACKEND_POSTGRES):
        raise GuardConfigError(f"未知后端：{be!r}")
    resource = _resource(be)
    sink_obj = sink if sink is not None else get_audit_sink()

    rows_cap = int(max_rows) if max_rows else MAX_ROWS
    if rows_cap <= 0 or rows_cap > MAX_ROWS:
        rows_cap = MAX_ROWS
    budget = int(timeout_ms) if timeout_ms else STATEMENT_TIMEOUT_MS
    budget = max(1, min(budget, STATEMENT_TIMEOUT_MS))

    # ---- 层 1：解析白名单
    allowed, reason, canonical, tables = _analyze(sql, backend=be)
    if not allowed:
        _emit(sink_obj, _audit_event(actor=actor, resource=resource, outcome="deny",
                                     detail={"reason": reason, "layer": "parse",
                                             "sql": str(sql or "")[:_SQL_AUDIT_MAX_CHARS]}))
        raise SqlRejected(reason, layer="parse")

    # ---- 层 2（配置检查）：PG 必须显式只读角色 DSN，绝不回落到 QI_PG_DSN
    if be == BACKEND_POSTGRES:
        settings = getattr(eng, "settings", None)
        if not getattr(settings, "pg_ro_dsn", None):
            deny_reason = "postgres 后端 DataAgent 只读执行要求 QI_PG_RO_DSN 指向 qi_dataagent_ro（禁止回落到 QI_PG_DSN）"
            _emit(sink_obj, _audit_event(actor=actor, resource=resource, outcome="deny",
                                         detail={"reason": deny_reason, "layer": "role",
                                                 "sql": canonical[:_SQL_AUDIT_MAX_CHARS]}))
            raise GuardConfigError(deny_reason)

    # ---- 层 4（先写 attempt 再执行）：写失败 → AuditUnavailable，SQL 不执行
    attempt_ev = _audit_event(actor=actor, resource=resource, outcome="attempt",
                              detail={"sql": canonical[:_SQL_AUDIT_MAX_CHARS], "tables": list(tables),
                                      "max_rows": rows_cap, "timeout_ms": budget, "backend": be})
    _emit(sink_obj, attempt_ev)

    t0 = time.perf_counter()
    try:
        if be == BACKEND_POSTGRES:
            columns, raw_rows = _run_pg(eng, canonical, limit=rows_cap + 1, timeout_ms=budget)
        else:
            columns, raw_rows = _run_sqlite(getattr(eng, "settings", None), canonical,
                                            limit=rows_cap + 1, timeout_ms=budget)
    except Exception as e:
        elapsed = (time.perf_counter() - t0) * 1000.0
        err = _wrap_exec_error(e)
        try:  # 失败事件 best-effort，不掩盖原始执行错误
            _emit(sink_obj, _audit_event(actor=actor, resource=resource, outcome="error",
                                         detail={"sql": canonical[:_SQL_AUDIT_MAX_CHARS],
                                                 "error": err.reason[:200],
                                                 "timeout": err.timeout,
                                                 "elapsed_ms": round(elapsed, 2),
                                                 "attempt_event_id": attempt_ev.event_id}))
        except AuditUnavailable:
            pass
        raise err from e

    elapsed = (time.perf_counter() - t0) * 1000.0
    truncated = len(raw_rows) > rows_cap
    rows = tuple(tuple(r) for r in raw_rows[:rows_cap])

    # ---- 层 4（结果事件）：写失败 → 拒绝返回数据
    result_ev = _audit_event(actor=actor, resource=resource, outcome="success",
                             detail={"sql": canonical[:_SQL_AUDIT_MAX_CHARS],
                                     "row_count": len(rows), "truncated": truncated,
                                     "elapsed_ms": round(elapsed, 2), "columns": list(columns),
                                     "attempt_event_id": attempt_ev.event_id})
    _emit(sink_obj, result_ev)

    return SqlResult(sql=canonical, backend=be, columns=columns, rows=rows, truncated=truncated,
                     elapsed_ms=elapsed, tables=tables, audit_event_id=result_ev.event_id)


def _jsonable(v: Any) -> Any:
    if v is None or isinstance(v, (bool, int, float, str)):
        return v
    return str(v)


def _main(argv: Optional[Sequence[str]] = None) -> int:
    import argparse
    import json

    parser = argparse.ArgumentParser(description="DataAgent 只读 SQL 执行器（四层护栏，QI-DL-036）")
    parser.add_argument("sql", help="只读 SELECT 语句")
    parser.add_argument("--actor", default="dataagent")
    parser.add_argument("--max-rows", type=int, default=MAX_ROWS)
    args = parser.parse_args(argv)
    try:
        res = execute_readonly_sql(args.sql, actor=args.actor, max_rows=args.max_rows)
    except SqlRejected as e:
        print(json.dumps({"ok": False, "denied": True, "layer": e.layer, "reason": e.reason},
                         ensure_ascii=False))
        return 2
    except SqlGuardError as e:
        print(json.dumps({"ok": False, "error": type(e).__name__, "message": str(e)}, ensure_ascii=False))
        return 3
    print(json.dumps({
        "ok": True, "backend": res.backend, "tables": list(res.tables),
        "columns": list(res.columns), "row_count": res.row_count, "truncated": res.truncated,
        "elapsed_ms": round(res.elapsed_ms, 2),
        "rows": [[_jsonable(v) for v in row] for row in res.rows],
    }, ensure_ascii=False))
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(_main())
