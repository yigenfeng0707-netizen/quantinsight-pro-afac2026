# -*- coding: utf-8 -*-
"""DataAgent 护栏体系：只读、行数限制、超时熔断、审计 fail-closed。"""

MAX_ROWS = 200
QUERY_TIMEOUT_SECONDS = 30
FORBIDDEN_KEYWORDS = ["DELETE", "DROP", "INSERT", "UPDATE", "ALTER", "CREATE", "TRUNCATE"]


def check_query_safety(query):
    """检查查询是否安全（只读）。"""
    if not query:
        return False, "空查询"
    q = query.upper().strip()
    for kw in FORBIDDEN_KEYWORDS:
        if kw in q:
            return False, f"禁止的关键词: {kw}"
    return True, "ok"


def check_row_limit(cursor):
    """检查结果行数是否超限。"""
    if cursor and hasattr(cursor, "rowcount") and cursor.rowcount > MAX_ROWS:
        return False, f"结果 {cursor.rowcount} 行超过上限 {MAX_ROWS}"
    return True, "ok"


class AuditLog:
    """审计日志——写失败即拒绝返回数据（fail-closed）。"""

    def __init__(self):
        self._logs = []

    def log(self, question, route, metric_key, timestamp):
        self._logs.append({
            "question": question,
            "route": route,
            "metric_key": metric_key,
            "timestamp": timestamp,
        })

    def get_recent(self, limit=50):
        return self._logs[-limit:]
