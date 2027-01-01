# -*- coding: utf-8 -*-
"""时间戳文本解析（QI-DL-013 / A1）

库里 TEXT 时间戳有三种写法：
  - ``YYYY-MM-DD HH:MM:SS``        qi 库各表（data_meta 等）
  - ``YYYY-MM-DDTHH:MM:SS``        data_meta 的 ISO-T 行
  - ``YYYY-MM-DDTHH:MM:SS.ffffff`` users.db 全部（``datetime.now().isoformat()``）

``parse_ts()`` 统一兼容三者，返回 **naive** ``datetime``（按本地时间理解；带时区的值先转本地再去 tzinfo），
解析失败返回 ``None``（绝不抛）。另接受 ``YYYY-MM-DD``（当日零点）与结尾 ``Z`` / ``+08:00`` 偏移。
"""

from __future__ import annotations

from datetime import datetime
from typing import Optional

# 兜底格式：Python 3.11 的 fromisoformat 已覆盖大部分，这里保证更老/更怪的输入也可解析
_FALLBACK_FORMATS = (
    "%Y-%m-%d %H:%M:%S.%f",
    "%Y-%m-%d %H:%M:%S",
    "%Y-%m-%dT%H:%M:%S.%f",
    "%Y-%m-%dT%H:%M:%S",
    "%Y-%m-%d %H:%M",
    "%Y-%m-%dT%H:%M",
    "%Y-%m-%d",
)


def _to_local_naive(dt: datetime) -> datetime:
    if dt.tzinfo is not None:
        dt = dt.astimezone().replace(tzinfo=None)
    return dt


def parse_ts(value) -> Optional[datetime]:
    """解析 TEXT 时间戳为 naive 本地 ``datetime``；空值 / 无法解析返回 ``None``。"""
    if value is None:
        return None
    if isinstance(value, datetime):
        return _to_local_naive(value)
    s = str(value).strip()
    if not s or s.lower() in ("none", "nan", "nat"):
        return None

    dt: Optional[datetime] = None
    try:
        # 3.11 起接受空格 / 'T' 分隔、微秒、'Z' 与 ±HH:MM 偏移
        dt = datetime.fromisoformat(s)
    except ValueError:
        for fmt in _FALLBACK_FORMATS:
            try:
                dt = datetime.strptime(s, fmt)
                break
            except ValueError:
                continue
    if dt is None:
        return None
    return _to_local_naive(dt)


def format_ts(dt: datetime) -> str:
    """统一输出 ``YYYY-MM-DD HH:MM:SS``（qi 库口径）。"""
    return dt.strftime("%Y-%m-%d %H:%M:%S")


def normalize_ts(value) -> Optional[str]:
    """任意已支持格式 → ``YYYY-MM-DD HH:MM:SS``；无法解析返回 ``None``。"""
    dt = parse_ts(value)
    return format_ts(dt) if dt is not None else None


def age_minutes(value, now: Optional[datetime] = None) -> Optional[float]:
    """距现在的分钟数；无法解析返回 ``None``。"""
    dt = parse_ts(value)
    if dt is None:
        return None
    now = now or datetime.now()
    return (now - dt).total_seconds() / 60.0
