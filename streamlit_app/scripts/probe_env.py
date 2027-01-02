#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""QuantInsight Pro - 运行环境探针（QI-DL-010）

entrypoint 最先调用（约 15 秒内完成，失败不阻塞启动）。结果打印到 stdout（进容器日志）并
追加到 <base>/qi/probe/history.jsonl（若可写）。本地开发机（无 /mnt/workspace）只打印跳过。

探针项
  E1 持久卷   /mnt/workspace 存在？可写？写 JSON 后读回；记录 hostname / 进程与系统启动时间 /
              pid / CPU 亲和数（E8 规格实证）/ MemTotal
  E2 ossfs    os.replace 原子性、fcntl.flock 可用性、os.fsync 是否报错、写入后 mtime 可见性
  E3 反例     在持久卷上建 WAL 模式 SQLite，2 写 + 1 读跑 3 秒，统计 locked / IOERR
  E9 预埋     出口 IP ×3、非 443 出网 TCP（8.8.8.8:53、1.1.1.1:80）、下载 1MB 测带宽
  包版本      requirements.txt 直接依赖 + 数据契约相关传递依赖的**实际安装版本**
              （QI-DL-006：镜像值由此回报，不再手查构建日志；QI-DL-017 据此钉版）

环境变量（测试钩子）
  QI_PROBE_DIR     覆盖探测基目录（默认 /mnt/workspace）
  QI_PROBE_NO_NET  1 = 跳过 E9

退出码: 0 完成/跳过；1 探针自身异常（entrypoint 忽略，不阻塞）
"""
from __future__ import annotations

import concurrent.futures as cf
import json
import os
import platform
import re
import shutil
import socket
import sqlite3
import sys
import threading
import time
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

DEFAULT_BASE = "/mnt/workspace"
E3_SECONDS = 3.0
NET_TIMEOUT = 3.0
DOWNLOAD_TIMEOUT = 5.0
NET_BUDGET = 10.0
DOWNLOAD_BYTES = 1_000_000
IP_URL = "https://api.ipify.org"
# 出口 IP 回显候选（2027-01-01 首次重建：api.ipify.org 被拒、speed.cloudflare.com 403——魔搭出网疑似有域名级
# 放行；国内回显服务按序尝试，第一个返回合法 IPv4 的作为主回显再采样 2 次）
IP_ECHO_URLS = (
    "https://myip.ipip.net",
    "https://ip.3322.net",
    "https://ifconfig.me/ip",
    "https://api.ip.sb/ip",
    IP_URL,
)
_IPV4_RE = re.compile(r"^\d{1,3}(?:\.\d{1,3}){3}$")
DOWNLOAD_URL = "https://speed.cloudflare.com/__down?bytes={n}"
TCP_TARGETS = {"tcp_8.8.8.8:53": ("8.8.8.8", 53), "tcp_1.1.1.1:80": ("1.1.1.1", 80)}

PROBE_VERSION = 7
# 回报的 QI_* 运行开关白名单——只放非敏感 flag，证明 Studio 明文变量真的注入了容器；
# 任何密钥类变量都不得加入（密钥只回报"是否存在"布尔，见 secret_env_presence）
QI_FLAG_KEYS = ("QI_PERSIST", "QI_SNAP_DIR", "QI_SNAP_INTERVAL", "QI_SNAP_INCLUDE_QI",
                "QI_DB_BACKEND", "QI_FIN_BOOTSTRAP", "QI_AUDIT_SINK", "QI_PROBE_DIR")
# QI-DL-042：只回报存在性（True/False），永不回报值——用于验证 Studio Secrets 真的以环境变量注入容器
# QI-DL-053（v7）：补 QI_PG_*_PW / QI_PG_RO_DSN 存在性布尔——证明容器内 PG 的 4 个口令与只读 DSN
# 由 Studio Secrets + entrypoint 正确注入（仍只回报 bool，绝不回报值）
SECRET_ENV_KEYS = ("QWEN_API_KEY", "SENSENOVA_API_KEY", "STEPFUN_API_KEY", "LONGCAT_API_KEY",
                   "SCNET_API_KEY", "LLM_API_KEY", "QVERIS_API_KEY", "QI_PG_DSN", "QI_PG_RO_DSN",
                   "QI_PG_ADMIN_PW", "QI_APP_PW", "QI_ETL_PW", "QI_RO_PW", "QI_SECRET_PROBE")


def qi_flags() -> dict:
    """当前进程里出现的 QI_* 运行开关（白名单），未设置的键不出现。"""
    return {k: os.environ[k] for k in QI_FLAG_KEYS if k in os.environ}


def secret_env_presence() -> dict:
    """密钥类环境变量是否存在（bool only，绝不返回值）。"""
    return {k: bool(os.environ.get(k, "").strip()) for k in SECRET_ENV_KEYS}
# 与数据契约（G7 dtype / Parquet 往返）绑定的传递依赖：不在 requirements.txt 里，但版本漂移会改变
# read_sql 的 dtype 与 Arrow 往返结果，必须一并回报（pyarrow 已于 QI-DL-017 钉版为直接依赖，随 requirements 段回报）
CONTRACT_EXTRA_PACKAGES = ("scipy", "tzdata")
# requirements.txt 缺失时的兜底清单（须与 streamlit_app/requirements.txt 的直接依赖一致）
FALLBACK_REQUIREMENTS = (
    "streamlit", "pandas", "numpy", "pyarrow", "sqlalchemy", "psycopg", "sqlglot", "plotly", "akshare",
    "matplotlib", "openpyxl", "snownlp", "jieba", "requests", "bcrypt", "rdflib", "xgboost",
    "scikit-learn", "shap", "python-docx", "reportlab",
)
_REQ_NAME_RE = re.compile(r"^([A-Za-z0-9][A-Za-z0-9._-]*)")


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _meminfo_total_kb() -> Optional[int]:
    try:
        with open("/proc/meminfo", "r", encoding="utf-8") as f:
            for line in f:
                if line.startswith("MemTotal:"):
                    return int(line.split()[1])
    except Exception:
        pass
    return None


def _boot_iso() -> Optional[str]:
    try:
        with open("/proc/stat", "r", encoding="utf-8") as f:
            for line in f:
                if line.startswith("btime"):
                    return datetime.fromtimestamp(float(line.split()[1]), tz=timezone.utc).isoformat(timespec="seconds")
    except Exception:
        pass
    return None


def _cpu_affinity() -> Optional[int]:
    try:
        return len(os.sched_getaffinity(0))
    except Exception:
        return None


# ============================================================================
# 包版本（QI-DL-006 / 017）
# ============================================================================

def requirement_names(path: Optional[Path] = None) -> list:
    """解析 requirements.txt 的发行包名：去注释 / 版本约束 / extras，名字归一到小写。

    ``path`` 缺省取 ``<app>/requirements.txt``（镜像内 ``/app/requirements.txt``）；
    文件不存在或为空时返回 ``[]``，由调用方退回 ``FALLBACK_REQUIREMENTS``。
    """
    if path is None:
        path = Path(__file__).resolve().parent.parent / "requirements.txt"
    try:
        text = Path(path).read_text(encoding="utf-8")
    except OSError:
        return []
    names = []
    for raw in text.splitlines():
        line = raw.split("#", 1)[0].strip()
        if not line or line.startswith(("-e ", "-r ", "--", "git+", "http://", "https://", "-")):
            continue
        m = _REQ_NAME_RE.match(line)
        if m:
            name = m.group(1).lower()
            if name not in names:
                names.append(name)
    return names


def _dist_version(name: str) -> Optional[str]:
    """读已安装版本：只查发行元数据，**不 import 包**（零副作用、毫秒级）；未安装 → None。"""
    try:
        from importlib import metadata
        return metadata.version(name)
    except Exception:
        return None


def package_versions(requirements: Optional[Path] = None) -> dict:
    """requirements.txt 直接依赖 + CONTRACT_EXTRA_PACKAGES 的实际安装版本。

    返回 ``{"requirements": str|None, "packages": {name: version|None}}``；
    ``requirements`` 是被解析文件的路径（None = 用了兜底清单）。
    """
    req_path = requirements if requirements is not None \
        else Path(__file__).resolve().parent.parent / "requirements.txt"
    names = requirement_names(req_path)
    used = str(req_path) if names else None
    if not names:
        names = list(FALLBACK_REQUIREMENTS)
    ordered = list(names) + [n for n in CONTRACT_EXTRA_PACKAGES if n not in names]
    return {"requirements": used, "packages": {n: _dist_version(n) for n in ordered}}


def resolve_base() -> Optional[Path]:
    env = os.environ.get("QI_PROBE_DIR", "").strip()
    if env:
        return Path(env)
    p = Path(DEFAULT_BASE)
    return p if p.is_dir() else None


def _probe_dir(base: Path) -> Path:
    return base / "qi" / "probe"


# ============================================================================
# E1 持久卷
# ============================================================================

def probe_e1(base: Path) -> dict:
    r = {
        "path": str(base),
        "exists": base.is_dir(),
        "writable": False,
        "roundtrip_ok": None,
        "file": None,
        "error": None,
        "hostname": socket.gethostname(),
        "probe_time": _now_iso(),
        "boot_time": _boot_iso(),
        "pid": os.getpid(),
        "cpu_affinity": _cpu_affinity(),
        "cpu_count_os": os.cpu_count(),
        "mem_total_kb": _meminfo_total_kb(),
        "uid": os.geteuid() if hasattr(os, "geteuid") else None,
    }
    if not r["exists"]:
        return r
    pdir = _probe_dir(base)
    try:
        pdir.mkdir(parents=True, exist_ok=True)
    except OSError as e:
        r["error"] = f"mkdir: {e}"
        return r
    # 写新文件之前先盘点旧文件：若本容器能看到上一次（重部署前）写的探针 JSON / history 行，
    # 就是"持久卷跨重部署保留"（E1 的后半句）的直接证据
    try:
        prior = sorted(p.name for p in pdir.glob("*.json") if not p.name.startswith("e2_"))
        r["prior_probe_files"] = prior[-10:]
        r["prior_probe_count"] = len(prior)
        hist = pdir / "history.jsonl"
        r["history_lines_before"] = (sum(1 for _ in hist.open("r", encoding="utf-8", errors="replace"))
                                     if hist.exists() else 0)
    except OSError as e:
        r["prior_probe_files_error"] = repr(e)
    r["writable"] = True

    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    target = pdir / f"{stamp}_{r['hostname']}_{r['pid']}.json"
    payload = {k: r[k] for k in ("hostname", "probe_time", "boot_time", "pid", "cpu_affinity",
                                  "cpu_count_os", "mem_total_kb", "uid")}
    payload["nonce"] = os.urandom(8).hex()
    try:
        target.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        back = json.loads(target.read_text(encoding="utf-8"))
        r["roundtrip_ok"] = back == payload
        r["file"] = str(target)
    except Exception as e:
        r["roundtrip_ok"] = False
        r["error"] = repr(e)
    return r


# ============================================================================
# E2 ossfs 语义
# ============================================================================

def probe_e2(base: Path) -> dict:
    d = _probe_dir(base)
    r = {"dir": str(d)}
    try:
        d.mkdir(parents=True, exist_ok=True)
    except OSError as e:
        r["skipped"] = f"mkdir: {e}"
        return r

    # a) os.replace 原子性：tmp → target 后 target 可读到新内容、tmp 消失、listdir 可见
    target, tmp = d / "e2_replace_target.json", d / "e2_replace.tmp"
    try:
        target.write_text("v1", encoding="utf-8")
        tmp.write_text("v2", encoding="utf-8")
        os.replace(tmp, target)
        r["os_replace"] = {
            "ok": True,
            "target_reads_v2": target.read_text(encoding="utf-8") == "v2",
            "tmp_gone": not tmp.exists(),
            "visible_in_listdir": target.name in os.listdir(d),
        }
    except Exception as e:
        r["os_replace"] = {"ok": False, "error": repr(e)}

    # b) fcntl.flock
    lock = d / "e2_flock.lock"
    try:
        import fcntl  # POSIX only
        with open(lock, "w", encoding="utf-8") as f:
            fcntl.flock(f.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            fcntl.flock(f.fileno(), fcntl.LOCK_UN)
        r["flock"] = {"ok": True}
    except ImportError as e:
        r["flock"] = {"ok": False, "error": f"ImportError: {e}"}
    except Exception as e:
        r["flock"] = {"ok": False, "error": repr(e)}

    # c) os.fsync
    binf = d / "e2_fsync.bin"
    try:
        with open(binf, "wb") as f:
            f.write(b"x" * 4096)
            os.fsync(f.fileno())
        r["fsync"] = {"ok": True}
    except Exception as e:
        r["fsync"] = {"ok": False, "error": repr(e)}

    # d) 写入后 mtime 可见性
    mf = d / "e2_mtime.txt"
    try:
        before = time.time()
        mf.write_text("m", encoding="utf-8")
        after = time.time()
        st = mf.stat()
        r["mtime"] = {
            "ok": True,
            "lag_s": round(st.st_mtime - before, 3),
            "in_window": (before - 2.0) <= st.st_mtime <= (after + 2.0),
            "visible_in_listdir": mf.name in os.listdir(d),
        }
    except Exception as e:
        r["mtime"] = {"ok": False, "error": repr(e)}

    for p in (target, tmp, lock, binf, mf):
        try:
            p.unlink(missing_ok=True)
        except OSError:
            pass
    return r


# ============================================================================
# E3 反例：持久卷上的 WAL SQLite
# ============================================================================

def _classify_sqlite_error(e: Exception, stats: dict, samples: set) -> None:
    msg = str(e).lower()
    if "locked" in msg or "busy" in msg:
        stats["locked"] += 1
    elif "i/o" in msg or "ioerr" in msg or "disk" in msg:
        stats["ioerr"] += 1
    else:
        stats["other"] += 1
    if len(samples) < 5:
        samples.add(f"{type(e).__name__}: {str(e)[:100]}")


def probe_e3(base: Path, seconds: float = E3_SECONDS) -> dict:
    d = _probe_dir(base) / f"e3_{int(time.time())}_{os.getpid()}"
    r = {"dir": str(d), "seconds": seconds, "writers": 2, "readers": 1}
    try:
        d.mkdir(parents=True, exist_ok=True)
    except OSError as e:
        r["skipped"] = f"mkdir: {e}"
        return r
    db = d / "wal_test.db"
    try:
        c = sqlite3.connect(str(db), timeout=2)
        mode = c.execute("PRAGMA journal_mode=WAL").fetchone()
        c.execute("CREATE TABLE t(id INTEGER PRIMARY KEY, v TEXT)")
        c.commit()
        c.close()
        r["journal_mode"] = mode[0] if mode else None
    except Exception as e:
        r["skipped"] = f"setup failed: {e!r}"
        shutil.rmtree(d, ignore_errors=True)
        return r

    stats = {"locked": 0, "ioerr": 0, "other": 0, "writes": 0, "reads": 0}
    samples: set = set()
    stats_lock = threading.Lock()
    stop = threading.Event()

    def _writer(idx: int) -> None:
        try:
            c = sqlite3.connect(str(db), timeout=0.05, isolation_level=None)
            c.execute("PRAGMA journal_mode=WAL")
            c.execute("PRAGMA busy_timeout=50")
            while not stop.is_set():
                try:
                    c.execute("INSERT INTO t(v) VALUES (?)", (f"w{idx}",))
                    with stats_lock:
                        stats["writes"] += 1
                except sqlite3.Error as e:
                    with stats_lock:
                        _classify_sqlite_error(e, stats, samples)
            c.close()
        except sqlite3.Error as e:
            with stats_lock:
                _classify_sqlite_error(e, stats, samples)

    def _reader() -> None:
        try:
            c = sqlite3.connect(str(db), timeout=0.05)
            c.execute("PRAGMA busy_timeout=50")
            while not stop.is_set():
                try:
                    c.execute("SELECT COUNT(*) FROM t").fetchone()
                    with stats_lock:
                        stats["reads"] += 1
                except sqlite3.Error as e:
                    with stats_lock:
                        _classify_sqlite_error(e, stats, samples)
            c.close()
        except sqlite3.Error as e:
            with stats_lock:
                _classify_sqlite_error(e, stats, samples)

    threads = [threading.Thread(target=_writer, args=(0,), daemon=True),
               threading.Thread(target=_writer, args=(1,), daemon=True),
               threading.Thread(target=_reader, daemon=True)]
    for t in threads:
        t.start()
    time.sleep(seconds)
    stop.set()
    for t in threads:
        t.join(timeout=5)

    r.update(stats)
    r["error_samples"] = sorted(samples)
    try:
        c = sqlite3.connect(str(db), timeout=2)
        r["rows_final"] = c.execute("SELECT COUNT(*) FROM t").fetchone()[0]
        r["integrity_check"] = c.execute("PRAGMA integrity_check").fetchone()[0]
        c.close()
    except Exception as e:
        r["rows_final"] = None
        r["integrity_check"] = f"error: {e!r}"
    r["locked_or_ioerr"] = (stats["locked"] + stats["ioerr"]) > 0
    shutil.rmtree(d, ignore_errors=True)
    return r


# ============================================================================
# E9 预埋：出网
# ============================================================================

def _net_task(kind: str, arg, timeout: float) -> dict:
    t0 = time.monotonic()
    try:
        if kind == "ip":
            with urllib.request.urlopen(IP_URL, timeout=timeout) as resp:
                ip = resp.read(64).decode("utf-8", "replace").strip()
            return {"ok": True, "ip": ip, "elapsed_s": round(time.monotonic() - t0, 3)}
        if kind == "ip_echo":
            url = arg
            with urllib.request.urlopen(url, timeout=timeout) as resp:
                ip = resp.read(128).decode("utf-8", "replace").strip()
            if not _IPV4_RE.match(ip):
                return {"ok": False, "ip": ip[:64], "error": "not an IPv4 literal",
                        "elapsed_s": round(time.monotonic() - t0, 3)}
            return {"ok": True, "ip": ip, "url": url, "elapsed_s": round(time.monotonic() - t0, 3)}
        if kind == "tcp":
            with socket.create_connection(arg, timeout=timeout):
                pass
            return {"ok": True, "elapsed_s": round(time.monotonic() - t0, 3)}
        if kind == "download":
            n = 0
            with urllib.request.urlopen(DOWNLOAD_URL.format(n=arg), timeout=DOWNLOAD_TIMEOUT) as resp:
                while True:
                    chunk = resp.read(65536)
                    if not chunk:
                        break
                    n += len(chunk)
            dt = time.monotonic() - t0
            return {"ok": True, "bytes": n, "elapsed_s": round(dt, 3),
                    "mbps": round(n * 8 / dt / 1e6, 2) if dt else None}
        return {"ok": False, "error": f"unknown task {kind}"}
    except Exception as e:
        return {"ok": False, "error": f"{type(e).__name__}: {str(e)[:120]}",
                "elapsed_s": round(time.monotonic() - t0, 3)}


def _run_tasks(tasks: dict, timeout: float, budget: float, workers: int = 8) -> dict:
    """并发执行 {name: (kind, arg)}，总预算 ``budget`` 秒；超预算的任务记为 timeout。"""
    out: dict = {}
    with cf.ThreadPoolExecutor(max_workers=min(workers, max(1, len(tasks)))) as ex:
        futs = {ex.submit(_net_task, kind, arg, timeout): name for name, (kind, arg) in tasks.items()}
        try:
            for f in cf.as_completed(futs, timeout=budget):
                out[futs[f]] = f.result()
        except cf.TimeoutError:
            pass
        for f, name in futs.items():
            if name not in out:
                out[name] = {"ok": False, "error": f"timeout: budget {budget}s exceeded"}
                f.cancel()
    return out


def probe_e9(timeout: float = NET_TIMEOUT, budget: float = NET_BUDGET,
             download_bytes: int = DOWNLOAD_BYTES, no_net: Optional[bool] = None,
             echo_urls=IP_ECHO_URLS) -> dict:
    if no_net is None:
        no_net = os.environ.get("QI_PROBE_NO_NET", "0").strip() == "1"
    if no_net:
        return {"skipped": True, "reason": "QI_PROBE_NO_NET=1"}

    # 1) 所有回显候选 + 非 443 TCP + 下载，一起并发
    tasks = {f"ip_echo_{u}": ("ip_echo", u) for u in echo_urls}
    tasks.update({name: ("tcp", addr) for name, addr in TCP_TARGETS.items()})
    tasks["download_1MB"] = ("download", download_bytes)
    out = _run_tasks(tasks, timeout, budget)

    # 2) 第一个可用的回显 → 再采样 2 次看出口 IP 是否固定（剩余预算内）
    primary = next((v["url"] for u in echo_urls if (v := out.get(f"ip_echo_{u}")) and v.get("ok")), None)
    out["egress_ip_primary_url"] = primary
    samples = [out[f"ip_echo_{primary}"]["ip"]] if primary else []
    if primary:
        more = _run_tasks({f"egress_ip_{i}": ("ip_echo", primary) for i in (2, 3)}, timeout, budget)
        out.update(more)
        samples += [v["ip"] for v in more.values() if v.get("ok") and v.get("ip")]
        out["egress_ip_1"] = out[f"ip_echo_{primary}"]

    ips = sorted(set(samples))
    return {"skipped": False, "budget_s": budget, "items": out, "egress_ips": ips,
            "egress_ip_samples": samples,
            "egress_ip_consistent": (len(ips) == 1) if ips else None}


# ============================================================================
# E4 / E5 快照耗时（不开 QI_PERSIST 也能测：用与 features/persistence.py 相同的 backup() + integrity_check）
# ============================================================================

E4_MAX_BYTES = 200 * 1024 * 1024      # 单库上限 200MB，超过跳过（探针不拖慢启动）
E5_BUDGET_S = 2.0                     # Spec §6.5 E5：冷启动还原 < 2s
E45_BUDGET_S = 15.0                   # E4/E5 整体预算：entrypoint 对探针 timeout 30s，E2/E3/E9 并发另计


def _integrity_ok(path: Path) -> Optional[str]:
    try:
        c = sqlite3.connect(str(path))
        try:
            return c.execute("PRAGMA integrity_check").fetchone()[0]
        finally:
            c.close()
    except Exception as e:
        return f"error: {e!r}"


def probe_e4_e5(base: Path, data_dir: Optional[Path] = None, out: Optional[dict] = None) -> dict:
    """E4：本地库 → 持久卷 ``backup()`` 耗时 + 快照 integrity_check；E5：快照拷回本地 + integrity_check 耗时。

    只读打开源库（``mode=ro``），产物写进 ``<base>/qi/probe/e4_e5/``，测完即删，绝不碰 ``qi/snap/``。
    结果**边测边写进** ``out``（缺省新建）：本函数在守护线程里跑且有预算（见 main），被丢弃时已完成
    的步骤仍留在结果里。源库须是解压后的真实 qi_data.db——因此 entrypoint 把探针放在 prepare_db 之后。
    """
    if out is None:
        out = {}
    if data_dir is None:
        data_dir = Path(__file__).resolve().parent.parent / "data"
    d = _probe_dir(base) / "e4_e5"
    out["dir"] = str(d)
    out["results"] = {}
    try:
        d.mkdir(parents=True, exist_ok=True)
    except OSError as e:
        out["skipped"] = f"mkdir: {e}"
        return out
    import tempfile
    for name in ("users.db", "qi_data.db"):
        src = data_dir / name
        item: dict = {"source": str(src)}
        out["results"][name] = item  # 先登记：item 原地累加，超时也能看到走到哪一步
        if not src.exists():
            item["skipped"] = "source missing"
            continue
        size = src.stat().st_size
        item["bytes"] = size
        if size > E4_MAX_BYTES:
            item["skipped"] = f"{size} bytes > cap {E4_MAX_BYTES}"
            continue
        snap = d / f"e4_{name}"
        try:
            # E4：backup() 到持久卷（源只读）
            s = sqlite3.connect(f"{src.resolve().as_uri()}?mode=ro", uri=True)
            t0 = time.perf_counter()
            try:
                dst = sqlite3.connect(str(snap))
                try:
                    s.backup(dst)
                finally:
                    dst.close()
            finally:
                s.close()
            item["backup_s"] = round(time.perf_counter() - t0, 3)
            item["snapshot_integrity"] = _integrity_ok(snap)
            # E5：快照拷回本地盘 + integrity_check（features/persistence.py 的还原判定）
            with tempfile.TemporaryDirectory(prefix="qi_probe_e5_") as td:
                local = Path(td) / name
                t1 = time.perf_counter()
                shutil.copyfile(snap, local)
                ok = _integrity_ok(local)
                item["restore_s"] = round(time.perf_counter() - t1, 3)
                item["restore_integrity"] = ok
                item["e5_within_budget"] = (item["restore_s"] < E5_BUDGET_S) and ok == "ok"
        except Exception as e:
            item["error"] = repr(e)
        finally:
            try:
                snap.unlink(missing_ok=True)
            except OSError:
                pass
    shutil.rmtree(d, ignore_errors=True)
    return out


# ============================================================================
# 快照 manifest 回报（QI-DL-012 / 022 E6 取证）
# ============================================================================

def probe_snapshots(base: Path) -> dict:
    """只读 ``qi/snap/*.manifest.json``（纯 JSON，绝不在 ossfs 上打开 SQLite）。

    回报每个快照的 ``snapshot_at`` / ``reason``（periodic / atexit / sigterm / manual）/ ``hostname`` /
    ``users_rows`` / ``tables`` / ``sha256_12``，供 E6（注册→等周期→重建→登录）与 E7（末次快照）取证。
    """
    env_dir = os.environ.get("QI_SNAP_DIR", "").strip()
    snap_dir = Path(env_dir) if env_dir else Path(base) / "qi" / "snap"
    out: dict = {"dir": str(snap_dir), "count": 0, "manifests": {}}
    if not snap_dir.is_dir():
        out["skipped"] = "snap dir missing"
        return out
    for mf in sorted(snap_dir.glob("*.manifest.json")):
        key = mf.name[: -len(".manifest.json")]
        try:
            m = json.loads(mf.read_text(encoding="utf-8"))
            tables = m.get("tables") or {}
            out["manifests"][m.get("name") or key] = {
                "snapshot_at": m.get("snapshot_at"),
                "reason": m.get("reason"),
                "hostname": m.get("hostname"),
                "started_at": m.get("started_at"),
                "row_total": m.get("row_total"),
                "users_rows": tables.get("users"),
                "tables": tables,
                "sha256_12": str(m.get("sha256") or "")[:12],
            }
        except Exception as e:
            out["manifests"][key] = {"error": repr(e)}
    out["count"] = len(out["manifests"])
    return out


# ============================================================================
# 入口
# ============================================================================

def main(argv=None) -> int:
    t0 = time.monotonic()
    base = resolve_base()
    result = {
        "probe_version": PROBE_VERSION,
        "started_at": _now_iso(),
        "hostname": socket.gethostname(),
        "pid": os.getpid(),
        "python": sys.version.split()[0],
        "platform": platform.platform(),
        "machine": platform.machine(),
        "sqlite_version": sqlite3.sqlite_version,
        # 包版本无论持久卷是否存在都回报：首次重建的容器日志就是 QI-DL-006 的取数口；
        # flags：Studio 环境变量里与运维相关的 QI_* 开关（白名单，证明平台变量真的进了容器，QI-DL-022 E6 前置）
        "env": {**package_versions(), "flags": qi_flags(), "secrets_present": secret_env_presence()},
        "base": str(base) if base else None,
    }
    try:
        if base is None or not base.is_dir():
            result["skipped"] = f"{DEFAULT_BASE} 不存在（本地开发机），探针跳过"
            print("[probe_env] " + json.dumps(result, ensure_ascii=False))
            return 0

        result["E1"] = probe_e1(base)
        writable = bool(result["E1"].get("writable"))
        if writable:
            # E4/E5 放守护线程、单独计预算：持久卷慢时（E3 已见 ossfs 对 SQLite 不友好）不能拖垮整个探针——
            # entrypoint 对探针整体 timeout 30s，一旦撞上连 E1–E3/E9 都一起丢掉
            e45: dict = {}
            t45 = threading.Thread(target=lambda: e45.update(probe_e4_e5(base)), daemon=True)
            t45_start = time.monotonic()
            t45.start()
            with cf.ThreadPoolExecutor(max_workers=3) as ex:
                f_e2, f_e3, f_e9 = ex.submit(probe_e2, base), ex.submit(probe_e3, base), ex.submit(probe_e9)
                result["E2"] = f_e2.result()
                result["E3"] = f_e3.result()
                result["E9"] = f_e9.result()
            t45.join(max(0.0, E45_BUDGET_S - (time.monotonic() - t45_start)))
            if t45.is_alive():
                e45["timeout_s"] = E45_BUDGET_S
            result["E4_E5"] = e45
        else:
            result["E2"] = {"skipped": "base not writable"}
            result["E3"] = {"skipped": "base not writable"}
            result["E4_E5"] = {"skipped": "base not writable"}
            result["E9"] = probe_e9()

        result["snap"] = probe_snapshots(base)
        result["finished_at"] = _now_iso()
        result["elapsed_s"] = round(time.monotonic() - t0, 2)
        line = json.dumps(result, ensure_ascii=False, default=str)
        print("[probe_env] " + line)

        if writable:
            try:
                hist = _probe_dir(base) / "history.jsonl"
                with open(hist, "a", encoding="utf-8") as f:
                    f.write(line + "\n")
            except Exception as e:
                print(f"[probe_env] history.jsonl 追加失败（忽略）: {e!r}")
        return 0
    except Exception as e:
        result["error"] = repr(e)
        result["elapsed_s"] = round(time.monotonic() - t0, 2)
        print("[probe_env] 探针异常（不阻塞启动）: " + json.dumps(result, ensure_ascii=False, default=str))
        return 1


if __name__ == "__main__":
    sys.exit(main())
