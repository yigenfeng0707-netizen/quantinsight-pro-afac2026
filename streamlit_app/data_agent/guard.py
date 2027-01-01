# -*- coding: utf-8 -*-
"""DataAgent 护栏体系：只读、行数限制、超时熔断、审计 fail-closed。"""
import logging

logger = logging.getLogger(__name__)

MAX_ROWS = 200
QUERY_TIMEOUT_SECONDS = 30
FORBIDDEN_KEYWORDS = ["DELETE", "DROP", "INSERT", "UPDATE", "ALTER", "CREATE", "TRUNCATE"]

# 审计事件（QI-DL-016）
AUDIT_ACTION_SQL = "dataagent.sql"
AUDIT_RESOURCE = "qi_data.db"
AUDIT_ACTOR_DEFAULT = "dataagent"
_SQL_AUDIT_MAX_CHARS = 2000  # 审计 detail 里的 SQL 截断长度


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


def audit_decision(sql, allowed, reason, *, actor: str = AUDIT_ACTOR_DEFAULT,
                   resource: str = AUDIT_RESOURCE, sink=None, budget_ms=None) -> bool:
    """把护栏判定写入审计（``dataagent.sql``，outcome=allow/deny）。

    **fail-closed**：任何写失败（瞬时耗尽 / 约束 / 永久 / 未知）原样抛出，调用方必须据此
    **拒绝返回数据**——审计不可用时不放行。接线到主流程时的约定::

        allowed, reason = check_query_safety(sql)
        if not audit_decision(sql, allowed, reason):   # 抛异常 = 拒绝
            return deny(...)                           # allowed=False 也拒绝
        ...执行 SQL 并返回...

    Args:
        sql: 待执行的 SQL 文本（审计里截断到 2000 字符）
        allowed: 护栏判定
        reason: 判定原因
        actor: 触发者（用户名 / agent 名），默认 "dataagent"
        sink: 指定 sink（测试注入）；缺省 ``get_audit_sink()``
        budget_ms: 重试总预算；缺省 sink 默认 2000ms
    """
    from db.audit import AuditEvent, get_audit_sink  # 延迟导入：guard 不在导入期依赖 db.audit
    from db.errors import DBError, classify

    sql_text = str(sql or "")
    ev = AuditEvent.create(
        AUDIT_ACTION_SQL,
        actor=actor,
        resource=resource,
        outcome="allow" if allowed else "deny",
        detail={"reason": reason, "sql_chars": len(sql_text),
                "sql": sql_text[:_SQL_AUDIT_MAX_CHARS]},
    )
    target = sink or get_audit_sink()
    try:
        target.emit(ev, budget_ms=budget_ms)
    except DBError:
        raise                                   # Transient / Constraint / Permanent 原样抛（fail-closed）
    except Exception as e:                      # 未知异常 → 保守归为永久（classify），同样向上抛
        raise classify(e) from e
    return bool(allowed)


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
