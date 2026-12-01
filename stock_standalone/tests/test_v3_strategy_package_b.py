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


def test_tide_pullback_without_prior_price_above_band_stays_unconfirmed():
    life = TideV3Lifecycle()
    day = '2026-11-27'
    dec = _decision()
    rows = {dec.code: dict(trade=9.89, ask1=10.05, ask1_vol=50, sample_amount=1000)}
    assert life.advance(day, 10, [dec], rows) == []
    rows[dec.code]['trade'] = 10.05
    assert [e.state for e in life.advance(day, 20, [dec], rows)] == ['WAIT_PULLBACK', 'PRICE_ONLY']
    rows[dec.code]['sample_amount'] = 500
    assert life.advance(day, 30, [dec], rows) == []


def test_tide_launch_checks_secondary_sector(monkeypatch):
    day = '2026-11-27'
    model = TideDay(day, {'688037': ('芯源微', '板块一'), '688652': ('京仪装备', '板块二')}, '2026-11-26')
    model.groups = (np.array([0, 1]), np.array([0]))
    slot = 8
    sec = int(MINUTES[slot]) * 60 + 1
    model.prices[slot, 0] = 10.05
    model.day_pct_stock[slot, 0] = 2
    model.stamps[slot, 0] = sec
    structure = model.structure
    structure._seen[slot, 0] = sec
    structure.stock_wave[slot, 0] = slot - 1
    structure.stock_score[slot, 0] = 30
    structure.sector_phase[slot, :2] = [0, 2]
    captured = {}

    def capture(quotes, contexts, *args):
        captured.update(contexts)
        return []

    monkeypatch.setattr(tide_v3_shadow, 'evaluate_v3_entry_routes', capture)
    TideV3Workflow().step(model, {}, slot, now=model.start + sec,
                          roles={'688037': {'is_capacity_core': True}})
    assert captured['688037']['routes'] == ['tide_launch']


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
    notified = []
    notify = lambda event, ts: notified.append((event.state, ts))
    worker = TideV3LiveWorker(path, on_confirmed=notify)
    model = SimpleNamespace(latest=20)
    monkeypatch.setattr(tide_v3_shadow, 'record_v3_shadow_decisions', lambda *args, **kwargs: 0)
    worker.workflow.step = lambda *args, **kwargs: worker.workflow.lifecycle.advance(
        day, 100, [dec], {dec.code: dict(trade=10.05, ask1=10.05, ask1_vol=20)},
    )
    worker._step_and_record(model, 100, day, {}, {}, None, {})
    saved = json.loads(path.read_text(encoding='utf-8'))
    assert saved['pending'][0]['events'][0]['state'] == 'SHADOW_ENTRY'

    worker = TideV3LiveWorker(path, on_confirmed=notify)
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
    assert notified == []
    assert json.loads(path.read_text(encoding='utf-8'))['pending'] == []


def test_tide_voice_uses_only_new_persisted_confirmation(tmp_path, monkeypatch):
    notified = []
    day = '2026-11-27'
    now = time.mktime(time.strptime(day + ' 10:00', '%Y-%m-%d %H:%M'))
    worker = TideV3LiveWorker(
        tmp_path / 'state.json',
        on_confirmed=lambda event, ts: notified.append((event.state, event.code, ts)),
    )
    monkeypatch.setattr(tide_v3_shadow, 'record_v3_shadow_decisions', lambda events, *a, **kw: len(events))
    decision = _decision('SHADOW_ENTRY')
    model = SimpleNamespace(latest=20)
    worker.workflow.step = lambda *a, **kw: [_decision('PRICE_ONLY'), decision]
    book = {decision.code: {'ts': now - 3}}
    worker._step_and_record(model, now, day, book, {}, None, {})
    worker._step_and_record(model, now, day, book, {}, None, {})
    assert notified == [('SHADOW_ENTRY', decision.code, now - 3)]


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


@pytest.mark.parametrize('outcome', ['SUCCESS', 'FAILED', 'TIMEOUT'])
def test_tide_voice_event_claim_and_playback_receipt(monkeypatch, tmp_path, outcome):
    import win32com.client

    import alert_manager
    from ats.fusion import tide_voice
    class Speaker:
        def Speak(self, text, flags):
            if outcome == 'FAILED':
                raise RuntimeError('no audio output')

        def WaitUntilDone(self, timeout):
            return outcome == 'SUCCESS' or timeout == 150

        def GetAudioOutputs(self):
            return SimpleNamespace(Count=0)

    ledger = UnifiedSignalLedger(tmp_path / 'ledger.db')
    monkeypatch.setattr(tide_voice, 'get_unified_ledger', lambda: ledger)
    monkeypatch.setattr(win32com.client, 'Dispatch', lambda name: Speaker())
    monkeypatch.setattr(alert_manager.AlertManager, '_instance', None)
    speak = alert_manager._speak_sapi
    monkeypatch.setattr(alert_manager, '_speak_sapi', lambda *args: speak(*args, max_timeout=0))
    manager = alert_manager.AlertManager()
    ids = [f'v3:2026-11-30:688037:B:{wave}:SHADOW_ENTRY' for wave in (8, 9)]
    late_id = 'v3:2026-11-30:688037:B:10:SHADOW_ENTRY'
    path = ledger.spool_dir / 'spool_tk_tide_voice_2026-11-30.jsonl'
    try:
        for event_id in (ids[0], ids[0], ids[1]):
            tide_voice.announce_event(manager, '潮汐语音测试', '688037', event_id, '2026-11-30', time.time() + 10)
        tide_voice.announce_event(manager, '潮汐语音测试', '688037', late_id, '2026-11-30', time.time() - 1)
        until = time.monotonic() + 5
        while time.monotonic() < until:
            rows = [json.loads(line) for line in path.read_text(encoding='utf-8').splitlines()]
            if sum(row['signal_kind'] == outcome and row['detail']['signal_event_id'] in ids
                   for row in rows) == 2:
                break
            time.sleep(.02)
        for event_id in ids:
            records = [row for row in rows if row['detail']['signal_event_id'] == event_id]
            assert [row['signal_kind'] for row in records] == ['QUEUED', 'START', outcome]
            assert [row['ts'] for row in records] == sorted(row['ts'] for row in records)
            assert records[-1]['detail']['reason'] == {
                'SUCCESS': None, 'FAILED': 'no audio output', 'TIMEOUT': 'sapi_wait_timeout',
            }[outcome]
        stale = [row for row in rows if row['detail']['signal_event_id'] == late_id]
        assert [row['signal_kind'] for row in stale] == ['TIMEOUT']
        assert stale[0]['detail']['reason'] == 'enqueue_deadline'
    finally:
        manager.stop()


def test_tide_capture_round_trips_source_clock_and_l1(tmp_path):
    from ats.fusion.tide_l1_capture import read_batch, write_batch

    day, now = '2026-11-30', 1796014801.25
    code = '688037'
    book = {code: {'ask1': 10.02, 'ask1_vol': 31, 'bid1': 10.01, 'bid1_vol': 21, 'ts': now - 0.5}}
    frame = pd.DataFrame({'ticktime': [now - 0.5], 'trade_date': [day], 'ask1': [10.02],
                          'ask1_vol': [31]}, index=[code])
    path = write_batch(tmp_path, frame, now, day, book, {code: {'is_capacity_core': True}},
                       None, {}, 'test')
    batch = read_batch(path)
    pd.testing.assert_frame_equal(batch['frame'], frame)
    assert batch['book'] == book
    assert batch['received_at'] == now
    assert batch['capacity_core'] == [code]


def test_tide_live_worker_uses_native_sina_l1_and_explicit_trade_date(tmp_path):
    from ats.fusion.tide_l1_capture import read_batch

    day = '2026-11-30'
    start = time.mktime(time.strptime(day, '%Y-%m-%d'))
    model = SimpleNamespace(day=day, start=start, latest=33, _parse_tick_seconds=TideDay._parse_tick_seconds)
    worker = TideV3LiveWorker(tmp_path / 'state.json', enable_tdx=False, capture_l1=True)
    worker.source = SimpleNamespace(refresh=lambda *args, **kwargs: None, model=model)
    observed = []
    worker._step_and_record = lambda model, now, day, book, *args: observed.append(book)
    frame = pd.DataFrame({'ticktime': ['10:03:00', '10:03:00'], 'dt': [day, '2026-11-27'],
                          'a1': [10.02, 9.02], 'a1_v': [31, 21], 'b1': [10.01, 9.01], 'b1_v': [21, 11]},
                         index=['688037', '688652'])
    worker.run(frame, start + 36185, day, {}, None, {})
    book = {'688037': {'ts': start + 36180, 'ask1': 10.02, 'ask1_vol': 31,
                       'bid1': 10.01, 'bid1_vol': 21}}
    assert observed == [book]
    path = next((tmp_path / 'l1' / day).glob('*.json.gz'))
    assert read_batch(path)['book'] == book


def test_tide_bus_recorder_covers_both_sessions_without_strategy(tmp_path, monkeypatch):
    from ats.fusion.tide_l1_capture import TideL1Recorder, read_batch
    from JohnsonUtil import commonTips as cct

    day = '2026-11-30'
    monkeypatch.setattr(cct, 'get_day_istrade_date', lambda value: value == day)
    recorder = TideL1Recorder(tmp_path)
    try:
        for clock in ('09:29:59', '09:30:00', '11:30:59', '12:00:00', '13:00:00', '15:00:59', '15:01:00'):
            now = time.mktime(time.strptime(f'{day} {clock}', '%Y-%m-%d %H:%M:%S'))
            frame = pd.DataFrame({'ticktime': [now], 'a1': [10.02], 'a1_v': [31]}, index=['688037'])
            recorder.offer(frame, now)
            if recorder.pending is not None:
                recorder.pending.result(timeout=5)
    finally:
        recorder.close()
    batches = [read_batch(path) for path in sorted((tmp_path / day).glob('*.json.gz'))]
    clocks = [time.strftime('%H:%M:%S', time.localtime(batch['received_at'])) for batch in batches]
    assert clocks == ['09:30:00', '11:30:59', '13:00:00', '15:00:59']
    assert all(batch['book']['688037']['ask1_vol'] == 31 for batch in batches)


def test_tide_alert_poller_filters_stale_replay_and_respects_tk_voice_silent(tmp_path):
    from ats.fusion.tide_alerts import TideAlertPoller

    day = '2026-11-30'
    now = time.mktime(time.strptime(f'{day} 10:05:00', '%Y-%m-%d %H:%M:%S'))
    shadow_spool = tmp_path / f'spool_tk_v3_shadow_{day}.jsonl'
    voice_spool = tmp_path / f'spool_tk_tide_voice_{day}.jsonl'

    ev_silent = 'v3:2026-11-30:688037:B:10:SHADOW_ENTRY'
    ev_fallback = 'v3:2026-11-30:300502:A1:11:SHADOW_ENTRY'
    voice_spool.write_text(
        json.dumps({
            'event_id': f'{ev_silent}:voice:QUEUED',
            'trade_date': day,
            'source': 'tide_voice',
            'priority_tier': 'VOICE_RECEIPT',
            'signal_kind': 'QUEUED',
            'detail': {'signal_event_id': ev_silent},
        }) + '\n',
        encoding='utf-8',
    )
    rows = [
        {'event_id': ev_silent, 'trade_date': day, 'ts': now - 2.0, 'source': 'v3_strategy',
         'code': '688037', 'name': '芯源微', 'signal_kind': 'V3_SHADOW_SHADOW_ENTRY', 'price': 99.5, 'detail': {}},
        {'event_id': ev_fallback, 'trade_date': day, 'ts': now - 1.0, 'source': 'v3_strategy',
         'code': '300502', 'name': '新易盛', 'signal_kind': 'V3_SHADOW_SHADOW_ENTRY', 'price': 190.0, 'detail': {}},
        {'event_id': 'stale-1', 'trade_date': day, 'ts': now - 30.0, 'source': 'v3_strategy',
         'code': '002281', 'name': '光迅科技', 'signal_kind': 'V3_SHADOW_SHADOW_ENTRY', 'price': 80.0, 'detail': {}},
        {'event_id': 'replay-1', 'trade_date': day, 'ts': now - 1.0, 'source': 'replay_audit',
         'code': '000001', 'name': '平安银行', 'signal_kind': 'V3_SHADOW_SHADOW_ENTRY', 'price': 10.0, 'detail': {}},
        {'event_id': 'price-only-1', 'trade_date': day, 'ts': now - 1.0, 'source': 'v3_strategy',
         'code': '600000', 'name': '浦发银行', 'signal_kind': 'V3_SHADOW_PRICE_ONLY', 'price': 9.0, 'detail': {}},
    ]
    shadow_spool.write_text('\n'.join(json.dumps(r, ensure_ascii=False) for r in rows) + '\n', encoding='utf-8')

    received = []
    poller = TideAlertPoller(lambda rec, *, silent=False: received.append((rec['event_id'], silent)),
                             spool_dir=str(tmp_path))
    assert poller.poll(now=now) == 2
    assert received == [(ev_silent, True), (ev_fallback, False)]
    assert poller.poll(now=now + 1.0) == 0


def test_alert_notifier_silent_skips_voice_but_keeps_toast(monkeypatch):
    from ats.alert_notifier import AlertNotifier

    notifier = AlertNotifier.get_instance()
    spoken = []
    monkeypatch.setattr(notifier, 'is_voice_enabled', lambda: True)
    monkeypatch.setattr(notifier, 'is_toast_enabled', lambda: False)
    monkeypatch.setattr(notifier, '_speak_text', lambda text: spoken.append(text))

    notifier._notify_queue.clear()
    notifier._is_busy = False
    notifier.notify_special_signal(
        code='688037', name='芯源微', reason='潮汐影子确认 | 卖一有量',
        is_force=True, source='潮汐捕手', alert_only=True, silent=True,
    )
    if notifier._notify_queue:
        notifier._process_queue()
    assert spoken == []

    notifier._is_busy = False
    notifier.notify_special_signal(
        code='300502', name='新易盛', reason='潮汐影子确认 | 卖一有量',
        is_force=True, source='潮汐捕手', alert_only=True, silent=False,
    )
    if notifier._notify_queue:
        notifier._process_queue()
    assert spoken == ['潮汐影子确认，新易盛，卖一有量']
    notifier._is_busy = False
    notifier._notify_queue.clear()


def test_tide_voice_played_at_isolates_later_unplayed_confirmation():
    from ats.fusion.tide_discovery import TIDE_CONFIRMED_KIND, tide_voice_played_at

    day = '2026-11-30'
    start = time.mktime(time.strptime(f'{day} 00:00:00', '%Y-%m-%d %H:%M:%S'))
    minutes = [570, 580, 780]  # 09:30, 09:40, 13:00
    t_am_confirm = start + 570 * 60 + 10
    t_am_voice = start + 570 * 60 + 15
    t_pm_confirm = start + 780 * 60 + 10
    frame = {
        'start': start,
        'minutes': minutes,
        'signals': {
            '688037': (
                (t_am_confirm, 2, 'SHADOW', 'v3_strategy', TIDE_CONFIRMED_KIND),
                (t_am_voice, 0, 'TIDE_VOICE', 'tide_voice', '已播报'),
                (t_pm_confirm, 2, 'SHADOW', 'v3_strategy', TIDE_CONFIRMED_KIND),
            ),
        },
    }
    assert tide_voice_played_at(frame, 1, '688037') == t_am_voice
    assert tide_voice_played_at(frame, 2, '688037') is None


def test_extract_book_accepts_sina_sell_buy_aliases():
    from ats.fusion.tide_l1_capture import extract_book

    day = '2026-12-01'
    start = time.mktime(time.strptime(f'{day} 00:00:00', '%Y-%m-%d %H:%M:%S'))
    now = start + 36185.0
    frame = pd.DataFrame(
        {
            'ticktime': ['10:03:00'],
            'dt': [day],
            'sell': [12.34],
            'a1_v': [45],
            'buy': [12.33],
            'b1_v': [20],
        },
        index=['688037'],
    )
    book = extract_book(frame, now, day, start)
    assert book == {
        '688037': {
            'ts': start + 36180.0,
            'ask1': 12.34,
            'ask1_vol': 45.0,
            'bid1': 12.33,
            'bid1_vol': 20.0,
        }
    }


def test_tide_workflow_accepts_fresh_l1_book_across_minute_bar_end():
    day = '2026-12-01'
    start = time.mktime(time.strptime(f'{day} 00:00:00', '%Y-%m-%d %H:%M:%S'))
    slot = 35
    seen_sec = int(MINUTES[slot]) * 60 + 59
    now = start + seen_sec + 10.0

    codes = ['688037', '300502', '002281', '688702']
    n_slots = slot + 2
    n_stk = len(codes)
    prices = np.full((n_slots, n_stk), np.nan, dtype=np.float32)
    prices[slot] = [10.0, 10.0, 10.0, 10.0]
    day_pct = np.full((n_slots, n_stk), np.nan, dtype=np.float32)
    day_pct[slot] = [3.0, 2.0, 2.0, 2.0]
    vwap = np.full((n_slots, n_stk), 9.9, dtype=np.float32)
    raw_amt = np.full((n_slots, n_stk), 1e6, dtype=np.float32)
    vol_ratio = np.full((n_slots, n_stk), 1.5, dtype=np.float32)
    stamps = np.full((n_slots, n_stk), seen_sec, dtype=np.int32)
    seen = np.full((n_slots, n_stk), seen_sec, dtype=np.int32)

    stock_wave = np.full((n_slots, n_stk), slot, dtype=np.int16)
    stock_wave[slot, 0] = slot - 1
    stock_score = np.full((n_slots, n_stk), 35.0, dtype=np.float32)
    stock_phase = np.full((n_slots, n_stk), 2, dtype=np.uint8)
    stock_trigger = np.full((n_slots, n_stk), 9.98, dtype=np.float32)
    stock_support = np.full((n_slots, n_stk), 9.75, dtype=np.float32)
    sector_phase = np.full((n_slots, 1), 2, dtype=np.uint8)
    open_low_stock = np.zeros((n_slots, n_stk), dtype=np.uint8)
    stock_anomaly = np.zeros((n_slots, n_stk), dtype=np.float32)
    stock_anomaly_flags = np.zeros((n_slots, n_stk), dtype=np.uint8)

    structure = SimpleNamespace(
        stock_wave=stock_wave,
        stock_score=stock_score,
        stock_phase=stock_phase,
        stock_trigger=stock_trigger,
        stock_support=stock_support,
        sector_phase=sector_phase,
        _seen=seen,
    )
    model = SimpleNamespace(
        day=day,
        start=start,
        codes=codes,
        names=codes,
        groups=[np.arange(n_stk)],
        prices=prices,
        day_pct_stock=day_pct,
        vwap_today=vwap,
        raw_amt=raw_amt,
        day_open=np.full(n_stk, 9.8, dtype=np.float32),
        stock_vol_ratio=vol_ratio,
        prev_low=np.full(n_stk, np.nan, dtype=np.float32),
        stamps=stamps,
        open_low_stock=open_low_stock,
        stock_anomaly=stock_anomaly,
        stock_anomaly_flags=stock_anomaly_flags,
        structure=structure,
    )
    wf = TideV3Workflow()
    # 模拟盘口时间戳比 :59 bar 尾戳早 15 秒，但距 now 仅 25 秒内
    book = {
        '688037': {
            'ts': float(start + seen_sec - 15),
            'ask1': 10.0,
            'ask1_vol': 50.0,
            'bid1': 9.99,
            'bid1_vol': 30.0,
        }
    }
    events = wf.step(model, {}, slot, now=now, book=book)
    confirmed = [e for e in events if e.code == '688037' and e.state == 'SHADOW_ENTRY']
    assert len(confirmed) == 1
    assert confirmed[0].ask1 == 10.0
