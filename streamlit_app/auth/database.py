"""
QuantInsight Pro - User Database (SQLite)
==========================================

Tables:
- users: user accounts with trial tracking
- login_history: login audit log
- usage_log: page/feature usage tracking
- activation_codes: admin-generated activation codes
- registration_attempts: IP-based rate limiting

QI-DL-016: ``log_login``（成功/失败）与 ``create_user`` 成功路径发 ``auth.login`` / ``auth.register``
审计事件（独立 audit.db，见 ``db/audit.py``）。

QI-DL-035: ``QI_DB_BACKEND=postgres`` 时 ``UserDB`` 把数据访问委托给 ``db.users_pg.PgUsersStore``
（``auth`` schema 五表，复用 ``db.engine.get_engine`` 的 rw QueuePool，不另建池）；默认 ``sqlite``
路径逐字不变。显式传入 ``db_path`` 一律走 sqlite（测试 / 脚本兼容）。

License: MIT
"""

import sqlite3
import os
import hashlib
import logging
import secrets
from contextlib import contextmanager
from datetime import datetime, timedelta
from typing import Optional

try:
    import bcrypt
except ImportError:
    bcrypt = None

logger = logging.getLogger(__name__)

DB_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), 'data')

SQLITE_BACKEND = 'sqlite'
PG_BACKEND = 'postgres'


def _resolve_backend(explicit: Optional[str] = None) -> str:
    """后端解析（QI-DL-035）：显式参数 > 环境变量 QI_DB_BACKEND > 默认 sqlite。"""
    raw = explicit if explicit is not None else os.environ.get('QI_DB_BACKEND', '')
    backend = (raw or '').strip().lower() or SQLITE_BACKEND
    if backend not in (SQLITE_BACKEND, PG_BACKEND):
        from db.errors import PermanentDBError
        raise PermanentDBError(
            f"未知 QI_DB_BACKEND={backend!r}（支持: {SQLITE_BACKEND}, {PG_BACKEND}）")
    return backend


def resolve_users_db_path() -> str:
    """users.db 路径解析（QI-DL-011）

    优先级：环境变量 ``QI_USERS_DB`` > 应用本地 ``data/users.db``。
    每次调用重新解析，便于 entrypoint / 快照持久化与应用读到同一路径。
    """
    env = os.environ.get('QI_USERS_DB', '').strip()
    if env:
        return os.path.abspath(os.path.expanduser(env))
    return os.path.join(DB_DIR, 'users.db')


# 兼容别名：历史模块常量，导入期求值，供旧调用方直接读取；新代码请调用 resolve_users_db_path()
DB_PATH = resolve_users_db_path()


def _hash_password(password: str) -> str:
    if bcrypt:
        return bcrypt.hashpw(password.encode('utf-8'), bcrypt.gensalt()).decode('utf-8')
    # Fallback: SHA-256 + salt (less secure but works without bcrypt)
    salt = secrets.token_hex(16)
    h = hashlib.sha256(f'{salt}{password}'.encode()).hexdigest()
    return f'sha256:{salt}:{h}'


def _verify_password(password: str, stored_hash: str) -> bool:
    if stored_hash.startswith('sha256:'):
        _, salt, h = stored_hash.split(':')
        return hashlib.sha256(f'{salt}{password}'.encode()).hexdigest() == h
    if bcrypt:
        return bcrypt.checkpw(password.encode('utf-8'), stored_hash.encode('utf-8'))
    return False


def _emit_audit(action: str, *, actor: str, resource: str, outcome: str, detail=None) -> bool:
    """发一条审计事件（QI-DL-016）。

    **fail-open（本波保守选择）**：审计写失败只记日志、不阻断——登录 / 注册不能因审计挂掉。
    P1 将按 Spec 改为 fail-closed（届时只需在此处把异常向上抛，调用点不变）。
    """
    try:
        from db.audit import AuditEvent, get_audit_sink  # 延迟导入：auth 不在导入期依赖 db.audit
        get_audit_sink().emit(AuditEvent.create(
            action, actor=actor, resource=resource, outcome=outcome, detail=detail))
        return True
    except Exception as e:  # noqa: BLE001 - 审计通道任何异常都不得阻断业务路径
        logger.warning("审计事件 %s 写入失败（fail-open，忽略）: %s", action, e)
        return False


class UserDB:
    """User account database（默认 SQLite；``QI_DB_BACKEND=postgres`` 时委托 PG，见 db.users_pg）"""

    def __init__(self, db_path: str = None, *, backend: str = None):
        self.db_path = db_path or resolve_users_db_path()
        if backend is None:
            # 显式 db_path 视为 sqlite 文件路径（测试 / 迁移脚本兼容）；否则读 QI_DB_BACKEND（默认 sqlite）
            selected = SQLITE_BACKEND if db_path is not None else _resolve_backend()
        else:
            selected = _resolve_backend(backend)
        self.backend = selected
        self._pg = None
        if selected == PG_BACKEND:
            if db_path is not None:
                from db.errors import PermanentDBError
                raise PermanentDBError("backend='postgres' 不能同时传 sqlite 路径 db_path")
            # 延迟导入：sqlite 路径不为 db.users_pg（及 sqlalchemy）付 import 成本
            from db.users_pg import PgUsersStore
            self._pg = PgUsersStore()
            # 连接池 / statement_timeout 由 db.engine.get_engine 统一管理；DDL 由 deploy/pg/01_schema.sql 负责
            return
        os.makedirs(os.path.dirname(self.db_path), exist_ok=True)
        # A9：busy_timeout 取 DBSettings（QI_DB_BUSY_TIMEOUT_MS，默认 5000ms；此前为 0 = 立即 "database is locked"）
        try:
            from db.config import DBSettings
            self._busy_timeout_ms = int(DBSettings.from_env().busy_timeout_ms)
        except Exception as e:  # noqa: BLE001 - 配置异常退回规范默认，不影响建库
            logger.warning("读取 DBSettings 失败，busy_timeout 用默认 5000ms: %s", e)
            self._busy_timeout_ms = 5000
        self._init_db()

    @contextmanager
    def _conn(self):
        """每次调用新建连接，退出时 commit / rollback 并 **close**（A9）。

        PRAGMA：WAL（已是 WAL 则不再切换）、busy_timeout、**foreign_keys=ON**（A10：FK 早已声明但从未启用；
        已核实生产库 0 孤儿，启用安全）。

        PG 后端不提供裸 sqlite 连接（直接抛错，避免误写本地 users.db）；请走 UserDB 的方法。
        """
        if self._pg is not None:
            from db.errors import PermanentDBError
            raise PermanentDBError(
                "UserDB(postgres) 不提供裸 sqlite 连接；请使用 UserDB 方法或 db.users_pg.PgUsersStore")
        conn = sqlite3.connect(self.db_path, timeout=self._busy_timeout_ms / 1000.0)
        try:
            conn.row_factory = sqlite3.Row
            conn.execute(f"PRAGMA busy_timeout={self._busy_timeout_ms}")
            mode = conn.execute("PRAGMA journal_mode").fetchone()
            if not mode or str(mode[0]).lower() != "wal":
                conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA foreign_keys=ON")
            yield conn
            conn.commit()
        except BaseException:
            try:
                conn.rollback()
            except sqlite3.Error:  # pragma: no cover
                pass
            raise
        finally:
            conn.close()

    def _init_db(self):
        with self._conn() as conn:
            conn.executescript("""
                CREATE TABLE IF NOT EXISTS users (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    username TEXT UNIQUE NOT NULL,
                    email TEXT,
                    password_hash TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    is_admin INTEGER DEFAULT 0,
                    trial_used INTEGER DEFAULT 0,
                    trial_started_at TEXT,
                    is_active INTEGER DEFAULT 1
                );
                CREATE TABLE IF NOT EXISTS login_history (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    user_id INTEGER NOT NULL,
                    login_time TEXT NOT NULL,
                    ip_address TEXT,
                    user_agent TEXT,
                    FOREIGN KEY (user_id) REFERENCES users(id)
                );
                CREATE TABLE IF NOT EXISTS usage_log (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    user_id INTEGER NOT NULL,
                    action TEXT NOT NULL,
                    page TEXT,
                    timestamp TEXT NOT NULL,
                    details_json TEXT,
                    FOREIGN KEY (user_id) REFERENCES users(id)
                );
                CREATE TABLE IF NOT EXISTS activation_codes (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    code TEXT UNIQUE NOT NULL,
                    created_by INTEGER,
                    is_used INTEGER DEFAULT 0,
                    used_by INTEGER,
                    used_at TEXT,
                    created_at TEXT NOT NULL,
                    note TEXT,
                    FOREIGN KEY (created_by) REFERENCES users(id)
                );
                CREATE TABLE IF NOT EXISTS registration_attempts (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    ip_address TEXT NOT NULL,
                    attempt_time TEXT NOT NULL
                );
            """)

    def create_user(self, username: str, password: str, email: str = '') -> dict:
        now = datetime.now().isoformat()
        pw_hash = _hash_password(password)
        if self._pg is not None:
            user_id = self._pg.create_user(username, email, pw_hash, now)
            if user_id is None:
                return {'ok': False, 'error': '用户名已存在'}
        else:
            with self._conn() as conn:
                try:
                    conn.execute(
                        "INSERT INTO users (username, email, password_hash, created_at, trial_started_at) VALUES (?,?,?,?,?)",
                        (username, email, pw_hash, now, now)
                    )
                    user_id = conn.execute("SELECT last_insert_rowid()").fetchone()[0]
                except sqlite3.IntegrityError:
                    return {'ok': False, 'error': '用户名已存在'}
        # 注册成功 → 审计（actor=用户名, resource=page:register）；写失败只记日志不阻断（fail-open）
        _emit_audit('auth.register', actor=str(username), resource='page:register', outcome='success',
                    detail={'user_id': int(user_id), 'has_email': bool(email)})
        return {'ok': True, 'user_id': user_id}

    def verify_user(self, username: str, password: str) -> Optional[dict]:
        if self._pg is not None:
            row = self._pg.get_active_user_by_username(username)
            if row and _verify_password(password, row['password_hash']):
                return row
            return None
        with self._conn() as conn:
            row = conn.execute(
                "SELECT * FROM users WHERE username=? AND is_active=1", (username,)
            ).fetchone()
            if row and _verify_password(password, row['password_hash']):
                return dict(row)
        return None

    def get_user(self, user_id: int) -> Optional[dict]:
        if self._pg is not None:
            return self._pg.get_user(user_id)
        with self._conn() as conn:
            row = conn.execute("SELECT * FROM users WHERE id=?", (user_id,)).fetchone()
            return dict(row) if row else None

    def get_user_by_username(self, username: str) -> Optional[dict]:
        """按用户名取用户（含已禁用；bootstrap_admin 判断账号是否存在）。"""
        if self._pg is not None:
            return self._pg.get_user_by_username(username)
        with self._conn() as conn:
            row = conn.execute("SELECT * FROM users WHERE username=?", (username,)).fetchone()
            return dict(row) if row else None

    def set_admin(self, username: str):
        """置管理员（bootstrap_admin 用）。"""
        if self._pg is not None:
            self._pg.set_admin(username)
            return
        with self._conn() as conn:
            conn.execute("UPDATE users SET is_admin=1 WHERE username=?", (username,))

    def reset_password(self, username: str, new_password: str):
        """重置密码并置管理员（bootstrap_admin 语义，原 UPDATE users SET is_admin=1, password_hash=?）。"""
        pw_hash = _hash_password(new_password)
        if self._pg is not None:
            self._pg.reset_password(username, pw_hash)
            return
        with self._conn() as conn:
            conn.execute("UPDATE users SET is_admin=1, password_hash=? WHERE username=?",
                         (pw_hash, username))

    def update_trial(self, user_id: int, used: bool = True):
        now = datetime.now().isoformat()
        if self._pg is not None:
            self._pg.update_trial(user_id, used=used, now=now)
            return
        with self._conn() as conn:
            conn.execute(
                "UPDATE users SET trial_used=?, trial_started_at=COALESCE(trial_started_at, ?) WHERE id=?",
                (1 if used else 0, now, user_id)
            )

    def log_login(self, user_id: Optional[int], ip: str = '', ua: str = '', *,
                  outcome: str = 'success', username: Optional[str] = None):
        """记录登录：成功 → login_history 一行；成功 / 失败都发 ``auth.login`` 审计事件。

        失败时 ``user_id`` 可为 None（只审计，不写 login_history——该表 FK 到 users，且失败本来就不该计入）。
        ``username`` 缺省时按 ``user_id`` 反查（多一次 SELECT）。审计写失败只记日志不阻断（fail-open）。
        """
        if outcome == 'success' and user_id is not None:
            if self._pg is not None:
                self._pg.insert_login_history(user_id, datetime.now().isoformat(), ip, ua)
            else:
                with self._conn() as conn:
                    conn.execute(
                        "INSERT INTO login_history (user_id, login_time, ip_address, user_agent) VALUES (?,?,?,?)",
                        (user_id, datetime.now().isoformat(), ip, ua)
                    )
            if not username:
                try:
                    username = (self.get_user(int(user_id)) or {}).get('username')
                except Exception:  # noqa: BLE001 - 反查失败不影响审计发送
                    username = None
        _emit_audit('auth.login', actor=str(username or ''), resource='page:login', outcome=outcome,
                    detail={'user_id': user_id, 'ip': ip, 'user_agent': (ua or '')[:200]})

    def log_usage(self, user_id: int, action: str, page: str = '', details: str = ''):
        if self._pg is not None:
            self._pg.log_usage(user_id, action, page, details)
            return
        with self._conn() as conn:
            conn.execute(
                "INSERT INTO usage_log (user_id, action, page, timestamp, details_json) VALUES (?,?,?,?,?)",
                (user_id, action, page, datetime.now().isoformat(), details)
            )

    def get_all_users(self) -> list:
        if self._pg is not None:
            return self._pg.get_all_users()
        with self._conn() as conn:
            rows = conn.execute(
                "SELECT id, username, email, created_at, is_admin, trial_used, is_active FROM users ORDER BY id"
            ).fetchall()
            return [dict(r) for r in rows]

    def get_user_stats(self, user_id: int) -> dict:
        if self._pg is not None:
            return self._pg.get_user_stats(user_id)
        with self._conn() as conn:
            logins = conn.execute(
                "SELECT COUNT(*) as cnt FROM login_history WHERE user_id=?", (user_id,)
            ).fetchone()['cnt']
            actions = conn.execute(
                "SELECT COUNT(*) as cnt FROM usage_log WHERE user_id=?", (user_id,)
            ).fetchone()['cnt']
            last_login = conn.execute(
                "SELECT MAX(login_time) as t FROM login_history WHERE user_id=?", (user_id,)
            ).fetchone()['t']
            return {'login_count': logins, 'action_count': actions, 'last_login': last_login}

    def check_registration_rate(self, ip: str, max_per_day: int = 20) -> bool:
        """Returns True if registration is allowed (per IP / session id)."""
        # Never treat the old shared placeholder as a real bucket
        if not ip or ip in ('0.0.0.0', '127.0.0.1', 'unknown'):
            return True
        if self._pg is not None:
            return self._pg.check_registration_rate(ip, max_per_day)
        cutoff = (datetime.now() - timedelta(days=1)).isoformat()
        with self._conn() as conn:
            count = conn.execute(
                "SELECT COUNT(*) as cnt FROM registration_attempts WHERE ip_address=? AND attempt_time>?",
                (ip, cutoff)
            ).fetchone()['cnt']
            if count >= max_per_day:
                return False
            conn.execute(
                "INSERT INTO registration_attempts (ip_address, attempt_time) VALUES (?,?)",
                (ip, datetime.now().isoformat())
            )
            return True

    # ---- Activation Codes ----

    def create_activation_code(self, created_by: int, note: str = '') -> str:
        code = secrets.token_hex(8).upper()
        if self._pg is not None:
            self._pg.create_activation_code(code, created_by, note)
            return code
        with self._conn() as conn:
            conn.execute(
                "INSERT INTO activation_codes (code, created_by, created_at, note) VALUES (?,?,?,?)",
                (code, created_by, datetime.now().isoformat(), note)
            )
        return code

    def redeem_activation_code(self, code: str, user_id: int) -> dict:
        if self._pg is not None:
            return self._pg.redeem_activation_code(code.upper(), user_id)
        with self._conn() as conn:
            row = conn.execute(
                "SELECT * FROM activation_codes WHERE code=? AND is_used=0", (code.upper(),)
            ).fetchone()
            if not row:
                return {'ok': False, 'error': '激活码无效或已使用'}
            conn.execute(
                "UPDATE activation_codes SET is_used=1, used_by=?, used_at=? WHERE id=?",
                (user_id, datetime.now().isoformat(), row['id'])
            )
            conn.execute(
                "UPDATE users SET trial_used=0 WHERE id=?", (user_id,)
            )
            return {'ok': True}

    def get_all_activation_codes(self) -> list:
        if self._pg is not None:
            return self._pg.get_all_activation_codes()
        with self._conn() as conn:
            rows = conn.execute(
                "SELECT ac.*, u.username as used_by_name FROM activation_codes ac "
                "LEFT JOIN users u ON ac.used_by = u.id ORDER BY ac.id DESC"
            ).fetchall()
            return [dict(r) for r in rows]

    def revoke_activation_code(self, code_id: int):
        if self._pg is not None:
            self._pg.revoke_activation_code(code_id)
            return
        with self._conn() as conn:
            conn.execute("UPDATE activation_codes SET is_used=1 WHERE id=? AND is_used=0", (code_id,))

    # ---- Analytics ----

    def get_dau_wau_mau(self) -> dict:
        if self._pg is not None:
            return self._pg.get_dau_wau_mau()
        now = datetime.now()
        today = now.strftime('%Y-%m-%d')
        week_ago = (now - timedelta(days=7)).isoformat()
        month_ago = (now - timedelta(days=30)).isoformat()
        with self._conn() as conn:
            dau = conn.execute(
                "SELECT COUNT(DISTINCT user_id) as cnt FROM login_history WHERE login_time>=?", (today,)
            ).fetchone()['cnt']
            wau = conn.execute(
                "SELECT COUNT(DISTINCT user_id) as cnt FROM login_history WHERE login_time>=?", (week_ago,)
            ).fetchone()['cnt']
            mau = conn.execute(
                "SELECT COUNT(DISTINCT user_id) as cnt FROM login_history WHERE login_time>=?", (month_ago,)
            ).fetchone()['cnt']
            total = conn.execute("SELECT COUNT(*) as cnt FROM users WHERE is_active=1").fetchone()['cnt']
            return {'dau': dau, 'wau': wau, 'mau': mau, 'total_users': total}

    def get_login_history_all(self, limit: int = 100) -> list:
        if self._pg is not None:
            return self._pg.get_login_history_all(limit)
        with self._conn() as conn:
            rows = conn.execute(
                "SELECT lh.*, u.username FROM login_history lh "
                "JOIN users u ON lh.user_id = u.id ORDER BY lh.login_time DESC LIMIT ?",
                (limit,)
            ).fetchall()
            return [dict(r) for r in rows]

    def get_page_popularity(self) -> list:
        if self._pg is not None:
            return self._pg.get_page_popularity()
        with self._conn() as conn:
            rows = conn.execute(
                "SELECT page, COUNT(*) as visits FROM usage_log "
                "GROUP BY page ORDER BY visits DESC"
            ).fetchall()
            return [dict(r) for r in rows]

    def get_registration_trend(self, days: int = 30) -> list:
        if self._pg is not None:
            return self._pg.get_registration_trend(days)
        cutoff = (datetime.now() - timedelta(days=days)).isoformat()
        with self._conn() as conn:
            rows = conn.execute(
                "SELECT DATE(created_at) as day, COUNT(*) as cnt FROM users "
                "WHERE created_at>=? GROUP BY DATE(created_at) ORDER BY day",
                (cutoff,)
            ).fetchall()
            return [dict(r) for r in rows]
