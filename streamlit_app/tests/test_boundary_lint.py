# -*- coding: utf-8 -*-
"""G8 边界 lint（QI-DL-018）：数据访问原语只许出现在 ``db/``；``db/`` 之外按棘轮允许清单只减不增。

Spec §6.4 的终态：``sqlite3`` / ``sqlalchemy`` / ``_get_conn`` / ``read_sql`` / ``to_sql`` **只许**出现在
``streamlit_app/db/``。Phase 0 做不到零出现——``features/sqlite_data_layer.py``、``features/persistence.py``、
``features/parquet_cache.py``、``auth/database.py`` 等本身就是 SQLite 层，要等 P1 仓库层（QI-DL-032/033）
落地后才迁走。因此本门禁在 Phase 0 取**棘轮**形态：

  1. ``db/`` 之外出现这些原语的**新文件** → FAIL（零容忍，新增文件没有任何理由直接碰 sqlite3）；
  2. 允许清单内的文件按 token 计数**不得超过基线**（可减不可增；减了请顺手下调基线，减到 0 的文件请删掉条目）；
  3. ``_get_conn`` 作为代码 token 只许留在 ``sqlite_data_layer.py``（定义处，已标 DeprecationWarning）。

计数只看**代码 token**（``tokenize``，剔除注释与字符串/文档串），改注释不会扰动基线。
与 ``test_sqlite_fixes.py::test_no_direct_get_conn_outside_sqlite_layer``（调用形态守卫）互补。

基线更新：``QI_G8_PRINT_BASELINE=1 python -m pytest tests/test_boundary_lint.py -q -s -k print_baseline``
把打印的字典贴回 ``BASELINE``。
"""
from __future__ import annotations

import io
import os
import tokenize
from collections import Counter
from pathlib import Path

import pytest

APP_DIR = Path(__file__).resolve().parent.parent
TOKENS = ("sqlite3", "sqlalchemy", "_get_conn", "read_sql", "to_sql")
LAYER = "features/sqlite_data_layer.py"

# 不扫的目录 / 文件：db/ 是边界本体；tests 与 test_*.py 用 sqlite3 造夹具是正当的；其余是依赖与数据
SKIP_DIRS = {".venv", "node_modules", "__pycache__", "data", "models", ".git"}
SKIP_PREFIXES = ("db/", "tests/")

# 2027-01-01 基线（c6dfbb0 之后，Phase 0 第三波起点）；同日 QI-DL-032 收紧：sqlite_data_layer.py 的
# read_sql 12→0 / to_sql 4→0（全部抽到 db.repo.*），sqlite3 7→6
# 2027-01-01 QI-DL-040：ai/data_grounder.py 唯一 1 处 read_sql 随裸 SQL 迁入 db.repo.grounding（清零，移出清单）
BASELINE = {
    "auth/database.py": {"sqlite3": 5},
    "features/parquet_cache.py": {"sqlite3": 10, "read_sql": 3},
    "features/persistence.py": {"sqlite3": 8},
    "features/sqlite_data_layer.py": {"sqlite3": 6, "_get_conn": 1},
    # 10 → 13（QI-DL-010 探针 v3 的 E4/E5）：测的正是 persistence.py 的裸 backup()（源只读 + 目标两个连接）
    # 与 integrity_check（一个连接）在持久卷上的耗时；探针须零应用 import、不加 PRAGMA，故不能改走 db/
    "scripts/probe_env.py": {"sqlite3": 13},
    "semantic/build_entities.py": {"sqlite3": 2},
}


def _iter_py():
    for p in sorted(APP_DIR.rglob("*.py")):
        rel = p.relative_to(APP_DIR).as_posix()
        if any(part in SKIP_DIRS for part in p.parts):
            continue
        if rel.startswith(SKIP_PREFIXES) or p.name.startswith(("test_", "_test_")):
            continue
        yield rel, p


def count_tokens(path: Path) -> Counter:
    """代码级计数：只数 NAME token，注释 / 字符串 / 文档串一律不算。"""
    src = path.read_text(encoding="utf-8")
    out: Counter = Counter()
    for tok in tokenize.generate_tokens(io.StringIO(src).readline):
        if tok.type == tokenize.NAME and tok.string in TOKENS:
            out[tok.string] += 1
    return out


def scan_all() -> dict:
    return {rel: count_tokens(p) for rel, p in _iter_py()}


def _fmt(c: Counter) -> str:
    return ", ".join(f"{t}={c[t]}" for t in TOKENS if c.get(t)) or "0"


def test_g8_no_boundary_primitives_in_new_files():
    """db/ 之外、不在允许清单里的文件：一个原语 token 都不许有。"""
    hits = {rel: c for rel, c in scan_all().items() if rel not in BASELINE and c}
    assert not hits, (
        "G8：以下文件在 db/ 之外新增了数据访问原语（sqlite3/sqlalchemy/_get_conn/read_sql/to_sql）。"
        "请改走 db/ 基座（db.connection / db.transaction / 仓库层），不要直接碰 sqlite3：\n  "
        + "\n  ".join(f"{rel}: {_fmt(c)}" for rel, c in hits.items()))


def test_g8_allowed_files_do_not_exceed_baseline():
    """允许清单内文件：各 token 计数 ≤ 基线（可减不可增）。"""
    obs = scan_all()
    rows = []
    for rel, base in BASELINE.items():
        c = obs.get(rel)
        if c is None:
            continue  # 文件已删除 → 由 test_g8_baseline_is_not_stale 报告
        for tok, limit in base.items():
            if c.get(tok, 0) > limit:
                rows.append(f"{rel}: {tok} 基线 {limit} → 现在 {c[tok]}")
    assert not rows, (
        "G8：允许清单内文件的数据访问原语计数超过基线（棘轮只减不增）。"
        "新增读写请改走 db/ 基座；若确属必要，说明理由后上调 BASELINE：\n  " + "\n  ".join(rows))


def test_g8_get_conn_token_only_in_layer():
    """``_get_conn`` 代码 token 只许留在 sqlite_data_layer.py 的定义处。"""
    hits = {rel: c["_get_conn"] for rel, c in scan_all().items() if c.get("_get_conn") and rel != LAYER}
    assert not hits, f"G8：_get_conn 已弃用（QI-DL-015），除 {LAYER} 外不得再出现：{hits}"


def test_g8_baseline_is_not_stale():
    """允许清单必须诚实：条目指向的文件要存在，且不能是为 0 的死条目（已迁走的文件请删条目）。"""
    obs = scan_all()
    problems = []
    for rel, base in BASELINE.items():
        if rel not in obs:
            problems.append(f"{rel}: 文件不存在，请删除条目")
        elif not obs[rel]:
            problems.append(f"{rel}: 已无任何原语 token，请删除条目")
        elif rel == LAYER:
            continue
        else:
            extra = set(obs[rel]) - set(base)
            if extra:
                problems.append(f"{rel}: 出现基线外 token {sorted(extra)}")
    assert not problems, "G8 基线需更新：\n  " + "\n  ".join(problems)


def test_g8_boundary_covers_whole_app_tree():
    """扫描范围自检：app.py、db/ 之外的全部业务目录都在扫描范围内（防止 rglob/排除规则误伤）。"""
    seen = {rel for rel, _ in _iter_py()}
    for must in ("app.py", "auth/database.py", LAYER, "ml/features.py",
                 "ml/feature_store.py", "scripts/probe_env.py"):
        assert must in seen, must
    assert not any(rel.startswith(("db/", "tests/", ".venv/")) for rel in seen)


@pytest.mark.skipif(os.environ.get("QI_G8_PRINT_BASELINE") != "1", reason="设置 QI_G8_PRINT_BASELINE=1 以打印基线")
def test_print_baseline():
    obs = {rel: dict(c) for rel, c in scan_all().items() if c}
    print("\nG8_BASELINE = " + repr(obs))
