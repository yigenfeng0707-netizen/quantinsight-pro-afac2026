# -*- coding: utf-8 -*-
"""QI-DL-065 PostgreSQL binary COPY 协议编码/解码纯函数单测。

不依赖活库：直接构造与 PostgreSQL binary COPY 协议等价的字节流，验证
header/trailer、定长数值大端序、date/timestamptz 纪元偏移、json/jsonb 版本字节、
NULL 语义、非法输入防御，以及 encode→parse 往返逐值一致。
"""
from __future__ import annotations

import datetime as dt
import re
import struct
from pathlib import Path

import pandas as pd
import pytest

from db.pg_copy import (
    HEADER_LEN,
    MAGIC,
    OID_DECODERS,
    PG_EPOCH,
    PG_EPOCH_UTC,
    UnsupportedOidError,
    _decode_field,
    encode_copy_binary,
    parse_copy_binary,
)


def _raw_copy(rows: list[list[bytes | None]]) -> bytes:
    """按 PG binary COPY 协议手工构造字节流（模拟服务端输出）。"""
    out = bytearray(MAGIC)
    out += struct.pack(">II", 0, 0)
    pack_h = struct.Struct(">h").pack
    pack_i = struct.Struct(">i").pack
    for row in rows:
        out += pack_h(len(row))
        for v in row:
            if v is None:
                out += pack_i(-1)
            else:
                out += pack_i(len(v)) + v
    out += pack_h(-1)
    return bytes(out)


# ==================================================================
# 1. header / trailer / 类型解码
# ==================================================================

def test_constants_match_pg_protocol():
    assert MAGIC == b"PGCOPY\n\xff\r\n\x00"
    assert HEADER_LEN == 19
    assert PG_EPOCH == dt.date(2000, 1, 1)
    assert PG_EPOCH_UTC == dt.datetime(2000, 1, 1, tzinfo=dt.timezone.utc)
    # 仓库 stock_history / predictions_log 涉及的 OID 全覆盖
    for oid in (16, 20, 21, 23, 25, 114, 700, 701, 1043, 1082, 1114, 1184, 3802):
        assert oid in OID_DECODERS


def test_decode_field_all_types():
    assert _decode_field(b"\x01", "bool") is True
    assert _decode_field(b"\x00", "bool") is False
    assert _decode_field(struct.pack(">h", -7), "int2") == -7
    assert _decode_field(struct.pack(">i", 123456), "int4") == 123456
    assert _decode_field(struct.pack(">q", 9_000_000_000), "int8") == 9_000_000_000
    assert _decode_field(struct.pack(">f", 1.5), "float4") == 1.5
    assert _decode_field(struct.pack(">d", 3.141592653589793), "float8") == 3.141592653589793
    assert _decode_field("中文".encode("utf-8"), "text") == "中文"
    assert _decode_field(b"600519", "varchar") == "600519"
    assert _decode_field(b"col_a", "name") == "col_a"
    assert _decode_field(struct.pack(">i", 0), "date") == PG_EPOCH
    assert _decode_field(struct.pack(">q", 0), "timestamp") == dt.datetime(2000, 1, 1)
    assert _decode_field(struct.pack(">q", 0), "timestamptz") == PG_EPOCH_UTC
    assert _decode_field(b"\x01" + '{"a": 1, "b": "中"}'.encode("utf-8"), "jsonb") == {"a": 1, "b": "中"}
    assert _decode_field(b"\x01" + b"[1,2]", "json") == [1, 2]
    assert _decode_field(None, "float8") is None
    assert _decode_field(b"abc", None) is None


def test_decode_field_rejects_bad_jsonb_and_unknown_kind():
    with pytest.raises(ValueError, match="版本字节非 1"):
        _decode_field(b"\x02{}", "jsonb")
    with pytest.raises(UnsupportedOidError):
        _decode_field(b"\x00", "numeric")


def test_parse_copy_binary_empty_table():
    df = parse_copy_binary(_raw_copy([]), ["code", "close"], ["code", "close"])
    assert df.empty and list(df.columns) == ["code", "close"]


def test_parse_copy_binary_typed_frame_with_nulls():
    d = (dt.date(2024, 3, 1) - PG_EPOCH).days
    ts = int((dt.datetime(2024, 3, 1, 12, 0, tzinfo=dt.timezone.utc) - PG_EPOCH_UTC).total_seconds() * 1_000_000)
    buf = _raw_copy([
        [b"600519", struct.pack(">d", 1700.5), struct.pack(">i", d), struct.pack(">q", ts), b"\x01{}"],
        [b"000001", None, struct.pack(">i", d + 1), None, None],
    ])
    kinds = ["text", "float8", "date", "timestamptz", "jsonb"]
    cols = ["code", "close", "date", "ts", "meta"]
    df = parse_copy_binary(buf, kinds, cols)
    assert list(df.columns) == cols
    assert df["code"].tolist() == ["600519", "000001"]
    assert df["close"].iloc[0] == 1700.5 and np_nan(df["close"].iloc[1])
    assert df["date"].iloc[0] == dt.date(2024, 3, 1)
    assert df["ts"].iloc[0] == dt.datetime(2024, 3, 1, 12, 0, tzinfo=dt.timezone.utc)
    assert df["meta"].iloc[0] == {}
    assert df["meta"].iloc[1] is None


def np_nan(v) -> bool:
    import math
    return isinstance(v, float) and math.isnan(v)


# ==================================================================
# 2. 非法输入防御
# ==================================================================

def test_parse_rejects_bad_header_and_flags():
    with pytest.raises(ValueError, match="header"):
        parse_copy_binary(b"not-a-pg-copy-stream" * 3, ["text"], ["c"])
    bad_flags = MAGIC + struct.pack(">II", 1, 0) + struct.pack(">h", -1)
    with pytest.raises(ValueError, match="OID"):
        parse_copy_binary(bad_flags, ["text"], ["c"])
    # header extension 非空时跳过扩展段仍能解析
    ext = MAGIC + struct.pack(">II", 0, 4) + b"\x00\x00\x00\x00" + struct.pack(">h", 1) \
        + struct.pack(">i", 2) + b"ok" + struct.pack(">h", -1)
    df = parse_copy_binary(ext, ["text"], ["c"])
    assert df["c"].tolist() == ["ok"]


def test_parse_rejects_field_count_mismatch_and_trailing_bytes():
    buf = _raw_copy([[b"a"]])
    with pytest.raises(ValueError, match="字段数"):
        parse_copy_binary(buf, ["text", "text"], ["c1", "c2"])
    with pytest.raises(ValueError, match="剩余"):
        parse_copy_binary(buf + b"junk", ["text"], ["c1"])
    truncated = buf[:-2]
    with pytest.raises(ValueError):
        parse_copy_binary(truncated, ["text"], ["c1"])


def test_parse_rejects_unsupported_kind():
    buf = _raw_copy([[b"123.45"]])
    with pytest.raises(UnsupportedOidError):
        parse_copy_binary(buf, ["numeric"], ["c"])


# ==================================================================
# 3. encode → parse 往返与 NULL / 时区语义
# ==================================================================

def test_encode_roundtrip_all_supported_kinds():
    kinds = ["bool", "int2", "int4", "int8", "float4", "float8",
             "text", "date", "timestamp", "timestamptz", "jsonb"]
    cols = [f"c{i}" for i in range(len(kinds))]
    row = (True, -12, 34567, 9_876_543_210, 0.5, 3.141592653589793,
           "中文-A", dt.date(2025, 6, 30), dt.datetime(2025, 6, 30, 8, 15),
           dt.datetime(2025, 6, 30, 8, 15, tzinfo=dt.timezone.utc), {"k": "中"})
    buf = encode_copy_binary([row], kinds)
    df = parse_copy_binary(buf, kinds, cols)
    assert len(df) == 1
    assert bool(df["c0"].iloc[0]) is True
    assert df["c1"].iloc[0] == -12 and df["c2"].iloc[0] == 34567
    assert df["c3"].iloc[0] == 9_876_543_210
    assert df["c4"].iloc[0] == 0.5
    assert df["c5"].iloc[0] == 3.141592653589793
    assert df["c6"].iloc[0] == "中文-A"
    assert df["c7"].iloc[0] == dt.date(2025, 6, 30)
    assert df["c8"].iloc[0] == dt.datetime(2025, 6, 30, 8, 15)
    assert df["c9"].iloc[0] == dt.datetime(2025, 6, 30, 8, 15, tzinfo=dt.timezone.utc)
    assert df["c10"].iloc[0] == {"k": "中"}


def test_encode_null_nan_inf_and_naive_timestamptz():
    from db.shim import CN_TZ
    kinds = ["timestamptz", "date", "text", "float8"]
    cols = ["ts", "asof_date", "model_id", "pred_20d"]
    ts_naive = dt.datetime(2026, 1, 2, 9, 30, 0)
    buf = encode_copy_binary([
        (ts_naive, "2026-01-02", "m1", float("nan")),
        (None, None, "m2", float("inf")),
    ], kinds)
    df = parse_copy_binary(buf, kinds, cols)
    assert df["ts"].iloc[0] == ts_naive.replace(tzinfo=CN_TZ).astimezone(dt.timezone.utc)
    assert df["asof_date"].iloc[0] == dt.date(2026, 1, 2)
    assert df["model_id"].tolist() == ["m1", "m2"]
    assert all(v is None for v in df["pred_20d"])  # NaN/inf 均编码为 SQL NULL
    assert pd.isna(df["ts"].iloc[1]) and pd.isna(df["asof_date"].iloc[1])


def test_encode_rejects_row_width_and_unknown_kind():
    with pytest.raises(ValueError, match="字段数"):
        encode_copy_binary([(1, 2)], ["int4"],)
    with pytest.raises(UnsupportedOidError):
        encode_copy_binary([("1.2",)], ["numeric"])


def test_predictions_copy_contract_matches_column_types():
    """COPY 契约需与 predictions_log 表定义一致（防止列增删后静默写错列）。"""
    from db.repo.predictions import _COPY_COLS, _COPY_KINDS
    schema = (Path(__file__).resolve().parents[2] / "deploy" / "pg" / "01_schema.sql").read_text(encoding="utf-8")
    assert list(_COPY_COLS) == ["ts", "model_id", "code", "asof_date", "pred_20d"]
    assert list(_COPY_KINDS) == ["timestamptz", "text", "text", "date", "float8"]
    assert "predictions_log" in schema and re.search(r"pred_20d\s+double precision", schema)
