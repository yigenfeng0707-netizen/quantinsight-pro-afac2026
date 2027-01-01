#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""bench_copy.py — QuantInsight Pro · stock_history 全表读入 pandas 的路径基准（QI-DL-021 / Spec §7.5）

目的：把 SQLite 全表扫 → pandas 的瓶颈（sqlite3 逐值物化，19.4 万行本机 ~2s）与三条 PG 读路径放在
**同一进程、同一机器、同一 pandas** 下对比，给 P1-local「读侧怎么取数」提供实测依据：

  路径                          说明
  ----------------------------  ---------------------------------------------------------------
  sqlite_read_sql               pd.read_sql(SOURCE_QUERY, 只读 sqlite3 连接)——渲染路径原用（QI-DL-023 前）
  parquet_read                  pyarrow 直读 stock_history.parquet——QI-DL-023 已落地的缓存
  pg_fetchall_dataframe         psycopg3 游标 fetchall → DataFrame（逐行物化，等价 pd.read_sql 的内核）
  pg_copy_csv_read_csv          COPY … TO STDOUT (FORMAT csv) → pd.read_csv(float_precision="round_trip")
  pg_copy_binary_numpy          COPY … TO STDOUT (FORMAT BINARY) → numpy 结构化 dtype 一次 frombuffer
                                （服务端 + 传输 / 客户端解析分别计时）

正确性：每条路径的结果都与 sqlite_read_sql 做 ``assert_frame_equal(check_dtype=True, check_exact=True)``——
任何一条路径数值不逐位一致即以非零退出，基准结果不输出。
唯一允许的差异（比较前按 QI-DL-034 legacy-shape shim 还原）：PG schema 把 ``volume`` 建为 bigint
（01_schema.sql → ``volume.astype("float64")``）；psycopg 把 ``date`` 返回 ``datetime.date``（→ ``date.astype(str)``）。

COPY binary 的定长解析只对**本表形状**成立（text 长 6 + date + 7×float8 + 1×int8，无 NULL）；
脚本会核对首行各字段长度与「数据段字节数 == 行长 × 行数」，任一不符即退回逐行解析并标注
``binary_stride_uniform=false``，不静默给错数。

用法（本地 compose 之外另起一个实例即可，不依赖 ci_run.sh）：
  python deploy/pg/bench_copy.py --qi streamlit_app/data/qi_data.db \
      --pg-admin-dsn postgresql://postgres:<pw>@127.0.0.1:5434/qi \
      [--parquet streamlit_app/data/cache/stock_history.parquet] [--repeat 7] [--json out.json]
依赖：psycopg[binary]、numpy、pandas、pyarrow（--parquet 时）。
"""

from __future__ import annotations

import argparse
import io
import json
import math
import platform
import sqlite3
import statistics
import sys
import time
from pathlib import Path

import numpy as np
import pandas as pd
import psycopg
from pandas.testing import assert_frame_equal

TABLE = "qi_data.stock_history"
COLUMNS = ["code", "date", "open", "close", "high", "low", "volume", "amount", "pct_change", "turnover"]
SOURCE_QUERY = f"SELECT {', '.join(COLUMNS)} FROM {TABLE} ORDER BY code, date"
SQLITE_QUERY = SOURCE_QUERY.replace("qi_data.", "")

# PG binary COPY：网络字节序；头 11 字节签名 + 4 字节 flags + 4 字节扩展长度；尾 int16(-1)
PGCOPY_HEADER_LEN = 19
PGCOPY_TRAILER = b"\xff\xff"
PG_EPOCH_DAYS = np.datetime64("2000-01-01")


def _pct(values: list[float], q: float) -> float:
    """最近秩百分位（样本少时比线性插值更直观）。"""
    s = sorted(values)
    k = max(0, min(len(s) - 1, math.ceil(q * len(s)) - 1))
    return s[k]


def _timed(fn, repeat: int, label: str, results: dict, expected: pd.DataFrame | None, *,
           normalize=None, extra: dict | None = None) -> pd.DataFrame:
    """预热 1 次 + 计时 repeat 次；核对与 expected 逐位一致；写 results[label]。返回最后一次的帧。"""
    frames: list[pd.DataFrame] = []
    samples: list[float] = []
    parts: dict[str, list[float]] = {}
    for i in range(repeat + 1):
        t0 = time.perf_counter()
        df, part_times = fn() if _returns_parts(fn) else (fn(), None)
        dt = (time.perf_counter() - t0) * 1000.0
        if i == 0:
            continue  # 预热不计
        samples.append(dt)
        frames.append(df)
        if part_times:
            for k, v in part_times.items():
                parts.setdefault(k, []).append(v)
    df = frames[-1]
    if normalize is not None:
        df = normalize(df)
        frames = [normalize(f) for f in frames]
    if expected is not None:
        for f in frames:
            assert_frame_equal(f, expected, check_dtype=True, check_exact=True)
    rec = {"rows": int(len(df)), "cols": int(len(df.columns)),
           "median_ms": round(statistics.median(samples), 1),
           "p95_ms": round(_pct(samples, 0.95), 1),
           "min_ms": round(min(samples), 1), "n": len(samples),
           "bit_exact_vs_sqlite": expected is not None}
    for k, v in parts.items():
        rec[f"{k}_median_ms"] = round(statistics.median(v), 1)
    if extra:
        rec.update(extra)
    results[label] = rec
    return df


_RETURNS_PARTS: set[str] = set()


def _returns_parts(fn) -> bool:
    return getattr(fn, "returns_parts", False)


def _mark_parts(fn):
    fn.returns_parts = True
    return fn


# ----------------------------------------------------------------------------
# 路径实现
# ----------------------------------------------------------------------------

def read_sqlite(db_path: Path) -> pd.DataFrame:
    conn = sqlite3.connect(db_path.resolve().as_uri() + "?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    try:
        return pd.read_sql(SQLITE_QUERY, conn)
    finally:
        conn.close()


def read_parquet(path: Path) -> pd.DataFrame:
    import pyarrow.parquet as pq
    df = pq.read_table(path).to_pandas()
    return df.reset_index(drop=True) if not isinstance(df.index, pd.RangeIndex) else df


def pg_fetchall_dataframe(conn) -> pd.DataFrame:
    with conn.cursor() as cur:
        cur.execute(SOURCE_QUERY)
        rows = cur.fetchall()
        cols = [d.name for d in cur.description]
    return pd.DataFrame(rows, columns=cols)


def pg_copy_csv(conn) -> pd.DataFrame:
    buf = io.BytesIO()
    with conn.cursor() as cur, cur.copy(f"COPY ({SOURCE_QUERY}) TO STDOUT (FORMAT csv)") as cp:
        for data in cp:
            buf.write(data)
    buf.seek(0)
    # code 必须按字符串读（保留前导零）；float 用 round_trip 解析器才能逐位还原 float8 文本
    df = pd.read_csv(buf, dtype={"code": str}, float_precision="round_trip")
    return df[COLUMNS]


# --- COPY binary：定长结构化解析 ------------------------------------------------

def _binary_layout(first_row: memoryview) -> dict:
    """解析首行：返回各字段 (长度, 类型)；用于构造定长 dtype 与行长。"""
    pos = 0
    nfields = int.from_bytes(first_row[pos:pos + 2], "big"); pos += 2
    fields = []
    for _ in range(nfields):
        ln = int.from_bytes(first_row[pos:pos + 4], "big", signed=True); pos += 4
        fields.append(ln)
        if ln >= 0:
            pos += ln
    return {"nfields": nfields, "lengths": fields, "stride": pos}


_FIXED_TYPES = {4: ">f4", 8: ">f8"}
# format_type() 的展示名 → 内部类型名
_PG_TYPE_ALIASES = {"double precision": "float8", "real": "float4", "bigint": "int8", "integer": "int4",
                    "smallint": "int2", "character varying": "varchar", "character": "bpchar"}


def norm_pg_type(t: str) -> str:
    """``format_type`` 展示名归一（如 ``double precision`` → ``float8``；``character varying(20)`` → ``varchar``）。"""
    t = t.split("(")[0].strip().lower()
    return _PG_TYPE_ALIASES.get(t, t)


def _structured_dtype(lengths: list[int], pg_types: list[str]) -> np.dtype:
    """按首行字段长度构造 (int32 len, payload) 交错的定长 dtype；行长固定 ⇒ 可一次 frombuffer。"""
    fields = [("n", ">i2")]
    for i, ln in enumerate(lengths):
        if ln < 0:
            raise ValueError("首行含 NULL，不能定长解析")
        col = COLUMNS[i]
        if pg_types[i] in ("text", "bpchar", "varchar"):
            payload = f"S{ln}"
        elif pg_types[i] == "date":
            payload = ">i4"
        elif pg_types[i] in ("float4", "float8"):
            payload = _FIXED_TYPES[ln]
        elif pg_types[i] in ("int2", "int4", "int8"):
            payload = {2: ">i2", 4: ">i4", 8: ">i8"}[ln]
        else:
            raise ValueError(f"未覆盖的 PG 类型 {pg_types[i]}（列 {col}）")
        fields.append((f"l_{col}", ">i4"))
        fields.append((col, payload))
    return np.dtype(fields)


def parse_copy_binary(buf: bytes, nrows: int, pg_types: list[str]) -> tuple[pd.DataFrame, bool]:
    """返回 (DataFrame, 是否走了定长快路径)。"""
    body = memoryview(buf)[PGCOPY_HEADER_LEN:len(buf) - len(PGCOPY_TRAILER)]
    layout = _binary_layout(body[:4096])   # 首行 116 字节；切宽些以防别的表字段更多
    assert layout["nfields"] == len(COLUMNS), layout
    if layout["stride"] * nrows == len(body):
        dt = _structured_dtype(layout["lengths"], pg_types)
        assert dt.itemsize == layout["stride"], (dt.itemsize, layout["stride"])
        arr = np.frombuffer(buf, dtype=dt, count=nrows, offset=PGCOPY_HEADER_LEN)
        data = {}
        for i, col in enumerate(COLUMNS):
            a = arr[col]
            if pg_types[i] in ("text", "bpchar", "varchar"):
                data[col] = a.astype("U") if a.dtype.kind == "S" else a
            elif pg_types[i] == "date":
                data[col] = (PG_EPOCH_DAYS + a.astype("timedelta64[D]")).astype("datetime64[D]").astype("U10")
            else:
                data[col] = a.astype(a.dtype.newbyteorder("="))   # 转本机字节序
        return pd.DataFrame(data, columns=COLUMNS), True
    # 慢路径：逐行解析（有 NULL / 变长文本时），保证正确
    rows, pos = [], 0
    mv = body
    for _ in range(nrows):
        pos += 2
        row = []
        for i in range(len(COLUMNS)):
            ln = int.from_bytes(mv[pos:pos + 4], "big", signed=True); pos += 4
            if ln < 0:
                row.append(None)
                continue
            raw = bytes(mv[pos:pos + ln]); pos += ln
            t = pg_types[i]
            if t == "date":
                row.append(str((PG_EPOCH_DAYS + np.timedelta64(int.from_bytes(raw, "big", signed=True), "D")).astype("datetime64[D]")))
            elif t in ("float4", "float8"):
                row.append(np.frombuffer(raw, dtype=">f8" if ln == 8 else ">f4")[0])
            elif t in ("int2", "int4", "int8"):
                row.append(int.from_bytes(raw, "big", signed=True))
            else:
                row.append(raw.decode())
        rows.append(row)
    return pd.DataFrame(rows, columns=COLUMNS), False


def make_pg_copy_binary(conn, pg_types: list[str], nrows: int, state: dict):
    @_mark_parts
    def _fn():
        buf = io.BytesIO()
        t0 = time.perf_counter()
        with conn.cursor() as cur, cur.copy(f"COPY ({SOURCE_QUERY}) TO STDOUT (FORMAT BINARY)") as cp:
            for data in cp:
                buf.write(data)
        raw = buf.getvalue()
        t1 = time.perf_counter()
        df, uniform = parse_copy_binary(raw, nrows, pg_types)
        t2 = time.perf_counter()
        state["bytes"] = len(raw)
        state["uniform"] = uniform
        return df, {"server_transfer": (t1 - t0) * 1000.0, "parse": (t2 - t1) * 1000.0}
    return _fn


def make_pg_copy_csv(conn, state: dict):
    @_mark_parts
    def _fn():
        buf = io.BytesIO()
        t0 = time.perf_counter()
        with conn.cursor() as cur, cur.copy(f"COPY ({SOURCE_QUERY}) TO STDOUT (FORMAT csv)") as cp:
            for data in cp:
                buf.write(data)
        raw = buf.getvalue()
        t1 = time.perf_counter()
        buf.seek(0)
        df = pd.read_csv(buf, header=None, names=COLUMNS, dtype={"code": str},
                         float_precision="round_trip")
        t2 = time.perf_counter()
        state["bytes"] = len(raw)
        return df, {"server_transfer": (t1 - t0) * 1000.0, "parse": (t2 - t1) * 1000.0}
    return _fn


def legacy_shape(df: pd.DataFrame) -> pd.DataFrame:
    """QI-DL-034 legacy-shape shim：PG 的 ``date`` 列 psycopg 返回 ``datetime.date``（SQLite 为 TEXT）、
    ``volume`` 在 PG schema 为 bigint（SQLite 为 REAL）——比较前还原为 str / float64。"""
    df = df.copy()
    if not all(isinstance(v, str) for v in df["date"].head(1)):
        df["date"] = df["date"].astype(str)
    df["volume"] = df["volume"].astype("float64")
    return df


# ----------------------------------------------------------------------------
# main
# ----------------------------------------------------------------------------

def main() -> int:
    if hasattr(sys.stdout, "reconfigure"):   # Windows 控制台 / 管道默认可能是 GBK；-I 模式下 PYTHONUTF8 不生效
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--qi", required=True, type=Path, help="源 SQLite 库（只读打开）")
    ap.add_argument("--pg-admin-dsn", required=True)
    ap.add_argument("--parquet", type=Path, default=None, help="stock_history.parquet（缺省不测）")
    ap.add_argument("--repeat", type=int, default=7)
    ap.add_argument("--json", type=Path, default=None, help="结果另存 JSON")
    args = ap.parse_args()

    results: dict = {"env": {
        "python": platform.python_version(), "pandas": pd.__version__, "numpy": np.__version__,
        "psycopg": psycopg.__version__, "platform": platform.platform(),
    }}
    print(f"env: {results['env']}")

    base = _timed(lambda: read_sqlite(args.qi), args.repeat, "sqlite_read_sql", results, None)
    print(f"sqlite_read_sql: {len(base)} rows × {len(base.columns)} cols  median {results['sqlite_read_sql']['median_ms']} ms")

    if args.parquet and args.parquet.exists():
        _timed(lambda: read_parquet(args.parquet), args.repeat, "parquet_read", results, base,
               extra={"bytes": args.parquet.stat().st_size})
        print(f"parquet_read: median {results['parquet_read']['median_ms']} ms")

    with psycopg.connect(args.pg_admin_dsn, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute(f"SELECT count(*) FROM {TABLE}")
            nrows = cur.fetchone()[0]
            cur.execute("""SELECT a.attname, format_type(a.atttypid, a.atttypmod)
                           FROM pg_attribute a JOIN pg_class c ON c.oid = a.attrelid
                           JOIN pg_namespace n ON n.oid = c.relnamespace
                           WHERE n.nspname = 'qi_data' AND c.relname = 'stock_history'
                             AND a.attnum > 0 AND NOT a.attisdropped ORDER BY a.attnum""")
            typ = dict(cur.fetchall())
            pg_types = [norm_pg_type(typ[c]) for c in COLUMNS]
            cur.execute(f"ANALYZE {TABLE}")
        assert nrows == len(base), (nrows, len(base))
        results["pg_types"] = dict(zip(COLUMNS, pg_types))

        _timed(lambda: pg_fetchall_dataframe(conn), args.repeat, "pg_fetchall_dataframe", results, base,
               normalize=legacy_shape)
        print(f"pg_fetchall_dataframe: median {results['pg_fetchall_dataframe']['median_ms']} ms")

        csv_state: dict = {}
        _timed(make_pg_copy_csv(conn, csv_state), args.repeat, "pg_copy_csv_read_csv", results, base,
               normalize=legacy_shape)
        results["pg_copy_csv_read_csv"]["wire_bytes"] = csv_state.get("bytes")   # 跑完才能拿到，故在计时后补
        print(f"pg_copy_csv_read_csv: median {results['pg_copy_csv_read_csv']['median_ms']} ms")

        bin_state: dict = {}
        _timed(make_pg_copy_binary(conn, pg_types, nrows, bin_state), args.repeat, "pg_copy_binary_numpy", results, base,
               normalize=legacy_shape)
        results["pg_copy_binary_numpy"].update(wire_bytes=bin_state.get("bytes"),   # 同上
                                              binary_stride_uniform=bin_state.get("uniform"))
        print(f"pg_copy_binary_numpy: median {results['pg_copy_binary_numpy']['median_ms']} ms "
              f"(stride_uniform={bin_state.get('uniform')})")

    # 汇总表
    print()
    print(f"| 路径 | 中位 ms | P95 ms | 最小 ms | 字节 | 逐位一致 |")
    print("|---|---|---|---|---|---|")
    for k, v in results.items():
        if k in ("env", "pg_types"):
            continue
        b = v.get("bytes") or v.get("wire_bytes")
        print(f"| {k} | {v['median_ms']} | {v['p95_ms']} | {v['min_ms']} | {b} | {'yes' if v['bit_exact_vs_sqlite'] else '基准'} |")
    if "pg_copy_binary_numpy" in results:
        r = results["pg_copy_binary_numpy"]
        print(f"\nCOPY binary 分段：服务端+传输 {r.get('server_transfer_median_ms')} ms，客户端解析 {r.get('parse_median_ms')} ms")
    print("\nALL PATHS BIT-EXACT vs SQLite (check_dtype=True, check_exact=True)")
    if args.json:
        args.json.write_text(json.dumps(results, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"→ {args.json}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
