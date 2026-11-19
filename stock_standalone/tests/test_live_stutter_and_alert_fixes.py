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
