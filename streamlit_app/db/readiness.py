# -*- coding: utf-8 -*-
"""就绪探针（readiness，QI-DL-041）：与 liveness 严格分离。

- **liveness**（``Dockerfile HEALTHCHECK`` / keepalive 的 ``/_stcore/health``）：只表示 Streamlit/Tornado
  进程活着，不碰数据库；
- **readiness**（本模块）：在当前后端（``QI_DB_BACKEND=sqlite|postgres``）的只读连接上执行
  ``SELECT 1``，结果缓存 **10 秒**——10s 内重复调用直接返回缓存，不新建连接/不打库；失败结果同样缓存，
  避免 DB 抖动期间被探测流量放大。线程安全（Streamlit rerun / 守护线程 / CLI 均可调用）。
- 只读：sqlite 走 ``mode=ro``（NullPool），postgres 走 ro 连接池（``QI_PG_RO_DSN`` 或 ``QI_PG_DSN``）。
- CLI：``python scripts/readiness.py``（退出码 0=ready / 1=not ready，单行 JSON）。
- 边界：魔搭创空间只暴露 7860（Tornado 自有路由，不能挂自定义 HTTP 路径），因此 readiness 以
  "进程内函数 + CLI" 形式独立存在，不改变 ``/_stcore/health``；远程 keepalive 仍探 ``/``，
  见 ``.github/workflows/keepalive.yml``（DB/页面异常只告警不 redeploy）。
"""
from __future__ import annotations

import threading
import time
from datetime import datetime, timezone
from typing import Any, Dict, Optional

from db.engine import get_engine

# readiness 缓存有效期（秒）
CACHE_TTL_S = 10.0

_lock = threading.Lock()
_cache: Optional[Dict[str, Any]] = None  # {"mono": float, "result": dict}


def _now() -> float:
    return time.monotonic()


def _iso_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _probe(engine=None) -> Dict[str, Any]:
    """真正打一次库：只读连接上 ``SELECT 1``。任何异常都收敛为 ``ready=False``（不向上抛）。"""
    t0 = _now()
    backend = "unknown"
    ready = False
    error: Optional[str] = None
    try:
        eng = engine if engine is not None else get_engine()
        backend = eng.backend
        from sqlalchemy import text

        sa = eng.sa(read_only=True)
        with sa.connect().execution_options(isolation_level="AUTOCOMMIT") as conn:
            val = conn.execute(text("SELECT 1")).scalar_one()
        ready = (val == 1)
        if not ready:
            error = f"SELECT 1 返回 {val!r}"
    except Exception as e:  # noqa: BLE001 - 就绪探测只回报状态，绝不把异常抛给调用方
        error = f"{type(e).__name__}: {e}"
    latency_ms = round((_now() - t0) * 1000.0, 2)
    return {"ready": bool(ready), "backend": backend, "latency_ms": latency_ms, "error": error}


def check_readiness(*, force: bool = False, engine=None) -> Dict[str, Any]:
    """返回就绪状态（10s 缓存）；``force=True`` 跳过缓存立即探测。"""
    global _cache
    now = _now()
    with _lock:
        if not force and _cache is not None:
            age = now - _cache["mono"]
            if 0.0 <= age < CACHE_TTL_S:
                res = dict(_cache["result"])
                res["cached"] = True
                res["cache_age_s"] = round(age, 3)
                return res
        res = _probe(engine)
        res["checked_at"] = _iso_now()
        res["cached"] = False
        res["cache_age_s"] = 0.0
        _cache = {"mono": now, "result": {k: v for k, v in res.items() if k not in ("cached", "cache_age_s")}}
        return res


def invalidate_readiness_cache() -> None:
    """清空缓存（测试 / 配置变更后使用）。"""
    global _cache
    with _lock:
        _cache = None


__all__ = ["CACHE_TTL_S", "check_readiness", "invalidate_readiness_cache"]
