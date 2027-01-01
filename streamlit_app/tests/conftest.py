# -*- coding: utf-8 -*-
"""tests/ 共享夹具：把 streamlit_app/ 加入 sys.path。

仓库既有测试（streamlit_app/test_*.py）以 streamlit_app/ 为 cwd 直接 import 顶层模块；
tests/ 子目录下的测试通过本文件保持同样的导入方式（from features... / from auth...）。

QI-DL-015/016：追加 db/ 基座相关夹具（隔离的 qi 库 / users 库 / audit sink，全部落在 tmp_path，
并重置进程级单例：QIDataDB._instance / db.engine / db.audit）。
"""
import sys
from pathlib import Path

import pytest

APP_DIR = Path(__file__).resolve().parent.parent
if str(APP_DIR) not in sys.path:
    sys.path.insert(0, str(APP_DIR))

from db import audit as AUDIT  # noqa: E402
from db import engine as ENG  # noqa: E402
from features import sqlite_data_layer as SDL  # noqa: E402


@pytest.fixture
def qi_db(tmp_path, monkeypatch):
    """隔离的 QIDataDB：qi 库指到 tmp_path，重置单例，测试后关闭并恢复。"""
    db_path = tmp_path / "data" / "qi_data.db"
    monkeypatch.setenv("QI_DATA_DB", str(db_path))
    monkeypatch.setattr(SDL, "resolve_db_path", lambda: db_path)
    monkeypatch.setattr(SDL.QIDataDB, "_instance", None)
    ENG.dispose()
    db = SDL.QIDataDB(db_path=str(db_path))
    yield db
    try:
        db.close()
    except Exception:
        pass
    ENG.dispose()


@pytest.fixture
def audit_path(tmp_path, monkeypatch):
    """audit.db 落在 tmp_path；重置审计 sink 单例。"""
    p = tmp_path / "audit" / "audit.db"
    monkeypatch.setenv("QI_AUDIT_DB", str(p))
    AUDIT.reset_audit_sink()
    ENG.dispose()
    yield p
    AUDIT.reset_audit_sink()
    ENG.dispose()


@pytest.fixture
def users_db(tmp_path, monkeypatch):
    """UserDB 落在 tmp_path（QI_USERS_DB），FK 生效；测试后关闭。"""
    from auth import database as AUTH
    monkeypatch.setenv("QI_USERS_DB", str(tmp_path / "users" / "users.db"))
    db = AUTH.UserDB()
    yield db
