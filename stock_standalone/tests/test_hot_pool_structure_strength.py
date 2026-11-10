"""结构强度驱动的独立热榜入席回归。"""

import pandas as pd
import pytest
import numpy as np

import ats.fusion.hot_pool as hp
from ats.fusion.sector import SectorMap, ThemeMap


DAY = "2026-11-09"
TS = pd.Timestamp(f"{DAY} 10:00:00").timestamp()


@pytest.fixture
def state(monkeypatch):
    sector_map = SectorMap.__new__(SectorMap)
    sector_map.code2sector = {}
    theme_map = ThemeMap.__new__(ThemeMap)
    theme_map.code2tags = {}
    monkeypatch.setattr(hp, "get_sector_map", lambda: sector_map)
    monkeypatch.setattr(hp, "get_theme_map", lambda: theme_map)
    result = hp.HotPoolState()
    result.notifications_enabled = False
    return result


def _quote(price, pct, vwap, ratio, volume, opening, ts=TS):
    return {
        "price": price,
        "percent": pct,
        "vwap": vwap,
        "ratio": ratio,
        "volume": volume,
        "open": opening,
        "ts": ts,
    }


BREAKOUT_DAILY = {
    "vwap3": 3.652,
    "vwap5": 3.592,
    "vwap10": 3.474,
    "vwap_prev9_value": 5974502912,
    "vwap_prev9_volume": 1710244344,
    "close_pre1": 3.81,
    "hi_pre1": 3.81,
    "hi_10d": 3.97,
    "vwap10_hold_days": 5,
    "amp_6d": 27.24,
}

TREND_HOLD_DAILY = {
    "vwap3": 53,
    "vwap5": 50,
    "vwap10": 45,
    "vwap_prev9_value": 450000,
    "vwap_prev9_volume": 10000,
    "close_pre1": 57,
    "hi_pre1": 59,
    "hi_10d": 59,
    "vwap10_hold_days": 5,
}


def test_breakout_structure_activates_without_seed_or_sector_resonance(state):
    daily = {"601188": BREAKOUT_DAILY}
    state.step_frame(
        DAY,
        TS,
        {"601188": _quote(4.19, 9.97, 4.1, 1.2, 1e7, 4.19)},
        lambda code, _day: daily.get(code, {}),
    )

    assert "601188" in state.candidates
    assert state.candidates["601188"].source == "intraday_structure"
    assert state.seats["601188"].seat == "TREND_WATCH"
    assert state.seats["601188"].evidence["structure_strength"]["stage"] == "BREAKOUT"
    assert "cost_lift_pct" in state.seats["601188"].evidence["structure_strength"]
    assert "historical_strength_pct" in state.seats["601188"].evidence["structure_strength"]


def test_trend_hold_structure_activates_on_consolidation_day(state):
    daily = {"300949": TREND_HOLD_DAILY}
    state.step_frame(
        DAY,
        TS,
        {"300949": _quote(56.3, -1.2, 55.8, 0.6, 1000, 55.5)},
        lambda code, _day: daily.get(code, {}),
    )

    assert state.seats["300949"].seat == "TREND_WATCH"
    assert state.seats["300949"].evidence["structure_strength"]["stage"] == "TREND_HOLD"


@pytest.mark.parametrize(
    "daily,quote",
    [
        (BREAKOUT_DAILY, _quote(4.19, 9.97, 4.1, 1.2, 1e7, 4.19, TS - 120)),
        ({k: v for k, v in BREAKOUT_DAILY.items() if k not in ("vwap_prev9_value", "vwap_prev9_volume")},
         _quote(4.19, 9.97, 4.1, 1.2, 1e7, 4.19)),
        (BREAKOUT_DAILY, _quote(4.19, 9.97, 4.1, 1.2, 0, 4.19)),
        (BREAKOUT_DAILY, _quote(3.3, 9.97, 3.5, 1.2, 1e7, 4.19)),
    ],
    ids=["stale_quote", "missing_prev9", "missing_real_volume", "below_intraday_vwap"],
)
def test_structure_activation_requires_fresh_verified_support(state, daily, quote):
    code = "601188"
    state.step_frame(DAY, TS, {code: quote}, lambda _code, _day: daily)

    assert code not in state.candidates
    assert state.seats.get(code) is None or state.seats[code].seat == "NONE"


def test_high_pct_without_historical_structure_does_not_activate(state):
    daily = {
        "vwap3": 0,
        "vwap5": 0,
        "vwap10": 3.474,
        "vwap_prev9_value": 5974502912,
        "vwap_prev9_volume": 1710244344,
        "close_pre1": 3.0,
        "hi_pre1": 0,
        "hi_10d": 0,
        "vwap10_hold_days": 0,
        "amp_6d": 27.24,
    }
    state.step_frame(
        DAY,
        TS,
        {"601188": _quote(4.19, 9.97, 4.1, 1.2, 1e7, 4.19)},
        lambda _code, _day: daily,
    )

    assert "601188" not in state.candidates


def test_overextended_structure_yields_candidate_budget_to_lower_vwap_bias(state):
    state.config.global_intraday_budget = 1
    state.config.intraday_activation_budget = 1
    state.config.structure_candidate_budget = 1
    daily_by_code = {"601188": BREAKOUT_DAILY, "000001": TREND_HOLD_DAILY}
    quotes = {
        "601188": _quote(4.19, 9.97, 4.1, 1.2, 1e7, 4.19),
        "000001": _quote(56.3, -1.2, 55.8, 0.6, 1000, 55.5),
    }
    state.step_frame(DAY, TS, quotes, lambda code, _day: daily_by_code[code])

    assert "000001" in state.candidates
    assert "601188" not in state.candidates


def test_repeated_quote_timestamp_does_not_advance_seat_or_duplicate_event(state):
    daily = {"601188": BREAKOUT_DAILY}
    quotes = {"601188": _quote(4.19, 9.97, 4.1, 1.2, 1e7, 4.19)}
    getter = lambda code, _day: daily.get(code, {})
    state.step_frame(DAY, TS, quotes, getter)
    seat = state.seats["601188"]
    sustained_bars = seat.sustained_bars
    event_count = len(state.events_log)

    state.step_frame(DAY, TS, quotes, getter)

    assert seat.sustained_bars == sustained_bars
    assert len(state.events_log) == event_count


def test_round_trip_keeps_structure_diagnostics_and_daily_unique_codes(state):
    state.current_trade_date = DAY
    state.frame_diagnostics = {"event_ts": TS, "structure_count": 1}
    state.candidates["601188"] = hp.CandidateActivation(
        "601188", DAY, TS, "intraday_structure", "structure", ""
    )
    state.candidates["601188"].evidence_ids["structure_strength"] = {
        "stage": "BREAKOUT", "score": 91.0
    }

    restored = hp.HotPoolState.from_dict(state.to_dict())

    assert restored.frame_diagnostics == state.frame_diagnostics
    assert restored.candidates["601188"].source == "intraday_structure"
    assert restored._intraday_activated_codes == set()
    assert restored.intraday_activated_count == 0
    assert restored.candidates["601188"].evidence_ids["structure_strength"]["stage"] == "BREAKOUT"


def test_structure_candidate_is_observed_after_sector_daily_budget_is_full(state):
    state.intraday_activated_count = state.config.global_intraday_budget
    daily = {"300949": TREND_HOLD_DAILY}
    state.step_frame(
        DAY,
        TS,
        {"300949": _quote(56.3, -1.2, 55.8, 0.6, 1000, 55.5)},
        lambda code, _day: daily.get(code, {}),
    )

    assert state.candidates["300949"].source == "intraday_structure"
    assert state.intraday_activated_count == state.config.global_intraday_budget


def test_quote_with_explicit_prior_trade_date_is_stale_even_with_current_timestamp():
    quote = _quote(4.19, 9.97, 4.1, 1.2, 1e7, 4.19)
    quote["trade_date"] = "2026-11-06"

    assert not hp.quote_is_fresh(quote, TS)


def test_rolling_structure_budget_discovers_breakout_and_keeps_earlier_hold_history(state):
    state.config.structure_candidate_budget = 1
    state.config.intraday_activation_budget = 1
    daily = {"300949": TREND_HOLD_DAILY, "601188": BREAKOUT_DAILY}
    first = {"300949": _quote(56.3, -1.2, 55.8, 0.6, 1000, 55.5, TS)}
    state.step_frame(DAY, TS, first, lambda code, _day: daily.get(code, {}))
    first_seen = state.candidates["300949"].candidate_activated_ts

    second = {
        "300949": _quote(56.4, -1.0, 55.9, 0.6, 1100, 55.5, TS + 60),
        "601188": _quote(4.19, 9.97, 4.1, 1.2, 1e7, 4.19, TS + 60),
    }
    state.step_frame(DAY, TS + 60, second, lambda code, _day: daily.get(code, {}))

    assert state.candidates["300949"].candidate_activated_ts == first_seen == TS
    assert state.candidates["300949"].source == "intraday_structure"
    assert state.candidates["601188"].source == "intraday_structure"
    assert state.candidates["601188"].candidate_activated_ts == TS + 60


def _replay_cache(ts, offset=0):
    dtype = [("time", "i8")] + [(name, "f8") for name in
        ("open", "high", "low", "close", "volume", "cum_vol_start")]
    arr = np.zeros(5, dtype=dtype)
    arr["time"] = [ts - 86400, ts + offset, ts + 180 + offset,
                    ts + 360 + offset, ts + 540 + offset]
    arr["close"] = [10.0, 10.1, 10.2, 10.3, 10.4]
    arr["open"] = arr["close"] * 0.998
    arr["high"] = arr["close"] * 1.004
    arr["low"] = arr["close"] * 0.996
    arr["volume"] = [1000, 100, 200, 300, 400]
    return arr


def test_align_preserves_quote_ts_and_cumulative_volume_on_forward_fill(monkeypatch):
    import ats.fusion.replay as replay

    monkeypatch.setattr(replay.DayReplay, "_prev_close", lambda *_: 9.9)
    monkeypatch.setattr(replay.DayReplay, "_prev_high", lambda *_: 10.0)
    runner = replay.DayReplay(cache={"000001": _replay_cache(TS), "000002": _replay_cache(TS, 60)})

    aligned = runner._align(["000001", "000002"], DAY)

    row = aligned["codes"].index("000001")
    clock = aligned["clock"]
    filled = np.flatnonzero((~aligned["new_bar"][row]) & (clock > TS + 180))
    assert len(filled)
    col = int(filled[0])
    assert aligned["quote_ts"][row, col] == aligned["quote_ts"][row, col - 1]
    assert aligned["mat"]["cum_vol"][row, col] == aligned["mat"]["cum_vol"][row, col - 1]


def test_replay_hot_pool_receives_original_quote_times_and_cumulative_volume(monkeypatch, tmp_path):
    import ats.fusion.replay as replay

    captured = []

    class SpyHotPool(hp.HotPoolState):
        def step_frame(self, **kwargs):
            captured.append(kwargs)
            self.last_valid_ts = kwargs["event_ts"]

    monkeypatch.setattr(hp, "HotPoolState", SpyHotPool)
    monkeypatch.setattr(replay.DayReplay, "_universe", lambda self, *a, **kw: ["000001", "000002"])
    monkeypatch.setattr(replay.DayReplay, "_prev_close", lambda *_: 9.9)
    monkeypatch.setattr(replay.DayReplay, "_prev_high", lambda *_: 10.0)
    monkeypatch.setattr(replay, "get_daily_context", lambda: type("Ctx", (), {"ok": False})())
    monkeypatch.setattr(replay, "get_sector_map", hp.get_sector_map)
    monkeypatch.setattr(replay, "get_theme_map", hp.get_theme_map)
    monkeypatch.setattr(replay, "load_external_heat", lambda *_: {})
    monkeypatch.setattr(replay.MarketHistory, "seed_from_daily", lambda *_: 0)
    cache = {"000001": _replay_cache(TS), "000002": _replay_cache(TS, 60)}
    cfg = replay.ReplayConfig(enable_hot_pool=True, use_production_history=False,
        track=False, persist_context=False, cuts_mode="fixed", market_path=str(tmp_path / "market.json"),
        top_n=2, structure_seed_n=0)

    runner = replay.DayReplay(cache=cache, config=cfg)
    runner.run(DAY)

    assert captured
    filled = next(frame for frame in captured if "000001" in frame["quotes_map"] and
                  frame["quotes_map"]["000001"]["ts"] < frame["event_ts"])
    quote = filled["quotes_map"]["000001"]
    assert quote["ts"] == float(TS + 240)
    assert quote["volume"] == pytest.approx(100.0)
    assert all(not obs["vwap"]["including_current"].get("10")
               for obs in filled["obs_evidence_map"].values())


def _multi_day_cache(days):
    dtype = [("time", "i8")] + [(name, "f8") for name in
        ("open", "high", "low", "close", "volume", "cum_vol_start")]
    rows = []
    for day_index, day in enumerate(days):
        start = pd.Timestamp(f"{day} 10:00:00").timestamp()
        for bar_index in range(4):
            price = 10.0 + day_index * 0.1 + bar_index * 0.02
            rows.append((start + bar_index * 180, price * .998, price * 1.004,
                         price * .996, price, 100.0 + bar_index, 0.0))
    arr = np.array(rows, dtype=dtype)
    return {"000001": arr}


def test_replay_carries_only_immediately_previous_available_trading_day(monkeypatch, tmp_path):
    import ats.fusion.replay as replay

    carry_calls = []

    class CarrySpyHotPool(hp.HotPoolState):
        def carry_from_previous_day(self, trade_date, carried_states, carry_ts=0.0):
            carry_calls.append((trade_date, dict(carried_states)))
            return super().carry_from_previous_day(trade_date, carried_states, carry_ts)

    monkeypatch.setattr(hp, "HotPoolState", CarrySpyHotPool)
    monkeypatch.setattr(replay.DayReplay, "_universe", lambda self, *a, **kw: ["000001"])
    monkeypatch.setattr(replay.DayReplay, "_prev_close", lambda *_: 9.9)
    monkeypatch.setattr(replay.DayReplay, "_prev_high", lambda *_: 10.0)
    monkeypatch.setattr(replay, "get_daily_context", lambda: type("Ctx", (), {"ok": False})())
    monkeypatch.setattr(replay, "get_sector_map", hp.get_sector_map)
    monkeypatch.setattr(replay, "get_theme_map", hp.get_theme_map)
    monkeypatch.setattr(replay, "load_external_heat", lambda *_: {})
    monkeypatch.setattr(replay.MarketHistory, "seed_from_daily", lambda *_: 0)
    days = ["2026-11-05", DAY, "2026-11-10"]
    cfg = replay.ReplayConfig(enable_hot_pool=True, use_production_history=False,
        track=False, persist_context=False, cuts_mode="fixed", market_path=str(tmp_path / "market.json"),
        top_n=1, structure_seed_n=0)

    consecutive = replay.DayReplay(cache=_multi_day_cache(days[:2]), config=cfg)
    consecutive.run(days[0])
    consecutive.run(days[0])  # 同日重跑不得继承。
    assert carry_calls == []
    consecutive.last_hot_pool.seats["000001"] = hp.StockSeatState(
        "000001", days[0], seat="TREND_WATCH", first_observed_ts=TS - 86400
    )
    consecutive.run(days[1])
    assert len(carry_calls) == 1
    assert carry_calls[0][0] == days[1]
    assert "000001" in carry_calls[0][1]
    assert consecutive.last_hot_pool.candidates["000001"].source == "cross_day_carry"

    carry_calls.clear()
    gap = replay.DayReplay(cache=_multi_day_cache(days), config=cfg)
    gap.run(days[0])
    gap.last_hot_pool.seats["000001"] = hp.StockSeatState(
        "000001", days[0], seat="TREND_WATCH", first_observed_ts=TS - 86400
    )
    gap.run(days[2])  # 中间存在另一交易日数据但未回放，不应跨过它继承。
    assert carry_calls == []
