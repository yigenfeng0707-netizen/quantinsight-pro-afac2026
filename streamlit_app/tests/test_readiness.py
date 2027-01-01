# -*- coding: utf-8 -*-
"""QI-DL-041 readiness 探针（db/readiness.py + scripts/readiness.py）单元测试。

覆盖：sqlite 正常 ready / 10s 缓存命中与过期 / 失败也缓存 / 强制刷新 / 缺失库不得 ready（且不抛异常）/
CLI 退出码与单行 JSON。
"""
from __future__ import annotations

import importlib.util
import json
import sqlite3
import sys
from pathlib import Path

import pytest

from db import engine as ENG
from db import readiness as R

APP_DIR = Path(__file__).resolve().parent.parent


@pytest.fixture(autouse=True)
def _reset(tmp_path, monkeypatch):
    R.invalidate_readiness_cache()
    monkeypatch.setenv("QI_DATA_DB", str(tmp_path / "qi_data.db"))
    ENG.dispose()
    yield
    R.invalidate_readiness_cache()
    ENG.dispose()


def _make_sqlite(path: Path):
    path.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(str(path))
    try:
        con.execute("CREATE TABLE IF NOT EXISTS t (x INTEGER)")
        con.execute("INSERT INTO t VALUES (1)")
        con.commit()
    finally:
        con.close()


def test_sqlite_ready_and_reports_backend(tmp_path):
    db = tmp_path / "qi_data.db"
    _make_sqlite(db)
    res = R.check_readiness(force=True)
    assert res["ready"] is True
    assert res["backend"] == "sqlite"
    assert res["cached"] is False
    assert res["error"] is None
    assert res["latency_ms"] >= 0.0
    assert res["checked_at"].endswith("+00:00")


def test_cache_10s_hit_then_expire(monkeypatch):
    calls = {"n": 0}

    def _fake_probe(engine=None):
        calls["n"] += 1
        return {"ready": True, "backend": "fake", "latency_ms": 1.0, "error": None}

    clock = {"t": 100.0}
    monkeypatch.setattr(R, "_probe", _fake_probe)
    monkeypatch.setattr(R, "_now", lambda: clock["t"])

    r1 = R.check_readiness()
    assert r1["cached"] is False and calls["n"] == 1
    clock["t"] = 109.9
    r2 = R.check_readiness()
    assert r2["cached"] is True and calls["n"] == 1 and r2["cache_age_s"] == 9.9
    clock["t"] = 110.0  # 正好 10s：过期，重新探测
    r3 = R.check_readiness()
    assert r3["cached"] is False and calls["n"] == 2
    r4 = R.check_readiness(force=True)
    assert r4["cached"] is False and calls["n"] == 3


def test_failure_is_cached_too_and_can_be_invalidated(monkeypatch):
    calls = {"n": 0}

    def _fake_probe(engine=None):
        calls["n"] += 1
        return {"ready": False, "backend": "fake", "latency_ms": 0.5, "error": "boom"}

    monkeypatch.setattr(R, "_probe", _fake_probe)
    r1 = R.check_readiness()
    assert r1["ready"] is False and r1["cached"] is False
    r2 = R.check_readiness()
    assert r2["ready"] is False and r2["cached"] is True and calls["n"] == 1  # 失败不放大探测
    R.invalidate_readiness_cache()
    r3 = R.check_readiness()
    assert r3["cached"] is False and calls["n"] == 2


def test_missing_sqlite_file_not_ready_without_raising(tmp_path):
    missing = tmp_path / "nope" / "missing.db"
    # resolve_db_path 会 mkdir 父目录但不创建文件本身；mode=ro 打开不存在的库 → sqlite 报错 → 收敛为 ready=False
    res = R.check_readiness(force=True, engine=ENG.Engine(
        settings=ENG.DBSettings(backend="sqlite", sqlite_path=missing)))
    assert res["ready"] is False
    assert res["backend"] == "sqlite"
    assert res["error"]


def test_cli_exit_codes_and_single_line_json(tmp_path, monkeypatch, capsys):
    spec = importlib.util.spec_from_file_location("qi_readiness_cli", APP_DIR / "scripts" / "readiness.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    db = tmp_path / "qi_data.db"
    _make_sqlite(db)
    monkeypatch.setenv("QI_DATA_DB", str(db))
    ENG.dispose()
    rc = mod.main(["--force"])
    out = capsys.readouterr().out.strip().splitlines()
    assert rc == 0 and len(out) == 1
    data = json.loads(out[0])
    assert data["ready"] is True and data["backend"] == "sqlite"

    # 切到不可用配置：不要抛异常，退出码 1
    R.invalidate_readiness_cache()
    monkeypatch.setenv("QI_DB_BACKEND", "postgres")
    monkeypatch.delenv("QI_PG_DSN", raising=False)
    monkeypatch.delenv("QI_PG_RO_DSN", raising=False)
    ENG.dispose()
    rc2 = mod.main(["--force"])
    data2 = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert rc2 == 1 and data2["ready"] is False and data2["backend"] in ("postgres", "unknown")
