"""主榜席位、结构偏离诊断与候补审计回归测试。"""
from collections import Counter
from types import SimpleNamespace

import numpy as np

import ats.fusion.hot_pool as hp
from ats.fusion.hot_pool_audit import DayAudit
from ats.fusion.structure_strength import build_structure_strength


DAY = "2026-11-09"


def _stock(code, seat, score, quality=0, ts=1000):
    return hp.StockSeatState(
        code, DAY, seat=seat, watch_score=score, last_valid_ts=ts,
        price=10.0, evidence={
            "freshness": "same_day",
            "seat_scores": {"TREND_WATCH": score},
            "rank_quality": quality,
        },
    )


def _request(stock):
    return stock, "test_admission", stock.price, None


def test_trend_seat_same_quality_still_uses_original_score():
    state = hp.HotPoolState()
    state.notifications_enabled = False
    state.config.max_trend_watch = 1
    lower = _stock("000001", "NONE", 30, quality=1)
    higher = _stock("000002", "NONE", 40, quality=1)
    state.seats = {lower.code: lower, higher.code: higher}

    state._allocate_seat("TREND_WATCH", 1, 1000, [_request(lower), _request(higher)])

    assert higher.seat == "TREND_WATCH"
    assert lower.seat == "NONE"


def test_structure_extension_is_diagnostic_without_revoking_qualification():
    daily = {
        "vwap3": 10.5, "vwap5": 10.3, "vwap10": 10.0,
        "vwap10_hold_days": 5, "close_pre1": 10.2,
        "hi_pre1": 10.8, "hi_10d": 10.8, "ret20d": 10.0,
    }
    quote = {"price": 10.6, "volume": 1000, "ratio": 1.5, "high": 10.7}

    near = build_structure_strength({**quote, "vwap": 10.5}, daily, 10.0)
    extended = build_structure_strength({**quote, "vwap": 10.1}, daily, 10.0)

    assert near["qualified"] is True
    assert extended["qualified"] is True
    assert extended["vwap_bias_pct"] > near["vwap_bias_pct"]
    assert extended["score"] == near["score"]
    assert extended["vwap_extension_penalty"] > near["vwap_extension_penalty"]


def test_vwap_extension_penalty_only_changes_independent_structure_rank():
    state = hp.HotPoolState()
    strength = {"score": 100.0, "vwap_extension_penalty": 15.0}
    assert state._structure_rank_score("000001", strength, independent_discovery=True) == 85.0

    code = "000001"
    state.candidates[code] = hp.CandidateActivation(
        code, DAY, 900.0, "intraday_structure", "independent_structure", "industry:test",
    )
    assert state._structure_rank_score(code, strength) == 85.0

    sector_code = "000002"
    state.candidates[sector_code] = hp.CandidateActivation(
        sector_code, DAY, 900.0, "intraday_sector_pulse", "sector_confirmed", "industry:test",
    )
    assert state._structure_rank_score(sector_code, strength) == 100.0


def test_audit_reserve_is_not_rank_visible_until_trend_seat_admission():
    audit = DayAudit.__new__(DayAudit)
    audit.day = DAY
    audit.series = {"000001": {"ts": np.array([1000.0, 1060.0])}}
    audit.reference = {"000001": {"supported": np.array([True, True]), "first_ts": 1000.0}}
    audit.daily = {"000001": {}}
    audit.first_visible = {}
    audit.first_rank_visible = {}
    audit.seen_samples = Counter()
    audit.visible_samples = Counter()
    audit.support_samples = Counter()
    audit.hidden_support_samples = Counter()
    audit.rank_hidden_support_samples = Counter()
    audit.last_quote = {}
    audit.ever_visible = set()
    audit.reference_samples = 0
    audit.reference_rank_missing = 0
    audit.reference_pool_missing = 0
    audit.targets = set()
    audit.reference_probes = {}
    audit.first_filtered_visible = {}
    audit.first_default_visible = {}
    audit.first_local_priority = {}
    audit.evidence_counts = Counter()

    stock = SimpleNamespace(
        code="000001", price=10.0, max_drawdown_pct=0.0, primary_sector="",
        seat="NONE", evidence={"freshness": "same_day", "tracking_reserve": True},
        last_valid_ts=1060.0, watch_score=0.0,
    )
    state = SimpleNamespace(
        observation_history={}, local_turnover_state={},
        seats={"000001": stock},
        candidates={"000001": SimpleNamespace(source="intraday_structure")},
        _seat_is_current=lambda st, ts: True,
    )

    audit.frame(state, 1000.0, {"000001": {"ts": 1000.0, "price": 10.0}})
    assert "000001" in audit.first_visible
    assert "000001" not in audit.first_rank_visible
    assert audit.reference_samples == 1
    assert audit.reference_rank_missing == 1
    assert audit.reference_pool_missing == 0

    stock.seat = "TREND_WATCH"
    stock.evidence["tracking_reserve"] = False
    audit.frame(state, 1060.0, {"000001": {"ts": 1060.0, "price": 10.1}})
    assert audit.first_rank_visible["000001"]["ts"] == 1060.0
    assert audit.reference_samples == 2
    assert audit.reference_rank_missing == 1
    assert audit.reference_pool_missing == 0


def test_historical_candidate_tag_cannot_replace_current_admission_evidence():
    config = hp.HotPoolProvisionalConfig(intraday_min_bias_vwap=0.0)
    sector_map = SimpleNamespace(code2sector={}, get=lambda code: "未分类", keys=lambda: [])
    theme_map = SimpleNamespace(code2tags={}, get=lambda code: [], keys=lambda: [])
    engine = hp.SectorPulseEngine(config=config, sector_map=sector_map, theme_map=theme_map)
    state = hp.HotPoolState(config=config, sector_engine=engine)
    state.notifications_enabled = False
    code = "000001"
    state.candidates[code] = hp.CandidateActivation(
        code, DAY, 900.0, "intraday_structure", "independent_structure", "industry:未分类",
    )
    daily = {
        "vwap10": 9.5, "vwap_prev9_value": 90000.0, "vwap_prev9_volume": 9000.0,
        "vwap3": 9.0, "vwap5": 9.2, "close_pre1": 10.0,
        "hi_pre1": 0.0, "hi_10d": 0.0,
    }
    quote = {
        "price": 10.3, "percent": 2.0, "volume": 1000.0,
        "vwap": 10.0, "ratio": 2.0, "open": 9.8, "ts": 1000.0,
    }

    state.step_frame(DAY, 1000.0, {code: quote}, lambda _code, _day: daily)

    assert state.seats[code].seat == "NONE"
    assert state.seats[code].evidence["structure_strength"]["qualified"] is False
    assert state.seats[code].evidence["today_self_evidence"] is True
    assert state.seats[code].evidence["admission_status"] == "independent_structure_wait"
