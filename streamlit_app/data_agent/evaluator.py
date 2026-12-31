# -*- coding: utf-8 -*-
"""乘法账本五环归因：表召回 × 口径正确 × 上下文命中 × 计算正确 × 执行成功。"""

EVALUATION_RINGS = [
    {"key": "table_recall", "name": "表召回率", "desc": "相关表被正确召回的比例"},
    {"key": "metric_correct", "name": "口径正确率", "desc": "使用正确口径卡的比例"},
    {"key": "context_hit", "name": "上下文命中率", "desc": "关键上下文被包含在 prompt 中的比例"},
    {"key": "computation_correct", "name": "计算正确率", "desc": "数值计算结果与金标准一致的比例"},
    {"key": "execution_success", "name": "执行成功率", "desc": "查询成功执行且无超时的比例"},
]

def get_ablation_summary():
    """返回消融三档的评测摘要。"""
    return {
        "S0": {"HR": 0.2914, "NA": 0.0, "CP": 0.0, "CR": 0.0, "F1": 0.0, "label": "基线"},
        "S1": {"HR": 0.0719, "NA": 0.7233, "CP": 0.8655, "CR": 0.8655, "F1": 0.0, "label": "检索增强"},
        "S3": {"HR": 0.0, "NA": 1.0, "CP": 1.0, "CR": 1.0, "F1": 1.0, "label": "完整三层"},
    }
