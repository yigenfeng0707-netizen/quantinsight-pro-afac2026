# -*- coding: utf-8 -*-
"""QI-DL-064 口径卡编译校验测试

- 结构校验 + 写语句黑名单 + 静态解析（sqlglot 可用则真解析，缺失则跳过）
- PG 真编译（QI_TEST_PG_DSN 可用时）：PREPARE/EXPLAIN/EXECUTE + 类型契约
- lint_all 汇总口径与三方一致抽检逻辑
"""

from __future__ import annotations

import os

import pytest

from semantic.metrics.compile_check import (
    check_card_internal_consistency,
    check_result_contract,
    compile_on_pg,
    lint_all,
    static_check_card,
    static_parse,
    validate_card,
)
from semantic.metrics.cards import METRIC_CARDS
from semantic.metrics.sql_cards import SQL_CARDS, WRITE_TOKENS

PG_DSN = os.environ.get("QI_TEST_PG_DSN", "").strip()


# ---------------------------------------------------------------------------
# 1. 全量结构校验：20 张卡（语义层 10 + 数据域 SQL 10）零问题
# ---------------------------------------------------------------------------

def test_all_semantic_cards_pass_structural_validation():
    errs = []
    for c in METRIC_CARDS.values():
        errs += validate_card(c)
    assert errs == []


def test_all_sql_cards_pass_structural_and_static_check():
    errs = []
    for c in SQL_CARDS:
        errs += static_check_card(c)
    assert errs == []


def test_sql_cards_are_readonly_single_column():
    for c in SQL_CARDS:
        sql = c["sql_template"]
        assert sql.lstrip().upper().startswith(("SELECT", "WITH"))
        for tok in WRITE_TOKENS:
            assert tok.lower() not in sql.lower().replace("insert into", ""), \
                f"{c['metric_key']} 混入写关键词 {tok}"
        assert c["expected_columns"] == 1


# ---------------------------------------------------------------------------
# 2. 守卫逻辑：坏卡必须被抓
# ---------------------------------------------------------------------------

def test_validate_card_rejects_bad_status_version_and_write_sql():
    card = dict(SQL_CARDS[0], status="published", version="1.0")
    errs = validate_card(card, require_sql=True)
    assert any("status" in e for e in errs)
    assert any("version" in e for e in errs)
    card2 = dict(SQL_CARDS[0], sql_template="DELETE FROM qi_data.fund_flow")
    assert any("DELETE" in e for e in validate_card(card2, require_sql=True))


def test_validate_card_rejects_missing_sql_when_required():
    card = {k: v for k, v in SQL_CARDS[0].items() if k != "sql_template"}
    errs = validate_card(card, require_sql=True)
    assert any("sql_template" in e for e in errs)


def test_static_parse_postgres_syntax():
    if static_parse("SELECT 1") is None:  # sqlglot 缺失环境
        pytest.skip("sqlglot 未安装")
    parsed = static_parse("SELECT COALESCE(SUM(net_flow), 0) FROM qi_data.northbound_flow")
    assert parsed is not None
    with pytest.raises(Exception):
        static_parse("SELECT FROM WHERE")


# ---------------------------------------------------------------------------
# 3. 内部一致（三方一致之材料↔卡环）：好卡过、坏卡抓
# ---------------------------------------------------------------------------

def test_internal_consistency_passes_on_real_cards():
    errs = []
    for c in METRIC_CARDS.values():
        errs += check_card_internal_consistency(c)
    assert errs == []


def test_internal_consistency_catches_orphan_display_number():
    card = dict(METRIC_CARDS["hs300_excess_return"], display_value="+9.99pp")
    errs = check_card_internal_consistency(card)
    assert any("9.99" in e for e in errs)


def test_internal_consistency_catches_deprecated_number_in_values():
    card = dict(METRIC_CARDS["hallucination_rate"], values={"S3": 0.8042})
    errs = check_card_internal_consistency(card)
    assert any("废弃" in e for e in errs)


# ---------------------------------------------------------------------------
# 4. 结果契约（三方一致之卡↔活库环）
# ---------------------------------------------------------------------------

def test_result_contract():
    good = dict(SQL_CARDS[0])
    assert check_result_contract(good, [[1.5]]) == []
    assert check_result_contract(good, [[None]]) == []          # nonnull=False 允许空
    bad_nonnull = dict(SQL_CARDS[2], expected_nonnull=True)     # northbound COALESCE
    assert check_result_contract(bad_nonnull, [[None]]) != []
    bad_type = dict(SQL_CARDS[8], expected_type="text")
    assert check_result_contract(bad_type, [[123]]) != []
    empty_bad = dict(SQL_CARDS[2], expected_nonnull=True)
    assert check_result_contract(empty_bad, []) != []


# ---------------------------------------------------------------------------
# 5. PG 真编译（本地/CI PG）
# ---------------------------------------------------------------------------

@pytest.mark.skipif(not PG_DSN, reason="QI_TEST_PG_DSN 未设置（需 PG service container）")
def test_compile_all_sql_cards_on_real_pg():
    import psycopg
    conn = psycopg.connect(PG_DSN, connect_timeout=10)
    try:
        result = lint_all(pg_conn=conn, execute=True)
        assert result["errors"] == []
        assert result["compiled"] == len(SQL_CARDS)
    finally:
        conn.close()


@pytest.mark.skipif(not PG_DSN, reason="QI_TEST_PG_DSN 未设置（需 PG service container）")
def test_compile_on_pg_returns_single_row_scalar():
    import psycopg
    conn = psycopg.connect(PG_DSN, connect_timeout=10)
    try:
        card = next(c for c in SQL_CARDS if c["metric_key"] == "northbound_total_net_flow")
        res = compile_on_pg(conn, card, execute=True)
        assert res["compiled"] is True and len(res["columns"]) == 1
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# 6. lint_all 汇总：静态模式下 SQL 卡全过、语义层卡只 WARN 缺 sql_template
# ---------------------------------------------------------------------------

def test_lint_all_static_mode_clean():
    result = lint_all(pg_conn=None)
    assert result["errors"] == []
    assert result["checked"] == len(METRIC_CARDS) + len(SQL_CARDS)
    assert result["compiled"] == 0
    assert any("sql_template" in w for w in result["warnings"])
