# -*- coding: utf-8 -*-
"""QI-DL-042 环境变量 LLM 备选链单测：LONGCAT(amd) → SENSENOVA(商汤) → SCNET(超算) → …"""
from __future__ import annotations

from ai.llm_env_config import ENV_PROVIDERS, pick_env_llm_config

FULL_ENV = {
    "LONGCAT_API_KEY": "k-longcat",
    "LONGCAT_MODEL": "GLM-5.3-Flash",
    "LONGCAT_BASE_URL": "https://developer.amd.com.cn/radeon/api/v1/chat/completions",
    "SENSENOVA_API_KEY": "k-sense",
    "SENSENOVA_MODEL": "sensenova-6.9-flash",
    "SCNET_API_KEY": "k-scnet",
    "QWEN_API_KEY": "k-qwen",
    "QWEN_WORKSPACE_ID": "ws-1",
    "STEPFUN_API_KEY": "k-step",
    "DEEPSEEK_API_KEY": "k-deep",
    "MINIMAX_API_KEY": "k-mini",
    "GLM_API_KEY": "k-glm",
}


def test_provider_order_primary_amd_then_backups():
    prefixes = [p for p, _, _, _ in ENV_PROVIDERS]
    assert prefixes[:3] == ["LONGCAT", "SENSENOVA", "SCNET"]
    assert prefixes[3:] == ["QWEN", "STEPFUN", "DEEPSEEK", "MINIMAX", "GLM"]


def test_priority_longcat_wins_when_all_keys_set():
    cfg = pick_env_llm_config(FULL_ENV)
    assert cfg["provider"] == "longcat"
    assert cfg["api_key"] == "k-longcat"
    assert cfg["model"] == "GLM-5.3-Flash"
    assert cfg["base_url"] == "https://developer.amd.com.cn/radeon/api/v1/chat/completions"
    assert cfg["workspace_id"] is None


def test_skip_longcat_switches_to_sensenova():
    cfg = pick_env_llm_config(FULL_ENV, skip={"LONGCAT"})
    assert cfg["provider"] == "sensenova"
    assert cfg["api_key"] == "k-sense"
    assert cfg["model"] == "sensenova-6.9-flash"
    assert cfg["base_url"] == "https://token.sensenova.cn/v1/chat/completions"


def test_skip_first_two_switches_to_scnet():
    cfg = pick_env_llm_config(FULL_ENV, skip={"LONGCAT", "SENSENOVA"})
    assert cfg["provider"] == "scnet"
    assert cfg["api_key"] == "k-scnet"
    assert cfg["model"] == "GLM-5.3-Flash-Event"
    assert cfg["base_url"] == "https://api.scnet.cn/api/llm/v1/chat/completions"


def test_skip_three_switches_to_qwen_with_workspace():
    cfg = pick_env_llm_config(FULL_ENV, skip={"longcat", "SENSENOVA", "ScNet"})
    assert cfg["provider"] == "qwen"
    assert cfg["api_key"] == "k-qwen"
    assert cfg["workspace_id"] == "ws-1"


def test_sensenova_scnet_defaults_and_overrides():
    env = {"SENSENOVA_API_KEY": "s", "SCNET_API_KEY": "c"}
    s = pick_env_llm_config(env)
    assert s["provider"] == "sensenova" and s["model"] == "sensenova-6.7-flash-lite"
    c = pick_env_llm_config(env, skip={"SENSENOVA"})
    assert c["provider"] == "scnet" and c["model"] == "GLM-5.3-Flash-Event"


def test_blank_key_is_ignored_and_empty_env_returns_none():
    cfg = pick_env_llm_config({"LONGCAT_API_KEY": "   ", "SENSENOVA_API_KEY": "ok"})
    assert cfg["provider"] == "sensenova"
    assert pick_env_llm_config({}) is None
