#!/usr/bin/env python3
"""
04_reconcile.py — SQLite ↔ PostgreSQL 逐表 / 逐行 / 逐位对账（迁移验收门禁，exit 0 才算通过）

用法：
  python 04_reconcile.py --qi "D:/path/qi_data.db" --users "D:/path/users.db" \
         --pg-admin-dsn "postgresql://postgres:<pw>@127.0.0.1:5432/qi"

判定内容
  1. 行数一致（predictions_log 以去重后的行数为基准，去重规则与 02_migrate.py 共用同一份代码）
  2. 每行每列一致：float64 按 IEEE754 二进制位比较（struct '>d'），NULL 与 NULL 相等，其余按 Python 相等；
     timestamptz 比较的是同一时刻；jsonb 与源 JSON 文本 json.loads 后按对象比较
  3. 每表内容哈希（规范化行序列化后的 sha256）两侧一致 —— 可直接抄进验收记录
  4. 逐列 count / nulls / min / max / sum 在两侧的规范化行上分别计算，要求逐位一致（同一顺序求和）
  5. 金标接地值：两侧各用原生 SQL 取值；存储位按位相等 且 2dp 渲染串等于金标字符串（两层锁定）
"""
from __future__ import annotations

import argparse
import hashlib
import importlib.util
import json
import sqlite3
import struct
import sys
import tempfile
from dataclasses import dataclass
from datetime import date, datetime
from pathlib import Path

import psycopg
from psycopg import sql
from psycopg.types.json import Jsonb


def load_spec():
    path = Path(__file__).with_name("02_migrate.py")
    spec = importlib.util.spec_from_file_location("qi_migrate", path)
    mod = importlib.util.module_from_spec(spec)
    sys.modules["qi_migrate"] = mod            # must be registered before exec_module (dataclasses)
    spec.loader.exec_module(mod)
    return mod


M = load_spec()

# (pg_schema, table, WHERE (valid on both backends), column, expected 2-dp rendering)
# 注意：源库里存的不是精确的 174144069958.25，而是 float64 174144069958.24997；金标里的 ".25" 是
# f"{v:,.2f}" 的渲染结果。所以接地值要同时锁两层：存储位（两侧按位相等）+ 渲染串（与金标字符串相等）。
GOLDEN = [
    ("qi_data", "financials", "code = '600519' AND period = '2024-12-31' AND metric_key = 'revenue'",
     "value", "174,144,069,958.25"),     # 茅台 2024 营收接地值（来自 601 题金标）
]


# ----------------------------------------------------------------------------- comparison
def bits(v) -> bytes:
    return struct.pack(">d", v)


def same(a, b) -> bool:
    a = a.obj if isinstance(a, Jsonb) else a
    b = b.obj if isinstance(b, Jsonb) else b
    if a is None or b is None:
        return a is None and b is None
    if isinstance(a, float) or isinstance(b, float):
        return isinstance(a, float) and isinstance(b, float) and bits(a) == bits(b)
    return a == b


def norm(v):
    """Normalise one value for hashing / aggregation (both sides go through this)."""
    if isinstance(v, Jsonb):
        v = v.obj
    if isinstance(v, datetime):
        return v.isoformat()
    if isinstance(v, date):
        return v.isoformat()
    if isinstance(v, (dict, list)):
        return json.dumps(v, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return v


def cell_repr(v) -> str:
    v = norm(v)
    if v is None:
        return "N"
    if isinstance(v, float):
        return bits(v).hex()                  # bit-exact textual form of a float64
    return f"{type(v).__name__}:{v}"


@dataclass
class Agg:
    n: int = 0
    nulls: int = 0
    mn: object = None
    mx: object = None
    total: object = None          # numeric sum (bool: number of True)

    def add(self, v):
        self.n += 1
        if v is None:
            self.nulls += 1
            return
        k = norm(v)
        if isinstance(k, float):
            self.total = k if self.total is None else self.total + k
        elif isinstance(k, bool):
            self.total = int(k) if self.total is None else self.total + int(k)
        elif isinstance(k, int):
            self.total = k if self.total is None else self.total + k
        if not isinstance(k, (dict, list)):    # min/max are meaningless for JSON documents
            try:
                if self.mn is None or k < self.mn:
                    self.mn = k
                if self.mx is None or k > self.mx:
                    self.mx = k
            except TypeError:
                pass

    def same_as(self, other: "Agg") -> bool:
        return (self.n == other.n and self.nulls == other.nulls and same(self.mn, other.mn)
                and same(self.mx, other.mx) and same(self.total, other.total))


def compare_table(name: str, cols: list[str], kinds: list[str], src_rows: list[tuple], pg_rows: list[tuple],
                  report: dict, show: int) -> bool:
    ok = len(src_rows) == len(pg_rows)
    report["rows_src"], report["rows_pg"] = len(src_rows), len(pg_rows)
    if not ok:
        report["status"] = "ROWCOUNT"
        return False

    agg_src = [Agg() for _ in cols]
    agg_pg = [Agg() for _ in cols]
    h_src, h_pg = hashlib.sha256(), hashlib.sha256()
    mism = 0
    examples = []
    for rs, rp in zip(src_rows, pg_rows):
        h_src.update(("\x1f".join(cell_repr(v) for v in rs) + "\x1e").encode("utf-8"))
        h_pg.update(("\x1f".join(cell_repr(v) for v in rp) + "\x1e").encode("utf-8"))
        for i, (a, b) in enumerate(zip(rs, rp)):
            agg_src[i].add(a)
            agg_pg[i].add(b)
            if not same(a, b):
                mism += 1
                if len(examples) < show:
                    examples.append((cols[i], rs[0], a, b))
    report["cell_mismatches"] = mism
    report["sha256_src"], report["sha256_pg"] = h_src.hexdigest(), h_pg.hexdigest()
    report["examples"] = examples
    if mism:
        report["status"] = "CELLS"
        return False
    bad = [cols[i] for i in range(len(cols)) if not agg_src[i].same_as(agg_pg[i])]
    report["agg_mismatch_cols"] = bad
    report["status"] = "OK" if not bad else "AGG"
    return not bad


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--qi", required=True, type=Path)
    ap.add_argument("--users", required=True, type=Path)
    ap.add_argument("--pg-admin-dsn", required=True)
    ap.add_argument("--show", type=int, default=5, help="how many mismatch examples to print per table")
    args = ap.parse_args()

    all_ok = True
    print(f"{'table':<28s}{'rows_src':>9s}{'rows_pg':>9s} {'mism':>5s}  {'sha256(src)[:16]':<17s}{'sha256(pg)[:16]':<17s}status")
    with tempfile.TemporaryDirectory(prefix="qi_reconcile_") as tmp, \
            psycopg.connect(args.pg_admin_dsn) as pg:
        for t in M.TABLES:
            snap = Path(tmp) / f"{t.src_db}_{t.src}.db"
            s = sqlite3.connect(f"file:{args.qi if t.src_db == 'qi' else args.users}".replace("\\", "/") + "?mode=ro", uri=True)
            d = sqlite3.connect(snap)
            with d:
                s.backup(d)
            s.close()
            d.row_factory = None
            src_rows = M.load_table(d, t)
            if t.dedup:
                src_rows, _ = M.dedup_predictions(src_rows, t)
            d.close()

            cols = [c for c, _ in t.cols]
            kinds = [k for _, k in t.cols]
            q = pg.execute(sql.SQL("SELECT {} FROM {}.{} ORDER BY {}").format(
                sql.SQL(", ").join(sql.Identifier(c) for c in cols),
                sql.Identifier(t.schema), sql.Identifier(t.src),
                sql.SQL(", ").join(sql.Identifier(c) for c in t.key))).fetchall()
            pg_rows = [tuple(r) for r in q]

            report: dict = {}
            ok = compare_table(f"{t.schema}.{t.src}", cols, kinds, src_rows, pg_rows, report, args.show)
            all_ok &= ok
            print(f"{t.schema + '.' + t.src:<28s}{report['rows_src']:>9,}{report['rows_pg']:>9,} "
                  f"{report.get('cell_mismatches', 0):>5}  {report.get('sha256_src', '-')[:16]:<17s}"
                  f"{report.get('sha256_pg', '-')[:16]:<17s}{report['status']}")
            for col, key, a, b in report.get("examples", []):
                print(f"    e.g. key={key!r} col={col}: sqlite={a!r} pg={b!r}")
            if report.get("agg_mismatch_cols"):
                print(f"    aggregate mismatch columns: {report['agg_mismatch_cols']}")

        # ---- golden grounding values -----------------------------------------------------
        print("\n[golden] 601-题金标接地值：两侧原生 SQL 取值；判定 = 存储位按位相等 且 2dp 渲染串等于金标")
        for schema, table, where, col, expected_text in GOLDEN:
            got = pg.execute(sql.SQL("SELECT {} FROM {}.{} WHERE {}").format(
                sql.Identifier(col), sql.Identifier(schema), sql.Identifier(table), sql.SQL(where))).fetchone()
            gp = got[0] if got else None
            qi = sqlite3.connect(f"file:{args.qi.as_posix()}?mode=ro", uri=True)
            gs = qi.execute(f'SELECT "{col}" FROM "{table}" WHERE {where}').fetchone()
            qi.close()
            gs = gs[0] if gs else None
            ok = (same(gs, gp) and isinstance(gs, float) and f"{gs:,.2f}" == expected_text
                  and isinstance(gp, float) and f"{gp:,.2f}" == expected_text)
            all_ok &= ok
            print(f"  {schema}.{table}.{col:<5s} sqlite={gs!r} pg={gp!r} render(pg)={f'{gp:,.2f}' if isinstance(gp, float) else None} "
                  f"expected={expected_text} -> {'OK' if ok else 'MISMATCH'}")

    print("\nRESULT:", "PASS — all tables bit-identical" if all_ok else "FAIL — see above")
    return 0 if all_ok else 1


if __name__ == "__main__":
    sys.exit(main())
