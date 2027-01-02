# -*- coding: utf-8 -*-
"""PostgreSQL binary COPY 读侧帧加载器（QI-DL-065）

训练/监控管线在 PG 后端需把 ``stock_history`` 全表（19 万行+）读进 pandas。
原路径 ``pd.read_sql(SELECT * ...)`` 走 text 协议 + 逐行 Python 日期/数值转换；
PostgreSQL ``COPY (...) TO STDOUT (FORMAT binary)`` 使用紧凑二进制行协议，
避开文本转义与日期字符串解析，并把列类型从 cursor description 的 OID 一次读出。

二进制 COPY 格式（PostgreSQL 协议，稳定自 9.x）：
  header: 11B magic ``PGCOPY\\n\\xff\\r\\n\\0`` + 4B flags + 4B header extension len
  tuple*: 2B 字段数 n (-1 = 结束标记) + n × (4B 长度 + 原始字节；-1 = NULL)
  数值为网络字节序 big-endian（int2/int4/int8/float4/float8）；
  date = int32 距 2000-01-01 天数；timestamptz = int64 距 2000-01-01 微秒数；
  json/jsonb = 1B 版本(1) + UTF-8 JSON 文本。

输出经 ``db.shim.apply_frame_shim(df, is_pg=True)`` 收敛回 SQLite legacy 形状
（date→'YYYY-MM-DD' str、volume→float64、timestamptz→Asia/Shanghai 字符串），
与仓库层 ``_read_df`` **逐位一致**（G7 dtype 契约与 QI-DL-061 内容哈希不受影响）。

安全：``query`` 仅由仓库层常量 SQL 构造（不接受用户输入）；未知 OID 抛
``UnsupportedOidError``，由调用方回退 ``_read_df``，绝不静默丢列。
"""

from __future__ import annotations

import datetime as _dt
import json
import struct
from typing import Iterable, Optional

import pandas as pd

MAGIC = b"PGCOPY\n\xff\r\n\x00"
HEADER_LEN = 19  # 11 magic + 4 flags + 4 header extension length
PG_EPOCH = _dt.date(2000, 1, 1)
PG_EPOCH_UTC = _dt.datetime(2000, 1, 1, tzinfo=_dt.timezone.utc)

# PostgreSQL OID → 解码器名称
OID_DECODERS = {
    16: "bool",        # boolean
    21: "int2",        # smallint
    23: "int4",        # integer
    20: "int8",        # bigint
    700: "float4",     # real
    701: "float8",     # double precision
    25: "text",
    19: "name",
    1043: "varchar",
    1082: "date",
    1114: "timestamp",
    1184: "timestamptz",
    114: "json",
    3802: "jsonb",
}


class UnsupportedOidError(ValueError):
    """COPY 流中出现未支持的列 OID（调用方回退文本读路径）。"""


def _decode_field(raw: Optional[bytes], kind: str):
    if raw is None or kind is None:
        return None
    if kind in ("text", "name", "varchar"):
        return raw.decode("utf-8")
    if kind == "bool":
        return raw[0] != 0
    if kind == "int2":
        return struct.unpack(">h", raw)[0]
    if kind == "int4":
        return struct.unpack(">i", raw)[0]
    if kind == "int8":
        return struct.unpack(">q", raw)[0]
    if kind == "float4":
        return struct.unpack(">f", raw)[0]
    if kind == "float8":
        return struct.unpack(">d", raw)[0]
    if kind == "date":
        return PG_EPOCH + _dt.timedelta(days=struct.unpack(">i", raw)[0])
    if kind == "timestamp":
        return _dt.datetime(2000, 1, 1) + _dt.timedelta(
            microseconds=struct.unpack(">q", raw)[0])
    if kind == "timestamptz":
        return PG_EPOCH_UTC + _dt.timedelta(microseconds=struct.unpack(">q", raw)[0])
    if kind in ("json", "jsonb"):
        if not raw or raw[0] != 1:
            raise ValueError("非法 json/jsonb 二进制编码（版本字节非 1）")
        return json.loads(raw[1:].decode("utf-8"))
    raise UnsupportedOidError(kind)


# 预编译 struct（热循环里避免重复构造/函数调用）
_S_H = struct.Struct(">h")
_S_I = struct.Struct(">i")
_S_Q = struct.Struct(">q")
_S_D = struct.Struct(">d")
_S_F = struct.Struct(">f")
_UH = _S_H.unpack_from
_UI = _S_I.unpack_from
_UQ = _S_Q.unpack_from
_UD = _S_D.unpack_from
_UF = _S_F.unpack_from


def parse_copy_binary(buf: bytes, kinds: list[str], columns: list[str]) -> pd.DataFrame:
    """解析完整 binary COPY 字节流为 DataFrame（纯函数，便于独立单测；热路径内联解码）。"""
    if len(buf) < HEADER_LEN or buf[:11] != MAGIC:
        raise ValueError("非法 PG binary COPY header")
    flags, ext_len = struct.unpack_from(">II", buf, 11)
    if flags & 1:  # OIDs included（本客户端从不请求，防御性检查）
        raise ValueError("PG binary COPY 含 OID 段，不支持")
    pos = HEADER_LEN + ext_len
    total = len(buf)
    n_fields = len(kinds)
    col_data: list[list] = [[] for _ in range(n_fields)]
    appenders = [c.append for c in col_data]
    saw_trailer = False
    # 常见定长解码器直接绑定局部变量（避免热循环里 _decode_field 的函数调用开销）
    while pos < total:
        n = _UH(buf, pos)[0]
        pos += 2
        if n == -1:    # trailer
            saw_trailer = True
            break
        if n != n_fields:
            raise ValueError(f"COPY tuple 字段数 {n} != 预期 {n_fields}")
        for i in range(n_fields):
            ln = _UI(buf, pos)[0]
            pos += 4
            if ln == -1:
                appenders[i](None)
                continue
            k = kinds[i]
            if k == "float8":
                appenders[i](_UD(buf, pos)[0])
            elif k == "text" or k == "varchar" or k == "name":
                appenders[i](buf[pos:pos + ln].decode("utf-8"))
            elif k == "int8":
                appenders[i](_UQ(buf, pos)[0])
            elif k == "int4":
                appenders[i](_UI(buf, pos)[0])
            elif k == "date":
                appenders[i](PG_EPOCH + _dt.timedelta(days=_UI(buf, pos)[0]))
            elif k == "float4":
                appenders[i](_UF(buf, pos)[0])
            elif k == "int2":
                appenders[i](_UH(buf, pos)[0])
            elif k == "bool":
                appenders[i](buf[pos] != 0)
            elif k == "timestamp":
                appenders[i](_dt.datetime(2000, 1, 1) + _dt.timedelta(microseconds=_UQ(buf, pos)[0]))
            elif k == "timestamptz":
                appenders[i](PG_EPOCH_UTC + _dt.timedelta(microseconds=_UQ(buf, pos)[0]))
            elif k == "json" or k == "jsonb":
                appenders[i](json.loads(buf[pos + 1:pos + ln].decode("utf-8")))
            else:
                raise UnsupportedOidError(k)
            pos += ln
    if pos != total:
        raise ValueError(f"COPY 流解析后剩余 {total - pos} 字节（格式损坏）")
    if not saw_trailer:
        raise ValueError("COPY 流缺少 -1 结束标记（流被截断）")
    return pd.DataFrame({c: v for c, v in zip(columns, col_data)}, columns=columns)


def read_copy_frame(sa_conn, query: str, *, apply_shim: bool = True) -> pd.DataFrame:
    """对活库执行 ``COPY (<query>) TO STDOUT (FORMAT binary)`` 并还原为 legacy-shape DataFrame。

    ``sa_conn``：SQLAlchemy Connection（取底层 psycopg3 DBAPI 连接）或裸 psycopg3 Connection。
    先用 ``query LIMIT 0`` 获取列名与 OID（binary COPY 本身不返回列描述），
    再流式读取 COPY 字节；全程只读。
    """
    from db.shim import apply_frame_shim

    raw = getattr(sa_conn, "connection", None)
    dbapi = getattr(raw, "dbapi_connection", None) if raw is not None else None
    conn = dbapi if dbapi is not None else sa_conn

    with conn.cursor() as cur:
        cur.execute(f"SELECT * FROM ({query.rstrip().rstrip(';')}) AS _qi_copy_src LIMIT 0")
        columns = [d.name for d in cur.description]
        kinds = [OID_DECODERS.get(d.type_code) for d in cur.description]
        if any(k is None for k in kinds):
            unsupported = sorted({d.type_code for d in cur.description if d.type_code not in OID_DECODERS})
            raise UnsupportedOidError(f"未支持的 OID: {unsupported}")
    buf = bytearray()
    with conn.cursor().copy(f"COPY ({query.rstrip().rstrip(';')}) TO STDOUT (FORMAT binary)") as copy:
        while True:
            chunk = copy.read()
            if not chunk:
                break
            buf.extend(chunk)
    df = parse_copy_binary(bytes(buf), kinds, columns)
    if apply_shim:
        df = apply_frame_shim(df, is_pg=True)
    return df


# ============================================================================
# 写侧：构造 binary COPY 字节流（训练预测批量幂等落库用）
# ============================================================================

def encode_copy_binary(rows: Iterable[tuple], kinds: list[str]) -> bytes:
    """把 Python 值行编码为 PostgreSQL binary COPY 载荷（含 header/trailer）。

    支持读侧同款 OID 解码器名称；``None`` → 长度 -1（SQL NULL）；
    date → int32 days since 2000-01-01；timestamptz → int64 us since 2000-01-01 UTC；
    json/jsonb → 1B 版本 1 + UTF-8 JSON；NaN/inf float → NULL（PG float8 不接受字面量）。
    """
    import math
    out = bytearray(MAGIC)
    out += struct.pack(">II", 0, 0)
    n_fields = len(kinds)
    pack_h = struct.Struct(">h").pack
    pack_i = struct.Struct(">i").pack
    pack_q = struct.Struct(">q").pack
    pack_d = struct.Struct(">d").pack
    for row in rows:
        if len(row) != n_fields:
            raise ValueError(f"COPY 行字段数 {len(row)} != 预期 {n_fields}")
        out += pack_h(n_fields)
        for v, k in zip(row, kinds):
            if v is None:
                out += pack_i(-1)
                continue
            if k == "float8" or k == "float4":
                fv = float(v)
                if not math.isfinite(fv):
                    out += pack_i(-1)
                    continue
                raw = pack_d(fv) if k == "float8" else struct.pack(">f", fv)
            elif k in ("text", "varchar", "name"):
                raw = str(v).encode("utf-8")
            elif k == "bool":
                raw = b"\x01" if v else b"\x00"
            elif k == "int2":
                raw = struct.pack(">h", int(v))
            elif k == "int4":
                raw = pack_i(int(v))
            elif k == "int8":
                raw = pack_q(int(v))
            elif k == "date":
                if isinstance(v, _dt.datetime):
                    d = v.date()
                elif isinstance(v, _dt.date):
                    d = v
                else:
                    d = _dt.date.fromisoformat(str(v))
                raw = pack_i((d - PG_EPOCH).days)
            elif k in ("timestamp", "timestamptz"):
                dt = v if isinstance(v, _dt.datetime) else _dt.datetime.fromisoformat(str(v))
                if k == "timestamp":
                    epoch = _dt.datetime(2000, 1, 1)
                    if dt.tzinfo is not None:
                        dt = dt.replace(tzinfo=None)
                elif dt.tzinfo is None:
                    from db.shim import CN_TZ
                    dt = dt.replace(tzinfo=CN_TZ)   # 与 db.dialect.ts_expr 同口径：naive = Asia/Shanghai
                else:
                    dt = dt.astimezone(_dt.timezone.utc)
                delta = dt - (epoch if k == "timestamp" else PG_EPOCH_UTC)
                raw = pack_q(delta.days * 86400 * 1_000_000 + delta.seconds * 1_000_000 + delta.microseconds)
            elif k in ("json", "jsonb"):
                raw = b"\x01" + json.dumps(v, ensure_ascii=False).encode("utf-8")
            else:
                raise UnsupportedOidError(k)
            out += pack_i(len(raw))
            out += raw
    out += pack_h(-1)  # trailer
    return bytes(out)


def copy_rows_binary(sa_conn, table: str, columns: list[str], kinds: list[str],
                     rows: Iterable[tuple]) -> int:
    """用 binary COPY 协议批量写入（调用方负责事务与幂等 UPSERT）。

    ``table`` 通常为事务内 TEMP staging 表；返回编码行数。
    """
    raw = getattr(sa_conn, "connection", None)
    dbapi = getattr(raw, "dbapi_connection", None) if raw is not None else None
    conn = dbapi if dbapi is not None else sa_conn
    row_list = list(rows)
    payload = encode_copy_binary(row_list, kinds)
    col_sql = ", ".join(f'"{c}"' for c in columns)
    with conn.cursor().copy(f"COPY {table} ({col_sql}) FROM STDIN (FORMAT binary)") as copy:
        copy.write(payload)
    return len(row_list)
