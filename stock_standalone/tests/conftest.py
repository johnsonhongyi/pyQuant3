import os
import shutil
import sys

import pytest


@pytest.fixture(scope="session", autouse=True)
def cleanup_qt_session():
    """在 Python 解释器卸载 SIP 前结束测试创建的 Qt 对象与线程。"""
    yield
    if "PyQt6.QtWidgets" not in sys.modules:
        return
    from PyQt6 import sip
    from PyQt6.QtCore import QCoreApplication, QEvent, QThreadPool
    from PyQt6.QtWidgets import QApplication

    app = QApplication.instance()
    if not isinstance(app, QApplication):
        return
    app.closeAllWindows()
    pool = QThreadPool.globalInstance()
    if not pool.waitForDone(10000):
        pytest.fail("Qt 线程池未在 10 秒内结束，保留 QApplication 以避免释放仍被使用的对象")
    for widget in app.topLevelWidgets():
        if widget.parent() is None:
            widget.deleteLater()
    QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
    app.processEvents()
    sip.delete(app)


@pytest.fixture(scope="session", autouse=True)
def hot_pool_test_state_root(tmp_path_factory):
    import ats.fusion.hot_pool as module
    previous = module._pytest_state_root
    module._pytest_state_root = str(tmp_path_factory.getbasetemp())
    yield
    module._pytest_state_root = previous


@pytest.fixture
def hot_pool_refresh():
    """测试中等待后台读取，生产 UI 不执行同步文件 I/O。"""
    def refresh(dialog):
        day = dialog.cmb_day.currentText().strip()
        target = (day, dialog.log_dir)
        for _ in range(3):
            dialog._start_hot_pool_poll(day)
            thread = dialog._hot_pool_poll_thread
            if thread is not None:
                thread.join(5)
                assert not thread.is_alive(), "热榜后台读取超时"
            dialog._finish_hot_pool_poll()
            if getattr(dialog, "_hot_pool_loaded_snapshot", ())[:2] == target:
                break
        assert getattr(dialog, "_hot_pool_loaded_snapshot", ())[:2] == target
        dialog.refresh_hot_pool()
    return refresh


@pytest.fixture(scope="session")
def hot_pool_holdout_cache():
    """真实留出集必须显式提供；缺失单独报告，不能计作验证通过。"""
    from ats.fusion.replay import DayReplay, load_minute_cache
    path = os.environ.get("HOT_POOL_HOLDOUT_CACHE", "")
    if not path:
        pytest.skip("留出实证未执行：需设置 HOT_POOL_HOLDOUT_CACHE 为冻结的分钟缓存文件")
    if not os.path.isfile(path):
        pytest.fail("指定的 HOT_POOL_HOLDOUT_CACHE 不存在")
    day = os.environ.get("HOT_POOL_HOLDOUT_DAY", "2026-11-04")
    cache = load_minute_cache(path)
    if not cache or day not in DayReplay(cache=cache).days():
        pytest.fail(f"留出缓存缺少 {day} 的有效数据")
    return cache, day


def pytest_sessionfinish(session, exitstatus):
    """测试全部通过后自动清理本次 basetemp 下的 test_* 与 .lock 临时文件；失败时保留现场。"""
    if exitstatus != 0:
        return
    factory = getattr(session.config, "_tmp_path_factory", None)
    if factory is None:
        return
    basetemp = getattr(factory, "_basetemp", None)
    if basetemp is not None and os.path.isdir(str(basetemp)):
        shutil.rmtree(str(basetemp), ignore_errors=True)
