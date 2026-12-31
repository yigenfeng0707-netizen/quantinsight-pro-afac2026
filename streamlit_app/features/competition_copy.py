# -*- coding: utf-8 -*-
"""OPC 超级个体创新创业大赛 — 统一品牌文案与页面副标题（2026-12-30 OPC 版）。"""

import os
_env_tag = os.environ.get("QI_COMPETITION", "opc")  # opc | legacy

if _env_tag == "legacy":
    COMPETITION_SHORT = "第七届长三角金融科技创新与应用大赛"
    PROJECT_ID = "科技企业报名 · 智能投研、智能投顾、量化投资"
    TEAM = "冯亦根（项目负责人 · 核心成员 1 人）"
    HERO_TITLE = "QuantInsight Pro"
    HERO_TAGLINE = "AI 驱动的另类数据量化投研 Demo · 多源数据 · SHAP 可解释 · 智能问答"
else:
    COMPETITION_SHORT = "OPC 超级个体创新创业大赛"
    PROJECT_ID = "AI 软件创新与应用服务赛道"
    TEAM = "冯亦根（超级个体 · 核心成员 1 人）"
    HERO_TITLE = "金融量化洞见 QuantInsight Pro"
    HERO_TAGLINE = "让 AI 可解释，让投资更可信 · 检索增强 + 确定性计算 + 引用过滤"

COMPETITION_INFO = (
    f"**大赛**：{COMPETITION_SHORT}\n\n"
    f"**赛道**：{PROJECT_ID}\n\n"
    f"**参赛人**：{TEAM}\n\n"
    f"**核心成果**：幻觉率 29.14% → 0（504 题主集，消融三档 S0/S1/S3，附可复现脚本）"
)

HERO_SUBTITLE = f"{COMPETITION_SHORT} · {PROJECT_ID}"

SIDEBAR_BRAND_HTML = (
    '<div class="qi-sidebar-brand" style="padding:12px 10px; margin:-0.25rem -0.25rem 10px -0.25rem;'
    'background:linear-gradient(145deg,#071525 0%,#123a5c 48%,#0a2840 100%);'
    'border-radius:12px;border:1px solid rgba(0,212,255,0.38);'
    'box-shadow:0 6px 20px rgba(0,212,255,0.14),inset 0 1px 0 rgba(255,255,255,0.06);">'
    '<div style="line-height:1.15;margin-bottom:8px;">'
    '<span class="qi-brand-title-main" style="font-size:1.32rem;font-weight:800;letter-spacing:-0.02em;'
    'background:linear-gradient(92deg,#00D4FF 0%,#4DE8FF 42%,#D4AF37 88%);'
    '-webkit-background-clip:text;-webkit-text-fill-color:transparent;background-clip:text;">'
    '金融量化洞见</span>'
    '<span class="qi-brand-title-pro" style="font-size:0.92rem;font-weight:700;color:#F0C75E;'
    'margin-left:5px;vertical-align:super;text-shadow:0 0 12px rgba(212,175,55,0.35);">'
    'QuantInsight Pro</span>'
    '</div>'
    '<div style="display:flex;flex-wrap:wrap;gap:6px;align-items:center;margin-bottom:6px;">'
    '<span class="qi-brand-badge" style="font-size:0.66rem;font-weight:700;letter-spacing:0.06em;color:#041018;'
    'background:linear-gradient(90deg,#00D4FF,#00FF88);padding:3px 9px;border-radius:999px;'
    'box-shadow:0 2px 8px rgba(0,255,136,0.25);">OPC 2026</span>'
    '<span class="qi-brand-subtitle" style="font-size:0.72rem;font-weight:600;color:#C5E4F7;">OPC 超级个体创新创业大赛</span>'
    '</div>'
    '<div class="qi-brand-project-id" style="font-size:0.67rem;color:#7EB8D8;font-family:ui-monospace,monospace;'
    'letter-spacing:0.03em;padding:4px 8px;border-radius:6px;'
    'background:rgba(0,212,255,0.08);border:1px solid rgba(0,212,255,0.18);">'
    f'{PROJECT_ID}</div>'
    '</div>'
)

SIDEBAR_TAGLINE = "让 AI 可解释，让投资更可信"

DATA_SOURCE_LINE = (
    "数据链路：SQLite 本地库 (800只历史K线) → 东方财富直连 → QVeris 实时/历史兜底 · "
    "口径治理 · 四道防线 · L1 只读辅助"
)

PAGE_SUBTITLES = {
    "home": "金融量化洞见 QuantInsight Pro · 检索增强 + 确定性计算 + 引用过滤 · 每条结论可点回原始数据",
    "ai_qa": "AI 投研问答 · 数值接地 + 引用可追溯 · 幻觉率 0（504 题主集）",
    "screener": "自然语言选股 · 多因子评分 · SHAP 可解释 AI",
    "individual": "个股基本面 · SHAP 归因 · AI 问答 · 报告导出",
    "dashboard": "大盘指数 · 北向资金 · 涨跌停 · 行业排行",
    "monitor": "7×24 市场宽度监控 · 智能预警 · 北向资金追踪",
    "portfolio": "组合管理 · 实时盈亏 · 风险指标",
    "sim_trade": "模拟交易 · 风控引擎 · 订单管理（L2 协作确认）",
    "smart_cmd": "自然语言指令 · 任务调度 · 自动报告",
    "alt_data": "宏观景气 · 市场情绪 · 产业链 · 另类数据",
    "backtest": "11 年+ 真实回测 · 多策略 · SHAP 可解释",
    "factor": "因子挖掘 · IC 测试 · 信号验证",
    "macro_fusion": "宏观周期 · 因子融合",
    "signal": "信号验证中心 · 回测与实盘对照",
    "semantic": "语义检索 · 研报与新闻向量搜索",
    "industry": "行业分析 · 板块资金 · 龙头追踪",
    "quality": "质量管控 · 口径卡 · 四道防线 · 自主边界分级",
}

HIGHLIGHTS = [
    ("🛡️", "幻觉治理", "三层架构将幻觉率从 29.14% 压到 0（504 题主集，可复现）"),
    ("🧠", "SHAP 可解释", "不只给结论，展示因子贡献与决策路径"),
    ("🤖", "LLM 投研问答", "RAG grounding + 确定性计算，结论可溯源"),
    ("📈", "量化回测", "11 年+ 历史验证，HS300/ZZ500/CYB 三指数"),
]

# ---- 质量管控：四道防线 ----
QUALITY_CONTROL = {
    "title": "质量管控 · 四道防线",
    "subtitle": "口径治理 → 护栏体系 → 评测飞轮 → 自主边界分级",
    "lines": [
        {
            "icon": "📋",
            "name": "口径治理",
            "desc": "核心指标口径卡（draft/active 状态、Owner、版本、answer_boundary）",
            "detail": "lint 进 CI 防口径漂移；材料↔口径卡↔代码三方一致性校验",
            "metrics": ["幻觉率 HR", "数值一致率 NA", "引用精确率 CP", "引用召回率 CR", "筛选集合 F1"],
        },
        {
            "icon": "🛡️",
            "name": "护栏体系",
            "desc": "只读连接 · 行数上限 · 超时熔断 · 引用注入",
            "detail": "审计 fail-closed · PII 不出库 · 降级模板兜底",
            "metrics": [],
        },
        {
            "icon": "🔄",
            "name": "评测飞轮",
            "desc": "504 题主集 · 消融三档 S0/S1/S3 · 乘法账本五环归因",
            "detail": "表召回 × 口径正确 × 上下文命中 × 计算正确 × 执行成功",
            "metrics": ["S0 基线 HR=29.14%", "S1 检索增强 HR=7.19%", "S3 完整三层 HR=0"],
        },
        {
            "icon": "🎯",
            "name": "自主边界分级",
            "desc": "L1 只读辅助（当前）/ L2 协作确认 / L3 自主执行 = 禁做红线",
            "detail": "L3 红线：实盘交易。金融场景合规叙事的天花板",
            "metrics": [],
        },
    ],
}

# ---- 口径卡展示数据 ----
METRIC_CARDS = [
    {"key": "hallucination_rate", "name": "幻觉率 HR", "value": "0", "prev": "29.14%",
     "unit": "比例", "condition": "S3 完整三层",
     "definition": "504 题主集上模型回答含无依据数值/引用的比例",
     "boundary": "仅覆盖 504 题主集自动判分题（n=501）"},
    {"key": "numeric_agreement", "name": "数值一致率 NA", "value": "1.0", "prev": "0",
     "unit": "比例", "condition": "S3 完整三层",
     "definition": "回答中数值与金标准一致的比例",
     "boundary": "同上"},
    {"key": "citation_precision", "name": "引用精确率 CP", "value": "1.0", "prev": "0",
     "unit": "比例", "condition": "S3 完整三层",
     "definition": "引用来源中相关引用的比例",
     "boundary": "同上"},
    {"key": "citation_recall", "name": "引用召回率 CR", "value": "1.0", "prev": "0",
     "unit": "比例", "condition": "S3 完整三层",
     "definition": "应引用来源中被召回的比例",
     "boundary": "同上"},
    {"key": "screening_f1", "name": "筛选集合 F1", "value": "1.0", "prev": "0",
     "unit": "比例", "condition": "S3 完整三层",
     "definition": "筛选类问题的 F1 分数",
     "boundary": "同上"},
]

# ---- 自主边界矩阵 ----
AUTONOMY_MATRIX = {
    "title": "自主边界分级矩阵",
    "levels": [
        {"level": "L1", "name": "只读辅助", "status": "✅ 当前", "color": "#00FF88",
         "desc": "AI 投研问答、数据查询、报告生成——全部只读，不涉及任何写操作"},
        {"level": "L2", "name": "协作确认", "status": "🔄 规划中", "color": "#FFD700",
         "desc": "模拟交易、策略参数调整——需人工确认后执行"},
        {"level": "L3", "name": "自主执行", "status": "⛔ 禁做红线", "color": "#FF4D4D",
         "desc": "实盘交易——永不开放。金融合规的底线"},
    ],
}
