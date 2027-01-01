# -*- coding: utf-8 -*-
"""MiniRacer 线程绑定守卫：V8 上下文只在创建线程上释放，且永不由 GC 触发。

背景（2027-01-01，CI run 53103049646 unit-tests 段错误，exit 139）：akshare 在约 80 处函数体内
临时 ``py_mini_racer.MiniRacer()``（同花顺板块 / 资金流、巨潮、新浪签名解密等），每次调用新建一个
V8 isolate。调用正常返回时引用计数归零，``__del__`` 在**同一线程**释放——安全；调用抛异常
（密封网络 / 限流 / 超时）时，traceback 把 akshare 的帧锁进引用环，释放要等下一次循环 GC，而 GC
可在**任意线程**触发。那次是 Streamlit 1.69 的组件扫描线程在 ``importlib.metadata`` 扫描途中触发
GC → ``MiniRacer.__del__`` → ``close()`` → ``mr_free_context`` → SIGSEGV。线上 ``app.py`` 的
``ak.stock_fund_flow_*`` 走的正是 ``stock_fund_flow.py`` 的 MiniRacer 路径，Streamlit 又有脚本线程
加多个后台线程——同一种潜在崩溃。

做法：``MiniRacer()`` 改为**每线程一个实例**，由 ``threading.local`` 持有；线程退出时在**创建线程上**
显式 ``close()``（CPython 在线程自身的 ThreadState 清理中释放 thread-local 值）。库的 ``close()``
本身幂等（先把 ``_own_context_maker`` 置 None 再释放），所以之后任何线程的 GC 再跑到 ``__del__``
都是空操作——原生释放永不跨线程。内存有界：每个活跃线程最多一个 isolate，线程结束即释放；Streamlit
每次脚本运行新起线程，不会累积。带参构造 ``MiniRacer(context=...)``（库自带 ``mini_racer()`` 上下文
管理器）不走单例。若单例首次在某 async 上下文里创建，py_mini_racer 会把它绑到当时运行中的 loop
（``setTimeout`` 回调走该 loop）；akshare 只用 eval / call，不依赖 setTimeout，无影响。

接入：``features/__init__`` 在任何 ``features.*`` 模块导入前调用 ``install()``，页面 / 脚本 /
测试无论从哪个入口进来都覆盖到；``data_pipeline.py``（不经 features、且用线程池采集）自行再调一次。
守卫直接改类而非模块属性，所以 akshare 里 ``from py_mini_racer import MiniRacer`` 的提前绑定也一并
生效，与导入顺序无关。
"""
from __future__ import annotations

import threading
from contextlib import suppress
from typing import Any

_installed = False
_lock = threading.Lock()
_local = threading.local()
_ORIG: dict[str, Any] = {}


class _Slot:
    """每个线程一份；只被 thread-local 字典引用，所以 ``__del__`` 必然在该线程自身退出、
    CPython 清理其 ThreadState 时运行——这是唯一执行 V8 释放的地方。"""

    __slots__ = ("mr", "owner")

    def __init__(self) -> None:
        self.mr: Any = None
        self.owner = threading.get_ident()

    def __del__(self) -> None:
        mr, self.mr = self.mr, None
        # 只在创建线程上释放。异线程只会出现在解释器退出时清理 daemon 线程的 ThreadState：
        # 那时宁可让 isolate 随进程消亡，也不跨线程 free
        if mr is not None and threading.get_ident() == self.owner:
            with suppress(Exception):
                mr.close()


def _slot() -> _Slot:
    s = getattr(_local, "slot", None)
    if s is None:
        s = _local.slot = _Slot()
    return s


def install() -> bool:
    """把 ``py_mini_racer.MiniRacer()`` 的无参构造改为线程绑定单例。幂等、线程安全；未装 py_mini_racer 时返回 False。"""
    global _installed
    with _lock:
        if _installed:
            return True
        try:
            import py_mini_racer
        except ImportError:  # 没有 akshare 的精简环境：无事可做
            return False

        cls = py_mini_racer.MiniRacer
        real_new, real_init = cls.__new__, cls.__init__
        _ORIG.update(new=real_new, init=real_init)

        def guarded_new(kls, *args: Any, **kwargs: Any):
            if args or kwargs:  # MiniRacer(context=...)：库自带 mini_racer() 的路径，原样构造
                return real_new(kls)
            s = _slot()
            mr = s.mr
            # 首次；或已被显式 close() / with 退出（py_mini_racer 0.14.1：close 后 _ctx 为 None）
            if mr is None or getattr(mr, "_ctx", None) is None:
                mr = real_new(kls)
                real_init(mr)
                s.mr = mr
            return mr

        def guarded_init(self: Any, context: Any = None) -> None:
            if getattr(self, "_qi_thread_bound", False):
                return  # 单例再次投递：不重建底层上下文（否则会覆盖并丢掉上一个 ctx）
            self._qi_thread_bound = True
            real_init(self, context)

        cls.__new__ = guarded_new
        cls.__init__ = guarded_init
        _installed = True
        return True
