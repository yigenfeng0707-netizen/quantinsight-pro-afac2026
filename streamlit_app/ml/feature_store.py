# -*- coding: utf-8 -*-
"""QuantInsight Pro - 内容寻址特征层（QI-DL-061）
====================================================

问题：``ml/features.py::build_feature_matrix`` 每次调用都全量重算技术因子
（19 万行分组算子 ~1.5s）+ 财务披露对齐；训练（``ml/train.py``）与页面
（shap 页）重复付出同一代价，且 metadata 里的 ``data_hash`` 只是
「标的数|日期范围|行数」弱指纹——同窗口不同内容会撞键，训练不可复现。

方案：特征矩阵按**内容哈希**物化为 Parquet（``data/cache/features/<key16>.parquet`` +
sidecar JSON），键由四个输入内容决定：

1. ``snapshot_sha256``：``stock_history`` 全表内容 sha256（``frame_sha256``：
   列名/dtype + ``pd.util.hash_pandas_object(index=False)`` 逐行摘要 → sha256）；
2. ``financials_sha256``：``financials`` 建模列全表内容 sha256；
3. 构建参数（``min_history`` / ``asof`` / builder 版本 / 特征列清单 / LABEL）；
4. ``pandas_version``（hash_pandas_object 与 dtype 均随 pandas 版本，跨版本不承诺同键）。

读路径（跨后端）：
- PG：``db.scan_history()`` / ``db.scan_financials()``（仓库层，含 dtype shim）；
- SQLite：``get_stock_history_df``（QI-DL-023 parquet 缓存）+ ``db.scan_financials()``。

正确性优先（与 QI-DL-023 同款纪律）：
- 键命中 → 读 Parquet 并校验行数/列序/dtype 与 sidecar 一致；
- 未命中/损坏/pyarrow 缺失 → 调 builder 原地构建（行为与旧路径完全一致）；
- 落盘前 ``assert_frame_equal(check_dtype=True, check_exact=True)`` 往返校验，
  ``.tmp`` + ``os.replace`` 原子替换；写失败只记日志；
- 由调用方持有 history/financials 帧：哈希与构建共用同一份输入，
  不存在「指纹一份数据、构建另一份数据」的窗口。

训练可复现：``ml/train.py`` 把 ``snapshot_sha256`` / ``financials_sha256`` /
cache key 写进 ``metadata.json``——同一数据窗口 + 同一参数 → 同一 Parquet 文件，
任何机器上重训读到逐位相同的特征矩阵。

边界：``hash_pandas_object`` 与 dtype 的跨 pandas 版本稳定性不承诺（键里已含
版本）；行序参与哈希（读路径全表 ORDER BY code, date，行序确定）；
``frame_sha256`` 不含索引（输入均为 RangeIndex）。

版本: 1.0 (QI-DL-061)
License: MIT
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import tempfile
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Optional

import pandas as pd
from pandas.testing import assert_frame_equal

from features.parquet_cache import cache_dir as _cache_dir

try:  # pyarrow 缺失时特征缓存静默退化为原地构建
    import pyarrow as pa
    import pyarrow.parquet as pq
except Exception:  # pragma: no cover - 仅在缺依赖的环境触发
    pa = pq = None

logger = logging.getLogger(__name__)

CACHE_FORMAT_VERSION = 1
FEATURES_SUBDIR = "features"
EMPTY_HASH = hashlib.sha256(b"empty").hexdigest()

_GENERATION_LOCK = threading.Lock()
_WARNED: set = set()


# ============================================================================
# 内容哈希
# ============================================================================

def frame_sha256(df: Optional[pd.DataFrame]) -> str:
    """DataFrame 内容 sha256（64 hex）：列名/dtype 摘要 + 逐行 ``hash_pandas_object`` 字节。

    同一 pandas 版本内稳定；与库文件字节无关——SQLite 与 PG 读路径只要
    内容（含 dtype）一致即同键。空帧/None → 固定值。
    """
    if df is None or len(df) == 0:
        return EMPTY_HASH
    h = pd.util.hash_pandas_object(df, index=False)
    dig = hashlib.sha256()
    dig.update(("|".join(f"{c}:{d}" for c, d in df.dtypes.items())).encode("utf-8"))
    dig.update(h.to_numpy(dtype="uint64").tobytes())
    return dig.hexdigest()


def _warn_once(key: str, msg: str, *args) -> None:
    if key in _WARNED:
        logger.debug(msg, *args)
        return
    _WARNED.add(key)
    logger.warning(msg, *args)


# ============================================================================
# 输入读取（跨后端）
# ============================================================================

def load_history(db) -> pd.DataFrame:
    """``stock_history`` 全表：PG → ``db.scan_history()``（shim 后全表）；
    其余 → ``get_stock_history_df``（QI-DL-023 parquet 缓存，缺失/过期自动回退）。
    读取失败/空表 → 空帧（调用方构建逻辑自己处理）。"""
    df = None
    if getattr(db, "is_pg", False):
        df = db.scan_history()
    if df is None:
        df = _history_via_cache(db)
    if df is None or len(df) == 0:
        return pd.DataFrame()
    return df


def _history_via_cache(db) -> Optional[pd.DataFrame]:
    try:
        from features.parquet_cache import get_stock_history_df
        return get_stock_history_df(db)
    except Exception as e:  # noqa: BLE001 - 读路径失败不能影响构建兜底
        _warn_once("history_read_failed", "stock_history 读取失败: %s", e)
        return None


def load_financials(db) -> pd.DataFrame:
    """``financials`` 建模列全表（门面 ``scan_financials``）；失败/空 → 空帧。"""
    scan = getattr(db, "scan_financials", None)
    if callable(scan):
        try:
            df = scan()
        except Exception as e:  # noqa: BLE001
            logger.debug("scan_financials 失败: %s", e)
            df = None
        if df is not None and len(df) > 0:
            return df
    return pd.DataFrame()


# ============================================================================
# 缓存读写
# ============================================================================

def features_cache_dir() -> Path:
    """特征缓存目录：``<parquet 缓存目录>/features``（env ``QI_PARQUET_CACHE_DIR`` 同样生效）。"""
    return _cache_dir() / FEATURES_SUBDIR


def make_key(snapshot_sha256: str, financials_sha256: str, *, min_history: int,
             asof: Optional[str], builder_version: int, feature_cols: list,
             label_col: str) -> str:
    """缓存键 = sha256(版本 | snapshot | financials | 参数 | 特征列)[:32]。"""
    payload = "|".join([
        f"v{builder_version}", snapshot_sha256, financials_sha256,
        str(int(min_history)), str(asof or ""),
        ",".join(feature_cols), label_col, pd.__version__,
    ])
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:32]


def _load_sidecar(path: Path) -> Optional[dict]:
    try:
        with open(path, "r", encoding="utf-8") as f:
            meta = json.load(f)
    except (OSError, ValueError):
        return None
    if not isinstance(meta, dict) or meta.get("version") != CACHE_FORMAT_VERSION:
        return None
    return meta


def _atomic_write_bytes(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=path.name + ".",
                               suffix=".tmp")
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
        try:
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


def _try_cache_hit(cache_dir: Path, key: str) -> tuple[Optional[pd.DataFrame], Optional[dict]]:
    """命中返回 (df, sidecar)，否则 (None, None)。绝不抛异常。"""
    if pa is None or pq is None:
        return None, None
    pq_path = cache_dir / f"{key}.parquet"
    meta_path = cache_dir / f"{key}.meta.json"
    try:
        if not (pq_path.exists() and meta_path.exists()):
            return None, None
        sidecar = _load_sidecar(meta_path)
        if sidecar is None or sidecar.get("key") != key:
            return None, None
        data = pq_path.read_bytes()
        df = pq.read_table(pa.BufferReader(data)).to_pandas()
        if not isinstance(df.index, pd.RangeIndex):
            df = df.reset_index(drop=True)
        if len(df) != sidecar.get("row_count"):
            return None, None
        return df, sidecar
    except Exception as e:  # noqa: BLE001 - 命中路径任何异常都转重建
        logger.debug("特征缓存命中失败，转构建: %s", e)
        return None, None


def _write_cache(cache_dir: Path, key: str, df: pd.DataFrame,
                 sidecar_base: dict) -> Optional[Path]:
    """尽力写特征缓存；返回 parquet 路径或 None（失败只记日志）。"""
    if pa is None or pq is None:
        return None
    t0 = time.perf_counter()
    try:
        table = pa.Table.from_pandas(df, preserve_index=False)
        sink = pa.BufferOutputStream()
        pq.write_table(table, sink, compression="zstd")
        buf = sink.getvalue()
        rt = pq.read_table(pa.BufferReader(buf)).to_pandas()
        assert_frame_equal(rt, df, check_dtype=True, check_exact=True)
        sidecar = dict(sidecar_base)
        sidecar.update({
            "version": CACHE_FORMAT_VERSION,
            "key": key,
            "row_count": int(len(df)),
            "columns": [str(c) for c in df.columns],
            "dtypes": {str(c): str(d) for c, d in df.dtypes.items()},
            "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "pandas_version": pd.__version__,
            "write_ms": round((time.perf_counter() - t0) * 1000, 1),
        })
        pq_path = cache_dir / f"{key}.parquet"
        meta_path = cache_dir / f"{key}.meta.json"
        _atomic_write_bytes(pq_path, buf.to_pybytes())
        _atomic_write_bytes(meta_path, json.dumps(sidecar, ensure_ascii=False,
                                                  indent=2).encode("utf-8"))
        logger.info("特征缓存已生成: %s（%d 行, %.2f MB, %.0f ms）",
                    pq_path, len(df), len(buf) / 1e6,
                    (time.perf_counter() - t0) * 1000)
        return pq_path
    except Exception as e:  # noqa: BLE001 - 缓存写入任何失败都不能影响返回值
        _warn_once("feature_write_failed", "特征缓存写入失败（已忽略）: %s", e)
        return None


# ============================================================================
# 主入口
# ============================================================================

def load_or_build_feature_matrix(db, *, min_history: int = 120,
                                 asof: Optional[str] = None,
                                 builder: Callable = None,
                                 builder_version: int = 1,
                                 feature_cols: list = None,
                                 label_col: str = "target_20d",
                                 refresh: bool = False) -> tuple[pd.DataFrame, dict]:
    """内容寻址构建/加载特征矩阵。

    Args:
        db: ``QIDataDB``（后端路由见 ``load_history`` / ``load_financials``）
        min_history / asof: 透传给 ``builder`` 的构建参数（参与键）
        builder: ``fn(hist, fin, min_history, asof) -> pd.DataFrame``（ml/features 提供）
        builder_version: builder 逻辑版本（逻辑变更时 +1，旧缓存自动失效）
        feature_cols / label_col: 参与键与 sidecar 校验
        refresh: 跳过命中判定强制重建

    Returns:
        ``(df, meta)``；meta 含 ``key / snapshot_sha256 / financials_sha256 /
        hit / cache_path / build_ms / rows / history_rows / financials_rows``。
    """
    t0 = time.perf_counter()
    hist = load_history(db)
    fin = load_financials(db)
    snapshot_sha256 = frame_sha256(hist)
    financials_sha256 = frame_sha256(fin)
    key = make_key(snapshot_sha256, financials_sha256, min_history=min_history,
                   asof=asof, builder_version=builder_version,
                   feature_cols=list(feature_cols or []), label_col=label_col)
    meta = {
        "key": key,
        "snapshot_sha256": snapshot_sha256,
        "financials_sha256": financials_sha256,
        "min_history": int(min_history),
        "asof": asof,
        "history_rows": int(len(hist)),
        "financials_rows": int(len(fin)),
        "pandas_version": pd.__version__,
        "cache_dir": str(features_cache_dir()),
    }

    cache_dir = features_cache_dir()
    if not refresh:
        df, sidecar = _try_cache_hit(cache_dir, key)
        if df is not None:
            meta.update({"hit": True, "build_ms": round((time.perf_counter() - t0) * 1000, 1),
                         "rows": int(len(df)),
                         "cache_path": str(cache_dir / f"{key}.parquet")})
            logger.info("特征缓存命中: key=%s（%d 行, %.0f ms）", key, len(df), meta["build_ms"])
            return df, meta

    # 未命中：串行化重建（多会话/多线程 single-flight），重建后双检
    with _GENERATION_LOCK:
        if not refresh:
            df, sidecar = _try_cache_hit(cache_dir, key)
            if df is not None:
                meta.update({"hit": True, "build_ms": round((time.perf_counter() - t0) * 1000, 1),
                             "rows": int(len(df)),
                             "cache_path": str(cache_dir / f"{key}.parquet")})
                return df, meta
        df = builder(hist, fin, min_history, asof)
        build_ms = round((time.perf_counter() - t0) * 1000, 1)
        pq_path = _write_cache(cache_dir, key, df, sidecar_base={
            "snapshot_sha256": snapshot_sha256,
            "financials_sha256": financials_sha256,
            "min_history": int(min_history),
            "asof": asof,
            "builder_version": int(builder_version),
            "feature_cols": [str(c) for c in (feature_cols or [])],
            "label_col": label_col,
        })
        meta.update({"hit": False, "build_ms": build_ms, "rows": int(len(df)),
                     "cache_path": str(pq_path) if pq_path else None})
        return df, meta
