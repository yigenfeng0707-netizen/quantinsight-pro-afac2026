# -*- coding: utf-8 -*-
"""QI-DL-044 本地 PG 备份脚本（deploy/pg/backup.sh）与计划任务注册脚本单测。

不启动 Docker、不连 PG：功能用例用一个假的 `docker` shim 放在 PATH 最前，真实执行 backup.sh
（pg_dump 产物校验 / manifest / 保留策略 / 失败不落正式文件），静态用例锁住默认值与接线。
"""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import stat
import subprocess
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
BACKUP_SH = REPO_ROOT / "deploy" / "pg" / "backup.sh"
INSTALL_PS1 = REPO_ROOT / "scripts" / "install_pg_backup_task.ps1"

FAKE_DOCKER = """#!/usr/bin/env bash
cmd="${1:-}"; shift || true
case "$cmd" in
  container)
    echo "true" ;;
  exec)
    if [ "${1:-}" = "-i" ]; then shift; fi
    shift || true
    prog="${1:-}"; shift || true
    case "$prog" in
      pg_dump) printf 'PGDMP-FAKE-DUMP-%s\\n' "$RANDOM$RANDOM" ;;
      pg_restore)
        if [ "${QI_FAKE_RESTORE_FAIL:-0}" = "1" ]; then exit 1; fi
        cat >/dev/null ;;
      psql) echo "17.12" ;;
      *) echo "unexpected docker exec prog: $prog" >&2; exit 3 ;;
    esac ;;
  *) echo "unexpected docker cmd: $cmd" >&2; exit 3 ;;
esac
"""


def _bash() -> str | None:
    found = shutil.which("bash") or shutil.which("bash.exe")
    if found:
        return found
    win = Path(r"C:\Program Files\Git\bin\bash.exe")
    return str(win) if win.exists() else None


def _run_backup(tmp_path: Path, extra_env: dict[str, str]) -> subprocess.CompletedProcess:
    bash = _bash()
    if not bash:
        pytest.skip("bash 不可用（需要 Git Bash / Linux shell）")
    bin_dir = tmp_path / "fakebin"
    bin_dir.mkdir(exist_ok=True)
    shim = bin_dir / "docker"
    shim.write_text(FAKE_DOCKER, encoding="utf-8", newline="\n")
    shim.chmod(shim.stat().st_mode | stat.S_IEXEC)

    env = dict(os.environ)
    env["PATH"] = str(bin_dir) + os.pathsep + env.get("PATH", "")
    env["QI_BACKUP_DIR"] = str(tmp_path / "backups").replace("\\", "/")
    env["PG_CONTAINER"] = "qi-fake"
    env.update(extra_env)
    return subprocess.run(
        [bash, str(BACKUP_SH).replace("\\", "/")],
        env=env, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=60,
    )


def test_script_defaults_and_safety_static():
    text = BACKUP_SH.read_text(encoding="utf-8")
    assert "set -euo pipefail" in text
    assert 'PG_CONTAINER="${PG_CONTAINER:-qi-pg-local}"' in text
    assert 'KEEP="${QI_BACKUP_KEEP:-30}"' in text  # 保留 30 份
    assert "_archive/backups/pg" in text  # 默认落工作区归档目录，不进仓库
    assert "trap cleanup EXIT" in text  # 失败也清临时文件 / 停回自拉起的容器
    assert "pg_restore --list" in text  # 落正式文件前先校验归档可读
    assert 'mv -f "$TMP" "$FINAL"' in text  # 原子落盘
    assert "sha256sum" in text and "backup.log" in text


def test_install_task_script_static():
    raw = INSTALL_PS1.read_bytes()
    assert raw.startswith(b"\xef\xbb\xbf"), "ps1 须 UTF-8 BOM（Windows PowerShell 5.1 才按 UTF-8 解析中文）"
    text = raw.decode("utf-8-sig")
    assert "QIPgDailyBackup" in text
    assert '$At = "03:30"' in text
    assert "New-ScheduledTaskTrigger -Daily" in text
    assert "deploy\\pg\\backup.sh" in text
    assert "bash.exe" in text


def test_backup_writes_manifest_and_prunes_old(tmp_path: Path):
    bdir = tmp_path / "backups"
    bdir.mkdir()
    # 预置两份旧备份（含 sidecar），KEEP=2 → 跑完后只应剩「旧 #2 + 新」两份
    for name in ("qi_20250101_000000.dump", "qi_20260101_000000.dump"):
        (bdir / name).write_text("old", encoding="utf-8")
        (bdir / (name + ".json")).write_text("{}", encoding="utf-8")

    res = _run_backup(tmp_path, {"QI_BACKUP_KEEP": "2"})
    assert res.returncode == 0, res.stdout + res.stderr

    dumps = sorted(p.name for p in bdir.glob("qi_*.dump"))
    assert len(dumps) == 2
    assert "qi_20250101_000000.dump" not in dumps  # 最旧的一份被清理
    assert "qi_20260101_000000.dump" in dumps
    new_name = [d for d in dumps if d not in ("qi_20260101_000000.dump",)][0]
    assert not (bdir / "qi_20250101_000000.dump.json").exists()  # sidecar 同步删除
    assert not (bdir / ".tmp_qi.dump").exists()  # 无残留临时文件

    manifest = json.loads((bdir / (new_name + ".json")).read_text(encoding="utf-8"))
    dump_bytes = (bdir / new_name).read_bytes()
    assert manifest["file"] == new_name
    assert manifest["bytes"] == len(dump_bytes)
    assert manifest["sha256"] == hashlib.sha256(dump_bytes).hexdigest()
    assert manifest["pg_version"] == "17.12"
    assert manifest["db"] == "qi"

    log_lines = (bdir / "backup.log").read_text(encoding="utf-8").strip().splitlines()
    assert len(log_lines) == 1
    assert log_lines[0].split("\t")[1:3] == [new_name, str(len(dump_bytes))]


def test_failed_restore_list_leaves_no_official_dump(tmp_path: Path):
    res = _run_backup(tmp_path, {"QI_BACKUP_KEEP": "30", "QI_FAKE_RESTORE_FAIL": "1"})
    assert res.returncode != 0
    bdir = tmp_path / "backups"
    assert not list(bdir.glob("qi_*.dump")), "校验失败不得落正式文件"
    assert not (bdir / ".tmp_qi.dump").exists(), "失败后临时文件须被 cleanup 清掉"
    assert not (bdir / "backup.log").exists()
