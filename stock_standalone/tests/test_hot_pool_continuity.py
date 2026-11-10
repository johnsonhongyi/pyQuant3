"""连续观察的因果性、跨日/重启恢复及真实行情资格隔离。"""
from types import SimpleNamespace

import numpy as np
import pandas as pd
import pytest

from ats.fusion.hot_pool import HotPoolState
from ats.fusion.hot_pool_history import build_history, record_strength
from ats.fusion.replay import DayReplay


DAY = "2026-11-09"
TS = pd.Timestamp(f"{DAY} 10:00:00").timestamp()
DAILY = dict(vwap3=10.1, vwap5=10, vwap10=9.8, vwap_prev9_value=98000,
             vwap_prev9_volume=10000, close_pre1=10.1, hi_pre1=10.2,
             hi_10d=10.2, vwap10_hold_days=5, amp_6d=10)


def history(ts=TS):
    result = {}
    record_strength(result, "000001", DAY, ts, 10.5,
                    dict(stage="BREAKOUT", score=85, qualified=True, vwap_supported=True), "test_proxy")
    return result


def quote(ts, px=10.5):
    return dict(price=px, percent=3, vwap=10.4, volume=50000,
                ratio=1.2, open=10.1, high=10.5, low=10.1, ts=ts)


def test_history_appears_without_claiming_live_discovery_or_freshness():
    state = HotPoolState()
    state.notifications_enabled = False
    state.merge_observation_history(history(), "2026-11-10", TS + 86400)
    stock = state.seats["000001"]
    assert stock.seat == "NONE"
    assert stock.evidence["freshness"] == "awaiting_quote"
    assert stock.first_observed_ts == stock.first_observed_ts_today == 0
    assert not state._seat_is_current(stock, TS + 86400)


def test_history_does_not_bypass_current_quote_and_structure():
    state = HotPoolState()
    state.notifications_enabled = False
    state.current_trade_date = "2026-11-10"
    state.merge_observation_history(history(), "2026-11-10", TS + 86400)
    state.step_frame("2026-11-10", TS + 86400, {"000001": quote(TS)}, lambda *_: DAILY)
    assert state.seats["000001"].seat == "NONE"
    assert not state.alerts_log
    state.step_frame("2026-11-10", TS + 86401, {"000001": quote(TS + 86401, 8)}, lambda *_: DAILY)
    assert state.seats["000001"].seat == "NONE"
    assert not state.seats["000001"].evidence["structure_strength"]["qualified"]


def test_cross_day_and_restart_preserve_trajectory_without_reusing_today_discovery():
    state = HotPoolState()
    state.notifications_enabled = False
    state.current_trade_date = DAY
    state.merge_observation_history(history(TS - 180), DAY, TS)
    state.step_frame(DAY, TS, {"000001": quote(TS)}, lambda *_: DAILY)
    assert state.seats["000001"].seat == "TREND_WATCH"
    assert state.observation_history["000001"][0]["listed"] is True
    first = state.seats["000001"].first_observed_ts
    state.step_frame("2026-11-10", TS + 86400, {}, lambda *_: DAILY)
    stock = state.seats["000001"]
    assert stock.first_observed_ts == first
    assert stock.first_observed_ts_today == 0
    assert stock.evidence["previous_session"]["structure_strength"]["qualified"]
    restored = HotPoolState.from_dict(state.to_dict())
    assert restored.observation_history == state.observation_history
    assert restored.seats["000001"].evidence == stock.evidence


def test_restart_merge_is_idempotent_and_preserves_earliest_and_newest():
    state = HotPoolState()
    state.observation_history = history(TS + 180)
    early = history(TS)
    state.merge_observation_history(early, DAY, TS + 360)
    once = state.to_dict()
    state.merge_observation_history(early, DAY, TS + 360)
    assert state.to_dict() == once
    row = state.observation_history["000001"][0]
    assert row["first_ts"] == TS
    assert row["last_ts"] == TS + 180
    assert row["supported_bars"] == 2
    assert early["000001"][0]["last_ts"] == TS


def test_repeated_tick_in_same_three_minute_bar_is_not_extra_support():
    rows = history()
    strength = rows["000001"][0]["strength"]
    record_strength(rows, "000001", DAY, TS + 1, 10.6, strength, "live")
    assert rows["000001"][0]["supported_bars"] == 1


def test_signal_merge_keeps_earliest_discovery_and_latest_strength():
    from ats.fusion.hot_pool_history import merge_day
    early = history()["000001"][0]
    early["signals"] = {"gradient": dict(first_ts=TS, last_ts=TS, evidence=dict(tier=2))}
    later = history(TS + 180)["000001"][0]
    later["signals"] = {"gradient": dict(first_ts=TS + 180, last_ts=TS + 180, evidence=dict(tier=3))}
    merged = merge_day(early, later)
    assert merged["signals"]["gradient"]["first_ts"] == TS
    assert merged["signals"]["gradient"]["evidence"]["tier"] == 3


def test_future_daily_history_is_rejected():
    state = HotPoolState()
    state.merge_observation_history(history(TS + 3600), DAY, TS)
    assert not state.observation_history
    assert not state.candidates


def test_historical_minute_reconstruction_uses_published_bars_only():
    dtype = [("time", "i8")] + [(name, "f8") for name in ("open", "high", "low", "close", "volume")]
    data = np.zeros(5, dtype=dtype)
    data["time"] = np.arange(5) * 180 + TS
    data["close"] = [10.5, 10.6, 10.7, 10.8, 100]
    data["open"] = data["close"] - .01
    data["high"] = data["close"] + .01
    data["low"] = data["close"] - .02
    data["volume"] = 1000
    replay = DayReplay(cache={"000001": data})
    context = SimpleNamespace(asof=lambda *_: DAILY)
    cutoff = float(replay._slice_day("000001", DAY)["ts"][1])
    result, diagnostics = build_history(replay, context, cutoff)
    assert diagnostics["bars"] == 2
    assert result["000001"][0]["last_ts"] == cutoff
    assert result["000001"][0]["last_price"] == 10.6
    assert result["000001"][0]["peak_score"] < 1000


def test_existing_gradient_signal_is_retained_without_direct_seat_admission():
    state = HotPoolState()
    state.current_trade_date = DAY
    state.record_gradient_observation("000001", DAY, TS, 3, .8, ["STRUCTURE_CONFIRM"])
    assert state.candidates["000001"].source == "fused_signal"
    assert state.observation_history["000001"][0]["signals"]["gradient"]["evidence"]["tier"] == 3
    assert not state.seats
    assert not state.alerts_log


def test_historical_candidate_competes_for_same_frame_activation_budget():
    state = HotPoolState()
    state.notifications_enabled = False
    state.current_trade_date = DAY
    state.config.structure_candidate_budget = 0
    state.merge_observation_history(history(TS - 180), DAY, TS)
    state.step_frame(DAY, TS, {"000001": quote(TS)}, lambda *_: DAILY)
    assert state.seats["000001"].seat == "NONE"
    assert state.candidates["000001"].evidence_ids["awaiting_structure_activation"]
    assert state.frame_diagnostics["structure_deferred"] == 1
    state.config.structure_candidate_budget = 1
    state.step_frame(DAY, TS + 180, {"000001": quote(TS + 180)}, lambda *_: DAILY)
    assert state.seats["000001"].seat == "TREND_WATCH"
    assert state.seats["000001"].first_observed_ts_today == TS + 180


def test_waiting_history_can_take_new_activation_budget_without_a_second_quote():
    state = HotPoolState()
    state.notifications_enabled = False
    state.current_trade_date = DAY
    state.config.structure_candidate_budget = 0
    state.merge_observation_history(history(TS - 180), DAY, TS)
    state.step_frame(DAY, TS, {"000001": quote(TS)}, lambda *_: DAILY)
    assert state.seats["000001"].peak_price == 0
    state.config.structure_candidate_budget = 1
    state.step_frame(DAY, TS + 1, {"000001": quote(TS)}, lambda *_: DAILY)
    assert state.seats["000001"].seat == "TREND_WATCH"
    assert state.seats["000001"].first_observed_ts_today == TS + 1
    assert state.observation_history["000001"][-1]["supported_bars"] == 2


def test_fast_observer_uses_real_previous_same_clock_volume_and_preserves_quote_time():
    from ats.fusion.hot_pool_feed import prepare_frame
    tick = pd.Timestamp.fromtimestamp(TS)
    second = tick.hour * 3600 + tick.minute * 60 + tick.second
    raw = pd.DataFrame(dict(close=[10.5, 10.5], trade=[0, 0], vol=[0, 0], llastp=[10, 10], volume=[3000, 3000],
                            turnover=[31200, 31200], ticktime=[tick, tick]), index=["000001", "000002"])
    profiles = {"000001": [(np.array([second - 180, second + 180]), np.array([1000, 10000])),
                            (np.array([second - 180]), np.array([2000]))]}
    frame = prepare_frame(raw, profiles, use_same_clock=True)
    assert frame.at["000001", "vol_ratio"] == 2
    assert pd.isna(frame.at["000002", "vol_ratio"])
    assert frame.at["000001", "percent"] == pytest.approx(5)
    assert frame.at["000001", "trade"] == 10.5
    assert frame.at["000001", "vol"] == 3000
    assert frame.at["000001", "turnover"] == 31200
    assert frame.at["000001", "ticktime"] == tick
    assert frame.attrs["quote_source"] == "sina_observer_readonly"


def test_slow_scan_cannot_overwrite_a_new_fast_observation():
    from ats.fusion.shadow import FusionShadow
    shadow = FusionShadow.__new__(FusionShadow)
    shadow._hot_pool_observer_last_success = TS
    shadow._step_hot_pool_frame = lambda *_: pytest.fail("slow stale frame was accepted")
    shadow.step_hot_pool(pd.DataFrame(dict(price=[10])), TS + 5)


def test_failed_fast_frame_cannot_refresh_success_clock_from_old_diagnostics():
    from ats.fusion.shadow import FusionShadow
    shadow = FusionShadow.__new__(FusionShadow)
    shadow.hot_pool = SimpleNamespace(last_valid_ts=TS - 120, frame_diagnostics={"fresh_quote_count": 1})
    shadow._step_hot_pool_frame = lambda *_: None
    frame = pd.DataFrame(dict(price=[10]))
    frame.attrs["quote_source"] = "sina_observer_readonly"
    shadow.step_hot_pool(frame, TS)
    assert getattr(shadow, "_hot_pool_observer_last_success", 0) == 0


def test_zero_volume_opening_bar_does_not_discard_whole_previous_day():
    from ats.fusion.hot_pool_feed import volume_profiles
    fake = SimpleNamespace(cache={"000001": None}, days=lambda: ["2026-11-06", DAY],
        _slice_day=lambda *_: dict(ts=np.array([TS - 86400, TS - 86400 + 180]),
                                  cum_vol=np.array([0., 1000.])))
    profiles, days = volume_profiles(fake, DAY)
    assert days == ["2026-11-06"]
    assert profiles["000001"][0][1].tolist() == [1000.]


def test_missing_minute_profile_uses_verified_daily_volume_without_lunch_inflation():
    import time
    from ats.fusion.hot_pool_feed import same_clock_ratios, verified_daily_mean
    ts = time.mktime(time.strptime(f"{DAY} 12:30:00", "%Y-%m-%d %H:%M:%S"))
    assert verified_daily_mean(dict(vol_ma5=24000)) is None
    daily_mean = verified_daily_mean(dict(vol_ma5=24000, vwap_prev9_volume=90000))
    assert same_clock_ratios({}, "000001", [ts], [12000], daily_mean)[0] == 1
    assert np.isnan(same_clock_ratios({}, "000001", [ts], [12000])[0])


def test_live_native_ratio_uses_observed_increment_without_defaulting_to_one():
    from ats.fusion.hot_pool_feed import live_native_ratio
    references = {"000001": (np.array([TS - 600, TS - 420, TS - 240, TS + 10]),
                              np.array([100., 200., 300., 999999.]))}
    samples = {}
    assert np.isnan(live_native_ratio(references, samples, "000001", TS, 1000))
    assert live_native_ratio(references, samples, "000001", TS + 10, 1100) == .5
    assert live_native_ratio(references, samples, "000001", TS + 20, 1400) == 2
    assert np.isnan(live_native_ratio(references, samples, "000001", TS + 200, 10000))
    assert np.isnan(live_native_ratio(references, samples, "000001", TS + 30, 10))


def test_native_reference_loading_excludes_future_trading_days():
    from ats.fusion.hot_pool_feed import native_volume_references
    replay = SimpleNamespace(cache={"000001": None}, days=lambda: [DAY, "2026-11-10"],
        _slice_day=lambda code, day: dict(ts=np.array([TS]), volume=np.array([100.])))
    references = native_volume_references(replay, DAY)
    assert references["000001"][0].tolist() == [TS]


def test_live_volume_reference_can_warm_up_from_observed_data_when_cache_is_missing():
    from ats.fusion.hot_pool_feed import live_native_ratio
    references, samples = {}, {}
    for elapsed in (0, 60, 120, 180, 240, 300):
        assert np.isnan(live_native_ratio(references, samples, "000001", TS + elapsed, 1000 + elapsed))
    assert np.isnan(live_native_ratio(references, samples, "000001", TS + 360, 1360))
    for elapsed in (420, 480):
        ratio = live_native_ratio(references, samples, "000001", TS + elapsed, 1000 + elapsed)
    assert ratio == 1
    assert references["000001"][1].tolist() == [180]


def test_observer_starts_once_and_stops_without_waiting_on_shadow_lock(monkeypatch):
    import threading
    import ats.fusion.hot_pool as hp
    import ats.fusion.hot_pool_feed as feed
    from ats.fusion.shadow import FusionShadow
    shadow = FusionShadow.__new__(FusionShadow)
    shadow.cfg = {}
    shadow._hot_pool_observer_guard = threading.Lock()
    shadow._hot_pool_observer_stop = threading.Event()
    monkeypatch.setattr(hp, "_is_running_pytest", lambda: False)
    monkeypatch.setattr(feed, "run_observer", lambda owner, event: event.wait(5))
    shadow.start_hot_pool_observer()
    first = shadow._hot_pool_observer_thread
    shadow.start_hot_pool_observer()
    assert shadow._hot_pool_observer_thread is first
    shadow.stop_hot_pool_observer()
    first.join(timeout=1)
    assert not first.is_alive()
    shadow.start_hot_pool_observer()
    assert shadow._hot_pool_observer_thread is first


def test_disk_restart_preserves_history_and_observation_identity(tmp_path):
    from ats.fusion.hot_pool import save_hot_pool_state, load_hot_pool_state
    state = HotPoolState()
    state.current_trade_date = DAY
    state.merge_observation_history(history(), DAY, TS + 180)
    state.quote_volume_windows = {"000001": [(TS, 1000.), (TS + 10, 1100.)]}
    state.quote_volume_references = {"000001": [[TS - 180], [200.]]}
    assert save_hot_pool_state(state, str(tmp_path))
    loaded = load_hot_pool_state(DAY, str(tmp_path))
    assert loaded is not None
    assert loaded.observation_history == state.observation_history
    assert loaded.seats["000001"].first_observed_ts_today == 0
    assert loaded.quote_volume_windows == state.quote_volume_windows
    assert loaded.quote_volume_references == state.quote_volume_references


def test_restart_volume_window_resumes_without_fabricating_a_new_day():
    from ats.fusion.hot_pool_feed import restore_volume_state, live_native_ratio
    state = HotPoolState()
    state.current_trade_date = DAY
    state.quote_volume_windows = {"000001": [(TS, 1000.), (TS + 10, 1100.)]}
    state.quote_volume_references = {"000001": [[TS - 180], [200.]]}
    references = {}
    samples = restore_volume_state(state, references, DAY, TS + 20)
    assert live_native_ratio(references, samples, "000001", TS + 20, 1400) == 2
    assert restore_volume_state(state, {}, "2026-11-10", TS + 86400) == {}
    assert restore_volume_state(state, {}, DAY, TS + 3600) == {}


def test_background_recovery_can_use_saved_history_without_minute_cache(monkeypatch, tmp_path):
    import ats.fusion.hot_pool as hp
    import ats.fusion.context as context
    import ats.fusion.replay as replay
    from ats.fusion.shadow import FusionShadow
    saved = HotPoolState()
    saved.observation_history = history()
    (tmp_path / f"hot_pool_{DAY}.json").write_text("{}", encoding="utf-8")
    shadow = FusionShadow.__new__(FusionShadow)
    shadow.cfg = {}
    shadow._root = shadow._log_dir = str(tmp_path)
    shadow.hot_pool = HotPoolState()
    monkeypatch.setattr(hp, "_is_running_pytest", lambda: False)
    monkeypatch.setattr(hp, "load_hot_pool_state", lambda *args: saved)
    monkeypatch.setattr(context, "get_daily_context", lambda: SimpleNamespace(ok=False))
    monkeypatch.setattr(replay, "default_cache_path", lambda: "")
    shadow._poll_hot_pool_history(DAY, TS + 180)
    thread, _, _ = shadow._hot_pool_history_job
    thread.join(timeout=5)
    assert not thread.is_alive()
    shadow._poll_hot_pool_history(DAY, TS + 181)
    assert shadow.hot_pool.history_diagnostics["status"] == "archived_only"
    assert shadow.hot_pool.history_diagnostics["days"] == [DAY]
    assert shadow.hot_pool.observation_history == history()


@pytest.mark.parametrize("resample", ["d", "3d", "w"])
def test_upstream_increment_keeps_price_and_quote_time_together(resample):
    import ast
    from contextlib import nullcontext
    from pathlib import Path
    from sys_utils import get_app_root
    from JohnsonUtil import commonTips as cct

    source = Path(get_app_root()) / "data_utils.py"
    tree = ast.parse(source.read_text(encoding="utf-8-sig"))
    function = next(node for node in tree.body if isinstance(node, ast.FunctionDef)
                    and node.name == "_run_main_pipeline")
    incoming = pd.DataFrame(dict(close=[10.5], ticktime=[pd.Timestamp.fromtimestamp(TS)],
                                 timel=[TS], dt=[DAY]), index=["000001"])
    old = incoming.copy()
    old["ticktime"] = pd.Timestamp.fromtimestamp(TS - 3600)
    old["timel"] = TS - 3600
    old["close"] = 10
    captured = {}

    class Merged(Exception):
        pass

    def capture(frame):
        captured["frame"] = frame
        raise Merged()

    scope = dict(timed_ctx=lambda *a, **k: nullcontext(), cct=cct,
        tdd=SimpleNamespace(getSinaAlldf=lambda **kwargs: incoming),
        ct=SimpleNamespace(json_countVol=0, json_countType=0),
        process_merged_sina_with_history=capture)
    exec(compile(ast.Module(body=[function], type_ignores=[]), str(source), "exec"), scope)
    with pytest.raises(Merged):
        scope["_run_main_pipeline"](None, None, None, "all", resample, "", pd.DataFrame(), old, False)
    frame = captured["frame"]
    assert frame.at["000001", "close"] == 10.5
    assert frame.at["000001", "timel"] == TS
    assert frame.at["000001", "ticktime"].to_pydatetime().timestamp() == TS
