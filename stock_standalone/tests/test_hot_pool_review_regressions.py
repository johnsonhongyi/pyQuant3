"""热榜复审回归：隔离真实通知、交易入口和持久化数据。"""
import json
import math
import gzip
import sys
import types
from unittest.mock import Mock

import numpy as np
import pandas as pd
import pytest

import ats.fusion.hot_pool as hp
from ats.fusion.sector import SectorMap, ThemeMap

DAY = "2026-11-06"
TS = pd.Timestamp(f"{DAY} 10:00:00").timestamp()
DAILY = dict(vwap10=10.0, vwap_prev9_value=9000.0, vwap_prev9_volume=900.0,
             close_pre1=9.5, lo_pre1=9.2, lo_10d=9.0, amp_6d=10.0, prev_close_pos=.7)


@pytest.fixture
def state(monkeypatch):
    sm = SectorMap.__new__(SectorMap)
    sm.code2sector = {f"{i:06d}": "测试行业" for i in range(20)}
    tm = ThemeMap.__new__(ThemeMap)
    tm.code2tags = {}
    monkeypatch.setattr(hp, "get_sector_map", lambda: sm)
    monkeypatch.setattr(hp, "get_theme_map", lambda: tm)
    result = hp.HotPoolState()
    result.notifications_enabled = False
    return result


def quote(ts=TS, pct=1.0, price=10.1):
    return dict(price=price, percent=pct, ts=ts, vwap=10.0, volume=100.0,
                ratio=1.0, open=10.0)


def candidate(state, code="000001", source="premarket_seed"):
    state.candidates[code] = hp.CandidateActivation(code, DAY, TS, source, "regression", "industry:测试行业")


@pytest.mark.parametrize("v10", [0.0, float("nan"), float("inf")])
def test_invalid_10v_cannot_manufacture_bottom_seat(state, v10):
    candidate(state)
    daily = dict(DAILY, vwap10=v10)
    daily.pop("vwap_prev9_value")
    daily.pop("vwap_prev9_volume")
    state.step_frame(DAY, TS, {"000001": quote(price=9.7)}, lambda *_: daily,
                     obs_evidence_map={"000001": {"freshness": "same_day", "early_signals": {"sig_bottom": {"value": 1}}}})
    assert state.seats["000001"].seat == "NONE"
    assert state.seats["000001"].ref_10v == 0.0


@pytest.mark.parametrize("volume, evidence_day", [(0, DAY), (100, "2026-11-05")])
def test_dynamic_10v_requires_today_volume_and_matching_day(volume, evidence_day):
    evidence = dict(freshness="same_day", trade_date=evidence_day,
                    vwap={"timing": {"freshness": "same_day"}, "including_current": {"10": 10.1}})
    result = hp.evaluate_10v_quality(DAILY, evidence, DAY, today_vwap=10.1, today_volume=volume)
    assert not result.dynamic_10v_usable


def test_production_maps_supply_fixed_membership_denominator(state):
    engine = state.sector_engine
    engine.init_membership(["000000", "000001", "000002", "000003"])
    assert len(engine._sector_members_cache["industry:测试行业"]) == 20
    for t, pct in [(TS, 0.0), (TS + 60, 1.0)]:
        engine.step_frame(DAY, t, {f"{i:06d}": quote(t, pct) for i in range(4)})
    pulse = engine.pulses["industry:测试行业"]
    assert pulse.coverage_ratio == .2
    assert not pulse.is_confirmed
    assert "000019" in engine._sector_members_cache[pulse.sector_key]


def test_stale_seat_cannot_evict_fresh_candidate(state):
    state.config.max_trend_watch = 1
    state.seats["000000"] = hp.StockSeatState("000000", DAY, seat="TREND_WATCH",
        watch_score=120, last_valid_ts=TS - 1000, price=10)
    candidate(state)
    state.step_frame(DAY, TS, {"000001": quote()}, lambda *_: DAILY)
    assert state.seats["000001"].seat == "TREND_WATCH"
    assert state.seats["000000"].evidence["freshness"] == "stale"


def test_eviction_does_not_refund_daily_unique_budget(state):
    for source in ("premarket_seed", "cross_day_carry", "intraday_sector_pulse"):
        candidate(state, source=source)
        state.intraday_activated_count = 7
        seat = hp.StockSeatState("000001", DAY, seat="TREND_WATCH")
        state._evict_stock(seat, TS, "test_eviction", 10)
        assert state.intraday_activated_count == 7


def test_delayed_queue_retains_missing_and_stale_quotes(state):
    state.budget_delayed_queue = ["000001", "000002"]
    state._consume_delayed_budget(DAY, TS, {"000002": quote(TS - 120)}, lambda *_: DAILY)
    assert state.budget_delayed_queue == ["000001", "000002"]
    assert state.intraday_activated_count == 0


def test_delayed_candidate_revalidates_and_keeps_sector(state):
    state.budget_delayed_queue = ["000001", "000002"]
    pulse = hp.SectorPulse("industry:测试行业", "industry", "测试行业", state="SUSTAINED")
    state.sector_engine.pulses[pulse.sector_key] = pulse
    state._consume_delayed_budget(DAY, TS, {"000002": quote()}, lambda *_: DAILY)
    assert state.budget_delayed_queue == ["000001"]
    assert state.candidates["000002"].sector == pulse.sector_key
    assert state.intraday_activated_count == 1


def test_restore_retains_rolling_window_and_pulse(state):
    def frame(t, pct):
        return {f"{i:06d}": quote(t, pct, 10 + pct / 10) for i in range(20)}
    state.step_frame(DAY, TS, frame(TS, 0), lambda *_: {})
    state.step_frame(DAY, TS + 60, frame(TS + 60, 1), lambda *_: {})
    recovered = hp.HotPoolState.from_dict(json.loads(json.dumps(state.to_dict())))
    recovered.notifications_enabled = False
    for obj in (state, recovered):
        obj.step_frame(DAY, TS + 120, frame(TS + 120, 1.2), lambda *_: {})
    assert recovered.sector_engine.pulses["industry:测试行业"].state == "SUSTAINED"
    assert recovered.to_dict()["pulses"] == state.to_dict()["pulses"]


def test_carry_keeps_provenance_and_records_today_observation(state):
    old = hp.StockSeatState("000001", "2026-11-05", seat="TREND_WATCH", first_observed_ts=TS - 86400)
    state.carry_from_previous_day(DAY, {"000001": old}, TS)
    state.seed_from_daily_context(DAY, ["000001"], lambda *_: dict(DAILY, is_structure_prejudged=1), TS)
    state.step_frame(DAY, TS, {"000001": quote()}, lambda *_: DAILY)
    assert state.candidates["000001"].source == "cross_day_carry"
    assert state.seats["000001"].first_observed_ts_today == TS


def test_snapshot_detaches_nested_alerts(state):
    state.alerts_log.append({"code": "000001", "nested": {"v": 1}})
    data = state.to_dict()
    state.alerts_log[0]["nested"]["v"] = 2
    assert data["alerts_log"][0]["nested"]["v"] == 1


def test_snapshot_nonfinite_values_survive_async_save_and_recovery(state, tmp_path):
    state.current_trade_date = DAY
    state.last_valid_ts = TS
    candidate(state)
    state.seats["000001"] = hp.StockSeatState(
        "000001", DAY, evidence={"freshness": "same_day", "invalid": [float("nan"), float("inf"), -float("inf"), 2.5]})
    state.observation_history = {"000001": [{"trade_date": DAY, "strength": {"value": float("nan")}}]}
    hp.save_hot_pool_state_async(state, str(tmp_path))
    assert hp.flush_hot_pool_saves(timeout=30)
    assert state._snapshot_metrics["nonfinite_count"] == 4
    manifest = json.loads((tmp_path / f"hot_pool_{DAY}.json").read_text(encoding="utf-8"))
    for name in ("checkpoint", "ui"):
        with gzip.open(tmp_path / manifest[name], "rt", encoding="utf-8") as stream:
            raw = json.load(stream, parse_constant=lambda value: pytest.fail(f"invalid JSON float: {value}"))
        assert raw["seats"]["000001"]["evidence"]["invalid"] == [None, None, None, 2.5]
    for restored in (hp.load_hot_pool_state(DAY, str(tmp_path)),
                     hp.load_hot_pool_state(DAY, str(tmp_path)),
                     hp.load_hot_pool_ui_state(DAY, str(tmp_path))):
        values = restored.seats["000001"].evidence["invalid"]
        assert math.isnan(values[0]) and values[1:] == [float("inf"), -float("inf"), 2.5]
        assert math.isnan(restored.observation_history["000001"][0]["strength"]["value"])
    assert math.isnan(state.seats["000001"].evidence["invalid"][0])


def test_snapshot_rejects_invalid_commit_timestamp(state, tmp_path):
    state.current_trade_date = DAY
    state.last_valid_ts = TS
    assert hp.save_hot_pool_state(state, str(tmp_path))
    state.last_valid_ts = float("nan")
    assert not hp.save_hot_pool_state(state, str(tmp_path))
    assert hp.load_hot_pool_state(DAY, str(tmp_path)).last_valid_ts == TS


@pytest.mark.parametrize("kwargs", [{"log_dir": "G:/fusion_shadow"}, {"ramdisk_dir": "G:/fusion_shadow"}])
def test_explicit_production_paths_are_rejected(state, monkeypatch, kwargs):
    state.current_trade_date = DAY
    filesystem = Mock(side_effect=AssertionError("must not access production path"))
    monkeypatch.setattr(hp.os, "makedirs", filesystem)
    assert not hp.save_hot_pool_state(state, **kwargs)
    assert hp.load_hot_pool_state(DAY, **kwargs) is None
    assert hp.load_previous_day_carry_states(DAY, **kwargs) == {}
    filesystem.assert_not_called()


def test_single_authority_and_failed_replace_preserve_previous(state, tmp_path, monkeypatch):
    state.current_trade_date = DAY
    state.last_valid_ts = TS
    authority, replica = tmp_path / "authority", tmp_path / "replica"
    assert hp.save_hot_pool_state(state, str(authority), str(replica))
    assert not replica.exists()
    state.last_valid_ts = TS + 60
    from ats import snapshot_codec as codec, persistence_lock
    monkeypatch.setattr(persistence_lock, "replace_with_retry", Mock(side_effect=PermissionError("locked")))
    monkeypatch.setattr(codec.client, "request", lambda frozen, kind, directory, is_test:
                        codec.commit_snapshot(codec.thaw(frozen, kind), directory, is_test))
    assert not hp.save_hot_pool_state(state, str(authority), str(replica))
    assert hp.load_hot_pool_state(DAY, str(authority)).last_valid_ts == TS
    assert not list(authority.glob("*.tmp"))


def test_observation_notification_cannot_block_business_signal(monkeypatch):
    import ats.alert_notifier as module
    center = Mock()
    ledger = Mock()
    ledger.is_notified_today.return_value = False
    monkeypatch.setitem(sys.modules, "ats.signal_ledger", types.SimpleNamespace(get_signal_ledger=lambda: ledger))
    monkeypatch.setitem(sys.modules, "ats.strategy.ipo_trading_center", types.SimpleNamespace(
        IPOTradingCenter=types.SimpleNamespace(get_instance=lambda: center)))
    monkeypatch.setattr(module, "HAS_PYQT", False)
    # 只隔离本测试的环境识别，不实例化实际 Qt 通知器。
    monkeypatch.setattr(module, "sys", types.SimpleNamespace(modules={}))
    monkeypatch.delenv("PYTEST_CURRENT_TEST")
    obj = types.SimpleNamespace(_stock_alert_state={}, _last_alert_ts={}, _notify_queue=[],
                                _enqueue_notification_item=Mock())
    notify = module.AlertNotifier.notify_special_signal
    notify(obj, "000001", "测试", "观察", score=88, is_force=True, alert_only=True)
    assert obj._stock_alert_state == {}
    ledger.mark_notified_today.assert_not_called()
    notify(obj, "000001", "测试", "原业务信号", score=90)
    center.ingest_external_alarm_signal.assert_called_once()
    assert obj._enqueue_notification_item.call_count == 2


def test_market_baseline_uses_only_fresh_quotes(state, monkeypatch, tmp_path):
    from ats.fusion.shadow import FusionShadow
    import ats.fusion.context as context
    shadow = FusionShadow(root=str(tmp_path))
    shadow.hot_pool = state
    shadow._hot_pool_seeded_day = DAY
    shadow._last_hot_pool_save_ts = TS
    captured = {}
    monkeypatch.setattr(state, "step_frame", lambda **kw: captured.update(kw))
    monkeypatch.setattr(context, "get_daily_context", lambda: None)
    df = pd.DataFrame(dict(trade=[10] * 5, percent=[1, 2, 3, 4, -99],
                           timestamp=[TS] * 4 + [TS - 600]), index=[f"{i:06d}" for i in range(5)])
    shadow.step_hot_pool(df, TS)
    assert captured["market_pct"] == 2.5
    shadow.step_hot_pool(df.iloc[:2], TS + 1)
    assert captured["market_pct"] is None
    assert state.market_evidence["freshness"] == "unavailable"


def test_validation_metrics_have_explicit_denominators():
    from ats.fusion.replay import hot_pool_validation
    events = [{"type": "SEAT_EVICTION", "code": "000001", "ts": 2, "price": 10}]
    seats = {"000001": {"first_observed_ts_today": 1}, "000002": {"first_observed_ts_today": 1}}
    result = hot_pool_validation(events, seats, [{"code": "000001", "tier": 2, "ts": 3}],
        ["000001"], np.array([1, 2, 3]), {"high": np.array([[10, 10, 10.5]]), "low": np.array([[10, 10, 9.8]])})
    assert result["lead_seconds_median"] == 2
    assert result["unmatched_codes"] == ["000002"]
    assert result["false_kill_rate"] == 1
    assert result["evictions"][0]["mfe_pct"] == pytest.approx(5)
    assert result["evictions"][0]["mae_pct"] == pytest.approx(-2)


def test_background_alert_older_than_90_seconds_retries_until_accepted(state, monkeypatch):
    import ats.ui.fusion_ladder_dialog as ui
    import ats.alert_notifier as notifier_module
    monkeypatch.setattr(ui, "today_str", lambda: DAY)
    monkeypatch.setattr(ui.time, "time", lambda: TS + 600)
    monkeypatch.setattr(ui, "name_of", lambda code: "测试")
    notifier = Mock()
    notifier.notify_special_signal.side_effect = [False, True]
    monkeypatch.setattr(notifier_module, "get_alert_notifier", lambda: notifier)
    state.alerts_log = [dict(trade_date=DAY, code="000001", transition="FIRST_OBSERVED_TREND",
                            pulse_id="p1", ts=TS, reason="10v_structure_reclaim")]
    dialog = types.SimpleNamespace(_hot_pool_initialized=True, _enable_cross_process_toast=True,
                                   _hot_pool_notification_started_ts=TS - 1)
    consume = ui.FusionLadderDialog._consume_hot_pool_alerts
    consume(dialog, state, False, DAY)
    assert not dialog._seen_hot_pool_alert_keys
    consume(dialog, state, False, DAY)
    consume(dialog, state, False, DAY)
    assert notifier.notify_special_signal.call_count == 2
    assert len(dialog._seen_hot_pool_alert_keys) == 1


def test_hidden_window_still_polls_alerts():
    import ats.ui.fusion_ladder_dialog as ui
    dialog = types.SimpleNamespace(_start_hot_pool_poll=Mock(),
        tabs=types.SimpleNamespace(currentIndex=lambda: 0),
        cmb_day=types.SimpleNamespace(currentText=ui.today_str),
        isVisible=lambda: False, refresh_hot_pool=Mock())
    ui.FusionLadderDialog._refresh_hot_pool_if_visible(dialog)
    dialog._start_hot_pool_poll.assert_called_once()
    dialog.refresh_hot_pool.assert_not_called()


def test_legacy_snapshot_requires_warmup(state):
    state.current_trade_date = DAY
    state.last_valid_ts = TS
    data = state.to_dict()
    data.pop("price_windows")
    restored = hp.HotPoolState.from_dict(data)
    assert restored._recovery_warmup_until == TS + state.config.pulse_window_sec


def test_replay_observer_is_silent_and_preserves_baseline(state, monkeypatch, tmp_path):
    import ats.fusion.replay as replay
    import ats.alert_notifier as notifier_module
    dtype = [("time", "i8")] + [(name, "f8") for name in
             ("open", "high", "low", "close", "volume", "cum_vol_start")]
    arr = np.zeros(12, dtype=dtype)
    arr["time"] = TS + np.arange(12) * 180
    arr["close"] = 10.1 + np.arange(12) * .02
    arr["open"] = arr["close"] * .998
    arr["high"] = arr["close"] * 1.004
    arr["low"] = arr["close"] * .996
    arr["volume"] = 50000 + np.arange(12) * 1000
    cache = {f"{i:06d}": arr.copy() for i in range(20)}
    ctx = types.SimpleNamespace(ok=True, asof=lambda *_: dict(DAILY, is_structure_prejudged=1))
    monkeypatch.setattr(replay, "get_daily_context", lambda: ctx)
    monkeypatch.setattr(replay.DayReplay, "_universe", lambda *a, **kw: ["000001"])
    monkeypatch.setattr(replay.DayReplay, "_prev_close", lambda *a: 10)
    monkeypatch.setattr(replay.DayReplay, "_prev_high", lambda *a: 10)
    monkeypatch.setattr(replay, "get_sector_map", hp.get_sector_map)
    monkeypatch.setattr(replay, "get_theme_map", hp.get_theme_map)
    monkeypatch.setattr(replay, "load_external_heat", lambda *_: {})
    monkeypatch.setattr(replay.MarketHistory, "seed_from_daily", lambda *_: 0)
    notifier = Mock(side_effect=AssertionError("replay must stay silent"))
    monkeypatch.setattr(notifier_module, "get_alert_notifier", notifier)
    results = []
    for enabled in (False, True):
        cfg = replay.ReplayConfig(enable_hot_pool=enabled, use_production_history=False,
            track=False, persist_context=False, cuts_mode="fixed", market_path=str(tmp_path / "market.json"))
        runner = replay.DayReplay(cache=cache, config=cfg)
        results.append(runner.run(DAY))
        if enabled:
            assert runner.last_hot_pool.notifications_enabled is False
            assert runner.last_hot_pool.config.premarket_seed_budget == hp.HotPoolCalibratedConfig().premarket_seed_budget
    assert results[1].hot_pool_candidates
    assert results[1].hot_pool_events
    assert results[1].records == results[0].records
    assert results[1].meta["candidate_codes"] == results[0].meta["candidate_codes"]
    assert len(results[1].meta["candidate_codes"]) == 1
    notifier.assert_not_called()


def test_unavailable_market_data_does_not_fabricate_sector_decay(state):
    quotes = {f"{i:06d}": quote(TS, 0) for i in range(20)}
    engine = state.sector_engine
    engine.step_frame(DAY, TS, quotes)
    engine.step_frame(DAY, TS + 60, {c: quote(TS + 60, 1) for c in quotes})
    pulse = engine.pulses["industry:测试行业"]
    assert pulse.is_confirmed
    previous = pulse.state
    engine.step_frame(DAY, TS + 61, {c: quote(TS + 61, 1) for c in quotes}, market_pct=None)
    assert pulse.state == previous
    assert pulse.freshness == "unavailable"
    assert not pulse.is_confirmed


def test_delayed_daily_context_retries_without_replacing_state(state, monkeypatch, tmp_path):
    from ats.fusion.shadow import FusionShadow
    import ats.fusion.context as context
    monkeypatch.setattr(hp, "load_hot_pool_state", lambda *_: None)
    monkeypatch.setattr(hp, "load_previous_day_carry_states", lambda *_: {})
    ctx = types.SimpleNamespace(ok=False, asof=lambda *_: dict(DAILY, is_structure_prejudged=1))
    monkeypatch.setattr(context, "get_daily_context", lambda: ctx)
    shadow = FusionShadow(root=str(tmp_path))
    shadow._last_hot_pool_save_ts = TS
    df = pd.DataFrame(dict(trade=[10.1], percent=[1], timestamp=[TS]), index=["000001"])
    shadow.step_hot_pool(df, TS)
    original = shadow.hot_pool
    ctx.ok = True
    shadow.step_hot_pool(df, TS + 1)
    assert shadow.hot_pool is original
    assert shadow._hot_pool_seeded_day == DAY
    assert "000001" in shadow.hot_pool.candidates


def test_capacity_pruned_admission_is_not_notified(state):
    state.notifications_enabled = True
    state.alert_callback = Mock()
    state.config.max_trend_watch = 0
    candidate(state)
    state.step_frame(DAY, TS, {"000001": quote()}, lambda *_: DAILY)
    assert state.seats["000001"].seat == "NONE"
    assert state.seats["000001"].first_observed_ts == 0
    assert state.seats["000001"].first_observed_ts_today == 0
    state.alert_callback.assert_not_called()
    assert not state.alerts_log
    assert not state.events_log


def test_per_frame_and_daily_activation_budgets_are_both_enforced(state):
    state.config.intraday_activation_budget = 1
    state.config.global_intraday_budget = 2
    engine = state.sector_engine
    engine.init_membership([f"{i:06d}" for i in range(20)])
    pulse = hp.SectorPulse("industry:测试行业", "industry", "测试行业", state="SUSTAINED")
    engine.pulses[pulse.sector_key] = pulse
    quotes = {f"{i:06d}": quote() for i in range(20)}
    for n in (1, 2):
        state._frame_activation_remaining = 1
        state.activate_from_sector_pulse(DAY, TS, pulse, quotes, lambda *_: DAILY)
        state._consume_delayed_budget(DAY, TS, quotes, lambda *_: DAILY)
        assert state.intraday_activated_count == n
    state._frame_activation_remaining = 1
    state.activate_from_sector_pulse(DAY, TS, pulse, quotes, lambda *_: DAILY)
    assert state.intraday_activated_count == 2
    assert len(state.budget_delayed_queue) == 18


def test_production_rejects_test_snapshot_and_older_snapshot_cannot_overwrite(state, tmp_path, monkeypatch):
    state.current_trade_date = DAY
    state.last_valid_ts = TS
    assert hp.save_hot_pool_state(state, str(tmp_path))
    state.last_valid_ts = TS - 1
    assert not hp.save_hot_pool_state(state, str(tmp_path))
    assert hp.load_hot_pool_state(DAY, str(tmp_path)).last_valid_ts == TS
    monkeypatch.setattr(hp, "_is_running_pytest", lambda: False)
    assert hp.load_hot_pool_state(DAY, str(tmp_path)) is None


def test_direct_state_driver_resets_daily_budget_and_rejects_past_day(state):
    candidate(state)
    state.step_frame(DAY, TS, {"000001": quote()}, lambda *_: DAILY)
    state.intraday_activated_count = 10
    state.step_frame("2026-11-09", TS + 3 * 86400, {}, lambda *_: DAILY)
    assert state.intraday_activated_count == 0
    assert state.candidates["000001"].source == "cross_day_carry"
    assert state.seats["000001"].trade_date == "2026-11-09"
    state.step_frame(DAY, TS + 3 * 86400 + 1, {}, lambda *_: DAILY)
    assert state.current_trade_date == "2026-11-09"
    assert state.late_frame_audit_log[-1]["reason"] == "past_trade_date_ignored"


def test_notification_queue_preserves_business_priority_and_distinct_observer_events():
    from collections import deque
    from ats.alert_notifier import AlertNotifier
    obj = types.SimpleNamespace(_notify_queue=deque(), _process_queue=Mock())
    for reason in ("观察入席", "晋级领涨"):
        AlertNotifier._enqueue_notification_item(obj, dict(code="000001", reason=reason, alert_only=True))
    AlertNotifier._enqueue_notification_item(obj, dict(code="000001", reason="业务信号"))
    assert [item["reason"] for item in obj._notify_queue] == ["业务信号", "观察入席", "晋级领涨"]


def test_state_paths_use_application_root_instead_of_working_directory(monkeypatch, tmp_path):
    import sys_utils
    import ats.fusion.replay as replay
    import ats.fusion.shadow as shadow
    import ats.ui.fusion_ladder_dialog as ui
    app_root = tmp_path / "app"
    cwd = tmp_path / "elsewhere"
    cwd.mkdir()
    monkeypatch.chdir(cwd)
    monkeypatch.delenv("INSTOCK_APP_ROOT", raising=False)
    monkeypatch.setattr(sys_utils, "get_app_root", lambda: str(app_root))
    monkeypatch.setattr(ui, "load_config_node", lambda *a: "")
    assert hp._app_root() == replay._app_root() == shadow._app_root() == str(app_root)
    assert ui._shadow_dir_candidates() == [str(app_root / "logs" / "fusion_shadow")]
