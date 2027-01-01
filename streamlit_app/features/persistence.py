# -*- coding: utf-8 -*-
"""
QuantInsight Pro - 持久化快照（QI-DL-012）与 qi_data.db 启动准备（QI-DL-011）
==============================================================================

魔搭创空间容器存储是临时的：重建后容器内新注册的用户（users.db）会丢失。
创空间提供持久卷 /mnt/workspace（ossfs 挂载，锁语义不完整），**WAL 模式的 SQLite
不能直接放上去**。本模块实现"活跃库留本地盘 + 周期快照到持久卷 + 启动时若快照更新则还原"。

设计要点
- 默认完全关闭：``QI_PERSIST`` 未设置或为 ``none`` 时不做任何事，与今天行为一致。
- ``QI_PERSIST=snapshot`` 时启用：entrypoint（scripts/prepare_db.py）在 ``streamlit run``
  之前还原更新的快照；应用进程内后台线程启动即拍 startup 基线快照、**变化驱动**（每
  ``QI_SNAP_CHECK_INTERVAL`` 秒检查 ``main/-wal/-shm`` 指纹，有变动即拍 ``dirty``）并按
  ``QI_SNAP_INTERVAL`` 周期兜底 ``periodic``；退出时尽力做末次快照。
  （魔搭平台停机不投递可用 SIGTERM，无法依赖停机信号；变化驱动 + 启动还原把 RPO 压到秒级。）
- 快照单文件：对本地库开只读连接 ``backup()`` 到本地临时文件，转为 DELETE 日志模式
  （不依赖 -wal/-shm），再复制到持久卷 ``<name>.db.tmp`` → ``os.replace``，并写
  ``<name>.manifest.json``。
- 还原前多重门：快照比本地"更新"（见 ``_snapshot_is_newer``）+ sha256 校验（若 manifest
  提供）+ 对快照**本地副本**执行 ``PRAGMA integrity_check`` 为 ok，再用 ``backup()``
  还原到本地 ``.tmp`` → ``os.replace``。不在 ossfs 上直接打开 SQLite。
- 所有异常只记日志、返回状态码，绝不向上抛到请求路径。

环境变量
=====================  ======  ======================================================
名称                   默认    含义
=====================  ======  ======================================================
QI_PERSIST             none    none=完全关闭；snapshot=启用（还原 + 周期快照 + 末次快照）
QI_SNAP_DIR            (空)    快照目录；空则自动探测 /mnt/workspace/qi/snap
QI_SNAP_INTERVAL       60      周期快照间隔（秒）
QI_SNAP_CHECK_INTERVAL 5       变化检测间隔（秒）：见 targets 的 main/-wal/-shm 指纹有变动即拍 dirty
QI_SNAP_INCLUDE_QI     0       1 时把 qi_data.db 也纳入快照（行情库默认继续镜像分发）
=====================  ======  ======================================================
"""

from __future__ import annotations

import atexit
import gzip
import hashlib
import json
import logging
import os
import shutil
import signal
import socket
import sqlite3
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Mapping, Optional

logger = logging.getLogger(__name__)

# qi_data.db 低于此字节数视为无效（LFS 指针 / 截断），需要解压
QI_DATA_MIN_BYTES = 1_000_000
# 退出时末次快照的时间预算（秒）
FINAL_SNAPSHOT_BUDGET_S = 3.0
# 解压失败后的重试冷却（秒）：避免每次 Streamlit rerun 都重新解压一遍
_FAIL_RETRY_COOLDOWN_S = 60.0
# 魔搭创空间持久卷（模块常量便于测试替换）
MNT_WORKSPACE = Path("/mnt/workspace")

# restore_if_newer 返回的状态码
RESTORED = "restored"
NO_SNAPSHOT = "skip:no_snapshot"
NOT_NEWER = "skip:not_newer"
CORRUPT = "skip:corrupt"
RESTORE_ERROR = "error"

_MODULE_LOADED_AT = time.time()


# ============================================================================
# 小工具
# ============================================================================

def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _parse_iso_to_epoch(value) -> Optional[float]:
    try:
        dt = datetime.fromisoformat(str(value))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.timestamp()
    except Exception:
        return None


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def _dir_is_writable(d: Path) -> bool:
    """实际写一个临时文件验证可写（os.access 在 root / 挂载卷下不可靠）"""
    try:
        d.mkdir(parents=True, exist_ok=True)
        probe = d / f".write_test_{os.getpid()}.tmp"
        with open(probe, "wb") as f:
            f.write(b"ok")
        probe.unlink(missing_ok=True)
        return True
    except OSError as e:
        logger.info("[persistence] 目录不可写 %s: %s", d, e)
        return False


def _process_start_epoch() -> Optional[float]:
    """本进程真实启动时间（Linux /proc）；不可用时返回 None"""
    try:
        with open("/proc/self/stat", "r", encoding="utf-8") as f:
            fields = f.read().rsplit(")", 1)[1].split()
        starttime_ticks = float(fields[19])  # 第 22 个字段（state 为第 3 个 → 去掉 pid/comm 后索引 19）
        clk_tck = os.sysconf("SC_CLK_TCK")
        with open("/proc/stat", "r", encoding="utf-8") as f:
            for line in f:
                if line.startswith("btime"):
                    return float(line.split()[1]) + starttime_ticks / clk_tck
    except Exception:
        pass
    return None


def _process_start_iso() -> str:
    ts = _process_start_epoch()
    if ts is None:
        ts = _MODULE_LOADED_AT
    return datetime.fromtimestamp(ts, tz=timezone.utc).isoformat(timespec="seconds")


def _write_json_atomic(path: Path, obj) -> None:
    tmp = path.with_name(path.name + ".tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False, indent=2, sort_keys=True)
        f.flush()
        try:
            os.fsync(f.fileno())
        except OSError:
            pass
    os.replace(tmp, path)


def _remove_sidecars(db_path: Path) -> None:
    """删除 -wal / -shm：主文件被替换后，旧 sidecar 与之不匹配会损坏库"""
    for suffix in ("-wal", "-shm"):
        try:
            db_path.with_name(db_path.name + suffix).unlink(missing_ok=True)
        except OSError:
            pass


def _open_ro(path: Path) -> sqlite3.Connection:
    """只读 URI 连接（跨平台：Path.as_uri() 处理盘符/中文/空格）"""
    conn = sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True, timeout=5)
    conn.execute("PRAGMA busy_timeout=5000")
    return conn


# ============================================================================
# 配置 / 路径
# ============================================================================

def persistence_enabled() -> bool:
    return os.environ.get("QI_PERSIST", "none").strip().lower() == "snapshot"


def snap_interval() -> float:
    try:
        v = float(os.environ.get("QI_SNAP_INTERVAL", "60"))
        return v if v > 0 else 60.0
    except ValueError:
        return 60.0


def snap_check_interval() -> float:
    """变化检测间隔（秒）：默认 5s；非法/<=0 回退 5s。"""
    try:
        v = float(os.environ.get("QI_SNAP_CHECK_INTERVAL", "5"))
        return v if v > 0 else 5.0
    except ValueError:
        return 5.0


def _db_fingerprint(path: Path) -> tuple:
    """目标库 main/-wal/-shm 三文件的 (mtime_ns, size) 指纹（WAL 模式写入只改 -wal，必须带 sidecar）。"""
    parts = []
    for suffix in ("", "-wal", "-shm"):
        p = path.with_name(path.name + suffix)
        try:
            st = p.stat()
            parts.append((st.st_mtime_ns, st.st_size))
        except OSError:
            parts.append(None)
    return tuple(parts)


def include_qi_in_snapshot() -> bool:
    return os.environ.get("QI_SNAP_INCLUDE_QI", "0").strip().lower() in ("1", "true", "yes", "on")


def resolve_snap_dir() -> Optional[Path]:
    """快照目录：QI_SNAP_DIR 优先；否则 /mnt/workspace 存在且可写 → /mnt/workspace/qi/snap；否则 None"""
    env = os.environ.get("QI_SNAP_DIR", "").strip()
    if env:
        p = Path(os.path.expanduser(env))
        return p if _dir_is_writable(p) else None
    mnt = MNT_WORKSPACE
    if mnt.is_dir():
        p = mnt / "qi" / "snap"
        return p if _dir_is_writable(p) else None
    return None


def snap_path_for(name: str, snap_dir) -> Path:
    return Path(snap_dir) / f"{name}.db"


def manifest_path_for(name: str, snap_dir) -> Path:
    return Path(snap_dir) / f"{name}.manifest.json"


def default_targets(include_qi: Optional[bool] = None) -> dict:
    """默认快照目标：users.db 必须；audit.db 若存在；qi_data.db 可选。

    始终列出 audit：启动还原时本地可能不存在而快照存在；``snapshot()`` 对不存在的本地库会跳过。
    audit 路径复用 ``db.config.resolve_audit_db_path()``（``QI_AUDIT_DB`` 可覆盖），与审计 sink 写入位置一致。
    """
    from auth.database import resolve_users_db_path  # 延迟导入：auth 不依赖本模块，无环
    from features.sqlite_data_layer import resolve_db_path
    from db.config import resolve_audit_db_path

    users = Path(resolve_users_db_path())
    targets = {"users": users, "audit": Path(resolve_audit_db_path())}
    if include_qi if include_qi is not None else include_qi_in_snapshot():
        targets["qi_data"] = Path(resolve_db_path())
    return targets


# ============================================================================
# SQLite 辅助
# ============================================================================

def _integrity_ok(path: Path) -> bool:
    """PRAGMA integrity_check 为 ok 才返回 True；文件损坏导致 SQLite 抛异常也视为不通过"""
    conn = None
    try:
        conn = sqlite3.connect(str(path), timeout=5)
        rows = conn.execute("PRAGMA integrity_check").fetchall()
        return bool(rows) and rows[0][0] == "ok"
    except sqlite3.Error as e:
        logger.warning("[persistence] integrity_check 异常 %s: %s", path, e)
        return False
    finally:
        if conn is not None:
            conn.close()
        _remove_sidecars(path)


def _db_info(path: Path) -> dict:
    """user_version + 各表行数（用于 manifest 与"快照是否更新"判定）"""
    conn = sqlite3.connect(str(path), timeout=5)
    try:
        user_version = int(conn.execute("PRAGMA user_version").fetchone()[0])
        tables = {}
        names = [r[0] for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY name")]
        for name in names:
            tables[name] = int(conn.execute(f'SELECT COUNT(*) FROM "{name}"').fetchone()[0])
        return {"user_version": user_version, "tables": tables}
    finally:
        conn.close()
        _remove_sidecars(path)


class _DeadlineExceeded(Exception):
    pass


def _backup_file(src_path: Path, dst_path: Path, *, deadline: Optional[float] = None,
                 journal_mode_delete: bool = True) -> None:
    """sqlite3.Connection.backup()：src（只读）→ dst；分页进行以便响应 deadline。

    backup 结束后把 dst 切到 DELETE 日志模式，使快照文件为单文件、不依赖 -wal/-shm。
    """
    dst_path.unlink(missing_ok=True)
    _remove_sidecars(dst_path)

    def _progress(_status, _remaining, _total):
        if deadline is not None and time.monotonic() > deadline:
            raise _DeadlineExceeded()

    src = _open_ro(src_path)
    dst = sqlite3.connect(str(dst_path))
    try:
        src.backup(dst, pages=256, progress=_progress)
        dst.commit()
        if journal_mode_delete:
            mode = dst.execute("PRAGMA journal_mode=DELETE").fetchone()
            if not mode or str(mode[0]).lower() != "delete":
                logger.warning("[persistence] 快照副本未能切换到 DELETE 日志模式: %s", mode)
            dst.commit()
    finally:
        dst.close()
        src.close()


# ============================================================================
# 还原：restore_if_newer
# ============================================================================

def read_manifest(manifest_path) -> Optional[dict]:
    try:
        with open(manifest_path, "r", encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else None
    except Exception:
        return None


def _snapshot_epoch(snap_path: Path) -> float:
    """快照时间：manifest.snapshot_at 优先，否则快照文件 mtime"""
    try:
        m = read_manifest(snap_path.with_suffix(".manifest.json")) or {}
        ts = _parse_iso_to_epoch(m.get("snapshot_at")) if m.get("snapshot_at") else None
        if ts:
            return ts
    except Exception:
        pass
    try:
        return snap_path.stat().st_mtime
    except OSError:
        return float("-inf")


def _local_epoch(local_path: Path) -> float:
    """本地库最新写入时间：主文件与 -wal 取最大（有未 checkpoint 的 WAL 说明本地更新）"""
    ts = float("-inf")
    for p in (local_path, local_path.with_name(local_path.name + "-wal")):
        try:
            ts = max(ts, p.stat().st_mtime)
        except OSError:
            pass
    return ts


def _snapshot_is_newer(snap_path: Path, local_path: Path) -> bool:
    """快照是否比本地"更新"。

    两条判定任一成立即视为更新：
    1. 时间：manifest.snapshot_at（或快照 mtime）> 本地主文件/-wal mtime。
    2. 行数：manifest.tables 中任一表的行数 > 本地同表行数。
       必要性：重新部署会生成新镜像，镜像自带 users.db 的 mtime 晚于上次快照但内容是旧的，
       仅比 mtime 会让新注册用户"回退"；按表行数比较能识别"快照里有本地没有的行"。
    （管理员删用户导致快照行数更少的情形不会触发还原——本地为准。）
    """
    try:
        if _snapshot_epoch(snap_path) > _local_epoch(local_path):
            return True
        manifest = read_manifest(snap_path.with_suffix(".manifest.json")) or {}
        snap_tables = manifest.get("tables") or {}
        if not snap_tables:
            return False
        if not local_path.is_file():
            return True
        local_tables = _db_info(local_path).get("tables", {})
        return any(int(n) > int(local_tables.get(t, 0)) for t, n in snap_tables.items())
    except Exception as e:
        logger.warning("[persistence] 新旧判定异常，保守不还原: %s", e)
        return False


def restore_if_newer(local_path, snap_path) -> str:
    """若快照存在且比本地新，且 integrity_check 通过，则还原到本地。返回状态码。

    流程：快照拷到本地副本 → sha256（若 manifest 提供）→ integrity_check → backup() 到
    ``<local>.tmp`` → ``os.replace`` → 清理旧 -wal/-shm。所有异常吞掉并返回 ``error``。
    """
    local_path, snap_path = Path(local_path), Path(snap_path)
    try:
        if not snap_path.is_file():
            return NO_SNAPSHOT
        if not _snapshot_is_newer(snap_path, local_path):
            return NOT_NEWER

        local_path.parent.mkdir(parents=True, exist_ok=True)
        copy_tmp = local_path.with_name(local_path.name + ".restore.tmp")
        out_tmp = local_path.with_name(local_path.name + ".tmp")
        try:
            shutil.copyfile(snap_path, copy_tmp)

            manifest = read_manifest(snap_path.with_suffix(".manifest.json")) or {}
            expected = manifest.get("sha256")
            if expected:
                actual = _sha256_file(copy_tmp)
                if actual != expected:
                    logger.error("[persistence] 快照 sha256 不匹配，拒绝还原 %s (expect=%s got=%s)",
                                 snap_path, expected[:12], actual[:12])
                    return CORRUPT

            if not _integrity_ok(copy_tmp):
                logger.error("[persistence] 快照副本 integrity_check 未通过，拒绝还原 %s", snap_path)
                return CORRUPT

            _backup_file(copy_tmp, out_tmp, journal_mode_delete=False)
            os.replace(out_tmp, local_path)
            _remove_sidecars(local_path)
        finally:
            copy_tmp.unlink(missing_ok=True)
            out_tmp.unlink(missing_ok=True)
            _remove_sidecars(copy_tmp)

        logger.info("[persistence] 已从快照还原 %s <- %s (snapshot_at=%s, tables=%s)",
                    local_path, snap_path, manifest.get("snapshot_at"), manifest.get("tables"))
        return RESTORED
    except Exception as e:
        logger.error("[persistence] 还原失败 %s <- %s: %s", local_path, snap_path, e)
        return RESTORE_ERROR


# ============================================================================
# 快照：snapshot + manifest
# ============================================================================

def snapshot(local_path, snap_dir, *, reason: str = "periodic",
             deadline: Optional[float] = None) -> Optional[dict]:
    """对本地库做一致性快照到 snap_dir。返回 manifest dict；跳过/失败返回 None（只记日志）。

    步骤：只读连接 backup() → 本地 ``.snap.tmp`` → 切 DELETE 日志模式 → integrity_check →
    收集 manifest → 复制到 ``snap/<name>.db.tmp`` → ``os.replace`` → 原子写 manifest。
    """
    local_path, snap_dir = Path(local_path), Path(snap_dir)
    name = local_path.stem
    if not local_path.is_file():
        logger.debug("[persistence] 本地库不存在，跳过快照 %s", local_path)
        return None

    local_tmp = local_path.with_name(local_path.name + ".snap.tmp")
    remote_tmp = snap_dir / f"{name}.db.tmp"
    try:
        snap_dir.mkdir(parents=True, exist_ok=True)
        _backup_file(local_path, local_tmp, deadline=deadline)
        if not _integrity_ok(local_tmp):
            raise RuntimeError("本地快照副本 integrity_check 未通过")

        info = _db_info(local_tmp)
        manifest = {
            "name": name,
            "source": str(local_path),
            "hostname": socket.gethostname(),
            "pid": os.getpid(),
            "started_at": _process_start_iso(),
            "snapshot_at": _utc_now_iso(),
            "reason": reason,
            "sha256": _sha256_file(local_tmp),
            "size_bytes": local_tmp.stat().st_size,
            "user_version": info["user_version"],
            "tables": info["tables"],
            "row_total": sum(info["tables"].values()),
        }

        shutil.copyfile(local_tmp, remote_tmp)
        try:
            with open(remote_tmp, "rb") as f:
                os.fsync(f.fileno())
        except OSError:
            pass  # ossfs 可能不支持 fsync；os.replace 的可见性由探针 E2 实证
        os.replace(remote_tmp, snap_path_for(name, snap_dir))
        _write_json_atomic(manifest_path_for(name, snap_dir), manifest)

        logger.info("[persistence] 快照完成 %s (%s, %d bytes, rows=%d, reason=%s)",
                    name, manifest["snapshot_at"], manifest["size_bytes"], manifest["row_total"], reason)
        return manifest
    except _DeadlineExceeded:
        logger.warning("[persistence] 快照超预算放弃 %s", name)
        return None
    except Exception as e:
        logger.error("[persistence] 快照失败 %s -> %s: %s", local_path, snap_dir, e)
        return None
    finally:
        local_tmp.unlink(missing_ok=True)
        _remove_sidecars(local_tmp)
        remote_tmp.unlink(missing_ok=True)


# ============================================================================
# qi_data.db 统一入口（A12 / A4）
# ============================================================================

class DataNotReadyError(RuntimeError):
    """qi_data.db 未就绪且无法从 qi_data_db.gz 解压。不再合成随机游走假数据（A4）。"""


_ENSURED_PATH: Optional[Path] = None
_ENSURE_LOCK = threading.Lock()
_LAST_FAIL_AT = 0.0


def resolve_qi_gz_path(db_path=None) -> Path:
    from features.sqlite_data_layer import resolve_db_path
    db = Path(db_path) if db_path else resolve_db_path()
    return db.with_name("qi_data_db.gz")


def _db_is_ready(db_path: Path, min_bytes: int) -> bool:
    try:
        return db_path.is_file() and db_path.stat().st_size >= min_bytes
    except OSError:
        return False


def _assert_sqlite_openable(path: Path) -> None:
    """轻量校验：合法 SQLite 文件头且 sqlite_master 可读（不做全量 quick_check，避免新增失败面）"""
    conn = sqlite3.connect(str(path), timeout=5)
    try:
        conn.execute("SELECT count(*) FROM sqlite_master").fetchone()
    finally:
        conn.close()
        _remove_sidecars(path)


def ensure_qi_data_db(db_path=None, gz_path=None, *, min_bytes: int = QI_DATA_MIN_BYTES) -> bool:
    """统一入口：``qi_data.db`` 不存在或 < ``min_bytes`` 时从 ``qi_data_db.gz`` 解压。

    返回 True=就绪；False=未就绪（.gz 缺失 / 解压失败 / 结果过小 / 非 SQLite）。
    **不再合成假数据**：由调用方决定提示"数据未就绪"（app.py）或明确报错退出（entrypoint）。
    解压先写 ``.tmp`` 再 ``os.replace``；成功后进程级缓存，失败后冷却 60s 再重试。
    """
    global _ENSURED_PATH, _LAST_FAIL_AT
    from features.sqlite_data_layer import resolve_db_path

    db_path = Path(db_path) if db_path else resolve_db_path()
    gz_path = Path(gz_path) if gz_path else db_path.with_name("qi_data_db.gz")

    if _ENSURED_PATH is not None and _ENSURED_PATH == db_path:
        return _db_is_ready(db_path, min_bytes)

    with _ENSURE_LOCK:
        if _db_is_ready(db_path, min_bytes):
            _ENSURED_PATH = db_path
            return True
        if _LAST_FAIL_AT and time.monotonic() - _LAST_FAIL_AT < _FAIL_RETRY_COOLDOWN_S:
            return False
        if not gz_path.is_file():
            _LAST_FAIL_AT = time.monotonic()
            logger.error("[qi_data] %s 无效且压缩包 %s 不存在：行情数据未就绪", db_path, gz_path)
            return False

        db_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = db_path.with_name(db_path.name + ".tmp")
        try:
            with open(gz_path, "rb") as f_in, open(tmp, "wb") as f_out:
                shutil.copyfileobj(gzip.GzipFile(fileobj=f_in), f_out, length=1024 * 1024)
                f_out.flush()
                os.fsync(f_out.fileno())
            size = tmp.stat().st_size
            if size < min_bytes:
                raise DataNotReadyError(f"解压结果仅 {size} 字节（< {min_bytes}）")
            _assert_sqlite_openable(tmp)
            os.replace(tmp, db_path)
            _remove_sidecars(db_path)
            _ENSURED_PATH = db_path
            logger.info("[qi_data] 已解压 %s -> %s (%d bytes)", gz_path, db_path, size)
            return True
        except Exception as e:
            _LAST_FAIL_AT = time.monotonic()
            logger.error("[qi_data] 解压失败（不再合成假数据）%s -> %s: %s", gz_path, db_path, e)
            return False
        finally:
            tmp.unlink(missing_ok=True)


# ============================================================================
# 后台快照服务（进程级一次）
# ============================================================================

class SnapshotService:
    """启动基线快照 + 周期快照 + 末次快照。所有异常只记日志。"""

    def __init__(self, targets: Mapping[str, Path], snap_dir, interval: float,
                 final_budget: float = FINAL_SNAPSHOT_BUDGET_S,
                 check_interval: Optional[float] = None):
        self.targets = {k: Path(v) for k, v in dict(targets).items()}
        self.snap_dir = Path(snap_dir)
        self.interval = float(interval)
        self.check_interval = float(check_interval) if check_interval and check_interval > 0 else snap_check_interval()
        self.final_budget = float(final_budget)
        self.last_results: dict = {}
        self.sigterm_installed = False
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._run_lock = threading.Lock()  # 避免周期快照与末次快照并发写同一目标

    # -- 生命周期 ---------------------------------------------------------
    def start(self) -> "SnapshotService":
        if self._thread is None:
            self._thread = threading.Thread(target=self._loop, name="qi-snapshot", daemon=True)
            self._thread.start()
            atexit.register(self.final_snapshot, "atexit")
            self._install_sigterm()
            logger.info("[persistence] 快照服务启动 interval=%ss targets=%s dir=%s sigterm=%s",
                        self.interval, sorted(self.targets), self.snap_dir, self.sigterm_installed)
        return self

    def stop(self) -> None:
        self._stop.set()

    def _fingerprints(self) -> dict:
        return {name: _db_fingerprint(path) for name, path in self.targets.items()}

    def _loop(self) -> None:
        # 启动即拍基线（后台线程执行，不阻塞 Streamlit 脚本）：
        # 缩小"首次周期快照前"的空窗，降低非优雅退出时的 RPO。
        try:
            self.snapshot_all("startup")
        except Exception as e:  # pragma: no cover - 防御
            logger.error("[persistence] 启动基线快照异常: %s", e)
        # 基线指纹在 startup 快照**之后**取：拍快照自身的只读连接会触碰 -shm/-wal（否则空转也判 dirty）
        last_fp = self._fingerprints()
        tick = min(self.check_interval, self.interval)
        last_periodic = time.monotonic()
        while not self._stop.wait(tick):
            try:
                fp = self._fingerprints()
                now = time.monotonic()
                dirty = fp != last_fp
                due = (now - last_periodic) >= self.interval
                if dirty or due:
                    # 有变动 → dirty（秒级 RPO）；无变动但周期到 → periodic（保持 manifest 新鲜度）
                    self.snapshot_all("dirty" if dirty else "periodic")
                    # 拍完后再取基线：拍快照期间的写入会在下一 tick 再触发 dirty
                    last_fp = self._fingerprints()
                    last_periodic = time.monotonic()
            except Exception as e:  # pragma: no cover - 防御
                logger.error("[persistence] 周期/变化快照异常: %s", e)

    # -- 快照 -------------------------------------------------------------
    def snapshot_all(self, reason: str = "manual", deadline: Optional[float] = None) -> dict:
        with self._run_lock:
            results = {}
            for name, path in self.targets.items():
                if deadline is not None and time.monotonic() > deadline:
                    results[name] = "skipped:deadline"
                    continue
                try:
                    results[name] = "ok" if snapshot(path, self.snap_dir, reason=reason, deadline=deadline) else "skipped"
                except Exception as e:  # pragma: no cover - snapshot 内部已吞异常
                    logger.error("[persistence] 快照异常 %s: %s", name, e)
                    results[name] = f"error:{type(e).__name__}"
            self.last_results = results
            logger.info("[persistence] snapshot_all reason=%s %s", reason, results)
            return results

    def final_snapshot(self, reason: str = "final") -> dict:
        """末次快照：预算 FINAL_SNAPSHOT_BUDGET_S 秒，超时放弃。绝不抛异常。"""
        try:
            return self.snapshot_all(reason, deadline=time.monotonic() + self.final_budget)
        except Exception as e:  # pragma: no cover - 防御
            logger.error("[persistence] 末次快照失败: %s", e)
            return {}

    # -- SIGTERM ----------------------------------------------------------
    def _install_sigterm(self) -> None:
        try:
            prev = signal.getsignal(signal.SIGTERM)

            def _handler(signum, frame):
                logger.warning("[persistence] 收到 SIGTERM，执行末次快照（预算 %.0fs）", self.final_budget)
                self.final_snapshot("sigterm")
                self._chain(signal.SIGTERM, prev, signum, frame)

            signal.signal(signal.SIGTERM, _handler)
            self.sigterm_installed = True
        except ValueError:
            # 非主线程：Streamlit 脚本在 ScriptRunnerThread 中执行，signal 只能在主线程注册。
            # 末次快照由 atexit 承担：Streamlit 自身的 SIGTERM handler 调 server.stop() 后进程正常退出。
            logger.info("[persistence] 非主线程，未注册 SIGTERM handler；末次快照依赖 atexit")
        except Exception as e:  # pragma: no cover - 防御
            logger.warning("[persistence] 注册 SIGTERM handler 失败: %s", e)

    @staticmethod
    def _chain(signum, prev, signum_arg, frame) -> None:
        if callable(prev):
            try:
                prev(signum_arg, frame)
                return
            except Exception:
                pass
        signal.signal(signum, signal.SIG_DFL)
        os.kill(os.getpid(), signum)


_SERVICE: Optional[SnapshotService] = None
_SERVICE_LOCK = threading.Lock()


def start_snapshot_service(targets=None, snap_dir=None, interval=None) -> Optional[SnapshotService]:
    """进程级只启动一次（模块级锁 + 标志；app.py 每次 rerun 重复调用是安全的）。

    ``QI_PERSIST`` != snapshot 时直接返回 None（完全关闭）；快照目录不可用时也返回 None。
    """
    global _SERVICE
    if not persistence_enabled():
        return None
    # 容器日志可见性：root 默认 WARNING，本模块 INFO 行（"快照服务启动"、"snapshot_all reason=..."、
    # "快照完成"）默认被过滤；调到 INFO 后可直接从容器日志核对 dirty/startup/periodic 是否触发。
    if logger.level == logging.NOTSET or logger.level > logging.INFO:
        logger.setLevel(logging.INFO)
    with _SERVICE_LOCK:
        if _SERVICE is not None:
            return _SERVICE
        sd = Path(snap_dir) if snap_dir else resolve_snap_dir()
        if sd is None:
            logger.warning("[persistence] QI_PERSIST=snapshot 但快照目录不可用"
                           "（QI_SNAP_DIR 未设且 /mnt/workspace 不可写），快照关闭")
            return None
        svc = SnapshotService(targets or default_targets(), sd, interval or snap_interval(),
                              check_interval=snap_check_interval())
        svc.start()
        _SERVICE = svc
        return svc


def get_snapshot_service() -> Optional[SnapshotService]:
    return _SERVICE
