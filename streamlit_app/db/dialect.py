# -*- coding: utf-8 -*-
"""SQL 方言表达式与 DSN 归一（QI-DL-033）

设计原则：
- 参数绑定一律 ``:name``（SA ``text()`` 与裸 sqlite3 通用）；PG 侧在 SQL 内对 date / timestamptz / json /
  jsonb 参数加 ``CAST(:name AS …)``——psycopg3 把 Python ``str`` 作为 ``text`` OID 发送，PG 在扩展协议下
  **不会**隐式把 text 参数转成 date/jsonb（``column is of type date but expression is of type text``），
  显式 ``CAST`` 后既走索引（不对列做函数、保持 sargable），又无需 psycopg 专用 Json/Date 包装对象。
- SQLite 路径原样返回 ``:name``，SQL 语义与 QI-DL-032 逐字一致（零行为回归）。
"""
from __future__ import annotations

import re

from db.config import BACKEND_POSTGRES
from db.errors import PermanentDBError


def pg_sa_url(pg_dsn: str) -> str:
    """把 ``postgresql://`` / ``postgres://`` / ``postgresql+psycopg://`` 归一到 SQLAlchemy psycopg3 驱动 URL。"""
    dsn = (pg_dsn or "").strip()
    for prefix in ("postgresql+psycopg://", "postgresql://", "postgres://"):
        if dsn.startswith(prefix):
            rest = dsn[len(prefix):]
            if not rest or "/" not in rest:
                raise PermanentDBError("QI_PG_DSN 格式非法（缺主机或库名，不回显含口令原文）")
            return "postgresql+psycopg://" + rest
    raise PermanentDBError("QI_PG_DSN 必须以 postgresql:// / postgres:// / postgresql+psycopg:// 开头")


def date_expr(name: str, is_pg: bool) -> str:
    """date 列参数表达式：PG ``CAST(:name AS date)``，SQLite ``:name``。"""
    return f"CAST(:{name} AS date)" if is_pg else f":{name}"


def ts_expr(name: str, is_pg: bool) -> str:
    """timestamptz 参数表达式：PG 按会话 TimeZone（Asia/Shanghai）把 naive 串解释为本地时间。"""
    return f"CAST(:{name} AS timestamptz)" if is_pg else f":{name}"


def json_expr(name: str, is_pg: bool, *, jsonb: bool = False) -> str:
    """json / jsonb 参数表达式（传已序列化的 JSON 字符串）。"""
    if not is_pg:
        return f":{name}"
    return f"CAST(:{name} AS {'jsonb' if jsonb else 'json'})"


def assert_supported_backend(backend: str) -> None:
    from db.config import BACKEND_SQLITE
    if backend not in (BACKEND_SQLITE, BACKEND_POSTGRES):
        raise PermanentDBError(f"未知数据库后端 {backend!r}")


_IDENT_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_TS_NAMES = frozenset({"ts", "updated_at", "last_updated", "login_time", "created_at"})
_DATE_NAMES = frozenset({"date", "period", "asof_date", "start_date"})
_JSON_NAMES = frozenset({"data_json"})


def insert_into_sql(table: str, cols: list[str], is_pg: bool, suffix: str = "") -> str:
    """显式 ``INSERT INTO <table> (<cols>) VALUES (<exprs>) <suffix>``（替代 pandas ``to_sql``）。

    - 标识符强校验（只允许普通 SQL 标识符），参数名与列名一一对应（``:{col}``）；
    - 自动为 date/timestamptz/json 参数挂方言 ``CAST``（见 ``date_expr`` / ``ts_expr``）；
    - 参数值字典仍由调用方提供（``:{col}`` 键名与列名一致）。
    """
    if not _IDENT_RE.match(table) or not cols or any(not _IDENT_RE.match(c) for c in cols):
        raise ValueError(f"非法表名或列名: {table!r} / {cols!r}")
    exprs = []
    for c in cols:
        if c in _TS_NAMES:
            exprs.append(ts_expr(c, is_pg))
        elif c in _DATE_NAMES:
            exprs.append(date_expr(c, is_pg))
        elif c in _JSON_NAMES:
            exprs.append(json_expr(c, is_pg))
        else:
            exprs.append(f":{c}")
    base = f"INSERT INTO {table} ({', '.join(cols)}) VALUES ({', '.join(exprs)})"
    return f"{base} {suffix}" if suffix else base
