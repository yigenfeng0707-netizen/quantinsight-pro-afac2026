# -*- coding: utf-8 -*-
"""QI-DL-032 PR-B：PredictionsRepository + MetaRepository.quality_log

覆盖:
1. predictions_log：log_batch upsert 幂等（同键覆盖、COALESCE 保旧值）、get 过滤 / 排序 / limit / 空→None
2. 唯一索引缺失时回退追加写并告警（A3 历史契约）
3. SA 路径 read_sql 与裸连接 dtype / 值逐位一致
4. quality_log：log_quality ↔ get_quality_log 往返、最新在前、失败只记日志不抛
5. QIDataDB 门面委托；两个仓库共享同一个 Engine
"""

import json
import logging
import sqlite3

import pandas as pd
import pytest
from sqlalchemy import text

from db.engine import Engine
from db.repo.meta import MetaRepository
from db.repo.predictions import PREDLOG_UNIQUE_INDEX, PredictionsRepository, has_unique_index
from features import sqlite_data_layer as SDL

ROWS = [("600519", "2024-01-02", 0.61), ("000001", "2024-01-02", -0.12), ("300750", "2024-01-02", 0.05)]


@pytest.fixture
def db(tmp_path, monkeypatch):
    """完整 schema（_init_db 含 A3 唯一索引迁移）的 tmp 库 + 门面实例。"""
    monkeypatch.setenv("QI_DATA_DB", str(tmp_path / "qi_data.db"))   # 绝不碰已跟踪的 data/qi_data.db
    monkeypatch.setattr(SDL.QIDataDB, "_instance", None)
    inst = SDL.QIDataDB(str(tmp_path / "qi_data.db"))
    yield inst
    inst.close()


@pytest.fixture
def preds(db):
    return db._predictions


def _raw(sql, params=()):
    c = sqlite3.connect(str(SDL.QIDataDB._instance._db_path))
    try:
        return c.execute(sql, params).fetchall()
    finally:
        c.close()


def test_log_batch_upsert_is_idempotent_and_get_sorted_desc(preds):
    assert preds.get() is None                                   # 空 → None
    assert preds.log_batch("m1", ROWS) == 3
    got = preds.get()
    assert list(got["code"]) == ["300750", "000001", "600519"]   # ORDER BY id DESC
    assert got["pred_20d"].tolist() == [0.05, -0.12, 0.61]
    # 同键再写：覆盖而非追加
    preds.log_batch("m1", [("600519", "2024-01-02", 0.70)])
    assert len(preds.get()) == 3
    assert float(preds.get(model_id="m1").query("code == '600519'")["pred_20d"].iloc[0]) == 0.70


def test_upsert_coalesce_keeps_old_value_on_null(preds):
    preds.log_batch("m1", [("600519", "2024-01-02", 0.61)])
    preds.log_batch("m1", [("600519", "2024-01-02", None)])     # 新批次 NULL 不擦旧值
    row = _raw("SELECT pred_20d FROM predictions_log WHERE code='600519'")
    assert row == [(0.61,)]


def test_get_filters_by_model_and_limit(preds):
    preds.log_batch("m1", ROWS)
    preds.log_batch("m2", [("600519", "2024-01-02", 0.1)])
    assert set(preds.get(model_id="m1")["model_id"]) == {"m1"} and len(preds.get(model_id="m1")) == 3
    assert len(preds.get(model_id="m2")) == 1
    assert len(preds.get(limit=2)) == 2                          # 跨 model 取最近 2 条
    assert preds.get(model_id="nope") is None


def test_log_batch_empty_rows_is_noop(preds):
    assert preds.log_batch("m1", []) == 0 and preds.get() is None


def test_fallback_append_when_unique_index_missing(preds, db, caplog):
    c = sqlite3.connect(str(db._db_path))
    c.execute(f"DROP INDEX {PREDLOG_UNIQUE_INDEX}")
    c.commit()
    c.close()
    with caplog.at_level(logging.WARNING, logger="db.repo.predictions"):
        preds.log_batch("m1", [("600519", "2024-01-02", 0.1)])
        preds.log_batch("m1", [("600519", "2024-01-02", 0.2)])   # 无索引 → 追加两行
    assert len(_raw("SELECT id FROM predictions_log")) == 2
    assert any("回退为追加写入" in r.message for r in caplog.records)
    # has_unique_index 在 SA 连接上与裸连接判断一致
    with preds.write() as conn:
        assert has_unique_index(conn) is False


def test_predictions_get_dtype_parity_sa_vs_raw(preds, db):
    preds.log_batch("m1", ROWS)
    c = sqlite3.connect(str(db._db_path))
    expected = pd.read_sql("SELECT * FROM predictions_log ORDER BY id DESC", c)
    c.close()
    pd.testing.assert_frame_equal(preds.get(), expected, check_dtype=True, check_exact=True)


def test_quality_log_roundtrip_newest_first(db):
    meta: MetaRepository = db._meta
    assert meta.get_quality_log() is None
    meta.log_quality("PASS", {"n": 1}, now="2027-01-01 10:00:00")
    meta.log_quality("WARN", {"n": 2, "why": "x"}, now="2027-01-01 10:00:01")
    got = meta.get_quality_log(10)
    assert list(got["overall"]) == ["WARN", "PASS"] and list(got["ts"]) == ["2027-01-01 10:00:01", "2027-01-01 10:00:00"]
    assert json.loads(got["details_json"].iloc[1]) == {"n": 1}
    assert len(meta.get_quality_log(1)) == 1
    # 失败只记日志不抛（不可序列化的 details）
    meta.log_quality("PASS", {"bad": object()})
    assert len(meta.get_quality_log()) == 2                    # 没有写入半行


def test_facade_delegates_and_repos_share_engine(db):
    assert isinstance(db._predictions, PredictionsRepository) and isinstance(db._meta, MetaRepository)
    assert db._predictions._engine is db._meta._engine is db._engine
    db.log_predictions("m1", ROWS)                               # log_predictions == log_predictions_batch
    assert len(db.get_predictions()) == 3
    db.log_predictions_batch("m1", [("600519", "2024-01-02", 0.9)])
    assert len(db.get_predictions(model_id="m1", limit=5)) == 3
    db.log_quality("PASS", {"a": 1})
    assert db.get_quality_log()["overall"].tolist() == ["PASS"]
