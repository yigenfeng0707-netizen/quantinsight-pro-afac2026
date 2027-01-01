# -*- coding: utf-8 -*-
"""G7-SA（QI-DL-032）：仓库层 SQLAlchemy 只读路径 × 15 张表 × 同一份 dtype 契约。

``test_g7_dtype_contract`` 用裸 ``mode=ro`` 连接观测；本测试用 ``Engine.sa(read_only=True)``（AUTOCOMMIT）
对同一份 ``tests/contracts/dtypes_<table>.json`` 逐表比对列序 / dtype / 索引类型——证明仓库层读真实库时
与裸路径**逐位同形**，G7 契约对两条路径同时成立。同样只读、不实例化 ``QIDataDB``。
"""
from __future__ import annotations

import importlib.util
import json
from pathlib import Path

import pandas as pd
import pytest
from sqlalchemy import text

from db.engine import Engine

pytestmark = pytest.mark.contract

APP_DIR = Path(__file__).resolve().parent.parent
CONTRACTS_DIR = APP_DIR / "tests" / "contracts"
GENERATOR = CONTRACTS_DIR / "gen_dtype_contracts.py"


def _load_generator():
    spec = importlib.util.spec_from_file_location("gen_dtype_contracts_sa", GENERATOR)
    mod = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(mod)
    return mod


GEN = _load_generator()
QI_TABLES = tuple(GEN.QI_TABLES)
DB_PATH = GEN.resolve_db_path()
PANDAS_KEY = GEN.pandas_key()


def _observe_sa(sa_conn, table: str) -> dict:
    """与 ``GEN.observe`` 同形的观测，但走 SQLAlchemy 连接。"""
    df = pd.read_sql(text(f"SELECT * FROM {table}"), sa_conn)
    return {
        "columns": [str(c) for c in df.columns],
        "index_type": type(df.index).__name__,
        "row_count": int(len(df)),
        "dtypes": {str(c): str(df[c].dtype) for c in df.columns},
    }


@pytest.fixture(scope="module")
def sa_ro():
    """整个模块共用一个 ro engine（NullPool：每次 checkout 新连接，无状态）。"""
    from db.config import DBSettings
    eng = Engine(settings=DBSettings(backend="sqlite", sqlite_path=DB_PATH))
    return eng.sa(read_only=True)


@pytest.mark.parametrize("table", QI_TABLES)
def test_sa_read_path_matches_dtype_contract(table, sa_ro):
    rec = json.loads(GEN.contract_path(CONTRACTS_DIR, table).read_text(encoding="utf-8"))
    with sa_ro.connect().execution_options(isolation_level="AUTOCOMMIT") as conn:
        observed = _observe_sa(conn, table)
        # 与裸路径逐位对照（同一进程、同一份库）
        with GEN.open_ro(DB_PATH) as raw:
            raw_obs = GEN.observe(raw, table)
    assert observed["columns"] == rec["columns"] == raw_obs["columns"], table
    assert observed["index_type"] == rec["index_type"] == raw_obs["index_type"], table
    assert observed["dtypes"] == rec["pandas"][PANDAS_KEY] == raw_obs["dtypes"], (
        f"G7-SA: 表 {table} 经仓库层的 dtype 与契约不一致\n"
        f"  契约: {json.dumps(rec['pandas'][PANDAS_KEY], ensure_ascii=False)}\n"
        f"  SA  : {json.dumps(observed['dtypes'], ensure_ascii=False)}")
    assert observed["row_count"] == raw_obs["row_count"], table
