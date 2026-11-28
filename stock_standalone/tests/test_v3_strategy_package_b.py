# -*- coding: utf-8 -*-
import json
import time
from types import SimpleNamespace

import numpy as np
import pandas as pd
import pytest

from ats.fusion import tide_v3_shadow
from ats.fusion.market_tide import MINUTES, TideDay
from ats.fusion.tide_v3_shadow import TideV3Lifecycle, TideV3LiveWorker, TideV3Workflow
from ats.fusion.contract import SignalEvent
from ats.fusion.engine import FusionEngine, veto_of
from ats.fusion.vanguard import (
    LABEL_CAPACITY_CORE,
    LABEL_FOLLOW,
    LABEL_LONE,
    LABEL_VANGUARD,
    SectorClock,
    classify_wave_role,
)
from ats.resonance_funnel import (
    ResonanceFunnelController,
    V3RouteDecision,
    compute_dynamic_buy_zone,
    evaluate_v3_entry_routes,
    record_v3_shadow_decisions,
)
from ats.unified_signal_ledger import UnifiedSignalLedger


def test_engine_dual_layer_veto_releases_hold_support_and_reclaim():
    # 模拟光迅科技 11/27 场景：3V < 10V 且价格低于 10V（水下均线空头排列）
    ev_momentum = SignalEvent(
        code="002281",
        ts=1764210000.0,
        price=80.0,
        vwap=79.5,
        pct=1.2,
        amount_wan=50000.0,
        vwap_10d=81.0,
        trade_date="2026-11-27",
        extra={"vwap3": 78.5, "d0_anomaly": True, "support_anchor": 77.95},
    )
    # 1. 默认追强路线依然被拦截为 L0
    v_mom = veto_of(ev_momentum, None, today="2026-11-27")
    assert "均线空头排列下行" in v_mom

    # 2. hold_support 与 reclaim 路线放行，不被 3V<10V 误杀
    ev_hold = SignalEvent(
        code="002281",
        ts=1764210000.0,
        price=80.0,
        vwap=79.5,
        pct=1.2,
        amount_wan=50000.0,
        vwap_10d=81.0,
        base_support=77.95,
        slope_score=76.0,
        intent_score=80.0,
        taker_buy_ratio=65.0,
        bid_pressure=65.0,
        structure_clarity=72.0,
        vol_ratio=2.0,
        trade_date="2026-11-27",
        extra={"vwap3": 78.5, "route_mode": "hold_support", "d0_anomaly": True, "support_anchor": 77.95},
    )
    assert veto_of(ev_hold, None, today="2026-11-27") == ""
    dec = FusionEngine(today="2026-11-27").evaluate(ev_hold)
    assert dec.veto_reason == ""
    assert dec.tier >= 1 and "路线:强股守位" in dec.evidence

    # 3. 缺少前置资格、二次破位冷却、刺破深度 >3.5% 均应拦截
    ev_no_qual = SignalEvent(
        code="002281",
        ts=1764210000.0,
        price=80.0,
        vwap=79.5,
        amount_wan=50000.0,
        trade_date="2026-11-27",
        extra={"route_mode": "hold_support", "support_anchor": 77.95},
    )
    assert "缺少D0异动或容量核心" in veto_of(ev_no_qual, None, today="2026-11-27")

    ev_cooled = SignalEvent(
        code="002281",
        ts=1764210000.0,
        price=80.0,
        vwap=79.5,
        amount_wan=50000.0,
        trade_date="2026-11-27",
        extra={"route_mode": "reclaim", "d0_anomaly": True, "support_anchor": 77.95, "reclaim_cooled": True},
    )
    assert "二次破位冷却" in veto_of(ev_cooled, None, today="2026-11-27")

    ev_deep = SignalEvent(
        code="002281",
        ts=1764210000.0,
        price=80.0,
        vwap=79.5,
        amount_wan=50000.0,
        trade_date="2026-11-27",
        extra={"route_mode": "reclaim", "d0_anomaly": True, "support_anchor": 77.95, "max_breach_pct": 4.2},
    )
    assert "刺破深度过大" in veto_of(ev_deep, None, today="2026-11-27")


def test_vanguard_wave_role_separates_vanguard_capacity_core_and_follower():
    # 1. 先锋：排第1、同伴响应>=3且去自身板块超额为正
    v_info = classify_wave_role(
        "300394", "CPO", rank=1, lead_gap_min=0.0, peer_response_n=4, peer_ex_self_alpha=0.55
    )
    assert v_info.label == LABEL_VANGUARD

    # 2. 孤军：排第1但同伴响应不足 (<3) 且非容量核心 -> 无导向
    lone_info = classify_wave_role(
        "000001", "CPO", rank=1, lead_gap_min=0.0, peer_response_n=1, peer_ex_self_alpha=-0.1
    )
    assert lone_info.label == LABEL_LONE

    # 3. 容量核心（不进 Top5、非首动，但事前成交额前20% + 两次独立承接 + 同伴响应）
    cap_info = classify_wave_role(
        "300502",
        "CPO",
        rank=12,
        lead_gap_min=8.0,
        peer_response_n=3,
        peer_ex_self_alpha=0.40,
        sector_amount_pct_rank=0.10,
        prev_amount_yuan=3.5e9,
        support_holds=2,
    )
    assert cap_info.label == LABEL_CAPACITY_CORE
    assert cap_info.is_capacity_core is True

    # 4. 滞后跟风（落后 >10 分钟且非容量核心）
    follow_info = classify_wave_role(
        "300999", "CPO", rank=9, lead_gap_min=18.0, peer_response_n=4, peer_ex_self_alpha=0.20
    )
    assert follow_info.label == LABEL_FOLLOW

    # 5. SectorClock.evaluate_wave_role 集成验证
    clk = SectorClock()
    clk.observe("300394", "CPO", 1000.0, 2.0, breakout=True)
    clk.observe("300502", "CPO", 1480.0, 1.5)
    role = clk.evaluate_wave_role(
        "300502",
        "CPO",
        peer_response_n=3,
        peer_ex_self_alpha=0.35,
        is_sector_top20_amount=True,
        support_holds=2,
    )
    assert role.label == LABEL_CAPACITY_CORE


def test_v3_routes_a1_a2_b_dynamic_buy_zone_dedup_and_shadow_spool(tmp_path):
    # 验证 20cm 与 10cm 动态买区差异
    z10 = compute_dynamic_buy_zone("002281", anchor=10.0, route_type="hold_support")
    z20 = compute_dynamic_buy_zone("300502", anchor=10.0, route_type="hold_support")
    assert z10["buy_lo"] == pytest.approx(9.97) and z10["buy_hi"] == pytest.approx(10.08)
    assert z20["buy_lo"] == pytest.approx(9.95) and z20["buy_hi"] == pytest.approx(10.12)

    df_snap = pd.DataFrame(
        [
            # A1 守位预备（距支撑1.0%，未最终确认）
            {"name": "新易盛", "trade": 181.00, "low": 179.61, "percent": 1.5, "vwap": 180.50, "ask1": 181.02, "ask1_vol": 200, "bid1": 181.00},
            # A2 破位收复（20cm：10.00 -> 10.11 在 +1.2% 内；同时命中 tide_launch 做同股同波归并）
            {"name": "太辰光", "trade": 10.10, "low": 9.85, "percent": 2.2, "vwap": 10.02, "ask1": 10.11, "ask1_vol": 150, "bid1": 10.10},
            # 普通无前置破位股 -> VETOED
            {"name": "普通股", "trade": 10.05, "low": 9.80, "percent": 0.5, "vwap": 10.00},
            # B 潮汐跟风股 -> VETOED
            {"name": "跟风丙", "trade": 20.10, "low": 19.90, "percent": 1.8, "vwap": 20.00, "ask1": 20.12, "ask1_vol": 100},
            # B 潮汐先锋但卖一超界 -> MISSED + wait_first_pullback
            {"name": "超价丁", "trade": 10.30, "low": 10.00, "percent": 3.5, "vwap": 10.05, "ask1": 10.35, "ask1_vol": 80},
        ],
        index=["300502", "300570", "000001", "000002", "000003"],
    )

    contexts = {
        "300502": {
            "routes": ["hold_support"],
            "d0_anomaly": True,
            "is_capacity_core": True,
            "support_anchor": 179.20,
            "support_confirmed": False,
            "same_clock_amt_ratio": 0.68,
            "rel_vs_sector": 0.5,
            "wave_id": "CPO:w1",
        },
        "300570": {
            "routes": ["reclaim", "tide_launch"],
            "d0_anomaly": True,
            "support_anchor": 10.00,
            "breakout_price": 10.00,
            "invalid_price": 9.95,
            "max_breach_pct": 1.5,
            "same_clock_amt_ratio": 0.72,
            "reclaim_confirm_bars": 2,
            "higher_low": True,
            "fast_30s_held": True,
            "tide_confirmed": True,
            "role_label": "排头兵",
            "wave_id": "CPO:w1",
        },
        "000001": {
            "routes": ["reclaim"],
            "d0_anomaly": False,
            "support_anchor": 10.00,
            "reclaim_confirm_bars": 2,
            "higher_low": True,
            "wave_id": "GEN:w1",
        },
        "000002": {
            "routes": ["tide_launch"],
            "tide_confirmed": True,
            "role_label": "跟风",
            "breakout_price": 20.00,
            "wave_id": "CPO:w1",
        },
        "000003": {
            "routes": ["tide_launch"],
            "tide_confirmed": True,
            "role_label": "排头兵",
            "breakout_price": 10.00,
            "invalid_price": 9.95,
            "wave_id": "CPO:w1",
        },
    }

    decisions = evaluate_v3_entry_routes(df_snap, contexts, regime={"stage": "WARMING"}, now_ts=time.time())
    by_code = {d.code: d for d in decisions}

    assert by_code["300502"].state == "PRE_ARMED" and by_code["300502"].priority_tier == "P2_WATCH"
    # 同股同波双路线归并为 1 张主卡，包含双来源
    assert by_code["300570"].state == "ACTIONABLE" and by_code["300570"].priority_tier == "P1_ACTION"
    assert set(by_code["300570"].sources) == {"reclaim", "tide_launch"}
    assert by_code["300570"].fast_confirm_shadow is True
    assert by_code["000001"].state == "VETOED" and "missing_d0" in by_code["000001"].veto_reason
    assert by_code["000002"].state == "VETOED" and by_code["000002"].veto_reason == "follower_blocked"
    assert by_code["000003"].state == "MISSED" and by_code["000003"].wait_first_pullback is True

    # 影子 Spool 落盘含瞬时 ask1 / ask1_vol，并验证控制器影子模式不直接发 P1
    ledger = UnifiedSignalLedger(db_path=tmp_path / "ul.db", spool_dir=tmp_path / "spool")
    written = record_v3_shadow_decisions(decisions, trade_date="2026-11-27", ledger=ledger)
    assert written == 5
    ing = ledger.ingest_spools()
    assert ing["inserted"] == 5

    ctrl = ResonanceFunnelController(max_daily_p1=5, enable_instock_http=False)
    assert ctrl.step_v3_routes(df_snap, contexts, shadow_only=True, ledger=ledger, trade_date="2026-11-27") == []
    emitted = ctrl.step_v3_routes(df_snap, contexts, shadow_only=False, ledger=ledger, trade_date="2026-11-27")
    assert [d.code for d in emitted] == ["300570"]
    # 同日同波不重复排放
    assert ctrl.step_v3_routes(df_snap, contexts, shadow_only=False, ledger=ledger, trade_date="2026-11-27") == []


def _decision(state='MISSED'):
    return V3RouteDecision('688037', '芯源微', 'tide_launch', 'TIDE_VANGUARD_LAUNCH', state,
                           'P1_ACTION', 10.20, 10.00, 10.10, 9.90, 2,
                           wave_id='B:8', wait_first_pullback=state == 'MISSED')


def test_frozen_pullback_depth_and_t1_shadow_exit():
    life = TideV3Lifecycle()
    day = '2026-11-27'
    dec = _decision()
    quote = lambda **row: {dec.code: row}
    assert [e.state for e in life.advance(day, 10, [dec], quote(trade=10.2, sample_amount=1000))] == ['WAIT_PULLBACK']
    assert [e.state for e in life.advance(day, 25, [dec], quote(trade=10.05))] == ['PRICE_ONLY']
    assert life.advance(day, 40, [dec], quote(trade=10.05, ask1=10.12, ask1_vol=50, sample_amount=500)) == []
    assert life.advance(day, 50, [dec], quote(trade=10.05, ask1=10.05, ask1_vol=50, sample_amount=1200)) == []
    states = life.advance(day, 60, [dec], quote(trade=10.05, ask1=10.05, ask1_vol=50, sample_amount=500))
    assert [e.state for e in states] == ['SHADOW_ENTRY']
    assert [e.state for e in life.advance(day, 75, [], quote(trade=9.8, bid1=9.79, bid1_vol=90))] == ['EXIT_WATCH']
    assert life.advance(day, 80, [], quote(trade=9.8, bid1=9.79, bid1_vol=90)) == []
    assert life.advance('2026-11-30', 86500, [], quote(trade=9.8)) == []
    assert [e.state for e in life.advance('2026-11-30', 86510, [], quote(trade=9.8, bid1=9.79, bid1_vol=90))] == ['SHADOW_EXIT']


def test_timeout_and_shadow_spool_never_become_p1():
    life = TideV3Lifecycle()
    day = '2026-11-27'
    dec = _decision()
    quote = {dec.code: dict(trade=10.2)}
    life.advance(day, 10, [dec], quote)
    events = life.advance(day, 130, [dec], {dec.code: dict(trade=10.05, ask1=10.05, ask1_vol=100)})
    assert [event.state for event in events] == ['EXPIRED']
    assert life.advance(day, 131, [dec], quote) == []

    class Ledger:
        def append_spool_event(self, owner, event):
            copied = json.loads(json.dumps(event))
            assert copied['priority_tier'] == 'P2_WATCH'
            assert copied['signal_kind'] == 'V3_SHADOW_EXPIRED'
            return True

    assert record_v3_shadow_decisions(events, day, ledger=Ledger()) == 1


def test_shadow_checkpoint_retries_after_restart(tmp_path, monkeypatch):
    path = tmp_path / 'state.json'
    day = '2026-11-27'
    dec = _decision('ACTIONABLE')
    worker = TideV3LiveWorker(path)
    model = SimpleNamespace(latest=20)
    monkeypatch.setattr(tide_v3_shadow, 'record_v3_shadow_decisions', lambda *args, **kwargs: 0)
    worker.workflow.step = lambda *args, **kwargs: worker.workflow.lifecycle.advance(
        day, 100, [dec], {dec.code: dict(trade=10.05, ask1=10.05, ask1_vol=20)},
    )
    worker._step_and_record(model, 100, day, {}, {}, None, {})
    saved = json.loads(path.read_text(encoding='utf-8'))
    assert saved['pending'][0]['events'][0]['state'] == 'SHADOW_ENTRY'

    worker = TideV3LiveWorker(path)
    next_day = '2026-11-30'
    worker.workflow.step = lambda *args, **kwargs: worker.workflow.lifecycle.advance(
        next_day, 90000, [], {dec.code: dict(trade=9.8, bid1=9.79, bid1_vol=60)},
    )
    written = []

    def sink(events, day, **kwargs):
        written.extend((day, e.state) for e in events)
        return len(events)

    monkeypatch.setattr(tide_v3_shadow, 'record_v3_shadow_decisions', sink)
    worker._step_and_record(model, 90000, next_day, {}, {}, None, {})
    assert written == [(day, 'SHADOW_ENTRY'), (next_day, 'EXIT_WATCH'), (next_day, 'SHADOW_EXIT')]
    assert json.loads(path.read_text(encoding='utf-8'))['pending'] == []


def test_a_routes_require_verified_same_clock_amount_and_completed_reclaim_bars():
    day = '2026-11-27'
    model = TideDay(day, {'688037': ('A1', '行业'), '688652': ('A2', '行业')}, '2026-11-26')
    workflow = TideV3Workflow()
    slot = 34
    seconds = MINUTES[slot] * 60
    # 真实分钟缓存：前两日提供同钟参照，当日最后一根等待下一笔才封口。
    dtype = [('time', 'i8'), ('close', 'f8'), ('low', 'f8'), ('high', 'f8'),
             ('volume', 'f8'), ('amount_yuan', 'f8')]
    cache = {}
    for index, code in enumerate(model.codes):
        bars = []
        for days_ago in (2, 1, 0):
            for k in range(5):
                close = 10.04
                low = 10.0
                if not days_ago:
                    low = ([10, 10, 10.01, 10.02, 10] if index == 0
                           else [9.94, 9.97, 10.01, 10.02, 10])[k]
                    if index == 1 and k < 2:
                        close = 9.98
                volume = 100 if days_ago else 10
                ts = model.start - days_ago * 86400 + int(MINUTES[slot - 5 + k]) * 60
                bars.append((ts, close, low, 10.05, volume, close * volume))
        cache[code] = np.array(bars, dtype=dtype)
    roles = {'is_capacity_core': True}
    model.import_cache(cache)
    model.day_pct[slot - 1:slot + 1, 0] = [-0.5, -0.8]
    rows, contexts = {}, {}
    for index, code in enumerate(model.codes):
        rows[code] = dict(trade=10.04, pct=0.2, vwap=10.02, ask1=10.04, ask1_vol=30)
        contexts[code] = {'routes': []}
        workflow._support_context(model, cache, slot, index, 0, rows[code], contexts[code], roles, seconds)
    decisions = evaluate_v3_entry_routes(pd.DataFrame.from_dict(rows, orient='index'), contexts)
    assert {(d.route_type, d.state) for d in decisions} == {('hold_support', 'ACTIONABLE'), ('reclaim', 'ACTIONABLE')}

    # 最新 tick 已覆盖同一发布槽：两条路线与完整 bar 的金额/收复判断必须与冷启一致。
    hot = TideDay(day, {c: (c, '行业') for c in model.codes}, '2026-11-26')
    for k in range(slot - 4, slot + 1):
        ts = hot.start + int(MINUTES[k]) * 60 + 10
        frame = pd.DataFrame(dict(ticktime=ts, trade=10.04, low=10.0,
                                  vol=1000 * k, amount_yuan=10040 * k), index=hot.codes)
        hot.import_frame(frame, ts)
    hot.import_cache(cache, gap_fill_only=True)
    hot.day_pct[slot - 1:slot + 1, 0] = [-0.5, -0.8]
    hot_ctx = {}
    for index, code in enumerate(hot.codes):
        assert hot.stamps[slot, index] > hot.completed_cache_stamps[slot, index] >= 0
        assert hot.raw_amt[slot, index] > 10000
        row = dict(rows[code], low=10.0)
        hot_ctx[code] = {'routes': []}
        workflow._support_context(hot, cache, slot, index, 0, row, hot_ctx[code], roles, seconds)
        assert hot_ctx[code] == contexts[code]
        rows[code] = row
    hot_decisions = evaluate_v3_entry_routes(pd.DataFrame.from_dict(rows, orient='index'), hot_ctx)
    assert hot_decisions == decisions
    model.completed_cache_stamps[slot, 1] = -1
    ctx = {'routes': []}
    workflow._support_context(model, cache, slot, 1, 0, rows['688652'], ctx, roles, seconds)
    assert ctx.get('reclaim_confirm_bars', 0) < 2

    # 缓存缺失或缺少成交额字段时应安全早退，不抛异常
    c0 = model.codes[0]
    empty_ctx = {'routes': []}
    workflow._support_context(model, {}, slot, 0, 0, rows[c0], empty_ctx, roles, seconds)
    assert empty_ctx['routes'] == []
    no_amt_dtype = [('time', 'i8'), ('close', 'f8'), ('low', 'f8'), ('volume', 'f8')]
    no_amt_cache = {c0: np.array([(r['time'], r['close'], r['low'], r['volume']) for r in cache[c0]], dtype=no_amt_dtype)}
    no_amt_ctx = {'routes': []}
    workflow._support_context(model, no_amt_cache, slot, 0, 0, rows[c0], no_amt_ctx, roles, seconds)
    assert no_amt_ctx['routes'] == []
