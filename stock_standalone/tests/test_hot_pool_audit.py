"""隔离验证冻结热榜审计的独立参考、未来结果与汇总分母。"""

import numpy as np
import pytest
import time

from ats.fusion.hot_pool_audit import (aggregate, forward_outcome, independent_reference,
    published_series, relabel_run, write_json)
from ats.fusion.structure_strength import build_structure_strength
import ats.fusion.hot_pool as hp
from ats.fusion.sector import SectorMap, ThemeMap


AUDIT_DAY = "2026-11-09"
RESERVE_TS = time.mktime(time.strptime(f"{AUDIT_DAY} 10:00:00", "%Y-%m-%d %H:%M:%S"))


def _series(ts, close=None, vwap=None, volume=None, high=None, low=None):
    n = len(ts)
    close = np.asarray(close if close is not None else [11.0] * n, dtype=float)
    return {
        "ts": np.asarray(ts, dtype=float),
        "close": close,
        "vwap": np.asarray(vwap if vwap is not None else [10.0] * n, dtype=float),
        "volume": np.asarray(volume if volume is not None else [100.0] * n, dtype=float),
        "high": np.asarray(high if high is not None else close, dtype=float),
        "low": np.asarray(low if low is not None else close, dtype=float),
    }


def test_independent_reference_uses_only_price_structure_and_three_supported_bars():
    ts = np.array([1000, 1180, 1360, 1540], dtype=float)
    series = _series(ts, close=[11.0] * 4, vwap=[10.5] * 4, volume=[100] * 4)
    daily = {"ma5": 10.8, "ma10": 10.5, "ma20": 10.0, "ret10d": 6.0, "hi_10d": 12.0}

    result = independent_reference(series, daily)

    assert result["supported"].tolist() == [True] * 4
    assert result["confirmed"].tolist() == [False, False, True, True]
    assert result["first_ts"] == 1360
    assert "score" not in result


def test_independent_reference_does_not_join_support_across_midday_gap():
    series = _series([1000, 1180, 1600], close=[11.0] * 3,
                     vwap=[10.5] * 3, volume=[100] * 3)
    daily = {"ma5": 10.8, "ma10": 10.5, "ma20": 10.0, "ret10d": 6.0}

    result = independent_reference(series, daily)

    assert result["supported"].all()
    assert not result["confirmed"].any()
    assert result["first_ts"] is None


@pytest.mark.parametrize(
    "high,low,expected",
    [
        ([102.1, 100.0], [100.0, 98.0], "follow_through"),
        ([100.0, 100.0], [98.4, 100.0], "adverse_first"),
        ([102.1, 100.0], [98.4, 100.0], "adverse_first"),
        ([100.0, 100.0], [100.0, 100.0], "stalled"),
    ],
    ids=["gain-before-loss", "loss-first", "same-bar-double-touch", "stalled"],
)
def test_forward_outcome_uses_future_positive_volume_bars_and_order(high, low, expected):
    series = _series(
        [10, 20, 30, 40],
        close=[100, 101, 100, 100],
        volume=[100, 100, 100, 100],
        high=[110, *high, 100],
        low=[90, *low, 100],
    )

    result = forward_outcome(series, timestamp=10, entry=100, horizon=2)

    assert result["status"] == expected
    assert result["valid_bars"] == 2


def test_forward_outcome_excludes_current_and_zero_volume_bars_and_marks_short_horizon_unknown():
    series = _series([10, 20, 30], volume=[100, 0, 100], high=[120, 130, 100], low=[100, 90, 100])

    result = forward_outcome(series, timestamp=10, entry=100, horizon=2)

    assert result == {"status": "unknown", "valid_bars": 1}


def test_forward_outcome_excludes_late_published_bar_that_started_before_observation():
    series = _series(
        [105, 120], close=[100, 100], volume=[100, 100],
        high=[110, 100.5], low=[90, 99.5],
    )
    series["bar_start_ts"] = np.asarray([90, 111])

    result = forward_outcome(series, timestamp=100, entry=100, horizon=1)

    assert result["status"] == "stalled"
    assert result["valid_bars"] == 1
    assert result["mfe_pct"] == pytest.approx(0.5)
    assert result["mae_pct"] == pytest.approx(-0.5)


def test_published_series_keeps_raw_bar_start_not_publication_timestamp():
    from ats.fusion.replay import day_bounds

    day = "2026-11-09"
    start, _ = day_bounds(day)
    raw = np.array([(start,), (start + 60,), (start + 120,), (start + 180,)],
                   dtype=[("time", "i8")])
    aligned = _series([start + 120, start + 180, start + 240], close=[10, 10, 10])

    class ReplayStub:
        cache = {"000001": raw}

        @staticmethod
        def _slice_day(code, requested_day):
            return dict(aligned)

    result = published_series(ReplayStub(), "000001", day)

    assert result["ts"].tolist() == [start + 120, start + 180, start + 240]
    assert result["bar_start_ts"].tolist() == [start, start + 60, start + 120]
    assert result["bar_start_ts"][0] != result["ts"][0]


def _frozen_relabel_fixture(tmp_path):
    import hashlib
    import json

    source = tmp_path / "source"
    inputs = tmp_path / "inputs"
    output = tmp_path / "output"
    source.mkdir()
    inputs.mkdir()
    output.mkdir()
    hashes = {}
    for name, payload in (("minute_kline_cache.pkl", b"tiny-cache"), ("daily.h5", b"tiny-daily")):
        path = inputs / name
        path.write_bytes(payload)
        hashes[name] = hashlib.sha256(payload).hexdigest()
    day = "2026-11-09"
    write_json(source / "manifest.json", {
        "status": "complete", "inputs_unchanged": True, "input_sha256": hashes,
        "days": [day], "definitions": {"outcome": "old-label"},
    })
    summary = {
        "day": day, "labelled_codes": 1, "opportunities": 1, "missed": 0, "late": 0,
        "early": 1, "positive_opportunities": 0, "positive_early_detected": 0,
        "visible_codes": 1, "raw_observed_never_visible": 0, "outcome_known": 0,
        "supported_samples": 0, "hidden_supported_samples": 0,
        "capacity_eviction_events": 0, "events": 0,
    }
    row = {
        "code": "000001", "reference_ts": 100, "candidate": True,
        "first_visible": {"ts": 110, "price": 100, "seat": "TREND_WATCH"},
        "outcome": None, "reference_outcome": None,
    }
    write_json(source / f"{day}.json", {"summary": summary, "rows": [row]})
    return source, inputs, output, day, hashes, row


def test_relabel_run_preserves_discovery_trace_and_never_reruns_selection(tmp_path, monkeypatch):
    import json
    import sys_utils
    import ats.fusion.replay as replay
    from ats.fusion.replay import day_bounds

    source, inputs, output, day, _hashes, original_row = _frozen_relabel_fixture(tmp_path)
    start, _ = day_bounds(day)
    raw = np.array([(start + i * 60,) for i in range(22)], dtype=[("time", "i8")])
    series_high = np.full(21, 100.0)
    series_high[1] = 103.0
    series_low = np.full(21, 100.0)
    series_low[2] = 98.0
    series = _series(start + 120 + np.arange(21) * 60, close=np.full(21, 100.0),
                     high=series_high, low=series_low)
    monkeypatch.setattr(sys_utils, "get_app_root", lambda: str(tmp_path))
    app_file = tmp_path / "ats" / "fusion"
    app_file.mkdir(parents=True)
    (app_file / "hot_pool_audit.py").write_text("stub", encoding="utf-8")

    class ReplayStub:
        def __init__(self, *args, **kwargs):
            self.cache = {"000001": raw}
            self._day_cache = {}

        def _slice_day(self, code, requested_day):
            return dict(series)

        def run(self, *_args, **_kwargs):
            raise AssertionError("relabel must not rerun selection")

        def run_day(self, *_args, **_kwargs):
            raise AssertionError("relabel must not rerun selection")

    monkeypatch.setattr(replay, "DayReplay", ReplayStub)

    relabel_run(source, inputs, output)

    relabelled = json.loads((output / f"{day}.json").read_text(encoding="utf-8"))["rows"][0]
    assert relabelled["first_visible"] == original_row["first_visible"]
    assert relabelled["candidate"] == original_row["candidate"]
    assert relabelled["reference_ts"] == original_row["reference_ts"]
    assert relabelled["outcome"]["status"] == "follow_through"


def test_relabel_run_rejects_changed_input_hash_before_loading_replay(tmp_path, monkeypatch):
    import ats.fusion.replay as replay

    source, inputs, output, _day, _hashes, _row = _frozen_relabel_fixture(tmp_path)
    (inputs / "daily.h5").write_bytes(b"changed-daily")
    monkeypatch.setattr(replay, "DayReplay", lambda *a, **kw: pytest.fail("should reject before replay"))

    with pytest.raises(ValueError, match="输入与原轨迹不同"):
        relabel_run(source, inputs, output)


def _reserve_stock(code, *, seat="EVICTED", qualified=True, ever_ranked=True, quote_ts=RESERVE_TS):
    return hp.StockSeatState(
        code,
        AUDIT_DAY,
        seat=seat,
        watch_score=70,
        first_observed_ts=RESERVE_TS - 600 if ever_ranked else 0,
        last_valid_ts=quote_ts,
        price=10.0,
        evidence={
            "freshness": "same_day",
            "trade_date": AUDIT_DAY,
            "ever_ranked": ever_ranked,
            "last_quote_ts": quote_ts,
            "structure_strength": {
                "qualified": qualified,
                "stage": "TREND_HOLD" if qualified else "NONE",
                "score": 80,
            },
            "seat_scores": {"TREND_WATCH": 70},
        },
        eviction_reason="trend_capacity_exceeded_eviction",
        evicted_ts=RESERVE_TS - 300,
    )


@pytest.fixture
def reserve_pool(monkeypatch):
    sector_map = SectorMap.__new__(SectorMap)
    sector_map.code2sector = {}
    theme_map = ThemeMap.__new__(ThemeMap)
    theme_map.code2tags = {}
    monkeypatch.setattr(hp, "get_sector_map", lambda: sector_map)
    monkeypatch.setattr(hp, "get_theme_map", lambda: theme_map)
    pool = hp.HotPoolState()
    pool.notifications_enabled = False
    return pool


def test_capacity_loser_tracks_as_reserve_without_using_active_seat(reserve_pool):
    pool = reserve_pool
    active = _seat("000001", "TREND_WATCH", 90, ts=2000)
    loser = _reserve_stock("000002")
    pool.seats = {active.code: active, loser.code: loser}

    pool._update_tracking_reserve(RESERVE_TS)

    assert loser.evidence["tracking_reserve"]
    assert loser.evidence["tracking_reserve_bars"] == 1
    assert sum(st.seat == "TREND_WATCH" for st in pool.seats.values()) == 1


@pytest.mark.parametrize(
    "stock",
    [
        _reserve_stock("000003", ever_ranked=False),
        _reserve_stock("000004", qualified=False),
    ],
    ids=["never-ranked", "structure-broken"],
)
def test_unranked_or_broken_capacity_loser_is_not_kept_in_reserve(stock, reserve_pool):
    pool = reserve_pool
    stock.evidence["tracking_reserve"] = False
    pool.seats[stock.code] = stock

    pool._update_tracking_reserve(RESERVE_TS)

    assert not stock.evidence.get("tracking_reserve", False)


@pytest.mark.parametrize(
    "field,value",
    [
        ("freshness", "unknown"),
        ("seat_trade_date", "2026-11-06"),
        ("last_quote_ts", RESERVE_TS - 61),
        ("last_quote_ts", 0),
    ],
    ids=["unknown-freshness", "old-trade-date", "stale-quote", "missing-quote-ts"],
)
def test_reserve_rejects_nonfresh_or_misdated_evidence(reserve_pool, field, value):
    stock = _reserve_stock("000007")
    if field == "seat_trade_date":
        stock.trade_date = value
    else:
        stock.evidence[field] = value
    reserve_pool.seats[stock.code] = stock

    reserve_pool._update_tracking_reserve(RESERVE_TS)

    assert not stock.evidence.get("tracking_reserve", False)


def test_reserve_bar_count_is_idempotent_for_repeated_quote_timestamp(reserve_pool):
    pool = reserve_pool
    stock = _reserve_stock("000005", quote_ts=RESERVE_TS)
    pool.seats[stock.code] = stock

    pool._update_tracking_reserve(RESERVE_TS)
    pool._update_tracking_reserve(RESERVE_TS)

    assert stock.evidence["tracking_reserve_bars"] == 1
    stock.evidence["last_quote_ts"] = RESERVE_TS + 60
    stock.last_valid_ts = RESERVE_TS + 60
    pool._update_tracking_reserve(RESERVE_TS + 60)
    assert stock.evidence["tracking_reserve_bars"] == 2


def test_carried_reserve_waits_for_fresh_quote_without_becoming_current(reserve_pool):
    pool = reserve_pool
    old = _reserve_stock("000006", quote_ts=2000)
    old.trade_date = "2026-11-06"
    old.evidence["tracking_reserve"] = True

    assert pool.carry_from_previous_day(AUDIT_DAY, {old.code: old}, carry_ts=RESERVE_TS) == 1
    carried = pool.seats[old.code]
    pool._update_tracking_reserve(RESERVE_TS)

    assert carried.evidence["freshness"] == "awaiting_quote"
    assert carried.evidence["tracking_reserve"]
    assert carried.evidence["ever_ranked"]
    assert carried.first_observed_ts_today == 0
    assert not pool._seat_is_current(carried, 3000)


def test_aggregate_merges_early_recall_and_uses_only_known_outcomes_as_denominator():
    first = {
        "labelled_codes": 5, "opportunities": 4, "missed": 1, "late": 1, "early": 2,
        "positive_opportunities": 2, "positive_early_detected": 1, "visible_codes": 2,
        "raw_observed_never_visible": 0, "outcome_known": 2,
        "supported_samples": 4, "hidden_supported_samples": 1,
        "capacity_eviction_events": 1, "events": 3,
        "outcomes": {"follow_through": 1, "adverse_first": 1, "stalled": 0, "unknown": 4},
    }
    second = {
        "labelled_codes": 3, "opportunities": 2, "missed": 0, "late": 1, "early": 1,
        "positive_opportunities": 1, "positive_early_detected": 1, "visible_codes": 1,
        "raw_observed_never_visible": 1, "outcome_known": 1,
        "supported_samples": 6, "hidden_supported_samples": 3,
        "capacity_eviction_events": 2, "events": 4,
        "outcomes": {"follow_through": 0, "adverse_first": 0, "stalled": 1, "unknown": 8},
    }

    result = aggregate([first, second])

    assert result["early_recall"] == pytest.approx(3 / 6)
    assert result["positive_early_recall"] == pytest.approx(0.6667)
    assert result["hidden_support_rate"] == pytest.approx(4 / 10)
    assert result["outcome_known"] == 3
    assert result["outcomes"]["unknown"] == 12
    assert result["adverse_first_rate"] == pytest.approx(0.3333)


@pytest.fixture
def hot_pool(monkeypatch):
    sector_map = SectorMap.__new__(SectorMap)
    sector_map.code2sector = {}
    theme_map = ThemeMap.__new__(ThemeMap)
    theme_map.code2tags = {}
    monkeypatch.setattr(hp, "get_sector_map", lambda: sector_map)
    monkeypatch.setattr(hp, "get_theme_map", lambda: theme_map)
    pool = hp.HotPoolState()
    pool.notifications_enabled = False
    pool.config.max_trend_watch = 1
    return pool


def _seat(code, seat, score, ts=1000):
    return hp.StockSeatState(
        code,
        "2026-11-09",
        seat=seat,
        watch_score=score,
        last_valid_ts=ts,
        price=10.0,
        evidence={
            "freshness": "same_day",
            "seat_scores": {"TREND_WATCH": score},
        },
    )


def _request(stock, reason="test_admission"):
    return (stock, reason, stock.price, None)


def test_full_capacity_waiter_does_not_gain_observation_or_reentry_events(hot_pool):
    incumbent = _seat("000001", "TREND_WATCH", 100)
    incumbent.first_observed_ts = 900
    waiter = _seat("000002", "NONE", 20)
    hot_pool.seats = {incumbent.code: incumbent, waiter.code: waiter}

    for ts in (1000, 1300, 1600, 1900):
        incumbent.last_valid_ts = ts
        waiter.last_valid_ts = ts
        hot_pool._allocate_seat("TREND_WATCH", 1, ts, [_request(waiter)])

    assert incumbent.seat == "TREND_WATCH"
    assert waiter.seat == "NONE"
    assert waiter.first_observed_ts == 0
    assert waiter.first_observed_ts_today == 0
    assert waiter.evidence["admission_status"] == "capacity_wait"
    assert not hot_pool.events_log
    assert not hot_pool.alerts_log


def test_seat_switch_margin_blocks_two_points_and_allows_over_three_once(hot_pool):
    hot_pool.config.seat_switch_margin = 3.0
    incumbent = _seat("000001", "TREND_WATCH", 100)
    challenger = _seat("000002", "NONE", 102)
    hot_pool.seats = {incumbent.code: incumbent, challenger.code: challenger}

    hot_pool._allocate_seat("TREND_WATCH", 1, 1000, [_request(challenger)])
    assert incumbent.seat == "TREND_WATCH"
    assert challenger.seat == "NONE"
    assert challenger.evidence["admission_status"] == "capacity_wait"

    challenger.evidence["seat_scores"]["TREND_WATCH"] = 104
    hot_pool._allocate_seat("TREND_WATCH", 1, 1060, [_request(challenger)])
    assert challenger.seat == "TREND_WATCH"
    assert incumbent.seat == "EVICTED"
    assert incumbent.eviction_count == 1
    eviction_events = [e for e in hot_pool.events_log if e["type"] == "SEAT_EVICTION"]
    assert len(eviction_events) == 1

    hot_pool._allocate_seat("TREND_WATCH", 1, 1120, [_request(challenger), _request(incumbent)])
    eviction_events = [e for e in hot_pool.events_log if e["type"] == "SEAT_EVICTION"]
    assert len(eviction_events) == 1
    assert incumbent.eviction_count == 1


def test_default_zero_switch_margin_allows_higher_score_challenger_immediately(hot_pool):
    assert hot_pool.config.seat_switch_margin == 0
    incumbent = _seat("000001", "TREND_WATCH", 100)
    challenger = _seat("000002", "NONE", 102)
    hot_pool.seats = {incumbent.code: incumbent, challenger.code: challenger}

    hot_pool._allocate_seat("TREND_WATCH", 1, 1000, [_request(challenger)])

    assert challenger.seat == "TREND_WATCH"
    assert incumbent.seat == "EVICTED"
    assert incumbent.eviction_count == 1


def test_waiting_candidate_first_observation_uses_actual_admission_time(hot_pool):
    waiter = _seat("000003", "NONE", 50, ts=1000)
    waiter.evidence["admission_status"] = "capacity_wait"
    hot_pool.seats[waiter.code] = waiter

    hot_pool._allocate_seat("TREND_WATCH", 1, 1900, [_request(waiter)])

    assert waiter.seat == "TREND_WATCH"
    assert waiter.first_observed_ts == 1900
    assert waiter.first_observed_ts_today == 1900
    transition = [e for e in hot_pool.events_log if e["type"] == "SEAT_TRANSITION"]
    assert len(transition) == 1
    assert transition[0]["ts"] == 1900


def test_native_volume_ratio_uses_only_prior_real_bars_and_keeps_zero_volume_zero():
    from ats.fusion.replay import native_bar_volume_ratio

    ratios = native_bar_volume_ratio([100, 200, 300], window=2)
    zero_ratios = native_bar_volume_ratio([100, 0, 300], window=2)

    assert ratios.tolist() == pytest.approx([1.0, 2.0, 2.0])
    assert zero_ratios[0] == 1.0  # 首根没有历史量比，不能偷看后两根。
    assert zero_ratios[1] == 0.0


def test_existing_structure_candidate_does_not_consume_new_discovery_budget(hot_pool):
    hot_pool.config.structure_candidate_budget = 1
    hot_pool.config.intraday_activation_budget = 1
    old = hp.CandidateActivation(
        "601188", "2026-11-09", 900, "intraday_structure", "prior", "industry:测试",
        evidence_ids={"structure_strength": {"stage": "BREAKOUT", "score": 130}},
        candidate_activated_ts=900,
    )
    hot_pool.candidates[old.code] = old
    daily = {"601188": {
        "vwap3": 3.652, "vwap5": 3.592, "vwap10": 3.474,
        "vwap_prev9_value": 5974502912, "vwap_prev9_volume": 1710244344,
        "close_pre1": 3.81, "hi_pre1": 3.81, "hi_10d": 3.97,
        "vwap10_hold_days": 5, "amp_6d": 27.24,
    }, "300949": {
        "vwap3": 53, "vwap5": 50, "vwap10": 45,
        "vwap_prev9_value": 450000, "vwap_prev9_volume": 10000,
        "close_pre1": 57, "hi_pre1": 59, "hi_10d": 59,
        "vwap10_hold_days": 5,
    }}
    quotes = {
        "601188": {"price": 4.19, "percent": 9.97, "vwap": 4.1,
                   "ratio": 1.2, "volume": 1e7, "open": 4.19, "ts": 1000},
        "300949": {"price": 56.3, "percent": -1.2, "vwap": 55.8,
                   "ratio": 0.6, "volume": 1000, "open": 55.5, "ts": 1000},
    }

    hot_pool.step_frame("2026-11-09", 1000, quotes, lambda code, _day: daily[code])

    assert hot_pool.candidates["300949"].source == "intraday_structure"
    assert hot_pool.candidates["300949"].candidate_activated_ts == 1000
    assert hot_pool.candidates["601188"] is old
    assert old.candidate_activated_ts == 900
    assert old.evidence_ids["structure_strength"]["stage"] == "BREAKOUT"


def _core_rollover(monkeypatch, trend_capacity):
    codes = ["000001", "000002", "000003", "000004"]
    sector_map = SectorMap.__new__(SectorMap)
    sector_map.code2sector = {code: "审计行业" for code in codes}
    theme_map = ThemeMap.__new__(ThemeMap)
    theme_map.code2tags = {}
    monkeypatch.setattr(hp, "get_sector_map", lambda: sector_map)
    monkeypatch.setattr(hp, "get_theme_map", lambda: theme_map)
    pool = hp.HotPoolState()
    pool.notifications_enabled = False
    pool.config.max_trend_watch = trend_capacity
    prior_day = "2026-11-06"
    pool.current_trade_date = prior_day
    pool.seats["000001"] = hp.StockSeatState(
        "000001", prior_day, seat="CORE_LEADER", primary_sector="industry:审计行业",
        first_observed_ts=100,
    )
    quotes = {
        code: {"price": 10.1, "percent": 1.2, "vwap": 10.0, "ratio": 1.0,
               "volume": 1000.0, "open": 10.0, "ts": 1000.0}
        for code in codes
    }
    pool.step_frame("2026-11-09", 1000.0, quotes, lambda *_: {}, market_pct=0.0)
    return pool


def test_intraday_transition_stamps_today_only_if_final_seat_remains_active(monkeypatch):
    squeezed = _core_rollover(monkeypatch, trend_capacity=0)
    squeezed_seat = squeezed.seats["000001"]
    assert squeezed_seat.seat == "EVICTED"
    assert squeezed_seat.first_observed_ts > 0
    assert squeezed_seat.first_observed_ts_today == 0

    active = _core_rollover(monkeypatch, trend_capacity=1)
    active_seat = active.seats["000001"]
    assert active_seat.seat == "TREND_WATCH"
    assert active_seat.first_observed_ts_today == 1000.0


def test_trend_retest_is_observation_only_below_five_v_but_above_verified_ten_v():
    daily = {"vwap3": 12, "vwap5": 11, "vwap10": 10,
             "vwap10_hold_days": 5, "close_pre1": 12}
    retest_quote = {"price": 10.5, "vwap": 10.4, "volume": 1000, "ratio": 0.6}
    hold_quote = {"price": 12, "vwap": 11.9, "volume": 1000, "ratio": 0.6}

    retest = build_structure_strength(retest_quote, daily, verified_10v=10)
    trend_hold = build_structure_strength(hold_quote, daily, verified_10v=10)

    assert retest["stage"] == "TREND_RETEST"
    assert not retest["qualified"]
    assert retest["reason"] == "retest_observation_only"
    assert retest["score"] < trend_hold["score"]


@pytest.mark.parametrize(
    "quote",
    [
        {"price": 9.8, "vwap": 9.7, "volume": 1000, "ratio": 0.6},
        {"price": 10.5, "vwap": 10.6, "volume": 1000, "ratio": 0.6},
    ],
    ids=["below-verified-ten-v", "below-intraday-vwap"],
)
def test_trend_retest_requires_verified_ten_v_and_intraday_vwap_support(quote):
    daily = {"vwap3": 12, "vwap5": 11, "vwap10": 10,
             "vwap10_hold_days": 5, "close_pre1": 12}

    result = build_structure_strength(quote, daily, verified_10v=10)

    assert not result["qualified"]
    if quote["price"] >= 10:
        assert result["stage"] == "TREND_RETEST"
        expected_reason = "below_intraday_vwap" if quote["price"] < quote["vwap"] else "retest_observation_only"
        assert result["reason"] == expected_reason


def test_audit_json_writer_serializes_numpy_scalars(tmp_path):
    import json

    path = tmp_path / "audit.json"
    write_json(path, {"count": np.int32(3), "confirmed": np.bool_(True)})

    assert json.loads(path.read_text(encoding="utf-8")) == {"count": 3, "confirmed": True}
