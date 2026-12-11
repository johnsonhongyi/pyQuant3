# -*- coding: utf-8 -*-
import os
import sys
import threading
import types
from datetime import datetime
from unittest.mock import MagicMock, patch

import pandas as pd
import pytest


def test_trim_process_working_set_and_winapi_memory_fallback():
    from sys_utils import get_process_memory_mb, trim_process_working_set

    # 构造可回收循环引用
    a = []
    a.append(a)
    del a

    res = trim_process_working_set(collect_gc=True, tag="UT-Trim")
    assert isinstance(res, dict)
    assert res["tag"] == "UT-Trim"
    assert res["collected"] >= 0
    assert res["ws_before_mb"] >= 0.0
    assert res["ws_after_mb"] >= 0.0
    if sys.platform == "win32":
        assert res["trimmed"] is True
        # 验证 psutil 不可用时 64 位 WinAPI 兜底也能准确读取 WS / Private
        with patch.dict(sys.modules, {"psutil": None}):
            ws_mb, priv_mb = get_process_memory_mb()
        assert ws_mb > 0.0
        assert priv_mb > 0.0


def test_evaluation_store_trim_clean_cache(tmp_path):
    from ats.bounded_evaluation_store import EvaluationStore

    store = EvaluationStore()
    clean_path = str(tmp_path / "clean.json")
    dirty_path = str(tmp_path / "dirty.json")

    with store._lock:
        store._cache[os.path.abspath(clean_path)] = {
            "version": None,
            "value": {"a": 1},
            "dirty": False,
            "last_write": 0.0,
        }
        store._cache[os.path.abspath(dirty_path)] = {
            "version": None,
            "value": {"b": 2},
            "dirty": True,
            "last_write": 0.0,
        }

    with patch.object(store, "flush", return_value=False) as mock_flush:
        evicted = store.trim_clean_cache(force_flush=True)

    mock_flush.assert_called_once_with(timeout_sec=2.0, require_clean=False, force=True)
    assert evicted == 1
    assert os.path.abspath(clean_path) not in store._cache
    assert os.path.abspath(dirty_path) in store._cache


def test_tdx_realtime_fetcher_reset_disconnects_stale_session():
    from ats.tdx_realtime_fetcher import TDXRealtimeFetcher

    fetcher = TDXRealtimeFetcher.__new__(TDXRealtimeFetcher)
    fetcher._conn_lock = threading.RLock()
    fetcher._dead_hosts_cooldown = {("1.2.3.4", 7709): 9999999999.0}
    fetcher._global_connect_cooldown_until = 9999999999.0
    fetcher._is_connected = True
    old_api = MagicMock()
    fetcher.api = old_api
    fetcher.current_host = ("OldHost", "1.2.3.4", 7709)
    fetcher._unlisted_or_dormant_codes = set()
    fetcher._no_quote_counts = {}
    fetcher._no_quote_last_attempt = {}
    fetcher._global_connect_fail_count = 0
    fetcher._last_server_init_warn_time = 0.0
    fetcher._last_connect_fail_warn_time = 0.0
    fetcher.add_log = MagicMock()

    def _fake_init_best(force=False):
        fetcher.current_host = ("NewHost", "5.6.7.8", 7709)

    new_api = MagicMock()
    new_api.connect.return_value = True

    with patch.object(fetcher, "_init_best_server", side_effect=_fake_init_best) as mock_init, \
         patch("ats.tdx_realtime_fetcher.TdxHq_API", return_value=new_api), \
         patch.object(fetcher, "_probe_host_alive", return_value=True) as mock_probe, \
         patch.object(fetcher, "_remember_successful_host"):
        ok = fetcher.reset_for_new_trading_day(retest=True)

    # 关键验证：必须先断开昨日残留连接，再走真实 connect() 连接到新主站而非短路返回
    assert ok is True
    old_api.disconnect.assert_called_once()
    mock_init.assert_called_once_with(force=True)
    new_api.connect.assert_called_once_with("5.6.7.8", 7709, time_out=1.2)
    mock_probe.assert_called_once_with(new_api)
    assert fetcher._is_connected is True
    assert fetcher._dead_hosts_cooldown == {}
    assert fetcher._global_connect_cooldown_until == 0.0


def test_tdx_global_cache_pool_trim_and_premarket_rollover():
    from ats.tdx_realtime_fetcher import TDXGlobalCachePool

    pool = TDXGlobalCachePool.__new__(TDXGlobalCachePool)
    pool._mutex = threading.RLock()
    pool._current_date_str = "2026-12-10"
    pool._last_rolled_date = "2026-12-10"
    pool._history_static_bars = {"000001": {"date": "2026-12-10", "days": 10, "records": []}}
    pool._multi_day_df_cache = {("000001", 10): (pd.DataFrame(), 1.0, "2026-12-10")}
    pool._incremental_intraday_pool = {
        ("000001", 10): {
            "df": pd.DataFrame([{"date": "2026-12-10", "time_only": "09:31", "close": 10.5, "bar_vol": 100.0, "bar_amt": 1050.0}]),
            "date": "2026-12-10",
            "updated_at": 1.0,
        }
    }
    pool._daily_metrics_cache = {"000001": {"metrics": {}, "updated_at": 1.0}}
    pool._quotes_cache = {"000001": ({"price": 10.0}, 1.0)}
    pool._kline_cache = {("000001", "d"): (pd.DataFrame(), 1.0)}
    pool._is_dirty = False
    pool._dirty_revision = 0

    # 1. 盘后易失缓存清理：保留静态基线与当日增量，清理临时视图缓存
    cleared = pool.trim_transient_caches()
    assert cleared == 4
    assert pool._multi_day_df_cache == {}
    assert pool._quotes_cache == {}
    assert pool._kline_cache == {}
    assert pool._daily_metrics_cache == {}
    assert ("000001", 10) in pool._incremental_intraday_pool

    # 2. 非交易日不滚动
    with patch.object(TDXGlobalCachePool, "is_trading_day", return_value=False):
        assert pool.premarket_rollover_for_new_day("2026-12-12") is False

    # 3. 交易日真实执行 _check_date_rollover（验证透传 target_day 且合并昨日增量）
    with patch.object(TDXGlobalCachePool, "is_trading_day", return_value=True), \
         patch.object(pool, "flush_to_ramdisk", return_value=True):
        assert pool.premarket_rollover_for_new_day("2026-12-11") is True

    assert pool._current_date_str == "2026-12-11"
    assert pool._last_rolled_date == "2026-12-11"
    assert pool._incremental_intraday_pool == {}
    assert pool._history_static_bars["000001"]["date"] == "2026-12-11"
    assert len(pool._history_static_bars["000001"]["records"]) == 1

    # 同日幂等
    with patch.object(TDXGlobalCachePool, "is_trading_day", return_value=True):
        assert pool.premarket_rollover_for_new_day("2026-12-11") is False


def test_codec_client_close_respects_lock_and_clears_module_caches():
    from ats import snapshot_codec

    c = snapshot_codec.CodecClient()
    fake_proc = MagicMock()
    fake_proc.poll.return_value = None
    c.process = fake_proc
    c._known_history = {"000001": b"abc"}

    # 持锁模拟在途快照写入：force=False 时绝不强杀或无锁修改 _known_history
    assert c.lock.acquire(blocking=False)
    try:
        closed = c.close(timeout=0.02, force=False)
        assert closed is False
        fake_proc.kill.assert_not_called()
        assert c._known_history == {"000001": b"abc"}
        assert c.process is fake_proc
    finally:
        c.lock.release()

    # 锁释放后优雅关闭并清空 _known_history
    assert c.close(timeout=0.5, force=False) is True
    assert c._known_history == {}
    assert c.process is None

    # 模块级缓存清理
    with snapshot_codec._COLD_HISTORY_CACHE_LOCK:
        snapshot_codec._COLD_HISTORY_CACHE[("k", 1, 2, False)] = {"000001": []}
    with snapshot_codec._OBS_CACHE_LOCK:
        snapshot_codec._OBS_JSON_BLOCK_CACHE["000001"] = (("sig",), b"{}")
    cleared = snapshot_codec.clear_module_caches()
    assert cleared >= 2
    assert len(snapshot_codec._COLD_HISTORY_CACHE) == 0
    assert len(snapshot_codec._OBS_JSON_BLOCK_CACHE) == 0


def test_capital_dragon_engine_clear_caches_and_ndw_trim_noop(tmp_path):
    from ats.capital_dragon_engine import CapitalDragonEngine
    from ats.next_day_watch_process import NextDayWatchProcess

    cde = CapitalDragonEngine.__new__(CapitalDragonEngine)
    cde._cache_lock = threading.RLock()
    cde._cached_report = {"dragon": ["000001"]}
    cde._cached_time = 123.0
    cde._cached_df_len = 5000
    cde._cached_df_first_code = "000001"
    cde._cached_input_key = ("k",)
    cde._bg_market_summary_cache = {"plain_text": "yesterday"}
    cde._bg_market_summary_ts = 123.0
    cde._big_count_cache = {"big_now": 100}
    cde._big_count_cache_ts = 123.0

    cde.clear_caches(include_summary=False)
    assert cde._cached_report == {}
    assert cde._cached_time == 0.0
    assert cde._cached_input_key is None
    assert cde._bg_market_summary_cache == {"plain_text": "yesterday"}

    cde.clear_caches(include_summary=True)
    assert cde._bg_market_summary_cache == {}
    assert cde._big_count_cache == {}

    ndw = NextDayWatchProcess(str(tmp_path))
    try:
        res = ndw.trim_memory()
        assert res["trimmed"] is False
        assert res["reason"] == "not_running"
        assert ndw._process is None
    finally:
        ndw.close()


def test_tk_eod_cleanup_rollover_init_tdx_guard_and_lunch_guard():
    import instock_MonitorTK as tk_mod

    gui = types.SimpleNamespace()
    gui._collect_bidding_detectors = types.MethodType(tk_mod.StockMonitorApp._collect_bidding_detectors, gui)
    gui._run_memory_cleanup_core = types.MethodType(tk_mod.StockMonitorApp._run_memory_cleanup_core, gui)
    gui._eod_memory_trimmed_date = None
    gui._eod_step3_done_event = None
    gui._kernel_warmup_complete = True
    gui._eod_completed_date = "2026-12-10"
    gui._eod_pulse_completed_date = "2026-12-10"
    gui._sentiment_snapshot_done_date = "2026-12-10"
    gui._last_run_date = "2026-12-10"
    gui._active_session_date = "2026-12-10"
    gui._next_day_watch_frozen_targets = {"2026-12-10", "2026-12-11"}
    gui._next_day_watch_manifest = {"target_trade_date": "2026-12-10", "codes": ["000001"]}
    gui._task_running = False
    gui.df_ui_prev = pd.DataFrame({"a": [1]})
    gui.df_daily_prev = pd.DataFrame({"a": [1]})
    gui.selector = types.SimpleNamespace(df_all_realtime=pd.DataFrame({"a": [1]}))
    gui.proc = MagicMock()
    gui._request_market_process_restart = MagicMock()
    gui.global_values = types.SimpleNamespace(getkey=MagicMock(return_value="done"))
    gui.sentiment_fsm = types.SimpleNamespace(load_latest_snapshot=MagicMock())

    # 故意设置 sector_bidding_panel=None，验证全局 racing_detector 仍被覆盖
    racing_detector = types.SimpleNamespace(
        _lock=threading.RLock(),
        _global_snap_cache={"000001": {"p": 1}},
        _meta_fingerprints={"000001": (1,)},
        _live_stash={"x": 1},
        _last_data_date="2026-12-10",
        _reset_daily_state=MagicMock(),
    )
    gui.racing_detector = racing_detector
    gui.sector_bidding_panel = None

    fake_ks = types.SimpleNamespace(_indicator_cache={"000001": {"ma": 1}}, _df_all=pd.DataFrame({"a": [1]}))
    fake_sina = MagicMock()
    fake_codec = MagicMock()

    # STEP 3 尚未结束时拒绝清理
    pending_ev = threading.Event()
    gui._eod_step3_done_event = pending_ev

    with patch("JohnsonUtil.commonTips.get_work_time", return_value=False), \
         patch("trading_kernel.kernel_service.get_kernel_service", return_value=fake_ks), \
         patch("JSONData.sina_data.Sina", return_value=fake_sina), \
         patch("JSONData.tdx_data_Day.clear_tdx_static_memory_cache") as mock_tdd_clear, \
         patch("ats.snapshot_codec.client", fake_codec), \
         patch("ats.snapshot_codec.clear_module_caches") as mock_sc_clear, \
         patch("ats.fusion.hot_pool.clear_loaded_hot_pool_cache") as mock_hp_clear, \
         patch("sys_utils.trim_process_working_set", return_value={"trimmed": True}) as mock_trim:
        assert tk_mod.StockMonitorApp._perform_eod_memory_cleanup(gui, "2026-12-10") is False
        pending_ev.set()
        gui._task_running = True
        assert tk_mod.StockMonitorApp._perform_eod_memory_cleanup(gui, "2026-12-10") is False
        gui._task_running = False
        ok = tk_mod.StockMonitorApp._perform_eod_memory_cleanup(gui, "2026-12-10")
        ok2 = tk_mod.StockMonitorApp._perform_eod_memory_cleanup(gui, "2026-12-10")

    assert ok is True
    assert ok2 is False
    assert gui._eod_memory_trimmed_date == "2026-12-10"
    assert gui._kernel_warmup_complete is False
    assert fake_ks._indicator_cache == {}
    assert fake_ks._df_all is None
    assert gui.df_ui_prev is None
    assert gui.df_daily_prev is None
    assert gui.selector.df_all_realtime is None
    fake_sina.clear_unified_cache.assert_called_once_with(force_gc=True)
    mock_tdd_clear.assert_called_once()
    mock_sc_clear.assert_called_once()
    mock_hp_clear.assert_called_once()
    fake_codec.close.assert_called_once_with(timeout=5.0, force=False)
    assert racing_detector._global_snap_cache == {}
    assert racing_detector._meta_fingerprints == {}
    assert racing_detector._live_stash == {}
    mock_trim.assert_called_once()

    # 测试 init_tdx 正在运行时绝不强杀 DataFetchProcess，而是记录延迟重启标记
    gui.global_values.getkey.return_value = "running"
    with patch("JohnsonUtil.commonTips.GlobalConfig", return_value=types.SimpleNamespace(write_all_day_date="2026-12-10")):
        rolled = tk_mod.StockMonitorApp._perform_premarket_rollover(gui, "2026-12-11", now_hm=845)

    assert rolled is True
    assert gui._active_session_date == "2026-12-11"
    assert gui._pending_premarket_proc_restart_date == "2026-12-11"
    gui._request_market_process_restart.assert_not_called()
    racing_detector._reset_daily_state.assert_called_once()
    assert racing_detector._last_data_date == "2026-12-11"
    gui.sentiment_fsm.load_latest_snapshot.assert_called_once()
    assert gui._next_day_watch_frozen_targets == {"2026-12-11"}
    assert gui._next_day_watch_manifest is None

    # 测试次日 09:20（休眠唤醒错过 09:15）仍能正常完成状态重置，且不会重启 DataFetchProcess
    gui._active_session_date = "2026-12-11"
    gui.global_values.getkey.return_value = "done"
    with patch("JohnsonUtil.commonTips.GlobalConfig", return_value=types.SimpleNamespace(write_all_day_date="2026-12-11")):
        rolled_late = tk_mod.StockMonitorApp._perform_premarket_rollover(gui, "2026-12-14", now_hm=920)
    assert rolled_late is True
    assert gui._active_session_date == "2026-12-14"
    gui._request_market_process_restart.assert_not_called()

    # 测试午间休市 (11:45) controlled_gc_loop 不清缓存也不调 trim
    gui.after = MagicMock()
    with patch("JohnsonUtil.commonTips.get_work_time", return_value=False), \
         patch("JohnsonUtil.commonTips.get_trade_date_status", return_value=True), \
         patch("JohnsonUtil.commonTips.get_now_time_int", return_value=1145), \
         patch("JohnsonUtil.commonTips.get_today", return_value="2026-12-14"), \
         patch("JSONData.sina_data.Sina") as mock_sina_cls, \
         patch("sys_utils.trim_process_working_set") as mock_trim_lunch:
        tk_mod.StockMonitorApp.controlled_gc_loop(gui)
    mock_sina_cls.assert_not_called()
    mock_trim_lunch.assert_not_called()


def test_tk_run_15_30_task_holds_task_running_until_step3_finishes():
    import instock_MonitorTK as tk_mod

    observed = {}
    gui = types.SimpleNamespace()
    gui._task_running = False
    gui._eod_completed_date = None
    gui._perform_eod_memory_cleanup = MagicMock(
        side_effect=lambda day: observed.setdefault("cleanup_task_running", gui._task_running)
    )

    def _fake_steps(today):
        observed["steps_task_running"] = gui._task_running
        return True

    gui._run_15_30_task_steps = _fake_steps
    with patch("JohnsonUtil.commonTips.get_today", return_value="2026-12-11"):
        tk_mod.StockMonitorApp.run_15_30_task(gui)

    assert observed["steps_task_running"] is True
    assert observed["cleanup_task_running"] is False
    assert gui._task_running is False
    gui._perform_eod_memory_cleanup.assert_called_once_with("2026-12-11")


def test_ats_eod_cleanup_and_premarket_rollover_real_paths():
    from ats.signal_ledger import SignalEntry, SignalLedger
    from ats.ui.main_window import ATSMainWindow

    # 使用真实 SignalLedger 验证跨日重置不会因覆盖 _today_str 而短路
    ledger = SignalLedger()
    ledger._today_str = "2026-12-10"
    e_watch = SignalEntry("000001", "平安银行", 10.0, 2.0, 1.0, "INTRADAY")
    e_watch.tier = "WATCH"
    e_radar = SignalEntry("000002", "万科A", 8.0, 1.0, 0.5, "INTRADAY")
    e_radar.tier = "RADAR"
    ledger.entries = {"000001": e_watch, "000002": e_radar}
    ledger._signal_count = 7
    ledger._notified_keys = {"000001_SURGE", "000002_OPEN"}

    fake_tide_source = MagicMock()
    fake_tide_dlg = types.SimpleNamespace(
        source=fake_tide_source,
        _worker=None,
        isVisible=lambda: False,
        is_hidden_state=True,
    )

    win = types.SimpleNamespace()
    win._run_memory_cleanup_internal = types.MethodType(ATSMainWindow._run_memory_cleanup_internal, win)
    win._eod_memory_trimmed_date = None
    win._eod_trim_in_progress = False
    win._active_session_date = "2026-12-10"
    win._is_market_session_active = lambda: False
    win.stock_history_cache = {"000001": [(1, 2)]}
    win.current_df = pd.DataFrame({"code": ["000001"]})
    win._pending_ledger_frame = pd.DataFrame({"code": ["000001"]})
    win.market_tide_dialog = fake_tide_dlg
    win._next_day_watch_process = MagicMock()
    win.history_failed_codes = {"000001": 1.0}
    win.prices_failed_codes = {"000001"}
    win._price_fail_counts = {"000001": 2}
    win._history_fail_counts = {"000001": 2}
    win._history_empty_cache_times = {"000001": 1.0}
    win._history_lock_fail_times = {"000001": 1.0}
    win._price_failure_times = {"000001": 1.0}
    win._history_failed_date = "2026-12-10"
    win._seen_manifest_day = "2026-12-10"
    win.session_snapshot = types.SimpleNamespace(load_previous_day_signals=MagicMock(return_value={}))
    win.signal_ledger = ledger
    win.next_day_watch_panel = types.SimpleNamespace(reload_all_data=MagicMock())

    fake_cde = MagicMock()
    fake_sina = MagicMock()
    fake_pool = MagicMock()
    fake_fetcher = MagicMock()

    with patch("ats.bounded_evaluation_store.evaluation_store.trim_clean_cache", return_value=5) as mock_eval_trim, \
         patch("ats.capital_dragon_engine.CapitalDragonEngine.get_instance", return_value=fake_cde), \
         patch("ats.tdx_realtime_fetcher.TDXGlobalCachePool._instance", fake_pool), \
         patch("JSONData.sina_data.Sina", return_value=fake_sina), \
         patch("JSONData.tdx_data_Day.clear_tdx_static_memory_cache") as mock_tdd_clear, \
         patch("ats.snapshot_codec.clear_module_caches") as mock_sc_clear, \
         patch("ats.fusion.hot_pool.clear_loaded_hot_pool_cache") as mock_hp_clear, \
         patch("sys_utils.trim_process_working_set", return_value={"trimmed": True}) as mock_trim:
        ok = ATSMainWindow._perform_eod_memory_cleanup(win, "2026-12-10", async_run=False)
        ok2 = ATSMainWindow._perform_eod_memory_cleanup(win, "2026-12-10", async_run=False)

    assert ok is True
    assert ok2 is False
    assert win._eod_memory_trimmed_date == "2026-12-10"
    assert win._eod_trim_in_progress is False
    mock_eval_trim.assert_called_once_with(force_flush=True)
    fake_cde.clear_caches.assert_called_once_with(include_summary=False)
    fake_pool.trim_transient_caches.assert_called_once()
    fake_tide_source.release_memory.assert_called_once()
    win._next_day_watch_process.trim_memory.assert_called_once()
    mock_tdd_clear.assert_called_once()
    mock_sc_clear.assert_called_once()
    mock_hp_clear.assert_called_once()
    fake_sina.clear_unified_cache.assert_called_once_with(force_gc=True)
    mock_trim.assert_called_once()
    assert win.stock_history_cache == {}
    assert win._pending_ledger_frame is None

    # 测试 ATS 真实盘前跨日重置路径（同步执行 _bg_tdx_reset，不 Mock threading.Thread）
    today_real = datetime.now().strftime("%Y-%m-%d")
    with patch("ats.capital_dragon_engine.CapitalDragonEngine.get_instance", return_value=fake_cde), \
         patch("ats.tdx_realtime_fetcher.TDXGlobalCachePool._instance", fake_pool), \
         patch("ats.tdx_realtime_fetcher.TDXConnectionPoolFactory.get_fetcher", return_value=fake_fetcher):
        rolled = ATSMainWindow._perform_premarket_rollover(win, today_real, async_tdx_reset=False)

    assert rolled is True
    assert win._active_session_date == today_real
    assert win.current_df is None
    assert win.history_failed_codes == {}
    assert win.prices_failed_codes == set()
    assert win._seen_manifest_day is None
    assert win._eod_memory_trimmed_date is None
    fake_cde.clear_caches.assert_any_call(include_summary=True)
    # 关键验证：真实 SignalLedger 完成了每日重置（非短路！）
    assert ledger._today_str == today_real
    assert "000002" not in ledger.entries
    assert "000001" in ledger.entries and ledger.entries["000001"].tier == "RADAR"
    assert ledger._signal_count == 0
    assert ledger._notified_keys == set()
    # 关键验证：_bg_tdx_reset 无 ImportError，真实调用了池滚动与连接重置
    fake_pool.premarket_rollover_for_new_day.assert_called_once_with(today_real)
    fake_fetcher.reset_for_new_trading_day.assert_called_once_with(retest=True)
    win.next_day_watch_panel.reload_all_data.assert_called_once()


def test_sbc_24x7_maintenance_tick():
    import run_sbc
    import time as _time

    # 1. 盘后冷启动（未经历盘中且运行不足5分钟）不触发自动清理
    cold_state = {
        "active_session_date": "2026-12-10",
        "eod_trimmed_date": None,
        "eod_trim_in_progress": False,
        "started_monotonic": _time.monotonic(),
        "saw_trading_session": False,
    }
    with patch("ats.tdx_realtime_fetcher.is_trading_time", return_value=(False, "after_close")), \
         patch("ats.tdx_realtime_fetcher.TDXGlobalCachePool.is_trading_day", return_value=True):
        assert run_sbc.sbc_24x7_maintenance_tick(
            state=cold_state,
            now_dt=datetime(2026, 12, 10, 20, 38),
            async_tdx_reset=False,
        ) == "noop"

    # 2. 经历过当日盘中会话：15:40 正常触发自动盘后清理，15:45 同日幂等跳过
    state = {
        "active_session_date": "2026-12-10",
        "eod_trimmed_date": None,
        "eod_trim_in_progress": False,
        "started_monotonic": _time.monotonic() - 3600.0,
        "saw_trading_session": True,
    }
    fake_pool = MagicMock()
    fake_fetcher = MagicMock()

    with patch("ats.tdx_realtime_fetcher.is_trading_time", return_value=(False, "after_close")), \
         patch("ats.tdx_realtime_fetcher.TDXGlobalCachePool.is_trading_day", return_value=True), \
         patch("ats.tdx_realtime_fetcher.TDXGlobalCachePool._instance", fake_pool), \
         patch("run_sbc.persist_sbc_runtime_caches", return_value=True) as mock_persist, \
         patch("JSONData.sina_data.Sina", return_value=MagicMock()), \
         patch("JSONData.tdx_data_Day.clear_tdx_static_memory_cache") as mock_tdd_clear, \
         patch("sys_utils.trim_process_working_set", return_value={"trimmed": True}) as mock_trim:
        res1 = run_sbc.sbc_24x7_maintenance_tick(
            state=state,
            now_dt=datetime(2026, 12, 10, 15, 40),
            async_tdx_reset=False,
        )
        res2 = run_sbc.sbc_24x7_maintenance_tick(
            state=state,
            now_dt=datetime(2026, 12, 10, 15, 45),
            async_tdx_reset=False,
        )

    assert res1 == "eod_trimmed"
    assert res2 == "noop"
    mock_persist.assert_called_once()
    fake_pool.trim_transient_caches.assert_called_once()
    mock_tdd_clear.assert_called_once()
    mock_trim.assert_called_once()

    # 测试 09:20（超过 09:15 窗口，模拟休眠唤醒）仍能正常触发跨日滚动
    with patch("ats.tdx_realtime_fetcher.is_trading_time", return_value=(False, "premarket")), \
         patch("ats.tdx_realtime_fetcher.TDXGlobalCachePool.is_trading_day", return_value=True), \
         patch("ats.tdx_realtime_fetcher.TDXGlobalCachePool._instance", fake_pool), \
         patch("ats.tdx_realtime_fetcher.TDXConnectionPoolFactory.get_fetcher", return_value=fake_fetcher):
        res3 = run_sbc.sbc_24x7_maintenance_tick(
            state=state,
            now_dt=datetime(2026, 12, 11, 9, 20),
            async_tdx_reset=False,
        )

    assert res3 == "premarket_rollover"
    assert state["active_session_date"] == "2026-12-11"
    assert state["eod_trimmed_date"] is None
    fake_pool.premarket_rollover_for_new_day.assert_called_once_with("2026-12-11")
    fake_fetcher.reset_for_new_trading_day.assert_called_once_with(retest=True)


def test_format_memory_cleanup_report_fields():
    from sys_utils import format_memory_cleanup_report

    rep = format_memory_cleanup_report(
        tag="UT-Manual",
        ws_before_mb=2000.0,
        ws_after_mb=500.0,
        priv_before_mb=2500.0,
        priv_after_mb=1500.0,
        collected=123,
        trimmed=True,
        elapsed_ms=85.4,
        mode="全量瘦身",
        details={"eval_evicted": 8, "tdx_pool": 16},
    )
    assert rep["freed_ws_mb"] == 1500.0
    assert rep["freed_ws_pct"] == 75.0
    assert rep["freed_priv_mb"] == 1000.0
    assert rep["freed_priv_pct"] == 40.0
    assert "WS: 2000.0 -> 500.0 MB (释放 +1500.0 MB / +75.0%)" in rep["log_line"]
    assert "eval_evicted=8, tdx_pool=16" in rep["log_line"]
    assert "WS 2000.0→500.0MB" in rep["short_summary"]


def test_tk_manual_memory_cleanup_full_live_and_ui_feedback():
    import instock_MonitorTK as tk_mod

    gui = types.SimpleNamespace()
    gui._collect_bidding_detectors = types.MethodType(tk_mod.StockMonitorApp._collect_bidding_detectors, gui)
    gui._run_memory_cleanup_core = types.MethodType(tk_mod.StockMonitorApp._run_memory_cleanup_core, gui)
    gui.manual_memory_cleanup = types.MethodType(tk_mod.StockMonitorApp.manual_memory_cleanup, gui)
    gui._task_running = False
    gui._eod_step3_done_event = None
    gui._eod_memory_trimmed_date = "2026-12-11"  # 手动清理不受幂等日期限制，可重复触发测试
    gui.df_ui_prev = pd.DataFrame({"a": [1]})
    gui.df_daily_prev = pd.DataFrame({"a": [1]})
    gui.selector = types.SimpleNamespace(df_all_realtime=pd.DataFrame({"a": [1]}))
    gui.racing_detector = types.SimpleNamespace(
        _lock=threading.RLock(),
        _global_snap_cache={"000001": {"p": 1}},
        _meta_fingerprints={},
        _live_stash={},
    )
    gui.sector_bidding_panel = None
    gui.top_mem_trim_btn = MagicMock()
    gui.status_var = MagicMock()
    gui._schedule_after = lambda _ms, fn: fn()

    fake_ks = types.SimpleNamespace(_indicator_cache={"000001": {"ma": 1}}, _df_all=pd.DataFrame({"a": [1]}))
    fake_sina = MagicMock()
    fake_codec = MagicMock()
    fake_codec.close.return_value = True

    # 1. 盘中安全模式：保留 Sina / Kernel / snapshot-worker，仅清理易失缓存并归还工作集
    with patch("JohnsonUtil.commonTips.get_work_time", return_value=True), \
         patch("sys_utils.get_process_memory_mb", side_effect=[(1200.0, 1500.0), (400.0, 1300.0)]), \
         patch("trading_kernel.kernel_service.get_kernel_service", return_value=fake_ks), \
         patch("JSONData.sina_data.Sina", return_value=fake_sina), \
         patch("JSONData.tdx_data_Day.clear_tdx_static_memory_cache"), \
         patch("ats.snapshot_codec.client", fake_codec), \
         patch("ats.snapshot_codec.clear_module_caches", return_value=3), \
         patch("ats.fusion.hot_pool.clear_loaded_hot_pool_cache", return_value=1), \
         patch("sys_utils.trim_process_working_set", return_value={"collected": 42, "trimmed": True}):
        rep_live = gui.manual_memory_cleanup(async_run=False)

    assert rep_live["ok"] is True
    assert rep_live["mode"] == "盘中安全"
    assert rep_live["ws_before_mb"] == 1200.0
    assert rep_live["ws_after_mb"] == 400.0
    assert rep_live["freed_ws_mb"] == 800.0
    assert "000001" in fake_ks._indicator_cache
    fake_sina.clear_unified_cache.assert_not_called()
    fake_codec.close.assert_not_called()

    # 2. 盘后全量瘦身模式：不受 _eod_memory_trimmed_date 阻挡，支持重复触发测试
    with patch("JohnsonUtil.commonTips.get_work_time", return_value=False), \
         patch("sys_utils.get_process_memory_mb", side_effect=[(2400.0, 2800.0), (600.0, 1900.0)]), \
         patch("trading_kernel.kernel_service.get_kernel_service", return_value=fake_ks), \
         patch("JSONData.sina_data.Sina", return_value=fake_sina), \
         patch("JSONData.tdx_data_Day.clear_tdx_static_memory_cache"), \
         patch("ats.snapshot_codec.client", fake_codec), \
         patch("ats.snapshot_codec.clear_module_caches", return_value=5), \
         patch("ats.fusion.hot_pool.clear_loaded_hot_pool_cache", return_value=2), \
         patch("sys_utils.trim_process_working_set", return_value={"collected": 88, "trimmed": True}):
        rep_full = gui.manual_memory_cleanup(async_run=False)

    assert rep_full["ok"] is True
    assert rep_full["mode"] == "全量瘦身"
    assert rep_full["freed_ws_mb"] == 1800.0
    assert fake_ks._indicator_cache == {}
    fake_sina.clear_unified_cache.assert_called_once_with(force_gc=True)
    fake_codec.close.assert_called_once_with(timeout=5.0, force=False)
    assert "WS: 2400.0 -> 600.0 MB" in rep_full["log_line"]

    # 3. 验证 UI 一键触发按钮状态恢复与状态栏统计输出
    done_ev = threading.Event()
    orig_set = gui.status_var.set

    def _track_set(text):
        orig_set(text)
        if "内存清理完成" in str(text):
            done_ev.set()

    gui.status_var.set = _track_set
    with patch("JohnsonUtil.commonTips.get_work_time", return_value=False), \
         patch("sys_utils.get_process_memory_mb", side_effect=[(1000.0, 1200.0), (300.0, 900.0)]), \
         patch("trading_kernel.kernel_service.get_kernel_service", return_value=fake_ks), \
         patch("JSONData.sina_data.Sina", return_value=fake_sina), \
         patch("JSONData.tdx_data_Day.clear_tdx_static_memory_cache"), \
         patch("ats.snapshot_codec.client", fake_codec), \
         patch("ats.snapshot_codec.clear_module_caches", return_value=0), \
         patch("ats.fusion.hot_pool.clear_loaded_hot_pool_cache", return_value=0), \
         patch("sys_utils.trim_process_working_set", return_value={"collected": 10, "trimmed": True}):
        tk_mod.StockMonitorApp.trigger_manual_memory_cleanup(gui)
        assert done_ev.wait(timeout=3.0)
    gui.top_mem_trim_btn.config.assert_any_call(state="normal", text="🧹内存")


def test_ats_manual_memory_cleanup_full_live_and_ui_feedback():
    from ats.ui.main_window import ATSMainWindow

    fake_tide_source = MagicMock()
    fake_tide_source.prune_day_models.return_value = 1
    fake_tide_dlg = types.SimpleNamespace(
        source=fake_tide_source,
        _worker=None,
        isVisible=lambda: False,
        is_hidden_state=True,
    )

    win = types.SimpleNamespace()
    win._run_memory_cleanup_internal = types.MethodType(ATSMainWindow._run_memory_cleanup_internal, win)
    win.manual_memory_cleanup = types.MethodType(ATSMainWindow.manual_memory_cleanup, win)
    win._on_manual_memory_cleanup_finished = types.MethodType(ATSMainWindow._on_manual_memory_cleanup_finished, win)
    win._eod_trim_in_progress = False
    win._eod_memory_trimmed_date = "2026-12-11"  # 手动清理不受幂等日期限制
    win.stock_history_cache = {"000001": [(1, 2)]}
    win._pending_ledger_frame = pd.DataFrame({"code": ["000001"]})
    win.market_tide_dialog = fake_tide_dlg
    win._next_day_watch_process = MagicMock()
    win._next_day_watch_process.trim_memory.return_value = {
        "trim": {"ws_before_mb": 120.0, "ws_after_mb": 40.0}
    }
    win.btn_trim_memory = MagicMock()
    fake_sb = MagicMock()
    win.statusBar = lambda: fake_sb

    fake_cde = MagicMock()
    fake_pool = MagicMock()
    fake_pool.trim_transient_caches.return_value = 12
    fake_sina = MagicMock()

    # 1. 盘中安全模式：保留 stock_history_cache / Sina / TDXGlobalCachePool，仅裁剪潮汐历史日与安全缓存
    win._is_market_session_active = lambda: True
    with patch("sys_utils.get_process_memory_mb", side_effect=[(3000.0, 3500.0), (1400.0, 3100.0)]), \
         patch("ats.bounded_evaluation_store.evaluation_store.trim_clean_cache", return_value=4) as mock_eval_trim, \
         patch("ats.capital_dragon_engine.CapitalDragonEngine.get_instance", return_value=fake_cde), \
         patch("ats.tdx_realtime_fetcher.TDXGlobalCachePool._instance", fake_pool), \
         patch("JSONData.sina_data.Sina", return_value=fake_sina), \
         patch("ats.snapshot_codec.clear_module_caches", return_value=6), \
         patch("ats.fusion.hot_pool.clear_loaded_hot_pool_cache", return_value=2), \
         patch("sys_utils.trim_process_working_set", return_value={"collected": 55, "trimmed": True}):
        rep_live = win.manual_memory_cleanup(async_run=False)

    assert rep_live["ok"] is True
    assert rep_live["mode"] == "盘中安全"
    assert rep_live["freed_ws_mb"] == 1600.0
    mock_eval_trim.assert_called_once_with(force_flush=False)
    assert "000001" in win.stock_history_cache
    fake_tide_source.prune_day_models.assert_called_once()
    fake_tide_source.release_memory.assert_not_called()
    fake_pool.trim_transient_caches.assert_not_called()
    fake_sina.clear_unified_cache.assert_not_called()

    # 2. 盘后全量模式 + UI 槽函数回调验证
    win._is_market_session_active = lambda: False
    with patch("sys_utils.get_process_memory_mb", side_effect=[(5200.0, 6100.0), (1100.0, 2900.0)]), \
         patch("ats.bounded_evaluation_store.evaluation_store.trim_clean_cache", return_value=9) as mock_eval_trim2, \
         patch("ats.capital_dragon_engine.CapitalDragonEngine.get_instance", return_value=fake_cde), \
         patch("ats.tdx_realtime_fetcher.TDXGlobalCachePool._instance", fake_pool), \
         patch("JSONData.sina_data.Sina", return_value=fake_sina), \
         patch("JSONData.tdx_data_Day.clear_tdx_static_memory_cache"), \
         patch("ats.snapshot_codec.clear_module_caches", return_value=6), \
         patch("ats.fusion.hot_pool.clear_loaded_hot_pool_cache", return_value=2), \
         patch("sys_utils.trim_process_working_set", return_value={"collected": 99, "trimmed": True}):
        rep_full = win.manual_memory_cleanup(async_run=False, on_done=win._on_manual_memory_cleanup_finished)

    assert rep_full["ok"] is True
    assert rep_full["mode"] == "全量瘦身"
    assert rep_full["freed_ws_mb"] == 4100.0
    assert rep_full["details"]["ndw_ws"] == "120.0->40.0MB"
    mock_eval_trim2.assert_called_once_with(force_flush=True)
    fake_tide_source.release_memory.assert_called_once()
    fake_pool.trim_transient_caches.assert_called_once()
    win.btn_trim_memory.setEnabled.assert_called_with(True)
    win.btn_trim_memory.setText.assert_called_with("🧹内存")
    fake_sb.showMessage.assert_called_once()
    assert "WS 5200.0→1100.0MB" in fake_sb.showMessage.call_args[0][0]


def test_sbc_and_ipo_adaptive_cross_process_trim_roundtrip(tmp_path):
    import run_sbc
    from ats.ui import ipo_detector_ipc
    from ats.ui.sbc_launcher import SBCProcessManager

    # 1. SBC 未启动时自适应返回空列表（不拉起子进程）
    mgr = SBCProcessManager.__new__(SBCProcessManager)
    mgr._procs = {}
    mgr._inline_holdings_windows = []
    assert mgr.trim_all_processes(full_eod=True, timeout=0.5) == []

    # 2. SBC 存活时通过文件信令完成清理并回传前后统计
    req_path = str(tmp_path / "sbc_hold.trim.request")
    res_path = req_path + ".result.json"
    fake_proc = MagicMock()
    fake_proc.poll.return_value = None
    fake_proc.pid = 28944
    fake_proc._sbc_trim_path = req_path
    fake_proc._sbc_trim_result_path = res_path
    mgr._procs = {"__holdings_launcher__": fake_proc}

    def _responder():
        import time as _t
        deadline = _t.monotonic() + 2.0
        while _t.monotonic() < deadline:
            if os.path.isfile(req_path):
                with patch("sys_utils.get_process_memory_mb", side_effect=[(960.0, 810.0), (210.0, 420.0)]), \
                     patch("run_sbc.persist_sbc_runtime_caches", return_value=True), \
                     patch("JSONData.sina_data.Sina", return_value=MagicMock()), \
                     patch("JSONData.tdx_data_Day.clear_tdx_static_memory_cache"), \
                     patch("sys_utils.trim_process_working_set", return_value={"collected": 30, "trimmed": True}):
                    run_sbc._poll_sbc_trim_request(req_path=req_path, async_run=False)
                return
            _t.sleep(0.02)

    t_sbc = threading.Thread(target=_responder, daemon=True)
    t_sbc.start()
    sbc_results = mgr.trim_all_processes(full_eod=True, timeout=2.5)
    t_sbc.join(timeout=2.0)

    assert len(sbc_results) == 1
    assert sbc_results[0]["name"] == "SBC-Hold"
    assert sbc_results[0]["pid"] == os.getpid()
    assert sbc_results[0]["ws_before_mb"] == 960.0
    assert sbc_results[0]["ws_after_mb"] == 210.0
    assert sbc_results[0]["freed_ws_mb"] == 750.0

    # 3. IPO 检测工具未启动时直接返回 None
    ipc_file = str(tmp_path / "ipo_detector_ipc.json")
    with patch("ats.ui.ipo_detector_ipc.get_ipo_detector_ipc_file", return_value=ipc_file), \
         patch("ats.ui.ipo_detector_ipc.is_ipo_detector_alive", return_value=False):
        assert ipo_detector_ipc.request_ipo_detector_memory_trim(full_eod=True, timeout=0.3) is None

    # 4. IPO 检测工具存活时完成 IPC 清理回传
    def _ipo_responder():
        import time as _t
        deadline = _t.monotonic() + 2.0
        while _t.monotonic() < deadline:
            req = ipo_detector_ipc.pop_trim_memory_request()
            if req:
                ipo_detector_ipc.report_ipo_detector_trim_result(
                    req["req_id"],
                    {"ok": True, "pid": 31234, "ws_before_mb": 320.0, "ws_after_mb": 110.0, "priv_before_mb": 350.0, "priv_after_mb": 180.0},
                )
                return
            _t.sleep(0.02)

    with patch("ats.ui.ipo_detector_ipc.get_ipo_detector_ipc_file", return_value=ipc_file), \
         patch("ats.ui.ipo_detector_ipc.is_ipo_detector_alive", return_value=True):
        t_ipo = threading.Thread(target=_ipo_responder, daemon=True)
        t_ipo.start()
        ipo_res = ipo_detector_ipc.request_ipo_detector_memory_trim(full_eod=True, timeout=2.5)
        t_ipo.join(timeout=2.0)

    assert ipo_res is not None
    assert ipo_res["ok"] is True
    assert ipo_res["ws_before_mb"] == 320.0
    assert ipo_res["ws_after_mb"] == 110.0


def test_ats_and_tk_multiprocess_unified_stats_aggregation():
    import instock_MonitorTK as tk_mod
    from ats.ui.main_window import ATSMainWindow

    # 1. ATS 聚合主进程 + 3 个活跃子进程 (NextDayWatch + SBC-Hold + IPO-Detector)
    win = types.SimpleNamespace()
    win._run_memory_cleanup_internal = types.MethodType(ATSMainWindow._run_memory_cleanup_internal, win)
    win.manual_memory_cleanup = types.MethodType(ATSMainWindow.manual_memory_cleanup, win)
    win._is_market_session_active = lambda: False
    win._eod_trim_in_progress = False
    win.stock_history_cache = {}
    win._next_day_watch_process = MagicMock()
    win._next_day_watch_process.trim_memory.return_value = {
        "pid": 1111,
        "trim": {"ws_before_mb": 200.0, "ws_after_mb": 80.0, "priv_before_mb": 210.0, "priv_after_mb": 100.0},
    }

    fake_sbc_res = [{"name": "SBC-Hold", "pid": 2222, "ok": True, "ws_before_mb": 960.0, "ws_after_mb": 260.0, "priv_before_mb": 810.0, "priv_after_mb": 400.0}]
    fake_ipo_res = {"name": "IPO-Detector", "pid": 3333, "ok": True, "ws_before_mb": 300.0, "ws_after_mb": 100.0, "priv_before_mb": 320.0, "priv_after_mb": 150.0}

    with patch("sys_utils.get_process_memory_mb", side_effect=[(5000.0, 6000.0), (1500.0, 3200.0)]), \
         patch("ats.bounded_evaluation_store.evaluation_store.trim_clean_cache", return_value=3), \
         patch("ats.capital_dragon_engine.CapitalDragonEngine.get_instance", return_value=MagicMock()), \
         patch("ats.tdx_realtime_fetcher.TDXGlobalCachePool._instance", None), \
         patch("JSONData.sina_data.Sina", return_value=MagicMock()), \
         patch("JSONData.tdx_data_Day.clear_tdx_static_memory_cache"), \
         patch("ats.snapshot_codec.clear_module_caches", return_value=0), \
         patch("ats.fusion.hot_pool.clear_loaded_hot_pool_cache", return_value=0), \
         patch("ats.ui.sbc_launcher.trim_all_sbc_processes", return_value=fake_sbc_res), \
         patch("ats.ui.ipo_detector_ipc.request_ipo_detector_memory_trim", return_value=fake_ipo_res), \
         patch("sys_utils.trim_process_working_set", return_value={"collected": 50, "trimmed": True}):
        ats_rep = win.manual_memory_cleanup(async_run=False)

    assert ats_rep["ok"] is True
    assert len(ats_rep["subprocesses"]) == 3
    # 总释放 = 主进程 (5000-1500=3500) + NDW (120) + SBC (700) + IPO (200) = 4520.0 MB
    assert ats_rep["total_ws_before_mb"] == 6460.0
    assert ats_rep["total_ws_after_mb"] == 1940.0
    assert ats_rep["total_freed_ws_mb"] == 4520.0
    assert "子进程(3个活跃)" in ats_rep["log_line"]
    assert "SBC-Hold(PID=2222)" in ats_rep["log_line"]
    assert "IPO-Detector(PID=3333)" in ats_rep["log_line"]
    assert "总释放 +4520.0MB" in ats_rep["log_line"]

    # 2. TK 聚合主进程 + 存活 DataFetchProcess 共享字典 IPC 清理
    store = {"tdx.init.status": "done"}

    class _FakeGV:
        def getkey(self, k, default=None):
            return store.get(k, default)

        def setkey(self, k, v):
            store[k] = v
            if k == "mem_trim.req_id":
                store["mem_trim.result"] = {
                    "req_id": v,
                    "ok": True,
                    "name": "DataFetchProcess",
                    "pid": 4444,
                    "ws_before_mb": 800.0,
                    "ws_after_mb": 200.0,
                    "priv_before_mb": 900.0,
                    "priv_after_mb": 350.0,
                }
                store["mem_trim.ack_id"] = v

    gui = types.SimpleNamespace()
    gui._collect_bidding_detectors = types.MethodType(tk_mod.StockMonitorApp._collect_bidding_detectors, gui)
    gui._run_memory_cleanup_core = types.MethodType(tk_mod.StockMonitorApp._run_memory_cleanup_core, gui)
    gui.manual_memory_cleanup = types.MethodType(tk_mod.StockMonitorApp.manual_memory_cleanup, gui)
    gui._task_running = False
    gui._eod_step3_done_event = None
    gui.racing_detector = None
    gui.sector_bidding_panel = None
    gui.proc = MagicMock()
    gui.proc.is_alive.return_value = True
    gui.global_values = _FakeGV()

    fake_codec = MagicMock()
    fake_codec.process = None
    fake_codec.close.return_value = True

    with patch("JohnsonUtil.commonTips.get_work_time", return_value=False), \
         patch("sys_utils.get_process_memory_mb", side_effect=[(4500.0, 5800.0), (1200.0, 2900.0)]), \
         patch("trading_kernel.kernel_service.get_kernel_service", return_value=types.SimpleNamespace(_indicator_cache={}, _df_all=None)), \
         patch("JSONData.sina_data.Sina", return_value=MagicMock()), \
         patch("JSONData.tdx_data_Day.clear_tdx_static_memory_cache"), \
         patch("ats.snapshot_codec.client", fake_codec), \
         patch("ats.snapshot_codec.clear_module_caches", return_value=0), \
         patch("ats.fusion.hot_pool.clear_loaded_hot_pool_cache", return_value=0), \
         patch("sys_utils.trim_process_working_set", return_value={"collected": 70, "trimmed": True}):
        tk_rep = gui.manual_memory_cleanup(async_run=False)

    assert tk_rep["ok"] is True
    assert tk_rep["details"]["fetch_proc"] == "trimmed"
    assert tk_rep["total_ws_before_mb"] == 5300.0
    assert tk_rep["total_ws_after_mb"] == 1400.0
    assert tk_rep["total_freed_ws_mb"] == 3900.0
    assert "DataFetchProcess(PID=4444)" in tk_rep["log_line"]
    assert "总释放 +3900.0MB" in tk_rep["log_line"]


def test_auto_eod_gate_and_zero_cold_import_guard():
    import time as _time
    from sys_utils import clear_loaded_heavy_caches, should_trigger_auto_eod_memory_cleanup

    now_m = _time.monotonic()
    # 1. 冷启动刚过 10s：拒绝自动清理
    ok, reason = should_trigger_auto_eod_memory_cleanup(
        started_at_monotonic=now_m - 10.0,
        saw_trading_session=False,
        ws_threshold_mb=600.0,
        priv_threshold_mb=800.0,
        min_uptime_sec=300.0,
    )
    assert ok is False and reason.startswith("cold_start_grace")

    # 2. 运行满 10 分钟但内存低水位（184 MB / 220 MB）：拒绝自动清理
    with patch("sys_utils.get_process_memory_mb", return_value=(184.4, 220.3)):
        ok_low, reason_low = should_trigger_auto_eod_memory_cleanup(
            started_at_monotonic=now_m - 600.0,
            saw_trading_session=False,
            ws_threshold_mb=600.0,
            priv_threshold_mb=800.0,
            min_uptime_sec=300.0,
        )
    assert ok_low is False and reason_low.startswith("low_mem")

    # 3. 运行满 10 分钟且内存高水位（720 MB WS）：触发自动清理
    with patch("sys_utils.get_process_memory_mb", return_value=(720.0, 750.0)):
        ok_high, reason_high = should_trigger_auto_eod_memory_cleanup(
            started_at_monotonic=now_m - 600.0,
            saw_trading_session=False,
            ws_threshold_mb=600.0,
            priv_threshold_mb=800.0,
            min_uptime_sec=300.0,
        )
    assert ok_high is True and reason_high.startswith("high_mem")

    # 4. 经历过当日盘中会话：直接放行盘后自动清理
    ok_post, reason_post = should_trigger_auto_eod_memory_cleanup(
        started_at_monotonic=now_m - 10.0,
        saw_trading_session=True,
    )
    assert ok_post is True and reason_post == "post_session"

    # 5. 零反向导入：模块不在 sys.modules 时绝不触发导入，返回空明细
    saved = {}
    target_mods = ("JSONData.sina_data", "JSONData.tdx_data_Day", "ats.snapshot_codec", "ats.fusion.hot_pool")
    for m in target_mods:
        if m in sys.modules:
            saved[m] = sys.modules.pop(m)
    try:
        details = clear_loaded_heavy_caches()
        assert details == {}
        for m in target_mods:
            assert m not in sys.modules
    finally:
        sys.modules.update(saved)

    # 6. Sina 已导入但 _MEM_CACHE/_LOADING_ST/_SINA_MI_CACHE 全空时，不冷构造 Sina()
    class _EmptySina:
        _MEM_CACHE = {}
        _LOADING_ST = {}
        instantiated = False

        def __init__(self, readonly=False):
            _EmptySina.instantiated = True

    fake_sina_mod = types.SimpleNamespace(Sina=_EmptySina)
    with patch.dict(sys.modules, {"JSONData.sina_data": fake_sina_mod, "JSONData.tdx_hdf5_api": types.SimpleNamespace(_SINA_MI_CACHE={})}):
        d_empty = clear_loaded_heavy_caches(include_sina=True, include_tdx_static=False, include_codec=False, include_hot_pool=False)
    assert d_empty == {}
    assert _EmptySina.instantiated is False


def test_ipo_premarket_rollover_and_post_eod_no_weekend_repeat():
    """验证 IPO 子进程跨交易日重置、盘后清理后清零 _saw_trading_session 杜绝整晚/周末重复 GC，以及 SBC 跨日窗口刷新与 TWAP 缓存释放。"""
    import time as _time
    import datetime as _dt
    import run_sbc
    import instock_MonitorTK as tk_mod
    from ats.ui.ipo_subnew_detector_dialog import IPOSubnewDetectorDialog

    # 1) IPO 子进程跨交易日 rollover
    fake_pool = MagicMock()
    fake_fetcher = MagicMock()
    fake_tdx_mod = types.SimpleNamespace(
        TDXGlobalCachePool=types.SimpleNamespace(_instance=fake_pool),
        TDXConnectionPoolFactory=types.SimpleNamespace(get_fetcher=lambda: fake_fetcher),
    )
    ipo_obj = types.SimpleNamespace(
        ipc_df={"stale": 1},
        _active_session_date="2026-12-11",
        _eod_memory_trimmed_date="2026-12-11",
        _saw_trading_session=True,
    )
    with patch.dict(sys.modules, {"ats.tdx_realtime_fetcher": fake_tdx_mod}):
        rolled = IPOSubnewDetectorDialog._perform_ipo_premarket_rollover(ipo_obj, "2026-12-14", async_tdx_reset=False)
    assert rolled is True
    assert ipo_obj.ipc_df is None
    assert ipo_obj._active_session_date == "2026-12-14"
    assert ipo_obj._eod_memory_trimmed_date is None
    assert ipo_obj._saw_trading_session is False
    fake_pool.premarket_rollover_for_new_day.assert_called_once_with("2026-12-14")
    fake_fetcher.reset_for_new_trading_day.assert_called_once_with(retest=True)

    # 2) SBC 盘后 EOD 清理后清零 saw_trading_session，且跨日 rollover 通知活跃窗口刷新
    st = {
        "active_session_date": "2026-12-11",
        "eod_trimmed_date": None,
        "eod_trim_in_progress": False,
        "started_monotonic": _time.monotonic() - 10.0,
        "saw_trading_session": True,
    }
    with patch("ats.tdx_realtime_fetcher.is_trading_time", return_value=(False, "")), \
         patch("ats.tdx_realtime_fetcher.TDXGlobalCachePool.is_trading_day", return_value=True), \
         patch.object(run_sbc, "run_sbc_memory_cleanup", return_value={"ok": True}):
        res_eod = run_sbc.sbc_24x7_maintenance_tick(state=st, now_dt=_dt.datetime(2026, 12, 11, 15, 40), async_tdx_reset=False)
    assert res_eod == "eod_trimmed"
    assert st["eod_trimmed_date"] == "2026-12-11"
    assert st["saw_trading_session"] is False

    with patch("ats.tdx_realtime_fetcher.is_trading_time", return_value=(False, "")), \
         patch("ats.tdx_realtime_fetcher.TDXGlobalCachePool.is_trading_day", return_value=True), \
         patch.object(run_sbc, "_notify_open_sbc_windows_new_day", return_value=2) as mock_notify_win, \
         patch("ats.tdx_realtime_fetcher.TDXGlobalCachePool._instance", None), \
         patch("ats.tdx_realtime_fetcher.TDXConnectionPoolFactory.get_fetcher", return_value=None):
        res_roll = run_sbc.sbc_24x7_maintenance_tick(state=st, now_dt=_dt.datetime(2026, 12, 14, 8, 35), async_tdx_reset=False)
    assert res_roll == "premarket_rollover"
    mock_notify_win.assert_called_once()

    # 3) TK EOD 清理释放 MinuteKlineCache._twap_stats_cache 并清零 _saw_trading_session
    gui = types.SimpleNamespace(
        _eod_memory_trimmed_date=None,
        _saw_trading_session=True,
        _task_running=False,
        _eod_step3_done_event=None,
        racing_detector=None,
        sector_bidding_panel=None,
        proc=None,
        global_values=None,
        kline_cache=types.SimpleNamespace(_twap_stats_cache={"000001": (1, 2, 3, 4, ())}, _lock=threading.Lock()),
    )
    gui._collect_bidding_detectors = types.MethodType(tk_mod.StockMonitorApp._collect_bidding_detectors, gui)
    gui._run_memory_cleanup_core = types.MethodType(tk_mod.StockMonitorApp._run_memory_cleanup_core, gui)
    with patch("JohnsonUtil.commonTips.get_work_time", return_value=False), \
         patch("sys_utils.get_process_memory_mb", side_effect=[(800.0, 900.0), (200.0, 300.0)]), \
         patch("sys_utils.clear_loaded_heavy_caches", return_value={}), \
         patch("sys_utils.trim_process_working_set", return_value={"collected": 10, "trimmed": True}):
        ok_tk = tk_mod.StockMonitorApp._perform_eod_memory_cleanup(gui, "2026-12-11")
    assert ok_tk is True
    assert gui._saw_trading_session is False
    assert gui.kline_cache._twap_stats_cache == {}
    assert gui._last_memory_cleanup_report["details"]["twap_stats"] == 1
