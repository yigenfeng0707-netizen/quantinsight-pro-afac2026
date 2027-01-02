#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""06_table_cards.py — Data 域表卡自动生成器 + 注释覆盖率守卫（QI-DL-063）

从【活库】读取 PostgreSQL 的 information_schema / pg_description（COMMENT）/
约束 / 索引 / 行数 / data_meta 刷新指纹，与内置血缘映射合并，生成 Data 域表卡
（对接 06 号 QI-DA-007 本体 Data 域梳理）：

  - Markdown 表卡：每表一张卡片（用途=表注释、行数、主键/唯一键、外键、索引、
    列清单（类型/可空/列注释）、更新通道、最近刷新（data_meta）、血缘
    （上游管线 → 表 → 消费方））；
  - JSON 表卡：同一份结构化数据，供本体/其他工具消费；
  - ``--check`` 守卫：qi_data 全表全列、其余 schema 全表必须有 COMMENT——
    缺失清单非空则非零退出（防止加表/加列忘记写注释，表卡出现空洞）。

与 01_schema.sql 的关系：COMMENT 的权威来源在 01_schema.sql（§3.9）；本脚本
只读不改——表卡与 schema 永远不会不一致，因为两者读的是同一份 COMMENT。

用法（与 ci_run.sh 环境约定一致）：
  python deploy/pg/06_table_cards.py --pg-admin-dsn "$QI_ADMIN_DSN" \
      --out-md deploy/pg/table_cards.md --out-json deploy/pg/table_cards.json
  python deploy/pg/06_table_cards.py --pg-admin-dsn "$QI_ADMIN_DSN" --check

退出码：0 成功 / 2 连接或读库失败 / 3 --check 注释覆盖率不足。
License: MIT
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
from collections import OrderedDict
from datetime import datetime, timezone
from typing import Optional

GENERATOR_VERSION = 1

# --check 覆盖的 schema：qi_data 要求 表+列 全注释；其余只要求 表级注释
DATA_SCHEMAS = ("qi_data",)
OTHER_SCHEMAS = ("auth", "audit", "app_state")

try:
    sys.stdout.reconfigure(encoding="utf-8")  # type: ignore[union-attr]
except Exception:  # pragma: no cover
    pass


# ============================================================================
# 血缘映射（静态、人工维护；代码标识以便答辩/文档追溯。生成时与活库取交集——
# 库里已不存在的表自动忽略，新表缺映射只 WARN 不 fail）
# ============================================================================

LINEAGE: dict[str, dict] = {
    # ---- 行情 ----
    "stock_history": {
        "upstream": ["akshare/QVeris 兜底", "refresh_data.step1(交易日线)", "qi_etl 全量替换"],
        "channel": "repo.upsert_stock_history（UPSERT，ON CONFLICT (code,date)）",
        "consumers": [
            "ml/features.build_from_inputs（特征矩阵，经 parquet 缓存/scan_history）",
            "app K线/行情页", "refresh_data._ensure_stock_spot_from_history（spot 回填兜底）",
            "market_breadth 计算",
        ],
    },
    "stock_spot": {
        "upstream": ["东财 push2 直连 / akshare spot（代理断连时 QVeris 兜底）", "stock_history 尾行回填"],
        "channel": "repo.upsert_stock_spot（UPSERT）",
        "consumers": ["app 行情看板", "market_breadth 真实计算", "qveris_source 排序取 top_n"],
    },
    "stock_profile": {
        "upstream": ["展示型资料文档（SQLite 时代产物，随迁移）"],
        "channel": "repo.upsert_stock_profile",
        "consumers": ["个股资料页（json 键序逐字保留）"],
    },
    # ---- 资金 / 宏观 / 板块 ----
    "northbound_flow": {
        "upstream": ["akshare stock_hsgt_hist_em（沪+深 当日成交净买额合成）", "refresh_frames.build_northbound_frame"],
        "channel": "repo.upsert_northbound_flow（ON CONFLICT DO NOTHING 追加；全空行不落库）",
        "consumers": ["资金流页", "另类数据仪表盘"],
    },
    "sector_flow": {
        "upstream": ["东财 stock_board_industry_name_em → 同花顺 stock_fund_flow_industry → stock_sector_spot（三级兜底链）"],
        "channel": "repo.upsert_sector_flow（先删后写）",
        "consumers": ["板块资金流页"],
    },
    "macro_indices": {
        "upstream": ["akshare 宏观 bundle（PMI/CPI/… 长表化）"],
        "channel": "repo.upsert_macro_indices（ON CONFLICT (date,indicator_name)；归一去重）",
        "consumers": ["宏观景气领先指标图", "另类数据仪表盘"],
    },
    "fund_flow": {
        "upstream": ["akshare stock_market_fund_flow（按列名取 主力/中单/小单，前 5 列是指数价格）"],
        "channel": "repo.upsert_fund_flow（UPSERT；归一去重）",
        "consumers": ["大盘资金流页"],
    },
    "margin_trading": {
        "upstream": ["akshare stock_margin_sse（无偿还额列，由余额差反推 build_margin_frame）"],
        "channel": "repo.upsert_margin_trading（UPSERT）",
        "consumers": ["两融页"],
    },
    "concept_board": {
        "upstream": ["概念板块源（先删后写）"],
        "channel": "repo.upsert_concept_board",
        "consumers": ["概念板块页"],
    },
    "market_breadth": {
        "upstream": ["stock_spot 真实计算（涨跌/平/涨跌停家数），非外部源"],
        "channel": "repo.upsert_market_breadth（UPSERT）",
        "consumers": ["市场情绪仪表盘"],
    },
    "macro_snapshot": {
        "upstream": ["akshare 宏观 bundle 当日快照（NaN 递归转 NULL 后 json 落库）"],
        "channel": "repo.upsert_macro_snapshot（UPSERT）",
        "consumers": ["另类数据仪表盘 render_macro_snapshot_cards"],
    },
    # ---- 财务 / 模型 / 治理 ----
    "financials": {
        "upstream": ["akshare stock_financial_abstract（scripts/build_financials.py / qveris）"],
        "channel": "repo.upsert_financials（UPSERT (code,period,metric_key)）",
        "consumers": [
            "ml/features._financial_factors（披露 90 天滞后 merge_asof 防前视）",
            "scan_financials → 特征内容哈希 financials_sha256", "资料页",
        ],
    },
    "quality_log": {
        "upstream": ["scripts/data_quality.py 门禁结论"],
        "channel": "repo.insert_quality_log（append）",
        "consumers": ["质检页", "production_check"],
    },
    "predictions_log": {
        "upstream": ["ml/train 产物 + ml/monitor 渲染（UNIQUE(model_id,asof_date,code) 幂等）"],
        "channel": "repo.insert_predictions（幂等键，重复渲染不翻倍）",
        "consumers": ["预测展示页", "回测/归因"],
    },
    "data_meta": {
        "upstream": ["各 upsert 通道刷新后写指纹（table_name 主键）"],
        "channel": "repo.set_meta / set_meta_if_fresher",
        "consumers": ["SQLite parquet 缓存命中判定", "03_verify 对账", "表卡行数快照"],
    },
}

# auth / audit / app_state（表级血缘，一句话；key = "schema.table"）
OTHER_LINEAGE: dict[str, dict] = {
    "auth.users": {"upstream": ["注册/试用激活流程"], "channel": "repo（软删 is_active=false）", "consumers": ["登录/权限/试用额度"]},
    "auth.login_history": {"upstream": ["每次登录"], "channel": "INSERT only", "consumers": ["安全审计"]},
    "auth.usage_log": {"upstream": ["功能调用埋点"], "channel": "INSERT only", "consumers": ["用量统计"]},
    "auth.activation_codes": {"upstream": ["管理员生成"], "channel": "INSERT/UPDATE 核销", "consumers": ["试用开通"]},
    "auth.registration_attempts": {"upstream": ["注册尝试"], "channel": "INSERT", "consumers": ["IP 限流风控"]},
    "audit.audit_log": {"upstream": ["DataAgent 问答"], "channel": "qi_audit_writer 列级 INSERT（append-only 触发器）", "consumers": ["回答页脚审计编号", "合规审计"]},
    "audit.event_log": {"upstream": ["db/audit.py AuditEvent"], "channel": "qi_audit_writer 列级 INSERT（append-only 触发器）", "consumers": ["通用事件审计"]},
    "app_state.documents": {"upstream": ["orders/tasks/alerts 运行期 JSON"], "channel": "UPSERT (namespace,doc_id)", "consumers": ["运行期文档状态"]},
}


# ============================================================================
# 活库读取（全部只读）
# ============================================================================

def _connect(dsn: str):
    import psycopg
    return psycopg.connect(dsn, connect_timeout=10)


def _fetch_schema(conn, schema: str) -> list[dict]:
    """一个 schema 全部表的元数据：列（含注释）、约束、索引、表注释。"""
    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT c.table_name, c.column_name, c.data_type, c.is_nullable, c.column_default,
                   col_description((quote_ident(c.table_schema) || '.' || quote_ident(c.table_name))::regclass::oid,
                                   c.ordinal_position) AS col_comment
            FROM information_schema.columns c
            WHERE c.table_schema = %s
            ORDER BY c.table_name, c.ordinal_position
            """, (schema,))
        raw = cur.fetchall()

        cur.execute(
            """
            SELECT rel.relname, con.contype, pg_get_constraintdef(con.oid)
            FROM pg_constraint con
            JOIN pg_class rel ON rel.oid = con.conrelid
            JOIN pg_namespace ns ON ns.oid = rel.relnamespace
            WHERE ns.nspname = %s
            ORDER BY rel.relname, con.contype
            """, (schema,))
        cons_raw = cur.fetchall()

        cur.execute(
            """
            SELECT tablename, indexname, indexdef FROM pg_indexes
            WHERE schemaname = %s ORDER BY tablename, indexname
            """, (schema,))
        idx_raw = cur.fetchall()

        cur.execute(
            """
            SELECT c.relname, obj_description(c.oid)
            FROM pg_class c JOIN pg_namespace ns ON ns.oid = c.relnamespace
            WHERE ns.nspname = %s AND c.relkind = 'r'
            ORDER BY c.relname
            """, (schema,))
        tbl_comments = {r[0]: r[1] for r in cur.fetchall()}

    tables: "OrderedDict[str, dict]" = OrderedDict()
    for tname, col, dtype, nullable, dflt, ccomment in raw:
        t = tables.setdefault(tname, {"schema": schema, "name": tname,
                                      "table_comment": tbl_comments.get(tname),
                                      "columns": [], "constraints": [], "indexes": []})
        t["columns"].append({"name": col, "type": dtype,
                             "nullable": nullable == "YES",
                             "default": dflt, "comment": ccomment})
    for tname, contype, cdef in cons_raw:
        if tname in tables:
            kind = {"p": "PK", "u": "UNIQUE", "f": "FK", "c": "CHECK"}.get(contype, contype)
            tables[tname]["constraints"].append({"kind": kind, "def": cdef})
    for tname, iname, idef in idx_raw:
        if tname in tables:
            tables[tname]["indexes"].append({"name": iname, "def": idef})
    return list(tables.values())


def _row_counts(conn, qualified: list[str]) -> dict[str, int]:
    out: dict[str, int] = {}
    for q in qualified:
        with conn.cursor() as cur:
            try:
                cur.execute("SELECT count(*) FROM " + q)  # noqa: S608 - 标识符来自 pg_catalog，非用户输入
                out[q] = int(cur.fetchone()[0])
            except Exception:
                out[q] = -1
    return out


def _fetch_data_meta(conn) -> dict[str, dict]:
    """qi_data.data_meta 刷新指纹（表存在才取；异常返回空 dict 不阻塞表卡）。"""
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT table_name, last_updated::text, row_count, source "
                        "FROM qi_data.data_meta")
            return {r[0]: {"last_updated": r[1], "row_count": r[2], "source": r[3]}
                    for r in cur.fetchall()}
    except Exception:
        return {}


def _pg_version(conn) -> str:
    with conn.cursor() as cur:
        cur.execute("SELECT version()")
        return str(cur.fetchone()[0])


# ============================================================================
# 守卫（--check）：注释覆盖率
# ============================================================================

def collect_missing_comments(all_tables: list[dict]) -> list[str]:
    """qi_data 表+列全注释；其余 schema 表级注释。返回缺失清单（空 = 通过）。"""
    missing: list[str] = []
    for t in all_tables:
        qname = f"{t['schema']}.{t['name']}"
        if not t.get("table_comment"):
            missing.append(f"{qname}（表级注释缺失）")
        if t["schema"] in DATA_SCHEMAS:
            for c in t["columns"]:
                if not c.get("comment"):
                    missing.append(f"{qname}.{c['name']}（列注释缺失）")
    return missing


# ============================================================================
# 渲染
# ============================================================================

def _fmt_rows(n: int) -> str:
    return f"{n:,}" if n >= 0 else "n/a"


def _constraint(t: dict, kind: str) -> list[str]:
    return [c["def"] for c in t["constraints"] if c["kind"] == kind]


def render_markdown(doc: dict) -> str:
    lines: list[str] = []
    meta = doc["meta"]
    lines.append("# QuantInsight Pro · Data 域表卡（自动生成）")
    lines.append("")
    lines.append(f"> 生成器 v{meta['generator_version']}（QI-DL-063）· 生成时间 {meta['generated_at']} · "
                 f"{meta['pg_version']}")
    lines.append(">")
    lines.append("> **勿手改**：由 `deploy/pg/06_table_cards.py` 从活库 `information_schema` + "
                 "`pg_description` 生成；COMMENT 的权威来源在 `deploy/pg/01_schema.sql`（§3.9）。"
                 "行数/最近刷新为生成时快照。")
    lines.append("")

    for schema in meta["schemas"]:
        tables = [t for t in doc["tables"] if t["schema"] == schema]
        lines.append(f"## schema：{schema}（{len(tables)} 表）")
        lines.append("")
        for t in tables:
            qname = f"{t['schema']}.{t['name']}"
            title = (t.get("table_comment") or "（未注释）").split("；")[0].split("（")[0]
            lines.append(f"### {qname} — {title}")
            lines.append("")
            lines.append("| 属性 | 值 |")
            lines.append("|---|---|")
            lines.append(f"| 行数（生成时） | {_fmt_rows(t['row_count'])} |")
            pks = _constraint(t, "PK")
            if pks:
                m = re.search(r"PRIMARY KEY \((.*)\)", pks[0])
                lines.append(f"| 主键 | `{m.group(1) if m else pks[0]}` |")
            uniq = _constraint(t, "UNIQUE")
            if uniq:
                lines.append(f"| 唯一键 | `{'`; `'.join(uniq)}` |")
            fks = _constraint(t, "FK")
            if fks:
                lines.append(f"| 外键 | `{'`; `'.join(fks)}` |")
            dm = t.get("data_meta") or {}
            if dm:
                lines.append(f"| 最近刷新 | {dm.get('last_updated') or 'n/a'}（row_count={dm.get('row_count')}，"
                             f"source={dm.get('source') or 'n/a'}） |")
            lin = t.get("lineage") or {}
            if lin:
                lines.append(f"| 上游 | {'; '.join(lin.get('upstream', []))} |")
                lines.append(f"| 更新通道 | {lin.get('channel', 'n/a')} |")
                lines.append(f"| 消费方 | {'; '.join(lin.get('consumers', []))} |")
            lines.append(f"| 用途（表注释） | {t.get('table_comment') or '（未注释）'} |")
            lines.append("")
            lines.append("#### 列")
            lines.append("")
            lines.append("| 列 | 类型 | 可空 | 默认 | 注释 |")
            lines.append("|---|---|---|---|---|")
            for c in t["columns"]:
                dflt = f"`{c['default']}`" if c.get("default") else ""
                lines.append(f"| `{c['name']}` | {c['type']} | {'✓' if c['nullable'] else ''} | {dflt} | "
                             f"{c.get('comment') or ''} |")
            idxs = [i for i in t["indexes"] if not i["name"].endswith("_pk")]
            if idxs:
                lines.append("")
                lines.append("#### 索引（PK 除外）")
                lines.append("")
                for i in idxs:
                    lines.append(f"- `{i['name']}`：`{i['def']}`")
            lines.append("")
    return "\n".join(lines) + "\n"


def build_doc(conn, *, include_runtime: bool = True) -> dict:
    schemas = list(DATA_SCHEMAS) + list(OTHER_SCHEMAS)
    all_tables: list[dict] = []
    for s in schemas:
        all_tables.extend(_fetch_schema(conn, s))

    qualified = [f"{t['schema']}.{t['name']}" for t in all_tables]
    counts = _row_counts(conn, qualified) if include_runtime else {}
    data_meta = _fetch_data_meta(conn) if include_runtime else {}

    missing_lineage: list[str] = []
    for t in all_tables:
        qname = f"{t['schema']}.{t['name']}"
        t["qualified"] = qname
        t["row_count"] = counts.get(qname, -1)
        lin = (LINEAGE.get(t["name"]) if t["schema"] in DATA_SCHEMAS
               else None) or OTHER_LINEAGE.get(qname)
        if lin is None:
            missing_lineage.append(qname)
        t["lineage"] = lin
        if t["schema"] == "qi_data":
            t["data_meta"] = data_meta.get(t["name"])

    return {
        "meta": {
            "generator_version": GENERATOR_VERSION,
            "generated_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "pg_version": _pg_version(conn),
            "schemas": schemas,
        },
        "tables": all_tables,
        "missing_lineage": missing_lineage,
    }


# ============================================================================
# main
# ============================================================================

def _resolve_dsn(args) -> str:
    dsn = args.pg_admin_dsn or os.environ.get("QI_ADMIN_DSN", "").strip()
    if not dsn:
        sys.exit("FATAL: 缺少 --pg-admin-dsn 或环境变量 QI_ADMIN_DSN")
    return dsn


def main(argv: Optional[list] = None) -> int:
    ap = argparse.ArgumentParser(description="Data 域表卡生成器 + 注释覆盖率守卫（QI-DL-063）")
    ap.add_argument("--pg-admin-dsn", default=None, help="管理连接串；缺省读 QI_ADMIN_DSN")
    ap.add_argument("--out-md", default=None, help="Markdown 表卡输出路径（缺省不写文件）")
    ap.add_argument("--out-json", default=None, help="JSON 表卡输出路径（缺省不写文件）")
    ap.add_argument("--check", action="store_true",
                    help="只做注释覆盖率守卫（qi_data 表+列、其余 schema 表级），不生成文件")
    ap.add_argument("--no-runtime", action="store_true",
                    help="跳过行数/data_meta 读取（纯结构卡，用于无权限只读场景）")
    args = ap.parse_args(argv)

    dsn = _resolve_dsn(args)
    try:
        conn = _connect(dsn)
    except Exception as e:
        print(f"FATAL: 连接失败：{e}")
        return 2
    try:
        doc = build_doc(conn, include_runtime=not args.no_runtime)
        n_qi = sum(1 for t in doc["tables"] if t["schema"] == "qi_data")
        n_cols = sum(len(t["columns"]) for t in doc["tables"] if t["schema"] == "qi_data")

        missing = collect_missing_comments(doc["tables"])
        if args.check:
            if missing:
                print("注释覆盖率不足，缺失清单：")
                for m in missing:
                    print(f"  - {m}")
                print(f"RESULT: FAIL — comment coverage {1 - len(missing) / max(1, n_qi + n_cols):.1%} "
                      f"（qi_data {n_qi} 表 {n_cols} 列，缺失 {len(missing)} 条）")
                return 3
            print(f"RESULT: PASS — comment coverage 100%（qi_data {n_qi} 表 {n_cols} 列全注释；"
                  f"其余 schema 表级注释齐全）")
            if doc["missing_lineage"]:
                print("WARN: 以下表缺血缘映射（不阻塞）：", ", ".join(doc["missing_lineage"]))
            return 0

        md = render_markdown(doc)
        js = json.dumps(doc, ensure_ascii=False, indent=2, default=str)
        if args.out_md:
            with open(args.out_md, "w", encoding="utf-8", newline="\n") as f:
                f.write(md)
        if args.out_json:
            with open(args.out_json, "w", encoding="utf-8", newline="\n") as f:
                f.write(js + "\n")
        if doc["missing_lineage"]:
            print("WARN: 以下表缺血缘映射（表卡中以 n/a 呈现）：", ", ".join(doc["missing_lineage"]))
        if missing:
            print(f"WARN: 注释缺失 {len(missing)} 条（--check 会拦）：", "; ".join(missing[:8]),
                  "…" if len(missing) > 8 else "")
        print(f"OK: Data 域表卡 {len(doc['tables'])} 张（qi_data {n_qi} 表 {n_cols} 列）；"
              f"md={'已写' if args.out_md else '未输出'} json={'已写' if args.out_json else '未输出'}")
        return 0
    finally:
        conn.close()


if __name__ == "__main__":
    sys.exit(main())
