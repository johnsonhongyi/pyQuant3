# -*- coding: utf-8 -*-
"""Regression and contract tests for live-trading CPU stutter, IPC version skip, and popup/voice sync fixes."""
from __future__ import annotations

import ast
from contextlib import contextmanager
import json
import os
import pickle
from pathlib import Path
import struct
import threading
import time
from types import MethodType, SimpleNamespace
from unittest.mock import Mock

import pandas as pd


ROOT = Path(__file__).resolve().parent.parent


def _extract_method(rel_path: str, class_name: str, method_name: str, **extra_ns):
    source = (ROOT / rel_path).read_text(encoding="utf-8")
    tree = ast.parse(source, filename=rel_path)
    cls_node = next(n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == class_name)
    fn_node = next(n for n in cls_node.body if isinstance(n, ast.FunctionDef) and n.name == method_name)
    mod = ast.Module(body=[fn_node], type_ignores=[])
    ns = dict(extra_ns)
    exec(compile(mod, rel_path, "exec"), ns)
    fn = ns[method_name]
    return fn.__func__ if isinstance(fn, staticmethod) else fn


def test_tide_voice_respects_mute_quote_age_and_trading_session(monkeypatch):
    from ats.fusion import tide_voice

    now = time.mktime(time.strptime('2026-11-27 10:00', '%Y-%m-%d %H:%M'))
    clock = SimpleNamespace(time=lambda: now, localtime=time.localtime, strftime=time.strftime)
    announce = _extract_method('stock_live_strategy.py', 'StockLiveStrategy', '_announce_tide_confirmation',
                               time=clock)
    sent = []
    manager = SimpleNamespace()
    monkeypatch.setattr(tide_voice, 'announce_confirmation', lambda *args: sent.append(args))
    strategy = SimpleNamespace(_is_stopping=False, voice_enabled=True,
                               voice_announcer=SimpleNamespace(manager=manager))
    event = SimpleNamespace(code='688037', name='芯源微', trigger_price=10.05,
                            wave_id='B:8', state='SHADOW_ENTRY')
    announce(strategy, event, now - 5)
    announce(strategy, event, now - 26)
    strategy.voice_enabled = False
    announce(strategy, event, now)
    strategy.voice_enabled = True
    now += 90 * 60
    announce(strategy, event, now)
    assert sent == [(manager, event, '2026-11-27', now - 90 * 60 - 5)]


def test_next_day_watch_history_index_caches_trade_day_intervals(tmp_path, monkeypatch):
    import next_day_anomaly_watch as watch
    from JohnsonUtil import commonTips as cct

    watch._HISTORY_INDEX_CACHE.clear()
    watch._TRADE_DAY_INTERVAL_CACHE.clear()

    data_dir = str(tmp_path)
    day1 = "2026-11-16"
    day2 = "2026-11-17"
    asof = "2026-11-19"

    for d in (day1, day2):
        candidates = [{"code": f"60000{i}", "strategy_id": "s1", "followup_trading_days": 3} for i in range(50)]
        watch._atomic_json(os.path.join(data_dir, f"next_day_anomaly_watch_{d}.json"),
                           {"target_trade_date": d, "candidates": candidates})
        watch._atomic_json(os.path.join(data_dir, f"next_day_anomaly_eval_{d}.json"), {
            "schema_version": 1,
            "target_trade_date": d,
            "candidates": {
                "600000:s1": {
                    "candidate": {"status": "WATCHING"},
                    "events": [{"type": "DAY_MISS"}, {"type": "NEXT_DAY_WATCH_CONFIRM", "event_id": f"e_{d}", "delivered": False}],
                }
            },
        })

    calls = []
    orig_interval = cct.a_trade_calendar.get_trade_days_interval

    def counted_interval(s, e):
        calls.append((s, e))
        return orig_interval(s, e)

    monkeypatch.setattr(cct.a_trade_calendar, "get_trade_days_interval", counted_interval)

    for _ in range(5):
        cohorts = watch._history_manifest_index(data_dir, asof)
        assert len(cohorts) == 2
        followups = watch.get_followup_candidates(data_dir, asof)
        assert len(followups) == 2
        pending = watch._pending_confirmation_events(data_dir, asof, {"candidates": {}})
        assert len(pending) == 2

    # Previously 50 candidates * 2 days * 3 calls * 5 loops = 1500+ calls; now exactly 1 per unique manifest date.
    assert len(calls) <= 2


def test_common_tips_trade_date_helpers_cache(monkeypatch):
    from JohnsonUtil import commonTips as cct

    cct._TRADE_DATE_CACHE.clear()
    cct._IS_TRADE_DATE_CACHE.clear()

    pre_calls = []
    is_calls = []
    orig_pre = cct.a_trade_calendar.get_pre_trade_date
    orig_is = cct.a_trade_calendar.is_trade_date

    monkeypatch.setattr(cct.a_trade_calendar, "get_pre_trade_date", lambda d: (pre_calls.append(d), orig_pre(d))[1])
    monkeypatch.setattr(cct.a_trade_calendar, "is_trade_date", lambda d: (is_calls.append(d), orig_is(d))[1])

    for _ in range(10):
        assert cct.get_last_trade_date("2026-11-19") == cct.get_last_trade_date("2026-11-19")
        assert cct.get_day_istrade_date("2026-11-19") == cct.get_day_istrade_date("2026-11-19")

    assert len(pre_calls) == 1
    assert len(is_calls) == 1


def test_send_df_daily_version_monotonic_no_empty_skip_and_single_level_diff():
    import contextlib
    import datetime
    import sys
    import types
    import uuid
    from tk_frame_fingerprint import (
        content_requires_send,
        has_sync_consumer,
        is_new_trade_snapshot,
        needs_full_for_null_or_rows,
        recover_blocked_sync_ports,
        send_content_fingerprint,
    )

    from test_tk_perf_batches_1_2 import _send_df_source_null_helpers
    null_helpers = _send_df_source_null_helpers()

    df_v1 = pd.DataFrame({"trade": [10.0, 20.0], "percent": [1.0, 2.0]}, index=["000001", "600000"])
    df_v2_same = df_v1.copy()
    df_v3_changed = pd.DataFrame({"trade": [10.5, 20.0], "percent": [1.5, 2.0]}, index=["000001", "600000"])
    rounds = [
        (1, df_v1, df_v1, df_v1, df_v1),
        (2, df_v2_same, df_v2_same, df_v2_same, df_v2_same),
        (3, df_v3_changed, df_v3_changed, df_v3_changed, df_v3_changed),
    ]
    bus_state = {"idx": 0, "waits": 0, "clock": 1000.0, "consumed": -1}

    class FakeTime:
        def time(self):
            bus_state["clock"] += 1.0
            return bus_state["clock"]
        def monotonic(self):
            bus_state["clock"] += 1.0
            return bus_state["clock"]
        def perf_counter(self):
            bus_state["clock"] += 0.001
            return bus_state["clock"]
        def sleep(self, secs):
            bus_state["waits"] += 1
            bus_state["clock"] += max(350.0, float(secs or 1.0))
            if bus_state["consumed"] >= bus_state["idx"]:
                if bus_state["idx"] + 1 < len(rounds):
                    bus_state["idx"] += 1
                    if owner_ref[0] is not None:
                        owner_ref[0].df_all = rounds[bus_state["idx"]][1]
                else:
                    if owner_ref[0] is not None:
                        owner_ref[0]._df_sync_running = False
            if bus_state["waits"] >= 20 and owner_ref[0] is not None:
                owner_ref[0]._df_sync_running = False
            return None

    owner_ref = [None]

    class FakeKlineCache:
        def attach_multiday_twap_to_df(self, _frame):
            return None

    fake_rds = types.ModuleType("realtime_data_service")
    fake_rds.get_global_kline_cache = lambda: FakeKlineCache()
    orig_rds = sys.modules.get("realtime_data_service")
    sys.modules["realtime_data_service"] = fake_rds

    sent_daily_msgs = []
    try:
        class FakeWakeEvent:
            def __init__(self, target_owner):
                self.owner = target_owner
            def is_set(self):
                return False
            def clear(self):
                pass
            def wait(self, timeout=None):
                bus_state["waits"] += 1
                if bus_state["waits"] >= 20:
                    self.owner._df_sync_running = False
                return True

        def fake_get_latest_dual(since_version=0):
            idx = bus_state["idx"]
            ver, d_all, d_raw, r_all, r_raw = rounds[idx]
            if ver <= since_version:
                return None
            bus_state["consumed"] = max(bus_state["consumed"], idx)
            return (ver, d_all, d_raw, bus_state["clock"], r_all, r_raw)

        class FakeConn:
            def __init__(self):
                self.sent = []
            def send(self, payload):
                self.sent.append(payload)

        class AliveProc:
            def is_alive(self):
                return True

        owner = SimpleNamespace(
            _send_sync_lock=threading.Lock(),
            _df_sync_running=True,
            _vis_enabled_cache=True,
            _temp_dynamic_ports=set(),
            _send_linkage_quotes_to_ats=lambda: None,
            _last_send_trade_date="2026-11-19",
            _last_vis_bus_version=0,
            _last_sent_source_version=0,
            _last_send_source_fingerprint=b"",
            _df_first_send_done=True,
            _ipc_sync_state_lock=threading.Lock(),
            _force_full_sync_pending=False,
            _last_forced_sync_time=0.0,
            _cold_start=True,
            df_all=df_v1,
            _stream_subscribers={
                26670: {"name": "ATS", "subscribed": True, "active": True, "last_try": 0.0, "fail_count": 0}
            },
            global_values=SimpleNamespace(getkey=lambda _k: "d"),
            market_bus=SimpleNamespace(get_latest_dual=fake_get_latest_dual),
            _record_latency_sample=lambda *a, **kw: None,
            sync_version=0,
            sync_version_daily=0,
            racing_detector=None,
            viz_conn=(FakeConn(), None),
            qt_process=AliveProc(),
            _viz_ipc_cooldown_until=0.0,
            _sync_session="sess-test",
        )
        owner._send_df_wake_event = FakeWakeEvent(owner)
        owner_ref[0] = owner

        class FakeSock:
            def __init__(self):
                self._port = None
            def __enter__(self):
                return self
            def __exit__(self, *args):
                return False
            def settimeout(self, _t):
                pass
            def connect(self, addr):
                self._port = addr[1]
            def sendall(self, data):
                payload = data[8:] if data.startswith(b"DATA") else data
                msg = pickle.loads(payload)
                if self._port == 26670:
                    sent_daily_msgs.append(msg)
                    if isinstance(msg, tuple) and msg[1].get("type") == "UPDATE_DF_ALL":
                        # Simulate ATS FULL_SYNC_ACK clearing port force/blocked flags
                        owner._force_sync_26670 = False
                        owner._force_sync_blocked_26670 = False
                        owner._awaiting_full_ack_26670 = None
            def recv(self, _n):
                return b"ACK"

        class FakeTimedCtx:
            def __init__(self, *_a, **_kw):
                pass
            def __enter__(self):
                return self
            def __exit__(self, *_a):
                return False
            def record_elapsed(self, _ms):
                pass

        # Round 2 has same values as Round 1, so return distinct fp on round 2 so it reaches compare -> DF_DIFF_EMPTY
        log_errors = []
        fake_logger = SimpleNamespace(
            debug=lambda *a, **kw: None,
            info=lambda *a, **kw: None,
            warning=lambda *a, **kw: log_errors.append(("W", a)),
            error=lambda *a, **kw: log_errors.append(("E", a)),
            exception=lambda *a, **kw: log_errors.append(("EXC", a, repr(__import__("sys").exc_info()[1]))),
        )
        send_df_fn = _extract_method(
            "instock_MonitorTK.py",
            "StockMonitorApp",
            "send_df",
            pd=pd,
            time=FakeTime(),
            _align_prev_index=null_helpers["_align_prev_index"],
            _prep_for_null_check=null_helpers["_prep_for_null_check"],
            _needs_source_full=null_helpers["_needs_source_full"],
            cct=SimpleNamespace(
                get_work_time=lambda: True,
                get_today=lambda: "2026-11-19",
                get_trade_date_status=lambda: True,
                duration_sleep_time=0.0,
                print_timing_summary_filter=lambda *a, **kw: None,
            ),
            datetime=datetime.datetime,
            uuid=uuid,
            pickle=pickle,
            struct=struct,
            socket=SimpleNamespace(AF_INET=0, SOCK_STREAM=0, timeout=TimeoutError, socket=lambda *_a, **_k: FakeSock()),
            timed_ctx=FakeTimedCtx,
            has_sync_consumer=has_sync_consumer,
            recover_blocked_sync_ports=recover_blocked_sync_ports,
            is_new_trade_snapshot=is_new_trade_snapshot,
            send_content_fingerprint=lambda df: (
                b"round2-force-compare" if bus_state["idx"] == 1
                else f"len-{len(df)}-sum-{float(df['trade'].sum())}".encode()
            ),
            needs_full_for_null_or_rows=needs_full_for_null_or_rows,
            content_requires_send=lambda *_a, **_kw: True,
            ipc_host="127.0.0.1",
            ipc_port=26668,
            logger=fake_logger,
        )
        send_df_fn(owner)

        # Should send exactly 2 daily packets to 26670: Round 1 (UPDATE_DF_ALL, ver=0) and Round 3 (UPDATE_DF_DIFF, ver=1)
        # Round 2 (DF_DIFF_EMPTY) must be skipped WITHOUT bumping ver!
        assert len(sent_daily_msgs) == 2, f"log_errors={log_errors}"
        pkg1, pkg3 = sent_daily_msgs[0][1], sent_daily_msgs[1][1]
        assert pkg1["type"] == "UPDATE_DF_ALL"
        assert pkg1["ver"] == 0
        assert pkg3["type"] == "UPDATE_DF_DIFF"
        assert pkg3["ver"] == 1
        assert owner.sync_version_daily == owner.sync_version == 1
        assert not isinstance(pkg3["data"].columns, pd.MultiIndex)
        assert pkg3["data"].loc["000001", "trade"] == 10.5
    finally:
        if orig_rds is None:
            sys.modules.pop("realtime_data_service", None)
        else:
            sys.modules["realtime_data_service"] = orig_rds


def test_stock_live_strategy_initial_voice_enabled_sync_and_vanguard_fast_filter():
    from stock_live_strategy import StockLiveStrategy
    from alert_manager import get_alert_manager

    mgr = get_alert_manager()
    mgr.voice_enabled = True
    try:
        strategy = StockLiveStrategy(voice_enabled=False)
        assert strategy.voice_enabled is False
        assert mgr.voice_enabled is False
    finally:
        strategy.set_voice_enabled(False)

    fake_fusion = SimpleNamespace(
        enabled=True,
        _lock=threading.Lock(),
        _counter_reclaim_first=set(),
        tracker=SimpleNamespace(states=lambda: []),
        observation_codes=lambda _day: set(),
        observe=Mock(return_value=None),
    )
    called_rows = []
    orig_to_dict = pd.DataFrame.to_dict

    def _spy_to_dict(self, *args, **kwargs):
        called_rows.append(len(self))
        return orig_to_dict(self, *args, **kwargs)

    df_mkt = pd.DataFrame({
        "percent": [1.0, 1.5, 2.0] * 10,
        "trade": [10.0] * 30,
        "vwap": [9.9] * 30,
        "ratio": [1.0] * 30,
        "name": ["测试"] * 30,
    }, index=[f"{600000 + i}" for i in range(30)])

    stub = SimpleNamespace(
        _fusion_vanguard_ts=0.0,
        _fusion_shadow=fake_fusion,
        _fusion_cross_map={f"{600000 + i}": {"market_pct": 0.3, "sector_resonance": 30, "sector_pct": 0.1} for i in range(30)},
        realtime_service=None,
        _fusion_update_cross_section=lambda *a, **k: None,
        _fusion_enrich_snap=lambda c, s, r, all_klines=None: {},
    )
    pd.DataFrame.to_dict = _spy_to_dict
    try:
        StockLiveStrategy._fusion_scan_market_vanguards(stub, df_mkt, [], None, now=1000.0)
        # No non-empty slice of 0%~4.5% (30 rows) should be converted via to_dict when market_pct > -0.5
        assert all(n == 0 for n in called_rows)
    finally:
        pd.DataFrame.to_dict = orig_to_dict


def test_show_alert_popup_fast_raises_same_stock_and_falls_back_when_all_flashing():
    fast = _extract_method("instock_MonitorTK.py", "StockMonitorApp", "_show_alert_popup_fast",
                           tk=SimpleNamespace(TclError=RuntimeError), logger=Mock())
    find_victim = _extract_method("instock_MonitorTK.py", "StockMonitorApp", "_find_recyclable_alert_window")
    norm = _extract_method("instock_MonitorTK.py", "StockMonitorApp", "_normalize_alert_code", re=__import__("re"))

    class FakeWin:
        def __init__(self, code, flashing=False):
            self.stock_code = code
            self.is_flashing = flashing
            self._is_enlarged = False
            self._alert_mapped = True
        def winfo_exists(self):
            return True
        def deiconify(self):
            self._alert_mapped = True

    w1 = FakeWin("000001", flashing=True)
    w2 = FakeWin("000002", flashing=True)
    raised = []
    owner = SimpleNamespace(
        _is_closing=False,
        _alert_queue=[],
        _alert_queue_processing=False,
        active_alerts=[w1, w2],
        code_to_alert_win={"000001": w1, "000002": w2},
        _alert_win_pool=[],
        _voice_visual_code="000002",
        _get_effective_max_alerts=lambda: 2,
        _cancel_alert_timers=Mock(),
        _schedule_alert_auto_close=Mock(),
        _create_single_alert_popup=Mock(),
        _raise_alert_window=lambda w, use_topmost=False: raised.append((w.stock_code, use_topmost)),
        _bind_alert_window_content=lambda w, c, n, m, is_new=False: (
            setattr(w, "stock_code", c),
            setattr(w, "stock_name", n),
        ),
    )
    owner._normalize_alert_code = norm
    owner._find_recyclable_alert_window = MethodType(find_victim, owner)

    # 1. Same stock update raises window cleanly
    assert fast(owner, "000001", "S1", "新信号", defer_layout=True) is False
    assert raised[-1] == ("000001", False)

    # 2. All slots are flashing; new stock falls back to oldest non-enlarged slot and raises with use_topmost=True
    assert fast(owner, "600519", "茅台", "新突破", defer_layout=True) is True
    assert owner.code_to_alert_win["600519"] is w1
    assert raised[-1] == ("600519", True)


def test_ordinary_alert_cooldown_only_limits_local_presentation(monkeypatch):
    import signal_bus
    import stock_live_strategy as module

    strategy = object.__new__(module.StockLiveStrategy)
    strategy._lock = threading.Lock()
    strategy._ordinary_alert_at = {}
    strategy._alert_snoozed_until = {}
    strategy.set_alert_cooldown(180)
    strategy.master = None
    strategy.db_queue = Mock()
    strategy._voice = Mock()
    strategy.alert_callback = Mock()
    strategy.trading_logger = Mock()
    published = Mock()
    monkeypatch.setattr(signal_bus, "publish_standard_signal", published)
    clock = SimpleNamespace(now=100.0)
    monkeypatch.setattr(module, "time", SimpleNamespace(monotonic=lambda: clock.now))
    ctx = dict(code="000001", name="Alpha", message="普通提醒", action="持仓",
               price=10.0, resample="d", is_priority=False, should_skip_ui=False,
               timestamp_str="2026-11-19 10:00:00")

    strategy._async_alert_worker(ctx)
    clock.now = 279.999
    strategy._async_alert_worker(ctx)
    assert strategy.alert_callback.call_count == 1
    clock.now = 280.0
    strategy._async_alert_worker(ctx)
    assert strategy.alert_callback.call_count == 2

    strategy.snooze_alert("000001_d", cycles=20)
    strategy._async_alert_worker(dict(ctx, resample="w"))
    strategy._async_alert_worker(dict(ctx, is_priority=True, message="风险"))
    assert strategy.alert_callback.call_count == 3
    clock.now = 3880.0
    strategy._async_alert_worker(dict(ctx, resample="w"))
    assert strategy.alert_callback.call_count == strategy._voice.announce.call_count == 4
    assert strategy._voice.manager._track_session_code.call_count == 2
    assert published.call_count == strategy.db_queue.put.call_count == 6


def test_auto_monitor_batch_rotates_and_keeps_protected_monitors(monkeypatch):
    import stock_live_strategy as module

    strategy = object.__new__(module.StockLiveStrategy)
    strategy._lock = threading.Lock()
    strategy.auto_loop_enabled = True
    strategy.batch_state = "IDLE"
    strategy.batch_last_check = 0
    strategy.current_batch = []
    strategy.voice_enabled = False
    strategy._voice = Mock()
    strategy._save_monitors = Mock()
    strategy._clear_pending_manual_for_key_locked = Mock()
    strategy._io_executor = SimpleNamespace(submit=lambda fn, **kw: fn(**kw))
    strategy.is_blacklisted = lambda code: False
    strategy.trading_logger = Mock()
    positions = [{"code": "000001", "status": "OPEN"}]
    strategy.trading_logger.get_trades.side_effect = lambda: positions
    strategy._monitored_stocks = {
        key: dict(name="Alpha", create_price=10.0, tags="auto_hotspot_loop", resample="d")
        for key in ("000001_w", "000002", "000003", "000004", "000005", "000006")
    }
    strategy._monitored_stocks["000001_w"]["resample"] = "w"
    strategy._monitored_stocks["000004"]["created_time"] = module.datetime.datetime.now().strftime("%Y-%m-%d")
    strategy._monitored_stocks["000005"]["snapshot"] = {"trade": 9.0}
    strategy._monitored_stocks["000006"]["tags"] = "auto_manual_hotspot"
    strategy.df = pd.DataFrame({"trade": [9, 9, 10.1, 9, 9, 9],
                                "percent": [-2, -2, -2, -2, float("nan"), -2]},
                               index=[f"{number:06d}" for number in range(1, 7)])
    candidate = pd.DataFrame([dict(code="000001", name="Alpha", price=9.0)])
    selector = Mock()
    monkeypatch.setattr(module, "StockSelector", lambda **kw: selector)
    selector.get_candidates_df.return_value = candidate.iloc[:0].copy()
    strategy._process_auto_loop(strategy.df)
    assert strategy.batch_state == "IDLE" and not strategy._is_importing_hotspot
    strategy.trading_logger.remove_voice_alert_configs_batch.assert_not_called()

    selector.get_candidates_df.return_value = pd.DataFrame([dict(code="000003", name="Alpha", price=10.1)])
    strategy.batch_last_check = 0
    strategy._process_auto_loop(strategy.df)
    assert strategy.batch_state == "WAITING_ENTRY" and strategy.current_batch == ["000003"]
    assert not strategy._is_importing_hotspot
    assert set(strategy._monitored_stocks) == {"000001_w", "000003", "000004", "000005", "000006"}
    strategy.trading_logger.remove_voice_alert_configs_batch.assert_called_once_with([("000002", "d")])

    positions.append({"code": "000003", "status": "OPEN"})
    strategy.batch_last_check = 0
    strategy._process_auto_loop(strategy.df)
    assert strategy.batch_state == "IN_PROGRESS"
    positions.pop()
    strategy.batch_last_check = 0
    strategy._process_auto_loop(strategy.df)
    assert strategy.batch_state == "IDLE" and not strategy.current_batch


def test_logger_factory_role_log_path_anchors_to_app_root_ignoring_cwd(tmp_path, monkeypatch):
    import hashlib
    import sys
    from JohnsonUtil import LoggerFactory

    fake_root = tmp_path / "DeployAppRoot"
    fake_root.mkdir()
    unrelated_cwd = tmp_path / "System32_Like_Cwd"
    unrelated_cwd.mkdir()

    monkeypatch.setenv("INSTOCK_APP_ROOT", str(fake_root))
    monkeypatch.chdir(unrelated_cwd)
    monkeypatch.delenv("ATS_IPO_SUBPROCESS", raising=False)
    monkeypatch.delenv("ATS_SBC_SUBPROCESS", raising=False)
    monkeypatch.delenv("ATS_ROLE", raising=False)
    monkeypatch.delenv("ATS_ROLE_LOG", raising=False)

    monkeypatch.setattr(sys, "argv", ["instock_MonitorTK.exe"])
    assert os.path.normcase(LoggerFactory._role_log_path("instock_tk.log")) == os.path.normcase(
        str(fake_root / "instock_tk.log")
    )

    monkeypatch.setattr(sys, "argv", ["ATS_Terminal_Nuitka.exe"])
    ats_log = LoggerFactory._role_log_path("instock_tk.log")
    assert os.path.normcase(ats_log) == os.path.normcase(str(fake_root / "instock_ats.log"))

    # Snapshot worker does not contend on main ATS log
    monkeypatch.setattr(sys, "argv", ["ATS_Terminal_Nuitka.exe", "--snapshot-worker"])
    assert os.path.normcase(LoggerFactory._role_log_path("instock_tk.log")) == os.path.normcase(
        str(fake_root / "instock_ats_snapshot.log")
    )

    # SBC & IPO role routing (even when passed anchored default path)
    monkeypatch.setattr(sys, "argv", ["run_sbc.py", "--sbc-hold"])
    assert os.path.normcase(LoggerFactory._role_log_path(str(fake_root / "appTk.log"))) == os.path.normcase(
        str(fake_root / "instock_sbc.log")
    )
    monkeypatch.setattr(sys, "argv", ["ATS_Terminal_Nuitka.exe", "--ipo-detector"])
    assert os.path.normcase(LoggerFactory._role_log_path("instock_tk.log")) == os.path.normcase(
        str(fake_root / "instock_ipo.log")
    )

    # Custom relative log path is also anchored to app_root (never cwd), while custom abs path stays untouched
    assert os.path.normcase(LoggerFactory._role_log_path("custom_worker.log")) == os.path.normcase(
        str(fake_root / "custom_worker.log")
    )
    explicit_abs = str(tmp_path / "explicit.log")
    assert LoggerFactory._role_log_path(explicit_abs) == explicit_abs

    # Matches runtime_data_viewer hash identity calculation for app_root / role_name
    viewer_identity = hashlib.sha256(str(fake_root / "instock_ats.log").casefold().encode("utf-8")).hexdigest()[:16]
    logger_identity = hashlib.sha256(os.path.abspath(ats_log).casefold().encode("utf-8")).hexdigest()[:16]
    assert viewer_identity == logger_identity


def test_ordinary_alert_snooze_resets_across_trade_days_and_supports_unsnooze(monkeypatch):
    import datetime as _dt
    import stock_live_strategy as module

    strategy = object.__new__(module.StockLiveStrategy)
    strategy._lock = threading.Lock()
    strategy._ordinary_alert_at = {}
    strategy._alert_snoozed_until = {}
    strategy.set_alert_cooldown(180)

    clock = SimpleNamespace(now=100.0, day="2026-11-19")
    monkeypatch.setattr(module, "time", SimpleNamespace(monotonic=lambda: clock.now))

    class FakeDatetime:
        @classmethod
        def now(cls):
            return _dt.datetime.strptime(clock.day + " 10:00:00", "%Y-%m-%d %H:%M:%S")

    monkeypatch.setattr(module, "datetime", SimpleNamespace(datetime=FakeDatetime))

    strategy.snooze_alert("000001", cycles=20)
    assert strategy._ordinary_alert_is_due("000001", "d") is False

    # Manual unsnooze restores immediately
    strategy.unsnooze_alert("000001")
    assert strategy._ordinary_alert_is_due("000001", "d") is True

    # Cross-day clears residual snooze and cooldown
    strategy.snooze_alert("000002", cycles=20)
    assert strategy._ordinary_alert_is_due("000002", "d") is False
    clock.day = "2026-11-20"
    assert strategy._ordinary_alert_is_due("000002", "d") is True


def test_auto_loop_waiting_entry_timeout_rotates_back_to_idle(monkeypatch):
    import datetime as _dt
    import stock_live_strategy as module

    strategy = object.__new__(module.StockLiveStrategy)
    strategy._lock = threading.Lock()
    strategy.auto_loop_enabled = True
    strategy.batch_state = "WAITING_ENTRY"
    strategy.batch_last_check = 0
    strategy.batch_start_time = 100.0
    strategy._batch_wait_timeout_sec = 3600.0
    strategy.current_batch = ["000001"]
    strategy.trading_logger = Mock()
    strategy.trading_logger.get_trades.return_value = []

    class FakeDatetime:
        @classmethod
        def now(cls):
            return _dt.datetime(2026, 11, 19, 13, 30, 0)

    monkeypatch.setattr(module, "datetime", SimpleNamespace(datetime=FakeDatetime))
    monkeypatch.setattr(module, "time", SimpleNamespace(time=lambda: 3800.0))

    strategy._process_auto_loop(pd.DataFrame())
    assert strategy.batch_state == "IDLE"
    assert strategy.current_batch == []


def test_auto_loop_waiting_entry_timeout_prevents_reselect_and_restores_earliest_ts(monkeypatch):
    import datetime as _dt
    import stock_live_strategy as module

    strategy = object.__new__(module.StockLiveStrategy)
    strategy._lock = threading.Lock()
    strategy.auto_loop_enabled = True
    strategy.batch_state = "WAITING_ENTRY"
    strategy.batch_last_check = 0
    strategy.batch_start_time = 100.0
    strategy._batch_wait_timeout_sec = 3600.0
    strategy._timed_out_code_cooldown = {}
    strategy.current_batch = ["000001"]
    strategy._monitored_stocks = {
        "000001": dict(code="000001", name="Alpha", create_price=10.0, tags="auto_hotspot_loop",
                       created_time="2026-11-19 09:40:00", resample="d")
    }
    strategy.df = pd.DataFrame({"trade": [10.0], "percent": [3.0], "ratio": [1.5]}, index=["000001"])
    strategy.is_blacklisted = lambda code: False
    strategy.remove_monitors_batch = Mock(side_effect=lambda keys: [strategy._monitored_stocks.pop(k, None) for k in keys])
    strategy._save_monitors = Mock()
    strategy._io_executor = SimpleNamespace(submit=lambda fn, **kw: fn(**kw))
    strategy._voice = Mock()
    strategy.trading_logger = Mock()
    strategy.trading_logger.get_trades.return_value = []

    clock = SimpleNamespace(now=3800.0)
    monkeypatch.setattr(module, "time", SimpleNamespace(time=lambda: clock.now, monotonic=lambda: clock.now))

    class FakeDatetime:
        @classmethod
        def now(cls):
            return _dt.datetime(2026, 11, 19, 13, 30, 0)
        @classmethod
        def strptime(cls, s, fmt):
            return _dt.datetime.strptime(s, fmt)

    monkeypatch.setattr(module, "datetime", SimpleNamespace(datetime=FakeDatetime))

    selector = Mock()
    selector.get_candidates_df.return_value = pd.DataFrame([dict(code="000001", name="Alpha", price=10.0, score=90, is_hot=1, amount=1e8)])
    monkeypatch.setattr(module, "StockSelector", lambda **kw: selector)

    # 1. Timeout clears timed-out code & cools it down -> goes IDLE
    strategy._process_auto_loop(strategy.df)
    assert strategy.batch_state == "IDLE"
    assert "000001" in strategy._timed_out_code_cooldown
    strategy.remove_monitors_batch.assert_called_once_with(["000001"])

    # 2. Next import with ONLY the timed-out stock available -> stays IDLE (does NOT re-select same batch!)
    clock.now = 3810.0
    strategy.batch_last_check = 0
    strategy._process_auto_loop(strategy.df)
    assert strategy.batch_state == "IDLE"
    assert strategy.current_batch == []

    # 3. Restart restore preserves earliest created_time instead of resetting to time.time()
    strategy2 = object.__new__(module.StockLiveStrategy)
    strategy2._lock = threading.Lock()
    strategy2._voice = Mock()
    strategy2._cleanup_auto_monitors = Mock()
    strategy2.trading_logger = Mock()
    strategy2.trading_logger.get_trades.return_value = []
    strategy2._monitored_stocks = {
        "000002": dict(code="000002", tags="auto_hotspot_loop", created_time="2026-11-19 09:40:00")
    }
    monkeypatch.setattr(module, "time", SimpleNamespace(time=lambda: 9999999999.0))
    strategy2.start_auto_trading_loop(force=False)
    expected_ts = _dt.datetime(2026, 11, 19, 9, 40, 0).timestamp()
    assert strategy2.batch_state == "WAITING_ENTRY"
    assert abs(strategy2.batch_start_time - expected_ts) < 2.0


def test_viewer_maps_nested_subpath(tmp_path):
    import hashlib
    from runtime_data_viewer import inventory

    # runtime_data_viewer maps nested path such as logs/worker.log
    ram_root = tmp_path / "ram" / "instock_runtime"
    app = tmp_path / "app"
    nested = app / "logs" / "worker.log"
    nested.parent.mkdir(parents=True)
    identity = hashlib.sha256(str(nested).casefold().encode("utf-8")).hexdigest()[:16]
    run_dir = ram_root / identity
    run_dir.mkdir(parents=True)
    (run_dir / "worker.log").write_text("ok", encoding="utf-8")

    rows = inventory(ram_root, app)
    assert len(rows) == 1
    assert rows[0]["local"] == str(nested)


def test_ipo_detector_dialog_allows_flexible_height_resize(tmp_path, monkeypatch):
    from PyQt6.QtWidgets import QApplication
    import ats.ui.ipo_subnew_detector_dialog as ipo_mod

    app = QApplication.instance() or QApplication([])
    monkeypatch.setattr(ipo_mod, "get_ipo_detector_layout_file", lambda: str(tmp_path / "ipo_layout.json"))
    monkeypatch.setattr(ipo_mod.IPOSubnewDetectorDialog, "trigger_scan", lambda self: None)
    monkeypatch.setattr(ipo_mod.IPOSubnewDetectorDialog, "_auto_sync_bottom_ipo_stocks", lambda self, force=False: None)
    monkeypatch.setattr(ipo_mod.IPOSubnewDetectorDialog, "_check_today_ipo_subscriptions", lambda self: None)

    dlg = ipo_mod.IPOSubnewDetectorDialog(initial_code=None)
    try:
        dlg.show()
        app.processEvents()
        assert dlg.minimumHeight() <= 200
        # Test both exact minimumSize() and compact strip 1100x260: zero clipping on status/fleet labels
        for target_w, target_h in ((dlg.minimumWidth(), dlg.minimumHeight()), (1100, 260)):
            dlg.resize(target_w, target_h)
            app.processEvents()
            assert dlg.height() <= max(280, target_h + 20)
            for lbl in (dlg.lbl_status, dlg.lbl_market_sentiment, dlg.lbl_fleet_leader, dlg.lbl_fleet_action):
                assert lbl.width() > 0
                hfw = lbl.heightForWidth(lbl.width())
                if hfw > 0:
                    assert lbl.height() >= hfw
    finally:
        dlg.close()


def test_auto_batch_recovery_across_restart_historical_times_and_cooldown(tmp_path, monkeypatch):
    import datetime as _dt
    import pandas as pd
    import stock_live_strategy as sls_mod

    cfg_file = tmp_path / "voice_alert_config.json"
    today_str = _dt.datetime.now().strftime("%Y-%m-%d")
    yesterday_str = (_dt.datetime.now() - _dt.timedelta(days=1)).strftime("%Y-%m-%d")

    class _FakeDBManager:
        class _Cur:
            def execute(self, sql, params=()):
                self._code = params[0] if params else ""
                self._sql = sql
                return self

            def fetchone(self):
                if "voice_alerts" in getattr(self, "_sql", ""):
                    if self._code == "600001":
                        return (10.0, f"{yesterday_str} 09:30:00")
                    if self._code == "600002":
                        return (20.0, f"{today_str} 09:30:00")
                return None

            def close(self):
                pass

        class _Conn:
            def cursor(self):
                return _FakeDBManager._Cur()

        def get_connection(self):
            return self._Conn()

    class _FakeTradingLogger:
        def __init__(self):
            self.db_manager = _FakeDBManager()

        def get_trades(self):
            return []

        def log_voice_alert_config(self, **kwargs):
            return None

    candidates = pd.DataFrame(
        [
            {"code": "600001", "name": "昨日复用", "price": 10.5, "trade": 10.5, "percent": 4.0, "score": 92.0, "grade": "S", "reason": "热点先锋", "category": "主线", "is_hot": 1, "amount": 1e8},
            {"code": "600002", "name": "今早重选", "price": 20.5, "trade": 20.5, "percent": 3.5, "score": 90.0, "grade": "A", "reason": "热点中军", "category": "主线", "is_hot": 1, "amount": 1e8},
        ]
    )
    selector = Mock()
    selector.get_candidates_df.return_value = candidates.copy()
    monkeypatch.setattr(sls_mod, "StockSelector", lambda **kw: selector)

    def _make_strategy():
        st = object.__new__(sls_mod.StockLiveStrategy)
        st._lock = threading.RLock()
        st.config_file = str(cfg_file)
        st._monitored_stocks = {}
        st._monitored_gen_counter = 0
        st._timed_out_code_cooldown = {}
        st._cooldown_loaded_from_disk = False
        st._blacklist_data = {}
        st.is_blacklisted = lambda code: False
        st.remove_monitors_batch = Mock(side_effect=lambda keys: [st._monitored_stocks.pop(k, None) for k in keys])
        st._cleanup_auto_monitors = Mock()
        st._voice = Mock()
        st.trading_logger = _FakeTradingLogger()
        st.df = pd.DataFrame({"trade": [10.5, 20.5], "percent": [4.0, 3.5], "ratio": [1.5, 1.4]}, index=["600001", "600002"])
        st.auto_loop_enabled = True
        st.batch_state = "IDLE"
        st.batch_last_check = 0.0
        st.batch_start_time = 0.0
        st._batch_wait_timeout_sec = 3600.0
        st._last_settlement_date = ""
        st.current_batch = []
        return st

    clock = SimpleNamespace(
        dt=_dt.datetime.strptime(f"{today_str} 14:00:00", "%Y-%m-%d %H:%M:%S"),
    )
    clock.ts = clock.dt.timestamp()

    class _ClockDatetime(_dt.datetime):
        @classmethod
        def now(cls, tz=None):
            return clock.dt

    monkeypatch.setattr(sls_mod.datetime, "datetime", _ClockDatetime)
    monkeypatch.setattr(sls_mod, "time", SimpleNamespace(time=lambda: clock.ts, monotonic=lambda: clock.ts))

    # 1. First instance: imports candidates at 14:00 with historical created_time (yesterday & today 09:30)
    s1 = _make_strategy()
    report = s1._import_hotspot_candidates(is_manual=False)
    assert "新增 2 只" in report or "Auto" in report
    assert s1.batch_state == "WAITING_ENTRY"
    assert s1._monitored_stocks["600001"]["created_time"].startswith(yesterday_str)
    assert s1._monitored_stocks["600001"]["batch_entered_at"] == f"{today_str} 14:00:00"
    assert s1._monitored_stocks["600002"]["created_time"] == f"{today_str} 09:30:00"
    assert s1._monitored_stocks["600002"]["batch_entered_at"] == f"{today_str} 14:00:00"

    # 2. Fresh instance 60s later (14:01) loading saved JSON: recovers BOTH stocks and uses batch_entered_at (no false 09:30 timeout)
    clock.dt = _dt.datetime.strptime(f"{today_str} 14:01:00", "%Y-%m-%d %H:%M:%S")
    clock.ts = clock.dt.timestamp()
    s2 = _make_strategy()
    with open(cfg_file, "r", encoding="utf-8") as f:
        s2._monitored_stocks = json.load(f)
    s2.auto_loop_enabled = False
    monkeypatch.setattr(s2, "_process_auto_loop", lambda *a, **k: None)
    s2.start_auto_trading_loop()

    assert s2.batch_state == "WAITING_ENTRY"
    assert set(s2.current_batch) == {"600001", "600002"}
    assert abs(clock.ts - s2.batch_start_time - 60.0) < 2.0

    # 3. Advance clock past wait_timeout within trading hours -> times out cleanly & persists cooldown to disk
    s2._process_auto_loop = sls_mod.StockLiveStrategy._process_auto_loop.__get__(s2, sls_mod.StockLiveStrategy)
    clock.dt = _dt.datetime.strptime(f"{today_str} 14:40:00", "%Y-%m-%d %H:%M:%S")
    clock.ts = clock.dt.timestamp()
    s2.batch_last_check = 0.0
    s2._batch_wait_timeout_sec = 1800.0
    s2._process_auto_loop(pd.DataFrame())
    assert s2.batch_state == "IDLE"

    # 4. Third fresh instance after restart must load persisted cooldown and block re-selecting 600001/600002
    clock.ts += 10.0
    s3 = _make_strategy()
    selector.get_candidates_df.return_value = candidates.copy()
    assert s3._import_hotspot_candidates(is_manual=False) == "无标的"


def test_auto_batch_isolates_manual_hotspot_and_handles_timeout_persistence_failures(tmp_path, monkeypatch):
    import datetime as _dt
    import pandas as pd
    import stock_live_strategy as sls_mod

    cfg_file = tmp_path / "voice_alert_config.json"
    today_str = _dt.datetime.now().strftime("%Y-%m-%d")

    class _DummyTradingLogger:
        def get_trades(self):
            return []

        def remove_voice_alert_configs_batch(self, items):
            return None

        def log_voice_alert_config(self, **kwargs):
            return None

    clock = SimpleNamespace(
        dt=_dt.datetime.strptime(f"{today_str} 10:31:00", "%Y-%m-%d %H:%M:%S"),
    )
    clock.ts = clock.dt.timestamp()

    class _ClockDatetime(_dt.datetime):
        @classmethod
        def now(cls, tz=None):
            return clock.dt

    monkeypatch.setattr(sls_mod.datetime, "datetime", _ClockDatetime)
    monkeypatch.setattr(sls_mod, "time", SimpleNamespace(time=lambda: clock.ts, monotonic=lambda: clock.ts))

    def _make_st():
        st = object.__new__(sls_mod.StockLiveStrategy)
        st._lock = threading.RLock()
        st.config_file = str(cfg_file)
        st._monitored_stocks = {}
        st._monitored_gen_counter = 0
        st._timed_out_code_cooldown = {}
        st._cooldown_loaded_from_disk = False
        st._blacklist_data = {}
        st.is_blacklisted = lambda code: False
        st._cleanup_auto_monitors = Mock()
        st._voice = Mock()
        st.trading_logger = _DummyTradingLogger()
        st.df = pd.DataFrame({"trade": [10.0, 20.0], "percent": [2.0, 3.0], "ratio": [1.2, 1.4]}, index=["600001", "600002"])
        st.auto_loop_enabled = True
        st.batch_state = "IDLE"
        st.batch_last_check = 0.0
        st.batch_start_time = 0.0
        st._batch_wait_timeout_sec = 1800.0
        st._last_settlement_date = ""
        st.current_batch = []
        return st

    # 1. Manual 09:30 stock + Auto 10:20 stock: restart at 10:31 must isolate auto batch [600002] with start 10:20
    st1 = _make_st()
    st1._monitored_stocks = {
        "600001": {"code": "600001", "name": "手选股", "tags": "auto_manual_hotspot", "resample": "d", "rules": [], "created_time": f"{today_str} 09:30:00", "batch_entered_at": f"{today_str} 09:30:00", "create_price": 10.0},
        "600002": {"code": "600002", "name": "自动股", "tags": "auto_hotspot_loop", "resample": "d", "rules": [], "created_time": f"{today_str} 10:20:00", "batch_entered_at": f"{today_str} 10:20:00", "create_price": 20.0},
    }
    st1._save_monitors()
    st1.start_auto_trading_loop()
    assert st1.batch_state == "WAITING_ENTRY"
    assert st1.current_batch == ["600002"]
    expected_1020 = _dt.datetime.strptime(f"{today_str} 10:20:00", "%Y-%m-%d %H:%M:%S").timestamp()
    assert abs(st1.batch_start_time - expected_1020) < 1.0

    # At 10:31 (11 min elapsed, timeout=30 min), B stays WAITING_ENTRY instead of being polluted by 09:30 manual A
    st1.batch_last_check = 0.0
    st1._process_auto_loop(pd.DataFrame())
    assert st1.batch_state == "WAITING_ENTRY"
    assert st1.current_batch == ["600002"]

    # 2. Failure mode A: cooldown write fails during timeout -> monitors and WAITING_ENTRY remain intact
    clock.dt = _dt.datetime.strptime(f"{today_str} 10:55:00", "%Y-%m-%d %H:%M:%S")
    clock.ts = clock.dt.timestamp()
    st1.batch_last_check = 0.0
    orig_replace = sls_mod.os.replace

    def _fail_cooldown_replace(src, dst):
        if "auto_cooldown" in str(dst):
            raise PermissionError("simulated cooldown write lock")
        return orig_replace(src, dst)

    monkeypatch.setattr(sls_mod.os, "replace", _fail_cooldown_replace)
    st1._process_auto_loop(pd.DataFrame())
    assert st1.batch_state == "WAITING_ENTRY"
    assert st1.current_batch == ["600002"]
    assert "600002" in st1._monitored_stocks
    assert "600002" not in st1._timed_out_code_cooldown

    # 3. Failure mode B: monitor config save fails during timeout -> cooldown is rolled back, WAITING_ENTRY intact
    def _fail_monitor_replace(src, dst):
        if "voice_alert_config.json" in str(dst):
            raise PermissionError("simulated monitor config write lock")
        return orig_replace(src, dst)

    monkeypatch.setattr(sls_mod.os, "replace", _fail_monitor_replace)
    st1.batch_last_check = 0.0
    st1._process_auto_loop(pd.DataFrame())
    assert st1.batch_state == "WAITING_ENTRY"
    assert st1.current_batch == ["600002"]
    assert "600002" in st1._monitored_stocks
    assert "600002" not in st1._timed_out_code_cooldown
    monkeypatch.setattr(sls_mod.os, "replace", orig_replace)

    # Even if a stale monitor file coexists with a persisted cooldown file, restart skips cooled-down code
    st2 = _make_st()
    with open(cfg_file, "r", encoding="utf-8") as f:
        st2._monitored_stocks = json.load(f)
    st2._timed_out_code_cooldown = {"600002": clock.ts + 1800.0}
    st2._save_auto_batch_cooldown()
    st2._timed_out_code_cooldown = {}
    st2._cooldown_loaded_from_disk = False
    st2.start_auto_trading_loop()
    assert st2.batch_state == "IDLE"
    assert st2.current_batch == []
