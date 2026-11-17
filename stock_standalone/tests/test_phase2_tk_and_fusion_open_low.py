# -*- coding: utf-8 -*-
"""Phase 2 专项测试：TK 实时形态一分钱证据对齐 + Fusion 融合梯度 day_open 契约与离线消融验证。"""

from __future__ import annotations

import time
import unittest
from datetime import time as dt_time

import pandas as pd
import pytest

from intraday_pattern_detector import IntradayPatternDetector
from ats.fusion.adapter import build_event, today_str
from ats.fusion.anomaly import (
    PATTERN_OPEN_LOW_VWAP_SURGE,
    detect_patterns,
    pattern_score,
)
from ats.fusion.contract import SignalEvent
from ats.fusion.engine import FusionEngine
from ats.fusion.kernel import run_l1_ablation
from ats.fusion.regime import MarketRegime


class TestIntradayPatternDetectorOpenLowVwap(unittest.TestCase):
    def setUp(self) -> None:
        self.detector = IntradayPatternDetector(cooldown=0, publish_to_bus=False)

    def test_one_cent_precision_boundaries(self) -> None:
        # 0 分通过
        ok0, diff0 = self.detector._is_verified_open_approx_low(
            pd.Series({"open": 10.00, "low": 10.00, "high": 10.40, "close": 10.20})
        )
        self.assertTrue(ok0)
        self.assertEqual(diff0, 0)

        # 1 分通过
        ok1, diff1 = self.detector._is_verified_open_approx_low(
            pd.Series({"open": 10.00, "low": 9.99, "high": 10.40, "close": 10.20})
        )
        self.assertTrue(ok1)
        self.assertEqual(diff1, 1)

        # 2 分拒绝
        ok2, diff2 = self.detector._is_verified_open_approx_low(
            pd.Series({"open": 10.00, "low": 9.98, "high": 10.40, "close": 10.20})
        )
        self.assertFalse(ok2)
        self.assertEqual(diff2, 2)

        # 百元股 2 分钱严格拒绝（旧比例容差会误放行）
        ok100, diff100 = self.detector._is_verified_open_approx_low(
            pd.Series({"open": 100.00, "low": 99.98, "high": 103.00, "close": 102.00})
        )
        self.assertFalse(ok100)
        self.assertEqual(diff100, 2)

        # 低价股 1 分钱通过（旧 master_momentum 0.001 比例容差会漏判）
        ok_low_px, diff_low_px = self.detector._is_verified_open_approx_low(
            pd.Series({"open": 2.00, "low": 1.99, "high": 2.10, "close": 2.05})
        )
        self.assertTrue(ok_low_px)
        self.assertEqual(diff_low_px, 1)

        # 一字板拒绝
        ok_flat, diff_flat = self.detector._is_verified_open_approx_low(
            pd.Series({"open": 10.00, "low": 10.00, "high": 10.00, "close": 10.00})
        )
        self.assertFalse(ok_flat)
        self.assertEqual(diff_flat, -1)

        # 假阳线与倒挂与非两位小数拒绝
        ok_bear, _ = self.detector._is_verified_open_approx_low(
            pd.Series({"open": 10.00, "low": 10.00, "high": 10.30, "close": 9.98})
        )
        ok_inv, _ = self.detector._is_verified_open_approx_low(
            pd.Series({"open": 9.99, "low": 10.00, "high": 10.30, "close": 10.20})
        )
        ok_3dec, _ = self.detector._is_verified_open_approx_low(
            pd.Series({"open": 10.004, "low": 10.00, "high": 10.30, "close": 10.20})
        )
        self.assertFalse(ok_bear)
        self.assertFalse(ok_inv)
        self.assertFalse(ok_3dec)

    def test_verified_vwap_distinguishes_fallback(self) -> None:
        # 显式 vwap/nclose 通过
        vw1, ok1 = self.detector._get_verified_vwap(
            pd.Series({"close": 10.30, "nclose": 10.15}), 10.30
        )
        self.assertTrue(ok1)
        self.assertAlmostEqual(vw1, 10.15, places=4)

        # amount/volume 换算（手->股校准）通过
        vw2, ok2 = self.detector._get_verified_vwap(
            pd.Series({"close": 10.30, "amount": 1015000.0, "volume": 1000.0}), 10.30
        )
        self.assertTrue(ok2)
        self.assertAlmostEqual(vw2, 10.15, places=4)

        # 缺失均价时回退 curr_p，必须返回 verified=False
        vw3, ok3 = self.detector._get_verified_vwap(
            pd.Series({"open": 10.00, "close": 10.30, "volume": 2.0}), 10.30
        )
        self.assertFalse(ok3)
        self.assertAlmostEqual(vw3, 10.30, places=4)

    def test_missing_vwap_rejects_master_momentum_and_open_is_low_volume(self) -> None:
        row_no_vwap = pd.Series({
            "open": 10.00,
            "low": 10.00,
            "high": 10.35,
            "close": 10.25,
            "volume": 2.5,
            "ratio": 4.0,
            "TrendS": 80.0,
        })
        low_open_evs = self.detector._check_low_open_patterns("600001", "测试", None, row_no_vwap, 9.95)
        self.assertNotIn("open_is_low_volume", [e.pattern for e in low_open_evs])

        mm_evs = self.detector._check_master_momentum("600001", "测试", None, row_no_vwap, 9.95)
        self.assertEqual(mm_evs, [])

    def test_existing_patterns_keep_legacy_behavior(self) -> None:
        # 既有 TK 信号保持基线语义；新证据只在隔离观察路径使用。
        row_low_px = pd.Series({
            "open": 2.00,
            "low": 1.99,
            "high": 2.08,
            "close": 2.06,
            "nclose": 2.02,
            "volume": 2.5,
            "ratio": 4.0,
            "TrendS": 80.0,
        })
        low_evs = self.detector._check_low_open_patterns("000001", "低价", None, row_low_px, 1.98)
        self.assertNotIn("open_is_low_volume", [e.pattern for e in low_evs])
        mm_low_evs = self.detector._check_master_momentum("000001", "低价", None, row_low_px, 1.98)
        self.assertEqual(len(mm_low_evs), 1)
        self.assertFalse(mm_low_evs[0].is_high_priority)

        # 百元股 2 分钱：拒绝 open_is_low_volume 与 master_momentum 高优先级标记
        row_100 = pd.Series({
            "open": 100.00,
            "low": 99.98,
            "high": 103.50,
            "close": 102.50,
            "nclose": 101.20,
            "volume": 2.5,
            "ratio": 4.0,
            "TrendS": 80.0,
        })
        evs_100 = self.detector._check_low_open_patterns("600519", "百元", None, row_100, 99.00)
        self.assertNotIn("open_is_low_volume", [e.pattern for e in evs_100])
        self.assertIn("open_is_low", [e.pattern for e in evs_100])

        mm_100 = self.detector._check_master_momentum("600519", "百元", None, row_100, 99.00)
        self.assertEqual(len(mm_100), 1)
        self.assertTrue(mm_100[0].is_high_priority)


class TestFusionDayOpenContractAndAblation(unittest.TestCase):
    def test_signal_event_day_open_serialization_and_legacy_compat(self) -> None:
        ev = SignalEvent(
            code="300001",
            ts=1730000000.0,
            source="live_strategy",
            price=10.30,
            vwap=10.15,
            day_open=10.00,
            day_high=10.40,
            day_low=9.99,
            pct=3.0,
            trade_date="2026-11-17",
        )
        d = ev.to_dict()
        self.assertEqual(d["day_open"], 10.00)
        ev2 = SignalEvent.from_dict(d)
        self.assertEqual(ev2.day_open, 10.00)

        # 旧快照缺少 day_open 时向后兼容默认为 0.0
        legacy = dict(d)
        legacy.pop("day_open", None)
        ev_legacy = SignalEvent.from_dict(legacy)
        self.assertEqual(ev_legacy.day_open, 0.0)

    def test_adapter_build_event_extracts_day_open_and_verified(self) -> None:
        now = time.time()
        row = {
            "code": "600001",
            "trade": 10.30,
            "open": 10.00,
            "high": 10.40,
            "low": 9.99,
            "vwap": 10.15,
            "lastp1d": 10.00,
            "ratio": 1.8,
            "amount": 50000000.0,
            "server_ts": now - 1.0,
            "trade_date": "2026-11-17",
        }
        ev = build_event(row=row, now=now)
        self.assertEqual(ev.day_open, 10.00)
        self.assertTrue(ev.extra["day_open_verified"])

        # 一字板或缺失开盘价时 day_open_verified 为 False
        ev_flat = build_event(row={**row, "high": 10.00, "low": 10.00}, now=now)
        self.assertFalse(ev_flat.extra["day_open_verified"])

        row_no_open = dict(row)
        row_no_open.pop("open")
        ev_no_open = build_event(row=row_no_open, now=now)
        self.assertEqual(ev_no_open.day_open, 0.0)
        self.assertFalse(ev_no_open.extra["day_open_verified"])

    def test_anomaly_detect_patterns_open_low_vwap_surge(self) -> None:
        # 1 分钱误差 + 站上 VWAP + 量比达标 -> 命中
        pats = detect_patterns(
            price=10.30,
            day_open=10.00,
            ma5=9.9,
            ma10=9.8,
            ma20=9.7,
            pct=3.0,
            ret_std20=2.0,
            vol_ratio=1.2,
            rs5=0.5,
            mkt_ret5=0.5,
            day_low=9.99,
            day_high=10.40,
            vwap=10.15,
        )
        self.assertIn(PATTERN_OPEN_LOW_VWAP_SURGE, pats)
        self.assertGreaterEqual(pattern_score([PATTERN_OPEN_LOW_VWAP_SURGE]), 45.0)

        # 百元股 2 分钱拒绝
        pats_100 = detect_patterns(
            price=102.00,
            day_open=100.00,
            ma5=99.0,
            ma10=98.0,
            ma20=97.0,
            pct=2.0,
            ret_std20=2.0,
            vol_ratio=1.5,
            rs5=0.5,
            mkt_ret5=0.5,
            day_low=99.98,
            day_high=103.00,
            vwap=101.00,
        )
        self.assertNotIn(PATTERN_OPEN_LOW_VWAP_SURGE, pats_100)

        # 一字板拒绝 / 低于 VWAP 拒绝
        pats_flat = detect_patterns(
            price=10.00, day_open=10.00, ma5=9.5, ma10=9.4, ma20=9.3,
            pct=10.0, ret_std20=2.0, vol_ratio=1.2, rs5=0.5, mkt_ret5=0.5,
            day_low=10.00, day_high=10.00, vwap=10.00,
        )
        self.assertNotIn(PATTERN_OPEN_LOW_VWAP_SURGE, pats_flat)

    def test_online_engine_unchanged_and_l1_ablation_variant(self) -> None:
        now = time.time() - 60
        day_s = today_str(now)
        regime = MarketRegime(temp=55.0, stage="WARMING", breadth=0.6, updated_ts=now)
        common_kwargs = dict(
            code="300001",
            ts=now,
            source="live_strategy",
            price=10.25,
            vwap=10.10,
            day_high=10.35,
            day_low=9.99,
            pct=2.5,
            vol_ratio=1.5,
            amount_wan=6000.0,
            taker_buy_ratio=68.0,
            bid_pressure=65.0,
            structure_clarity=78.0,
            minutes_above_vwap=30.0,
            slope_score=72.0,
            intent_score=74.0,
            sector_resonance=70.0,
            is_leader=True,
            base_support=9.95,
            resistance=10.80,
            trade_date=day_s,
            extra={"has_rs": True, "rs5": 2.0, "missing": []},
        )
        ev_no_open = SignalEvent(day_open=0.0, **common_kwargs)
        ev_with_open = SignalEvent(
            day_open=10.00,
            **{
                **common_kwargs,
                "extra": {
                    **common_kwargs["extra"],
                    "patterns": [PATTERN_OPEN_LOW_VWAP_SURGE],
                    "day_open_verified": True,
                    "vwap_source": "explicit",
                    "open_low_ablation_source_verified": True,
                    "open_low_ablation_quote_ts": now,
                    "open_low_ablation_volume": 10000.0,
                    "open_low_ablation_source_identity": ["live_strategy", "feed", "explicit", "open", "volume_unit_shares_accepted", "vol_ratio"],
                    "open_low_ablation_quote_seq": 1,
                    "open_low_ablation_stream_complete": True,
                    "freshness_unverified": False,
                    "trade_date_unverified": False,
                },
            },
        )
        engine = FusionEngine(today=day_s)
        dec_no_open = engine.evaluate(ev_no_open, regime=regime, now=now)
        dec_with_open = engine.evaluate(ev_with_open, regime=regime, now=now)
        self.assertGreater(dec_no_open.tier, 0)
        # 线上默认 adj_rar 定档公式严格保持不变
        self.assertEqual(dec_no_open.adj_rar, dec_with_open.adj_rar)
        self.assertEqual(dec_no_open.tier, dec_with_open.tier)

        # 离线 L1 消融对比
        records = [
            {
                "code": ev_with_open.code,
                "ts": now,
                "trade_date": day_s,
                "event_snapshot": ev_with_open.to_dict(),
                "regime": {"temp": 55.0, "stage": "WARMING", "breadth": 0.6},
            },
            {
                "code": "600002",
                "ts": now,
                "trade_date": day_s,
                "event_snapshot": SignalEvent(
                    code="600002",
                    ts=now,
                    price=10.25,
                    vwap=10.10,
                    day_open=0.0,
                    day_high=10.35,
                    day_low=9.90,
                    pct=2.5,
                    vol_ratio=1.5,
                    amount_wan=6000.0,
                    trade_date=day_s,
                ).to_dict(),
                "regime": {"temp": 55.0, "stage": "WARMING", "breadth": 0.6},
            },
        ]
        import copy
        second = copy.deepcopy(records[0])
        second["ts"] = now + 40
        second["event_snapshot"]["ts"] = now + 40
        second["event_snapshot"]["extra"]["open_low_ablation_quote_ts"] = now + 40
        second["event_snapshot"]["extra"]["open_low_ablation_quote_seq"] = 2
        records.insert(1, second)
        ablation = run_l1_ablation(records)
        exps = ablation["experiments"]
        self.assertIn("open_low_vwap_ablation", exps)
        ol_grp = exps["open_low_vwap_ablation"]
        self.assertEqual(ol_grp["day_open_coverage_count"], 2)
        self.assertEqual(ol_grp["open_low_vwap_hit_count"], 1)
        for missing_key in ("day_open_verified", "vwap_source", "open_low_ablation_source_verified", "freshness_unverified", "trade_date_unverified"):
            unverified = ev_with_open.to_dict()
            unverified["extra"].pop(missing_key)
            rec = dict(records[1], event_snapshot=unverified)
            rec["event_snapshot"]["ts"] = now + 40
            rec["event_snapshot"]["extra"]["open_low_ablation_quote_ts"] = now + 40
            rec["event_snapshot"]["extra"]["open_low_ablation_quote_seq"] = 2
            result = run_l1_ablation([records[0], rec])["experiments"]["open_low_vwap_ablation"]
            self.assertEqual(result["open_low_vwap_hit_count"], 0)
        self.assertGreater(ol_grp["avg_rar"], exps["baseline"]["avg_rar"])

        # 旧记录缺 day_open 时应安全退化为与基线完全一致
        legacy_records = [records[2]]
        legacy_ablation = run_l1_ablation(legacy_records)
        legacy_ol = legacy_ablation["experiments"]["open_low_vwap_ablation"]
        self.assertEqual(legacy_ol["day_open_coverage_count"], 0)
        self.assertEqual(legacy_ol["open_low_vwap_hit_count"], 0)
        self.assertEqual(legacy_ol["tier_match_rate"], 1.0)


def test_ablation_rejects_stale_mixed_and_unverified_inputs():
    now = time.time() - 60
    day = today_str(now)
    row = {"trade": 10.25, "percent": 2.5, "ratio": 1.5, "server_ts": now,
           "trade_date": day, "open": 10.00, "low": 9.99, "high": 10.35, "vwap": 10.10, "volume": 10000, "source": "feed",
           "volume_source": "volume_unit_shares_accepted", "ratio_source": "ratio_attr_volume_ratio",
           "open_low_quote_seq": 1, "open_low_sequence_scope": "per_code", "open_low_stream_complete": True}

    def hits(*events):
        records = [{"event_snapshot": event.to_dict(), "trade_date": day, "ts": event.ts} for event in events]
        return run_l1_ablation(records)["experiments"]["open_low_vwap_ablation"]["open_low_vwap_hit_count"]

    first = build_event(row, code="300001", now=now, trade_date=day)
    later = now + 40
    good = dict(row, server_ts=later, open_low_quote_seq=2)
    make = lambda data, snap=None: build_event(data, snap, code="300001", now=later, trade_date=day)
    assert hits(first) == 0
    assert hits(first, make(good)) == 1
    assert hits(make(good), first) == 1
    assert hits(first, make(dict(good, open_low_quote_seq=3))) == 0
    assert hits(first, make({k: v for k, v in good.items() if k != "open_low_stream_complete"})) == 0
    assert hits(first, make(dict(good, server_ts=later - 7200))) == 0
    mixed = {k: v for k, v in row.items() if k not in ("open", "low", "high", "vwap")}
    old = {"trade_date": "2026-11-10", "open": 10.00, "low_price": 9.99,
           "high_price": 10.35, "vwap": 10.10}
    mixed["server_ts"] = later
    assert hits(first, make(mixed, old)) == 0
    assert hits(first, make(dict(good, trade_date="2026-11-10"))) == 0
    assert hits(first, make(dict(good, server_ts=later + 10))) == 0
    assert hits(first, make({k: v for k, v in good.items() if k != "ratio"})) == 0
    assert hits(first, make(dict(good, vwap_source="fallback"))) == 0
    assert hits(first, make(dict(good, vwap=5))) == 0
    assert hits(first, first) == 0
    assert hits(first, make(dict(good, source="different_feed"))) == 0
    assert hits(first, make({k: v for k, v in good.items() if k != "source"})) == 0
    assert hits(first, make({k: v for k, v in good.items() if k != "volume"})) == 0
    late = now + 300
    assert hits(first, build_event(dict(row, server_ts=late, open_low_quote_seq=2), code="300001", now=late, trade_date=day)) == 0


def test_ambiguous_volume_and_ratio_do_not_pass_source_gate():
    now = time.time()
    day = today_str(now)
    row = {"trade": 10.25, "percent": 2.5, "ratio": 1.5, "volume": 2.5, "vol": 100000,
           "server_ts": now, "trade_date": day, "open": 10.00, "low": 9.99,
           "high": 10.35, "vwap": 10.10, "source": "feed"}
    ev = build_event(row, code="300001", now=now, trade_date=day)
    assert ev.extra["open_low_ablation_source_verified"] is False
    row.update(volume_source="vol", ratio_source="ratio_attr_volume_ratio")
    ev = build_event(row, code="300001", now=now, trade_date=day)
    assert ev.extra["open_low_ablation_source_verified"] is True
    assert ev.extra["open_low_ablation_volume"] == 100000
    row["ratio_source"] = "turnover_pct_unusable_for_volume_ratio"
    assert build_event(row, code="300001", now=now, trade_date=day).extra["open_low_ablation_source_verified"] is False


def test_new_pattern_does_not_change_online_decision(monkeypatch, tmp_path):
    import ats.fusion.shadow as module
    from ats.fusion.shadow import FusionShadow
    now = time.time()
    row = {"trade": 10.25, "percent": 2.5, "ratio": 1.5, "server_ts": now,
           "trade_date": today_str(now), "open": 10.00, "low": 9.99,
           "high": 10.35, "vwap": 10.10, "amount": 900000000, "volume": 70000,
           "category": "测试板块"}
    results = []
    for i, pats in enumerate((["一阳穿三线"], ["一阳穿三线", PATTERN_OPEN_LOW_VWAP_SURGE])):
        monkeypatch.setattr(module, "detect_patterns", lambda **kwargs: list(pats))
        shadow = FusionShadow(config={"enabled": True, "shadow_only": True, "sample_interval_s": 0}, root=str(tmp_path / str(i)))
        monkeypatch.setattr(shadow, "_save_tracker_locked", lambda **kwargs: None)
        rec = shadow.observe("300001", row, now=now, force=True)
        assert rec is not None
        results.append(rec)
        shadow.close()
    assert results[0]["fusion"]["tier"] == results[1]["fusion"]["tier"]
    assert results[0]["fusion"]["rar"] == results[1]["fusion"]["rar"]
    assert results[0]["tier_floor"] == results[1]["tier_floor"]
    assert results[0]["event_snapshot"]["extra"]["patterns"] == results[1]["event_snapshot"]["extra"]["patterns"]


def test_shadow_detects_real_pattern_only_for_display(monkeypatch, tmp_path):
    from ats.fusion.shadow import FusionShadow
    now = time.time()
    row = {"trade": 10.25, "percent": 2.5, "ratio": 1.5, "server_ts": now,
           "trade_date": today_str(now), "open": 10.00, "low": 9.99, "high": 10.35,
           "vwap": 10.10, "amount": 900000000, "volume": 70000, "source": "feed",
           "volume_source": "volume_unit_shares_accepted", "ratio_source": "ratio_attr_volume_ratio",
           "ticktime": pd.Timestamp.fromtimestamp(now - 1)}
    shadow = FusionShadow(config={"enabled": True, "shadow_only": True, "sample_interval_s": 0}, root=str(tmp_path))
    monkeypatch.setattr(shadow, "_save_tracker_locked", lambda **kwargs: None)
    rec = shadow.observe("300001", row, now=now, force=True)
    assert PATTERN_OPEN_LOW_VWAP_SURGE in rec["patterns"]
    assert PATTERN_OPEN_LOW_VWAP_SURGE not in rec["event_snapshot"]["extra"]["patterns"]
    shadow.close()


def test_production_shaped_quote_displays_without_ablation_metadata(monkeypatch, tmp_path):
    from ats.fusion.shadow import FusionShadow
    now = time.time()
    row = {"trade": 10.25, "percent": 2.5, "ratio": 4.2, "volume": 1.5, "vol": 100000,
           "ticktime": pd.Timestamp.fromtimestamp(now), "dt": today_str(now), "open": 10.0,
           "low": 9.99, "high": 10.35, "vwap": 10.10}
    results = []
    for i, tick in enumerate((now - 1, now - 86400)):
        data = dict(row, ticktime=pd.Timestamp.fromtimestamp(tick), server_ts=now)
        shadow = FusionShadow(config={"enabled": True, "shadow_only": True, "sample_interval_s": 0}, root=str(tmp_path / str(i)))
        monkeypatch.setattr(shadow, "_save_tracker_locked", lambda **kwargs: None)
        rec = shadow.observe("300001", data, now=now, force=True, source="strategy_observation")
        assert rec is not None
        results.append(rec)
        shadow.close()
    assert PATTERN_OPEN_LOW_VWAP_SURGE in results[0]["patterns"]
    assert results[0]["event_snapshot"]["extra"]["open_low_ablation_source_verified"] is False
    assert PATTERN_OPEN_LOW_VWAP_SURGE not in results[0]["event_snapshot"]["extra"]["patterns"]
    assert PATTERN_OPEN_LOW_VWAP_SURGE not in results[1]["patterns"]
    no_volume_ratio = dict(row)
    no_volume_ratio.pop("volume")
    ev = build_event(no_volume_ratio, code="300001", now=now + 1, trade_date=today_str(now))
    assert ev.extra["open_low_display_source_valid"] is False
    no_volume_ratio["volume"] = 1.5
    no_volume_ratio["vwap_source"] = "fallback"
    ev = build_event(no_volume_ratio, code="300001", now=now + 1, trade_date=today_str(now))
    assert ev.extra["open_low_display_source_valid"] is False


def test_ablation_orders_same_second_sequences_without_false_confirmation():
    now = time.time() - 60
    day = today_str(now)
    row = {"trade": 10.25, "percent": 2.5, "ratio": 1.5, "server_ts": now, "trade_date": day,
           "open": 10.0, "low": 9.99, "high": 10.35, "vwap": 10.10, "volume": 10000,
           "source": "feed", "volume_source": "volume_unit_shares_accepted", "ratio_source": "ratio_attr_volume_ratio",
           "open_low_sequence_scope": "per_code", "open_low_stream_complete": True}
    def rec(seq, ts, price=10.25):
        ev = build_event(dict(row, server_ts=ts, trade=price, open_low_quote_seq=seq), code="300001", now=ts, trade_date=day)
        return {"event_snapshot": ev.to_dict(), "trade_date": day, "ts": ts}
    a, b, c = rec(1, now), rec(2, now), rec(3, now + 40)
    def hits(records):
        return run_l1_ablation(records)["experiments"]["open_low_vwap_ablation"]["open_low_vwap_hit_count"]
    assert hits([a, b]) == 0
    assert hits([c, b, a]) == hits([a, b, c]) == 1
    assert hits([a, rec(2, now, price=10.0), c]) == 0


@pytest.mark.parametrize("tick", ["9:30:00", "09:30:00", "2026-11-17 9:30:00", "9:30"])
def test_display_ticktime_accepts_single_digit_hour(tick):
    from ats.fusion.adapter import _quote_tick_timestamp
    expected = time.mktime(time.strptime("2026-11-17 09:30:00", "%Y-%m-%d %H:%M:%S"))
    assert _quote_tick_timestamp({"ticktime": tick, "server_ts": expected + 3600}, "2026-11-17") == expected


@pytest.mark.parametrize("tick", ["9:bad:00", "", None, float("nan"), "25:01:00"])
def test_invalid_exchange_tick_never_falls_back_to_server_time(tick):
    from ats.fusion.adapter import _quote_tick_timestamp
    now = time.time()
    assert _quote_tick_timestamp({"ticktime": tick, "server_ts": now}, today_str(now)) == 0.0
    assert _quote_tick_timestamp({"ticktime": tick, "server_ts": now, "quote_timestamp_verified": True}, today_str(now)) == 0.0


def test_missing_ticktime_requires_explicit_quote_timestamp_provenance():
    from ats.fusion.adapter import _quote_tick_timestamp
    now = time.time()
    assert _quote_tick_timestamp({"server_ts": now}, today_str(now)) == 0.0
    assert _quote_tick_timestamp({"server_ts": now, "quote_timestamp_verified": True}, today_str(now)) == now
    assert _quote_tick_timestamp({"server_ts": "bad", "ts": now, "quote_timestamp_verified": True}, today_str(now)) == 0.0


def test_stale_single_digit_tick_cannot_be_freshened_by_server_time():
    now = time.mktime(time.strptime("2026-11-17 10:00:00", "%Y-%m-%d %H:%M:%S"))
    row = {"trade": 10.25, "percent": 2.5, "volume": 1.5, "vol": 100000,
           "ticktime": "9:30:00", "server_ts": now, "dt": "2026-11-17",
           "open": 10.0, "low": 9.99, "high": 10.35, "vwap": 10.1}
    ev = build_event(row, code="300001", now=now, trade_date="2026-11-17")
    assert ev.extra["open_low_display_source_valid"] is False
    row["ticktime"] = "9:59:50"
    assert build_event(row, code="300001", now=now, trade_date="2026-11-17").extra["open_low_display_source_valid"] is True


@pytest.mark.parametrize("extra, expected_source", [
    ({"nclose": 10.1, "nclose_source": "intraday_vwap", "nclose_ts": "9:30:05"}, "nclose_verified"),
    ({"nclose": 10.1, "amount": 1010000}, "nclose_amount_vol"),
    ({"amount": 1010000}, "amount_vol_shares"),
    ({"amount": 101000000}, "amount_vol_lots"),
])
def test_display_vwap_verified_same_row_sources(extra, expected_source):
    now = time.mktime(time.strptime("2026-11-17 09:30:10", "%Y-%m-%d %H:%M:%S"))
    row = {"trade": 10.25, "percent": 2.5, "volume": 1.5, "vol": 100000,
           "ticktime": "9:30:00", "dt": "2026-11-17", "open": 10.0, "low": 9.99, "high": 10.35, **extra}
    ev = build_event(row, code="300001", now=now, trade_date="2026-11-17")
    assert ev.extra["open_low_display_source_valid"] is True
    assert ev.extra["open_low_display_vwap"] == pytest.approx(10.1)
    assert ev.extra["open_low_display_vwap_source"] == expected_source
    assert ev.extra["open_low_ablation_source_verified"] is False


def test_display_vwap_rejects_unverifiable_or_mixed_evidence():
    now = time.mktime(time.strptime("2026-11-17 09:30:10", "%Y-%m-%d %H:%M:%S"))
    row = {"trade": 10.25, "percent": 2.5, "volume": 1.5, "vol": 100000,
           "ticktime": "9:30:00", "dt": "2026-11-17", "open": 10.0, "low": 9.99, "high": 10.35}
    def display(data, snap=None):
        return build_event(data, snap, code="300001", now=now, trade_date="2026-11-17").extra["open_low_display_source_valid"]
    assert not display(dict(row, nclose=10.1))  # nclose 可能是现价回退
    assert not display(dict(row, nclose=10.1, nclose_source="intraday_vwap", nclose_ts="9:29:00"))
    assert not display(dict(row, nclose=10.1, nclose_source="intraday_vwap", nclose_ts="9:31:00"))
    assert not display(dict(row, nclose=10.1, nclose_source="intraday_vwap", nclose_ts="9:30:05", amount=1))
    assert not display(dict(row, nclose=10.1, nclose_source="fallback", nclose_ts="9:30:05"))
    assert not display(dict(row, amount=101000000, vol_unit="shares"))
    assert not display(dict(row, amount=1010000, vwap_source="fallback"))
    assert not display(row, {"nclose": 10.1, "amount": 1010000, "vol": 100000})
    assert not display(dict(row, amount=1010000, vol=float("nan")))
    assert not display(dict(row, vwap=20.0, amount=1010000))
    from ats.fusion.adapter import _display_vwap_from_quote
    assert _display_vwap_from_quote({"amount": 1010000, "vol": 100000}, 0.1, 2000.0, now, "2026-11-17") == (0.0, "unavailable")
    corrected = build_event(dict(row, nclose=10.25, amount=1010000), code="300001", now=now, trade_date="2026-11-17")
    assert corrected.extra["open_low_display_vwap_source"] == "amount_vol_shares"
    assert corrected.extra["open_low_display_vwap"] == pytest.approx(10.1)


@pytest.mark.parametrize("fields, expected_source", [
    ({"nclose": 10.1, "nclose_source": "intraday_vwap"}, "nclose_verified"),
    ({"amount": 1010000}, "amount_vol_shares"),
    ({"amount": 101000000}, "amount_vol_lots"),
])
def test_shadow_vwap_display_preserves_online_decision(monkeypatch, tmp_path, fields, expected_source):
    import ats.fusion.adapter as adapter_module
    from ats.fusion.shadow import FusionShadow
    now = time.time()
    row = {"trade": 10.25, "percent": 2.5, "ratio": 4.2, "volume": 1.5, "vol": 100000,
           "server_ts": now - 1, "ticktime": pd.Timestamp.fromtimestamp(now - 1), "trade_date": today_str(now),
           "open": 10.0, "low": 9.99, "high": 10.35, **fields}
    if expected_source == "nclose_verified":
        row["nclose_ts"] = now - 1
    records = []
    for i in range(2):
        with monkeypatch.context() as patch:
            if i == 0:
                patch.setattr(adapter_module, "_display_vwap_from_quote", lambda *args: (0.0, "unavailable"))
            shadow = FusionShadow(config={"enabled": True, "shadow_only": True, "sample_interval_s": 0}, root=str(tmp_path / str(i)))
            patch.setattr(shadow, "_save_tracker_locked", lambda **kwargs: None)
            rec = shadow.observe("300001", row, now=now, force=True, source="live_strategy")
            assert rec is not None
            records.append(rec)
            shadow.close()
    baseline, candidate = records
    assert PATTERN_OPEN_LOW_VWAP_SURGE not in baseline["patterns"]
    assert PATTERN_OPEN_LOW_VWAP_SURGE in candidate["patterns"]
    assert candidate["open_low_display_vwap_source"] == expected_source
    assert candidate["open_low_display_vwap"] == pytest.approx(10.1)
    assert candidate["fusion"] == baseline["fusion"]
    assert candidate["tier_floor"] == baseline["tier_floor"]
    assert PATTERN_OPEN_LOW_VWAP_SURGE not in candidate["event_snapshot"]["extra"].get("patterns", [])


def test_existing_vwap_fallback_is_frozen():
    detector = IntradayPatternDetector(publish_to_bus=False)
    row = pd.Series({"trade": 10.0, "vwap_price": 0.0, "vwap": 9.5})
    assert detector._get_vwap(row, 10.0) == 10.0


if __name__ == "__main__":
    unittest.main()
