# -*- coding: utf-8 -*-
"""AppTest 页面冒烟（QI-DL-018；Spec §6.4 "冒烟"：AppTest 18 页 × 后端，固定种子库，单页 ≤10s；sqlite 必跑）。

QI-DL-043：同一套 19 页在 {sqlite, pg} 双后端上跑——``seed`` 模块夹具按后端参数化；pg 参数仅在注入
``QI_TEST_PG_DSN``（db-gates.yml 的 PG 17 service container，先跑完 deploy/pg/ci_run.sh 迁移）时执行，
否则整组 pg 用例 skip（unit-tests 作业无 PG service）。

对 ``app.py`` 的非管理员 ``page_options`` 逐页：选中侧边栏单选 → ``run()`` → 断言 ``list(at.exception) == []``
且本次渲染耗时 ≤ 10 s（耗时写进断言消息）。

隔离：
  * 种子库：``data/qi_data.db`` / ``data/users.db`` 各复制一份到 session 级 tmp 目录（只复制一次，不逐页复制 23.7MB），
    ``QI_DATA_DB`` / ``QI_USERS_DB`` / ``QI_AUDIT_DB`` 全部指向 tmp；仓库内已跟踪的两个库绝不触碰。
  * ``QI_PERSIST=none``（关快照）、``QI_PROBE_NO_NET=1``；清掉 ``QI_FIN_BOOTSTRAP``（后台出网线程）与 LLM 密钥
    （AI 页走 mock，不出网）。环境变量用 monkeypatch（函数级，逐测试自动恢复，不会泄漏到其它测试模块）。
  * 登录：走真实的 ``auth.session_manager.SessionManager.login()`` 写入 ``auth_user_id`` / ``auth_username`` /
    ``auth_is_admin`` / ``auth_login_time`` / ``auth_trial_used`` 五个键（非管理员，``trial_used=0`` 以通过试用闸门）。
  * 进程级单例（``QIDataDB._instance`` / ``db.engine`` / 审计 sink）与 ``st.cache_data`` 在模块前后重置。

与 app.py 同步：``SMOKE_PAGES`` 是硬编码清单，``test_smoke_page_list_matches_app_py`` 用 ``ast`` 解析 ``app.py`` 的
``page_options`` 字面量保证二者一致（管理员专属的 '⚙️ 管理后台' 不在非管理员清单内）。

密封（hermetic，见 ``_hermetic_network``）：冒烟全程封外网（只放行回环）、清代理环境变量、把 HTTP 客户端的重试退避 sleep
缩到 0.01s。理由：冒烟断言的是"页面能无异常地在预算内渲染"，不是"外网今天通不通"——种子库 ``stock_spot`` 为空时
多页会在渲染期同步回落到东财 / akshare，真实出网让冒烟既慢又不确定（本机宽带下另类数据仪表盘 45s、实时数据看板 28s，
CI 的美国 runner 更慢甚至挂起）。封网后各 fetcher 立即走自己的兜底路径，19 页全部 ≤4s。线上外网可达性由
keepalive / 真实探活负责，不属于本测试的断言范围。
"""
from __future__ import annotations

import ast
import errno
import ipaddress
import os
import re
import shutil
import sys
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Iterator

import pytest
from streamlit.testing.v1 import AppTest

pytestmark = pytest.mark.smoke

APP_DIR = Path(__file__).resolve().parent.parent            # streamlit_app/
APP_PY = APP_DIR / "app.py"
NAV_LABEL = "选择功能模块"
PAGE_BUDGET_S = 10.0                                       # Spec §6.4：单页 ≤10s
RUN_TIMEOUT_S = 60                                         # AppTest 单次 run 的硬超时
SMOKE_USERNAME, SMOKE_PASSWORD = "smoke_user", "smoke-pass"
# QI-DL-043：PG 后端冒烟（qi_app 角色；db-gates.yml 在迁移门禁之后注入）
PG_DSN = os.environ.get("QI_TEST_PG_DSN", "").strip()

# 非管理员可见的 19 页（含 '🛡️ 质量管控' 与 '👤 个人中心'；'⚙️ 管理后台' 仅 _is_admin 追加）。
# 顺序与 app.py page_options 一致——test_smoke_page_list_matches_app_py 用 ast 保证同步。
SMOKE_PAGES = [
    "🏠 首页",
    "🤖 AI 投研问答",
    "🎯 智能选股",
    "🔍 个股分析",
    "📊 实时数据看板",
    "📡 智能盯盘",
    "💼 我的组合",
    "📈 模拟交易",
    "⚡ 智能指令",
    "📡 另类数据仪表盘",
    "📈 量化策略回测",
    "🔬 因子挖掘与IC测试",
    "🔄 宏观因子融合",
    "📡 信号验证中心",
    "🔍 语义检索",
    "🧭 语义目录",
    "📊 行业分析",
    "🛡️ 质量管控",
    "👤 个人中心",
]

# 不应影响冒烟的环境变量：LLM 密钥（AI 页走 mock）、后台财报引导线程（出网）
_UNSET_ENV = (
    "QI_FIN_BOOTSTRAP",
    "QWEN_API_KEY", "SENSENOVA_API_KEY", "STEPFUN_API_KEY", "LONGCAT_API_KEY", "SCNET_API_KEY",
    "DEEPSEEK_API_KEY", "MINIMAX_API_KEY", "GLM_API_KEY",
)

# 页面会把运行期 JSON 写到仓库根目录下的固定目录（模块级常量，相对 __file__）：冒烟一律改道 tmp，不碰本地状态。
# （_portfolio_data 甚至不在 .gitignore 里——不改道会让 git status 多出未跟踪目录。）
_RUNTIME_DIRS = {
    "features.portfolio_manager.DATA_DIR": "_portfolio_data",
    "features.trade_simulator.TRADES_DIR": "_trades_data",
    "features.alert_system.ALERTS_DIR": "_alerts_data",
    "features.task_scheduler.TASKS_DIR": "_tasks_data",
}


# ------------------------------------------------------------------------------- app.py 静态解析


def _parse_page_options(app_py: Path) -> list[str]:
    """ast 解析 app.py 顶层 ``page_options = [...]`` 列表字面量（基础列表，不含管理员追加项）。"""
    tree = ast.parse(app_py.read_text(encoding="utf-8"))
    for node in tree.body:
        if (isinstance(node, ast.Assign)
                and any(isinstance(t, ast.Name) and t.id == "page_options" for t in node.targets)
                and isinstance(node.value, ast.List)):
            return [ast.literal_eval(elt) for elt in node.value.elts]
    raise AssertionError("app.py 顶层未找到 page_options = [...] 列表字面量")


def _parse_admin_append(app_py: Path) -> tuple[str, str]:
    """返回 (管理员追加的页面字面量, 追加所在 if 的条件源码)。"""
    tree = ast.parse(app_py.read_text(encoding="utf-8"))
    for node in tree.body:
        if isinstance(node, ast.If) and node.body and isinstance(node.body[0], ast.Expr):
            call = node.body[0].value
            if (isinstance(call, ast.Call) and isinstance(call.func, ast.Attribute)
                    and call.func.attr == "append" and isinstance(call.func.value, ast.Name)
                    and call.func.value.id == "page_options" and call.args
                    and isinstance(call.args[0], ast.Constant)):
                return ast.literal_eval(call.args[0]), ast.unparse(node.test)
    raise AssertionError("app.py 顶层未找到 if _is_admin: page_options.append('⚙️ 管理后台')")


def test_smoke_page_list_matches_app_py():
    """硬编码的 SMOKE_PAGES 必须 == ast 解析出的 app.py page_options（改页面先改这里）。"""
    parsed = _parse_page_options(APP_PY)
    assert parsed == SMOKE_PAGES, (
        "SMOKE_PAGES 与 app.py page_options 不一致（请同步）：\n"
        f"  app.py 有而清单缺: {[p for p in parsed if p not in SMOKE_PAGES]}\n"
        f"  清单有而 app.py 无: {[p for p in SMOKE_PAGES if p not in parsed]}")
    assert len(set(SMOKE_PAGES)) == len(SMOKE_PAGES) == 19
    assert "🛡️ 质量管控" in SMOKE_PAGES and "👤 个人中心" in SMOKE_PAGES


def test_admin_page_is_not_in_non_admin_smoke_list():
    """'⚙️ 管理后台' 只在 _is_admin 时追加，必须不在非管理员清单里；_is_admin 由 auth_is_admin 派生。"""
    admin_page, cond = _parse_admin_append(APP_PY)
    assert admin_page == "⚙️ 管理后台", admin_page
    assert cond == "_is_admin", cond
    assert admin_page not in SMOKE_PAGES
    src = APP_PY.read_text(encoding="utf-8")
    assert re.search(r"_is_admin\s*=\s*st\.session_state\.get\(['\"]auth_is_admin['\"],\s*False\)", src), \
        "app.py 中 _is_admin 应由 st.session_state.get('auth_is_admin', False) 计算"


# ------------------------------------------------------------------------------- 夹具


def _reset_process_state() -> None:
    """重置进程级单例与 Streamlit 缓存：QIDataDB 单例、db.engine、审计 sink、st.cache_*。"""
    import streamlit as st

    from db import audit as AUDIT
    from db import engine as ENG
    from features import sqlite_data_layer as SDL

    inst = SDL.QIDataDB._instance
    if inst is not None:
        try:
            inst.close()
        except Exception:  # noqa: BLE001 - 清理阶段不掩盖真正的失败
            pass
    SDL.QIDataDB._instance = None
    ENG.dispose()
    AUDIT.reset_audit_sink()
    st.cache_data.clear()
    st.cache_resource.clear()


def _reset_db_singletons() -> None:
    """重置 QIDataDB 单例与 db.engine / 审计 sink（路径不变，但保证每页从干净状态开始；不清 st.cache_*）。"""
    from db import audit as AUDIT
    from db import engine as ENG
    from features import sqlite_data_layer as SDL

    inst = SDL.QIDataDB._instance
    if inst is not None:
        try:
            inst.close()
        except Exception:  # noqa: BLE001
            pass
    SDL.QIDataDB._instance = None
    ENG.dispose()
    AUDIT.reset_audit_sink()


def _seed_sqlite(tmp_path_factory) -> SimpleNamespace:
    """SQLite 种子：三库 tmp 副本 + 非管理员用户（trial_used=0）。"""
    from auth.database import UserDB
    from db import audit as AUDIT

    base = tmp_path_factory.mktemp("qi_smoke_sqlite")
    data_dir = base / "data"
    audit_dir = base / "audit"
    data_dir.mkdir()
    audit_dir.mkdir()
    qi_db = data_dir / "qi_data.db"
    users_db = data_dir / "users.db"
    audit_db = audit_dir / "audit.db"
    shutil.copyfile(APP_DIR / "data" / "qi_data.db", qi_db)
    shutil.copyfile(APP_DIR / "data" / "users.db", users_db)

    saved = os.environ.get("QI_AUDIT_DB")
    os.environ["QI_AUDIT_DB"] = str(audit_db)
    AUDIT.reset_audit_sink()
    try:
        res = UserDB(db_path=str(users_db)).create_user(SMOKE_USERNAME, SMOKE_PASSWORD)
    finally:
        AUDIT.reset_audit_sink()
        if saved is None:
            os.environ.pop("QI_AUDIT_DB", None)
        else:
            os.environ["QI_AUDIT_DB"] = saved
    assert res.get("ok"), f"创建冒烟用户失败: {res}"
    return SimpleNamespace(backend="sqlite", qi_db=qi_db, users_db=users_db,
                           audit_db=audit_db, user_id=res["user_id"])


def _seed_pg(tmp_path_factory) -> SimpleNamespace:
    """PG 种子（QI-DL-043）：在已迁移的 PG service container 上创建非管理员冒烟用户。

    PG 由 db-gates.yml 的 ``deploy/pg/ci_run.sh`` 从同一份 ``qi_data.db`` / ``users.db`` 迁移而来，
    因此页面读到的数据与 SQLite 冒烟同源。用户已存在（同一容器重复运行）时复用。
    """
    from auth.database import UserDB
    from db import audit as AUDIT

    base = tmp_path_factory.mktemp("qi_smoke_pg")
    audit_dir = base / "audit"
    audit_dir.mkdir()
    audit_db = audit_dir / "audit.db"

    saved = {k: os.environ.get(k) for k in ("QI_AUDIT_DB", "QI_DB_BACKEND", "QI_PG_DSN")}
    os.environ["QI_AUDIT_DB"] = str(audit_db)
    os.environ["QI_DB_BACKEND"] = "postgres"
    os.environ["QI_PG_DSN"] = PG_DSN
    AUDIT.reset_audit_sink()
    try:
        udb = UserDB(backend="postgres")
        existing = udb.get_user_by_username(SMOKE_USERNAME)
        if existing:
            user_id = existing["id"]
        else:
            res = udb.create_user(SMOKE_USERNAME, SMOKE_PASSWORD)
            assert res.get("ok"), f"PG 创建冒烟用户失败: {res}"
            user_id = res["user_id"]
    finally:
        _reset_db_singletons()
        for k, v in saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
    return SimpleNamespace(backend="pg", qi_db=None, users_db=None,
                           audit_db=audit_db, user_id=user_id)


@pytest.fixture(scope="module", params=[
    "sqlite",
    pytest.param("pg", marks=pytest.mark.skipif(
        not PG_DSN, reason="QI_TEST_PG_DSN 未设置（需 PG service container）")),
])
def seed(request, tmp_path_factory) -> Iterator[SimpleNamespace]:
    """模块级一次性种子，按后端参数化：sqlite 恒跑；pg 仅在注入 QI_TEST_PG_DSN 时跑（QI-DL-043）。"""
    if request.param == "pg":
        yield _seed_pg(tmp_path_factory)
    else:
        yield _seed_sqlite(tmp_path_factory)


@pytest.fixture(scope="module", autouse=True)
def _module_isolation():
    """模块前后清一次 Streamlit 缓存 / 单例；模块内各页共享 ttl 缓存（贴近真实连续导航）。"""
    _reset_process_state()
    yield
    _reset_process_state()


# 回环地址：Windows 上 asyncio 事件循环的 socketpair 用 127.0.0.1 回环模拟（Streamlit 运行时自带），
# 封网时必须放行，否则 AppTest 自身起不来
_LOOPBACK = {"", "localhost", "0.0.0.0"}


def _is_loopback(host) -> bool:
    if host is None:
        return True
    h = str(host).strip().lower()
    if h in _LOOPBACK:
        return True
    try:
        return ipaddress.ip_address(h).is_loopback
    except ValueError:
        return h == "localhost"


def _blocked(what: str, addr) -> OSError:
    return OSError(errno.ECONNREFUSED, f"[smoke] 外网已禁用（hermetic）: {what} {addr!r}")


@pytest.fixture(scope="module", autouse=True)
def _hermetic_network():
    """冒烟全程禁止外网（QI-DL-018 可确定性要求）。

    渲染期同步出网（东财 / akshare）让冒烟既慢又不确定：本机宽带下另类数据仪表盘要 45s，CI 的美国 runner
    更慢甚至挂起。冒烟要断言的是"页面能无异常地在预算内渲染"，不是"外网今天通不通"——所以这里把外网
    封死（只放行回环），各 fetcher 立即拿到 ECONNREFUSED / gaierror，走它们各自的兜底路径；代理环境变量
    一并清掉（否则 requests 会连到本机代理再出网）。线上外网可达性由 keepalive / 真实探活负责。
    """
    import socket

    mp = pytest.MonkeyPatch()
    real_connect = socket.socket.connect
    real_connect_ex = socket.socket.connect_ex
    real_gai = socket.getaddrinfo

    def _ext(self, address) -> bool:
        return self.family in (socket.AF_INET, socket.AF_INET6) and address and not _is_loopback(address[0])

    def _connect(self, address):
        if _ext(self, address):
            raise _blocked("connect", address)
        return real_connect(self, address)

    def _connect_ex(self, address):
        if _ext(self, address):
            raise _blocked("connect_ex", address)
        return real_connect_ex(self, address)

    def _getaddrinfo(host, *args, **kwargs):
        if not _is_loopback(host):
            # EAI_NONAME 只在部分平台存在（Windows 无）；缺省时只带消息
            code = getattr(socket, "EAI_NONAME", None)
            msg = f"[smoke] 外网已禁用（hermetic）: getaddrinfo {host!r}"
            raise socket.gaierror(code, msg) if code is not None else socket.gaierror(msg)
        return real_gai(host, *args, **kwargs)

    mp.setattr(socket.socket, "connect", _connect)
    mp.setattr(socket.socket, "connect_ex", _connect_ex)
    mp.setattr(socket, "getaddrinfo", _getaddrinfo)
    for k in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy", "all_proxy"):
        mp.delenv(k, raising=False)
    mp.setenv("NO_PROXY", "*")

    # 封网后 HTTP 客户端的重试退避 sleep 毫无意义（实测：eastmoney_direct._http_get 每次失败睡 1.5s、
    # akshare.request_with_retry 每次 ≈2.4s，实时数据看板一页就退避 27s+10s）。只加速 ≥0.5s 的退避，且只对
    # 应用侧 / 第三方 HTTP 客户端生效；Streamlit 自身的轮询 sleep（watcher / local_script_runner，在
    # site-packages/streamlit/ 下）保持原样，避免后台线程空转。
    real_sleep = time.sleep
    _st_pkg = "/site-packages/streamlit/"

    def _sleep(secs):
        if secs >= 0.5:
            fn = sys._getframe(1).f_code.co_filename.replace("\\", "/")
            if _st_pkg not in fn:
                secs = 0.01
        real_sleep(secs)

    mp.setattr(time, "sleep", _sleep)
    try:
        yield
    finally:
        mp.undo()


def _redirect_runtime_dirs(monkeypatch, base: Path) -> None:
    """把页面会写的运行期目录（模块级常量）改道到 tmp；模块不可导入时跳过（页面自身会暴露问题）。"""
    import importlib

    for target, name in _RUNTIME_DIRS.items():
        mod_name, attr = target.rsplit(".", 1)
        try:
            mod = importlib.import_module(mod_name)
        except ImportError:
            continue
        d = base / name
        d.mkdir(parents=True, exist_ok=True)
        monkeypatch.setattr(mod, attr, d)


@pytest.fixture
def app(seed, tmp_path, monkeypatch) -> Iterator[AppTest]:
    """已登录（非管理员）的 AppTest，首页已渲染一次；测试内再选页 → run()。"""
    if seed.backend == "pg":
        monkeypatch.setenv("QI_DB_BACKEND", "postgres")
        monkeypatch.setenv("QI_PG_DSN", PG_DSN)
        monkeypatch.delenv("QI_DATA_DB", raising=False)
        monkeypatch.delenv("QI_USERS_DB", raising=False)
    else:
        monkeypatch.delenv("QI_DB_BACKEND", raising=False)
        monkeypatch.delenv("QI_PG_DSN", raising=False)
        monkeypatch.setenv("QI_DATA_DB", str(seed.qi_db))
        monkeypatch.setenv("QI_USERS_DB", str(seed.users_db))
    monkeypatch.setenv("QI_AUDIT_DB", str(seed.audit_db))
    monkeypatch.setenv("QI_PERSIST", "none")
    monkeypatch.setenv("QI_PROBE_NO_NET", "1")
    for k in _UNSET_ENV:
        monkeypatch.delenv(k, raising=False)
    _redirect_runtime_dirs(monkeypatch, tmp_path / "runtime")

    from auth.database import UserDB
    from auth.session_manager import SessionManager

    _reset_db_singletons()
    try:
        at = AppTest.from_file(APP_DIR / "app.py", default_timeout=RUN_TIMEOUT_S)
        # 走真实登录逻辑写入 auth/ 的五个 session_state 键（login_history / 审计均落 tmp 副本）
        user_db = UserDB(backend="postgres") if seed.backend == "pg" else UserDB(db_path=str(seed.users_db))
        res = SessionManager(user_db).login(
            at.session_state, SMOKE_USERNAME, SMOKE_PASSWORD)
        assert res["ok"], f"冒烟登录失败: {res}"
        assert at.session_state["auth_is_admin"] is False
        at.run()
        assert list(at.exception) == [], [e.value for e in at.exception]
        yield at
    finally:
        _reset_db_singletons()


def _nav(at: AppTest):
    radios = [w for w in at.sidebar.radio if w.label == NAV_LABEL]
    assert len(radios) == 1, f"侧边栏应有唯一的 {NAV_LABEL!r} 单选，实得 {len(radios)}"
    return radios[0]


# ------------------------------------------------------------------------------- 逐页冒烟


@pytest.mark.parametrize("page", SMOKE_PAGES)
def test_smoke_page(app, page, request):
    """选中侧边栏页面单选 → run() → 无异常且 ≤10s（耗时同时写入 junit 属性 elapsed_s）。"""
    radio = _nav(app)
    # 非管理员不应看到管理后台
    assert list(radio.options) == SMOKE_PAGES, f"侧边栏页面清单与 SMOKE_PAGES 不一致: {list(radio.options)}"

    t0 = time.perf_counter()
    radio.set_value(page).run()
    elapsed = time.perf_counter() - t0
    request.node.user_properties.append(("elapsed_s", round(elapsed, 2)))

    assert _nav(app).value == page, f"侧边栏单选未落到 {page!r}"
    errors = [e.value.strip().replace("\n", " | ")[:160] for e in app.error]
    assert list(app.exception) == [], (
        f"页面 {page!r} 渲染抛出未捕获异常（{elapsed:.2f}s）: "
        f"{[e.value.strip()[:300] for e in app.exception]}；页面 st.error: {errors}")
    assert elapsed <= PAGE_BUDGET_S, (
        f"页面 {page!r} 渲染耗时 {elapsed:.2f}s > {PAGE_BUDGET_S:.0f}s 预算（首页预渲染不计入；"
        f"页面 st.error 数={len(errors)}: {errors}）")
