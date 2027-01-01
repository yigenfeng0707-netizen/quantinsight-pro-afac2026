# -*- coding: utf-8 -*-
"""
财报后台引导（仅容器：QI_FIN_BOOTSTRAP=1）—— 进程级只启动一次（QI-DL-011）

此前 app.py 用 ``st.session_state`` 保证"每会话一次"，多会话会各起一个线程重复跑
scripts/build_financials.py。Streamlit 每次 rerun 都在**新的命名空间**重新执行 app.py，
其模块级变量无法跨 rerun 保留，因此"进程级一次"的锁与标志必须放在真正的 Python 模块
（本文件）里。线程仍为 daemon、后台运行，不阻塞请求路径；失败静默——绝不影响主服务。
"""

from __future__ import annotations

import logging
import os
import sys
import threading

logger = logging.getLogger(__name__)

_LOCK = threading.Lock()
_STARTED = False
STATE = {"started": False, "pid": None, "thread": None}


def is_started() -> bool:
    return _STARTED


def start_once() -> bool:
    """启动后台引导线程（若本进程尚未启动）。返回本次调用是否真正启动了线程。"""
    global _STARTED
    if _STARTED:
        return False
    with _LOCK:
        if _STARTED:
            return False
        _STARTED = True
    t = threading.Thread(target=_run, daemon=True, name="fin-bootstrap")
    t.start()
    STATE.update(started=True, pid=os.getpid(), thread=t.name)
    return True


def _run() -> None:
    try:
        import subprocess as sp
        root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        script = os.path.join(root, "scripts", "build_financials.py")
        if not os.path.exists(script):
            logger.warning("财报引导脚本不存在，跳过: %s", script)
            return
        log_path = os.path.join(root, "logs_fin_bootstrap.log")
        with open(log_path, "w", encoding="utf-8", errors="replace") as log_f:
            sp.run(
                [sys.executable, script, "--skip-if-rows", "150", "--sleep", "0.5"],
                cwd=root, stdout=log_f, stderr=sp.STDOUT, timeout=900,
            )
    except Exception as e:  # 引导失败不影响应用；财务接地自动退化为空
        logger.warning("财报引导失败（不影响应用）: %s", e)
