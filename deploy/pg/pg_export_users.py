#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""pg_export_users.py — QuantInsight Pro: PostgreSQL auth schema -> SQLite users.db（回滚回灌，QI-DL-053 遗留）

用途：线上切到 PostgreSQL 后若需回滚到 SQLite（env 改回 ``QI_DB_BACKEND=sqlite``），把 PG 里
``auth`` schema 的五张表（users / login_history / usage_log / activation_codes / registration_attempts）
导回一个 SQLite ``users.db``，使 PG 期间新注册/改密的用户在 SQLite 后端仍然可用。

与 ``02_migrate.py`` 互为逆向（转换规则逐列对齐，导出结果可被 ``04_reconcile.py`` 逐位对账）：
  - bigint -> int；text -> str；boolean -> 0/1 整型（SQLite legacy 形状）
  - timestamptz -> Asia/Shanghai 本地时间串：整秒用 ``YYYY-MM-DD HH:MM:SS``，含微秒用
    ``YYYY-MM-DDTHH:MM:SS.ffffff``（均为 02_migrate.py ``TS_FORMATS`` 可解析格式，对账按同一时刻比较）
  - jsonb（usage_log.details_json）-> JSON 文本（jsonb 会重排键序；对账按 json.loads 后对象比较）

行为：
  1. 目标 ``users.db`` 已存在且未加 ``--no-backup`` 时，先用 SQLite 在线 backup API 备份为
     ``<users.db>.bak-<UTC时间戳>``（含 -wal 中已提交帧）；
  2. 目标不存在时按 ``auth/database.py`` 的 DDL 建表（同一份 schema）；
  3. 单事务：按 FK 逆序 DELETE 五表 -> 按父先子后 INSERT -> 重置 ``sqlite_sequence`` 到 max(id)；
  4. 导出后复核：SQLite 各表行数必须等于 PG 行数，否则非零退出（2）。

用法：
  python deploy/pg/pg_export_users.py --pg-dsn "$QI_PG_DSN" --users-db streamlit_app/data/users.db
  # qi_app 角色即可（对 auth 五表有 SELECT）；也可传管理员 DSN。DSN 含口令，绝不回显/不写日志。
  # 输出一行 JSON 摘要：{"ok": true, "tables": {...}, "backup": "...", "users_db": "..."}

边界：回滚只切后端时，PG 期间的新用户不会自动出现在 SQLite 的 users.db —— 需先运行本脚本回灌
（容器内 PG 方案下容器无远程 shell，线上回滚按 README「线上切换与回滚」执行；本脚本用于本地 / CI /
未来外部宿主 / 可离线访问 PG 的场景）。
"""
from __future__ import annotations

import argparse
import json
import os
import sqlite3
import sys
from datetime import datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

SH = ZoneInfo("Asia/Shanghai")

# --------------------------------------------------------------------------- schema (mirror auth/database.py)
SQLITE_DDL = """
CREATE TABLE IF NOT EXISTS users (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    username TEXT UNIQUE NOT NULL,
    email TEXT,
    password_hash TEXT NOT NULL,
    created_at TEXT NOT NULL,
    is_admin INTEGER DEFAULT 0,
    trial_used INTEGER DEFAULT 0,
    trial_started_at TEXT,
    is_active INTEGER DEFAULT 1
);
CREATE TABLE IF NOT EXISTS login_history (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL,
    login_time TEXT NOT NULL,
    ip_address TEXT,
    user_agent TEXT,
    FOREIGN KEY (user_id) REFERENCES users(id)
);
CREATE TABLE IF NOT EXISTS usage_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL,
    action TEXT NOT NULL,
    page TEXT,
    timestamp TEXT NOT NULL,
    details_json TEXT,
    FOREIGN KEY (user_id) REFERENCES users(id)
);
CREATE TABLE IF NOT EXISTS activation_codes (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    code TEXT UNIQUE NOT NULL,
    created_by INTEGER,
    is_used INTEGER DEFAULT 0,
    used_by INTEGER,
    used_at TEXT,
    created_at TEXT NOT NULL,
    note TEXT,
    FOREIGN KEY (created_by) REFERENCES users(id)
);
CREATE TABLE IF NOT EXISTS registration_attempts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ip_address TEXT NOT NULL,
    attempt_time TEXT NOT NULL
);
"""

# (table, columns in SQLite order, kinds) — 与 02_migrate.py 的 auth 表规格逐列一致
TABLES: tuple = (
    ("users", ("id", "username", "email", "password_hash", "created_at", "is_admin",
               "trial_used", "trial_started_at", "is_active"),
     ("i8", "text", "text", "text", "ts", "bool", "bool", "ts", "bool")),
    ("login_history", ("id", "user_id", "login_time", "ip_address", "user_agent"),
     ("i8", "i8", "ts", "text", "text")),
    ("usage_log", ("id", "user_id", "action", "page", "timestamp", "details_json"),
     ("i8", "i8", "text", "text", "ts", "json")),
    ("activation_codes", ("id", "code", "created_by", "is_used", "used_by", "used_at", "created_at", "note"),
     ("i8", "text", "i8", "bool", "i8", "ts", "ts", "text")),
    ("registration_attempts", ("id", "ip_address", "attempt_time"), ("i8", "text", "ts")),
)
TABLE_NAMES = tuple(t[0] for t in TABLES)
# 删除顺序：子表 -> 父表；插入顺序：父表 -> 子表（users 先于引用它的 login_history/usage_log/activation_codes）
DELETE_ORDER = ("registration_attempts", "usage_log", "login_history", "activation_codes", "users")
INSERT_ORDER = ("users", "activation_codes", "login_history", "usage_log", "registration_attempts")


# --------------------------------------------------------------------------- converters (PG -> SQLite)
def out_ts(v):
    """timestamptz -> Asia/Shanghai 本地串（整秒 'YYYY-MM-DD HH:MM:SS'；含微秒 'YYYY-MM-DDTHH:MM:SS.ffffff'）。"""
    if v is None:
        return None
    if v.tzinfo is None:                      # 正常不会发生（列为 timestamptz）；兜底按上海时区解释
        v = v.replace(tzinfo=SH)
    v = v.astimezone(SH)
    if v.microsecond == 0:
        return v.strftime("%Y-%m-%d %H:%M:%S")
    return v.strftime("%Y-%m-%dT%H:%M:%S.%f")


def out_bool(v):
    if v is None:
        return None
    return 1 if v else 0


def out_json(v):
    if v is None:
        return None
    return json.dumps(v, ensure_ascii=False, separators=(",", ":"))


def out_int(v):
    if v is None:
        return None
    return int(v)


def out_text(v):
    if v is None:
        return None
    return str(v)


OUT_CONV = {"i8": out_int, "text": out_text, "ts": out_ts, "bool": out_bool, "json": out_json}


def convert_rows(rows: list, kinds: tuple) -> list:
    convs = [OUT_CONV[k] for k in kinds]
    return [tuple(c(v) for c, v in zip(convs, row)) for row in rows]


# --------------------------------------------------------------------------- core
def _utc_stamp() -> str:
    return datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")


def backup_sqlite(src: Path) -> Path:
    """用 SQLite 在线 backup API 备份（含 WAL 中已提交帧），返回备份路径。"""
    dst = src.with_name(src.name + f".bak-{_utc_stamp()}")
    s = sqlite3.connect(f"file:{src.as_posix()}?mode=ro", uri=True)
    d = sqlite3.connect(dst)
    with d:
        s.backup(d)
    s.close()
    d.close()
    return dst


def fetch_pg(pg_dsn: str) -> dict:
    """从 PG auth schema 读五表（按 id 排序），返回 {table: [(...), ...]}（已转成 SQLite 值）。"""
    import psycopg
    from psycopg import sql as pgsql

    out: dict = {}
    with psycopg.connect(pg_dsn) as conn:
        for table, cols, kinds in TABLES:
            q = pgsql.SQL("SELECT {} FROM auth.{} ORDER BY id").format(
                pgsql.SQL(", ").join(pgsql.Identifier(c) for c in cols),
                pgsql.Identifier(table),
            )
            rows = [tuple(r) for r in conn.execute(q).fetchall()]
            out[table] = convert_rows(rows, kinds)
    return out


def ensure_schema(conn: sqlite3.Connection) -> None:
    conn.executescript(SQLITE_DDL)


def write_rows(conn: sqlite3.Connection, data: dict) -> None:
    """单事务覆盖写入五表并重置 sqlite_sequence（调用方须以 isolation_level=None 打开连接）。"""
    conn.execute("BEGIN IMMEDIATE")
    try:
        for t in DELETE_ORDER:
            conn.execute(f'DELETE FROM "{t}"')
        for t in INSERT_ORDER:
            cols = next(c for name, c, _ in TABLES if name == t)
            col_sql = ", ".join(f'"{c}"' for c in cols)
            ph = ", ".join("?" for _ in cols)
            conn.executemany(f'INSERT INTO "{t}" ({col_sql}) VALUES ({ph})', data.get(t, []))
        # AUTOINCREMENT 续号：重置到 max(id)（空表删掉序列行，下一次从 1 开始）
        for t in TABLE_NAMES:
            conn.execute("DELETE FROM sqlite_sequence WHERE name = ?", (t,))
            mx = conn.execute(f'SELECT COALESCE(MAX(id), 0) FROM "{t}"').fetchone()[0]
            if mx:
                conn.execute("INSERT INTO sqlite_sequence (name, seq) VALUES (?, ?)", (t, mx))
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise


def sqlite_counts(conn: sqlite3.Connection) -> dict:
    return {t: int(conn.execute(f'SELECT COUNT(*) FROM "{t}"').fetchone()[0]) for t in TABLE_NAMES}


def export_users(pg_dsn: str, users_db: Path, *, backup: bool = True) -> dict:
    """导出 PG auth 五表 -> SQLite users.db；返回摘要 dict（ok / tables / backup / users_db）。"""
    users_db = Path(users_db)
    bak = None
    if users_db.exists() and backup:
        bak = backup_sqlite(users_db)
    data = fetch_pg(pg_dsn)
    conn = sqlite3.connect(str(users_db), isolation_level=None)   # 显式事务（BEGIN IMMEDIATE/COMMIT）
    try:
        ensure_schema(conn)
        write_rows(conn, data)
        got = sqlite_counts(conn)
    finally:
        conn.close()
    expected = {t: len(data.get(t, [])) for t in TABLE_NAMES}
    ok = got == expected
    return {
        "ok": ok,
        "tables": {t: {"pg": expected[t], "sqlite": got[t]} for t in TABLE_NAMES},
        "users_db": str(users_db),
        "backup": str(bak) if bak else None,
        "exported_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
    }


def _redact(text: str, dsn: str) -> str:
    """从错误消息里抹掉 DSN 及其口令片段（错误消息可能回显连接串）。"""
    s = text.replace(dsn, "<dsn>") if dsn else text
    try:
        from urllib.parse import urlsplit
        pw = urlsplit(dsn).password
        if pw:
            s = s.replace(pw, "***")
    except Exception:
        pass
    return s


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--pg-dsn", default=os.environ.get("QI_PG_DSN", ""),
                    help="PostgreSQL DSN（qi_app 或管理员；默认取环境变量 QI_PG_DSN）")
    ap.add_argument("--users-db", type=Path,
                    default=Path(__file__).resolve().parents[2] / "streamlit_app" / "data" / "users.db",
                    help="目标 SQLite users.db（默认 streamlit_app/data/users.db）")
    ap.add_argument("--no-backup", action="store_true", help="不备份目标 users.db（默认先备份为 .bak-<UTC>）")
    args = ap.parse_args(argv)
    if not args.pg_dsn:
        print("[ERROR] 需要 --pg-dsn 或环境变量 QI_PG_DSN", file=sys.stderr)
        return 2
    try:
        rep = export_users(args.pg_dsn, args.users_db, backup=not args.no_backup)
    except Exception as e:  # noqa: BLE001 - CLI 兜底：只报类型与脱敏消息（DSN 含口令，不打印）
        print(f"[ERROR] {type(e).__name__}: {_redact(str(e), args.pg_dsn)}", file=sys.stderr)
        return 2
    print(json.dumps(rep, ensure_ascii=False))
    if not rep["ok"]:
        print("[ERROR] 行数复核不一致（见 tables）", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
