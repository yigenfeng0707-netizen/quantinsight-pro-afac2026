# -*- coding: utf-8 -*-
"""QI-DL-053 线上容器内 PG 切换开关：工作流静态接线 + entrypoint 只读 DSN + 探针密钥存在性（不联网、不启动 PG）。"""
from __future__ import annotations

import importlib.util
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
WORKFLOW = REPO_ROOT / ".github" / "workflows" / "studio-pg-switch.yml"
ENTRYPOINT = REPO_ROOT / "deploy" / "modelscope" / "entrypoint.sh"
PROBE = REPO_ROOT / "streamlit_app" / "scripts" / "probe_env.py"


def _text(p: Path) -> str:
    return p.read_text(encoding="utf-8")


def _load_probe():
    spec = importlib.util.spec_from_file_location("probe_env_under_test_053", PROBE)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_entrypoint_exports_pg_ro_dsn_inside_pg_gate():
    """QI-DL-036 层 2：PG 后端必须显式 QI_PG_RO_DSN（qi_dataagent_ro），由 entrypoint 在 PG 分支导出。"""
    text = _text(ENTRYPOINT)
    gate = text.split('if [ "${QI_DB_BACKEND:-sqlite}" = "postgres" ]; then', 1)[1].split("\nfi\n", 1)[0]
    assert 'export QI_PG_DSN="postgresql://qi_app:${QI_APP_PW}@127.0.0.1:${QI_PG_PORT:-5432}/${QI_PG_DB:-qi}"' in gate
    assert ('export QI_PG_RO_DSN="postgresql://qi_dataagent_ro:${QI_RO_PW}'
            '@127.0.0.1:${QI_PG_PORT:-5432}/${QI_PG_DB:-qi}"') in gate
    # 顺序：先导出两个 DSN，再启动 pg_bootstrap（--start 内部读 QI_PG_*_PW，sql_runner/readiness 读 DSN）
    assert gate.index("QI_PG_RO_DSN") < gate.index("scripts/pg_bootstrap.py --start")
    # 只读 DSN 不得出现在默认 sqlite 路径之外被导出：整个脚本仅此一处 export
    assert text.count("export QI_PG_RO_DSN=") == 1


def test_switch_workflow_contract_static():
    """工作流契约：三种 action / 仓库守卫 / 同部署并发组 / 密钥只生成不覆盖不打印 / 变量切换 / 重建验收。"""
    wf = _text(WORKFLOW)
    assert "workflow_dispatch:" in wf
    for act in ("status", "enable", "disable"):
        assert f"- {act}" in wf
    assert "if: github.repository == 'yigenfeng0707-netizen/quantinsight-pro-afac2026'" in wf
    # 与部署工作流同并发组且不取消：切换与重建串行
    assert "group: modelscope-deploy" in wf and "cancel-in-progress: false" in wf
    # 端点
    assert "modelscope.cn/openapi/v1/studios/$MS_OWNER/$MS_REPO/secrets" in wf
    assert "modelscope.cn/openapi/v1/studios/$MS_OWNER/$MS_REPO/variables" in wf
    assert "/deploy" in wf and "logs/$lt" in wf
    # 4 个角色口令：仅 enable 步骤生成；openssl rand -hex 16（无管道，避免 pipefail 下 SIGPIPE）
    assert "if: inputs.action == 'enable'" in wf
    for key in ("QI_PG_ADMIN_PW", "QI_APP_PW", "QI_ETL_PW", "QI_RO_PW"):
        assert key in wf
    assert "val=$(openssl rand -hex 16)" in wf
    assert "keep existing secret: $key (never overwritten)" in wf
    # 绝不打印口令 / 不开启 shell 跟踪 / 不把值写入日志
    assert 'echo "$val"' not in wf and "echo $val" not in wf
    assert not any(ln.strip() == "set -x" for ln in wf.splitlines())  # 不得开启 shell 跟踪（注释里提到不算）
    assert "value hidden" in wf
    # 变量值（QI-DL-037 起同时管审计 sink）：enable→postgres+pg，disable→sqlite+sqlite
    assert 'pairs="QI_DB_BACKEND=postgres QI_AUDIT_SINK=pg"' in wf
    assert 'pairs="QI_DB_BACKEND=sqlite QI_AUDIT_SINK=sqlite"' in wf
    assert 'flags.get("QI_AUDIT_SINK") != "pg"' in wf
    assert "QI_AUDIT_SINK still 'pg'" in wf
    assert "QI_DB_BACKEND" in wf and "QI_AUDIT_SINK" in wf
    # 构建状态失败态与部署工作流同口径；验收含 health + 首页 + 当前 boot 段日志判定
    for st in ("Running", "BuildFailed", "BuildError"):
        assert st in wf
    assert "/_stcore/health" in wf and "Mozilla/5.0" in wf
    assert "start done backend=postgres" in wf
    assert "首次迁移完成" in wf and "快照还原核对通过" in wf
    assert 'rfind("[entrypoint] host=")' in wf
    # 容器日志行带平台前缀（"[2027-01-02 14:52:13] [/bin/sh]: [pg] …"），必须正则匹配而非行首 startswith
    # （2027-01-02 合并后对照运行实测：startswith 过滤会漏掉 [pg]/[probe_env] 行 → 已改为正则并在此锁定）
    assert 're.compile(r"\\[probe_env\\] (\\{.*\\})\\s*$")' in wf
    assert 're.compile(r"\\[shadow\\] (\\{.*\\})\\s*$")' in wf
    assert 're.compile(r"\\[mon\\] (\\{.*\\})\\s*$")' in wf
    assert 're.search(r"\\[(pg|entrypoint|prepare_db|shadow|mon)\\]", ln)' in wf
    assert 'ln.startswith("[pg]")' not in wf
    assert 'ln.startswith("[probe_env] ' not in wf
    # 线上影子比对（QI-DL-052）只告警不阻断；运行监控（DoD 7）RSS 超预算判失败
    assert '[shadow] ok=false' in wf
    # 后台影子比对 ~70s：验收抓日志前轮询等待 [shadow] 行（最多 6×10s）
    assert "[shadow] not in logs yet (poll $i/6)" in wf
    assert "if grep -q '\\[shadow\\]' /tmp/mslogs/run.json" in wf
    assert '[mon] container rss peak' in wf and 'exceeds budget' in wf
    assert '[mon] sample not found' in wf
    assert 'rss0.get("within_budget") is False' in wf
    # status 只读：密钥配置/改变量/重建/验收步骤都不得在 status 下执行
    assert wf.count("if: inputs.action != 'status'") == 4
    assert "MS_TOKEN: ${{ secrets.MODELSCOPE_API_KEY }}" in wf


def test_entrypoint_runs_shadow_diff_and_monitor_only_in_pg_gate():
    """QI-DL-052 / DoD 7：entrypoint 在 PG 分支启动影子比对与 [mon] 监控，SQLite 默认路径零变化。"""
    text = _text(ENTRYPOINT)
    gate = text.split('if [ "${QI_DB_BACKEND:-sqlite}" = "postgres" ]; then', 1)[1].split("\nfi\n", 1)[0]
    # 影子比对：PG 启动/还原之后、pg_bootstrap --watch 之前（静止状态）；整个脚本仅此一处；后台执行不阻塞启动
    assert "scripts/pg_shadow_diff.py" in gate
    assert gate.index("scripts/pg_bootstrap.py --start") < gate.index("scripts/pg_shadow_diff.py") < gate.index("scripts/pg_bootstrap.py --watch")
    assert text.count("scripts/pg_shadow_diff.py") == 1
    assert '( "$PY" scripts/pg_shadow_diff.py' in gate
    assert [ln for ln in gate.splitlines() if "scripts/pg_shadow_diff.py" in ln][0].rstrip().endswith(") &")
    # 监控：streamlit 启动后（拿到 APP_PID）在 PG 模式后台启动；仅一处启动、两处终止（信号/意外退出）
    assert text.count("scripts/pg_monitor.py --watch --app-pid \"$APP_PID\"") == 1
    assert text.index("streamlit run app.py") < text.index("scripts/pg_monitor.py --watch")
    assert 'MON_PID=""' in text and text.count('kill -TERM "$MON_PID"') == 2
    # 监控与影子比对都不得出现在默认 sqlite 路径（PG_MODE=0 时）
    assert text.count('if [ "$PG_MODE" = "1" ]; then') >= 4


def test_probe_reports_pg_secret_presence_bool_only():
    """探针 v7：回报 QI_PG_*_PW / QI_PG_RO_DSN 是否存在（bool），密钥类不进明文 flags。"""
    mod = _load_probe()
    assert mod.PROBE_VERSION == 7
    for k in ("QI_PG_ADMIN_PW", "QI_APP_PW", "QI_ETL_PW", "QI_RO_PW", "QI_PG_RO_DSN", "QI_PG_DSN"):
        assert k in mod.SECRET_ENV_KEYS
        assert k not in mod.QI_FLAG_KEYS
    assert "QI_DB_BACKEND" in mod.QI_FLAG_KEYS  # 明文开关：证明 Studio 变量注入（值为 postgres/sqlite，非密钥）


def test_probe_pg_secret_presence_never_leaks_value(monkeypatch):
    mod = _load_probe()
    monkeypatch.setenv("QI_RO_PW", "ro-secret-value-abc")
    monkeypatch.delenv("QI_APP_PW", raising=False)
    pres = mod.secret_env_presence()
    assert pres["QI_RO_PW"] is True and pres["QI_APP_PW"] is False
    assert all(isinstance(v, bool) for v in pres.values())
    assert "ro-secret-value-abc" not in repr(pres)
