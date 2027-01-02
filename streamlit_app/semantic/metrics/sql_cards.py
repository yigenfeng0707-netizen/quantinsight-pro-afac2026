# -*- coding: utf-8 -*-
"""数据域 SQL 口径卡（QI-DL-064）——对 qi_data 真表可编译执行的口径。

与 ``cards.py``（语义层 10 张口径卡，source_tables 为评测/回测产物，external）
互补：本模块的每张卡 ``sql_template`` 是**完整、只读、单行结果**的 SQL，
可在 PostgreSQL 活库上 ``PREPARE`` 编译 + 执行（ci_run.sh step 07 / lint）。

字段对齐 05 号 Spec §五口径卡规范：
  metric_key / version / status / name / definition / source_tables /
  sql_template / time_field / owner / answer_boundary / caveats / test_cases
另加执行契约字段：``expected_columns``（结果列数，恒 1）/ ``expected_type``
（numeric | integer | text）/ ``expected_nonnull``（空表时是否允许 NULL——
COALESCE 兜底的卡为 False）。

纪律：
- 只读：全部 SELECT，不得含任何写语句（lint 有写关键词黑名单）；
- 单行：强制 LIMIT 1 或聚合无 GROUP BY；
- 无参数：sql_template 为常量 SQL（不做字符串拼接，防注入面为零）；
- 数值口径一律 COALESCE/NULLIF 兜底，空表不炸。
"""

from __future__ import annotations

SQL_CARDS: list[dict] = [
    {
        "metric_key": "market_breadth_updown_ratio",
        "version": "v1",
        "status": "active",
        "name": "市场涨跌比（最新交易日）",
        "definition": "最新交易日上涨家数 / 下跌家数（market_breadth 真实计算，非外部源）",
        "source_tables": ["qi_data.market_breadth"],
        "sql_template": (
            "SELECT up_count::numeric / NULLIF(down_count, 0) "
            "FROM qi_data.market_breadth "
            "WHERE date = (SELECT max(date) FROM qi_data.market_breadth)"
        ),
        "time_field": "date",
        "owner": "fengyigen",
        "answer_boundary": "仅覆盖 market_breadth 已落库的交易日；空表返回 NULL",
        "caveats": ["涨跌停家数不含在内；数据来自 stock_spot 真实计算"],
        "test_cases": [{"question": "最新交易日涨跌比是多少", "expect_metric": "market_breadth_updown_ratio"}],
        "expected_columns": 1,
        "expected_type": "numeric",
        "expected_nonnull": False,
    },
    {
        "metric_key": "market_breadth_limit_up",
        "version": "v1",
        "status": "active",
        "name": "涨停家数（最新交易日）",
        "definition": "最新交易日涨停家数",
        "source_tables": ["qi_data.market_breadth"],
        "sql_template": (
            "SELECT limit_up FROM qi_data.market_breadth "
            "WHERE date = (SELECT max(date) FROM qi_data.market_breadth)"
        ),
        "time_field": "date",
        "owner": "fengyigen",
        "answer_boundary": "同 market_breadth_updown_ratio",
        "caveats": [],
        "test_cases": [{"question": "今天多少只涨停", "expect_metric": "market_breadth_limit_up"}],
        "expected_columns": 1,
        "expected_type": "integer",
        "expected_nonnull": False,
    },
    {
        "metric_key": "northbound_total_net_flow",
        "version": "v1",
        "status": "active",
        "name": "北向累计净流入",
        "definition": "northbound_flow 全表 net_flow 合计（2024-08-16 后交易所不再披露，合计止于该日）",
        "source_tables": ["qi_data.northbound_flow"],
        "sql_template": "SELECT COALESCE(SUM(net_flow), 0) FROM qi_data.northbound_flow",
        "time_field": "date",
        "owner": "fengyigen",
        "answer_boundary": "追加语义表（ON CONFLICT DO NOTHING），合计不随重跑漂移",
        "caveats": ["2024-08-19 起交易所口径变化，数据到 2024-08-16 为止（数据源事实）"],
        "test_cases": [{"question": "北向资金累计净流入多少", "expect_metric": "northbound_total_net_flow"}],
        "expected_columns": 1,
        "expected_type": "numeric",
        "expected_nonnull": True,
    },
    {
        "metric_key": "margin_balance_latest",
        "version": "v1",
        "status": "active",
        "name": "两融余额（最新交易日）",
        "definition": "最新信用交易日的融资融券余额（偿还额由余额差反推）",
        "source_tables": ["qi_data.margin_trading"],
        "sql_template": (
            "SELECT balance FROM qi_data.margin_trading "
            "WHERE date = (SELECT max(date) FROM qi_data.margin_trading)"
        ),
        "time_field": "date",
        "owner": "fengyigen",
        "answer_boundary": "上交所口径（stock_margin_sse 只覆盖沪市）",
        "caveats": ["sell_amount 为反推值：余额(昨)+买入-余额(今)"],
        "test_cases": [{"question": "当前两融余额", "expect_metric": "margin_balance_latest"}],
        "expected_columns": 1,
        "expected_type": "numeric",
        "expected_nonnull": False,
    },
    {
        "metric_key": "fund_flow_main_latest",
        "version": "v1",
        "status": "active",
        "name": "大盘主力净流入（最新交易日）",
        "definition": "最新交易日主力资金净流入（按列名取自 stock_market_fund_flow）",
        "source_tables": ["qi_data.fund_flow"],
        "sql_template": (
            "SELECT main_flow FROM qi_data.fund_flow "
            "WHERE date = (SELECT max(date) FROM qi_data.fund_flow)"
        ),
        "time_field": "date",
        "owner": "fengyigen",
        "answer_boundary": "fund_flow 已落库交易日；空表返回 NULL",
        "caveats": ["源前 5 列是指数价格，repo 层按列名构造（QI-DL-060）"],
        "test_cases": [{"question": "今天主力净流入多少", "expect_metric": "fund_flow_main_latest"}],
        "expected_columns": 1,
        "expected_type": "numeric",
        "expected_nonnull": False,
    },
    {
        "metric_key": "spot_avg_pe_ttm",
        "version": "v1",
        "status": "active",
        "name": "全市场平均市盈率 TTM",
        "definition": "stock_spot 中 pe_ttm > 0 的平均市盈率（剔除负/缺失估值）",
        "source_tables": ["qi_data.stock_spot"],
        "sql_template": (
            "SELECT AVG(pe_ttm) FROM qi_data.stock_spot WHERE pe_ttm > 0"
        ),
        "time_field": "updated_at",
        "owner": "fengyigen",
        "answer_boundary": "实时快照口径；快照为空返回 NULL",
        "caveats": ["pe_ttm <= 0（亏损股）不参与均值"],
        "test_cases": [{"question": "全市场平均市盈率", "expect_metric": "spot_avg_pe_ttm"}],
        "expected_columns": 1,
        "expected_type": "numeric",
        "expected_nonnull": False,
    },
    {
        "metric_key": "history_max_amount",
        "version": "v1",
        "status": "active",
        "name": "单日最大成交额",
        "definition": "stock_history 全表单日成交额历史峰值",
        "source_tables": ["qi_data.stock_history"],
        "sql_template": "SELECT max(amount) FROM qi_data.stock_history",
        "time_field": "date",
        "owner": "fengyigen",
        "answer_boundary": "全历史（含 qi_etl 全量替换与增量追加）",
        "caveats": ["19 万行级全表聚合走 PG seq scan，qi_app 30s 语句预算内完成"],
        "test_cases": [{"question": "历史上单日最大成交额", "expect_metric": "history_max_amount"}],
        "expected_columns": 1,
        "expected_type": "numeric",
        "expected_nonnull": False,
    },
    {
        "metric_key": "financials_metric_count",
        "version": "v1",
        "status": "active",
        "name": "财务指标键数量",
        "definition": "financials 表 distinct metric_key 数（数据域口径：指标覆盖面）",
        "source_tables": ["qi_data.financials"],
        "sql_template": "SELECT count(DISTINCT metric_key) FROM qi_data.financials",
        "time_field": "period",
        "owner": "fengyigen",
        "answer_boundary": "长表存储（PK code,period,metric_key），count>=0 恒非空",
        "caveats": [],
        "test_cases": [{"question": "覆盖多少个财务指标", "expect_metric": "financials_metric_count"}],
        "expected_columns": 1,
        "expected_type": "integer",
        "expected_nonnull": True,
    },
    {
        "metric_key": "sector_flow_top_sector",
        "version": "v1",
        "status": "active",
        "name": "当日最强板块",
        "definition": "最新交易日主力净流入最大的行业板块（NULLS LAST 兜底全 NULL）",
        "source_tables": ["qi_data.sector_flow"],
        "sql_template": (
            "SELECT sector_name FROM qi_data.sector_flow "
            "WHERE date = (SELECT max(date) FROM qi_data.sector_flow) "
            "ORDER BY net_flow DESC NULLS LAST LIMIT 1"
        ),
        "time_field": "date",
        "owner": "fengyigen",
        "answer_boundary": "东财→同花顺→stock_sector_spot 三级兜底链的落库结果",
        "caveats": ["sector_name 为源侧中文名"],
        "test_cases": [{"question": "今天哪个板块最强", "expect_metric": "sector_flow_top_sector"}],
        "expected_columns": 1,
        "expected_type": "text",
        "expected_nonnull": False,
    },
    {
        "metric_key": "macro_indicator_count",
        "version": "v1",
        "status": "active",
        "name": "宏观指标覆盖数",
        "definition": "macro_indices 表 distinct indicator_name 数",
        "source_tables": ["qi_data.macro_indices"],
        "sql_template": "SELECT count(DISTINCT indicator_name) FROM qi_data.macro_indices",
        "time_field": "date",
        "owner": "fengyigen",
        "answer_boundary": "宏观 bundle 长表（UNIQUE date,indicator_name）",
        "caveats": ["未发布的今值落 NULL，不影响 distinct 计数"],
        "test_cases": [{"question": "覆盖多少个宏观指标", "expect_metric": "macro_indicator_count"}],
        "expected_columns": 1,
        "expected_type": "integer",
        "expected_nonnull": True,
    },
]

# 写语句黑名单（lint 用；SQL 卡只读纪律）
WRITE_TOKENS = (
    "INSERT", "UPDATE", "DELETE", "DROP", "ALTER", "CREATE", "TRUNCATE",
    "GRANT", "REVOKE", "COPY", "VACUUM", "CALL", "MERGE", "REPLACE",
)


def all_cards() -> dict[str, dict]:
    """metric_key → card（含语义层 cards.py 的卡，同键以 SQL 卡为准——键空间不重叠）。"""
    from semantic.metrics.cards import METRIC_CARDS
    out = dict(METRIC_CARDS)
    for card in SQL_CARDS:
        assert card["metric_key"] not in out, f"口径卡键冲突：{card['metric_key']}"
        out[card["metric_key"]] = card
    return out
