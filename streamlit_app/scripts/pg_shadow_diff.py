#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""线上影子比对 CLI（QI-DL-052 / DoD 6）：SQLite 副本 vs PostgreSQL 后端逐表双读 0 值差。

数据访问与比对逻辑在 ``db/shadow_diff.py``（G8 边界：sqlalchemy/read_sql 只在 db/ 内），本脚本只做
参数/连接串解析与结构化日志输出。

在 PG 模式下由 entrypoint 在 ``pg_bootstrap.py --start`` 之后、Streamlit 启动之前跑一次（此时 PG 为
快照还原后的静止状态），输出单行结构化日志::

    [shadow] {"ok":true,"tables":15,"diffs":0,"rows":{...},"elapsed_ms":1234}

``ok=false`` 时退出码 1（不阻断启动：entrypoint 以 ``|| echo ...`` 忽略，但日志与退出码可被工作流/探针捕获）。

用法::

    python scripts/pg_shadow_diff.py --sqlite data/qi_data.db --pg-dsn postgresql://...
    python scripts/pg_shadow_diff.py            # 缺省取 QI_PG_DSN / QI_PG_RO_DSN，sqlite 取 resolve_db_path()
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
from pathlib import Path

APP_DIR = Path(__file__).resolve().parent.parent
if str(APP_DIR) not in sys.path:
    sys.path.insert(0, str(APP_DIR))

PREFIX = "[shadow]"


def resolve_pg_dsn(explicit: "str | None" = None) -> str:
    """显式 > QI_PG_DSN > QI_PG_RO_DSN > 由 QI_PG_ADMIN_PW 拼 admin DSN。"""
    if explicit:
        return explicit
    env = os.environ
    for key in ("QI_PG_DSN", "QI_PG_RO_DSN"):
        if env.get(key):
            return env[key]
    pw = env.get("QI_PG_ADMIN_PW")
    if pw:
        port = env.get("QI_PG_PORT", "5432")
        db = env.get("QI_PG_DB", "qi")
        return f"postgresql://postgres:{pw}@127.0.0.1:{port}/{db}"
    return ""


def resolve_sqlite_path(explicit: "str | None" = None) -> str:
    if explicit:
        return explicit
    from features.sqlite_data_layer import resolve_db_path
    return str(resolve_db_path())


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="QuantInsight 线上影子比对（SQLite vs PG 逐表 0 值差）")
    ap.add_argument("--sqlite", default="", help="SQLite 库路径（缺省 resolve_db_path()）")
    ap.add_argument("--pg-dsn", default="", help="PG 连接串（缺省 QI_PG_DSN/QI_PG_RO_DSN/由 QI_PG_ADMIN_PW 拼装）")
    ap.add_argument("--json", dest="json_out", default="", help="结果另存 JSON 文件（可选）")
    args = ap.parse_args(argv)

    pg_dsn = resolve_pg_dsn(args.pg_dsn)
    if not pg_dsn:
        print(PREFIX + " " + json.dumps({"ok": False, "error": "pg_dsn_missing"}, ensure_ascii=False), flush=True)
        return 2
    sqlite_path = resolve_sqlite_path(args.sqlite or None)
    try:
        from db.shadow_diff import run_diff
        result = run_diff(sqlite_path, pg_dsn)
    except Exception as e:  # noqa: BLE001 - 连接/读取异常如实输出，不泄露连接串
        msg = str(e).replace(pg_dsn, "<dsn>")
        result = {"ok": False, "error": f"{type(e).__name__}: {msg[:300]}"}
    result.setdefault("ts", time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()))
    print(PREFIX + " " + json.dumps(result, ensure_ascii=False, separators=(",", ":")), flush=True)
    if args.json_out:
        try:
            Path(args.json_out).write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
        except OSError:
            pass
    return 0 if result.get("ok") else 1


if __name__ == "__main__":
    sys.exit(main())
