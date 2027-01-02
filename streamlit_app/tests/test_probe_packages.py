# -*- coding: utf-8 -*-
"""scripts/probe_env 包版本回报（QI-DL-006 / 017）。

镜像内 pandas / numpy / pyarrow / streamlit 的精确版本由探针随首次重建回报，
不再手查构建日志；拿到后据此钉版。本文件单独于 test_db_foundation.py，避免与其并发改动冲突。
"""
import importlib.util
import json
import sys
from pathlib import Path

import pytest

APP_DIR = Path(__file__).resolve().parent.parent
if str(APP_DIR) not in sys.path:
    sys.path.insert(0, str(APP_DIR))


@pytest.fixture
def probe_env():
    spec = importlib.util.spec_from_file_location("qi_probe_env_pkgs", APP_DIR / "scripts" / "probe_env.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_requirement_names_parses_real_requirements(probe_env):
    names = probe_env.requirement_names()
    # 真实 requirements.txt：21 个直接依赖（QI-DL-017 钉版后 pyarrow 升为直接依赖；QI-DL-032 加 sqlalchemy；
    # 容器内 PG 支持加 psycopg[binary]；QI-DL-036 DataAgent SQL 护栏加 sqlglot），注释行与版本约束都被剥掉
    assert len(names) == 21 and len(set(names)) == 21
    for must in ("pandas", "numpy", "pyarrow", "streamlit", "sqlalchemy", "psycopg", "sqlglot",
                 "scikit-learn", "python-docx"):
        assert must in names


def test_requirement_names_strips_constraints_extras_comments(probe_env, tmp_path):
    req = tmp_path / "requirements.txt"
    req.write_text(
        "# 注释\n"
        "\n"
        "pandas>=2.0.0        # 行尾注释\n"
        "psycopg[binary,pool]==3.1\n"
        "-e .\n"
        "-r other.txt\n"
        "--index-url https://pypi.tuna.tsinghua.edu.cn/simple\n"
        "git+https://github.com/x/y.git#egg=y\n"
        "numpy\n",
        encoding="utf-8")
    assert probe_env.requirement_names(req) == ["pandas", "psycopg", "numpy"]


def test_requirement_names_missing_file_gives_empty(probe_env, tmp_path):
    assert probe_env.requirement_names(tmp_path / "nope.txt") == []


def test_package_versions_reads_installed_metadata_without_import(probe_env, monkeypatch):
    """只读 dist 元数据：不 import 被查询的包；未安装的包为 None 而不是抛错。"""
    import importlib
    real_import = importlib.import_module

    def _guard(name, package=None):
        assert name not in ("pandas", "numpy", "pyarrow", "streamlit"), "探针不得 import 数据契约包"
        return real_import(name, package)

    monkeypatch.setattr(importlib, "import_module", _guard)
    out = probe_env.package_versions()
    assert out["requirements"] and out["requirements"].endswith("requirements.txt")
    pk = out["packages"]
    # 直接依赖 + 契约相关传递依赖都在清单里，顺序：requirements 顺序在前，extras 在后
    for must in ("pandas", "numpy", "streamlit", "pyarrow", "scipy", "tzdata"):
        assert must in pk
    assert list(pk)[-2:] == ["scipy", "tzdata"]
    # pyarrow 已钉版为直接依赖（QI-DL-017）：由 requirements 段回报，不再是 extras
    assert "pyarrow" in probe_env.requirement_names()
    # 本 venv 装了 pandas / numpy / pyarrow / streamlit / sqlalchemy：版本串非空且形如 x.y.z
    for name in ("pandas", "numpy", "pyarrow", "streamlit", "sqlalchemy"):
        assert isinstance(pk[name], str) and pk[name].count(".") >= 1, (name, pk[name])


def test_package_versions_falls_back_when_requirements_missing(probe_env, tmp_path):
    out = probe_env.package_versions(tmp_path / "nope.txt")
    assert out["requirements"] is None
    assert set(probe_env.FALLBACK_REQUIREMENTS) <= set(out["packages"])
    assert probe_env._dist_version("no-such-dist-qi-000") is None


def test_qi_flags_whitelist_only(probe_env, monkeypatch):
    """只回报白名单内的 QI_* 键：白名单外的变量（如可能的密钥类 QI_XXX_KEY）绝不出现。"""
    monkeypatch.setenv("QI_PERSIST", "snapshot")
    monkeypatch.setenv("QI_SOME_SECRET_KEY", "should-not-leak")
    monkeypatch.delenv("QI_SNAP_DIR", raising=False)
    flags = probe_env.qi_flags()
    assert flags.get("QI_PERSIST") == "snapshot"
    assert "QI_SOME_SECRET_KEY" not in flags and "QI_SNAP_DIR" not in flags


def test_probe_output_carries_env_block_without_mnt(probe_env, tmp_path, monkeypatch, capsys):
    """本地 / 无持久卷也必须回报包版本（首次重建的容器日志是唯一取数口）。"""
    monkeypatch.delenv("QI_PROBE_DIR", raising=False)
    monkeypatch.setattr(probe_env, "DEFAULT_BASE", str(tmp_path / "absent"))
    assert probe_env.main([]) == 0
    line = [ln for ln in capsys.readouterr().out.splitlines()
            if ln.startswith("[probe_env] ") and '"probe_version"' in ln][-1]
    result = json.loads(line[len("[probe_env] "):])
    assert result["probe_version"] == probe_env.PROBE_VERSION == 6
    # QI_* 运行开关白名单回报：证明 Studio 平台变量真的进了容器（只回报白名单内的键）
    assert isinstance(result["env"]["flags"], dict)
    assert set(result["env"]["flags"]) <= set(probe_env.QI_FLAG_KEYS)
    # QI-DL-042：密钥只回报存在性 bool，绝不回报值
    assert isinstance(result["env"]["secrets_present"], dict)
    assert all(isinstance(v, bool) for v in result["env"]["secrets_present"].values())
    assert result["skipped"]
    env = result["env"]
    assert env["packages"]["pandas"] and env["packages"]["pyarrow"]
    for key in ("platform", "machine", "sqlite_version", "python"):
        assert key in result
