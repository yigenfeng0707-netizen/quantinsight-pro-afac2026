# -*- coding: utf-8 -*-
"""G7 dtype 契约测试（QI-DL-018，Phase 0 = sqlite 侧；pg 侧在 P1 追加）。

对 ``qi_data.db`` 的 15 张表逐表 ``pd.read_sql("SELECT * FROM <t>", conn)``（只读连接，不实例化 ``QIDataDB``），
把**列顺序 + 每列 ``str(dtype)`` + 索引类型**与 ``tests/contracts/dtypes_<table>.json`` 中**当前 pandas major.minor**
对应的基线比对：

  * 契约文件集合必须恰好等于 15 张表（新表 → 直到登记契约前都 FAIL）；
  * 库内用户表（``sqlite_master``，剔除 ``sqlite_%``）必须恰好等于已登记契约的表；
  * 表清单与 ``deploy/pg/02_migrate.py`` 的 ``TABLES``（qi 源）交叉核对；
  * 当前 pandas 版本没有基线键 → **FAIL**（不是 skip），消息里给出观测到的映射与重新生成命令：
      ``cd streamlit_app && <python> tests/contracts/gen_dtype_contracts.py``
  * ``row_count_at_baseline`` 仅元数据，从不断言（数据刷新会改变行数）。

基线由多个解释器分别生成（2.3 / 3.0 / 3.1），见 ``contracts/gen_dtype_contracts.py``。
"""
from __future__ import annotations

import ast
import importlib.util
import json
import re
import sys
from pathlib import Path

import pytest

pytestmark = pytest.mark.contract

APP_DIR = Path(__file__).resolve().parent.parent            # streamlit_app/
REPO_DIR = APP_DIR.parent                                   # quantinsight-deploy/
CONTRACTS_DIR = APP_DIR / "tests" / "contracts"
MIGRATE_PY = REPO_DIR / "deploy" / "pg" / "02_migrate.py"
GENERATOR = CONTRACTS_DIR / "gen_dtype_contracts.py"


def _load_generator():
    """按路径加载生成器模块（不依赖 pytest 的 rootdir / sys.path 处理，测试与生成器共用同一套观测逻辑）。"""
    spec = importlib.util.spec_from_file_location("gen_dtype_contracts", GENERATOR)
    mod = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(mod)
    return mod


GEN = _load_generator()
QI_TABLES = tuple(GEN.QI_TABLES)
DB_PATH = GEN.resolve_db_path()
PANDAS_KEY = GEN.pandas_key()
REGEN_CMD = f"cd streamlit_app && {sys.executable} tests/contracts/gen_dtype_contracts.py"


@pytest.fixture(scope="module")
def ro_conn():
    """整个模块共用一条 ``mode=ro`` 连接（物理上不可写）。"""
    with GEN.open_ro(DB_PATH) as conn:
        yield conn


def _contract_path(table: str) -> Path:
    return GEN.contract_path(CONTRACTS_DIR, table)


def _load_contract(table: str) -> dict:
    return json.loads(_contract_path(table).read_text(encoding="utf-8"))


# --------------------------------------------------------------------------- 契约集合与表清单


def test_contract_files_cover_exactly_the_qi_tables():
    """(a) 契约文件集合 == 15 张表：多出的文件是陈旧契约，缺的文件是新表未登记。"""
    on_disk = sorted(p.name for p in CONTRACTS_DIR.glob("dtypes_*.json"))
    expected = sorted(f"dtypes_{t}.json" for t in QI_TABLES)
    assert on_disk == expected, (
        f"G7：契约文件集合与登记表清单不一致。\n"
        f"  多出（陈旧，请删除）: {sorted(set(on_disk) - set(expected))}\n"
        f"  缺失（新表，请先在 gen_dtype_contracts.QI_TABLES 登记并生成）: {sorted(set(expected) - set(on_disk))}\n"
        f"  重新生成: {REGEN_CMD}")


def test_db_user_tables_match_contracted_tables(ro_conn):
    """库内用户表必须恰好等于已登记契约的表——新表直到登记契约前都 FAIL。"""
    db_tables = GEN.list_db_tables(ro_conn)
    assert db_tables == sorted(QI_TABLES), (
        f"G7：qi_data.db 的表清单与契约不一致。\n"
        f"  库里多出: {sorted(set(db_tables) - set(QI_TABLES))}（新表须先登记 QI_TABLES 并生成契约）\n"
        f"  契约多出: {sorted(set(QI_TABLES) - set(db_tables))}\n"
        f"  db={DB_PATH}")


def test_qi_tables_match_pg_migrate_manifest():
    """交叉核对：``deploy/pg/02_migrate.py`` 的 ``TABLES`` 中源库为 "qi" 的表 == 契约表清单。"""
    if not MIGRATE_PY.exists():
        pytest.skip(f"缺少 {MIGRATE_PY}（非完整仓库检出），跳过迁移清单交叉核对")
    tree = ast.parse(MIGRATE_PY.read_text(encoding="utf-8"))
    tables_node = None
    for node in tree.body:
        if isinstance(node, ast.AnnAssign) and getattr(node.target, "id", None) == "TABLES":
            tables_node = node.value
        elif isinstance(node, ast.Assign) and any(getattr(t, "id", None) == "TABLES" for t in node.targets):
            tables_node = node.value
    assert tables_node is not None, "02_migrate.py 中未找到 TABLES"
    qi_tables = []
    for call in tables_node.elts:
        source_db = ast.literal_eval(call.args[0])
        name = ast.literal_eval(call.args[1])
        if source_db == "qi":
            qi_tables.append(name)
    assert sorted(qi_tables) == sorted(QI_TABLES), (
        "G7：02_migrate.py TABLES（qi 源）与 gen_dtype_contracts.QI_TABLES 不一致——"
        f"仅迁移清单有: {sorted(set(qi_tables) - set(QI_TABLES))}；仅契约有: {sorted(set(QI_TABLES) - set(qi_tables))}")
    assert len(QI_TABLES) == 15, f"qi_data 应为 15 表，现为 {len(QI_TABLES)}"


def test_contract_files_are_well_formed_and_deterministic():
    """每个契约文件：顶层键顺序固定、版本映射的列顺序与 columns 一致、LF + 末尾换行、无重复列、等于生成器的确定性输出。

    Windows 检出（``core.autocrlf=true``）会把工作区行尾转成 CRLF，比对前先归一化为 LF；入库内容始终是 LF。
    """
    problems = []
    for table in QI_TABLES:
        path = _contract_path(table)
        raw = path.read_bytes().replace(b"\r\n", b"\n")
        if not raw.endswith(b"\n"):
            problems.append(f"{path.name}: 缺末尾换行")
        rec = json.loads(raw.decode("utf-8"))
        if list(rec) != list(GEN.TOP_KEYS):
            problems.append(f"{path.name}: 顶层键顺序应为 {list(GEN.TOP_KEYS)}，实为 {list(rec)}")
        if rec.get("table") != table:
            problems.append(f"{path.name}: table 字段应为 {table!r}，实为 {rec.get('table')!r}")
        cols = rec.get("columns") or []
        if not cols or len(set(cols)) != len(cols):
            problems.append(f"{path.name}: columns 为空或含重复列: {cols}")
        if not isinstance(rec.get("index_type"), str):
            problems.append(f"{path.name}: index_type 应为字符串")
        if not isinstance(rec.get("row_count_at_baseline"), int) or rec["row_count_at_baseline"] < 0:
            problems.append(f"{path.name}: row_count_at_baseline 应为非负整数（仅元数据）")
        pandas_map = rec.get("pandas") or {}
        if not pandas_map:
            problems.append(f"{path.name}: pandas 基线为空")
        for key, mapping in pandas_map.items():
            if not re.fullmatch(r"\d+\.\d+", key):
                problems.append(f"{path.name}: pandas 版本键应为 major.minor（如 3.0），实为 {key!r}")
            if list(mapping) != cols:
                problems.append(f"{path.name}: pandas[{key!r}] 的键顺序必须与 columns 一致")
            bad = {c: d for c, d in mapping.items() if not isinstance(d, str) or not d}
            if bad:
                problems.append(f"{path.name}: pandas[{key!r}] 含非字符串 dtype: {bad}")
        if sorted(pandas_map, key=GEN._version_sort_key) != list(pandas_map):
            problems.append(f"{path.name}: pandas 版本键应按数值排序，实为 {list(pandas_map)}")
        if GEN.render(rec).encode("utf-8") != raw:
            problems.append(f"{path.name}: 内容非生成器的确定性输出（请用生成器重新生成，勿手改）")
    assert not problems, "G7 契约文件格式问题:\n  " + "\n  ".join(problems)


# --------------------------------------------------------------------------- 逐表 dtype 契约


@pytest.mark.parametrize("table", QI_TABLES)
def test_dtype_contract(table, ro_conn):
    """(b) 列顺序 + {col: dtype} + 索引类型 == 当前 pandas major.minor 的基线；缺键 → FAIL 并给出重生成命令。"""
    rec = _load_contract(table)
    observed = GEN.observe(ro_conn, table)

    # 列顺序是契约的一部分（页面里有按位置索引列的代码）
    assert observed["columns"] == rec["columns"], (
        f"G7: 表 {table} 列顺序变化（列顺序是契约的一部分）\n"
        f"  契约: {rec['columns']}\n"
        f"  观测: {observed['columns']}\n"
        f"  若属有意变更（需同步 deploy/pg/02_migrate.py 的 TABLES 列序），重新生成: {REGEN_CMD}")

    assert observed["index_type"] == rec["index_type"], (
        f"G7: 表 {table} 索引类型变化: 契约 {rec['index_type']} → 观测 {observed['index_type']}")

    if PANDAS_KEY not in rec["pandas"]:
        pytest.fail(
            f"G7: 表 {table} 没有 pandas {PANDAS_KEY} 的 dtype 基线（当前 pandas {GEN.pd.__version__}）。\n"
            f"  观测到的映射: {json.dumps(observed['dtypes'], ensure_ascii=False)}\n"
            f"  请在 pandas {PANDAS_KEY} 环境下重新生成后提交: {REGEN_CMD}")

    expected = rec["pandas"][PANDAS_KEY]
    assert observed["dtypes"] == expected, (
        f"G7: 表 {table} 在 pandas {PANDAS_KEY} 下的 dtype 契约被打破（\n"
        f"  期望: {json.dumps(expected, ensure_ascii=False)}\n"
        f"  观测: {json.dumps(observed['dtypes'], ensure_ascii=False)}\n"
        f"  差异列: {[c for c in observed['dtypes'] if observed['dtypes'][c] != expected.get(c)]}\n"
        f"  若是有意的数据层变更，重新生成并提交: {REGEN_CMD}")
