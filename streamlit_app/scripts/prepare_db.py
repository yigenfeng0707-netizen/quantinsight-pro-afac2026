#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""QuantInsight Pro - 启动前数据库准备（deploy/modelscope/entrypoint.sh 在 streamlit run 之前调用）

顺序（QI-DL-011 A12 顺序保证的"第二道锁"：所有会改写本地库的动作都在应用进程启动前完成）：
  1. 快照还原（仅 QI_PERSIST=snapshot 且快照目录可用）：users.db / audit.db / qi_data.db(可选)。
     仅当快照更新、sha256 与 PRAGMA integrity_check 通过才还原。
  2. qi_data.db 解压：不存在或 <1MB 则从 data/qi_data_db.gz 解压（先写 .tmp 再 os.replace）；
     失败 → **明确报错退出 1**，不再合成随机游走假数据（A4）。

用法:
  python scripts/prepare_db.py                   # entrypoint 默认：还原 + 解压
  python scripts/prepare_db.py --check           # 只打印状态，不改任何文件
  python scripts/prepare_db.py --final-snapshot  # 末次快照（reason=manual，预算 3s）
  python scripts/prepare_db.py --final-snapshot --reason sigterm  # entrypoint 停机钩子（reason 写入 manifest）

退出码: 0 成功 / 1 行情库未就绪 / 2 快照目录不可用
"""
from __future__ import annotations

import argparse
import json
import os
import socket
import sys
from pathlib import Path


def _setup_path() -> None:
    """定位应用根目录（容器 /app；本地 streamlit_app/）并加入 sys.path"""
    here = Path(__file__).resolve()
    for cand in (here.parent.parent, here.parent.parent / "streamlit_app"):
        if (cand / "features" / "persistence.py").exists():
            if str(cand) not in sys.path:
                sys.path.insert(0, str(cand))
            return
    sys.exit("[prepare_db] 找不到 features/persistence.py，请检查部署布局")


def main(argv=None) -> int:
    # 容器日志：stdout 行缓冲，避免与 stderr 交错导致顺序错乱
    try:
        sys.stdout.reconfigure(line_buffering=True)
    except Exception:
        pass
    _setup_path()
    from features import persistence as P  # noqa: E402
    from features.sqlite_data_layer import resolve_db_path  # noqa: E402
    from auth.database import resolve_users_db_path  # noqa: E402

    ap = argparse.ArgumentParser(description="QuantInsight 启动前数据库准备")
    ap.add_argument("--check", action="store_true", help="只打印状态，不改任何文件")
    ap.add_argument("--final-snapshot", action="store_true", help="对默认目标做一次末次快照后退出")
    ap.add_argument("--reason", default="manual", help="末次快照 reason（写入 manifest，如 manual / sigterm）")
    ap.add_argument("--json", action="store_true", help="以 JSON 输出报告")
    args = ap.parse_args(argv)

    qi_db = Path(resolve_db_path())
    gz = P.resolve_qi_gz_path(qi_db)
    users_db = Path(resolve_users_db_path())

    def _emit(report: dict, code: int) -> int:
        if args.json:
            print(json.dumps(report, ensure_ascii=False, indent=2))
        return code

    # ---- 末次快照（供 entrypoint trap / 手工调用） ------------------------
    if args.final_snapshot:
        snap_dir = P.resolve_snap_dir()
        report = {"cmd": "final-snapshot", "hostname": socket.gethostname(),
                  "snap_dir": str(snap_dir) if snap_dir else None}
        if snap_dir is None:
            print("[prepare_db] 快照目录不可用（QI_SNAP_DIR 未设且 /mnt/workspace 不可写），无法末次快照")
            return _emit(report, 2)
        svc = P.SnapshotService(P.default_targets(), snap_dir, interval=3600)
        report["reason"] = args.reason
        report["results"] = svc.final_snapshot(args.reason)
        print(f"[prepare_db] 末次快照(reason={args.reason}): {report['results']}")
        return _emit(report, 0)

    # ---- 1) 快照还原 ------------------------------------------------------
    report = {"hostname": socket.gethostname(), "pid": os.getpid(),
              "persist": os.environ.get("QI_PERSIST", "none"),
              "snap_dir": None, "restored": {}, "qi_db": str(qi_db), "gz": str(gz),
              "users_db": str(users_db), "qi_ready": None}
    if P.persistence_enabled():
        snap_dir = P.resolve_snap_dir()
        report["snap_dir"] = str(snap_dir) if snap_dir else None
        if snap_dir is None:
            print("[prepare_db] WARNING: QI_PERSIST=snapshot 但快照目录不可用，跳过还原")
        else:
            for name, local in P.default_targets().items():
                status = P.restore_if_newer(local, P.snap_path_for(name, snap_dir))
                report["restored"][name] = status
                print(f"[prepare_db] restore {name} ({local.name}): {status}")
    else:
        print(f"[prepare_db] QI_PERSIST={report['persist']}，快照功能关闭，跳过还原")

    # ---- 2) qi_data.db 就绪 ------------------------------------------------
    if args.check:
        report["qi_size"] = qi_db.stat().st_size if qi_db.is_file() else 0
        report["qi_ready"] = report["qi_size"] >= P.QI_DATA_MIN_BYTES
        print(f"[prepare_db] check: qi_data.db ready={report['qi_ready']} size={report['qi_size']} "
              f"gz={'ok' if gz.is_file() else 'missing'}")
        return _emit(report, 0 if report["qi_ready"] else 1)

    report["qi_ready"] = P.ensure_qi_data_db(qi_db, gz)
    report["qi_size"] = qi_db.stat().st_size if qi_db.is_file() else 0
    if not report["qi_ready"]:
        print(f"[prepare_db] FATAL: 行情数据库未就绪 —— {qi_db} 无效且无法从 {gz} 解压；"
              f"拒绝以空库/假数据启动", file=sys.stderr)
        return _emit(report, 1)
    print(f"[prepare_db] qi_data.db ready: {qi_db} ({report['qi_size']} bytes)")
    return _emit(report, 0)


if __name__ == "__main__":
    sys.exit(main())
