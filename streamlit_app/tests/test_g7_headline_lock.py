# -*- coding: utf-8 -*-
"""G7 headline 数字锁（QI-DL-018）。对外口径真源：``OPC参赛方案/07_对外口径基准卡_V1.0.md``。

只锁**能从代码 + 仓库内已跟踪数据确定性复现**的数字；复现不了的如实 skip 并写明原因。

1. 茅台（600519）2024 年报营收 —— 07 卡 headline ``174,144,069,958.25``
   * ``financials`` 表存储值的 IEEE-754 位型（``mode=ro`` 只读连接直读，不实例化 QIDataDB）；
   * ``f"{v:,.2f}" == "174,144,069,958.25"``；
   * 应用自身的接地 / 展示路径 ``ai.data_grounder.DataGrounder.ground()`` → ``financial_hits[].answer``
     （``semantic.layer`` 实体链接 + 指标解析 → ``financials`` → ``f"{value:,.2f}"``）必须输出同一字符串
     （在 tmp 副本上实例化真实 ``QIDataDB``，其 ``__init__`` 的建表 / 去重只落在副本）。
2. HS300 多因子年化 8.56%（基准 5.46%，超额 +3.10pp）—— 07 卡 §1.2
   * 口径卡 ``semantic.metrics.cards.METRIC_CARDS``（07 卡在应用内的种子）：``round(x, 2)`` 逐一相等、
     超额 = 绝对 − 基准、展示串 ``+3.10pp``；
   * DataAgent 确定性直答路径 ``data_agent.router.route_question`` 展示 ``= +3.10pp``；
   * 冻结工件 ``submission/02_Demo交付/POC实验数据/t35_hs300_summary.json`` 与口径卡一致；
   * 引擎复算：**skip** —— T35 需要 ``ak.stock_zh_index_daily("sh000300")`` 2015-01-01~2026-06-05（出网），
     仓库内 ``qi_data.db`` 不含指数序列（stock_history 为 800 只成分股 2025-11-07~2026-11-09，macro_indices 为空），
     入仓的 ``_backtest_nav.json`` 只到 2020 起（T30 旧值）。
3. 评测 1.0 / 0.998 / 0
   * 07 卡 ACTIVE 为 **504 题主集**：NA 1.0 / CP 1.0 / CR 1.0 / F1 1.0 / HR 0；``0.998`` 属 541 题批次（DEPRECATED）；
     Spec §6.4 写的 601 题 1.0 / 0.998 / 0 是 OPC 复赛 run（TodoList QI-DL-040 待复跑），基准仓内没有 601 题预测文件，
     无法复现——不锁。
   * 可复现的是 ``scripts/production_check.py`` 的 G2（504 题：``runs_real/pred_real_s3.jsonl`` × ``data_real/items_v0.jsonl``，
     ``evaluate.py`` 纯标准库、离线、< 1 s）：
       - 设置 ``QI_GATE_RESULT_JSON``（production_check ``--json`` 报告）→ 锁 G2 的 NA / F1 / CP / HR；
       - 否则若兄弟目录 ``grounded-finqa-benchmark`` 存在 → 以 G2 同一命令行跑 evaluate.py（输出到 tmp）并锁；
       - 否则 skip（CI 检出不含基准仓，G2 在 CI 本就为 SKIP）。
   * 口径卡中评测 5 卡的 S3 值与上述一致，且 0.998 不得出现在任何 active 卡里。
"""
from __future__ import annotations

import importlib.util
import json
import os
import re
import shutil
import struct
import subprocess
import sys
from pathlib import Path

import pytest

pytestmark = pytest.mark.contract

APP_DIR = Path(__file__).resolve().parent.parent            # streamlit_app/
REPO_DIR = APP_DIR.parent                                   # quantinsight-deploy/
CONTRACTS_DIR = APP_DIR / "tests" / "contracts"
BENCH_DIR = REPO_DIR.parent / "grounded-finqa-benchmark"     # production_check.BENCH（本仓库之外）
T35_SUMMARY = REPO_DIR / "submission" / "02_Demo交付" / "POC实验数据" / "t35_hs300_summary.json"

# ---- 茅台 2024 年报营收（2026-01-01 实测：
#      SELECT value FROM financials WHERE code='600519' AND metric_key='revenue' AND period='2024-12-31'
#      → repr 174144069958.24997；位型 0x424445E5D0A31FFF；f"{v:,.2f}" == "174,144,069,958.25"）
MAOTAI_CODE, MAOTAI_PERIOD, MAOTAI_METRIC = "600519", "2024-12-31", "revenue"
MAOTAI_REVENUE_2024_BITS = 0x424445E5D0A31FFF
MAOTAI_REVENUE_2024_FMT = "174,144,069,958.25"
MAOTAI_QUESTION = "贵州茅台2024年年报的营业收入是多少"

# ---- HS300（07 卡 §1.2，T35 修正后口径，保留 2 位小数）
HS300_ABSOLUTE, HS300_BENCHMARK, HS300_EXCESS = 8.56, 5.46, 3.10
HS300_EXCESS_DISPLAY = "+3.10pp"
T35_WINDOW = ("2015-01-01", "2026-06-05")

# ---- 评测（07 卡 §1.1 ACTIVE：504 题主集，S3 完整三层）
EVAL_N_TOTAL = 504
EVAL_ACTIVE = {"NA": 1.0, "F1": 1.0, "CP": 1.0, "CR": 1.0, "HR": 0.0}
DEPRECATED_METRICS = ("0.998", "0.9694", "0.9225")
# 与 production_check.g2_benchmark 同一正则（evaluate.py 标准输出：NA_数值一致率 1.0 … 八项）
G2_METRIC_RE = re.compile(r"(NA|F1|RC|OR|CP|CR|HR|TA)_\S+\s+([\d.]+)")
# production_check --json 报告里 G2.detail 的格式："NA=1.0 F1=1.0 CP=1.0 HR=0.0"
G2_DETAIL_RE = re.compile(r"\b(NA|F1|CP|HR)=([\d.]+)")


def _load_generator():
    spec = importlib.util.spec_from_file_location("gen_dtype_contracts", CONTRACTS_DIR / "gen_dtype_contracts.py")
    mod = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(mod)
    return mod


GEN = _load_generator()
DB_PATH = GEN.resolve_db_path()


def _bits(v: float) -> int:
    return struct.unpack("<Q", struct.pack("<d", v))[0]


def _parse_g2_metrics(text: str) -> dict:
    return {k: float(v) for k, v in G2_METRIC_RE.findall(text)}


def _parse_g2_detail(text: str) -> dict:
    return {k: float(v) for k, v in G2_DETAIL_RE.findall(text or "")}


@pytest.fixture(scope="module")
def ro_conn():
    """整模块共用一条 ``mode=ro`` 连接（物理上不可写，绝不触碰已跟踪库）。"""
    with GEN.open_ro(DB_PATH) as conn:
        yield conn


@pytest.fixture
def qi_db_copy(tmp_path, monkeypatch):
    """qi_data.db 的 tmp 副本 + 真实 ``QIDataDB``（``__init__`` 会建表 / A3 去重——只对副本）。

    与 tests/conftest.py 的 ``qi_db`` 夹具同样的隔离手法（QI_DATA_DB + resolve_db_path + 重置单例）。
    """
    from db import engine as ENG
    from features import sqlite_data_layer as SDL

    db_path = tmp_path / "data" / "qi_data.db"
    db_path.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(DB_PATH, db_path)
    monkeypatch.setenv("QI_DATA_DB", str(db_path))
    monkeypatch.setattr(SDL, "resolve_db_path", lambda: db_path)
    SDL.QIDataDB._instance = None
    ENG.dispose()
    db = SDL.QIDataDB(db_path=str(db_path))
    yield db
    try:
        db.close()
    except Exception:  # noqa: BLE001 - 清理阶段不因关闭失败掩盖真正的断言结果
        pass
    SDL.QIDataDB._instance = None
    ENG.dispose()


# =============================================================================== 1. 茅台 2024 营收


def test_maotai_2024_revenue_stored_bits_and_format(ro_conn):
    """(a) 存储值位型 + ``f"{v:,.2f}"`` == headline。"""
    rows = ro_conn.execute(
        "SELECT value, unit FROM financials WHERE code=? AND metric_key=? AND period=?",
        (MAOTAI_CODE, MAOTAI_METRIC, MAOTAI_PERIOD)).fetchall()
    assert len(rows) == 1, f"financials 中茅台 2024 年报 revenue 应恰有 1 行，实得 {len(rows)}（db={DB_PATH}）"
    v = float(rows[0]["value"])
    assert rows[0]["unit"] == "元", f"单位应为 元，实为 {rows[0]['unit']!r}"
    assert _bits(v) == MAOTAI_REVENUE_2024_BITS, (
        f"茅台 2024 年报营收存储位型变化: 期望 0x{MAOTAI_REVENUE_2024_BITS:016X}，"
        f"实得 0x{_bits(v):016X}（repr {v!r}）——若属有意的数据刷新，须同步 07 卡 headline 并更新本常量")
    rendered = f"{v:,.2f}"
    assert rendered == MAOTAI_REVENUE_2024_FMT, (
        f"茅台 2024 年报营收格式化结果 {rendered!r} != headline {MAOTAI_REVENUE_2024_FMT!r}（存储值 repr {v!r}）")


def test_maotai_2024_revenue_grounding_path_renders_headline(qi_db_copy):
    """(b) 应用自身接地路径（DataGrounder.ground → financial_hits）输出 headline 原串。"""
    from ai.data_grounder import DataGrounder

    result = DataGrounder(qi_db=qi_db_copy).ground(MAOTAI_QUESTION)
    hits = result.get("financial_hits") or []
    hit_2024 = [h for h in hits if h.get("date") == MAOTAI_PERIOD]
    assert len(hit_2024) == 1, f"问题 {MAOTAI_QUESTION!r} 应命中 2024 年报营收 1 条，实得: {hits}"
    assert hit_2024[0]["answer"] == MAOTAI_REVENUE_2024_FMT, (
        f"接地路径 answer={hit_2024[0]['answer']!r} != headline {MAOTAI_REVENUE_2024_FMT!r}")
    assert "营业收入" in hit_2024[0]["description"] and "贵州茅台" in hit_2024[0]["description"]
    # 展示给 LLM 的上下文同样携带 headline 原串
    assert MAOTAI_REVENUE_2024_FMT in (result.get("context_text") or "")


# =============================================================================== 2. HS300 超额 +3.10pp


def test_hs300_metric_card_matches_07_card():
    """口径卡（07 卡 §1.2 的应用内种子）：round(x, 2) == 8.56 / 5.46 / 3.10，超额 = 绝对 − 基准，展示串 +3.10pp。"""
    from semantic.metrics.cards import METRIC_CARDS

    card = METRIC_CARDS["hs300_excess_return"]
    assert card["status"] == "active", "HS300 超额卡必须 active"
    v = card["values"]
    assert round(v["absolute"] * 100, 2) == HS300_ABSOLUTE, f"HS300 多因子年化 {v['absolute']} != {HS300_ABSOLUTE}"
    assert round(v["benchmark"] * 100, 2) == HS300_BENCHMARK, f"HS300 基准 {v['benchmark']} != {HS300_BENCHMARK}"
    assert round(v["excess"] * 100, 2) == HS300_EXCESS, f"HS300 超额 {v['excess']} != {HS300_EXCESS}"
    assert round((v["absolute"] - v["benchmark"]) * 100, 2) == HS300_EXCESS, "超额必须等于 绝对 − 基准"
    assert card["display_value"] == HS300_EXCESS_DISPLAY, f"display_value={card['display_value']!r}"
    # 07 卡 §1.2 其余三行
    assert round(METRIC_CARDS["zz500_multifactor"]["values"]["annualized"] * 100, 2) == 24.48
    assert round(METRIC_CARDS["cyb_multifactor"]["values"]["annualized"] * 100, 2) == 11.55
    assert METRIC_CARDS["backtest_period"]["values"]["years"] == 11.4
    assert "19.22" not in json.dumps({k: c["values"] for k, c in METRIC_CARDS.items()}, ensure_ascii=False), \
        "19.22% 是 T30 旧值（07 卡：严禁出现），不得回到口径卡数值里"


def test_hs300_excess_displayed_via_data_agent_router():
    """DataAgent 确定性直答：命中 HS300 超额卡并展示 ``= +3.10pp``。"""
    from data_agent.router import route_question

    r = route_question("沪深300超额收益是多少")
    assert r["route"] == "deterministic", r
    assert r["metric_key"] == "hs300_excess_return", r
    assert f"**HS300 超额收益** = {HS300_EXCESS_DISPLAY}" in r["answer"], r["answer"]


def test_hs300_t35_frozen_artifact_agrees_with_card():
    """入仓的 T35 摘要工件（提交材料的数字来源）必须与口径卡一致。"""
    if not T35_SUMMARY.exists():
        pytest.skip(f"缺少 {T35_SUMMARY}（非完整仓库检出）")
    t35 = json.loads(T35_SUMMARY.read_text(encoding="utf-8"))
    mf, bh = t35["strategies"]["multi_factor"], t35["strategies"]["buy_hold"]
    assert round(mf["annual_return_pct"], 2) == HS300_ABSOLUTE
    assert round(bh["annual_return_pct"], 2) == HS300_BENCHMARK
    assert round(mf["excess_return_vs_benchmark_pct"], 2) == HS300_EXCESS
    assert round(mf["annual_return_pct"] - bh["annual_return_pct"], 2) == HS300_EXCESS
    assert t35["backtest_period"]["start"] == T35_WINDOW[0] and t35["backtest_period"]["end"] == T35_WINDOW[1]


def test_hs300_engine_recompute_requires_offline_index_series(ro_conn):
    """引擎复算 8.56 / 5.46 / 3.10：T35 的输入是 akshare 指数日线（出网），仓库内 qi_data.db 不含 → skip。

    若日后 qi_data.db 收录了指数序列，本测试会 FAIL 提醒把 skip 升级为真实复算（BacktestEngine，
    窗口 2015-01-01~2026-06-05）。
    """
    n_idx = ro_conn.execute(
        "SELECT COUNT(*) FROM stock_history WHERE code IN ('sh000300', '000300', 'sz399006', 'sh000905')").fetchone()[0]
    n_macro = ro_conn.execute("SELECT COUNT(*) FROM macro_indices").fetchone()[0]
    if n_idx == 0 and n_macro == 0:
        pytest.skip(
            f"HS300 {HS300_ABSOLUTE}/{HS300_BENCHMARK}/{HS300_EXCESS} 的复算需要 T35 输入——"
            f"ak.stock_zh_index_daily('sh000300') {T35_WINDOW[0]}~{T35_WINDOW[1]} 指数日线（app.load_index_slow，出网）；"
            f"仓库内 qi_data.db 无指数序列（stock_history 仅 800 只成分股 2025-11-07~2026-11-09，macro_indices 为空），"
            f"入仓 _backtest_nav.json 仅 T30 旧值（2020 起）。离线 / CI 不可复现，不锁引擎数值。")
    pytest.fail(
        "qi_data.db 现已包含指数序列（"
        f"stock_history 指数行={n_idx}, macro_indices 行={n_macro}）：请把本测试升级为 BacktestEngine 真实复算并断言 "
        f"{HS300_ABSOLUTE}/{HS300_BENCHMARK}/{HS300_EXCESS}（窗口 {T35_WINDOW}）。")


# =============================================================================== 3. 评测 1.0 / 0.998 / 0


def test_eval_metric_cards_match_07_card_active_504():
    """口径卡评测 5 卡的 S3 值 == 07 卡 ACTIVE（504 题主集）；废弃口径不得出现在 active 卡里。"""
    from semantic.metrics.cards import METRIC_CARDS

    active = {k: c for k, c in METRIC_CARDS.items() if c["status"] == "active"}
    s3 = {k: active[k]["values"]["S3"] for k in
          ("hallucination_rate", "numeric_agreement", "citation_precision", "citation_recall", "screening_f1")}
    assert s3 == {"hallucination_rate": EVAL_ACTIVE["HR"], "numeric_agreement": EVAL_ACTIVE["NA"],
                  "citation_precision": EVAL_ACTIVE["CP"], "citation_recall": EVAL_ACTIVE["CR"],
                  "screening_f1": EVAL_ACTIVE["F1"]}, s3
    assert active["evaluation_scale"]["values"]["total"] == EVAL_N_TOTAL
    dumped = json.dumps({k: c["values"] for k, c in active.items()}, ensure_ascii=False)
    leaked = [d for d in DEPRECATED_METRICS if d in dumped]
    assert not leaked, f"07 卡 DEPRECATED 口径（541 题批次）出现在 active 口径卡数值里: {leaked}"


def test_eval_headline_g2_regression(tmp_path):
    """评测 headline（07 卡 ACTIVE：504 题 NA 1.0 / CP 1.0 / HR 0，另锁 F1 1.0 / CR 1.0）。

    数据来源优先级：
      1. ``QI_GATE_RESULT_JSON`` → production_check ``--json`` 报告中的 G2（CI 用：基准仓不在检出内）；
      2. 兄弟目录 ``grounded-finqa-benchmark`` 存在 → 以 G2 同一命令行跑 ``evaluate.py``（纯标准库、离线、< 1 s），
         输出写到 tmp_path，不污染基准仓；
      3. 否则 skip。
    """
    # 1) 门禁报告
    env = os.environ.get("QI_GATE_RESULT_JSON", "").strip()
    report_path = Path(env).expanduser() if env else None
    if report_path is not None and report_path.exists():
        report = json.loads(report_path.read_text(encoding="utf-8"))
        g2 = next((g for g in report.get("gates", []) if g.get("id") == "G2"), None)
        assert g2 is not None, f"{report_path} 中没有 G2 门禁条目"
        assert g2.get("status") == "PASS", f"G2 状态 {g2.get('status')}: {g2.get('detail')}"
        metrics = _parse_g2_detail(g2.get("detail"))
        source = f"QI_GATE_RESULT_JSON={report_path}"
    else:
        # 2) 本地兄弟目录基准仓：与 production_check.g2_benchmark 同一命令行
        pred = BENCH_DIR / "runs_real" / "pred_real_s3.jsonl"
        items = BENCH_DIR / "data_real" / "items_v0.jsonl"
        evaluator = BENCH_DIR / "evaluate.py"
        if not (pred.exists() and items.exists() and evaluator.exists()):
            pytest.skip(
                "评测 headline 需要 grounded-finqa-benchmark 基准仓（本仓库之外，CI 检出不含）或 QI_GATE_RESULT_JSON："
                f"缺 {pred if not pred.exists() else items if not items.exists() else evaluator}。"
                "注意：601 题 1.0 / 0.998 / 0 为 OPC 复赛 run（QI-DL-040 待复跑），基准仓内无 601 题预测文件，不可复现、不锁。")
        out_dir = tmp_path / "_gatecheck"
        out_dir.mkdir()
        proc = subprocess.run(
            [sys.executable, "-X", "utf8", "evaluate.py",
             "--items", "data_real/items_v0.jsonl",
             "--pred", "runs_real/pred_real_s3.jsonl",
             "--out", str(out_dir)],
            cwd=str(BENCH_DIR), capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=90)
        assert proc.returncode == 0, f"evaluate.py exit={proc.returncode}: {(proc.stdout + proc.stderr)[-800:]}"
        stdout = proc.stdout
        m = re.search(r"样本:\s*(\d+)", stdout)
        assert m and int(m.group(1)) == EVAL_N_TOTAL, f"评测集应为 504 题主集，输出: {stdout[:200]!r}"
        metrics = _parse_g2_metrics(stdout)
        source = f"{pred} × {items}"

    assert metrics, f"无法解析指标输出（{source}）"
    for key in ("NA", "F1", "CP", "HR"):
        assert metrics.get(key) == EVAL_ACTIVE[key], (
            f"评测 headline {key} 回退: 期望 {EVAL_ACTIVE[key]}，实得 {metrics.get(key)}（{source}）")
    if "CR" in metrics:
        assert metrics["CR"] == EVAL_ACTIVE["CR"], f"CR 期望 {EVAL_ACTIVE['CR']}，实得 {metrics['CR']}（{source}）"
