# -*- coding: utf-8 -*-
import datetime
import json
import os
import sys
import tempfile
from pathlib import Path
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import power_mode_bridge as pmb


def dt(y, mo, d, h, mi):
    return datetime.datetime(y, mo, d, h, mi)


def test_legacy_config_compatibility():
    cfg = {
        "enabled": True,
        "high_perf_start": "08:00",
        "high_perf_end": "15:30",
        "high_perf_days": [0, 1, 2, 3, 4],
        "use_trade_calendar": True,
        "idle_minutes": 1,
    }
    rules = pmb.normalize_schedules(cfg)
    assert len(rules) == 1
    assert rules[0]["mode"] == "normal"
    assert rules[0]["start"] == "08:00"
    assert rules[0]["end"] == "15:30"
    assert rules[0]["skip_holidays"] is True

    # 交易日盘前关键窗口（无常规规则覆盖时返回 standby，命中常规规则也返回 standby）
    st_pre = pmb.get_power_state(
        dt(2026, 12, 11, 8, 40),
        cfg=cfg,
        is_trading_fn=lambda: False,
        is_trade_day_fn=lambda d: True,
    )
    assert st_pre.mode == pmb.MODE_STANDBY

    # 交易日夜间进入 deep_low_power
    st_night = pmb.get_power_state(
        dt(2026, 12, 11, 22, 0),
        cfg=cfg,
        is_trading_fn=lambda: False,
        is_trade_day_fn=lambda d: True,
    )
    assert st_night.mode == pmb.MODE_DEEP_LOW_POWER
    assert st_night.is_low_power is True

    # 交易日盘中永远为 trading（除非显式强制低功耗规则）
    st_trade = pmb.get_power_state(
        dt(2026, 12, 11, 10, 15),
        cfg=cfg,
        is_trading_fn=lambda: True,
        is_trade_day_fn=lambda d: True,
    )
    assert st_trade.mode == pmb.MODE_TRADING
    assert st_trade.is_low_power is False


def test_lunch_eco_and_weekend_eco_three_state_mode():
    cfg = {
        "enabled": True,
        "idle_minutes": 1,
        "schedules": [
            pmb.make_preset_rule("lunch_eco"),
            pmb.make_preset_rule("weekend_eco"),
            pmb.make_preset_rule("trading_day"),
        ],
    }
    # 午休 12:00 -> deep_low_power
    st_lunch = pmb.get_power_state(
        dt(2026, 12, 11, 12, 0),
        cfg=cfg,
        is_trading_fn=lambda: False,
        is_trade_day_fn=lambda d: True,
    )
    assert st_lunch.mode == pmb.MODE_DEEP_LOW_POWER
    assert st_lunch.matched_rule == "午休节能"

    # 收盘结算关键窗 15:06 -> standby（保障 15:06 结算）
    st_eod = pmb.get_power_state(
        dt(2026, 12, 11, 15, 6),
        cfg=cfg,
        is_trading_fn=lambda: False,
        is_trade_day_fn=lambda d: True,
    )
    assert st_eod.mode == pmb.MODE_STANDBY

    # 周六 10:00 -> deep_low_power
    st_wknd = pmb.get_power_state(
        dt(2026, 12, 12, 10, 0),
        cfg=cfg,
        is_trading_fn=lambda: False,
        is_trade_day_fn=lambda d: False,
    )
    assert st_wknd.mode == pmb.MODE_DEEP_LOW_POWER
    assert st_wknd.matched_rule == "周末节能"

    # 交易日盘前 08:35 -> standby（保障 init_tdx / 盘前体检）
    st_pre = pmb.get_power_state(
        dt(2026, 12, 11, 8, 35),
        cfg=cfg,
        is_trading_fn=lambda: False,
        is_trade_day_fn=lambda d: True,
    )
    assert st_pre.mode == pmb.MODE_STANDBY


def test_runtime_state_roundtrip_and_adaptive_helpers():
    with tempfile.TemporaryDirectory() as td:
        p = Path(td) / "power_plan_runtime_state.json"
        assert pmb.write_runtime_state("low", "guid-low", "switch", "午休节能", path=p) is True
        data = json.loads(p.read_text(encoding="utf-8"))
        assert data["mode"] == "low"
        assert data["rule_name"] == "午休节能"

    with mock.patch.object(pmb, "get_power_mode", return_value=pmb.MODE_DEEP_LOW_POWER):
        assert pmb.adaptive_interval_ms(250, 2000, 10000) == 10000
        assert pmb.adaptive_interval_sec(1.0, 5.0, 15.0) == 15.0
    with mock.patch.object(pmb, "get_power_mode", return_value=pmb.MODE_TRADING):
        assert pmb.adaptive_interval_ms(250, 2000, 10000) == 250
        assert pmb.adaptive_interval_sec(1.0, 5.0, 15.0) == 1.0


def test_manager_disabled_still_uses_offhours_deep_low_power():
    cfg = {"enabled": False}
    st_wknd = pmb.get_power_state(
        dt(2026, 12, 12, 10, 0),
        cfg=cfg,
        is_trading_fn=lambda: False,
        is_trade_day_fn=lambda d: False,
    )
    assert st_wknd.mode == pmb.MODE_DEEP_LOW_POWER
    st_pre = pmb.get_power_state(
        dt(2026, 12, 11, 8, 45),
        cfg=cfg,
        is_trading_fn=lambda: False,
        is_trade_day_fn=lambda d: True,
    )
    assert st_pre.mode == pmb.MODE_STANDBY


def test_hotkey_listener_stop_sets_event_without_error():
    import hotkey_rotator
    from PyQt6.QtCore import pyqtSignal, QObject

    class _Dummy(QObject):
        sig = pyqtSignal(int)

    d = _Dummy()
    listener = hotkey_rotator.HotkeyListener(d.sig, "INFO")
    listener.stop()
    assert listener.stop_event.is_set() is True


def test_no_bare_file_path_derivation_in_bridge():
    src = Path(pmb.__file__).read_text(encoding="utf-8")
    assert "os.path.dirname(os.path.dirname" not in src
    assert "os.getcwd()" not in src


def test_get_idle_seconds_returns_non_negative_float():
    val = pmb.get_idle_seconds()
    assert isinstance(val, float)
    assert val >= 0.0


def test_tk_winmm_timer_resolution_paired_release():
    import types
    import instock_MonitorTK as mtk

    calls = []
    fake_winmm = types.SimpleNamespace(
        timeBeginPeriod=lambda ms: (calls.append(("begin", ms)), 0)[1],
        timeEndPeriod=lambda ms: (calls.append(("end", ms)), 0)[1],
    )
    app_stub = types.SimpleNamespace(_winmm_high_res_active=False)
    app_stub._sync_winmm_timer_resolution = lambda want_high_res=None: mtk.StockMonitorApp._sync_winmm_timer_resolution(app_stub, want_high_res=want_high_res)
    with mock.patch("ctypes.WinDLL", return_value=fake_winmm):
        assert mtk.StockMonitorApp._sync_winmm_timer_resolution(app_stub, want_high_res=False) is False
        assert calls == []
        assert mtk.StockMonitorApp._sync_winmm_timer_resolution(app_stub, want_high_res=True) is True
        assert mtk.StockMonitorApp._sync_winmm_timer_resolution(app_stub, want_high_res=True) is True  # 幂等
        mtk.StockMonitorApp._release_winmm_timer_resolution(app_stub)
        mtk.StockMonitorApp._release_winmm_timer_resolution(app_stub)  # 幂等
    assert calls == [("begin", 1), ("end", 1)]


def test_crypto_tide_v3_follow_power_plan_sleeps_in_deep_low_power():
    from crypto_tide_v3.config import CryptoEngineConfig
    from crypto_tide_v3.service import CryptoAutoEngineService

    with tempfile.TemporaryDirectory() as td:
        cfg = CryptoEngineConfig(follow_power_plan=True).normalized()
        svc = CryptoAutoEngineService(data_dir=Path(td), config=cfg)
        with mock.patch.object(pmb, "is_deep_low_power", return_value=True):
            assert svc._should_sleep_low_power() is True
        with mock.patch.object(pmb, "is_deep_low_power", return_value=False):
            assert svc._should_sleep_low_power() is False

        svc.set_follow_power_plan(False)
        with mock.patch.object(pmb, "is_deep_low_power", return_value=True):
            assert svc._should_sleep_low_power() is False


def test_clipboard_monitor_skips_paste_when_sequence_unchanged():
    import asyncio
    import tdx_utils

    paste_calls = []

    class _FakeClip:
        @staticmethod
        def paste():
            paste_calls.append(1)
            return "600519"

    seq = {"val": 42}

    class _FakeUser32:
        @staticmethod
        def GetClipboardSequenceNumber():
            return seq["val"]

    async def _run():
        gen = tdx_utils.get_clipboard_contents(timesleep=0.01)
        code = await asyncio.wait_for(gen.__anext__(), timeout=2.0)
        assert code == "600519"
        assert len(paste_calls) == 1
        # 序号不变时，接下来几次循环不得再调用 pyperclip.paste()
        with mock.patch.object(pmb, "adaptive_interval_sec", return_value=0.01):
            await asyncio.sleep(0.05)
        await gen.aclose()

    fake_ctypes = mock.MagicMock()
    fake_ctypes.windll.user32.GetClipboardSequenceNumber = _FakeUser32.GetClipboardSequenceNumber
    fake_ctypes.c_uint32 = int
    with mock.patch.object(tdx_utils, "pyperclip", _FakeClip), \
         mock.patch.dict(sys.modules, {"ctypes": fake_ctypes}):
        asyncio.run(_run())
    assert len(paste_calls) == 1


def test_manager_power_plan_worker_uses_stop_event_for_instant_stop():
    import webTools.window_manager.power_plan_manager as ppm

    w = ppm.PowerPlanWorker(None, get_idle=lambda: 0, get_active=lambda: "n", set_active=lambda g: True)
    assert hasattr(w, "_stop_event")
    w.stop()
    assert w._stop_event.is_set() is True


def test_manager_hotkey_thread_stop_safe():
    from webTools.window_manager.ui import ManagerHotkeyThread

    th = ManagerHotkeyThread(lambda: None)
    th.stop()
    assert th._running is False


def test_qt_interrupt_guard_uses_coarse_timer():
    from PyQt6.QtCore import Qt
    from PyQt6.QtWidgets import QApplication
    from ats.qt_interrupt import QtKeyboardInterruptGuard

    app = QApplication.instance() or QApplication([])

    class _DummyWin:
        def close(self):
            pass

    guard = QtKeyboardInterruptGuard(app, _DummyWin())
    try:
        assert guard._timer.timerType() == Qt.TimerType.CoarseTimer
        assert guard._timer.interval() >= 250
    finally:
        guard.restore()


def test_magnetic_dock_sync_interval_adaptive():
    from tk_gui_modules.magnetic_dock import MagneticDockManager

    with mock.patch.object(pmb, "get_power_mode", return_value=pmb.MODE_TRADING):
        assert MagneticDockManager._dock_sync_interval_ms() == 450
    with mock.patch.object(pmb, "get_power_mode", return_value=pmb.MODE_STANDBY):
        assert MagneticDockManager._dock_sync_interval_ms() == 2000
    with mock.patch.object(pmb, "get_power_mode", return_value=pmb.MODE_DEEP_LOW_POWER):
        assert MagneticDockManager._dock_sync_interval_ms() == 10000


def test_tdx_polling_worker_skips_in_deep_low_power_and_stops_immediately():
    import threading
    from ats.tdx_realtime_fetcher import TDXRealtimePollingWorker

    fake_fetcher = mock.MagicMock()
    worker = TDXRealtimePollingWorker(["600519"], interval_seconds=0.5)
    worker.fetcher = fake_fetcher

    with mock.patch.object(pmb, "is_deep_low_power", return_value=True):
        t = threading.Thread(target=worker.run, daemon=True)
        t.start()
        import time
        time.sleep(0.05)
        worker.stop()
        t.join(timeout=1.5)

    assert not t.is_alive()
    assert fake_fetcher.get_security_quotes_safe.call_count == 0


def test_tk_gil_monitor_breathe_backs_off_in_deep_low_power():
    from tk_gil_monitor import TkBreathingMonitor

    scheduled = []
    class _FakeRoot:
        def update_idletasks(self):
            raise AssertionError("deep_low_power should skip update_idletasks")
        def after(self, ms, fn):
            scheduled.append(ms)

    mon = TkBreathingMonitor(_FakeRoot(), heartbeat_ms=50, enabled=True, cpu_sampling=False)
    with mock.patch.object(pmb, "is_deep_low_power", return_value=True):
        mon.breathe()
    assert scheduled == [5000]


def test_magnetic_dock_start_hover_timer_resets_interval_and_coarse():
    from PyQt6.QtCore import Qt
    from tk_gui_modules.magnetic_dock import QtMagneticDockAdapter

    class _FakeTimer:
        def __init__(self):
            self._active = False
            self._interval = 2000
            self._type = None
            self.started = 0
        def isActive(self):
            return self._active
        def setTimerType(self, t):
            self._type = t
        def interval(self):
            return self._interval
        def setInterval(self, ms):
            self._interval = ms
        def start(self):
            self._active = True
            self.started += 1

    adapter = object.__new__(QtMagneticDockAdapter)
    t = _FakeTimer()
    adapter._start_hover_timer(t, only_if_inactive=True)
    assert t._type == Qt.TimerType.CoarseTimer
    assert t._interval == 100
    assert t.started == 1


def test_next_day_watch_hidden_window_still_backs_off():
    from types import SimpleNamespace
    import ats.ui.next_day_watch_dialog as ndw

    class _FakeTimer:
        def __init__(self, ms):
            self._ms = ms
        def interval(self):
            return self._ms
        def setInterval(self, ms):
            self._ms = ms

    stub = SimpleNamespace(
        auto_refresh_timer=_FakeTimer(3000),
        isVisible=lambda: False,
    )
    with mock.patch.object(ndw, "_is_market_session_active", return_value=False), \
         mock.patch.object(pmb, "is_deep_low_power", return_value=True):
        ndw.NextDayAnomalyWatchWidget._on_auto_refresh_tick(stub)
    assert stub.auto_refresh_timer.interval() == 180000


def test_sector_bidding_worker_trigger_recalc_sets_wake_event():
    import queue
    import threading
    from types import SimpleNamespace
    import sector_bidding_panel as sbp

    stub = SimpleNamespace(
        force_queue=queue.Queue(),
        _wake_event=threading.Event(),
    )
    assert not stub._wake_event.is_set()
    sbp.DataProcessWorker.trigger_recalc(stub)
    assert stub._wake_event.is_set()
    assert stub.force_queue.get_nowait() is True


def test_lunch_eco_input_active_runtime_state_elevates_to_standby():
    import datetime
    cfg = {
        "enabled": True,
        "normal_guid": "n",
        "low_guid": "l",
        "idle_minutes": 1,
        "schedules": [pmb.make_preset_rule("lunch_eco")],
    }
    lunch_dt = datetime.datetime(2026, 12, 11, 12, 0)
    # 管理器因用户操作键鼠切回 normal 时，TK/ATS 同步抬升为 standby（is_low_power=False）
    st_active = pmb.get_power_state(
        lunch_dt,
        cfg=cfg,
        is_trading_fn=lambda: False,
        is_trade_day_fn=lambda d: True,
        runtime_state={"mode": "normal", "updated_at": 9999999999.0},
    )
    assert st_active.mode == pmb.MODE_STANDBY
    assert st_active.is_low_power is False
    assert "input_active" in st_active.reason

    # 停手后管理器切回 low，TK/ATS 立刻回到 deep_low_power
    st_idle = pmb.get_power_state(
        lunch_dt,
        cfg=cfg,
        is_trading_fn=lambda: False,
        is_trade_day_fn=lambda d: True,
        runtime_state={"mode": "low", "updated_at": 9999999999.0},
    )
    assert st_idle.mode == pmb.MODE_DEEP_LOW_POWER
    assert st_idle.is_low_power is True


def test_outside_window_input_active_runtime_state_elevates_to_standby():
    import datetime
    cfg = {
        "enabled": True,
        "normal_guid": "n",
        "low_guid": "l",
        "idle_minutes": 1,
        "schedules": [pmb.make_preset_rule("trading_day")],
    }
    night_dt = datetime.datetime(2026, 12, 11, 20, 0)
    st_active = pmb.get_power_state(
        night_dt,
        cfg=cfg,
        is_trading_fn=lambda: False,
        is_trade_day_fn=lambda d: True,
        runtime_state={"mode": "normal", "updated_at": 9999999999.0},
    )
    assert st_active.mode == pmb.MODE_STANDBY
    assert st_active.is_low_power is False
    assert st_active.reason == "input_active_outside_window"

    st_idle = pmb.get_power_state(
        night_dt,
        cfg=cfg,
        is_trading_fn=lambda: False,
        is_trade_day_fn=lambda d: True,
        runtime_state={"mode": "low", "updated_at": 9999999999.0},
    )
    assert st_idle.mode == pmb.MODE_DEEP_LOW_POWER
    assert st_idle.is_low_power is True


def test_write_runtime_state_mirrors_to_shared_path():
    with tempfile.TemporaryDirectory() as td:
        primary = Path(td) / "primary" / "power_plan_runtime_state.json"
        mirror = Path(td) / "shared" / "power_plan_runtime_state.json"
        ok = pmb.write_runtime_state(
            "low",
            active_guid="LOW-GUID",
            reason="steady",
            rule_name="午休节能",
            path=primary,
            mirror_path=mirror,
            host="TEST-HOST",
        )
        assert ok is True
        assert primary.exists()
        assert mirror.exists()
        d1 = json.loads(primary.read_text(encoding="utf-8"))
        d2 = json.loads(mirror.read_text(encoding="utf-8"))
        assert d1 == d2
        assert d2["mode"] == "low"
        assert d2["host"] == "TEST-HOST"
        assert d2["rule_name"] == "午休节能"

