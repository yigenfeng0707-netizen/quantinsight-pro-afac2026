# -*- coding: utf-8 -*-
"""features/persistence.py 单元测试（QI-DL-012 持久化快照 / QI-DL-011 qi_data.db 统一入口）

覆盖:
1. resolve_snap_dir: env 优先 / 自动探测持久卷 / 不可写 → None
2. snapshot → restore 往返；manifest 内容；快照为单文件 DELETE 模式
3. integrity 门: 损坏快照不还原；sha256 不匹配不还原；不比本地新不还原
4. 重新部署场景: 镜像文件 mtime 更新但行数更少 → 仍按行数判定还原
5. ensure_qi_data_db: 解压 / 已就绪 no-op / 无 .gz 失败且不合成假数据 / 替换 LFS 指针 / 损坏 .gz
6. SnapshotService: 进程级一次；deadline 超预算放弃；默认 QI_PERSIST=none 完全关闭
"""

import atexit
import gzip
import json
import os
import shutil
import sqlite3
import time
from pathlib import Path

import pytest

from features import persistence as P


# ----------------------------------------------------------------------------
# helpers
# ----------------------------------------------------------------------------

def _make_db(path: Path, rows: int = 3, *, wal: bool = True, user_version: int = 0) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path))
    if wal:
        conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("CREATE TABLE users (id INTEGER PRIMARY KEY, name TEXT)")
    conn.executemany("INSERT INTO users (name) VALUES (?)", [(f"u{i}",) for i in range(rows)])
    conn.execute("CREATE TABLE login_history (id INTEGER PRIMARY KEY, uid INT)")
    conn.execute(f"PRAGMA user_version={int(user_version)}")
    conn.commit()
    conn.close()


def _count(path: Path, table: str = "users") -> int:
    conn = sqlite3.connect(str(path))
    try:
        return conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
    finally:
        conn.close()


def _set_mtime(path: Path, ts: float) -> None:
    if path.exists():
        os.utime(path, (ts, ts))


def _age_local_db(local: Path, seconds: int = 3600) -> None:
    """把本地主文件及 sidecar 的 mtime 调旧，模拟陈旧的镜像种子库"""
    old = time.time() - seconds
    for suffix in ("", "-wal", "-shm"):
        _set_mtime(local.with_name(local.name + suffix), old)


def _make_big_db(path: Path, rows: int = 20) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path))
    conn.execute("CREATE TABLE t (id INTEGER PRIMARY KEY, blob TEXT)")
    conn.executemany("INSERT INTO t (blob) VALUES (?)", [("x" * 100_000,) for _ in range(rows)])
    conn.commit()
    conn.close()


def _gzip_to(src: Path, gz_path: Path) -> None:
    with open(src, "rb") as f_in, gzip.open(gz_path, "wb") as f_out:
        shutil.copyfileobj(f_in, f_out)


@pytest.fixture(autouse=True)
def _reset_ensure_cache():
    P._ENSURED_PATH = None
    P._LAST_FAIL_AT = 0.0
    yield
    P._ENSURED_PATH = None
    P._LAST_FAIL_AT = 0.0


@pytest.fixture
def dirs(tmp_path):
    data, snap = tmp_path / "data", tmp_path / "snap"
    data.mkdir()
    return data, snap


# ----------------------------------------------------------------------------
# resolve_snap_dir
# ----------------------------------------------------------------------------

def test_resolve_snap_dir_env_override(tmp_path, monkeypatch):
    d = tmp_path / "custom_snap"
    monkeypatch.setenv("QI_SNAP_DIR", str(d))
    assert P.resolve_snap_dir() == d
    assert d.is_dir()


def test_resolve_snap_dir_auto_detects_mnt(tmp_path, monkeypatch):
    monkeypatch.delenv("QI_SNAP_DIR", raising=False)
    monkeypatch.setattr(P, "MNT_WORKSPACE", tmp_path)
    assert P.resolve_snap_dir() == tmp_path / "qi" / "snap"
    assert (tmp_path / "qi" / "snap").is_dir()


def test_resolve_snap_dir_none_without_mnt(tmp_path, monkeypatch):
    monkeypatch.delenv("QI_SNAP_DIR", raising=False)
    monkeypatch.setattr(P, "MNT_WORKSPACE", tmp_path / "does_not_exist")
    assert P.resolve_snap_dir() is None


def test_resolve_snap_dir_none_when_mnt_not_writable(tmp_path, monkeypatch):
    monkeypatch.delenv("QI_SNAP_DIR", raising=False)
    blocked = tmp_path / "blocked"
    blocked.mkdir()
    (blocked / "qi").write_text("not a dir", encoding="utf-8")  # 让 qi/snap 无法创建
    monkeypatch.setattr(P, "MNT_WORKSPACE", blocked)
    assert P.resolve_snap_dir() is None


# ----------------------------------------------------------------------------
# snapshot / restore
# ----------------------------------------------------------------------------

def test_snapshot_then_restore_roundtrip(dirs):
    data, snap_dir = dirs
    local = data / "users.db"
    _make_db(local, rows=5, user_version=7)

    manifest = P.snapshot(local, snap_dir, reason="test")
    assert manifest is not None
    snap = snap_dir / "users.db"
    assert snap.is_file()
    assert not (snap_dir / "users.db.tmp").exists()          # 原子替换后无残留
    assert not (data / "users.db.snap.tmp").exists()          # 本地临时文件已清理
    assert not (snap_dir / "users.db-wal").exists()           # 单文件，无 sidecar

    # 本地"倒退"：删行 + mtime 调旧
    conn = sqlite3.connect(str(local))
    conn.execute("DELETE FROM users WHERE id > 2")
    conn.commit()
    conn.close()
    _age_local_db(local)
    assert _count(local) == 2

    assert P.restore_if_newer(local, snap) == P.RESTORED
    assert _count(local) == 5
    conn = sqlite3.connect(str(local))
    try:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == 7
    finally:
        conn.close()
    assert not (data / "users.db.tmp").exists()
    assert not (data / "users.db.restore.tmp").exists()

    # 幂等：再次还原不应发生
    assert P.restore_if_newer(local, snap) == P.NOT_NEWER
    assert _count(local) == 5


def test_restore_removes_stale_wal_sidecars(dirs):
    """还原后旧 -wal/-shm 必须清理，否则与新主文件不匹配会损坏库"""
    data, snap_dir = dirs
    local = data / "users.db"
    _make_db(local, rows=3)
    P.snapshot(local, snap_dir)
    # 伪造陈旧 sidecar
    (data / "users.db-wal").write_bytes(b"stale")
    (data / "users.db-shm").write_bytes(b"stale")
    _age_local_db(local)
    # sidecar 也调旧，否则本地会被判为更新
    old = time.time() - 3600
    _set_mtime(data / "users.db-wal", old)
    _set_mtime(data / "users.db-shm", old)

    assert P.restore_if_newer(local, snap_dir / "users.db") == P.RESTORED
    assert not (data / "users.db-wal").exists()
    assert not (data / "users.db-shm").exists()
    assert _count(local) == 3


def test_restore_refuses_corrupt_snapshot(dirs):
    data, snap_dir = dirs
    local = data / "users.db"
    _make_db(local, rows=5)
    snap_dir.mkdir()
    snap = snap_dir / "users.db"
    # 合法文件头 + 随机页：不是有效数据库
    snap.write_bytes(b"SQLite format 3\x00" + bytes(range(256)) * 32)
    (snap_dir / "users.manifest.json").write_text(json.dumps({
        "snapshot_at": "2999-01-01T00:00:00+00:00", "tables": {"users": 99}}), encoding="utf-8")
    before = local.read_bytes()

    assert P.restore_if_newer(local, snap) == P.CORRUPT
    assert local.read_bytes() == before                       # 本地未被触碰
    assert _count(local) == 5
    assert not (data / "users.db.tmp").exists()
    assert not (data / "users.db.restore.tmp").exists()


def test_restore_refuses_sha256_mismatch(dirs):
    data, snap_dir = dirs
    local = data / "users.db"
    _make_db(local, rows=5)
    P.snapshot(local, snap_dir)
    mpath = snap_dir / "users.manifest.json"
    m = json.loads(mpath.read_text(encoding="utf-8"))
    m["sha256"] = "0" * 64
    m["snapshot_at"] = "2999-01-01T00:00:00+00:00"
    mpath.write_text(json.dumps(m), encoding="utf-8")
    _age_local_db(local)

    assert P.restore_if_newer(local, snap_dir / "users.db") == P.CORRUPT
    assert _count(local) == 5


def test_restore_skips_when_not_newer(dirs):
    data, snap_dir = dirs
    local = data / "users.db"
    _make_db(local, rows=5)
    P.snapshot(local, snap_dir)
    time.sleep(1.1)  # 确保 mtime 与 snapshot_at 不同秒
    conn = sqlite3.connect(str(local))
    conn.execute("INSERT INTO users (name) VALUES ('newer')")
    conn.commit()
    conn.close()

    assert P.restore_if_newer(local, snap_dir / "users.db") == P.NOT_NEWER
    assert _count(local) == 6                                   # 本地更新保留


def test_restore_no_snapshot(tmp_path):
    assert P.restore_if_newer(tmp_path / "d" / "users.db", tmp_path / "s" / "users.db") == P.NO_SNAPSHOT


def test_restore_to_missing_local(dirs):
    """容器重建后本地 users.db 缺失：快照应直接还原"""
    data, snap_dir = dirs
    local = data / "users.db"
    _make_db(local, rows=4)
    P.snapshot(local, snap_dir)
    local.unlink()
    assert P.restore_if_newer(local, snap_dir / "users.db") == P.RESTORED
    assert _count(local) == 4


def test_restore_redeploy_scenario_uses_row_counts(dirs):
    """重新部署：新镜像自带 users.db 的 mtime 比快照新，但行数更少（无新注册用户）→ 仍应还原。

    仅比 mtime 会让新注册用户"回退"到镜像版本；按表行数比较可识别这种情况。
    """
    data, snap_dir = dirs
    local = data / "users.db"
    _make_db(local, rows=10)
    P.snapshot(local, snap_dir)
    # 模拟新镜像：用"种子"库覆盖本地（5 行、mtime=现在）
    local.unlink()
    _make_db(local, rows=5)
    assert local.stat().st_mtime >= snap_dir.joinpath("users.db").stat().st_mtime

    assert P.restore_if_newer(local, snap_dir / "users.db") == P.RESTORED
    assert _count(local) == 10


def test_restore_local_with_newer_wal_is_kept(dirs):
    """本地有未 checkpoint 的 WAL（更新）→ 不还原"""
    data, snap_dir = dirs
    local = data / "users.db"
    _make_db(local, rows=3)
    P.snapshot(local, snap_dir)
    _age_local_db(local)
    (data / "users.db-wal").write_bytes(b"w")  # mtime=现在
    assert P.restore_if_newer(local, snap_dir / "users.db") == P.NOT_NEWER
    assert _count(local) == 3


# ----------------------------------------------------------------------------
# manifest
# ----------------------------------------------------------------------------

def test_manifest_contents(dirs):
    data, snap_dir = dirs
    local = data / "users.db"
    _make_db(local, rows=4, user_version=3)
    m = P.snapshot(local, snap_dir, reason="unit")
    for key in ("name", "source", "hostname", "pid", "started_at", "snapshot_at", "reason",
                "sha256", "size_bytes", "user_version", "tables", "row_total"):
        assert key in m, key
    assert m["name"] == "users" and m["reason"] == "unit"
    assert m["tables"] == {"users": 4, "login_history": 0}
    assert m["row_total"] == 4
    assert m["user_version"] == 3
    assert m["sha256"] == P._sha256_file(snap_dir / "users.db")
    assert m["size_bytes"] == (snap_dir / "users.db").stat().st_size
    assert m["source"] == str(local)

    on_disk = json.loads((snap_dir / "users.manifest.json").read_text(encoding="utf-8"))
    assert on_disk == m

    # 快照文件为单文件 DELETE 日志模式（不依赖 -wal/-shm）
    conn = sqlite3.connect(str(snap_dir / "users.db"))
    try:
        assert conn.execute("PRAGMA journal_mode").fetchone()[0].lower() == "delete"
    finally:
        conn.close()


def test_snapshot_skips_missing_local(dirs):
    data, snap_dir = dirs
    assert P.snapshot(data / "nope.db", snap_dir) is None
    assert not snap_dir.exists() or not any(snap_dir.iterdir())


def test_default_targets(tmp_path, monkeypatch):
    users = tmp_path / "x" / "users.db"
    monkeypatch.setenv("QI_USERS_DB", str(users))
    monkeypatch.delenv("QI_SNAP_INCLUDE_QI", raising=False)
    t = P.default_targets()
    assert set(t) == {"users", "audit"}
    assert Path(t["users"]) == users
    assert Path(t["audit"]).name == "audit.db"
    monkeypatch.setenv("QI_SNAP_INCLUDE_QI", "1")
    assert "qi_data" in P.default_targets()
    assert "qi_data" not in P.default_targets(include_qi=False)


# ----------------------------------------------------------------------------
# ensure_qi_data_db（A12 / A4）
# ----------------------------------------------------------------------------

def test_ensure_qi_data_db_decompresses_gz(tmp_path):
    data = tmp_path / "data"
    data.mkdir()
    seed = tmp_path / "seed.db"
    _make_big_db(seed)
    _gzip_to(seed, data / "qi_data_db.gz")
    db = data / "qi_data.db"

    assert P.ensure_qi_data_db(db) is True
    assert db.stat().st_size >= P.QI_DATA_MIN_BYTES
    assert _count(db, "t") == 20
    assert not (data / "qi_data.db.tmp").exists()


def test_ensure_qi_data_db_ready_db_is_untouched(tmp_path):
    db = tmp_path / "data" / "qi_data.db"
    _make_big_db(db)
    before = db.stat().st_mtime_ns
    assert P.ensure_qi_data_db(db) is True
    assert db.stat().st_mtime_ns == before                       # 已就绪 → 不改写


def test_ensure_qi_data_db_fails_without_gz_and_no_fake_data(tmp_path):
    data = tmp_path / "data"
    db = data / "qi_data.db"
    assert P.ensure_qi_data_db(db) is False
    assert not db.exists()                                      # A4：不再合成随机游走假数据
    assert P.ensure_qi_data_db(db) is False                     # 冷却期内仍 False，且不抛异常


def test_ensure_qi_data_db_replaces_tiny_placeholder(tmp_path):
    """LFS 指针（<1MB）应被解压结果覆盖"""
    data = tmp_path / "data"
    db = data / "qi_data.db"
    db.parent.mkdir(parents=True)
    db.write_text("version https://git-lfs.github.com/spec/v1\n", encoding="utf-8")
    seed = tmp_path / "seed.db"
    _make_big_db(seed)
    _gzip_to(seed, data / "qi_data_db.gz")

    assert P.ensure_qi_data_db(db) is True
    assert db.stat().st_size >= P.QI_DATA_MIN_BYTES
    assert _count(db, "t") == 20


def test_ensure_qi_data_db_corrupt_gz_fails_cleanly(tmp_path):
    data = tmp_path / "data"
    data.mkdir()
    (data / "qi_data_db.gz").write_bytes(b"\x1f\x8b\x08\x00" + b"garbage" * 50)
    db = data / "qi_data.db"
    assert P.ensure_qi_data_db(db) is False
    assert not db.exists()
    assert not (data / "qi_data.db.tmp").exists()               # 失败不留半成品


def test_ensure_qi_data_db_rejects_non_sqlite_payload(tmp_path):
    data = tmp_path / "data"
    data.mkdir()
    (data / "qi_data_db.gz").write_bytes(gzip.compress(b"y" * 2_000_000))
    assert P.ensure_qi_data_db(data / "qi_data.db") is False
    assert not (data / "qi_data.db").exists()


def test_resolve_qi_gz_path_sits_next_to_db(tmp_path):
    assert P.resolve_qi_gz_path(tmp_path / "d" / "qi_data.db") == tmp_path / "d" / "qi_data_db.gz"


# ----------------------------------------------------------------------------
# SnapshotService
# ----------------------------------------------------------------------------

@pytest.fixture
def service_env(tmp_path, monkeypatch):
    monkeypatch.setattr(P, "_SERVICE", None)
    monkeypatch.setenv("QI_PERSIST", "snapshot")
    monkeypatch.setenv("QI_SNAP_DIR", str(tmp_path / "snap"))
    monkeypatch.setenv("QI_SNAP_INTERVAL", "3600")
    users = tmp_path / "data" / "users.db"
    _make_db(users, rows=2)
    monkeypatch.setenv("QI_USERS_DB", str(users))
    yield tmp_path
    svc = P.get_snapshot_service()
    if svc is not None:
        atexit.unregister(svc.final_snapshot)
        svc.stop()


def test_start_snapshot_service_disabled_by_default(tmp_path, monkeypatch):
    monkeypatch.setattr(P, "_SERVICE", None)
    monkeypatch.delenv("QI_PERSIST", raising=False)
    assert P.persistence_enabled() is False
    assert P.start_snapshot_service() is None
    assert P.get_snapshot_service() is None


def test_start_snapshot_service_enables_info_logging(service_env):
    """容器日志可见性：root 默认 WARNING，快照服务的 INFO 行默认不可见；
    start_snapshot_service 把本模块 logger 调到 INFO（便于从容器日志核对 dirty/startup/periodic）。"""
    import logging
    old = P.logger.level
    P.logger.setLevel(logging.WARNING)
    try:
        svc = P.start_snapshot_service()
        assert svc is not None
        assert P.logger.level == logging.INFO
    finally:
        P.logger.setLevel(old)


def test_snapshot_service_starts_once_per_process(service_env):
    s1 = P.start_snapshot_service()
    s2 = P.start_snapshot_service()
    assert s1 is not None and s1 is s2
    assert P.get_snapshot_service() is s1
    assert s1.interval == 3600.0
    assert s1._thread is not None and s1._thread.daemon

    results = s1.snapshot_all("manual")
    assert results["users"] == "ok"
    assert results["audit"] == "skipped"                        # 本地不存在 → 跳过
    assert (service_env / "snap" / "users.db").is_file()
    assert (service_env / "snap" / "users.manifest.json").is_file()


def test_snapshot_service_respects_deadline(service_env):
    svc = P.start_snapshot_service()
    assert svc is not None
    res = svc.snapshot_all("manual", deadline=time.monotonic() - 1.0)
    assert res["users"] == "skipped:deadline"
    res_ok = svc.snapshot_all("manual", deadline=time.monotonic() + 10)
    assert res_ok["users"] == "ok"


def test_snap_interval_default_60(monkeypatch):
    monkeypatch.delenv("QI_SNAP_INTERVAL", raising=False)
    assert P.snap_interval() == 60.0
    monkeypatch.setenv("QI_SNAP_INTERVAL", "120")
    assert P.snap_interval() == 120.0
    for bad in ("0", "-5", "abc"):
        monkeypatch.setenv("QI_SNAP_INTERVAL", bad)
        assert P.snap_interval() == 60.0


def test_snap_check_interval_default_5(monkeypatch):
    monkeypatch.delenv("QI_SNAP_CHECK_INTERVAL", raising=False)
    assert P.snap_check_interval() == 5.0
    monkeypatch.setenv("QI_SNAP_CHECK_INTERVAL", "2.5")
    assert P.snap_check_interval() == 2.5
    for bad in ("0", "-1", "abc"):
        monkeypatch.setenv("QI_SNAP_CHECK_INTERVAL", bad)
        assert P.snap_check_interval() == 5.0


def test_snapshot_service_dirty_snapshot_on_write(tmp_path):
    """变化驱动：写入后 <= check_interval 级拍 reason=dirty（远小于周期 interval）；无变动不拍 dirty。"""
    local = tmp_path / "users.db"
    _make_db(local, rows=3)
    snap_dir = tmp_path / "snap"
    svc = P.SnapshotService({"users": local}, snap_dir, interval=3600, check_interval=0.15)
    try:
        svc.start()
        mpath = snap_dir / "users.manifest.json"
        deadline = time.monotonic() + 5.0
        m = None
        while time.monotonic() < deadline:
            if mpath.is_file():
                m = json.loads(mpath.read_text(encoding="utf-8"))
                if m.get("reason") == "startup":
                    break
            time.sleep(0.05)
        assert m is not None and m["reason"] == "startup" and m["tables"]["users"] == 3

        # 无变动：等待若干 check tick 不应出现 dirty（interval=3600 → 也不会 periodic）
        time.sleep(0.8)
        m = json.loads(mpath.read_text(encoding="utf-8"))
        assert m["reason"] == "startup" and m["tables"]["users"] == 3

        # 写入一行（WAL 下先改 -wal；关闭时 checkpoint 改 main）→ dirty 快照
        t0 = time.monotonic()
        conn = sqlite3.connect(str(local))
        conn.execute("INSERT INTO users (name) VALUES ('dirty_row')")
        conn.commit()
        conn.close()
        deadline = time.monotonic() + 4.0
        while time.monotonic() < deadline:
            m = json.loads(mpath.read_text(encoding="utf-8"))
            if m.get("reason") == "dirty" and m.get("tables", {}).get("users") == 4:
                break
            time.sleep(0.05)
        assert m["reason"] == "dirty" and m["tables"]["users"] == 4
        assert time.monotonic() - t0 < 4.0  # 远小于 interval=3600，证明确为变化驱动而非周期触发
    finally:
        atexit.unregister(svc.final_snapshot)
        svc.stop()
        svc._thread.join(timeout=2.0)


def test_snapshot_service_startup_and_periodic_snapshots(tmp_path):
    local = tmp_path / "users.db"
    _make_db(local, rows=3)
    snap_dir = tmp_path / "snap"
    svc = P.SnapshotService({"users": local}, snap_dir, interval=0.5)
    try:
        svc.start()
        mpath = snap_dir / "users.manifest.json"
        deadline = time.monotonic() + 5.0
        m = None
        while time.monotonic() < deadline:
            if mpath.is_file():
                m = json.loads(mpath.read_text(encoding="utf-8"))
                if m.get("reason") == "startup":
                    break
            time.sleep(0.05)
        assert m is not None and m["reason"] == "startup"
        assert m["tables"]["users"] == 3

        # 周期快照随后触发，reason 变为 periodic
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            m = json.loads(mpath.read_text(encoding="utf-8"))
            if m.get("reason") == "periodic":
                break
            time.sleep(0.1)
        assert m["reason"] == "periodic"

        # 启动后新写入的行无需重启也应被随后的周期快照捕获（验证 60s 级 RPO 机制）
        conn = sqlite3.connect(str(local))
        conn.execute("INSERT INTO users (name) VALUES ('after_startup')")
        conn.commit()
        conn.close()
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            m = json.loads(mpath.read_text(encoding="utf-8"))
            if m.get("reason") == "periodic" and m.get("tables", {}).get("users") == 4:
                break
            time.sleep(0.1)
        assert m["reason"] == "periodic" and m["tables"]["users"] == 4
    finally:
        atexit.unregister(svc.final_snapshot)
        svc.stop()
        svc._thread.join(timeout=2.0)


def test_snapshot_service_final_snapshot_never_raises(tmp_path, monkeypatch):
    monkeypatch.setattr(P, "_SERVICE", None)
    svc = P.SnapshotService({"users": tmp_path / "missing.db"}, tmp_path / "snap", interval=1)
    assert svc.final_snapshot("test") == {"users": "skipped"}
    assert svc.final_snapshot() == {"users": "skipped"}


def test_snapshot_service_no_snap_dir_returns_none(tmp_path, monkeypatch):
    monkeypatch.setattr(P, "_SERVICE", None)
    monkeypatch.setenv("QI_PERSIST", "snapshot")
    monkeypatch.delenv("QI_SNAP_DIR", raising=False)
    monkeypatch.setattr(P, "MNT_WORKSPACE", tmp_path / "nope")
    assert P.start_snapshot_service() is None
