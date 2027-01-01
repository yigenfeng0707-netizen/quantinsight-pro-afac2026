# -*- coding: utf-8 -*-
"""MiniRacer 线程绑定守卫（``features/mini_racer_guard.py``）。

CI run 53103049646 的段错误：Streamlit 组件扫描线程触发循环 GC → 回收 akshare 留在引用环里的
MiniRacer → ``__del__`` → ``mr_free_context`` 跨线程释放 V8 → SIGSEGV。这里锁定守卫的不变量：
(0) ``features`` 包导入即装上（conftest 导入 features.* 时就该生效，不靠测试自己装）；
(1) 同线程重复构造拿到同一实例，eval / call 与 akshare「先 eval 自己的 JS 再 call」的用法正常；
(2) 线程退出时在**创建线程**上 close；
(3) 之后异线程 GC 跑到 ``__del__`` 只能是空操作（``_own_context_maker`` 已为 None）；
(4) 带参构造 ``MiniRacer(context=...)`` 与显式 ``close()`` 语义不变。

``close`` 用 monkeypatch 包一层记录 ``(线程, id(实例), 是否仍持有原生上下文, 是否异线程)``——只记 id，
记录本身不能延长实例寿命；创建线程上的 close 照常真释放，异线程且仍持有时绝不真释放（测试自身
不能制造跨线程 free）。
"""
import gc
import threading

import pytest

import py_mini_racer
from features import mini_racer_guard as guard

MiniRacer = py_mini_racer.MiniRacer

# 模块导入时守卫必须已经装好（features/__init__ 的钩子），而不是下面某个测试装的
_INSTALLED_AT_IMPORT = guard._installed

OWNER: dict[int, int] = {}


@pytest.fixture
def closes(monkeypatch):
    rec = []
    real_close = MiniRacer.close
    pinned = []  # 只在守卫失效时用：钉住 _make_context 生成器，其 finally 里就是 mr_free_context

    def recording_close(self, *a, **k):
        pending = getattr(self, "_own_context_maker", None) is not None
        foreign = OWNER.get(id(self), threading.get_ident()) != threading.get_ident()
        rec.append((threading.get_ident(), id(self), pending, foreign))
        if pending and foreign:
            pinned.append(self._own_context_maker)
            self._own_context_maker = None
            self._ctx = None
            return
        real_close(self, *a, **k)

    monkeypatch.setattr(MiniRacer, "close", recording_close)
    return rec


def make():
    mr = MiniRacer()
    OWNER[id(mr)] = threading.get_ident()
    return mr


def test_guard_installed_by_features_package_import():
    assert _INSTALLED_AT_IMPORT is True
    assert guard.install() is True  # 幂等


def test_singleton_per_thread_and_akshare_usage_pattern(closes):
    a = make()
    assert MiniRacer() is a
    assert isinstance(a, MiniRacer)
    a.eval("function f(x){return x*2}")
    assert a.call("f", 21) == 42
    # akshare 每次调用都先 eval 自己的 JS 再 call：同名函数以最后一次 eval 为准
    for mult in (3, 5):
        mr = make()
        mr.eval(f"function g(x){{return x*{mult}}}")
        assert mr.call("g", 2) == 2 * mult
    assert closes == []


def test_thread_exit_closes_on_creator_then_foreign_gc_is_noop(closes):
    info = {}
    go = threading.Event()

    def script_runner():  # Streamlit：一次脚本运行一个线程；akshare 调用抛异常后线程退出
        try:
            mr = make()
            mr.eval("function h(x){return x+1}")
            assert mr.call("h", 1) == 2
            raise RuntimeError("sealed network")
        except RuntimeError as e:
            holder = [e]  # 帧局部：frame → holder → e → traceback → frame，真正的引用环
            info["holder"] = holder  # 让扫描线程之后能放手
            info["id"], info["ident"] = id(mr), threading.get_ident()

    def scanner():  # Streamlit 组件扫描线程：环只能靠循环 GC 回收
        go.wait()
        info.pop("holder")
        gc.collect()

    # 先起扫描线程再起创建线程：Linux 会立刻复用已退出线程的 ident（CI run 53106898046 实测），
    # 若等创建线程退出后再起扫描线程，两者 get_ident() 相同，下面的线程归属断言就失真
    u = threading.Thread(target=scanner)
    u.start()
    assert u.ident != threading.get_ident()
    t = threading.Thread(target=script_runner)
    t.start()
    t.join()
    # (2) 线程退出 → 在创建线程上、真正释放；此时扫描线程还没动
    assert [(c[0], c[1], c[2], c[3]) for c in closes] == [(info["ident"], info["id"], True, False)]

    go.set()
    u.join()
    # (3) 环被异线程 GC 回收 → __del__ → close，但只能是空操作（pending=False），且确实发生在扫描线程
    assert [(c[0], c[1], c[2], c[3]) for c in closes[1:]] == [(u.ident, info["id"], False, True)]


def test_context_kwarg_path_untouched(closes):
    with py_mini_racer.mini_racer() as mr:
        assert mr is not make()
        assert mr.eval("1+1") == 2
    assert make().eval("2+2") == 4  # 单例不受 with 退出影响


def test_explicit_close_then_fresh_instance(closes):
    a = make()
    a.close()  # 同线程显式 close：真实释放，发生在创建线程
    assert closes[-1][1:] == (id(a), True, False)
    b = MiniRacer()
    assert b is not a
    assert b.eval("1+1") == 2
