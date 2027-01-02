# -*- coding: utf-8 -*-
"""QI-DL-063 表卡生成器单元测试（不连 PG：静态解析 01_schema.sql + 纯函数逻辑）

- 守卫与 schema 的一致性是核心不变量：01_schema.sql 里 qi_data 每张表/每列都有
  COMMENT，`06_table_cards.py --check` 在活库上才可能 100%；本文件用静态解析把
  「加表/加列忘注释」挡在单元测试层（CI pg-migration 的 step 06 再对活库兜底）。
"""

from __future__ import annotations

import re
import sys
from pathlib import Path

APP_DIR = Path(__file__).resolve().parent.parent
PG_DIR = APP_DIR.parent / "deploy" / "pg"

SCHEMA_SQL = (PG_DIR / "01_schema.sql").read_text(encoding="utf-8")

CREATE_RE = re.compile(r"^CREATE TABLE IF NOT EXISTS (\S+) \(", re.M)
COMMENT_TABLE_RE = re.compile(r"^COMMENT ON TABLE (\S+) IS", re.M)
COMMENT_COL_RE = re.compile(r"^COMMENT ON COLUMN (\S+)\.(\w+) IS", re.M)


def _module():
    """模块名以数字开头，不能用普通 import —— 用 importlib 按路径加载。"""
    import importlib.util
    spec = importlib.util.spec_from_file_location("table_cards", PG_DIR / "06_table_cards.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


TC = _module()


def _created_tables() -> dict[str, list[str]]:
    """{qualified_table: [column, ...]}（列行 = 4 空格缩进且非 CONSTRAINT/约束行）。"""
    out: dict[str, list[str]] = {}
    current: str | None = None
    for ln in SCHEMA_SQL.splitlines():
        m = CREATE_RE.match(ln)
        if m:
            current = m.group(1)
            out[current] = []
            continue
        if current is None:
            continue
        if ln.startswith(");"):
            current = None
            continue
        s = ln.strip()
        if not s or s.startswith("--"):
            continue
        first = s.split()[0].strip(",").strip('"')
        if first.upper() in ("CONSTRAINT", "PRIMARY", "UNIQUE", "FOREIGN", "CHECK", "EXCLUDE"):
            continue
        out[current].append(first.strip('"'))
    return out


# ---------------------------------------------------------------------------
# 1. schema ↔ COMMENT 一一对应（表级）
# ---------------------------------------------------------------------------

def test_every_created_table_has_comment():
    created = _created_tables()
    commented = set(COMMENT_TABLE_RE.findall(SCHEMA_SQL))
    missing = [t for t in created if t not in commented]
    assert not missing, f"以下表缺 COMMENT ON TABLE：{missing}"


def test_every_commented_table_exists():
    created = set(_created_tables())
    commented = set(COMMENT_TABLE_RE.findall(SCHEMA_SQL))
    orphan = commented - created
    assert not orphan, f"COMMENT 指向不存在的表：{orphan}"


# ---------------------------------------------------------------------------
# 2. qi_data 表的每一列都有 COMMENT（守卫口径与 --check 一致）
# ---------------------------------------------------------------------------

def test_every_qi_data_column_has_comment():
    created = _created_tables()
    col_comments: dict[str, set[str]] = {}
    for qualified, col in COMMENT_COL_RE.findall(SCHEMA_SQL):
        col_comments.setdefault(qualified, set()).add(col)
    missing: list[str] = []
    for qualified, cols in created.items():
        if not qualified.startswith("qi_data."):
            continue
        got = col_comments.get(qualified, set())
        missing += [f"{qualified}.{c}" for c in cols if c not in got]
    assert not missing, f"qi_data 以下列缺 COMMENT ON COLUMN：{missing}"


# ---------------------------------------------------------------------------
# 3. 生成器血缘映射覆盖 qi_data 全部表（新表缺映射 CI step06 只 WARN，此处硬断言）
# ---------------------------------------------------------------------------

def test_lineage_covers_all_qi_data_tables():
    created = _created_tables()
    qi_tables = {t.rsplit(".", 1)[1] for t in created if t.startswith("qi_data.")}
    assert qi_tables <= set(TC.LINEAGE), f"LINEAGE 缺表：{sorted(qi_tables - set(TC.LINEAGE))}"
    other = {t for t in created if not t.startswith("qi_data.")}
    assert other <= set(TC.OTHER_LINEAGE), f"OTHER_LINEAGE 缺表：{sorted(other - set(TC.OTHER_LINEAGE))}"


# ---------------------------------------------------------------------------
# 4. collect_missing_comments 纯函数：三种缺失形态都能抓到
# ---------------------------------------------------------------------------

def _tbl(schema, name, cols, table_comment=None):
    return {"schema": schema, "name": name, "table_comment": table_comment,
            "columns": [{"name": c, "type": "text", "nullable": True,
                         "default": None, "comment": None} for c in cols]}


def test_collect_missing_comments_catches_table_and_column_gaps():
    tables = [
        _tbl("qi_data", "good", ["a"], table_comment="ok"),          # 列注释在下一行补
        _tbl("qi_data", "bad_col", ["a"], table_comment="ok"),
        _tbl("qi_data", "bad_table", ["a"], table_comment=None),
        _tbl("auth", "no_comment", ["x"], table_comment=None),
    ]
    tables[0]["columns"][0]["comment"] = "annotated"
    tables[1]["columns"][0]["comment"] = None
    missing = TC.collect_missing_comments(tables)
    assert "qi_data.bad_col.a（列注释缺失）" in missing
    assert "qi_data.bad_table（表级注释缺失）" in missing
    assert "qi_data.bad_table.a（列注释缺失）" in missing   # 表注释缺失不影响列守卫，各自独立上报
    assert "auth.no_comment（表级注释缺失）" in missing
    assert len(missing) == 4


def test_collect_missing_comments_passes_when_complete():
    tables = [_tbl("qi_data", "t", ["a", "b"], table_comment="ok"),
              _tbl("auth", "u", ["x"], table_comment="ok")]
    for c in tables[0]["columns"]:
        c["comment"] = "annotated"
    assert TC.collect_missing_comments(tables) == []


# ---------------------------------------------------------------------------
# 5. render_markdown：合成 doc 渲染出关键要素
# ---------------------------------------------------------------------------

def test_render_markdown_contains_card_essentials():
    doc = {
        "meta": {"generator_version": 1, "generated_at": "2027-01-02T00:00:00Z",
                 "pg_version": "PostgreSQL 17", "schemas": ["qi_data"]},
        "tables": [{
            "schema": "qi_data", "name": "fund_flow", "qualified": "qi_data.fund_flow",
            "table_comment": "大盘资金流（主力/中小单/北向按日）",
            "row_count": 120,
            "columns": [{"name": "date", "type": "date", "nullable": False,
                         "default": None, "comment": "交易日"},
                        {"name": "main_flow", "type": "double precision", "nullable": True,
                         "default": None, "comment": "主力净流入（元）"}],
            "constraints": [{"kind": "PK", "def": "PRIMARY KEY (date)"}],
            "indexes": [],
            "lineage": TC.LINEAGE["fund_flow"],
            "data_meta": {"last_updated": "2027-01-02 16:00:00+08", "row_count": 120,
                          "source": "akshare"},
        }],
        "missing_lineage": [],
    }
    md = TC.render_markdown(doc)
    assert "### qi_data.fund_flow — 大盘资金流" in md
    assert "| 行数（生成时） | 120 |" in md
    assert "| 主键 | `date` |" in md          # PK 渲染为列清单（剥离 PRIMARY KEY () 包裹）
    assert "| 更新通道 | repo.upsert_fund_flow（UPSERT；归一去重） |" in md
    assert "| 最近刷新 | 2027-01-02 16:00:00+08（row_count=120，source=akshare） |" in md
    assert "`date` | date" in md and "交易日" in md
    assert "勿手改" in md  # 表卡防手改声明
