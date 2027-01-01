# -*- coding: utf-8 -*-
"""环境变量 LLM 配置链（QI-DL-042 多 provider 备选：LONGCAT(amd) → SENSENOVA(商汤) → SCNET(国家超算) → …）。

纯函数、无 Streamlit 依赖：供 ``app.get_llm_config`` 与 ``features.report_generator._get_llm_config`` 共用。
生产凭据经魔搭 Studio Secrets 以环境变量注入容器（``LONGCAT_API_KEY`` / ``SENSENOVA_API_KEY`` / ``SCNET_API_KEY``
等），不再依赖公开仓库里的 ``.streamlit/secrets.toml``。

优先级：主用 amd（LONGCAT，GLM-5.3-Flash）→ 备选 1 商汤（SENSENOVA）→ 备选 2 国家超算（SCNET）→
历史环境变量通道（QWEN / STEPFUN / DEEPSEEK / MINIMAX / GLM）。
调用方可用 ``skip`` 跳过已失败/已尝试的 provider（键名为大写前缀，如 ``{"LONGCAT"}``）。
"""
from __future__ import annotations

import os
from typing import Any, Dict, Iterable, Mapping, Optional

# (环境变量前缀, provider 标识, 默认模型, 默认 base_url)
ENV_PROVIDERS = (
    ("LONGCAT", "longcat", "LongCat-2.5", "https://api.longcat.chat/openai/v1/chat/completions"),
    ("SENSENOVA", "sensenova", "sensenova-6.7-flash-lite", "https://token.sensenova.cn/v1/chat/completions"),
    ("SCNET", "scnet", "GLM-5.3-Flash-Event", "https://api.scnet.cn/api/llm/v1/chat/completions"),
    ("QWEN", "qwen", "qwen3.6-plus",
     "https://token-plan.cn-beijing.maas.aliyuncs.com/compatible-mode/v1/chat/completions"),
    ("STEPFUN", "stepfun", "step-3.7-flash", "https://api.stepfun.com/v1/chat/completions"),
    ("DEEPSEEK", "deepseek", "deepseek-chat", "https://api.deepseek.com/chat/completions"),
    ("MINIMAX", "minimax", "MiniMax-M3", "https://api.minimaxi.com/v1/chat/completions"),
    ("GLM", "glm", "glm-4-plus", "https://open.bigmodel.cn/api/paas/v4/chat/completions"),
)


def pick_env_llm_config(environ: Optional[Mapping[str, str]] = None, *,
                        skip: Iterable[str] = ()) -> Optional[Dict[str, Any]]:
    """按 ``ENV_PROVIDERS`` 顺序取第一个「有非空 API_KEY 且未被 skip」的 provider 配置。"""
    env = os.environ if environ is None else environ
    skipped = {str(s).upper() for s in (skip or ())}
    for prefix, provider, default_model, default_url in ENV_PROVIDERS:
        if prefix in skipped:
            continue
        key = (env.get(f"{prefix}_API_KEY") or "").strip()
        if not key:
            continue
        cfg: Dict[str, Any] = {
            "provider": provider,
            "api_key": key,
            "model": env.get(f"{prefix}_MODEL", default_model),
            "base_url": env.get(f"{prefix}_BASE_URL", default_url),
            "workspace_id": None,
        }
        if prefix == "QWEN":
            cfg["workspace_id"] = env.get("QWEN_WORKSPACE_ID")
        return cfg
    return None


__all__ = ["ENV_PROVIDERS", "pick_env_llm_config"]
