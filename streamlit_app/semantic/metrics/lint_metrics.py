#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""lint_metrics.py — 口径卡 lint（QI-DL-064 / 对接 QI-DA-008）

四层校验，退出码非 0 即门禁红：

  ① 结构校验     全部口径卡（语义层 cards.py 10 张 + 数据域 sql_cards.py 10 张）
                 对齐 05 号 Spec §五规范：11 字段、status 白名单、version vN 格式
  ② 语法/编译    数据域 SQL 卡：
                 - 有 PG（--pg-dsn）→ PREPARE 真编译 + 执行 + 类型契约
                 - 无 PG → sqlglot postgres 方言静态解析（评测作业兜底）
  ③ 内部一致     语义层卡 display_value ↔ values 自洽、caveats 废弃标注不残留
  ④ 三方一致     材料引用数字 ↔ 口径卡 ↔ 活库执行（第④环由 ②③ 共同覆盖；
                 runs_real 评测输出为可选锚点，--runs-real 给路径才抽检）

用法：
  python semantic/metrics/lint_metrics.py                       # 纯静态
  python semantic/metrics/lint_metrics.py --pg-dsn "$QI_PG_DSN" # + PG 真编译
  python semantic/metrics/lint_metrics.py --runs-real <dir>     # + runs_real 抽检

退出码：0 全过 / 1 有 error / 2 连接失败。
License: MIT
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

if __package__ in (None, ""):  # 直跑脚本 → 补 streamlit_app 到 sys.path
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from semantic.metrics.compile_check import lint_all  # noqa: E402
from semantic.metrics.sql_cards import SQL_CARDS  # noqa: E402

try:
    sys.stdout.reconfigure(encoding="utf-8")  # type: ignore[union-attr]
except Exception:  # pragma: no cover
    pass


def _check_runs_real(runs_dir: str) -> list[str]:
    """runs_real 评测输出抽检（可选锚点）：目录缺关键文件只 WARN 不 FAIL。"""
    p = Path(runs_dir)
    if not p.is_dir():
        return [f"WARN runs_real 目录不存在：{runs_dir}（评测手跑留痕属 QI-DA-012）"]
    found = [f.name for f in p.glob("*.json")]
    if not found:
        return [f"WARN runs_real 目录无 json 输出：{runs_dir}"]
    return [f"INFO runs_real 锚点可用（{len(found)} 个文件），深度抽检待 QI-DA-011 归因框架"]


def main(argv: list | None = None) -> int:
    ap = argparse.ArgumentParser(description="口径卡 lint（结构/编译/一致性）")
    ap.add_argument("--pg-dsn", default=None,
                    help="PG 连接串（qi_app 只读即可）；缺省读 QI_PG_DSN，再缺省纯静态")
    ap.add_argument("--runs-real", default=None, help="runs_real 评测输出目录（可选锚点）")
    ap.add_argument("--json", action="store_true", help="结果以 JSON 输出（供 CI step summary）")
    args = ap.parse_args(argv)

    dsn = args.pg_dsn or os.environ.get("QI_PG_DSN", "").strip()
    conn = None
    if dsn:
        try:
            import psycopg
            conn = psycopg.connect(dsn, connect_timeout=10)
        except Exception as e:
            print(f"FATAL: PG 连接失败（{dsn}）：{e}")
            return 2

    try:
        result = lint_all(pg_conn=conn, execute=conn is not None)
        if args.runs_real:
            result["warnings"] += _check_runs_real(args.runs_real)

        mode = "PG 真编译" if conn is not None else "sqlglot 静态解析"
        print(f"=== 口径卡 lint（{mode}）：checked={result['checked']} "
              f"compiled={result['compiled']} errors={len(result['errors'])} "
              f"warnings={len(result['warnings'])} ===")
        for w in result["warnings"]:
            print(f"  [WARN] {w}")
        for e in result["errors"]:
            print(f"  [ERR ] {e}")
        if args.json:
            print(json.dumps(result, ensure_ascii=False))
        if result["errors"]:
            print("RESULT: FAIL — metric cards lint")
            return 1
        print("RESULT: PASS — metric cards lint")
        return 0
    finally:
        if conn is not None:
            conn.close()


if __name__ == "__main__":
    sys.exit(main())
