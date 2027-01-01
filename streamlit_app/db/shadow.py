# -*- coding: utf-8 -*-
"""QI-DL-038：SQLite vs PG 本地双读（ShadowReadRepository）与确定性差异比对。

设计约束：
- **只读**：``ShadowReadRepository`` 只代理显式声明的读方法名；写方法 / 其它属性一律拒绝（防双写污染数据源）；
- **返回主库结果**：业务调用方拿到的永远是 ``primary`` 的返回值，shadow（PG）差异记入 ``self.diffs`` 并可回调
  （影子期零风险旁路），``assert_no_diff()`` 供 CI 强制 0 值差；
- **比对口径**：行数、列集合/顺序、逐列 dtype、行多重集（按 PK 或全列规范化排序后逐格比对，浮点容差默认 1e-9、
  同时用规范化哈希校验整体指纹；``data_json``/``details_json`` 按解析后的 JSON 对象规范化，不受空格排版差异影响）。
"""
from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from typing import Any, Callable, Iterable, Optional, Sequence

import pandas as pd

_JSON_CANONICAL_COLS = frozenset({"data_json", "details_json"})
_TS_CANONICAL_COLS = frozenset({"ts", "updated_at", "last_updated", "login_time", "created_at"})


def _canon_ts_text(v: Any) -> str:
    """时间戳文本表示归一（SQLite 的 ISO ``T`` 分隔 vs PG shim 的空格分隔等价）。"""
    s = str(v)
    if "T" in s:
        s = s.replace("T", " ", 1)
    if s.endswith("Z"):
        s = s[:-1]
    return s


@dataclass
class ShadowDiff:
    label: str
    row_count_primary: int
    row_count_shadow: int
    row_count_match: bool
    columns_match: bool
    dtype_mismatches: dict[str, tuple[str, str]] = field(default_factory=dict)
    value_diff_count: int = 0
    sample_diffs: list[dict] = field(default_factory=list)
    hash_primary: str = ""
    hash_shadow: str = ""

    @property
    def ok(self) -> bool:
        return (self.row_count_match and self.columns_match and not self.dtype_mismatches
                and self.value_diff_count == 0 and self.hash_primary == self.hash_shadow)


def _is_na(v: Any) -> bool:
    if v is None:
        return True
    try:
        return bool(pd.isna(v))
    except (TypeError, ValueError):
        return False


def _canon_scalar(v: Any):
    """把单个标量收敛为可哈希、可跨端比较的规范化值。"""
    if _is_na(v):
        return ("__NA__",)
    if isinstance(v, bool):
        return ("b", bool(v))
    if isinstance(v, (int,)) or (hasattr(v, "item") and type(v).__module__ == "numpy" and isinstance(v.item(), int) and not isinstance(v, bool)):
        return ("i", int(v))
    if isinstance(v, float) or (hasattr(v, "item") and type(v).__module__ == "numpy" and isinstance(v.item(), float)):
        f = float(v)
        if f == 0.0:  # 消除 -0.0 与 0.0 表示差异
            f = 0.0
        # 以 1e-9 量级可分辨的精度归一（round 到 9 位小数）
        return ("f", round(f, 9))
    return ("s", str(v))


def _canon_cell(col: str, v: Any):
    if _is_na(v):
        return ("__NA__",)
    if col in _JSON_CANONICAL_COLS or isinstance(v, (dict, list)):
        obj = v if isinstance(v, (dict, list)) else json.loads(str(v))
        return ("json", json.dumps(obj, sort_keys=True, ensure_ascii=False, separators=(",", ":")))
    if col in _TS_CANONICAL_COLS:
        return ("ts", _canon_ts_text(v))
    return _canon_scalar(v)


def _float_eq(a: Any, b: Any, tol: float) -> bool:
    try:
        fa, fb = float(a), float(b)
    except (TypeError, ValueError):
        return False
    if fa == fb:
        return True
    return abs(fa - fb) <= tol


def _cell_equal(col: str, a: Any, b: Any, tol: float) -> bool:
    na, nb = _is_na(a), _is_na(b)
    if na or nb:
        return na and nb
    if col in _TS_CANONICAL_COLS:
        return _canon_ts_text(a) == _canon_ts_text(b)
    if col in _JSON_CANONICAL_COLS or isinstance(a, (dict, list)) or isinstance(b, (dict, list)):
        return _canon_cell(col, a) == _canon_cell(col, b)
    if isinstance(a, (int, float)) and not isinstance(a, bool) and isinstance(b, (int, float)) and not isinstance(b, bool):
        return _float_eq(a, b, tol)
    return a == b


def _sort_df(df: pd.DataFrame, key_cols: Optional[Sequence[str]]) -> pd.DataFrame:
    cols = list(key_cols) if key_cols else [str(c) for c in df.columns]
    use_cols = [c for c in cols if c in df.columns]
    if not use_cols or df.empty:
        return df.reset_index(drop=True)
    return df.sort_values(use_cols, kind="mergesort").reset_index(drop=True)


def compare_frames(primary: Optional[pd.DataFrame], shadow: Optional[pd.DataFrame], *,
                   label: str = "", key_cols: Optional[Sequence[str]] = None,
                   float_tol: float = 1e-9, max_samples: int = 10) -> ShadowDiff:
    """比较两份（应已各自过 legacy-shape shim 的）查询结果。"""
    np_rows = 0 if primary is None else len(primary)
    sh_rows = 0 if shadow is None else len(shadow)
    row_ok = (np_rows == sh_rows) and ((primary is None) == (shadow is None))

    p_cols = [] if primary is None else [str(c) for c in primary.columns]
    s_cols = [] if shadow is None else [str(c) for c in shadow.columns]
    cols_ok = p_cols == s_cols
    if not cols_ok or np_rows == 0 and sh_rows == 0 and not cols_ok:
        return ShadowDiff(label=label, row_count_primary=np_rows, row_count_shadow=sh_rows,
                          row_count_match=row_ok, columns_match=False)

    dtype_mm: dict[str, tuple[str, str]] = {}
    if primary is not None and shadow is not None:
        for c in p_cols:
            dp, ds = str(primary[c].dtype), str(shadow[c].dtype)
            if dp != ds:
                dtype_mm[c] = (dp, ds)

    p_sorted = _sort_df(primary, key_cols) if primary is not None else None
    s_sorted = _sort_df(shadow, key_cols) if shadow is not None else None

    p_hashes, s_hashes = [], []
    value_diffs = 0
    samples: list[dict] = []
    if p_sorted is not None and s_sorted is not None and np_rows == sh_rows and cols_ok:
        for ri in range(np_rows):
            prow, srow = p_sorted.iloc[ri], s_sorted.iloc[ri]
            p_canon = tuple(str(_canon_cell(c, prow[c])) for c in p_cols)
            s_canon = tuple(str(_canon_cell(c, srow[c])) for c in s_cols)
            p_hashes.append(hashlib.sha256(repr(p_canon).encode("utf-8")).hexdigest())
            s_hashes.append(hashlib.sha256(repr(s_canon).encode("utf-8")).hexdigest())
            for c in p_cols:
                a, b = prow[c], srow[c]
                if not _cell_equal(c, a, b, float_tol):
                    value_diffs += 1
                    if len(samples) < max_samples:
                        samples.append({"row": ri, "col": c, "primary": repr(a)[:120], "shadow": repr(b)[:120]})

    hp = hashlib.sha256("".join(p_hashes).encode("ascii")).hexdigest() if p_hashes else ""
    hs = hashlib.sha256("".join(s_hashes).encode("ascii")).hexdigest() if s_hashes else ""
    if row_ok and hp != hs and value_diffs == 0:
        # 极端情形（如 1e-9 容差内舍入边界）保守记为差异，由 ok 判定拦截
        value_diffs = max(value_diffs, 1)

    return ShadowDiff(
        label=label, row_count_primary=np_rows, row_count_shadow=sh_rows, row_count_match=row_ok,
        columns_match=cols_ok, dtype_mismatches=dtype_mm, value_diff_count=value_diffs,
        sample_diffs=samples, hash_primary=hp, hash_shadow=hs,
    )


def _canon_json_obj(obj: Any):
    """递归规范化 dict/list（float round 到 1e-9 绝对精度）用于确定性序列化。"""
    if isinstance(obj, dict):
        return {k: _canon_json_obj(obj[k]) for k in sorted(obj)}
    if isinstance(obj, list):
        return [_canon_json_obj(x) for x in obj]
    if isinstance(obj, float):
        return round(obj, 9)
    return obj


def compare_scalars_or_dicts(primary: Any, shadow: Any, *, label: str = "") -> ShadowDiff:
    """``get_fund_flow`` / ``get_macro_indices`` 等返回 dict 或非 DataFrame 的读接口比对。"""
    canon = lambda x: json.dumps(_canon_json_obj(x), sort_keys=True, ensure_ascii=False, default=str)
    a, b = canon(primary), canon(shadow)
    ok = a == b
    return ShadowDiff(
        label=label, row_count_primary=1, row_count_shadow=1, row_count_match=ok,
        columns_match=True, value_diff_count=0 if ok else 1,
        sample_diffs=[] if ok else [{"primary": a[:200], "shadow": b[:200]}],
        hash_primary=hashlib.sha256(a.encode()).hexdigest(),
        hash_shadow=hashlib.sha256(b.encode()).hexdigest(),
    )


class ShadowReadRepository:
    """主库（如 SQLite）+ 影子库（如 PG）只读代理。

    ``allowed_methods`` 之外的任何属性/方法访问都抛 ``AttributeError``（**绝不转发写方法**）。
    ``keys_by_method`` 可为各方法指定排序主键列（如 ``{"get_stock_history": ["code", "date"]}``）；
    未指定时按全列规范化排序（行多重集等价比对）。
    """

    def __init__(self, primary: Any, shadow: Any, *,
                 allowed_methods: Iterable[str],
                 keys_by_method: Optional[dict[str, Sequence[str]]] = None,
                 float_tol: float = 1e-9,
                 on_diff: Optional[Callable[[ShadowDiff], None]] = None):
        self._primary = primary
        self._shadow = shadow
        self._allowed = frozenset(allowed_methods)
        self._keys = dict(keys_by_method or {})
        self.float_tol = float(float_tol)
        self.on_diff = on_diff
        self.diffs: list[ShadowDiff] = []

    @property
    def failures(self) -> list[ShadowDiff]:
        return [d for d in self.diffs if not d.ok]

    def assert_no_diff(self) -> None:
        if self.failures:
            lines = [f"{d.label}: rows {d.row_count_primary}!={d.row_count_shadow} ok={d.row_count_match} "
                     f"cols_ok={d.columns_match} dtype_mm={d.dtype_mismatches} val_diffs={d.value_diff_count} "
                     f"samples={d.sample_diffs[:3]}" for d in self.failures]
            raise AssertionError("ShadowRead diff != 0:\n" + "\n".join(lines))

    def compare(self, method: str, *args, **kwargs) -> Any:
        if method not in self._allowed:
            raise AttributeError(f"ShadowReadRepository 拒绝非白名单方法（防双写）: {method!r}")
        p_res = getattr(self._primary, method)(*args, **kwargs)
        s_res = getattr(self._shadow, method)(*args, **kwargs)
        label = f"{method}{args!r}"
        if isinstance(p_res, pd.DataFrame) or isinstance(s_res, pd.DataFrame):
            diff = compare_frames(p_res, s_res, label=label, key_cols=self._keys.get(method), float_tol=self.float_tol)
        else:
            diff = compare_scalars_or_dicts(p_res, s_res, label=label)
        self.diffs.append(diff)
        if not diff.ok and self.on_diff is not None:
            self.on_diff(diff)
        return p_res

    def __getattr__(self, name: str):
        if name.startswith("_") or name not in self._allowed:
            raise AttributeError(name)
        return lambda *args, **kwargs: self.compare(name, *args, **kwargs)
