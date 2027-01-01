# -*- coding: utf-8 -*-
"""QI-DL-040：_call_llm 的 max_tokens 选择（推理模型 3000 / 普通模型 1500）。"""
from __future__ import annotations


def _fake_post_factory(captured: list, content: str = "ok"):
    class _Resp:
        status_code = 200

        def raise_for_status(self):
            return None

        def json(self):
            return {"choices": [{"message": {"content": content}}]}

    def _post(url, headers=None, json=None, timeout=None):
        captured.append(json)
        return _Resp()

    return _post


def test_call_llm_max_tokens_reasoning_models(monkeypatch):
    import requests

    from ai.sub_agents import _call_llm

    captured: list = []
    monkeypatch.setattr(requests, "post", _fake_post_factory(captured))
    msgs = [{"role": "user", "content": "hi"}]

    for model in ("sensenova-6.9-flash", "GLM-5.3-Flash", "deepseek-v4-pro", "deepseek-r1"):
        _call_llm(msgs, {"api_key": "x", "model": model, "base_url": "http://x", "provider": "p"})
        assert captured[-1]["max_tokens"] == 3000, model

    for model in ("deepseek-chat", "sensenova-6.7-flash-lite"):
        _call_llm(msgs, {"api_key": "x", "model": model, "base_url": "http://x", "provider": "p"})
        # deepseek-chat 为普通模型；sensenova 前缀仍按推理模型给高上限
        if "sensenova" in model:
            assert captured[-1]["max_tokens"] == 3000
        else:
            assert captured[-1]["max_tokens"] == 1500
