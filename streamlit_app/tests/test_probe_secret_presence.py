# -*- coding: utf-8 -*-
"""QI-DL-042：probe_env 密钥存在性自检（只回报 bool，绝不泄漏值）。"""
from __future__ import annotations

import importlib.util
import json
from pathlib import Path

APP_DIR = Path(__file__).resolve().parent.parent


def _load():
    spec = importlib.util.spec_from_file_location("qi_probe_env_secret", APP_DIR / "scripts" / "probe_env.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_secret_presence_is_bool_only_and_never_leaks_value(monkeypatch):
    mod = _load()
    monkeypatch.setenv("LONGCAT_API_KEY", "super-secret-value-xyz")
    monkeypatch.delenv("QWEN_API_KEY", raising=False)
    pres = mod.secret_env_presence()
    assert pres["LONGCAT_API_KEY"] is True
    assert pres["QWEN_API_KEY"] is False
    assert "QI_PG_DSN" in pres
    assert all(isinstance(v, bool) for v in pres.values())
    assert "super-secret-value-xyz" not in json.dumps(pres)
    assert "LONGCAT_API_KEY" not in mod.QI_FLAG_KEYS  # 密钥类不得进明文 flags 白名单
    assert mod.PROBE_VERSION == 6


def test_main_reports_secrets_present_in_skipped_path(tmp_path, monkeypatch, capsys):
    mod = _load()
    monkeypatch.setattr(mod, "DEFAULT_BASE", str(tmp_path / "absent"))
    monkeypatch.setenv("LONGCAT_API_KEY", "another-secret-value")
    assert mod.main([]) == 0
    out = capsys.readouterr().out
    line = [ln for ln in out.splitlines() if ln.startswith("[probe_env] ") and '"probe_version"' in ln][-1]
    data = json.loads(line[len("[probe_env] "):])
    assert data["probe_version"] == 6
    assert data["env"]["secrets_present"]["LONGCAT_API_KEY"] is True
    assert "another-secret-value" not in out
