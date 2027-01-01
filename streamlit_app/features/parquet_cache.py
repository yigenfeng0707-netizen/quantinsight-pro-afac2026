# -*- coding: utf-8 -*-
"""
QuantInsight Pro - 渲染路径 Parquet 缓存（QI-DL-023）
=====================================================

问题：ml/features.py 与 ml/monitor.py 在页面渲染路径上对 qi_data.db 的
``stock_history`` 做全表扫（约 19 万行 × 10 列），``pd.read_sql`` 需要
sqlite3 → pandas 逐值物化，本机实测中位数约 2.3s；Parquet(zstd) 直读约
60ms，体积 4.55MB（vs 库文件 23.7MB）。

方案：把全表（``SELECT * FROM stock_history ORDER BY code, date``）物化为
``data/cache/stock_history.parquet``，并以 sidecar
``stock_history.parquet.meta.json`` 记录生成时的 ``data_meta`` 指纹。

新鲜度判定（必须便宜：命中路径只读 data_meta 一行 + 一个小 JSON）：
  1. sidecar 存在、可解析、``version`` 一致；
  2. ``source_db``（规范化后的库路径）与当前一致；
  3. ``pandas_version`` 与当前一致（dtype 契约以同一 pandas 版本为前提：
     2.x 下 code/date 为 object，3.x 下为 str，各自与 read_sql 一致）；
  4. ``data_meta`` 一行 ``(row_count, last_updated)`` 与 sidecar 记录逐字相等；
  5. parquet 可读且行数 == sidecar.row_count。
任一不满足 → 视为过期。``refresh_data.py --full`` 等写路径追加行后会调
``_update_meta`` 更新 row_count/last_updated，因此第 4 条即能感知数据变更。

正确性优先：
  - 过期/缺失/损坏 → 同步回退 SQLite 读取，返回值与 ``read_sql`` 完全一致
    （列序、行序、dtype、RangeIndex）；
  - 写缓存是 best-effort（失败只记日志）；``.tmp`` + ``os.replace`` 原子落盘；
  - 落盘前先做一次 parquet 往返校验（``assert_frame_equal(check_dtype=True,
    check_exact=True)``），不一致则不落盘——缓存永远不会下发与 SQLite 不一致的帧；
  - ``data_meta`` 不可用（无表/无行/读失败）→ 视为过期且不写缓存（否则每次都会
    重新生成，反而比直读更慢）；
  - ``db`` 不是 SQLite 连接（未来换 PG 后端）→ 直接 ``read_sql``，缓存静默。

连接（QI-DL-019）：``db`` 是 ``QIDataDB`` 时一律走 ``db.connection(read_only=True)``
（``mode=ro`` + ``query_only``，每次操作开关、退出即 close），不再借用线程本地长连接
（已弃用的 ``_get_conn``）；``db=None`` 时自行只读打开。全表物化是已知有界的分析读
（19.4 万行本机 ~2s，容器冷页缓存更慢），单独放宽语句预算
``REBUILD_STMT_BUDGET_MS``——否则默认读预算（``QI_STMT_READ_MS`` 5s）在慢机器上会把
重建打断成 ``OperationalError: interrupted``；命中路径只读 ``data_meta`` 一行，沿用默认预算。

线程安全：生成由模块级 ``threading.Lock`` 串行化（single-flight，避免多会话同时
重算）；命中路径不加锁，依靠原子替换拿到完整文件。Windows 下目标文件被读端
短暂占用会让 ``os.replace`` 抛 PermissionError，写入端做短暂重试。

用法::

    from features.parquet_cache import get_stock_history_df
    hist = get_stock_history_df(db)                 # 全表，列序/行序/dtype 同 read_sql
    hist = get_stock_history_df(db, refresh=True)   # 强制重建

环境变量 ``QI_PARQUET_CACHE_DIR`` 可覆盖缓存目录；默认
``<qi_data.db 所在目录>/cache``（由 sqlite_data_layer._resolve_db_path 推导）。

版本: 1.0 (QI-DL-023)
License: MIT
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import sqlite3
import tempfile
import threading
import time
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterator, Optional

import pandas as pd
from pandas.testing import assert_frame_equal

try:  # 兼容数据层改名（_resolve_db_path → resolve_db_path，别名保留中）
    from features.sqlite_data_layer import _resolve_db_path
except ImportError:  # pragma: no cover - 仅在别名被移除后的版本触发
    from features.sqlite_data_layer import resolve_db_path as _resolve_db_path

try:  # pyarrow 随 streamlit 安装；缺失时缓存层静默退化为直读 SQLite
    import pyarrow as pa
    import pyarrow.parquet as pq
except Exception:  # pragma: no cover - 仅在缺依赖的环境触发
    pa = pq = None

logger = logging.getLogger(__name__)

CACHE_FORMAT_VERSION = 1
TABLE_NAME = "stock_history"
PARQUET_NAME = f"{TABLE_NAME}.parquet"
SIDECAR_NAME = f"{PARQUET_NAME}.meta.json"
PARQUET_COMPRESSION = "zstd"

# 全表读取：列序 = 表定义列序；行序 = ORDER BY code, date（主键 (code, date) ⇒ 全序，行序确定）
SOURCE_QUERY = f"SELECT * FROM {TABLE_NAME} ORDER BY code, date"
# 新鲜度指纹：只读一行
META_QUERY = "SELECT row_count, last_updated FROM data_meta WHERE table_name = ?"
# 全表物化（_rebuild）的语句预算：已知有界的分析读，比默认读预算（QI_STMT_READ_MS 5s）宽
REBUILD_STMT_BUDGET_MS = 30_000

_GENERATION_LOCK = threading.Lock()
_WARNED: set = set()


# ============================================================================
# 路径
# ============================================================================

def cache_dir() -> Path:
    """缓存目录：env ``QI_PARQUET_CACHE_DIR`` 优先，否则 ``<qi_data.db 所在目录>/cache``。"""
    env = os.environ.get("QI_PARQUET_CACHE_DIR")
    if env:
        return Path(env).expanduser()
    return _resolve_db_path().parent / "cache"


def cache_paths() -> tuple[Path, Path]:
    """返回 ``(parquet 路径, sidecar 路径)``。"""
    d = cache_dir()
    return d / PARQUET_NAME, d / SIDECAR_NAME


def _source_db_path(db) -> Path:
    """缓存对应的源库路径：优先 ``db._db_path``，否则 ``_resolve_db_path()``。"""
    p = getattr(db, "_db_path", None)
    return Path(p).resolve() if p else _resolve_db_path().resolve()


def _source_key(path: Path) -> str:
    """跨平台稳定的库路径键（Windows 大小写/分隔符归一）。"""
    return os.path.normcase(str(Path(path).resolve()))


# ============================================================================
# 连接 / data_meta
# ============================================================================

def _open_readonly(path: Path) -> sqlite3.Connection:
    """只读打开（URI ``mode=ro``，保证缓存层绝不写库）。

    URI 打不开但文件存在时退化为普通连接；文件不存在则如实抛错（不创建空库）。
    """
    try:
        conn = sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)
        conn.execute("SELECT 1")  # sqlite3 延迟打开，立即触发以便失败走兜底
        return conn
    except sqlite3.Error:
        if not path.exists():
            raise
        return sqlite3.connect(str(path))


@contextmanager
def _read_conn(db, *, stmt_budget_ms: Optional[int] = None) -> Iterator[object]:
    """产出一个读连接（类型由调用方用 ``isinstance(conn, sqlite3.Connection)`` 判断）。

    ``db`` 提供 ``connection()``（``QIDataDB``，QI-DL-019）→ ``db.connection(read_only=True)``：
    每次操作开关、``mode=ro`` + ``query_only``、退出即 close；
    ``db=None`` 时用只读连接打开 ``_resolve_db_path()``，退出时关闭。
    ``stmt_budget_ms`` 仅由全表物化（``_rebuild``）放宽；``None`` → 沿用默认读预算。
    """
    open_conn = getattr(db, "connection", None)
    if callable(open_conn):
        with open_conn(read_only=True, stmt_budget_ms=stmt_budget_ms) as conn:
            yield conn
        return
    conn = _open_readonly(_source_db_path(db))
    try:
        yield conn
    finally:
        conn.close()


def _read_data_meta(conn: sqlite3.Connection) -> Optional[dict]:
    """读 ``data_meta`` 一行作为指纹；表缺失 / 无行 / 读失败 → ``None``（视为不可用）。"""
    cur = None
    try:
        cur = conn.execute(META_QUERY, (TABLE_NAME,))
        row = cur.fetchone()
    except sqlite3.Error as e:
        logger.debug("读取 data_meta 失败（视为不可用）: %s", e)
        return None
    finally:
        if cur is not None:
            cur.close()  # 立即释放读事务，避免连接停留在旧快照
    if row is None or row[0] is None or row[1] is None:
        return None
    try:
        row_count: object = int(row[0])
    except (TypeError, ValueError):
        row_count = str(row[0])
    return {"row_count": row_count, "last_updated": str(row[1])}


# ============================================================================
# sidecar / parquet 读写
# ============================================================================

def _load_sidecar(path: Path) -> Optional[dict]:
    """读取 sidecar JSON；缺失 / 损坏 / 版本不符 → ``None``。"""
    try:
        with open(path, "r", encoding="utf-8") as f:
            meta = json.load(f)
    except (OSError, ValueError):
        return None
    if not isinstance(meta, dict) or meta.get("version") != CACHE_FORMAT_VERSION:
        return None
    return meta


def _sidecar_matches(sidecar: dict, meta_now: dict, source_key: str) -> bool:
    return (
        sidecar.get("data_meta") == meta_now
        and sidecar.get("source_db") == source_key
        and sidecar.get("pandas_version") == pd.__version__
        and isinstance(sidecar.get("row_count"), int)
    )


def _read_parquet(path: Path) -> pd.DataFrame:
    """先一次性读入字节再解析：读端持有文件句柄的窗口极短。

    Windows 下 ``os.replace`` 不能替换被占用的目标文件；缩短读端窗口 + 写端重试
    即可让并发重建与命中互不干扰。
    """
    data = path.read_bytes()
    df = pq.read_table(pa.BufferReader(data)).to_pandas()
    if not isinstance(df.index, pd.RangeIndex):  # 与 read_sql 一致：RangeIndex(0..n)
        df = df.reset_index(drop=True)
    return df


def _sha256_16(path: Path) -> Optional[str]:
    """源库 sha256 前 16 位。仅作溯源信息，不参与新鲜度判定（23.7MB 实测约 40ms）。"""
    try:
        h = hashlib.sha256()
        with open(path, "rb") as f:
            for chunk in iter(lambda: f.read(1 << 20), b""):
                h.update(chunk)
        return h.hexdigest()[:16]
    except OSError:
        return None


def _warn_once(key: str, msg: str, *args) -> None:
    """同一原因只告警一次，其余降为 debug（渲染路径会反复调用，避免刷屏）。"""
    if key in _WARNED:
        logger.debug(msg, *args)
        return
    _WARNED.add(key)
    logger.warning(msg, *args)


def _atomic_write_bytes(path: Path, data: bytes) -> None:
    """同目录 ``.tmp`` 写入后 ``os.replace`` 原子替换。

    Windows 下目标被读端短暂占用会抛 ``PermissionError``，做短暂重试。
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=path.name + ".",
                               suffix=".tmp")
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
        try:  # mkstemp 在 POSIX 上是 0600，换成常规权限以便多用户部署共用缓存
            os.chmod(tmp, 0o644)
        except OSError:
            pass
        for attempt in range(8):
            try:
                os.replace(tmp, path)
                return
            except PermissionError:
                if attempt == 7:
                    raise
                time.sleep(0.05 * (attempt + 1))
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def _write_cache(df: pd.DataFrame, meta_now: Optional[dict], pq_path: Path,
                 meta_path: Path, source_path: Path) -> None:
    """尽力写缓存：parquet 在内存中序列化 → 往返校验 → 原子落盘 → 再写 sidecar。

    任何失败只记日志（缓存是优化，不能影响正确性）。sidecar 必须晚于 parquet
    落盘：若 sidecar 写失败，旧 sidecar 的指纹与当前不一致会再次触发重建（自愈）。
    """
    if meta_now is None:
        _warn_once("meta_unavailable",
                   "data_meta 无 %s 指纹，跳过 parquet 缓存写入（本次直读 SQLite）",
                   TABLE_NAME)
        return
    t0 = time.perf_counter()
    try:
        table = pa.Table.from_pandas(df, preserve_index=False)
        sink = pa.BufferOutputStream()
        pq.write_table(table, sink, compression=PARQUET_COMPRESSION)
        buf = sink.getvalue()

        # 往返校验：缓存绝不下发与 read_sql 不一致的 dtype / 数值；不一致则不落盘
        rt = pq.read_table(pa.BufferReader(buf)).to_pandas()
        assert_frame_equal(rt, df, check_dtype=True, check_exact=True)

        sidecar = {
            "version": CACHE_FORMAT_VERSION,
            "table": TABLE_NAME,
            "source_db": _source_key(source_path),
            "source_db_sha256_16": _sha256_16(source_path),
            "data_meta": meta_now,
            "row_count": int(len(df)),
            "columns": [str(c) for c in df.columns],
            "dtypes": {str(c): str(d) for c, d in df.dtypes.items()},
            "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "pandas_version": pd.__version__,
            "pyarrow_version": getattr(pa, "__version__", ""),
            "write_ms": round((time.perf_counter() - t0) * 1000, 1),
        }
        _atomic_write_bytes(pq_path, buf.to_pybytes())
        _atomic_write_bytes(meta_path, json.dumps(sidecar, ensure_ascii=False,
                                                  indent=2).encode("utf-8"))
        logger.info("parquet 缓存已生成: %s（%d 行, %.2f MB, %.0f ms）",
                    pq_path, len(df), len(buf) / 1e6,
                    (time.perf_counter() - t0) * 1000)
    except Exception as e:  # noqa: BLE001 - 缓存写入任何失败都不能影响返回值
        _warn_once("write_failed", "parquet 缓存写入失败（已忽略，继续直读）: %s", e)


# ============================================================================
# 主入口
# ============================================================================

def _try_hit(db, pq_path: Path, meta_path: Path) -> Optional[pd.DataFrame]:
    """命中返回 DataFrame，否则 ``None``。绝不抛异常。"""
    try:
        if not (pq_path.exists() and meta_path.exists()):
            return None
        with _read_conn(db) as conn:
            if not isinstance(conn, sqlite3.Connection):
                return None  # 非 SQLite 后端：缓存不介入
            meta_now = _read_data_meta(conn)  # 先取指纹，再读数据（顺序不可颠倒）
        if meta_now is None:
            return None
        sidecar = _load_sidecar(meta_path)
        if sidecar is None or not _sidecar_matches(
                sidecar, meta_now, _source_key(_source_db_path(db))):
            return None
        df = _read_parquet(pq_path)
        if len(df) != sidecar.get("row_count"):
            return None
        logger.debug("parquet 缓存命中: %s（%d 行）", pq_path, len(df))
        return df
    except Exception as e:  # noqa: BLE001 - 命中路径任何异常都转重建
        logger.debug("parquet 缓存命中失败，转重建: %s", e)
        return None


def _rebuild(db, pq_path: Path, meta_path: Path, *, write_cache: bool) -> pd.DataFrame:
    """权威读取（SQLite ``read_sql``，与改造前完全相同），并尽力写缓存。

    指纹必须先于全表读取：若写路径在两者之间提交了新行并更新 ``data_meta``，
    sidecar 记录的是旧指纹，下一次调用必然判定过期并重建（自愈），不会把
    「新数据 + 旧指纹」的组合误判为新鲜。
    """
    with _read_conn(db, stmt_budget_ms=REBUILD_STMT_BUDGET_MS) as conn:
        if not isinstance(conn, sqlite3.Connection):
            # 非 SQLite 后端：直接 read_sql（标准 SQL），缓存不介入
            return pd.read_sql(SOURCE_QUERY, conn)
        meta_now = _read_data_meta(conn) if write_cache else None
        df = pd.read_sql(SOURCE_QUERY, conn)
    if write_cache:
        _write_cache(df, meta_now, pq_path, meta_path, _source_db_path(db))
    return df


def get_stock_history_df(db=None, *, refresh: bool = False) -> pd.DataFrame:
    """返回 ``stock_history`` 全表，与 ``pd.read_sql(SOURCE_QUERY, conn)`` 的
    列序、行序（ORDER BY code, date）、dtype、RangeIndex 完全一致。

    Args:
        db: ``QIDataDB`` 实例（经 ``db.connection(read_only=True)`` 读、``db._db_path`` 做指纹）；
            ``None`` 时用只读连接打开 ``_resolve_db_path()``。
        refresh: ``True`` 跳过命中判定，强制重建并回写缓存。

    Returns:
        DataFrame（10 列：code, date, open, close, high, low, volume, amount,
        pct_change, turnover）。``date`` 保持字符串，不做任何数值变换。
        调用方可安全 in-place 加列（每次调用返回新对象）。
    """
    if isinstance(db, sqlite3.Connection):
        # 误传连接对象：拿不到源库路径做指纹，缓存不介入
        return pd.read_sql(SOURCE_QUERY, db)

    try:
        pq_path, meta_path = cache_paths()
    except Exception as e:  # noqa: BLE001 - 缓存目录推导失败不能影响读取
        _warn_once("cache_dir_failed", "parquet 缓存目录推导失败（关闭缓存）: %s", e)
        return _rebuild(db, None, None, write_cache=False)

    if pa is not None and pq is not None and not refresh:
        df = _try_hit(db, pq_path, meta_path)
        if df is not None:
            return df

    # 慢路径：串行化，避免多会话同时重算
    with _GENERATION_LOCK:
        if pa is None or pq is None:
            _warn_once("no_pyarrow", "pyarrow 不可用，parquet 缓存关闭（直读 SQLite）")
            return _rebuild(db, pq_path, meta_path, write_cache=False)
        if not refresh:
            df = _try_hit(db, pq_path, meta_path)  # 双检：别的线程可能刚重建完
            if df is not None:
                return df
        t0 = time.perf_counter()
        df = _rebuild(db, pq_path, meta_path, write_cache=True)
        logger.info("stock_history 直读 SQLite（%d 行, %.0f ms）", len(df),
                    (time.perf_counter() - t0) * 1000)
        return df
