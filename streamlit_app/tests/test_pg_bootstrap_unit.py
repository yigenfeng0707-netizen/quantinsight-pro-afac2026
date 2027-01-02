# -*- coding: utf-8 -*-
"""容器内 PostgreSQL 启动器（scripts/pg_bootstrap.py）与部署接线单测（不启动 PG、不联网）。"""
from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
SCRIPT = REPO_ROOT / "streamlit_app" / "scripts" / "pg_bootstrap.py"


def _load():
    spec = importlib.util.spec_from_file_location("pg_bootstrap_under_test", SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_passwords_required_and_uri_safe(monkeypatch):
    mod = _load()
    for k in ("QI_PG_ADMIN_PW", "QI_APP_PW", "QI_ETL_PW", "QI_RO_PW"):
        monkeypatch.delenv(k, raising=False)
    with pytest.raises(RuntimeError, match="缺少环境变量"):
        mod._passwords()

    vals = {"QI_PG_ADMIN_PW": "a", "QI_APP_PW": "b", "QI_ETL_PW": "c", "QI_RO_PW": "d"}
    for k, v in vals.items():
        monkeypatch.setenv(k, v)
    assert mod._passwords() == vals

    monkeypatch.setenv("QI_APP_PW", "bad/pw@x")
    with pytest.raises(RuntimeError, match="URI 保留字符"):
        mod._passwords()


def test_snap_dir_env_and_missing_workspace(monkeypatch, tmp_path):
    mod = _load()
    target = tmp_path / "snap_x"
    monkeypatch.setenv("QI_SNAP_DIR", str(target))
    assert mod._snap_dir() == target
    assert (target / "pg").exists() is False  # _snap_dir 只创建根，pg 子目录由 _pg_snap_dir 建
    assert mod._pg_snap_dir() == target / "pg"

    monkeypatch.delenv("QI_SNAP_DIR", raising=False)
    monkeypatch.setattr(mod, "MNT_WORKSPACE", tmp_path / "no_workspace")
    assert mod._snap_dir() is None
    assert mod._pg_snap_dir() is None


def test_entrypoint_gates_pg_by_backend():
    text = (REPO_ROOT / "deploy" / "modelscope" / "entrypoint.sh").read_text(encoding="utf-8")
    assert 'if [ "${QI_DB_BACKEND:-sqlite}" = "postgres" ]; then' in text
    assert "scripts/pg_bootstrap.py --start" in text
    assert "scripts/pg_bootstrap.py --watch" in text
    assert 'scripts/pg_bootstrap.py --snapshot --reason "$_sig"' in text
    assert "scripts/pg_bootstrap.py --stop" in text
    # 默认 sqlite 分支不得启动 PG（线上零变化）
    gate_block = text.split('if [ "${QI_DB_BACKEND:-sqlite}" = "postgres" ]; then', 1)[1].split("\nfi\n", 1)[0]
    assert "PG_MODE=1" in gate_block


def test_dockerfile_installs_postgresql_and_payload_ships_pg_artifacts():
    dockerfile = (REPO_ROOT / "deploy" / "modelscope" / "Dockerfile").read_text(encoding="utf-8")
    assert "postgresql" in dockerfile and "postgresql-client" in dockerfile
    req = (REPO_ROOT / "streamlit_app" / "requirements.txt").read_text(encoding="utf-8")
    assert "psycopg[binary]" in req
    wf = (REPO_ROOT / ".github" / "workflows" / "deploy-modelscope.yml").read_text(encoding="utf-8")
    assert "deploy/pg/01_schema.sql" in wf and "studio/deploy_pg/" in wf
