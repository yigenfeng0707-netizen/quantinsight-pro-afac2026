#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""随身 PostgreSQL 启动 / 快照 / 还原（deploy/modelscope/entrypoint.sh 在 QI_DB_BACKEND=postgres 时调用）

容器内闭环（单容器自运维 PG，零外部宿主）：
  --start     initdb（PGDATA 在容器本地盘）→ 启动 PG → 建库 qi → 01_schema.sql（角色/结构，幂等）→
              有可用快照（<snap>/pg/qi.dump，pg_dump 自定义格式，sha256 校验通过）则 pg_restore 还原并核对行数；
              否则 02_migrate.py 从本地 SQLite 首次迁移。
  --watch     后台循环：启动即拍基线 startup；每 check 秒比对 pg_stat_database 写入计数，
              有变化拍 dirty，否则每 interval 秒拍 periodic（把 RPO 压到秒级，不依赖平台停机信号）。
  --snapshot  拍一次快照（pg_dump -Fc → .tmp → os.replace + manifest）。
  --stop      pg_ctl stop -m fast（幂等）。
  --check     打印在当前实例的表行数与快照 manifest（排障用）。

快照目录与 SQLite 持久化一致：QI_SNAP_DIR 优先，否则 /mnt/workspace/qi/snap（ossfs 仅存单文件快照，
PGDATA 绝不放上去）；目录不可用时只跳过快照/还原，不阻塞启动（重建后回退到从 SQLite 首次迁移）。

环境变量（口令只走环境变量，不落盘；仅允许 [A-Za-z0-9_.-]，会拼进 URI）：
  QI_PG_ADMIN_PW / QI_APP_PW / QI_ETL_PW / QI_RO_PW  必填（postgres / 三个 LOGIN 角色口令）
  QI_PG_PORT(5432) QI_PG_DB(qi) QI_PG_DATA(/var/lib/postgresql/qi-data)
  QI_PG_SNAP_INTERVAL(60) QI_PG_SNAP_CHECK_INTERVAL(5)
  QI_SRC_DIR(应用 data 目录，含 qi_data.db / users.db)
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shlex
import shutil
import socket
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

APP_DIR = Path(__file__).resolve().parent.parent
MNT_WORKSPACE = Path("/mnt/workspace")
_PW_RE = re.compile(r"^[A-Za-z0-9_.-]+$")
SNAP_NAME = "qi.dump"
MANIFEST_NAME = "qi.manifest.json"
SNAP_FORMAT = 2  # format=1 是早期 pg_dumpall 整簇快照（含 DROP ROLE postgres，已废弃，不兼容还原）


def _log(msg: str) -> None:
    print(f"[pg] {msg}", flush=True)


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _env_int(name: str, default: int) -> int:
    try:
        v = int(os.environ.get(name, str(default)))
        return v if v > 0 else default
    except ValueError:
        return default


def _pg_port() -> int:
    return _env_int("QI_PG_PORT", 5432)


def _pg_db() -> str:
    return os.environ.get("QI_PG_DB", "qi").strip() or "qi"


def _pgdata() -> Path:
    return Path(os.environ.get("QI_PG_DATA", "/var/lib/postgresql/qi-data"))


def _src_dir() -> Path:
    env = os.environ.get("QI_SRC_DIR", "").strip()
    return Path(env) if env else APP_DIR / "data"


def _workdir() -> Path:
    """deploy/pg 工件（01_schema.sql / 02_migrate.py）：容器 /app/deploy_pg，或仓库 deploy/pg。"""
    env = os.environ.get("QI_PG_WORKDIR", "").strip()
    candidates = [Path(env)] if env else []
    candidates += [
        APP_DIR / "deploy_pg",
        APP_DIR.parent / "deploy" / "pg",
    ]
    for c in candidates:
        if (c / "01_schema.sql").is_file():
            return c
    raise RuntimeError(f"找不到 deploy/pg 工件（01_schema.sql），候选: {[str(c) for c in candidates]}")


def _pg_bindir() -> Path:
    """定位 PostgreSQL 服务端二进制目录（Debian：/usr/lib/postgresql/<ver>/bin）。"""
    if os.environ.get("QI_PG_BIN"):
        return Path(os.environ["QI_PG_BIN"])
    base = Path("/usr/lib/postgresql")
    if base.is_dir():
        vers = sorted((p for p in base.iterdir() if (p / "bin" / "pg_ctl").is_file()),
                      key=lambda p: p.name, reverse=True)
        if vers:
            return vers[0] / "bin"
    for name in ("pg_ctl", "initdb"):
        w = shutil.which(name)
        if w:
            return Path(w).parent
    raise RuntimeError("找不到 PostgreSQL 服务端二进制（pg_ctl/initdb）")


def _client_bin(name: str) -> str:
    """客户端二进制（psql/pg_dumpall/pg_restore）：优先服务端目录（版本一致），否则 PATH。"""
    cand = _pg_bindir() / name
    if cand.is_file():
        return str(cand)
    w = shutil.which(name)
    if not w:
        raise RuntimeError(f"找不到 {name}")
    return w


def _as_postgres(cmd: list[str], **kw) -> subprocess.CompletedProcess:
    """以 postgres 用户运行（容器默认 root；PG 拒绝 root 启动/initdb）。"""
    if os.geteuid() == 0:
        runner = shutil.which("runuser")
        if runner:
            cmd = [runner, "-u", "postgres", "--", *cmd]
        else:
            cmd = ["su", "-s", "/bin/bash", "postgres", "-c", " ".join(shlex.quote(c) for c in cmd)]
    return subprocess.run(cmd, check=True, **kw)


def _passwords() -> dict:
    keys = ("QI_PG_ADMIN_PW", "QI_APP_PW", "QI_ETL_PW", "QI_RO_PW")
    out = {}
    for k in keys:
        v = os.environ.get(k, "").strip()
        if not v:
            raise RuntimeError(f"缺少环境变量 {k}（口令只走环境变量，不落盘）")
        if not _PW_RE.match(v):
            raise RuntimeError(f"{k} 含 URI 保留字符，请只用字母数字 _ . -")
        out[k] = v
    return out


def _snap_dir() -> Path | None:
    """快照根目录：QI_SNAP_DIR 优先；否则 /mnt/workspace/qi/snap 可写时使用。"""
    env = os.environ.get("QI_SNAP_DIR", "").strip()
    d = Path(os.path.expanduser(env)) if env else MNT_WORKSPACE / "qi" / "snap"
    if not env and not MNT_WORKSPACE.is_dir():
        return None
    try:
        d.mkdir(parents=True, exist_ok=True)
        probe = d / f".write_test_{os.getpid()}.tmp"
        probe.write_bytes(b"ok")
        probe.unlink(missing_ok=True)
        return d
    except OSError:
        return None


def _pg_snap_dir() -> Path | None:
    sd = _snap_dir()
    if sd is None:
        return None
    p = sd / "pg"
    try:
        p.mkdir(parents=True, exist_ok=True)
        return p
    except OSError:
        return None


def _common_env() -> dict:
    env = os.environ.copy()
    env["PGHOST"] = "/var/run/postgresql"
    env["PGPORT"] = str(_pg_port())
    env.pop("PGPASSWORD", None)
    return env


def _psql(sql: str, db: str = "qi") -> str:
    r = _as_postgres(
        [_client_bin("psql"), "-X", "-v", "ON_ERROR_STOP=1", "-U", "postgres", "-d", db, "-At", "-c", sql],
        env=_common_env(), capture_output=True, text=True,
    )
    return r.stdout.strip()


def _server_running(port: int) -> bool:
    try:
        r = _as_postgres([_client_bin("pg_isready"), "-h", "127.0.0.1", "-p", str(port)],
                         env=_common_env(), capture_output=True, text=True)
        return r.returncode == 0
    except subprocess.CalledProcessError:
        return False


def _init_cluster(pw: dict) -> None:
    pgdata = _pgdata()
    if (pgdata / "PG_VERSION").is_file():
        return
    _log(f"initdb {pgdata}")
    pgdata.parent.mkdir(parents=True, exist_ok=True)
    if not pgdata.exists():
        pgdata.mkdir(parents=True)
    # 目录交给 postgres（root 运行容器时需要）
    subprocess.run(["chown", "-R", "postgres:postgres", str(pgdata)], check=True)
    bindir = _pg_bindir()
    _as_postgres(
        [str(bindir / "initdb"), "-D", str(pgdata), "-U", "postgres",
         "-E", "UTF8", "--locale=C.UTF-8",
         "--auth-local=trust", "--auth-host=scram-sha-256"],
        env=_common_env(), capture_output=True, text=True,
    )
    # 附加配置：仅回环监听、socket 目录固定、时区一致（01_schema 也会 ALTER DATABASE timezone）
    conf = pgdata / "postgresql.auto.conf"
    with open(conf, "a", encoding="utf-8") as f:
        f.write("\nlisten_addresses = '127.0.0.1'\n")
        f.write("unix_socket_directories = '/var/run/postgresql'\n")
        f.write("timezone = 'Asia/Shanghai'\n")


def _start_pg(pw: dict) -> None:
    port = _pg_port()
    run_dir = Path("/var/run/postgresql")
    run_dir.mkdir(parents=True, exist_ok=True)
    if not _server_running(port):
        pgdata = _pgdata()
        _log(f"启动 PostgreSQL（port={port} data={pgdata}）")
        _as_postgres(
            [str(_pg_bindir() / "pg_ctl"), "-D", str(pgdata),
             "-l", "/tmp/qi-pg.log", "-o", f"-p {port}", "-w", "-t", "60", "start"],
            env=_common_env(), capture_output=True, text=True,
        )
    # 等就绪 + 同步 postgres 口令（initdb 的本地 trust 允许先连再 ALTER）
    for _ in range(30):
        try:
            _as_postgres(
                [_client_bin("psql"), "-X", "-U", "postgres", "-d", "postgres", "-Atc", "select 1"],
                env=_common_env(), capture_output=True, text=True,
            )
            break
        except subprocess.CalledProcessError:
            time.sleep(1)
    else:
        raise RuntimeError("PostgreSQL 启动后 30s 内未就绪（见 /tmp/qi-pg.log）")
    _as_postgres(
        [_client_bin("psql"), "-X", "-v", "ON_ERROR_STOP=1", "-U", "postgres", "-d", "postgres",
         "-c", f"ALTER USER postgres PASSWORD '{pw['QI_PG_ADMIN_PW']}'"],
        env=_common_env(), capture_output=True, text=True,
    )


def _ensure_db(db: str) -> None:
    exists = _psql(f"SELECT 1 FROM pg_database WHERE datname = '{db.replace(chr(39), chr(39)*2)}'", db="postgres")
    if exists != "1":
        _as_postgres([_client_bin("psql"), "-X", "-v", "ON_ERROR_STOP=1", "-U", "postgres", "-d", "postgres",
                      "-c", f'CREATE DATABASE "{db}"'], env=_common_env(), capture_output=True, text=True)
        _log(f"create database {db}")


def _run_schema(pw: dict) -> None:
    schema = _workdir() / "01_schema.sql"
    _log(f"应用 {schema.name}（幂等）")
    _as_postgres(
        [_client_bin("psql"), "-X", "-v", "ON_ERROR_STOP=1", "-U", "postgres", "-d", _pg_db(),
         "-v", f"qi_app_pw={pw['QI_APP_PW']}", "-v", f"qi_etl_pw={pw['QI_ETL_PW']}",
         "-v", f"qi_ro_pw={pw['QI_RO_PW']}", "-f", str(schema)],
        env=_common_env(), capture_output=True, text=True,
    )


def _admin_dsn(pw: dict) -> str:
    return f"postgresql://postgres:{pw['QI_PG_ADMIN_PW']}@127.0.0.1:{_pg_port()}/{_pg_db()}"


def _counts() -> dict:
    specs = {
        "stock_history": "qi_data.stock_history",
        "financials": "qi_data.financials",
        "users": "auth.users",
        "predictions_log": "qi_data.predictions_log",
    }
    out = {}
    for key, table in specs.items():
        try:
            out[key] = int(_psql(f"SELECT count(*) FROM {table}") or 0)
        except Exception:
            out[key] = None
    return out


def _fresh_migrate(pw: dict) -> None:
    migrate_py = _workdir() / "02_migrate.py"
    src = _src_dir()
    qi_db, users_db = src / "qi_data.db", src / "users.db"
    if not qi_db.is_file() or not users_db.is_file():
        raise RuntimeError(f"源 SQLite 不存在：{qi_db} / {users_db}")
    _log(f"首次迁移 SQLite → PG（源 {src}）")
    manifest = Path("/tmp/qi-pg-migrate-manifest.json")
    r = subprocess.run(
        [sys.executable, str(migrate_py), "--qi", str(qi_db), "--users", str(users_db),
         "--pg-admin-dsn", _admin_dsn(pw), "--manifest", str(manifest)],
        capture_output=True, text=True,
    )
    if r.returncode != 0:
        tail = "\n".join((r.stdout + "\n" + r.stderr).strip().splitlines()[-15:])
        raise RuntimeError(f"02_migrate.py 失败（exit={r.returncode}）：\n{tail}")
    c = _counts()
    _log(f"首次迁移完成：{c}")
    if not c.get("stock_history"):
        raise RuntimeError(f"迁移后 stock_history 为空：{c}")


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def _read_manifest(pdir: Path) -> dict | None:
    mp = pdir / MANIFEST_NAME
    if not mp.is_file():
        return None
    try:
        return json.loads(mp.read_text(encoding="utf-8"))
    except Exception:
        return None


def _try_restore(pdir: Path) -> bool:
    """还原数据库快照（pg_restore --clean --single-transaction）并核对行数。

    调用前 cmd_start 已跑过 01_schema.sql：簇级角色/口令/连接限制以本次 env + schema 为准，
    快照只含 qi 库内对象（表/数据/触发器/权限），不包含角色定义（避免整簇 dump 的 DROP ROLE postgres 冲突）。
    校验不过或还原失败返回 False（单事务回滚后由调用方走 fresh migrate）。
    """
    snap = pdir / SNAP_NAME
    manifest = _read_manifest(pdir)
    if not snap.is_file() or not manifest:
        _log("未发现 PG 快照 → 走首次迁移")
        return False
    if manifest.get("format") != SNAP_FORMAT:
        _log(f"快照格式不兼容（manifest.format={manifest.get('format')}, 需要 {SNAP_FORMAT}）→ 忽略旧快照")
        return False
    try:
        actual_sha = _sha256_file(snap)
        if actual_sha != manifest.get("sha256"):
            _log(f"快照 sha256 不匹配（manifest={str(manifest.get('sha256'))[:12]} actual={actual_sha[:12]}）→ 忽略")
            return False
        raw = snap.read_bytes()
        _log(f"还原 PG 快照（{snap.name} {snap.stat().st_size} bytes, reason={manifest.get('reason')}）")
        try:
            _as_postgres(
                [_client_bin("pg_restore"), "--clean", "--if-exists", "--exit-on-error",
                 "--single-transaction", "-U", "postgres", "-d", _pg_db()],
                env=_common_env(), input=raw, capture_output=True,
            )
        except subprocess.CalledProcessError as ce:
            err = (ce.stderr or b"").decode("utf-8", "replace")[-500:]
            _log(f"pg_restore 失败（exit={ce.returncode}）：{err}")
            return False
        c = _counts()
        expected = manifest.get("row_counts", {})
        for k, v in expected.items():
            if v is None:
                continue
            if c.get(k) != v:
                _log(f"还原后行数不符 {k}: {c.get(k)} != {v} → 回退首次迁移")
                return False
        _log(f"快照还原核对通过：{c}")
        return True
    except Exception as e:
        _log(f"还原异常：{type(e).__name__}: {e}")
        return False


def _reset_cluster(pw: dict) -> None:
    """快照损坏/半还原兜底：停库 → 清空 PGDATA → 重新 initdb + 启动 + 建库 + schema。"""
    _log("重置本地簇（快照不可用，回退首次迁移）")
    try:
        _stop_pg()
    except Exception:
        pass
    pgdata = _pgdata()
    if pgdata.exists():
        shutil.rmtree(pgdata, ignore_errors=True)
    _init_cluster(pw)
    _start_pg(pw)
    _ensure_db(_pg_db())
    _run_schema(pw)


def _snapshot(reason: str) -> bool:
    pdir = _pg_snap_dir()
    if pdir is None:
        _log("快照目录不可用，跳过 PG 快照")
        return False
    snap = pdir / SNAP_NAME
    tmp = pdir / (SNAP_NAME + f".tmp.{os.getpid()}")
    mtmp = pdir / (MANIFEST_NAME + f".tmp.{os.getpid()}")
    try:
        r = _as_postgres([_client_bin("pg_dump"), "-U", "postgres", "-d", _pg_db(), "-Fc"],
                         env=_common_env(), capture_output=True)
        if r.returncode != 0:
            _log(f"pg_dump 失败：{r.stderr.decode('utf-8', 'replace')[-300:]}")
            return False
        tmp.write_bytes(r.stdout)
        sha = _sha256_file(tmp)
        counts = _counts()
        manifest = {
            "format": SNAP_FORMAT, "created_at": _now_iso(), "reason": reason,
            "hostname": socket.gethostname(), "sha256": sha,
            "bytes": tmp.stat().st_size, "row_counts": counts,
        }
        mtmp.write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        os.replace(tmp, snap)
        os.replace(mtmp, pdir / MANIFEST_NAME)
        _log(f"snapshot reason={reason} bytes={manifest['bytes']} sha256={sha[:12]} counts={counts}")
        return True
    except Exception as e:
        _log(f"snapshot 异常（reason={reason}）：{type(e).__name__}: {e}")
        try:
            tmp.unlink(missing_ok=True)
            mtmp.unlink(missing_ok=True)
        except Exception:
            pass
        return False


def _write_fingerprint() -> tuple:
    """PG 写入活动指纹（tup_inserted/updated/deleted 累计值；只读查询不改变它）。"""
    q = ("SELECT COALESCE(SUM(tup_inserted),0)||','||COALESCE(SUM(tup_updated),0)||','||"
         "COALESCE(SUM(tup_deleted),0) FROM pg_stat_database WHERE datname = current_database()")
    return (_psql(q),)


def cmd_start(_args) -> int:
    pw = _passwords()
    _init_cluster(pw)
    _start_pg(pw)
    _ensure_db(_pg_db())
    pdir = _pg_snap_dir()
    # 先建角色/结构（幂等）：快照只含 qi 库内对象，pg_restore 需要角色先存在，口令也以本次 env 为准
    _run_schema(pw)
    restored = False
    if pdir is not None:
        restored = _try_restore(pdir)
    if not restored:
        # 新簇或快照不可用：首次迁移（若此前尝试还原留下半成品，由异常兜底重置）
        try:
            _fresh_migrate(pw)
        except Exception as e:
            _log(f"首次迁移失败：{e}")
            _reset_cluster(pw)
            _fresh_migrate(pw)
    _log(f"start done backend=postgres restored={restored} counts={_counts()}")
    return 0


def cmd_watch(_args) -> int:
    pdir = _pg_snap_dir()
    if pdir is None:
        _log("watch：快照目录不可用，退出（PG 正常运行，仅无快照）")
        return 0
    interval = _env_int("QI_PG_SNAP_INTERVAL", 60)
    check = _env_int("QI_PG_SNAP_CHECK_INTERVAL", 5)
    _snapshot("startup")
    try:
        last_fp = _write_fingerprint()
    except Exception:
        last_fp = ()
    last_periodic = time.monotonic()
    while True:
        time.sleep(check)
        try:
            fp = _write_fingerprint()
            now = time.monotonic()
            dirty = fp != last_fp
            due = (now - last_periodic) >= interval
            if dirty or due:
                _snapshot("dirty" if dirty else "periodic")
                last_fp = _write_fingerprint()
                last_periodic = time.monotonic()
        except Exception as e:
            _log(f"watch 异常：{type(e).__name__}: {e}")


def _stop_pg() -> None:
    pgdata = _pgdata()
    if not (pgdata / "postmaster.pid").is_file():
        return
    try:
        _as_postgres([str(_pg_bindir() / "pg_ctl"), "-D", str(pgdata), "-m", "fast", "-w", "-t", "20", "stop"],
                     env=_common_env(), capture_output=True, text=True)
    except subprocess.CalledProcessError as e:
        _log(f"pg_ctl stop 返回非零：{(e.stderr or '')[-200:]}")


def cmd_snapshot(args) -> int:
    return 0 if _snapshot(getattr(args, "reason", "manual")) else 1


def cmd_stop(_args) -> int:
    _stop_pg()
    return 0


def cmd_check(_args) -> int:
    pdir = _pg_snap_dir()
    info = {
        "data_dir": str(_pgdata()), "port": _pg_port(), "db": _pg_db(),
        "snap_dir": str(pdir) if pdir else None,
        "manifest": _read_manifest(pdir) if pdir else None,
    }
    try:
        info["counts"] = _counts()
    except Exception as e:
        info["counts_error"] = f"{type(e).__name__}: {e}"
    print(json.dumps(info, ensure_ascii=False, indent=2))
    return 0


def main(argv=None) -> int:
    try:
        sys.stdout.reconfigure(line_buffering=True)
    except Exception:
        pass
    ap = argparse.ArgumentParser(description="QuantInsight PostgreSQL 容器内启动/快照/还原")
    g = ap.add_mutually_exclusive_group(required=True)
    g.add_argument("--start", action="store_true")
    g.add_argument("--watch", action="store_true")
    g.add_argument("--snapshot", action="store_true")
    g.add_argument("--stop", action="store_true")
    g.add_argument("--check", action="store_true")
    ap.add_argument("--reason", default="manual")
    args = ap.parse_args(argv)
    try:
        if args.start:
            return cmd_start(args)
        if args.watch:
            return cmd_watch(args)
        if args.snapshot:
            return cmd_snapshot(args)
        if args.stop:
            return cmd_stop(args)
        return cmd_check(args)
    except Exception as e:
        _log(f"FATAL: {type(e).__name__}: {e}")
        return 1


if __name__ == "__main__":
    sys.exit(main())
