# -*- coding: utf-8 -*-
"""UserDB 的 PostgreSQL 后端（QI-DL-035，``auth`` schema 五表）

``UserDB`` 在 ``QI_DB_BACKEND=postgres`` 时把全部数据访问委托给本模块的 ``PgUsersStore``：

- 复用进程级 ``db.engine.get_engine`` 的 SA rw QueuePool（``sa(read_only=False)``；不另建池、
  不叠 ``psycopg_pool``）；也可通过 ``engine=`` 注入测试引擎；
- 显式 SQL + ``:name`` 绑定；timestamptz / jsonb 参数按 ``db.dialect`` 显式 ``CAST``；
- 布尔列（``is_admin`` / ``trial_used`` / ``is_active`` / ``is_used``）读写按 PG boolean 处理，
  读出口统一收敛回 SQLite 的 legacy 形状（bool → 0/1 整型、timestamptz → ``YYYY-MM-DD HH:MM:SS``
  中国本地串、date → ``YYYY-MM-DD``、jsonb → JSON 文本），使 ``app.py`` / ``admin/dashboard.py``
  等调用方零改动（管理后台的 ``map({1:'已使用',0:'未使用'})`` 与 ``df['trial_used'] == 0`` 依赖 0/1 整型）；
- DDL（建表 / 授权 / 触发器）由 ``deploy/pg/01_schema.sql`` 负责，本模块不跑 DDL；
- 缺 ``QI_PG_DSN`` 直接抛 ``PermanentDBError``，绝不静默退回本地 sqlite ``users.db``。
"""
from __future__ import annotations

import json
from contextlib import contextmanager
from dataclasses import replace
from datetime import date, datetime, timedelta
from typing import Any, Optional

from sqlalchemy import text

from db.config import BACKEND_POSTGRES, DBSettings
from db.dialect import json_expr, ts_expr
from db.errors import ConstraintRejected, PermanentDBError, classify
from db.shim import ts_to_str

PG_UNIQUE_VIOLATION = "23505"

# ---------------------------------------------------------------------------
# SQL（auth schema 五表；timestamptz/jsonb 参数显式 CAST，布尔列用 TRUE/FALSE 或 bool 绑定）
# ---------------------------------------------------------------------------

_SQL_INSERT_USER = (
    "INSERT INTO auth.users (username, email, password_hash, created_at, trial_started_at) "
    "VALUES (:username, :email, :password_hash, "
    f"{ts_expr('created_at', True)}, {ts_expr('trial_started_at', True)}) "
    "RETURNING id"
)
_SQL_VERIFY_USER = "SELECT * FROM auth.users WHERE username = :username AND is_active = TRUE"
_SQL_GET_USER = "SELECT * FROM auth.users WHERE id = :user_id"
_SQL_GET_USER_BY_NAME = "SELECT * FROM auth.users WHERE username = :username"
_SQL_UPDATE_TRIAL = (
    "UPDATE auth.users SET trial_used = :used, "
    f"trial_started_at = COALESCE(trial_started_at, {ts_expr('now', True)}) "
    "WHERE id = :user_id"
)
_SQL_SET_ADMIN = "UPDATE auth.users SET is_admin = TRUE WHERE username = :username"
_SQL_RESET_PASSWORD = (
    "UPDATE auth.users SET is_admin = TRUE, password_hash = :password_hash WHERE username = :username"
)
_SQL_ALL_USERS = (
    "SELECT id, username, email, created_at, is_admin, trial_used, is_active "
    "FROM auth.users ORDER BY id"
)
_SQL_INSERT_LOGIN = (
    "INSERT INTO auth.login_history (user_id, login_time, ip_address, user_agent) "
    f"VALUES (:user_id, {ts_expr('login_time', True)}, :ip, :ua)"
)
_SQL_INSERT_USAGE = (
    'INSERT INTO auth.usage_log (user_id, action, page, "timestamp", details_json) '
    f"VALUES (:user_id, :action, :page, {ts_expr('ts', True)}, {json_expr('details', True, jsonb=True)})"
)
_SQL_STATS_LOGINS = "SELECT COUNT(*) AS cnt FROM auth.login_history WHERE user_id = :user_id"
_SQL_STATS_ACTIONS = "SELECT COUNT(*) AS cnt FROM auth.usage_log WHERE user_id = :user_id"
_SQL_STATS_LAST_LOGIN = "SELECT MAX(login_time) AS t FROM auth.login_history WHERE user_id = :user_id"
_SQL_RATE_COUNT = (
    "SELECT COUNT(*) AS cnt FROM auth.registration_attempts "
    f"WHERE ip_address = :ip AND attempt_time > {ts_expr('cutoff', True)}"
)
_SQL_RATE_INSERT = (
    "INSERT INTO auth.registration_attempts (ip_address, attempt_time) "
    f"VALUES (:ip, {ts_expr('now', True)})"
)
_SQL_INSERT_CODE = (
    "INSERT INTO auth.activation_codes (code, created_by, created_at, note) "
    f"VALUES (:code, :created_by, {ts_expr('created_at', True)}, :note)"
)
# 原子核销：条件 UPDATE … RETURNING，天然防并发重复核销（等价于原 SELECT + UPDATE 加锁串行化）
_SQL_REDEEM_CODE = (
    "UPDATE auth.activation_codes SET is_used = TRUE, used_by = :user_id, "
    f"used_at = {ts_expr('now', True)} "
    "WHERE code = :code AND is_used = FALSE RETURNING id"
)
_SQL_ACTIVATE_USER = "UPDATE auth.users SET trial_used = FALSE WHERE id = :user_id"
_SQL_ALL_CODES = (
    "SELECT ac.*, u.username AS used_by_name FROM auth.activation_codes ac "
    "LEFT JOIN auth.users u ON ac.used_by = u.id ORDER BY ac.id DESC"
)
_SQL_REVOKE_CODE = (
    "UPDATE auth.activation_codes SET is_used = TRUE WHERE id = :code_id AND is_used = FALSE"
)
_SQL_ANALYTICS = (
    "SELECT "
    f"(SELECT COUNT(DISTINCT user_id) FROM auth.login_history WHERE login_time >= {ts_expr('today', True)}) AS dau, "
    f"(SELECT COUNT(DISTINCT user_id) FROM auth.login_history WHERE login_time >= {ts_expr('week_ago', True)}) AS wau, "
    f"(SELECT COUNT(DISTINCT user_id) FROM auth.login_history WHERE login_time >= {ts_expr('month_ago', True)}) AS mau, "
    "(SELECT COUNT(*) FROM auth.users WHERE is_active = TRUE) AS total_users"
)
_SQL_LOGIN_HISTORY = (
    "SELECT lh.*, u.username FROM auth.login_history lh "
    "JOIN auth.users u ON lh.user_id = u.id ORDER BY lh.login_time DESC LIMIT :limit"
)
_SQL_PAGE_POPULARITY = (
    "SELECT page, COUNT(*) AS visits FROM auth.usage_log GROUP BY page ORDER BY visits DESC"
)
_SQL_REG_TREND = (
    "SELECT CAST(created_at AS date) AS day, COUNT(*) AS cnt FROM auth.users "
    f"WHERE created_at >= {ts_expr('cutoff', True)} "
    "GROUP BY CAST(created_at AS date) ORDER BY day"
)


# ---------------------------------------------------------------------------
# legacy 形状收敛 / jsonb 入参
# ---------------------------------------------------------------------------

def _legacy_value(v: Any) -> Any:
    """PG 值 → SQLite 时代调用方约定的形状（bool → 0/1 整型；时间 → 本地串；JSON → 文本）。"""
    if v is None:
        return None
    if isinstance(v, bool):
        return int(v)
    if isinstance(v, (datetime, date)):
        return ts_to_str(v)
    if isinstance(v, (dict, list)):
        return json.dumps(v, ensure_ascii=False)
    return v


def _legacy_row(row: Any) -> dict:
    return {k: _legacy_value(v) for k, v in dict(row).items()}


def _jsonb_text(value: Any) -> Optional[str]:
    """``usage_log.details_json``（jsonb）入参：空串/空白 → NULL（源库也是全空串，迁移口径同此）；
    合法 JSON 串原样保留；其余字符串包装为 JSON 字符串；非字符串走 json.dumps。"""
    if value is None:
        return None
    if isinstance(value, str):
        s = value.strip()
        if not s:
            return None
        try:
            json.loads(s)
        except (ValueError, TypeError):
            return json.dumps(value, ensure_ascii=False)
        return s
    return json.dumps(value, ensure_ascii=False, default=str)


def _unwrap(e: Exception) -> Exception:
    """SA 包裹的数据库异常还原为原始驱动异常并交给 ``classify``；非 SA 异常原样返回。"""
    orig = getattr(e, "orig", None)
    if orig is None:
        return e
    return classify(orig)


class PgUsersStore:
    """``auth`` schema 五表的 PG 读写（UserDB postgres 后端的委托对象）。

    连接复用进程级 ``get_engine`` 的 rw QueuePool；写路径 ``engine.begin()``（提交/回滚），
    读路径 ``engine.connect()``。异常统一经 ``classify`` 归类（约束拒绝 / 瞬时 / 永久）。
    """

    def __init__(self, settings: Optional[DBSettings] = None, *, engine=None):
        st = settings or DBSettings.from_env()
        if engine is None and not st.pg_dsn:
            raise PermanentDBError(
                "UserDB(postgres) 需要 QI_PG_DSN（或显式注入 engine）；拒绝退回本地 sqlite users.db")
        self.settings = replace(st, backend=BACKEND_POSTGRES)
        self._engine = engine

    def _sa_engine(self):
        """SA rw engine：注入的测试引擎优先，否则取进程级单例的 rw 池（不另建池、不缓存避免 dispose 后持旧 engine）。"""
        if self._engine is not None:
            return self._engine
        from db.engine import get_engine
        return get_engine(self.settings).sa(read_only=False)

    @contextmanager
    def _write(self):
        try:
            with self._sa_engine().begin() as conn:
                yield conn
        except Exception as e:  # noqa: BLE001 - 统一解包归类后原样上抛
            err = _unwrap(e)
            if err is e:
                raise
            raise err from e

    @contextmanager
    def _read(self):
        try:
            with self._sa_engine().connect() as conn:
                yield conn
        except Exception as e:  # noqa: BLE001
            err = _unwrap(e)
            if err is e:
                raise
            raise err from e

    # ---- users ------------------------------------------------------------

    def create_user(self, username: str, email: str, password_hash: str,
                    created_at: str) -> Optional[int]:
        """插入用户；用户名唯一冲突返回 ``None``（等价 sqlite 的 IntegrityError 分支）。"""
        params = {"username": username, "email": email, "password_hash": password_hash,
                  "created_at": created_at, "trial_started_at": created_at}
        try:
            with self._write() as conn:
                return int(conn.execute(text(_SQL_INSERT_USER), params).scalar_one())
        except ConstraintRejected as e:
            if e.sqlstate == PG_UNIQUE_VIOLATION:
                return None
            raise

    def get_active_user_by_username(self, username: str) -> Optional[dict]:
        with self._read() as conn:
            row = conn.execute(text(_SQL_VERIFY_USER), {"username": username}).mappings().first()
        return _legacy_row(row) if row else None

    def get_user(self, user_id: int) -> Optional[dict]:
        with self._read() as conn:
            row = conn.execute(text(_SQL_GET_USER), {"user_id": user_id}).mappings().first()
        return _legacy_row(row) if row else None

    def get_user_by_username(self, username: str) -> Optional[dict]:
        with self._read() as conn:
            row = conn.execute(text(_SQL_GET_USER_BY_NAME), {"username": username}).mappings().first()
        return _legacy_row(row) if row else None

    def update_trial(self, user_id: int, *, used: bool, now: str) -> None:
        with self._write() as conn:
            conn.execute(text(_SQL_UPDATE_TRIAL), {"used": bool(used), "now": now, "user_id": user_id})

    def set_admin(self, username: str) -> None:
        with self._write() as conn:
            conn.execute(text(_SQL_SET_ADMIN), {"username": username})

    def reset_password(self, username: str, password_hash: str) -> None:
        """bootstrap_admin 语义：重置密码并同时置管理员。"""
        with self._write() as conn:
            conn.execute(text(_SQL_RESET_PASSWORD),
                         {"username": username, "password_hash": password_hash})

    def get_all_users(self) -> list:
        with self._read() as conn:
            rows = conn.execute(text(_SQL_ALL_USERS)).mappings().all()
        return [_legacy_row(r) for r in rows]

    # ---- login_history / usage_log ---------------------------------------

    def insert_login_history(self, user_id: int, login_time: str, ip: str, ua: str) -> None:
        with self._write() as conn:
            conn.execute(text(_SQL_INSERT_LOGIN),
                         {"user_id": user_id, "login_time": login_time, "ip": ip, "ua": ua})

    def log_usage(self, user_id: int, action: str, page: str, details: Any) -> None:
        with self._write() as conn:
            conn.execute(text(_SQL_INSERT_USAGE),
                         {"user_id": user_id, "action": action, "page": page,
                          "ts": datetime.now().isoformat(), "details": _jsonb_text(details)})

    def get_user_stats(self, user_id: int) -> dict:
        with self._read() as conn:
            logins = int(conn.execute(text(_SQL_STATS_LOGINS), {"user_id": user_id}).scalar_one())
            actions = int(conn.execute(text(_SQL_STATS_ACTIONS), {"user_id": user_id}).scalar_one())
            last_login = conn.execute(text(_SQL_STATS_LAST_LOGIN), {"user_id": user_id}).scalar_one_or_none()
        return {"login_count": logins, "action_count": actions, "last_login": _legacy_value(last_login)}

    def get_login_history_all(self, limit: int = 100) -> list:
        with self._read() as conn:
            rows = conn.execute(text(_SQL_LOGIN_HISTORY), {"limit": int(limit)}).mappings().all()
        return [_legacy_row(r) for r in rows]

    def get_page_popularity(self) -> list:
        with self._read() as conn:
            rows = conn.execute(text(_SQL_PAGE_POPULARITY)).mappings().all()
        return [_legacy_row(r) for r in rows]

    # ---- registration rate ------------------------------------------------

    def check_registration_rate(self, ip: str, max_per_day: int = 20) -> bool:
        now = datetime.now()
        cutoff = (now - timedelta(days=1)).isoformat()
        with self._write() as conn:
            count = int(conn.execute(text(_SQL_RATE_COUNT), {"ip": ip, "cutoff": cutoff}).scalar_one())
            if count >= max_per_day:
                return False
            conn.execute(text(_SQL_RATE_INSERT), {"ip": ip, "now": now.isoformat()})
            return True

    # ---- activation codes -------------------------------------------------

    def create_activation_code(self, code: str, created_by: int, note: str = '') -> None:
        with self._write() as conn:
            conn.execute(text(_SQL_INSERT_CODE),
                         {"code": code, "created_by": created_by,
                          "created_at": datetime.now().isoformat(), "note": note})

    def redeem_activation_code(self, code: str, user_id: int) -> dict:
        with self._write() as conn:
            row = conn.execute(text(_SQL_REDEEM_CODE),
                               {"code": code, "user_id": user_id,
                                "now": datetime.now().isoformat()}).first()
            if row is None:
                return {"ok": False, "error": "激活码无效或已使用"}
            conn.execute(text(_SQL_ACTIVATE_USER), {"user_id": user_id})
        return {"ok": True}

    def get_all_activation_codes(self) -> list:
        with self._read() as conn:
            rows = conn.execute(text(_SQL_ALL_CODES)).mappings().all()
        return [_legacy_row(r) for r in rows]

    def revoke_activation_code(self, code_id: int) -> None:
        with self._write() as conn:
            conn.execute(text(_SQL_REVOKE_CODE), {"code_id": code_id})

    # ---- analytics --------------------------------------------------------

    def get_dau_wau_mau(self) -> dict:
        now = datetime.now()
        params = {
            "today": now.strftime('%Y-%m-%d'),
            "week_ago": (now - timedelta(days=7)).isoformat(),
            "month_ago": (now - timedelta(days=30)).isoformat(),
        }
        with self._read() as conn:
            row = conn.execute(text(_SQL_ANALYTICS), params).mappings().one()
        return {k: int(row[k]) for k in ("dau", "wau", "mau", "total_users")}

    def get_registration_trend(self, days: int = 30) -> list:
        cutoff = (datetime.now() - timedelta(days=days)).isoformat()
        with self._read() as conn:
            rows = conn.execute(text(_SQL_REG_TREND), {"cutoff": cutoff}).mappings().all()
        return [_legacy_row(r) for r in rows]


__all__ = ["PgUsersStore", "PG_UNIQUE_VIOLATION", "_jsonb_text", "_legacy_row", "_legacy_value"]
