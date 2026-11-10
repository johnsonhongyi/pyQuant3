# -*- coding: utf-8 -*-
import threading
import time
import pytest
from concurrent.futures import ThreadPoolExecutor


def test_global_favorites_shutdown_and_submit():
    import global_favorites

    # 提交一个简单任务
    fut = global_favorites.submit_favorite_write(lambda: 42)
    assert fut.result(timeout=2.0) == 42

    # 执行关闭
    global_favorites.shutdown_favorite_writer(timeout=2.0)
    assert global_favorites._favorite_write_executor is None

    # 关闭后再提交任务应按需自愈重建 executor 正常工作
    fut_after = global_favorites.submit_favorite_write(lambda: 99)
    assert fut_after.result(timeout=2.0) == 99
    assert global_favorites._favorite_write_executor is not None


def test_tk_wait_all_threads_cooperative_wait():
    from instock_MonitorTK import StockMonitorApp

    # 模拟一个协作式 daemon 线程（监听退出信号）
    stop_event = threading.Event()
    thread_exited = threading.Event()

    def worker():
        while not stop_event.is_set():
            time.sleep(0.01)
        thread_exited.set()

    t = threading.Thread(target=worker, daemon=True, name="TestDaemonWorker")
    t.start()

    # 触发退出通知
    stop_event.set()

    # 实例化无 UI 的 dummy 对象测试 wait_all_threads
    class DummyTK:
        pass
    dummy = DummyTK()
    dummy.wait_all_threads = StockMonitorApp.wait_all_threads.__get__(dummy)

    dummy.wait_all_threads(timeout=0.2)
    assert thread_exited.is_set()
