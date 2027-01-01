# -*- coding: utf-8 -*-
"""QI-DL-042 部署策略守卫：LLM 密钥不得再写入魔搭公开仓库 payload（secrets.toml）；
Studio Secrets 由 OpenAPI /secrets 管理，部署工作流只检查存在性、绝不写入/覆盖。"""
from __future__ import annotations

from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
DEPLOY = ROOT / ".github" / "workflows" / "deploy-modelscope.yml"
APP = ROOT / "streamlit_app" / "app.py"
REPORT = ROOT / "streamlit_app" / "features" / "report_generator.py"
POLICY = ROOT / "streamlit_app" / "ai" / "llm_env_config.py"


def test_deploy_workflow_does_not_write_secrets_toml_into_payload():
    text = DEPLOY.read_text(encoding="utf-8")
    # 不允许任何把内容重定向写入 studio/.streamlit/secrets.toml 的命令
    assert "> studio/.streamlit/secrets.toml" not in text
    assert "studio/.streamlit/secrets.toml" not in "\n".join(
        ln for ln in text.splitlines() if not ln.lstrip().startswith("#") and "exclude" not in ln
    ).replace("--exclude='.streamlit/secrets.toml'", "")
    # 必须保留 payload 排除规则
    assert "--exclude='.streamlit/secrets.toml'" in text


def test_deploy_workflow_checks_studio_secrets_without_overwriting():
    text = DEPLOY.read_text(encoding="utf-8")
    assert "Ensure Studio secrets present (never overwrite)" in text
    start = text.index("Ensure Studio secrets present (never overwrite)")
    end = text.index("Trigger deploy (push alone does NOT rebuild)", start)
    section = text[start:end]
    assert "/secrets" in section
    # 只检查、不写入：不得出现 PUT/POST 调用来改写 Studio Secrets
    assert "-X PUT" not in section
    assert "-X POST" not in section
    for k in ("LONGCAT_API_KEY", "LONGCAT_MODEL", "LONGCAT_BASE_URL",
              "SENSENOVA_API_KEY", "SCNET_API_KEY"):
        assert k in section, k


def test_app_and_report_use_env_chain_with_failover():
    app = APP.read_text(encoding="utf-8")
    assert "def get_llm_config(exclude=None):" in app
    assert "pick_env_llm_config(skip=_failed_providers)" in app
    # 同一问题内自动切换备选（最多 3 个）
    assert "next_cfg = get_llm_config(exclude=tried)" in app
    assert "return ai_qa_real(question, next_cfg, timeout=timeout, history=history, _tried=tried)" in app
    assert "config.get('provider') == 'scnet'" in app
    report = REPORT.read_text(encoding="utf-8")
    assert "from ai.llm_env_config import pick_env_llm_config" in report


def test_env_chain_priority_defines_primary_and_backups():
    src = POLICY.read_text(encoding="utf-8")
    order = ["LONGCAT", "SENSENOVA", "SCNET"]
    positions = [src.index(f'("{p}",') for p in order]
    assert positions == sorted(positions)
