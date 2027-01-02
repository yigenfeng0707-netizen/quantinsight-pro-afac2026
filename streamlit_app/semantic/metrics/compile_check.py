# -*- coding: utf-8 -*-
"""口径卡编译校验（QI-DL-064）——sql_template 对 PG 编译执行 + 静态 lint。

三层校验，可用性逐级降级：

1. **结构校验** ``validate_card``：规范 11 字段齐备、status 白名单、version 格式、
   ``sql_template`` 只读（写语句黑名单）、SQL 卡执行契约字段（expected_*）；
2. **PG 真编译** ``compile_on_pg``：``PREPARE`` + ``EXPLAIN EXECUTE``——
   语法/表/列在活库 schema 上真实编译（比 EXPLAIN 裸跑多一次协议级校验），
   并可执行取回结果做类型契约检查；连接失败时抛异常由调用方降级；
3. **静态解析** ``static_parse``：无 PG 时用 sqlglot 按 postgres 方言解析
   （``evaluate``/``run_eval`` 评测作业缺 PG service，仍可 lint 语法）。

三方一致（对接 QI-DA-008 lint）：
  材料引用数字（cards.py values/display_value）↔ 口径卡 definition/caveats
  ↔ 活库执行结果（SQL 卡类型契约）。runs_real 评测输出为可选锚点（路径存在
  才抽检，缺则 SKIP——评测手跑留痕属 QI-DA-012，不进自动门禁）。
"""

from __future__ import annotations

import logging
import re
from typing import Optional

from semantic.metrics.sql_cards import SQL_CARDS, WRITE_TOKENS

logger = logging.getLogger(__name__)

REQUIRED_FIELDS = ("metric_key", "version", "status", "definition",
                   "source_tables", "time_field", "owner")
STATUS_WHITELIST = ("draft", "active", "deprecated")
VERSION_RE = re.compile(r"^v\d+$")
EXPECTED_TYPES = ("numeric", "integer", "text")


# ============================================================================
# 1. 结构校验
# ============================================================================

def validate_card(card: dict, *, require_sql: bool = False) -> list[str]:
    """返回问题清单（空 = 通过）。``require_sql``：必须带 sql_template。"""
    errs: list[str] = []
    key = card.get("metric_key", "<no-key>")
    for f in REQUIRED_FIELDS:
        if not card.get(f):
            errs.append(f"{key}: 缺字段 {f}")
    if card.get("status") not in STATUS_WHITELIST:
        errs.append(f"{key}: status 非法（{card.get('status')!r}，须 {STATUS_WHITELIST}）")
    if not VERSION_RE.match(str(card.get("version", ""))):
        errs.append(f"{key}: version 格式须 vN（{card.get('version')!r}）")
    sql = card.get("sql_template")
    if require_sql and not sql:
        errs.append(f"{key}: 缺 sql_template")
    if sql:
        errs += _check_readonly(key, sql)
        if "expected_columns" in card:  # SQL 执行契约卡
            if card.get("expected_columns") != 1:
                errs.append(f"{key}: SQL 口径卡必须单行单列（expected_columns=1）")
            if card.get("expected_type") not in EXPECTED_TYPES:
                errs.append(f"{key}: expected_type 非法（{card.get('expected_type')!r}）")
    if not isinstance(card.get("caveats"), list):
        errs.append(f"{key}: caveats 须为 list")
    return errs


def _check_readonly(key: str, sql: str) -> list[str]:
    """写语句黑名单 + 必须以 SELECT/WITH 开头（词边界匹配，注释不豁免）。"""
    errs: list[str] = []
    stripped = re.sub(r"--[^\n]*", "", sql)
    head = stripped.lstrip().split(None, 1)
    if not head or head[0].upper() not in ("SELECT", "WITH"):
        errs.append(f"{key}: sql_template 必须是只读 SELECT/WITH 语句")
    for tok in WRITE_TOKENS:
        if re.search(rf"\b{tok}\b", stripped, re.IGNORECASE):
            errs.append(f"{key}: sql_template 含写/DDL 关键词 {tok}（只读纪律）")
    return errs


# ============================================================================
# 2. PG 真编译（活库）
# ============================================================================

def compile_on_pg(conn, card: dict, *, execute: bool = True) -> dict:
    """对活库编译并（可选）执行一张 SQL 口径卡。

    ``conn``：psycopg 连接（任何可读角色；表引用带 schema 前缀，不依赖 search_path）。
    返回 {"compiled": True, "columns": [...], "rows": [...]|None, "elapsed_ms": ...}；
    编译/执行失败抛异常（调用方决定降级）。
    """
    import time
    sql = card["sql_template"]
    t0 = time.perf_counter()
    with conn.cursor() as cur:
        stmt_name = f"qi_card_{re.sub(r'[^a-z0-9]', '_', card['metric_key'])}"
        cur.execute(f"PREPARE {stmt_name} AS {sql}")
        try:
            cur.execute(f"EXPLAIN EXECUTE {stmt_name}")
            cur.fetchall()
            out: dict = {"compiled": True}
            if execute:
                cur.execute(f"EXECUTE {stmt_name}")
                cols = [d.name for d in cur.description]
                rows = cur.fetchmany(5)
                out["columns"] = cols
                out["rows"] = [list(r) for r in rows]
                if len(cols) != card.get("expected_columns", 1):
                    raise AssertionError(
                        f"{card['metric_key']}: 结果列数 {len(cols)} != 契约 {card.get('expected_columns')}")
            out["elapsed_ms"] = round((time.perf_counter() - t0) * 1000, 1)
            return out
        finally:
            cur.execute(f"DEALLOCATE {stmt_name}")


def check_result_contract(card: dict, rows: list) -> list[str]:
    """活库执行结果 ↔ 卡契约（expected_type / expected_nonnull）——三方一致的第三环。"""
    errs: list[str] = []
    if not rows:
        if card.get("expected_nonnull"):
            errs.append(f"{card['metric_key']}: 契约要求非空，但执行结果为空")
        return errs
    v = rows[0][0]
    if v is None:
        if card.get("expected_nonnull"):
            errs.append(f"{card['metric_key']}: 首值为 NULL，但契约 expected_nonnull=True")
        return errs
    et = card.get("expected_type", "numeric")
    import decimal
    ok = {
        "numeric": isinstance(v, (int, float, decimal.Decimal)) or
                   (isinstance(v, str) and v.replace(".", "").isdigit()),
        "integer": isinstance(v, int) or (isinstance(v, decimal.Decimal) and v == v.to_integral_value()),
        "text": isinstance(v, str),
    }.get(et, True)
    if not ok:
        errs.append(f"{card['metric_key']}: 首值类型 {type(v).__name__} 与契约 {et} 不符（值={v!r}）")
    return errs


# ============================================================================
# 3. 静态解析（无 PG 兜底）
# ============================================================================

def static_parse(sql: str, *, dialect: str = "postgres") -> object:
    """sqlglot 解析（语法级）；解析失败抛异常。sqlglot 缺失时返回 None（跳过）。"""
    try:
        import sqlglot
    except ImportError:
        logger.debug("sqlglot 未安装，跳过静态解析")
        return None
    return sqlglot.parse_one(sql, read=dialect)


def static_check_card(card: dict) -> list[str]:
    errs = validate_card(card, require_sql=True)
    try:
        static_parse(card["sql_template"])
    except Exception as e:
        errs.append(f"{card['metric_key']}: sqlglot(postgres) 解析失败：{e}")
    return errs


# ============================================================================
# 三方一致抽检（材料 ↔ 卡 ↔ 活库）
# ============================================================================

def check_card_internal_consistency(card: dict) -> list[str]:
    """语义层卡（cards.py）内部自洽：display_value ↔ values、废弃口径标注。"""
    errs: list[str] = []
    key = card.get("metric_key", "<no-key>")
    disp = str(card.get("display_value") or "")
    vals = card.get("values") or {}
    # display_value 里出现的数字应能在 values 的显示化（或百分比换算）中找到
    nums_disp = re.findall(r"-?\d+(?:\.\d+)?", disp.replace(",", ""))
    vals_nums: list[float] = []
    for v in vals.values():
        if isinstance(v, (int, float)):
            vals_nums += [v, round(abs(v) * 100, 2)]  # 原值与百分比两种呈现
    for n in nums_disp:
        fn = float(n)
        if not any(abs(fn - x) < 0.01 for x in vals_nums):
            errs.append(f"{key}: display_value 数字 {n} 在 values 中找不到对应（{sorted(vals_nums)[:6]}…）")
            break
    # caveats 声明废弃的口径不应再出现在 values（数字在「旧口径/已废弃」前或后两种语序）
    joined = " ".join(card.get("caveats") or [])
    deprecated: list[str] = []
    deprecated += re.findall(r"([\d.]+%?)\s*(?:为旧口径|已废弃)", joined)
    deprecated += re.findall(r"(?:旧口径|已废弃)\s*([\d.]+%?)", joined)
    for m in deprecated:
        n = float(m.rstrip("%"))
        if any(abs(n - x) < 0.01 or abs(n - abs(x) * 100) < 0.01 for x in vals.values()
               if isinstance(x, (int, float))):
            errs.append(f"{key}: caveats 标注已废弃的数字 {m} 仍出现在 values 中")
    return errs


def lint_all(*, pg_conn=None, execute: bool = True) -> dict:
    """全量 lint：结构 + 静态解析 + （可选）PG 真编译 + 内部一致。

    Returns:
        {"errors": [...], "warnings": [...], "compiled": n, "checked": n}
    """
    from semantic.metrics.cards import METRIC_CARDS
    errors: list[str] = []
    warnings: list[str] = []
    compiled = 0

    semantic_cards = list(METRIC_CARDS.values())
    sql_cards = list(SQL_CARDS)

    # 结构（语义层卡：sql_template 未强制——10 张卡 source_tables 为 external 评测/回测产物）
    for c in semantic_cards:
        errors += validate_card(c)
        errors += check_card_internal_consistency(c)
        if not c.get("sql_template"):
            warnings.append(f"{c['metric_key']}: 语义层卡暂无 sql_template（external，QI-DA-002b 范围）")
    # SQL 卡：结构 + 静态解析
    for c in sql_cards:
        errors += static_check_card(c)
    # PG 真编译 + 执行契约
    if pg_conn is not None:
        for c in sql_cards:
            try:
                res = compile_on_pg(pg_conn, c, execute=execute)
                compiled += 1
                if execute and res.get("rows"):
                    errors += check_result_contract(c, res["rows"])
            except Exception as e:
                errors.append(f"{c['metric_key']}: PG 编译/执行失败：{e}")

    return {"errors": errors, "warnings": warnings,
            "compiled": compiled, "checked": len(semantic_cards) + len(sql_cards)}
