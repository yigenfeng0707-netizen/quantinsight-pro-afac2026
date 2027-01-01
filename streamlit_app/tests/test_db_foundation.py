# -*- coding: utf-8 -*-
"""QI-DL-011 启动顺序与兜底：单元测试

覆盖:
1. auth.database.resolve_users_db_path: QI_USERS_DB 优先 / 默认 data 目录 / 相对路径展开 / UserDB 兼容
2. features.sqlite_data_layer.get_qi_db: 懒实例化（导入不建库、首调才建、单例）
3. app.py 源码级回归守卫（A12/A4）: 模块顶层不实例化 QIDataDB；不再自算 qi_data.db 路径；
   随机游走假数据兜底已删除；_qi_db 已全部改为访问器
4. features.fin_bootstrap: 进程级只启动一次（含并发调用）
5. scripts/prepare_db: 无 .gz 退出 1 且不造假数据；有 .gz 解压成功退出 0；--check 不改文件
6. scripts/probe_env: QI_PROBE_DIR 覆盖下可跑通并写 history.jsonl；无网络模式跳过 E9；
   E4/E5（探针 v3）小库 backup/restore 往返、结果写进调用方 dict、损坏源不抛出、main() 预算超时
"""

import ast
import gzip
import importlib.util
import json
import shutil
import sqlite3
import threading
import time
from pathlib import Path

import pytest

from auth import database as AUTH
from features import fin_bootstrap as FB
from features import persistence as P
from features import sqlite_data_layer as SDL

APP_DIR = Path(__file__).resolve().parent.parent
APP_PY = APP_DIR / "app.py"


# ----------------------------------------------------------------------------
# resolve_users_db_path
# ----------------------------------------------------------------------------

def test_resolve_users_db_path_env_priority(tmp_path, monkeypatch):
    p = tmp_path / "alt" / "users.db"
    monkeypatch.setenv("QI_USERS_DB", str(p))
    assert Path(AUTH.resolve_users_db_path()) == p


def test_resolve_users_db_path_default(monkeypatch):
    monkeypatch.delenv("QI_USERS_DB", raising=False)
    assert Path(AUTH.resolve_users_db_path()) == APP_DIR / "data" / "users.db"


def test_resolve_users_db_path_expands_relative(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("QI_USERS_DB", "rel_users.db")
    assert Path(AUTH.resolve_users_db_path()) == tmp_path / "rel_users.db"


def test_userdb_honors_env_path_and_keeps_compat_alias(tmp_path, monkeypatch):
    assert isinstance(AUTH.DB_PATH, str) and AUTH.DB_PATH      # 兼容别名仍在
    p = tmp_path / "u" / "users.db"
    monkeypatch.setenv("QI_USERS_DB", str(p))
    db = AUTH.UserDB()
    assert Path(db.db_path) == p
    assert p.exists()                                            # UserDB 自己建库建表
    assert AUTH.UserDB(db_path=str(tmp_path / "v.db")).db_path.endswith("v.db")


# ----------------------------------------------------------------------------
# get_qi_db 懒实例化
# ----------------------------------------------------------------------------

@pytest.fixture
def isolated_qi_db(tmp_path, monkeypatch):
    """把 qi_data.db 指到临时目录并重置 QIDataDB 单例（测试后恢复）"""
    db_path = tmp_path / "data" / "qi_data.db"
    monkeypatch.setattr(SDL, "resolve_db_path", lambda: db_path)
    monkeypatch.setattr(SDL.QIDataDB, "_instance", None)
    yield db_path
    inst = SDL.QIDataDB._instance
    if inst is not None:
        try:
            inst.close()
        except Exception:
            pass


def test_get_qi_db_is_lazy(isolated_qi_db):
    db_path = isolated_qi_db
    assert SDL.QIDataDB._instance is None                         # import 本模块不建库
    assert not db_path.exists()                                   # 尚未创建文件
    inst = SDL.get_qi_db()
    assert db_path.exists() and SDL.QIDataDB._instance is inst    # 首次调用才建库
    assert SDL.get_qi_db() is inst                                # 单例
    assert Path(inst._db_path) == db_path                         # 用的是统一解析的路径


def test_lazy_init_happens_after_db_is_ready(isolated_qi_db, tmp_path):
    """A12 核心场景：库先就位（解压），再实例化——连接看到的是完整数据，而非被覆盖的空库"""
    db_path = isolated_qi_db
    seed = tmp_path / "seed.db"
    conn = sqlite3.connect(str(seed))
    conn.execute("CREATE TABLE marker (v TEXT)")
    conn.execute("INSERT INTO marker VALUES ('real-data')")
    conn.execute("CREATE TABLE filler (id INTEGER PRIMARY KEY, blob TEXT)")
    conn.executemany("INSERT INTO filler (blob) VALUES (?)", [("x" * 100_000,) for _ in range(20)])
    conn.commit()
    conn.close()
    db_path.parent.mkdir(parents=True)
    with open(seed, "rb") as f_in, gzip.open(db_path.with_name("qi_data_db.gz"), "wb") as f_out:
        shutil.copyfileobj(f_in, f_out)
    assert P.ensure_qi_data_db(db_path) is True                   # 1) 先解压就位
    inst = SDL.get_qi_db()                                        # 2) 再建连建表
    with inst.connection() as conn:                               # 公开 API（QI-DL-015），不再用已弃用的线程本地连接
        assert conn.execute("SELECT v FROM marker").fetchone()[0] == "real-data"
        assert conn.execute("PRAGMA journal_mode").fetchone()[0].lower() == "wal"


def test_resolve_db_path_only_resolves_and_makes_dir(tmp_path, monkeypatch):
    # QI-DL-020：ECS 分支（_ECS_DATA_DIR）已随 ECS 退役删除，未设 QI_DATA_DB 时只走本地候选
    monkeypatch.setattr(SDL, "_LOCAL_DATA_DIR_CANDIDATES", [tmp_path / "data"])
    p = SDL.resolve_db_path()
    assert p == tmp_path / "data" / "qi_data.db"
    assert (tmp_path / "data").is_dir()
    assert not p.exists()                                         # 不创建数据库文件本身
    assert SDL._resolve_db_path == SDL.resolve_db_path            # 历史别名保留


# ----------------------------------------------------------------------------
# app.py 源码级回归守卫
# ----------------------------------------------------------------------------

def _top_level_calls(tree: ast.Module):
    """收集模块顶层（导入期 / rerun 时顺序执行）的 Call 节点及其行号；不深入函数/类体。

    app.py 是 Streamlit 脚本：页面渲染逻辑（if page == ...）本身就是模块级语句，
    所以"顶层"包含页面块——它们按源码顺序在 _ensure_database() 之后执行。
    """
    calls = []

    def visit(node):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            for d in node.decorator_list:
                visit(d)
            for d in list(node.args.defaults) + [x for x in node.args.kw_defaults if x is not None]:
                visit(d)
            return
        if isinstance(node, ast.Lambda):
            return
        if isinstance(node, ast.Call):
            calls.append(node)
        for child in ast.iter_child_nodes(node):
            visit(child)

    for n in tree.body:
        visit(n)
    return calls


def _ensure_line(tree: ast.Module) -> int:
    for node in tree.body:
        if isinstance(node, ast.Assign) and any(
                isinstance(t, ast.Name) and t.id == "_QI_DATA_READY" for t in node.targets):
            return node.lineno
    raise AssertionError("app.py 顶层缺少 `_QI_DATA_READY = _ensure_database()`")


def test_app_py_instantiates_qi_db_only_after_database_is_ready():
    """A12 回归守卫（按源码顺序）：所有 QIDataDB() / get_qi_db() 的模块级调用都必须晚于
    `_QI_DATA_READY = _ensure_database()`。原缺陷正是第 31 行 `_qi_db = QIDataDB()` 先于解压。"""
    tree = ast.parse(APP_PY.read_text(encoding="utf-8"))
    ensure_ln = _ensure_line(tree)
    offenders = []
    for call in _top_level_calls(tree):
        func = call.func
        name = func.id if isinstance(func, ast.Name) else (func.attr if isinstance(func, ast.Attribute) else None)
        if name in ("QIDataDB", "get_qi_db") and call.lineno <= ensure_ln:
            offenders.append((name, call.lineno))
    assert not offenders, f"导入期先于 _ensure_database()(L{ensure_ln}) 实例化了数据层: {offenders}"
    # 导入期不得有任何直接的 QIDataDB() 构造（访问器是唯一入口）
    assert all(not isinstance(c.func, ast.Name) or c.func.id != "QIDataDB" for c in _top_level_calls(tree))


def test_app_py_has_no_self_computed_db_path_or_fake_data():
    src = APP_PY.read_text(encoding="utf-8")
    assert "'qi_data.db'" not in src and "'qi_data_db.gz'" not in src   # 路径统一由 resolve_db_path() 解析
    assert "Generating demo stock data" not in src                     # A4：随机游走假数据兜底已删除
    assert "_np.random" not in src
    assert "fin_bootstrap_started" not in src                          # 不再依赖 session_state
    assert "start_once()" in src and "ensure_qi_data_db" in src


def test_app_py_all_qi_db_uses_go_through_accessor():
    src = APP_PY.read_text(encoding="utf-8")
    tree = ast.parse(src)
    names = {n.id for n in ast.walk(tree) if isinstance(n, ast.Name)}
    assert "_qi_db" not in names, "app.py 中残留的 _qi_db 引用应改为 get_qi_db()"


def test_ensure_database_precedes_any_accessor_call_in_source_order():
    """模块顶层：_ensure_database() 的调用位置必须早于第一个 get_qi_db() 调用点，
    也早于页面渲染（st.set_page_config）——保证任何连接建立前库已就位。"""
    src = APP_PY.read_text(encoding="utf-8")
    ensure_pos = src.index("_QI_DATA_READY = _ensure_database()")
    assert ensure_pos < src.index("get_qi_db().")
    assert ensure_pos < src.index("st.set_page_config(")


def test_app_py_shows_data_not_ready_notice_only_on_failure():
    src = APP_PY.read_text(encoding="utf-8")
    assert "if not _QI_DATA_READY:" in src and "行情数据库未就绪" in src


# ----------------------------------------------------------------------------
# fin_bootstrap 进程级一次
# ----------------------------------------------------------------------------

@pytest.fixture
def reset_bootstrap(monkeypatch):
    monkeypatch.setattr(FB, "_STARTED", False)
    yield
    for t in threading.enumerate():
        if t.name == "fin-bootstrap":
            t.join(3)


def test_fin_bootstrap_starts_once(reset_bootstrap, monkeypatch):
    started = []
    monkeypatch.setattr(FB, "_run", lambda: started.append(threading.current_thread().name))
    assert FB.is_started() is False
    assert FB.start_once() is True
    assert FB.start_once() is False                               # 进程级一次
    assert FB.is_started() is True
    for t in threading.enumerate():
        if t.name == "fin-bootstrap":
            assert t.daemon
            t.join(3)
    assert started == ["fin-bootstrap"]
    assert FB.STATE["started"] is True


def test_fin_bootstrap_concurrent_calls_start_one_thread(reset_bootstrap, monkeypatch):
    count, lock = [], threading.Lock()

    def fake():
        with lock:
            count.append(1)

    monkeypatch.setattr(FB, "_run", fake)
    results = []

    def worker():
        results.append(FB.start_once())

    ts = [threading.Thread(target=worker) for _ in range(8)]
    for t in ts:
        t.start()
    for t in ts:
        t.join(3)
    for t in threading.enumerate():
        if t.name == "fin-bootstrap":
            t.join(3)
    assert results.count(True) == 1
    assert len(count) == 1


def test_fin_bootstrap_run_swallows_missing_script(monkeypatch, tmp_path):
    """引导脚本不存在（如本地开发布局）：应 warning 并静默返回，不建日志文件"""
    monkeypatch.setattr(FB, "__file__", str(tmp_path / "features" / "fin_bootstrap.py"))  # root → tmp_path
    assert FB._run() is None
    assert not (tmp_path / "logs_fin_bootstrap.log").exists()


def test_fin_bootstrap_run_swallows_subprocess_error(monkeypatch, tmp_path):
    """脚本存在但子进程启动失败：静默返回，不向上抛"""
    monkeypatch.setattr(FB, "__file__", str(tmp_path / "features" / "fin_bootstrap.py"))
    (tmp_path / "scripts").mkdir()
    (tmp_path / "scripts" / "build_financials.py").write_text("", encoding="utf-8")
    monkeypatch.setattr(FB.sys, "executable", str(tmp_path / "no_such_python.exe"))
    assert FB._run() is None


# ----------------------------------------------------------------------------
# scripts/prepare_db
# ----------------------------------------------------------------------------

@pytest.fixture
def prepare_db(tmp_path, monkeypatch):
    spec = importlib.util.spec_from_file_location("qi_prepare_db", APP_DIR / "scripts" / "prepare_db.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    data = tmp_path / "data"
    data.mkdir()
    monkeypatch.setattr(SDL, "resolve_db_path", lambda: data / "qi_data.db")
    monkeypatch.setenv("QI_USERS_DB", str(data / "users.db"))
    monkeypatch.delenv("QI_PERSIST", raising=False)
    monkeypatch.delenv("QI_SNAP_DIR", raising=False)
    monkeypatch.setattr(P, "MNT_WORKSPACE", tmp_path / "nope")
    P._ENSURED_PATH = None
    P._LAST_FAIL_AT = 0.0
    mod._data = data
    yield mod
    P._ENSURED_PATH = None
    P._LAST_FAIL_AT = 0.0


def _make_big_db(path: Path, rows: int = 20) -> None:
    conn = sqlite3.connect(str(path))
    conn.execute("CREATE TABLE t (id INTEGER PRIMARY KEY, blob TEXT)")
    conn.executemany("INSERT INTO t (blob) VALUES (?)", [("x" * 100_000,) for _ in range(rows)])
    conn.commit()
    conn.close()


def test_prepare_db_exits_1_when_gz_missing(prepare_db, capsys):
    data = prepare_db._data
    assert prepare_db.main(["--json"]) == 1
    captured = capsys.readouterr()
    assert "FATAL" in captured.err                                 # 明确报错到 stderr
    assert not (data / "qi_data.db").exists()                     # 不合成假数据
    report = json.loads(captured.out[captured.out.index("{"):])  # stdout: 一行人类可读 + 多行 JSON
    assert report["qi_ready"] is False and report["persist"] == "none"


def test_prepare_db_decompresses_and_returns_0(prepare_db, capsys):
    data = prepare_db._data
    seed = data.parent / "seed.db"
    _make_big_db(seed)
    with open(seed, "rb") as f_in, gzip.open(data / "qi_data_db.gz", "wb") as f_out:
        shutil.copyfileobj(f_in, f_out)

    assert prepare_db.main([]) == 0
    assert (data / "qi_data.db").stat().st_size >= P.QI_DATA_MIN_BYTES
    assert "QI_PERSIST=none" in capsys.readouterr().out           # 默认关闭快照


def test_prepare_db_check_does_not_modify(prepare_db):
    data = prepare_db._data
    assert prepare_db.main(["--check"]) == 1
    assert not (data / "qi_data.db").exists()


def test_prepare_db_final_snapshot_reason_passthrough(tmp_path, prepare_db, monkeypatch, capsys):
    """--final-snapshot --reason sigterm：reason 透传进 manifest；不带 --reason 默认仍 manual。"""
    users = prepare_db._data / "users.db"
    conn = sqlite3.connect(str(users))
    conn.execute("CREATE TABLE users (id INTEGER PRIMARY KEY, name TEXT)")
    conn.execute("INSERT INTO users (name) VALUES ('u1')")
    conn.commit()
    conn.close()
    snap_dir = tmp_path / "snap"
    monkeypatch.setenv("QI_SNAP_DIR", str(snap_dir))
    monkeypatch.setattr(P, "default_targets", lambda: {"users": users})

    assert prepare_db.main(["--final-snapshot", "--reason", "sigterm"]) == 0
    out = capsys.readouterr().out
    assert "reason=sigterm" in out
    m = P.read_manifest(snap_dir / "users.manifest.json")
    assert m is not None and m["reason"] == "sigterm" and m["tables"]["users"] == 1

    assert prepare_db.main(["--final-snapshot"]) == 0
    assert P.read_manifest(snap_dir / "users.manifest.json")["reason"] == "manual"


def test_entrypoint_supervises_sigterm_final_snapshot():
    """E7 严格项：entrypoint 作为 PID 1 监督 SIGTERM → 先末次快照（reason=sigterm）再转发；
    不再用 exec 让 streamlit 取代本进程（那样脚本线程注册不了 SIGTERM handler）。"""
    ep = APP_DIR.parent / "deploy" / "modelscope" / "entrypoint.sh"
    src = ep.read_text(encoding="utf-8")
    assert "exec streamlit run" not in src
    assert "streamlit run app.py --server.port=7860" in src
    assert "trap '_on_stop_signal SIGTERM' TERM" in src
    assert "trap '_on_stop_signal SIGINT' INT" in src
    assert '--final-snapshot --reason "$_sig"' in src
    assert "[entrypoint] 信号监督就绪 pid=$$" in src
    assert 'wait "$APP_PID"' in src
    assert "\r" not in src  # 必须 LF（镜像内 sed 兜底之外，源文件本身不应含 CR）


# ----------------------------------------------------------------------------
# scripts/probe_env
# ----------------------------------------------------------------------------

@pytest.fixture
def probe_env():
    spec = importlib.util.spec_from_file_location("qi_probe_env", APP_DIR / "scripts" / "probe_env.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_probe_env_runs_in_override_dir_without_network(probe_env, tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("QI_PROBE_DIR", str(tmp_path))
    monkeypatch.setenv("QI_PROBE_NO_NET", "1")
    t0 = time.monotonic()
    assert probe_env.main([]) == 0
    elapsed = time.monotonic() - t0
    assert elapsed < 15.0
    line = [ln for ln in capsys.readouterr().out.splitlines()
            if ln.startswith("[probe_env] ") and '"probe_version"' in ln][-1]
    result = json.loads(line[len("[probe_env] "):])
    assert result["E1"]["writable"] is True and result["E1"]["roundtrip_ok"] is True
    for key in ("hostname", "pid", "cpu_affinity", "mem_total_kb", "probe_time"):
        assert key in result["E1"]
    assert set(result["E2"]) >= {"os_replace", "flock", "fsync", "mtime"}
    assert result["E2"]["os_replace"]["ok"] is True
    assert result["E3"]["locked_or_ioerr"] in (True, False) and "writes" in result["E3"]
    assert result["E9"]["skipped"] is True
    # 落盘：E1 JSON + history.jsonl
    probe_dir = tmp_path / "qi" / "probe"
    assert (probe_dir / "history.jsonl").is_file()
    assert any(p.suffix == ".json" for p in probe_dir.glob("*.json"))


def test_probe_env_skips_without_mnt(probe_env, tmp_path, monkeypatch, capsys):
    monkeypatch.delenv("QI_PROBE_DIR", raising=False)
    monkeypatch.setattr(probe_env, "DEFAULT_BASE", str(tmp_path / "absent"))
    assert probe_env.main([]) == 0
    out = capsys.readouterr().out
    assert "skipped" in out


def test_probe_e9_no_net_short_circuits(probe_env, monkeypatch):
    monkeypatch.setenv("QI_PROBE_NO_NET", "1")
    assert probe_env.probe_e9()["skipped"] is True


def _tiny_db(path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    c = sqlite3.connect(str(path))
    c.execute("CREATE TABLE t(id INTEGER PRIMARY KEY, v REAL)")
    c.executemany("INSERT INTO t(v) VALUES (?)", [(i / 7,) for i in range(50)])
    c.commit()
    c.close()


def test_probe_e4_e5_backs_up_and_restores_tiny_db(probe_env, tmp_path):
    """E4/E5 用与 persistence.py 相同的 backup() + integrity_check：小库走通全程、源库字节不变、产物清理。"""
    data = tmp_path / "data"
    _tiny_db(data / "qi_data.db")
    before = (data / "qi_data.db").read_bytes()
    r = probe_env.probe_e4_e5(tmp_path, data_dir=data)
    q = r["results"]["qi_data.db"]
    assert q["bytes"] == len(before)
    assert isinstance(q["backup_s"], float) and q["snapshot_integrity"] == "ok"
    assert isinstance(q["restore_s"], float) and q["restore_integrity"] == "ok"
    assert q["e5_within_budget"] is True
    # users.db 不在 data_dir：登记为 source missing，不影响其它库
    assert r["results"]["users.db"]["skipped"] == "source missing"
    assert (data / "qi_data.db").read_bytes() == before
    assert not (tmp_path / "qi" / "probe" / "e4_e5").exists()


def test_probe_e4_e5_writes_into_caller_dict(probe_env, tmp_path):
    """结果边测边写进调用方传入的 out：main() 的守护线程超时被丢弃时，已完成的步骤仍可见。"""
    data = tmp_path / "data"
    _tiny_db(data / "qi_data.db")
    out: dict = {}
    r = probe_env.probe_e4_e5(tmp_path, data_dir=data, out=out)
    assert r is out and "qi_data.db" in out["results"]


def test_probe_e4_e5_corrupt_source_is_reported_not_raised(probe_env, tmp_path):
    """源文件不是 SQLite：item 先登记再累加——问题留在结果里而不是抛出，也不影响另一个库。"""
    data = tmp_path / "data"
    _tiny_db(data / "users.db")
    payload = b"not a sqlite file at all" * 64
    (data / "qi_data.db").write_bytes(payload)
    r = probe_env.probe_e4_e5(tmp_path, data_dir=data)
    bad = r["results"]["qi_data.db"]
    assert bad["source"].endswith("qi_data.db") and bad["bytes"] == len(payload)
    assert ("error" in bad) or (bad.get("snapshot_integrity", "ok") != "ok")
    assert r["results"]["users.db"]["snapshot_integrity"] == "ok"


def test_probe_main_bounds_e4_e5_with_budget(probe_env, tmp_path, monkeypatch, capsys):
    """E4/E5 慢于预算：main() 记 timeout_s 后照常输出其余结果（entrypoint 对探针整体 timeout 30s）。"""
    monkeypatch.setenv("QI_PROBE_DIR", str(tmp_path))
    monkeypatch.setenv("QI_PROBE_NO_NET", "1")
    monkeypatch.setattr(probe_env, "E45_BUDGET_S", 0.2)

    def _slow(base):
        # E3 自身要跑约 3s（WAL 写入采样），E4/E5 与之并发；睡 10s 保证 join 时仍存活
        time.sleep(10.0)
        return {"late": True}

    monkeypatch.setattr(probe_env, "probe_e4_e5", _slow)
    assert probe_env.main([]) == 0
    line = [ln for ln in capsys.readouterr().out.splitlines()
            if ln.startswith("[probe_env] ") and '"probe_version"' in ln][-1]
    result = json.loads(line[len("[probe_env] "):])
    # 预算 0.2s < 线程 3s：只留 timeout_s 标记，不等线程结束（E1–E3/E9 照常完整）
    assert result["E4_E5"] == {"timeout_s": 0.2}
    assert result["E1"]["writable"] is True and result["E9"]["skipped"] is True
    assert set(result["E2"]) >= {"os_replace", "flock", "fsync", "mtime"}
