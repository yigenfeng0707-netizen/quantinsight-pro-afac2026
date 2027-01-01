# -*- coding: utf-8 -*-
"""合并门禁 scripts/merge_pr_green.py 的判定逻辑（evaluate）：只有「全部 check 完成 且 每一项
conclusion 都是 SUCCESS 且 必需 check 齐全」才给出 merge；其余一律 wait 或 reject。

背景：PR #7 的 unit-tests 段错误失败却照常合并（管道吞了退出码）。这里把每一种会放走坏提交的
状态都钉成用例：FAILURE / CANCELLED / TIMED_OUT / SKIPPED / NEUTRAL 全是 reject；IN_PROGRESS /
QUEUED / 未登记 / 必需 check 缺失是 wait（等），超时后由调用方拒绝。
"""
import importlib.util
from pathlib import Path

import pytest

_SCRIPT = Path(__file__).resolve().parent.parent.parent / "scripts" / "merge_pr_green.py"


@pytest.fixture(scope="module")
def gate():
    spec = importlib.util.spec_from_file_location("merge_pr_green", _SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _pr(roll, state="OPEN", base="main"):
    return {"state": state, "baseRefName": base, "headRefOid": "abcdef0123", "statusCheckRollup": roll}


def _run(name, conclusion=None, status="COMPLETED"):
    return {"name": name, "status": status, "conclusion": conclusion}


REQ = ["unit-tests", "production-check"]
GOOD = [_run("unit-tests", "SUCCESS"), _run("production-check", "SUCCESS")]


@pytest.mark.parametrize("bad", ["FAILURE", "CANCELLED", "TIMED_OUT", "SKIPPED", "NEUTRAL", "ACTION_REQUIRED", "STARTUP_FAILURE", None])
def test_any_non_success_conclusion_rejects(gate, bad):
    verdict, note = gate.evaluate(_pr([_run("unit-tests", bad), _run("production-check", "SUCCESS")]), REQ)
    assert verdict == "reject" and "unit-tests" in note


def test_all_success_merges(gate):
    verdict, _ = gate.evaluate(_pr(GOOD), REQ)
    assert verdict == "merge"


@pytest.mark.parametrize("status", ["IN_PROGRESS", "QUEUED", "PENDING"])
def test_in_progress_waits(gate, status):
    verdict, note = gate.evaluate(_pr([_run("unit-tests", status=status), _run("production-check", "SUCCESS")]), REQ)
    assert verdict == "wait" and "unit-tests" in note


def test_unregistered_checks_wait(gate):
    assert gate.evaluate(_pr([]), REQ)[0] == "wait"
    assert gate.evaluate(_pr(None), REQ)[0] == "wait"


def test_missing_required_check_waits(gate):
    verdict, note = gate.evaluate(_pr([_run("production-check", "SUCCESS")]), REQ)
    assert verdict == "wait" and "unit-tests" in note


def test_legacy_commit_status_context(gate):
    ok = {"context": "unit-tests", "state": "SUCCESS"}
    assert gate.evaluate(_pr([ok, _run("production-check", "SUCCESS")]), REQ)[0] == "merge"
    pending = {"context": "unit-tests", "state": "PENDING"}
    assert gate.evaluate(_pr([pending, _run("production-check", "SUCCESS")]), REQ)[0] == "wait"
    failed = {"context": "unit-tests", "state": "ERROR"}
    assert gate.evaluate(_pr([failed, _run("production-check", "SUCCESS")]), REQ)[0] == "reject"


def test_not_open_or_not_main_rejects(gate):
    assert gate.evaluate(_pr(GOOD, state="MERGED"), REQ)[0] == "reject"
    assert gate.evaluate(_pr(GOOD, base="dev"), REQ)[0] == "reject"
