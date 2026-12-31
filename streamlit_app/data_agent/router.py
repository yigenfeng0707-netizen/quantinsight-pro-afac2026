# -*- coding: utf-8 -*-
"""DataAgent 混合路由器：口径卡命中 → 确定性直答；未命中 → LLM。"""

import re
from semantic.metrics.cards import METRIC_CARDS


def _normalize(text):
    """Type-safe normalization. Returns empty string for None/non-str."""
    if not text or not isinstance(text, str):
        return ""
    return re.sub(r"[\\s\\u3000]+", "", text.lower())


def match_metric_card(question):
    """尝试将问题匹配到口径卡。返回 (card, confidence) 或 (None, 0)。"""
    q = _normalize(question)
    best_card = None
    best_score = 0

    for card in METRIC_CARDS.values():
        if card["status"] != "active":
            continue
        score = 0
        for syn in card["synonyms"]:
            syn_n = _normalize(syn)
            if syn_n in q:
                score += len(syn_n) * 2
            elif syn_n.lower() in q:
                score += len(syn_n)
        if score > best_score:
            best_score = score
            best_card = card

    if best_score >= 4:
        return best_card, best_score
    return None, 0


def build_deterministic_answer(card, question):
    """基于口径卡构建确定性回答。"""
    metric_key = card["metric_key"]
    name = card["name"]
    display = card["display_value"]
    definition = card["definition"]
    boundary = card["answer_boundary"]
    version = card["version"]
    owner = card["owner"]
    condition = card["condition"]

    answer = f"**{name}** = {display}\n\n"
    answer += f"**定义**：{definition}\n\n"
    answer += f"**口径条件**：{condition}\n"

    # 添加各条件下的值
    if "values" in card and isinstance(card["values"], dict):
        answer += "\n**各条件数值**：\n"
        for cond, val in card["values"].items():
            answer += f"  - {cond}: {val}\n"

    answer += f"\n**口径边界**：{boundary}\n"
    answer += f"\n---\n*口径卡版本：{version} ｜ Owner：{owner} ｜ 来源：内部基准评测（可复现）*"

    if card.get("caveats"):
        for c in card["caveats"]:
            answer += f"\n\n> ⚠️ {c}"

    return answer


def route_question(question):
    """主路由入口：判断走确定性直答还是 LLM。"""
    card, confidence = match_metric_card(question)
    if card:
        answer = build_deterministic_answer(card, question)
        return {
            "route": "deterministic",
            "metric_key": card["metric_key"],
            "confidence": confidence,
            "answer": answer,
        }
    return {
        "route": "llm",
        "metric_key": None,
        "confidence": 0,
        "answer": None,
    }
