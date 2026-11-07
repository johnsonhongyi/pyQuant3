import os

import pytest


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
