# -*- coding: utf-8 -*-
"""G7 dtype 契约生成器（QI-DL-018，Phase 0 = sqlite 侧；pg 侧在 P1 追加）。

对 ``qi_data.db`` 的 15 张表逐表执行 ``pd.read_sql("SELECT * FROM <t>", conn)``（``mode=ro`` 只读连接，
不实例化 ``QIDataDB``——其 ``__init__`` 会建表 / 去重，属于写操作），把每列的 ``str(dtype)`` 写进
``tests/contracts/dtypes_<table>.json``，按 pandas ``major.minor`` 分键：

    {"table": "stock_history",
     "columns": ["code", "date", "..."],
     "index_type": "RangeIndex",
     "row_count_at_baseline": 194145,
     "pandas": {"3.0": {"code": "str", ...}, "3.1": {...}, "2.3": {...}}}

规则：
  * 只更新**当前解释器所跑的 pandas 版本**对应的键，其它版本的键原样保留（基线由多个解释器分别生成）。
  * ``row_count_at_baseline`` 仅是元数据（数据刷新会改变行数，测试从不对其断言）。
  * 输出确定性：顶层键顺序固定、版本键按数值排序、``ensure_ascii=False``、``indent=2``、LF、末尾换行。
  * 任意能 import pandas 的解释器都可运行（只依赖标准库 + pandas；``db/`` 基座可用时走 ``db.session.connection``，
    否则退回等价的 ``mode=ro`` + ``query_only`` sqlite3 连接，二者的 ``read_sql`` 结果一致）。

用法（cwd = streamlit_app/）：
    .venv/Scripts/python.exe tests/contracts/gen_dtype_contracts.py            # 生成 / 更新当前 pandas 版本的键
    python tests/contracts/gen_dtype_contracts.py --db <path> --out-dir <dir>  # 指定库与输出目录
    python tests/contracts/gen_dtype_contracts.py --check                      # 只校验不写盘，有差异则非零退出
"""
from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator

import pandas as pd

HERE = Path(__file__).resolve().parent          # streamlit_app/tests/contracts
APP_DIR = HERE.parent.parent                     # streamlit_app/
DEFAULT_DB = APP_DIR / "data" / "qi_data.db"

# 15 张 qi_data 表：与 deploy/pg/02_migrate.py 的 TABLES（源库 "qi"）一一对应、顺序亦同；
# 测试侧会用 ast 解析 02_migrate.py 交叉核对，并与 sqlite_master 比对。
QI_TABLES = (
    "stock_history",
    "financials",
    "predictions_log",
    "concept_board",
    "data_meta",
    "quality_log",
    "stock_profile",
    "stock_spot",
    "sector_flow",
    "macro_indices",
    "fund_flow",
    "margin_trading",
    "northbound_flow",
    "market_breadth",
    "macro_snapshot",
)

TOP_KEYS = ("table", "columns", "index_type", "row_count_at_baseline", "pandas")


def pandas_key(version: str | None = None) -> str:
    """pandas 版本 → 契约键（``major.minor``，如 ``"3.0"``）。"""
    v = version or pd.__version__
    major, minor = v.split(".")[:2]
    return f"{int(major)}.{int(minor)}"


def _version_sort_key(key: str) -> tuple[int, int]:
    major, minor = key.split(".")[:2]
    return int(major), int(minor)


def resolve_db_path(explicit: str | Path | None = None) -> Path:
    """库路径：命令行 > ``QI_DATA_DB`` > 仓库内 ``streamlit_app/data/qi_data.db``。"""
    import os
    if explicit:
        return Path(explicit).resolve()
    env = os.environ.get("QI_DATA_DB", "").strip()
    return Path(env).expanduser().resolve() if env else DEFAULT_DB.resolve()


def contract_path(out_dir: Path, table: str) -> Path:
    return Path(out_dir) / f"dtypes_{table}.json"


def _import_db_base():
    """尽量导入仓库 ``db/`` 基座（纯标准库）；不可用时返回 None。"""
    try:
        if str(APP_DIR) not in sys.path:
            sys.path.insert(0, str(APP_DIR))
        from db.config import DBSettings
        from db.session import connection

        return DBSettings, connection
    except ImportError:
        return None


@contextmanager
def open_ro(db_path: Path) -> Iterator[sqlite3.Connection]:
    """只读连接（``mode=ro`` URI + ``query_only``，``row_factory=sqlite3.Row``）。

    优先走仓库的 ``db.session.connection``（与业务读路径同一入口）；``db/`` 不可导入时退回等价实现。
    """
    db_path = Path(db_path)
    mod = _import_db_base()
    if mod is not None:
        DBSettings, connection = mod
        with connection(path=db_path, settings=DBSettings(stmt_read_ms=60_000), read_only=True) as conn:
            yield conn
        return
    conn = sqlite3.connect(f"{db_path.resolve().as_uri()}?mode=ro", uri=True, timeout=30.0)
    try:
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA query_only=ON")
        yield conn
    finally:
        conn.close()


def list_db_tables(conn: sqlite3.Connection) -> list[str]:
    """用户表清单（剔除 ``sqlite_*`` 内部表，如 sqlite_sequence）。"""
    rows = conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY name"
    ).fetchall()
    return [r[0] for r in rows]


def observe(conn: sqlite3.Connection, table: str) -> dict:
    """读取一整表，返回列序 / 索引类型 / 行数 / 当前列 dtype 映射。"""
    df = pd.read_sql(f"SELECT * FROM {table}", conn)
    return {
        "columns": [str(c) for c in df.columns],
        "index_type": type(df.index).__name__,
        "row_count": int(len(df)),
        "dtypes": {str(c): str(df[c].dtype) for c in df.columns},
    }


def _load_existing(path: Path) -> dict:
    if path.exists():
        with open(path, encoding="utf-8") as fh:
            return json.load(fh)
    return {}


def build_contract(table: str, observed: dict, existing: dict) -> dict:
    """合并：版本相关部分（dtypes）只更新当前 pandas 键，其余键原样保留。"""
    pandas_map = dict(existing.get("pandas") or {})
    pandas_map[pandas_key()] = observed["dtypes"]
    return {
        "table": table,
        "columns": observed["columns"],
        "index_type": observed["index_type"],
        "row_count_at_baseline": observed["row_count"],
        "pandas": {k: pandas_map[k] for k in sorted(pandas_map, key=_version_sort_key)},
    }


def render(contract: dict) -> str:
    return json.dumps(contract, ensure_ascii=False, indent=2) + "\n"


def generate(db_path: Path, out_dir: Path, tables=QI_TABLES, *, check: bool = False, log=print) -> int:
    """生成 / 更新契约文件。

    Returns:
        写盘（或 ``check`` 模式下"应写盘"）的文件数；``check`` 模式有差异时返回 1，否则 0。
    """
    if not db_path.exists():
        log(f"[gen] 数据库不存在: {db_path}")
        return 1
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)

    changed = 0
    with open_ro(db_path) as conn:
        db_tables = list_db_tables(conn)
        unknown = sorted(set(db_tables) - set(tables))
        missing = sorted(set(tables) - set(db_tables))
        if unknown:
            # 新表必须先登记进 QI_TABLES（并同步 deploy/pg/02_migrate.py 的 TABLES）才能生成契约
            log(f"[gen] 库中存在未登记的表: {unknown}（请先加入 QI_TABLES）")
            return 1
        if missing:
            log(f"[gen] QI_TABLES 中有表不在库里: {missing}")
            return 1

        key = pandas_key()
        log(f"[gen] pandas {pd.__version__} → 键 {key!r} | db={db_path} | out={out_dir}")
        for table in tables:
            observed = observe(conn, table)
            path = contract_path(out_dir, table)
            contract = build_contract(table, observed, _load_existing(path))
            text = render(contract)
            current = path.read_text(encoding="utf-8") if path.exists() else None
            if current == text:
                log(f"  = {table:18s} rows={observed['row_count']:>7} (unchanged)")
                continue
            changed += 1
            if check:
                log(f"  ! {table:18s} rows={observed['row_count']:>7} WOULD change")
            else:
                with open(path, "w", encoding="utf-8", newline="\n") as fh:
                    fh.write(text)
                log(f"  + {table:18s} rows={observed['row_count']:>7} → {path.name}")
    if check:
        log(f"[gen] check: {changed} 个契约文件与当前 pandas {key} 观测不一致（未写盘）")
        return 1 if changed else 0
    log(f"[gen] 完成：更新 {changed} 个文件（pandas 键 {key}）")
    return 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="生成 / 更新 G7 dtype 契约（按当前 pandas major.minor 分键）")
    ap.add_argument("--db", default=None, help="qi_data.db 路径（默认 QI_DATA_DB 或仓库内 data/qi_data.db）")
    ap.add_argument("--out-dir", default=str(HERE), help="契约输出目录（默认 tests/contracts/）")
    ap.add_argument("--tables", default="", help="逗号分隔，仅处理这些表（默认全部 15 张）")
    ap.add_argument("--check", action="store_true", help="只校验不写盘；有差异则退出码 1")
    args = ap.parse_args(argv)

    tables = tuple(t.strip() for t in args.tables.split(",") if t.strip()) or QI_TABLES
    bad = sorted(set(tables) - set(QI_TABLES))
    if bad:
        print(f"[gen] 未知表: {bad}（可选: {', '.join(QI_TABLES)}）")
        return 2
    return generate(resolve_db_path(args.db), Path(args.out_dir), tables, check=args.check)


if __name__ == "__main__":
    raise SystemExit(main())
