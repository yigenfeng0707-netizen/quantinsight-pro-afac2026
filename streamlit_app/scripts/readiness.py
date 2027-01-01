#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""就绪探针 CLI（readiness，QI-DL-041）。

在容器内 / 本地 / CI 直接执行当前后端（``QI_DB_BACKEND``）的 ``SELECT 1``（10s 缓存，见 ``db/readiness.py``）：

    python scripts/readiness.py            # 单行 JSON；退出码 0=ready / 1=not ready
    python scripts/readiness.py --force    # 忽略 10s 缓存立即探测

与 liveness（``/_stcore/health``，只表示 Streamlit 进程活着）相互独立：DB 挂了 liveness 仍 200，
而本探针会返回 ready=false / 退出码 1。
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

APP_DIR = Path(__file__).resolve().parent.parent
if str(APP_DIR) not in sys.path:
    sys.path.insert(0, str(APP_DIR))


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="QuantInsight readiness probe（SELECT 1，10s 缓存）")
    ap.add_argument("--force", action="store_true", help="忽略 10s 缓存，立即重新探测")
    args = ap.parse_args(argv)

    from db import readiness

    res = readiness.check_readiness(force=args.force)
    print(json.dumps(res, ensure_ascii=False))
    return 0 if res.get("ready") else 1


if __name__ == "__main__":
    sys.exit(main())
