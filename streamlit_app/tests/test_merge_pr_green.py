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


def test_watch_deploy_accepts_lowercase_gh_completed_status(gate, monkeypatch):
    # 回归（2027-01-01 实测）：gh CLI 返回小写 "completed"，旧代码比较 "COMPLETED" 导致假超时
    calls = []

    def fake_gh(*args):
        calls.append(args)
        if args[:2] == ("run", "list"):
            return [{"databaseId": 12345}]
        if args[:2] == ("run", "view"):
            return {"status": "completed", "conclusion": "success"}
        raise AssertionError(f"unexpected gh args: {args}")

    monkeypatch.setattr(gate, "gh_json", fake_gh)
    assert gate.watch_deploy("owner/repo", "abc1234", timeout_min=1) == gate.EXIT_OK
    assert sum(1 for c in calls if c[:2] == ("run", "view")) == 1


def test_head_rollup_reads_only_given_head_and_normalizes(gate, monkeypatch):
    seen = {}

    def fake_gh(*args):
        seen["args"] = args
        return {"check_runs": [
            {"name": "unit-tests", "status": "completed", "conclusion": "success"},
            {"name": "pg-migration", "status": "in_progress", "conclusion": None},
        ]}

    monkeypatch.setattr(gate, "gh_json", fake_gh)
    roll = gate.head_rollup("owner/repo", "deadbeef123")
    assert "/commits/deadbeef123/check-runs" in seen["args"][1]
    assert roll == [
        {"name": "unit-tests", "status": "COMPLETED", "conclusion": "SUCCESS"},
        {"name": "pg-migration", "status": "IN_PROGRESS", "conclusion": None},
    ]
    assert gate.evaluate(_pr(roll), ["unit-tests", "pg-migration"])[0] == "wait"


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


# ------------------------------------------------------------------------------------------------
# 盯重建的韧性（2027-01-01 实战暴露）：GitHub API 一次 TLS handshake timeout 把脚本打崩；合并后 30 秒内
# 有人手动 workflow_dispatch 同一提交，push 触发的 run 被 concurrency 取消
# ------------------------------------------------------------------------------------------------
class _P:
    def __init__(self, rc, out="", err=""):
        self.returncode, self.stdout, self.stderr = rc, out, err


def test_gh_json_retries_transient_failures_then_succeeds(gate, monkeypatch):
    calls = []

    def fake_run(cmd, **kw):
        calls.append(cmd)
        return _P(1, err="TLS handshake timeout") if len(calls) < 3 else _P(0, '[{"databaseId": 1}]')

    monkeypatch.setattr(gate.subprocess, "run", fake_run)
    monkeypatch.setattr(gate.time, "sleep", lambda s: None)
    assert gate.gh_json("run", "list") == [{"databaseId": 1}]
    assert len(calls) == 3


def test_gh_json_raises_after_retries_exhausted(gate, monkeypatch):
    monkeypatch.setattr(gate.subprocess, "run", lambda cmd, **kw: _P(1, err="connection reset"))
    monkeypatch.setattr(gate.time, "sleep", lambda s: None)
    with pytest.raises(RuntimeError, match="已重试 3 次"):
        gate.gh_json("run", "view", "1")


def _patch_watch(gate, monkeypatch, seq):
    it = iter(seq)
    monkeypatch.setattr(gate, "gh_json", lambda *a: next(it))
    monkeypatch.setattr(gate.time, "sleep", lambda s: None)


def test_watch_deploy_tolerates_concurrency_cancel_when_same_commit_succeeded_elsewhere(gate, monkeypatch):
    _patch_watch(gate, monkeypatch, [
        [{"databaseId": 111}],                                                   # 找到最新 run
        {"status": "COMPLETED", "conclusion": "cancelled"},                      # 被取消
        [{"databaseId": 222, "conclusion": "success"}, {"databaseId": 111, "conclusion": "cancelled"}],
    ])
    assert gate.watch_deploy("r", "sha", 1) == gate.EXIT_OK


def test_watch_deploy_cancel_without_successful_twin_is_red(gate, monkeypatch):
    _patch_watch(gate, monkeypatch, [
        [{"databaseId": 111}],
        {"status": "COMPLETED", "conclusion": "cancelled"},
        [{"databaseId": 111, "conclusion": "cancelled"}],
    ])
    assert gate.watch_deploy("r", "sha", 1) == gate.EXIT_DEPLOY_RED


def test_watch_deploy_success_and_failure_paths(gate, monkeypatch):
    _patch_watch(gate, monkeypatch, [[{"databaseId": 5}], {"status": "COMPLETED", "conclusion": "success"}])
    assert gate.watch_deploy("r", "sha", 1) == gate.EXIT_OK
    _patch_watch(gate, monkeypatch, [[{"databaseId": 6}], {"status": "COMPLETED", "conclusion": "failure"}])
    assert gate.watch_deploy("r", "sha", 1) == gate.EXIT_DEPLOY_RED


def test_no_deploy_run_for_commit_is_not_an_error(gate, monkeypatch):
    # 改动未命中 deploy 的 paths 过滤：找不到 run，等 DEPLOY_APPEAR_S 后以 EXIT_OK 退出（不阻塞）
    clock = iter([0, 0, 10_000])  # monotonic：appear 截止、首次比较、二次比较（已超时）
    monkeypatch.setattr(gate, "gh_json", lambda *a: [])
    monkeypatch.setattr(gate.time, "monotonic", lambda: next(clock))
    monkeypatch.setattr(gate.time, "sleep", lambda s: None)
    assert gate.watch_deploy("r", "sha", 1) == gate.EXIT_OK
