#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""合并门禁：PR 的**每一个** check 都是 SUCCESS、必需 check 齐全，才合并；否则非零退出、绝不合并。

为什么要有它（2027-01-01）：PR #7 用 ``gh pr checks --watch … | tail -2 && gh pr merge`` 串联，
unit-tests 段错误（exit 139）失败，合并却照常发生——管道把 watch 的退出码换成了 tail 的 0，
"main 只接受 CI 绿"被破坏。gh 的退出码不该做门禁：管道、超时打断、check 尚未登记、``|| true``
兜底……任何一种都能让链条走偏。本脚本直接读 GitHub 的 statusCheckRollup，逐项断言，再用
``--match-head-commit`` 合并，保证合并的就是验证过的那个提交。

用法（仓库任意位置）：
  python scripts/merge_pr_green.py 8                  # 等 check 全部完成 → 全 SUCCESS → 合并
  python scripts/merge_pr_green.py 8 --watch-deploy   # 合并后盯 main 上的 Deploy to ModelScope Studio
  python scripts/merge_pr_green.py 8 --dry-run        # 只评估、不合并
  python scripts/merge_pr_green.py 8 --required unit-tests,production-check

退出码：0 成功；2 有 check 失败 / 被取消 / 非 SUCCESS；3 超时或必需 check 不齐；4 其它错误；
5 合并后重建失败（按约定立即 revert）。重建 run 若因 paths 过滤未触发，只提示、不影响退出码。
"""
from __future__ import annotations

import argparse
import json
import subprocess
import sys
import time

# origin 指旧仓（afac2026 才是活动远端），gh 自动推断会猜错，所以给默认值而不是省略 --repo
DEFAULT_REPO = "yigenfeng0707-netizen/quantinsight-pro-afac2026"
DEFAULT_REQUIRED = "unit-tests,production-check"
DEPLOY_WORKFLOW = "deploy-modelscope.yml"
POLL_S = 20
DEPLOY_APPEAR_S = 180

EXIT_OK, EXIT_RED, EXIT_INCOMPLETE, EXIT_ERROR, EXIT_DEPLOY_RED = 0, 2, 3, 4, 5
RETRIES = 3


def gh_json(*args: str):
    """gh 调用 + JSON 解析；失败重试 RETRIES 次（GitHub API 偶发 TLS handshake timeout / 连接重置，
    2027-01-01 盯重建时被一次超时打崩过），仍失败才抛 RuntimeError。"""
    p = None
    for attempt in range(1, RETRIES + 1):
        p = subprocess.run(["gh", *args], capture_output=True, text=True, encoding="utf-8")
        if p.returncode == 0:
            return json.loads(p.stdout)
        if attempt < RETRIES:
            time.sleep(2 * attempt)
    raise RuntimeError(f"gh {' '.join(args[:4])}… -> exit {p.returncode}（已重试 {RETRIES} 次）: {p.stderr.strip()[:300]}")


def log(msg: str) -> None:
    print(f"[{time.strftime('%H:%M:%S')}] {msg}", flush=True)


def evaluate(pr: dict, required: list[str]) -> tuple[str, str]:
    """返回 (verdict, 说明)。verdict ∈ {merge, wait, reject}；只有 merge 允许合并。"""
    if pr.get("state") != "OPEN":
        return "reject", f"PR state = {pr.get('state')}（不是 OPEN）"
    if pr.get("baseRefName") != "main":
        return "reject", f"base = {pr.get('baseRefName')}（只允许合入 main）"
    roll = pr.get("statusCheckRollup") or []
    if not roll:
        return "wait", "check 尚未登记"
    seen: set[str] = set()
    pending: list[str] = []
    bad: list[str] = []
    for c in roll:
        if "context" in c:  # 旧式 commit status
            name, state = c["context"], c.get("state", "")
            done = state not in ("EXPECTED", "PENDING")
            ok = state == "SUCCESS"
        else:  # check run：QUEUED / IN_PROGRESS / COMPLETED
            name = c.get("name") or "?"
            done = c.get("status") == "COMPLETED"
            ok = c.get("conclusion") == "SUCCESS"
            state = c.get("conclusion") or c.get("status") or "?"
        seen.add(name)
        if not done:
            pending.append(name)
        elif not ok:  # FAILURE / CANCELLED / TIMED_OUT / SKIPPED / NEUTRAL / … 一律不放行
            bad.append(f"{name}={state}")
    missing = [r for r in required if r not in seen]
    if bad:
        return "reject", "check 未通过: " + ", ".join(bad)
    if pending or missing:
        return "wait", f"进行中 {sorted(set(pending))}；缺失 {missing}"
    return "merge", f"全部 {len(roll)} 项 check SUCCESS（head {pr['headRefOid'][:7]}）"


def head_rollup(repo: str, head: str) -> list[dict]:
    """只返回指定 commit ``head`` 的 check-runs（转成 ``evaluate`` 需要的 CheckRun 形状）。"""
    data = gh_json("api", f"repos/{repo}/commits/{head}/check-runs?per_page=100")
    out = []
    for r in data.get("check_runs", []):
        out.append({
            "name": r.get("name"),
            "status": (r.get("status") or "").upper(),
            "conclusion": (r["conclusion"] or "").upper() if r.get("conclusion") else None,
        })
    return out


def merge_when_green(repo: str, num: int, required: list[str], timeout_min: float, dry_run: bool) -> str | None:
    """轮询到 verdict 确定或超时；返回 merge commit sha（dry-run 时为 head sha）。"""
    deadline = time.monotonic() + timeout_min * 60
    last = ""
    while True:
        pr = gh_json("pr", "view", str(num), "--repo", repo, "--json",
                     "state,baseRefName,headRefOid")
        # 2027-01-01 实测竞态：push 后 5s 内 PR.statusCheckRollup 仍返回上一 head 的 check 结果，
        # 会把新提交误判为 FAILURE reject（或反之用旧 SUCCESS 评估新 head）。
        # 改为按当前 headRefOid 精确拉取该提交的 check-runs，只评估当前 head 的检查。
        pr["statusCheckRollup"] = head_rollup(repo, pr["headRefOid"])
        verdict, note = evaluate(pr, required)
        if note != last:
            log(f"{verdict}: {note}")
            last = note
        if verdict == "reject":
            sys.exit(EXIT_RED)
        if verdict == "merge":
            head = pr["headRefOid"]
            if dry_run:
                log(f"--dry-run：可以合并 {head[:7]}，未执行")
                return head
            # --match-head-commit：评估之后 head 若又被推送，合并直接失败而不是合入未验证的提交
            subprocess.run(["gh", "pr", "merge", str(num), "--repo", repo, "--merge",
                            "--match-head-commit", head], check=True)
            after = gh_json("pr", "view", str(num), "--repo", repo, "--json", "state,mergeCommit")
            sha = (after.get("mergeCommit") or {}).get("oid", "")
            log(f"MERGED #{num} -> main {sha[:7]}（评估过的 head {head[:7]}）")
            return sha or head
        if time.monotonic() > deadline:
            log(f"超时 {timeout_min:.0f} 分钟仍未全绿：{note}")
            sys.exit(EXIT_INCOMPLETE)
        time.sleep(POLL_S)


def watch_deploy(repo: str, sha: str, timeout_min: float) -> int:
    """盯 main 上由该提交触发的 Deploy to ModelScope Studio；返回退出码。"""
    deadline = time.monotonic() + timeout_min * 60
    appear = time.monotonic() + DEPLOY_APPEAR_S
    run_id = None
    while run_id is None:
        runs = gh_json("run", "list", "--repo", repo, "--workflow", DEPLOY_WORKFLOW, "--commit", sha,
                       "--json", "databaseId", "--limit", "3")
        if runs:
            run_id = runs[0]["databaseId"]
            break
        if time.monotonic() > appear:
            log("没有触发重建 run（改动未命中 deploy 的 paths 过滤）——合并本身已成功")
            return EXIT_OK
        time.sleep(10)
    log(f"盯重建：https://github.com/{repo}/actions/runs/{run_id}")
    last = None
    while True:
        r = gh_json("run", "view", str(run_id), "--repo", repo, "--json", "status,conclusion")
        # gh CLI 返回小写 status（"completed" / "in_progress"）；统一大写后再比较
        status = str(r.get("status") or "").upper()
        if (status, r["conclusion"]) != last:
            log(f"{r['status']} {r['conclusion'] or ''}".rstrip())
            last = (status, r["conclusion"])
        if status == "COMPLETED":
            if r["conclusion"] == "success":
                log("重建成功")
                return EXIT_OK
            if r["conclusion"] == "cancelled":
                # concurrency.cancel-in-progress：被同组更新的 run 取消（2027-01-01 实测：合并后 30 秒内
                # 有人手动 workflow_dispatch 同一提交）。同一提交若已有成功的 run，线上仍是本提交
                others = gh_json("run", "list", "--repo", repo, "--workflow", DEPLOY_WORKFLOW, "--commit", sha,
                                 "--json", "databaseId,conclusion", "--limit", "5")
                ok = [x for x in others if x["databaseId"] != run_id and x["conclusion"] == "success"]
                if ok:
                    log(f"run {run_id} 被 concurrency 取消，但同一提交已由 run {ok[0]['databaseId']} 部署成功")
                    return EXIT_OK
                log(f"run {run_id} 被 concurrency 取消，且同一提交没有成功的部署 run——请人工核对后决定是否重触发")
                return EXIT_DEPLOY_RED
            log("重建失败——按约定立即 revert")
            return EXIT_DEPLOY_RED
        if time.monotonic() > deadline:
            log("盯重建超时")
            return EXIT_INCOMPLETE
        time.sleep(30)


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("pr", type=int)
    ap.add_argument("--repo", default=DEFAULT_REPO)
    ap.add_argument("--required", default=DEFAULT_REQUIRED, help="逗号分隔，必须出现的 check 名")
    ap.add_argument("--timeout-min", type=float, default=45, help="等 check 全部完成的上限")
    ap.add_argument("--deploy-timeout-min", type=float, default=35, help="盯重建的上限")
    ap.add_argument("--dry-run", action="store_true", help="只评估、不合并")
    ap.add_argument("--watch-deploy", action="store_true", help="合并后盯 main 上的重建")
    a = ap.parse_args()
    required = [r.strip() for r in a.required.split(",") if r.strip()]
    try:
        sha = merge_when_green(a.repo, a.pr, required, a.timeout_min, a.dry_run)
        if a.watch_deploy and sha:
            return watch_deploy(a.repo, sha, a.deploy_timeout_min)
    except (RuntimeError, subprocess.CalledProcessError) as e:
        # 合并已成功时盯重建出错不算合并失败：错误信息里带上 merge sha，便于人工接手
        print(f"错误：{e}", file=sys.stderr, flush=True)
        return EXIT_ERROR
    return EXIT_OK


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    sys.stderr.reconfigure(encoding="utf-8")
    sys.exit(main())
