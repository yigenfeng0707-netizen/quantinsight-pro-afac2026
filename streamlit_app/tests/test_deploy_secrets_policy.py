# -*- coding: utf-8 -*-
"""QI-DL-042 部署策略守卫：LLM 密钥不得再写入魔搭公开仓库 payload（secrets.toml），
必须经 OpenAPI /secrets 同步（Studio Secrets → 容器环境变量）。"""
from __future__ import annotations

from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
DEPLOY = ROOT / ".github" / "workflows" / "deploy-modelscope.yml"


def test_deploy_workflow_does_not_write_secrets_toml_into_payload():
    text = DEPLOY.read_text(encoding="utf-8")
    # 不允许任何把内容重定向写入 studio/.streamlit/secrets.toml 的命令
    assert "> studio/.streamlit/secrets.toml" not in text
    assert "studio/.streamlit/secrets.toml" not in "\n".join(
        ln for ln in text.splitlines() if not ln.lstrip().startswith("#") and "exclude" not in ln
    ).replace("--exclude='.streamlit/secrets.toml'", "")
    # 必须保留 payload 排除规则，且新增 /secrets 同步步骤
    assert "--exclude='.streamlit/secrets.toml'" in text
    assert "Sync Studio secrets" in text
    assert "/secrets" in text
    for k in ("LONGCAT_API_KEY", "LONGCAT_MODEL", "LONGCAT_BASE_URL"):
        assert k in text


def test_app_reads_longcat_from_env_fallback():
    app = (ROOT / "streamlit_app" / "app.py").read_text(encoding="utf-8")
    assert "os.environ.get('LONGCAT_API_KEY')" in app
    assert "os.environ.get('LONGCAT_MODEL', 'LongCat-2.5')" in app
    assert "os.environ.get('LONGCAT_BASE_URL'" in app
