# -*- coding: utf-8 -*-
"""探针 v5 快照 manifest 回报（QI-DL-012 / 022 E6 取证）：只读 JSON、不碰 SQLite、异常条目容错。"""
import importlib.util
import json
from pathlib import Path

import pytest

APP_DIR = Path(__file__).resolve().parent.parent


@pytest.fixture
def probe_env():
    spec = importlib.util.spec_from_file_location("qi_probe_env_snap", APP_DIR / "scripts" / "probe_env.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _write_manifest(snap_dir: Path, name: str, **kw):
    m = {
        "name": name,
        "snapshot_at": "2027-01-01T08:50:00+00:00",
        "reason": "periodic",
        "hostname": "pod-a",
        "started_at": "2027-01-01T07:48:00+00:00",
        "row_total": 30,
        "sha256": "abcdef1234567890",
        "tables": {"users": 12, "audit_event": 18},
    }
    m.update(kw)
    (snap_dir / f"{name}.manifest.json").write_text(json.dumps(m, ensure_ascii=False), encoding="utf-8")


def test_missing_snap_dir_reports_skipped(probe_env, tmp_path, monkeypatch):
    monkeypatch.delenv("QI_SNAP_DIR", raising=False)
    res = probe_env.probe_snapshots(tmp_path)
    assert res["count"] == 0 and res["manifests"] == {}
    assert res["skipped"] == "snap dir missing"


def test_reads_manifests_without_opening_sqlite_and_tolerates_corrupt(probe_env, tmp_path, monkeypatch):
    monkeypatch.delenv("QI_SNAP_DIR", raising=False)
    snap_dir = tmp_path / "qi" / "snap"
    snap_dir.mkdir(parents=True)
    _write_manifest(snap_dir, "users")
    _write_manifest(snap_dir, "audit", reason="periodic", snapshot_at="2027-01-01T08:50:05+00:00")
    # 放一个同名 .db 文件：若代码试图打开 SQLite 就会读坏文件报错；我们只读 manifest JSON
    (snap_dir / "users.db").write_bytes(b"not a sqlite db")
    (snap_dir / "broken.manifest.json").write_text("{bad json", encoding="utf-8")

    res = probe_env.probe_snapshots(tmp_path)
    assert res["count"] == 3
    u = res["manifests"]["users"]
    assert u["snapshot_at"] == "2027-01-01T08:50:00+00:00"
    assert u["reason"] == "periodic" and u["hostname"] == "pod-a"
    assert u["users_rows"] == 12 and u["tables"] == {"users": 12, "audit_event": 18}
    assert u["sha256_12"] == "abcdef123456"
    assert "error" in res["manifests"]["broken"]


def test_env_snap_dir_override_wins(probe_env, tmp_path, monkeypatch):
    other = tmp_path / "custom_snap"
    other.mkdir()
    _write_manifest(other, "users", reason="periodic")
    monkeypatch.setenv("QI_SNAP_DIR", str(other))
    res = probe_env.probe_snapshots(tmp_path / "unused_base")
    assert res["dir"] == str(other) and res["manifests"]["users"]["users_rows"] == 12
