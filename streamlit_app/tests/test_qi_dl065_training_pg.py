# -*- coding: utf-8 -*-
"""QI-DL-065 训练管线切 PG + COPY binary / predictions_log 幂等写入。

纯函数与 SQLite 路径在无 PG 环境下始终执行；真实 PG 用例在 QI_TEST_PG_DSN
设置时启用（CI db-gates / 本地 qi-pg-local）。

覆盖契约：
  1. ``scan_history`` 默认走 psycopg3 二进制结果协议，``QI_PG_COPY_BINARY=1``
     切 binary COPY 协议，两条路径输出逐位一致（G7 dtype 契约与内容哈希不变）。
  2. ``predictions_log`` 批量写入走 binary COPY → TEMP staging → ON CONFLICT，
     幂等键 ``(model_id, code, asof_date)``，NULL 不擦旧值。
  3. ``ml/monitor.py`` 统一走 ``ml.feature_store.load_history`` 读路由。
  4. ``ml/train.py`` 可选 --log-predictions 落库闭环与 metadata 字段。
"""
from __future__ import annotations

import os
from pathlib import Path
from uuid import uuid4

import pytest
from pandas.testing import assert_frame_equal
from sqlalchemy import text

PG_DSN = os.environ.get("QI_TEST_PG_DSN", "").strip()
ADMIN_DSN = os.environ.get("QI_TEST_PG_ADMIN_DSN", "").strip()
APP = Path(__file__).resolve().parent.parent


# ==================================================================
# 1. 静态契约与 SQLite 回退（无需 PG）
# ==================================================================

def test_training_pg_wiring_static_contract():
    train = (APP / "ml" / "train.py").read_text(encoding="utf-8")
    monitor = (APP / "ml" / "monitor.py").read_text(encoding="utf-8")
    market = (APP / "db" / "repo" / "market_data.py").read_text(encoding="utf-8")
    preds = (APP / "db" / "repo" / "predictions.py").read_text(encoding="utf-8")
    assert '"--log-predictions"' in train and '"--pred-asof"' in train
    assert "log_predictions_batch" in train
    assert '"predictions_logged"' in train and '"backend"' in train
    assert "from ml.feature_store import load_history" in monitor
    assert "hist = load_history(db)" in monitor
    assert "QI_PG_COPY_BINARY" in market and "read_copy_frame" in market
    assert "_log_batch_copy_pg" in preds and "_COPY_MIN_ROWS" in preds
    assert "ON CONFLICT(model_id, code, asof_date) DO UPDATE SET" in preds


@pytest.fixture
def sqlite_db(tmp_path, monkeypatch):
    from features import sqlite_data_layer as SDL
    monkeypatch.setenv("QI_DATA_DB", str(tmp_path / "qi_data.db"))
    monkeypatch.setenv("QI_PARQUET_CACHE_DIR", str(tmp_path / "cache"))
    monkeypatch.setattr(SDL.QIDataDB, "_instance", None)
    inst = SDL.QIDataDB(str(tmp_path / "qi_data.db"))
    yield inst
    inst.close()
    monkeypatch.setattr(SDL.QIDataDB, "_instance", None)


def test_small_batch_and_sqlite_never_use_copy_path(sqlite_db, monkeypatch):
    from db.repo.predictions import PredictionsRepository
    calls = {"copy": 0}
    monkeypatch.setattr(PredictionsRepository, "_log_batch_copy_pg",
                        lambda self, payload, ts: calls.__setitem__("copy", calls["copy"] + 1))
    assert sqlite_db.is_pg is False
    rows = [(f"{600000 + i}", "2024-06-01", float(i) / 100) for i in range(60)]
    assert sqlite_db.log_predictions_batch("m-sqlite", rows) == 60
    got = sqlite_db.get_predictions("m-sqlite")
    assert got is not None and len(got) == 60
    assert calls["copy"] == 0


def test_monitor_uses_feature_store_load_history(sqlite_db, monkeypatch):
    import ml.feature_store as FS
    import ml.monitor as MON
    calls = {"load_history": 0}
    real = FS.load_history

    def spy(db):
        calls["load_history"] += 1
        return real(db)

    monkeypatch.setattr(MON, "load_history", spy)
    # preds 不足 min_pred → 提前返回 None，不触达 load_history
    monkeypatch.setattr(sqlite_db, "get_predictions", lambda *a, **k: None)
    assert MON.evaluate_predictions(sqlite_db) is None
    assert calls["load_history"] == 0
    # 伪造足够预测行 → 必须经 load_history 才进入后续计算
    import pandas as pd
    fake_preds = pd.DataFrame({
        "ts": ["2024-06-01 10:00:00"] * 50,
        "model_id": ["m"] * 50,
        "code": [f"{600000 + i}" for i in range(50)],
        "asof_date": ["2024-06-01"] * 50,
        "pred_20d": [0.1] * 50,
    })
    monkeypatch.setattr(sqlite_db, "get_predictions", lambda *a, **k: fake_preds.copy())
    assert MON.evaluate_predictions(sqlite_db) is None  # 无历史 → None
    assert calls["load_history"] == 1


# ==================================================================
# 2. 真实 PG 集成
# ==================================================================

requires_pg = pytest.mark.skipif(not PG_DSN, reason="QI_TEST_PG_DSN 未设置（需 PG service container）")


@pytest.fixture(scope="module")
def pg_db():
    from features import sqlite_data_layer as SDL
    monkeypatch = pytest.MonkeyPatch()
    monkeypatch.setattr(SDL.QIDataDB, "_instance", None)
    db = SDL.QIDataDB(pg_dsn=PG_DSN, backend="postgres")
    yield db
    db.close()
    monkeypatch.setattr(SDL.QIDataDB, "_instance", None)
    monkeypatch.undo()


@requires_pg
def test_scan_history_copy_binary_bit_identical_on_pg(pg_db, monkeypatch):
    """默认二进制结果协议 vs binary COPY 协议，输出逐位一致。"""
    from db.pg_copy import read_copy_frame
    from db.repo.market_data import _read_df
    assert pg_db.is_pg is True
    monkeypatch.delenv("QI_PG_COPY_BINARY", raising=False)
    default_df = pg_db.scan_history()
    assert default_df is not None and len(default_df) > 0

    monkeypatch.setenv("QI_PG_COPY_BINARY", "1")
    copy_df = pg_db.scan_history()
    assert copy_df is not None and len(copy_df) == len(default_df)
    assert_frame_equal(copy_df, default_df, check_dtype=True, check_exact=True)

    # 直接对比仓库层 _read_df 与 read_copy_frame
    from db.config import BACKEND_POSTGRES, DBSettings
    from db.engine import Engine
    eng = Engine(settings=DBSettings(
        backend=BACKEND_POSTGRES, pg_dsn=PG_DSN,
        stmt_read_ms=60_000, stmt_write_ms=60_000,
    ))
    try:
        with eng.sa(read_only=True).connect() as conn:
            expected = _read_df(conn, "SELECT * FROM stock_history ORDER BY code, date", is_pg=True)
            actual = read_copy_frame(conn, "SELECT * FROM stock_history ORDER BY code, date")
    finally:
        eng.dispose()
    assert_frame_equal(actual, expected, check_dtype=True, check_exact=True)


@requires_pg
def test_predictions_log_copy_binary_idempotent_on_pg(pg_db):
    """大批量 (>=50 行) 走 binary COPY → TEMP staging → ON CONFLICT 幂等。"""
    from db.config import BACKEND_POSTGRES, DBSettings
    from db.engine import Engine
    model_id = "qi-dl065-verify-" + uuid4().hex[:12]
    asof = "2024-06-03"
    eng = Engine(settings=DBSettings(
        backend=BACKEND_POSTGRES, pg_dsn=PG_DSN,
        stmt_read_ms=60_000, stmt_write_ms=60_000,
    ))
    try:
        rows = [(f"{600000 + i:06d}", asof, round(i * 0.001, 6)) for i in range(60)]
        assert pg_db.log_predictions_batch(model_id, rows) == 60
        with eng.sa(read_only=True).connect() as conn:
            n = conn.execute(text("SELECT count(*) FROM predictions_log WHERE model_id = :m"),
                             {"m": model_id}).scalar()
        assert n == 60

        # 同键重复写（值全部改为 0.5）→ 不新增行，值覆盖
        rows2 = [(c, asof, 0.5) for c, _d, _p in rows]
        assert pg_db.log_predictions_batch(model_id, rows2) == 60
        with eng.sa(read_only=True).connect() as conn:
            cnt, avg = conn.execute(
                text("SELECT count(*), avg(pred_20d) FROM predictions_log WHERE model_id = :m"),
                {"m": model_id}).one()
        assert cnt == 60 and abs(float(avg) - 0.5) < 1e-9

        # 第三批含 NULL 预测 → COALESCE 保住既有 0.5，行仍为 60
        rows3 = [(c, asof, None) for c, _d, _p in rows[:60]]
        assert pg_db.log_predictions_batch(model_id, rows3) == 60
        with eng.sa(read_only=True).connect() as conn:
            cnt, nulls, avg = conn.execute(
                text("SELECT count(*), count(*) FILTER (WHERE pred_20d IS NULL), avg(pred_20d) "
                     "FROM predictions_log WHERE model_id = :m"), {"m": model_id}).one()
        assert cnt == 60 and nulls == 0 and abs(float(avg) - 0.5) < 1e-9

        # 时间戳写入 Asia/Shanghai 语义（ts 非空且为 UTC timestamptz）
        with eng.sa(read_only=True).connect() as conn:
            ts = conn.execute(text("SELECT max(ts) FROM predictions_log WHERE model_id = :m"),
                              {"m": model_id}).scalar()
        assert ts is not None
    finally:
        # qi_app 按越权史防护无 DELETE 权限；CI/本地注入 QI_TEST_PG_ADMIN_DSN 后清理合成行
        if ADMIN_DSN:
            from sqlalchemy import create_engine
            from db.dialect import pg_sa_url
            adm = create_engine(pg_sa_url(ADMIN_DSN))
            with adm.begin() as conn:
                conn.execute(text("DELETE FROM qi_data.predictions_log WHERE model_id = :m"), {"m": model_id})
            adm.dispose()
        eng.dispose()


@requires_pg
def test_monitor_on_pg_uses_load_history(pg_db, monkeypatch):
    """PG 后端监控评估走 load_history（scan_history），不再读 SQLite parquet 缓存。"""
    import ml.feature_store as FS
    import ml.monitor as MON
    calls = {"n": 0}
    real = FS.load_history

    def spy(db):
        calls["n"] += 1
        return real(db)

    monkeypatch.setattr(MON, "load_history", spy)
    import pandas as pd
    fake = pd.DataFrame({
        "ts": ["2024-06-01 10:00:00"] * 50,
        "model_id": ["m"] * 50,
        "code": [f"{600000 + i}" for i in range(50)],
        "asof_date": ["2024-06-01"] * 50,
        "pred_20d": [0.1] * 50,
    })
    monkeypatch.setattr(pg_db, "get_predictions", lambda *a, **k: fake.copy())
    MON.evaluate_predictions(pg_db)
    assert calls["n"] == 1
