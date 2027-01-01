# -*- coding: utf-8 -*-
"""QI-DL-035：UserDB 在 QI_DB_BACKEND=postgres 下走 PG（auth schema 五表）的真实 PostgreSQL 17 集成测试。

由 db-gates.yml 注入：
- QI_TEST_PG_DSN：qi_app 角色 DSN（应用读写角色，users 无 DELETE）
- QI_TEST_PG_ADMIN_DSN：postgres 管理 DSN（仅用于测试夹具清理 / 直查核对）
未设置 QI_TEST_PG_DSN 时整模块 skip。
"""
from __future__ import annotations

import os
import uuid
from datetime import datetime

import psycopg
import pytest

PG_DSN = os.environ.get("QI_TEST_PG_DSN", "").strip()
ADMIN_DSN = os.environ.get("QI_TEST_PG_ADMIN_DSN", "").strip()
pytestmark = [pytest.mark.skipif(not PG_DSN or not ADMIN_DSN,
                                 reason="QI_TEST_PG_DSN / QI_TEST_PG_ADMIN_DSN 未设置（需 PG service container）")]

from db import audit as AUDIT  # noqa: E402
from db import engine as ENG  # noqa: E402
from db.errors import ConstraintRejected, PermanentDBError  # noqa: E402


def _cleanup(tag: str) -> None:
    """管理连接清理夹具行（qi_app 无 auth.users DELETE 权限，符合软删设计）。"""
    like = tag + "%"
    ip_like = "itip-" + tag + "%"
    with psycopg.connect(ADMIN_DSN, autocommit=True) as conn:
        conn.execute(
            "DELETE FROM auth.usage_log WHERE user_id IN (SELECT id FROM auth.users WHERE username LIKE %s)",
            (like,))
        conn.execute(
            "DELETE FROM auth.login_history WHERE user_id IN (SELECT id FROM auth.users WHERE username LIKE %s)",
            (like,))
        conn.execute(
            "DELETE FROM auth.activation_codes WHERE created_by IN (SELECT id FROM auth.users WHERE username LIKE %s) "
            "OR used_by IN (SELECT id FROM auth.users WHERE username LIKE %s)",
            (like, like))
        conn.execute("DELETE FROM auth.users WHERE username LIKE %s", (like,))
        conn.execute("DELETE FROM auth.registration_attempts WHERE ip_address LIKE %s", (ip_like,))


@pytest.fixture
def pg_env(monkeypatch):
    """UserDB 走 PG（QI_DB_BACKEND=postgres + QI_PG_DSN）；审计落 NullSink（测试环境）并隔离单例。"""
    tag = "pgusers_it_" + uuid.uuid4().hex[:8]
    monkeypatch.setenv("QI_DB_BACKEND", "postgres")
    monkeypatch.setenv("QI_PG_DSN", PG_DSN)
    monkeypatch.setenv("QI_AUDIT_SINK", "null")
    ENG.dispose()
    AUDIT.reset_audit_sink()
    try:
        yield tag
    finally:
        AUDIT.reset_audit_sink()
        ENG.dispose()
        _cleanup(tag)


def test_userdb_postgres_full_auth_lifecycle(pg_env):
    from auth.database import UserDB

    tag = pg_env
    db = UserDB()
    assert db.backend == "postgres" and db._pg is not None

    # ---- 注册 + 重复用户名 ----
    uname = tag + "_alice"
    res = db.create_user(uname, "Passw0rd!2027", email=f"{uname}@example.com")
    assert res["ok"] is True and isinstance(res["user_id"], int)
    uid = res["user_id"]
    assert db.create_user(uname, "Passw0rd!2027") == {"ok": False, "error": "用户名已存在"}

    # ---- 密码校验 + legacy 形状（bool → 0/1 整型，时间戳 → 字符串） ----
    user = db.verify_user(uname, "Passw0rd!2027")
    assert user and user["id"] == uid and user["username"] == uname
    assert type(user["is_admin"]) is int and user["is_admin"] == 0
    assert type(user["trial_used"]) is int and user["trial_used"] == 0
    assert type(user["is_active"]) is int and user["is_active"] == 1
    assert isinstance(user["created_at"], str) and len(user["created_at"]) == 19  # 'YYYY-MM-DD HH:MM:SS'
    assert db.verify_user(uname, "wrong-password") is None
    assert db.verify_user(tag + "_ghost", "x") is None

    # ---- get_user / get_all_users / get_user_by_username ----
    assert db.get_user(uid)["username"] == uname
    assert db.get_user(uid + 1_000_000_000) is None
    assert any(u["username"] == uname for u in db.get_all_users())
    assert db.get_user_by_username(uname)["id"] == uid

    # ---- 登录历史 + usage_log + 审计事件仍走 _emit_audit ----
    db.log_login(uid, "10.0.0.1", "UA/1.0 (pg it)")
    db.log_login(None, "10.0.0.9", "UA/evil", outcome="failure", username=uname)
    db.log_usage(uid, "page_visit", "/dashboard", "")
    db.log_usage(uid, "feature_use", "/predict", '{"model":"x"}')

    sink = AUDIT.get_audit_sink()
    assert any(e.action == "auth.register" and e.actor == uname for e in sink.events)
    assert any(e.action == "auth.login" and e.actor == uname and e.outcome == "success" for e in sink.events)
    assert any(e.action == "auth.login" and e.actor == uname and e.outcome == "failure" for e in sink.events)

    stats = db.get_user_stats(uid)
    assert stats["login_count"] == 1 and stats["action_count"] == 2
    assert isinstance(stats["last_login"], str) and len(stats["last_login"]) == 19
    assert db.get_user_stats(uid + 1_000_000_000) == {
        "login_count": 0, "action_count": 0, "last_login": None}

    hist = db.get_login_history_all(limit=500)
    mine = [h for h in hist if h["username"] == uname]
    assert len(mine) == 1 and mine[0]["ip_address"] == "10.0.0.1"
    assert isinstance(mine[0]["login_time"], str)

    pop = {p["page"]: p["visits"] for p in db.get_page_popularity()}
    assert pop.get("/dashboard", 0) >= 1 and pop.get("/predict", 0) >= 1

    # details_json：空串 → NULL；合法 JSON 串 → jsonb 对象（管理连接直查核对）
    with psycopg.connect(ADMIN_DSN, autocommit=True) as admin:
        rows = admin.execute(
            "SELECT page, details_json FROM auth.usage_log WHERE user_id = %s ORDER BY id", (uid,)).fetchall()
    assert rows[0][0] == "/dashboard" and rows[0][1] is None
    assert rows[1][0] == "/predict" and rows[1][1] == {"model": "x"}

    # ---- 注册限流（计数 + 插入在同一事务） ----
    ip = "itip-" + tag
    assert db.check_registration_rate(ip, max_per_day=2) is True
    assert db.check_registration_rate(ip, max_per_day=2) is True
    assert db.check_registration_rate(ip, max_per_day=2) is False
    with psycopg.connect(ADMIN_DSN, autocommit=True) as admin:
        n = admin.execute(
            "SELECT COUNT(*) FROM auth.registration_attempts WHERE ip_address = %s", (ip,)).fetchone()[0]
    assert n == 2
    # 历史共享占位 IP 仍免限流
    assert db.check_registration_rate("127.0.0.1", max_per_day=1) is True

    # ---- 激活码：生成 → 列表 → 核销（trial_used 复位）→ 重复核销拒绝 → 撤销 ----
    db.update_trial(uid, used=True)
    assert db.get_user(uid)["trial_used"] == 1
    code = db.create_activation_code(uid, note="pg it")
    mine_codes = [c for c in db.get_all_activation_codes() if c["code"] == code]
    assert len(mine_codes) == 1
    c0 = mine_codes[0]
    assert type(c0["is_used"]) is int and c0["is_used"] == 0 and c0["used_by_name"] is None
    assert isinstance(c0["created_at"], str)
    assert db.redeem_activation_code(code.lower(), uid) == {"ok": True}       # 小写入参也认（upper）
    assert db.get_user(uid)["trial_used"] == 0
    assert db.redeem_activation_code(code, uid) == {"ok": False, "error": "激活码无效或已使用"}
    c1 = next(c for c in db.get_all_activation_codes() if c["code"] == code)
    assert c1["is_used"] == 1 and c1["used_by_name"] == uname and isinstance(c1["used_at"], str)

    code2 = db.create_activation_code(uid, note="revoke me")
    cid = next(c["id"] for c in db.get_all_activation_codes() if c["code"] == code2)
    db.revoke_activation_code(cid)
    assert next(c["is_used"] for c in db.get_all_activation_codes() if c["code"] == code2) == 1

    # ---- DAU/WAU/MAU 与注册趋势 ----
    d = db.get_dau_wau_mau()
    assert d["total_users"] >= 1 and d["dau"] >= 1 and d["wau"] >= d["dau"] and d["mau"] >= d["wau"]
    trend = {r["day"]: r["cnt"] for r in db.get_registration_trend(days=7)}
    today = datetime.now().strftime("%Y-%m-%d")
    assert trend.get(today, 0) >= 1 and all(isinstance(k, str) for k in trend)


def test_admin_bootstrap_methods_on_postgres(pg_env):
    """bootstrap_admin 改走 UserDB 公共方法后的行为（set_admin / get_user_by_username / reset_password）。"""
    from auth.database import UserDB

    tag = pg_env
    db = UserDB()
    admin = tag + "_root"
    res = db.create_user(admin, "Init#Passw0rd")
    assert res["ok"] is True
    uid = res["user_id"]
    db.set_admin(admin)
    assert db.get_user(uid)["is_admin"] == 1
    assert db.get_user_by_username(admin)["id"] == uid
    db.reset_password(admin, "New#Passw0rd")
    assert db.verify_user(admin, "Init#Passw0rd") is None
    assert db.verify_user(admin, "New#Passw0rd")["is_admin"] == 1


def test_userdb_postgres_has_no_raw_sqlite_conn(pg_env):
    from auth.database import UserDB

    db = UserDB()
    with pytest.raises(PermanentDBError):
        with db._conn():
            pass


def test_log_login_unknown_user_constraint_rejected_on_postgres(pg_env):
    """FK 违反按分类抛 ConstraintRejected（23503，不重试），且不落 login_history。"""
    from auth.database import UserDB

    db = UserDB()
    with pytest.raises(ConstraintRejected) as ei:
        db.log_login(2_000_000_000, "ip", "ua")
    assert ei.value.sqlstate == "23503"
