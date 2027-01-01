# -*- coding: utf-8 -*-
"""QI-DL-038 ShadowReadRepository / compare_frames 单元测试。"""
import pandas as pd
import pytest

from db.shadow import ShadowReadRepository, compare_frames


def test_identical_frames_different_row_order_and_json_spacing_ok():
    p = pd.DataFrame({
        "code": ["600519", "000001"], "date": ["2024-01-02", "2024-01-02"],
        "close": [1700.5, 10.0], "volume": [100.0, 200.0],
        "data_json": ['{"a": 1, "b": [2, 3]}', '{"a": 4, "b": []}'],
    })
    s = p.iloc[::-1].reset_index(drop=True).copy()  # 行序变为 000001, 600519
    s["data_json"] = ['{"b":[],"a":4}', '{"b":[2,3],"a":1}']
    diff = compare_frames(p, s, key_cols=["code"])
    assert diff.ok and diff.hash_primary == diff.hash_shadow


def test_value_and_dtype_and_row_count_diffs_caught():
    p = pd.DataFrame({"code": ["a", "b"], "v": [1.0, 2.0]})
    s = pd.DataFrame({"code": ["b", "a"], "v": [2.0, 1.0 + 1e-10]})
    # 1e-10 在 1e-9 容差内（hash 规范化 round(...,9) 亦一致）
    assert compare_frames(p, s).ok
    s2 = s.copy()
    s2.loc[s2["code"] == "a", "v"] = 1.001
    d2 = compare_frames(p, s2)
    assert not d2.ok and d2.value_diff_count == 1 and d2.sample_diffs[0]["col"] == "v"

    s3 = p.copy()
    s3["v"] = s3["v"].astype("int64")
    assert not compare_frames(p, s3).ok  # dtype mismatch 不被哈希掩盖

    assert not compare_frames(p, p.iloc[:1]).row_count_match
    assert not compare_frames(None, p).row_count_match
    assert compare_frames(None, None).ok
    assert not compare_frames(p, pd.DataFrame({"other": [1]})).columns_match


class _FakeRepo:
    def __init__(self, df):
        self._df = df
        self.calls = []

    def get_x(self, code):
        self.calls.append(code)
        return self._df[self._df["code"] == code] if not self._df.empty else self._df

    def upsert_x(self, code):
        raise AssertionError("写方法绝不允许被影子代理调用")


def test_shadow_repository_is_read_only_and_returns_primary():
    p_df = pd.DataFrame({"code": ["600519"], "v": [1.0]})
    s_df = pd.DataFrame({"code": ["600519"], "v": [2.0]})
    sr = ShadowReadRepository(_FakeRepo(p_df), _FakeRepo(s_df), allowed_methods=["get_x"])
    got = sr.get_x("600519")
    assert got.iloc[0]["v"] == 1.0  # 永远返回主库结果
    assert len(sr.diffs) == 1 and len(sr.failures) == 1
    with pytest.raises(AssertionError):
        sr.assert_no_diff()
    with pytest.raises(AttributeError):
        sr.upsert_x("600519")


def test_shadow_repository_dict_results_compared():
    class _DictRepo:
        def __init__(self, d):
            self._d = d

        def get_map(self):
            return self._d

    sr = ShadowReadRepository(_DictRepo({"2024-01-01": {"v": 1}}), _DictRepo({"2024-01-01": {"v": 2}}),
                              allowed_methods=["get_map"])
    sr.get_map()
    assert len(sr.failures) == 1
