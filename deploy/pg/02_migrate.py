#!/usr/bin/env python3
"""
02_migrate.py — QuantInsight Pro: SQLite (qi_data.db + users.db) -> PostgreSQL one-shot migrator.

用法（先执行 01_schema.sql；连接串用超级用户或 qi_owner 成员）：
  python 02_migrate.py --qi "D:/path/qi_data.db" --users "D:/path/users.db" \
       --pg-admin-dsn "postgresql://postgres:<pw>@127.0.0.1:5432/qi" \
       [--manifest migrate_manifest.json]

设计要点
  * 输入先用 SQLite online backup API 从只读连接做快照（含 WAL 中已提交内容），记录 sha256，迁移可追溯
  * 显式逐列类型转换，不依赖任何类型推断：
      TEXT 'YYYY-MM-DD'            -> date
      三种 naive 时间戳            -> timestamptz，按 Asia/Shanghai 解释
      INTEGER 0/1                  -> boolean
      整数 REAL (volume)           -> bigint
      JSON 文本                    -> jsonb（日志类）/ json（展示型，保留键序）；'' -> NULL，非法 JSON 直接中止
      password_hash                -> 原样 text（bcrypt / sha256: 回退哈希都不动）
      其余 REAL                    -> double precision（IEEE754 binary64，与 SQLite REAL 逐位一致）
  * predictions_log 按 (model_id, asof_date, code) 去重，保留最小 id；组内 pred_20d 不一致则中止
  * 全部目标表在同一个事务内 DELETE(子表先) + COPY + 序列续号 + 行数校验；任何失败整体回滚；
    审计表 audit.audit_log 不在迁移范围内，绝不被清空
  * IDENTITY 序列从 sqlite_sequence 续号（不复用历史上被删除行的 id）；注意 setval 不参与事务回滚，
    迁移失败后序列只是“跳号”，无正确性影响
"""
from __future__ import annotations

import argparse
import hashlib
import json
import math
import re
import sqlite3
import struct
import sys
import tempfile
import time
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import psycopg
from psycopg import sql
from psycopg.types.json import Jsonb

SH = ZoneInfo("Asia/Shanghai")
TS_FORMATS = ("%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%S", "%Y-%m-%dT%H:%M:%S.%f")
DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
CODE_RE = re.compile(r"^\d{6}$")


# --------------------------------------------------------------------------- converters
def c_text(v):
    if v is None:
        return None
    if not isinstance(v, str):
        raise TypeError(f"text expected, got {type(v).__name__}: {v!r}")
    return v


def c_date(v):
    if v is None:
        return None
    if not (isinstance(v, str) and DATE_RE.match(v)):
        raise ValueError(f"bad date literal: {v!r}")
    return datetime.strptime(v, "%Y-%m-%d").date()


def c_ts(v):
    if v is None:
        return None
    for fmt in TS_FORMATS:
        try:
            return datetime.strptime(v, fmt).replace(tzinfo=SH)
        except ValueError:
            continue
    raise ValueError(f"bad timestamp literal: {v!r}")


def c_bool(v):
    if v is None:
        return None
    if v in (0, 1):
        return bool(v)
    raise ValueError(f"bad boolean (expect 0/1): {v!r}")


def c_i8(v):
    if v is None:
        return None
    f = float(v)
    if not f.is_integer():
        raise ValueError(f"non-integral value for bigint column: {v!r}")
    return int(f)


def c_f8(v):
    if v is None:
        return None
    f = float(v)
    if math.isnan(f):
        raise ValueError("NaN is not allowed (SQLite itself stores NaN as NULL)")
    return f


def c_json(v):
    if v is None or v == "":
        return None
    # NB: COPY uses the TEXT format, in which psycopg does NOT auto-adapt dict -> jsonb; wrap it explicitly.
    return Jsonb(json.loads(v))      # json.JSONDecodeError -> abort the whole migration


CONV = {"text": c_text, "date": c_date, "ts": c_ts, "bool": c_bool, "i8": c_i8, "f8": c_f8, "json": c_json}


# --------------------------------------------------------------------------- table spec
@dataclass(frozen=True)
class Table:
    src_db: str            # 'qi' | 'users' : which SQLite file holds the table
    src: str               # SQLite table name (== PG table name)
    schema: str
    cols: tuple            # ((column, kind), ...) in PG column order
    key: tuple             # ORDER BY key for deterministic output
    dedup: tuple = ()      # dedup key columns (keep min id)


_C = lambda *pairs: pairs  # noqa: E731  (readability helper)

TABLES: tuple[Table, ...] = (
    # ---- auth (users.db) : parents first because of FKs
    Table("users", "users", "auth", _C(("id", "i8"), ("username", "text"), ("email", "text"),
                                       ("password_hash", "text"), ("created_at", "ts"), ("is_admin", "bool"),
                                       ("trial_used", "bool"), ("trial_started_at", "ts"), ("is_active", "bool")), ("id",)),
    Table("users", "login_history", "auth", _C(("id", "i8"), ("user_id", "i8"), ("login_time", "ts"),
                                               ("ip_address", "text"), ("user_agent", "text")), ("id",)),
    Table("users", "usage_log", "auth", _C(("id", "i8"), ("user_id", "i8"), ("action", "text"), ("page", "text"),
                                           ("timestamp", "ts"), ("details_json", "json")), ("id",)),
    Table("users", "activation_codes", "auth", _C(("id", "i8"), ("code", "text"), ("created_by", "i8"),
                                                  ("is_used", "bool"), ("used_by", "i8"), ("used_at", "ts"),
                                                  ("created_at", "ts"), ("note", "text")), ("id",)),
    Table("users", "registration_attempts", "auth", _C(("id", "i8"), ("ip_address", "text"),
                                                       ("attempt_time", "ts")), ("id",)),
    # ---- qi_data (qi_data.db)
    # column order mirrors the SQLite physical order (open, close, high, low) so that SELECT * keeps its shape
    Table("qi", "stock_history", "qi_data", _C(("code", "text"), ("date", "date"), ("open", "f8"), ("close", "f8"),
                                               ("high", "f8"), ("low", "f8"), ("volume", "i8"), ("amount", "f8"),
                                               ("pct_change", "f8"), ("turnover", "f8")), ("code", "date")),
    Table("qi", "financials", "qi_data", _C(("code", "text"), ("period", "date"), ("metric_key", "text"),
                                            ("value", "f8"), ("unit", "text"), ("source", "text"),
                                            ("updated_at", "ts")), ("code", "period", "metric_key")),
    Table("qi", "predictions_log", "qi_data", _C(("id", "i8"), ("ts", "ts"), ("model_id", "text"), ("code", "text"),
                                                 ("asof_date", "date"), ("pred_20d", "f8")), ("id",),
          dedup=("model_id", "asof_date", "code")),
    Table("qi", "concept_board", "qi_data", _C(("id", "i8"), ("date", "date"), ("board_name", "text"),
                                               ("change_pct", "f8"), ("net_flow", "f8"), ("lead_stock", "text")), ("id",)),
    Table("qi", "data_meta", "qi_data", _C(("table_name", "text"), ("last_updated", "ts"), ("row_count", "i8"),
                                           ("source", "text")), ("table_name",)),
    Table("qi", "quality_log", "qi_data", _C(("id", "i8"), ("ts", "ts"), ("overall", "text"),
                                             ("details_json", "json")), ("id",)),
    Table("qi", "stock_profile", "qi_data", _C(("code", "text"), ("data_json", "json"), ("updated_at", "ts")), ("code",)),
    Table("qi", "stock_spot", "qi_data", _C(("code", "text"), ("name", "text"), ("latest_price", "f8"),
                                            ("change_pct", "f8"), ("pe_ttm", "f8"), ("pb", "f8"), ("total_mv", "f8"),
                                            ("turnover_rate", "f8"), ("amount", "f8"), ("change_pct_60d", "f8"),
                                            ("updated_at", "ts")), ("code",)),
    Table("qi", "sector_flow", "qi_data", _C(("id", "i8"), ("date", "date"), ("sector_name", "text"),
                                             ("change_pct", "f8"), ("net_flow", "f8"), ("lead_stock", "text")), ("id",)),
    Table("qi", "macro_indices", "qi_data", _C(("id", "i8"), ("date", "date"), ("indicator_name", "text"),
                                               ("value", "f8")), ("id",)),
    Table("qi", "fund_flow", "qi_data", _C(("date", "date"), ("main_flow", "f8"), ("retail_flow", "f8"),
                                           ("north_flow", "f8")), ("date",)),
    Table("qi", "margin_trading", "qi_data", _C(("date", "date"), ("buy_amount", "f8"), ("sell_amount", "f8"),
                                                ("balance", "f8")), ("date",)),
    Table("qi", "northbound_flow", "qi_data", _C(("date", "date"), ("net_flow", "f8"), ("sh_flow", "f8"),
                                                 ("sz_flow", "f8")), ("date",)),
    Table("qi", "market_breadth", "qi_data", _C(("date", "date"), ("limit_up", "i8"), ("limit_down", "i8"),
                                                ("up_count", "i8"), ("down_count", "i8"), ("flat_count", "i8"),
                                                ("total", "i8")), ("date",)),
    Table("qi", "macro_snapshot", "qi_data", _C(("date", "date"), ("data_json", "json"), ("updated_at", "ts")), ("date",)),
)

# extra domain checks (fail fast, mirror the CHECK constraints in 01_schema.sql)
DOMAIN_CHECKS = {
    "overall": ("quality_log", lambda v: v in ("PASS", "WARN", "FAIL")),
}


# --------------------------------------------------------------------------- helpers
def sha256_of(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def snapshot(src: Path, workdir: Path) -> tuple[Path, str]:
    """Consistent read-only copy of a (possibly WAL-mode) SQLite file, via the online backup API."""
    dst = workdir / src.name
    s = sqlite3.connect(f"file:{src.as_posix()}?mode=ro", uri=True)
    d = sqlite3.connect(dst)
    with d:
        s.backup(d)                     # includes committed frames still sitting in the -wal file
    s.close()
    d.close()
    return dst, sha256_of(dst)


def load_table(con: sqlite3.Connection, t: Table) -> list[tuple]:
    actual = [r[1] for r in con.execute(f'PRAGMA table_info("{t.src}")')]
    expected = [c for c, _ in t.cols]
    if set(actual) != set(expected):
        raise SystemExit(f"[ABORT] schema drift on {t.src}: sqlite={actual} spec={expected}")
    if actual != expected:
        print(f"[warn] {t.src}: SQLite column order {actual} differs from spec {expected} (spec order is used)")
    cols_sql = ", ".join(f'"{c}"' for c in expected)
    order_sql = ", ".join(f'"{c}"' for c in t.key)
    rows = []
    for raw in con.execute(f'SELECT {cols_sql} FROM "{t.src}" ORDER BY {order_sql}'):
        out = []
        for (name, kind), v in zip(t.cols, raw):
            v = CONV[kind](v)
            if name == "code" and v is not None and not CODE_RE.match(v):
                raise ValueError(f"{t.src}.{name}: not a 6-digit code: {v!r}")
            if name in DOMAIN_CHECKS and v is not None and not DOMAIN_CHECKS[name][1](v):
                raise ValueError(f"{t.src}.{name}: value outside allowed domain: {v!r}")
            out.append(v)
        rows.append(tuple(out))
    return rows


def dedup_predictions(rows: list[tuple], t: Table) -> tuple[list[tuple], int]:
    """Keep the row with the smallest id per (model_id, asof_date, code). Abort if pred_20d differs inside a group."""
    names = [c for c, _ in t.cols]
    ki = [names.index(c) for c in t.dedup]
    ii, vi = names.index("id"), names.index("pred_20d")
    keep: dict[tuple, tuple] = {}
    for r in rows:
        k = tuple(r[i] for i in ki)
        if k not in keep:
            keep[k] = r
            continue
        old = keep[k]
        same = (old[vi] is None and r[vi] is None) or (
            old[vi] is not None and r[vi] is not None
            and struct.pack(">d", old[vi]) == struct.pack(">d", r[vi]))
        if not same:
            raise SystemExit(f"[ABORT] {t.src}: conflicting duplicates for {k}: ids {old[ii]} vs {r[ii]}")
        if r[ii] < old[ii]:
            keep[k] = r
    deduped = sorted(keep.values(), key=lambda r: r[ii])
    return deduped, len(rows) - len(deduped)


# --------------------------------------------------------------------------- main
def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--qi", required=True, type=Path)
    ap.add_argument("--users", required=True, type=Path)
    ap.add_argument("--pg-admin-dsn", required=True)
    ap.add_argument("--manifest", type=Path, default=None)
    args = ap.parse_args()

    t0 = time.time()
    manifest: dict = {"started_at": datetime.now(SH).isoformat(), "sources": {}, "tables": {}}

    with tempfile.TemporaryDirectory(prefix="qi_migrate_") as tmp:
        tmpdir = Path(tmp)
        snaps = {}
        for key, p in (("qi", args.qi), ("users", args.users)):
            if not p.exists():
                raise SystemExit(f"[ABORT] source not found: {p}")
            snaps[key], digest = snapshot(p, tmpdir)
            manifest["sources"][key] = {"path": str(p), "snapshot_sha256": digest, "bytes": snaps[key].stat().st_size}
            print(f"[snap] {key}: {p.name} sha256={digest[:16]}... bytes={snaps[key].stat().st_size:,}")

        cons = {k: sqlite3.connect(f"file:{v.as_posix()}?mode=ro", uri=True) for k, v in snaps.items()}
        try:
            sqlite_seq = {k: dict(c.execute("SELECT name, seq FROM sqlite_sequence").fetchall()) for k, c in cons.items()}

            # 1) read + convert everything up front (any bad value aborts before touching PostgreSQL)
            data = {}
            for t in TABLES:
                rows = load_table(cons[t.src_db], t)
                dropped = 0
                if t.dedup:
                    rows, dropped = dedup_predictions(rows, t)
                data[t.src] = rows
                manifest["tables"][t.src] = {"src_rows": len(rows) + dropped, "dst_rows": len(rows),
                                             "dups_dropped": dropped}
                print(f"[load] {t.schema}.{t.src:<22s} rows={len(rows):>7,}  dropped_dups={dropped}")
        finally:
            # close before TemporaryDirectory cleanup (Windows cannot delete open files)
            for c in cons.values():
                c.close()

        # 2) one transaction: DELETE (child tables first) + COPY + identity re-seed + count check
        with psycopg.connect(args.pg_admin_dsn) as pg:
            pg.execute("SET ROLE qi_owner")
            # Re-runnable: wipe targets in one transaction. DELETE (children first) instead of TRUNCATE, so that
            # audit.audit_log — which references auth.users with ON DELETE RESTRICT — is never touched. If the target
            # already carries audit history, the DELETE on auth.users fails with an FK violation: intended.
            for t in reversed(TABLES):
                pg.execute(sql.SQL("DELETE FROM {}.{}").format(
                    sql.Identifier(t.schema), sql.Identifier(t.src)))

            for t in TABLES:
                rows = data[t.src]
                stmt = sql.SQL("COPY {}.{} ({}) FROM STDIN").format(
                    sql.Identifier(t.schema), sql.Identifier(t.src),
                    sql.SQL(", ").join(sql.Identifier(c) for c, _ in t.cols))
                with pg.cursor() as cur, cur.copy(stmt) as copy:
                    for r in rows:
                        copy.write_row(r)

                names = [c for c, _ in t.cols]
                if "id" in names:
                    seq = pg.execute("SELECT pg_get_serial_sequence(%s, 'id')", (f"{t.schema}.{t.src}",)).fetchone()[0]
                    max_id = max((r[names.index("id")] for r in rows), default=0)
                    nxt = max(sqlite_seq[t.src_db].get(t.src, 0), max_id)
                    if nxt > 0:
                        pg.execute("SELECT setval(%s, %s, true)", (seq, nxt))
                    else:
                        pg.execute("SELECT setval(%s, 1, false)", (seq,))
                    manifest["tables"][t.src]["identity_next"] = nxt + 1

                n = pg.execute(sql.SQL("SELECT count(*) FROM {}.{}").format(
                    sql.Identifier(t.schema), sql.Identifier(t.src))).fetchone()[0]
                if n != len(rows):
                    raise SystemExit(f"[ABORT] row count mismatch after COPY: {t.schema}.{t.src} pg={n} expected={len(rows)}")
            pg.commit()                                   # everything or nothing
            pg.execute("ANALYZE")                         # outside the transaction; whole database

    manifest["finished_at"] = datetime.now(SH).isoformat()
    manifest["elapsed_s"] = round(time.time() - t0, 2)
    total = sum(v["dst_rows"] for v in manifest["tables"].values())
    manifest["total_rows"] = total
    if args.manifest:
        args.manifest.write_text(json.dumps(manifest, indent=2, ensure_ascii=False), encoding="utf-8")
    print(f"[done] {total:,} rows in {manifest['elapsed_s']}s. Next: 03_verify.sql + 04_reconcile.py")
    return 0


if __name__ == "__main__":
    sys.exit(main())
