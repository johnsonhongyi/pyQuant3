# -*- coding: utf-8 -*-
"""专项验证 12-01 性能优化修复：增量游标、缓存上限、捕手增量化、观察节流、L1开关与SBC多日成交额门禁。"""
import time
import numpy as np
import pandas as pd

from ats.fusion.market_tide import MINUTES, TideDay, day_bounds
from ats.fusion.shadow import FusionShadow
from ats.fusion.tide_discovery import stock_catch_timeline
from ats.fusion.tide_l1_capture import TideL1Recorder


def _make_bar_array(times, closes, lows=None, highs=None, volumes=None, amounts=None):
    n = len(times)
    dtype = np.dtype([
        ('time', np.int64),
        ('open', np.float64),
        ('high', np.float64),
        ('low', np.float64),
        ('close', np.float64),
        ('volume', np.float64),
        ('amount_yuan', np.float64),
    ])
    arr = np.zeros(n, dtype=dtype)
    arr['time'] = times
    arr['close'] = closes
    arr['open'] = closes
    arr['high'] = highs if highs is not None else closes
    arr['low'] = lows if lows is not None else closes
    arr['volume'] = volumes if volumes is not None else np.full(n, 1000.0)
    arr['amount_yuan'] = amounts if amounts is not None else np.asarray(closes, dtype=np.float64) * arr['volume']
    return arr


def test_tideday_import_cache_incremental_matches_full():
    day = '2026-12-01'
    prev_day = '2026-11-30'
    s_prev = day_bounds(prev_day)[0]
    s_cur = day_bounds(day)[0]

    members = {'000001': ('平安银行', '银行'), '000002': ('万科A', '地产')}
    roster = {'银行': ('000001',), '地产': ('000002',)}

    t_prev = np.array([s_prev + 14 * 3600 + 55 * 60, s_prev + 15 * 3600], dtype=np.int64)
    t_cur_1 = np.array([s_cur + 9 * 3600 + 30 * 60, s_cur + 9 * 3600 + 31 * 60, s_cur + 9 * 3600 + 32 * 60], dtype=np.int64)
    cache1 = {
        '000001': _make_bar_array(np.concatenate([t_prev, t_cur_1]), [10.0, 10.1, 10.2, 10.3, 10.4]),
        '000002': _make_bar_array(np.concatenate([t_prev, t_cur_1]), [8.0, 8.1, 8.2, 8.25, 8.3]),
    }

    inc = TideDay(day, members, roster)
    inc.import_cache(cache1, gap_fill_only=False)
    inc.calculate()

    # 仅 000001 新增 1 根 bar，000002 完全未变应跳过
    t_cur_2 = np.append(t_cur_1, s_cur + 9 * 3600 + 33 * 60)
    cache2 = {
        '000001': _make_bar_array(np.concatenate([t_prev, t_cur_2]), [10.0, 10.1, 10.2, 10.3, 10.4, 10.5]),
        '000002': cache1['000002'],
    }
    inc.import_cache(cache2, gap_fill_only=True)
    inc.calculate()

    full = TideDay(day, members, roster)
    full.import_cache(cache2, gap_fill_only=False)
    full.calculate()

    np.testing.assert_allclose(inc.raw[:inc.latest + 1], full.raw[:full.latest + 1], equal_nan=True)
    np.testing.assert_allclose(inc.prev_close, full.prev_close, equal_nan=True)
    np.testing.assert_allclose(inc.vwap_3d, full.vwap_3d, equal_nan=True)
    assert inc.latest == full.latest


def test_stock_catch_timeline_incremental_matches_full():
    n_slots = len(MINUTES)
    n_stk = 6
    rng = np.random.default_rng(7)
    base = {
        'codes': [f'00000{i}' for i in range(n_stk)],
        'names': [f'S{i}' for i in range(n_stk)],
        'latest': 20,
        'stock_score': rng.uniform(10, 90, size=(n_slots, n_stk)).astype(np.float32),
        'prices': rng.uniform(5, 30, size=(n_slots, n_stk)).astype(np.float32),
        'cum_strength': rng.uniform(-1, 5, size=(n_slots, n_stk)).astype(np.float32),
        'day_pct_stock': rng.uniform(-1, 6, size=(n_slots, n_stk)).astype(np.float32),
        'vwap_bias_stock': rng.uniform(0, 3, size=(n_slots, n_stk)).astype(np.float32),
        'stock_tier': rng.integers(1, 4, size=(n_slots, n_stk), dtype=np.int8),
        'stock_first': np.broadcast_to(np.arange(n_stk, dtype=np.int16), (n_slots, n_stk)).copy(),
        'market_valid': np.full(n_slots, n_stk, dtype=np.int32),
    }

    frame_12 = dict(base, latest=12)
    tl_12 = stock_catch_timeline(frame_12, limit=4)
    assert len(tl_12[0]) == 13

    # 增量推进至 latest=20
    frame_20 = dict(base, latest=20)
    tl_inc = stock_catch_timeline(frame_20, limit=4, prev_timeline=tl_12, start_slot=13)
    tl_full = stock_catch_timeline(frame_20, limit=4)

    assert len(tl_inc[0]) == len(tl_full[0]) == 21
    for r_i, r_f in zip(tl_inc[0], tl_full[0]):
        assert np.array_equal(r_i, r_f)
    assert np.array_equal(tl_inc[1], tl_full[1])
    assert np.array_equal(tl_inc[2], tl_full[2])

    # 若 start_slot == latest + 1 直接零拷贝复用
    tl_same = stock_catch_timeline(frame_12, limit=4, prev_timeline=tl_12, start_slot=13)
    assert tl_same[0] is tl_12[0]


def test_tide_l1_recorder_default_disabled_preserves_trading_day(monkeypatch, tmp_path):
    monkeypatch.delenv('PYQUANT_TIDE_L1_CAPTURE', raising=False)
    monkeypatch.setattr('JohnsonUtil.commonTips.get_day_istrade_date', lambda _d: True)
    rec = TideL1Recorder()
    assert rec.enabled is False
    assert rec.executor is None

    ts = time.mktime((2026, 12, 1, 10, 0, 0, 0, 0, -1))
    df = pd.DataFrame({'ticktime': ['10:00:00'], 'trade': [10.0]}, index=['000001'])
    rec.offer(df, now=ts)
    assert rec.is_trading_day is True
    assert rec.executor is None
    rec.close()

    rec_on = TideL1Recorder(root=tmp_path)
    assert rec_on.enabled is True
    rec_on.close()


def test_fusion_shadow_low_tier_observation_throttling(tmp_path, monkeypatch):
    monkeypatch.setattr('ats.fusion.shadow_writer.ram_directory', lambda _d: None)
    shadow = FusionShadow(
        config={
            'enabled': True,
            'shadow_only': True,
            'session_gate': False,
            'observation_state_heartbeat_s': 300,
            'observation_low_tier_heartbeat_s': 3600,
            'observation_recheck_interval_s': 300,
        },
        root=str(tmp_path),
    )
    try:
        t0 = time.mktime((2026, 12, 1, 10, 0, 0, 0, 0, -1))
        quiet_row = {
            'code': '300806', 'trade': 10.0, 'price': 10.0, 'open': 10.0,
            'ma5': 10.0, 'ma10': 10.0, 'ma20': 10.0, 'vwap': 10.0,
            'percent': 0.2, 'ret_std20': 1.0, 'vol_ratio': 1.0, 'rs5': 0.0,
            'is_box10_ready': False, 'min_vwap_cushion': 0.0, 'sig_start': 0,
        }
        # 首见不被预筛跳过
        assert shadow.should_skip_observation_enrich('300806', quiet_row, t0) is False
        first = shadow.observe('300806', quiet_row, now=t0, source='strategy_observation',
                               decision={'action': 'HOLD', 'reason': 'obs'}, force=True)
        assert first is not None and first['fusion']['tier'] < 2

        # 进入观察池后 60s 静态低阶股应被预筛跳过
        assert shadow.should_skip_observation_enrich('300806', quiet_row, t0 + 60) is True
        # 涨幅抬升 >= 2.0% 或信号位激活时必须立即放行
        assert shadow.should_skip_observation_enrich('300806', dict(quiet_row, percent=2.5), t0 + 70) is False
        assert shadow.should_skip_observation_enrich('300806', dict(quiet_row, sig_start=1), t0 + 80) is False
    finally:
        shadow.close()


def test_tdx_multiday_cum_amt_validation(monkeypatch):
    from ats.tdx_realtime_fetcher import TDXGlobalCachePool

    pool = TDXGlobalCachePool()
    monkeypatch.setattr(pool, '_has_complete_frame', lambda *args, **kwargs: True)
    monkeypatch.setattr(pool, '_has_complete_sessions', lambda *args, **kwargs: True)
    monkeypatch.setattr(pool, '_maybe_sync_from_ramdisk', lambda *args, **kwargs: None)
    today = pool._current_date_str
    df = pd.DataFrame({
        'date': [today, today],
        'time_only': ['09:30', '09:31'],
        'close': [250.0, 252.0],
    })
    # 10 日累计成交额 1.17e+11（均价 250 元 => 合理）不应被 1e11 单日阈值误杀
    pool.set_incremental_intraday(
        '300750', 10, df,
        latest_bar_time='09:31', today_bar_count=2,
        last_cum_vol=4.68e8, last_cum_amt=1.17e11,
    )
    assert ('300750', 10) in pool._incremental_intraday_pool
    assert pool._validate_incremental_entry(('300750', 10), pool._incremental_intraday_pool[('300750', 10)], today) is True

    # 单日 > 1e11 仍必须被拦截
    pool.set_incremental_intraday(
        '300751', 1, df,
        latest_bar_time='09:31', today_bar_count=2,
        last_cum_vol=4.68e8, last_cum_amt=1.17e11,
    )
    assert ('300751', 1) not in pool._incremental_intraday_pool

    # 均价 > 3000 元异常仍必须被拦截
    pool.set_incremental_intraday(
        '300752', 10, df,
        latest_bar_time='09:31', today_bar_count=2,
        last_cum_vol=1e5, last_cum_amt=5e8,
    )
    assert ('300752', 10) not in pool._incremental_intraday_pool


def test_stock_catch_same_minute_checkpoint_and_dirty_history_guard():
    from ats.ui.market_tide_stock_catch import StockCatchDialog

    n_slots = len(MINUTES)
    n_stk = 6
    rng = np.random.default_rng(19)
    base = {
        'day': '2026-12-01',
        'codes': [f'00000{i}' for i in range(n_stk)],
        'names': [f'S{i}' for i in range(n_stk)],
        'latest': 12,
        'version': 1,
        'stock_score': rng.uniform(10, 90, size=(n_slots, n_stk)).astype(np.float32),
        'prices': rng.uniform(5, 30, size=(n_slots, n_stk)).astype(np.float32),
        'cum_strength': rng.uniform(-1, 5, size=(n_slots, n_stk)).astype(np.float32),
        'day_pct_stock': rng.uniform(-1, 6, size=(n_slots, n_stk)).astype(np.float32),
        'vwap_bias_stock': rng.uniform(0, 3, size=(n_slots, n_stk)).astype(np.float32),
        'stock_tier': rng.integers(1, 4, size=(n_slots, n_stk), dtype=np.int8),
        'stock_first': np.broadcast_to(np.arange(n_stk, dtype=np.int16), (n_slots, n_stk)).copy(),
        'market_valid': np.full(n_slots, n_stk, dtype=np.int32),
    }

    cp = {}
    tl_12 = stock_catch_timeline(base, limit=4, checkpoint_out=cp)
    assert cp['slot'] == 12

    # 模拟盘中同一分钟 (slot 12) 实时报价跳动，仅用 checkpoint 重算最后一槽
    updated = dict(base, version=2, stock_score=base['stock_score'].copy())
    updated['stock_score'][12] = rng.uniform(10, 95, size=n_stk).astype(np.float32)
    resume_tl = (tl_12[0][:-1], cp['first'], cp['entered'])
    tl_inc = stock_catch_timeline(updated, limit=4, prev_timeline=resume_tl, start_slot=12)
    tl_full = stock_catch_timeline(updated, limit=4)
    assert len(tl_inc[0]) == len(tl_full[0]) == 13
    for r_i, r_f in zip(tl_inc[0], tl_full[0]):
        assert np.array_equal(r_i, r_f)
    assert np.array_equal(tl_inc[1], tl_full[1])
    assert np.array_equal(tl_inc[2], tl_full[2])

    # 跨多帧脏槽守卫：中间帧 v2 回填了 slot 5，当前帧 v3 仅更新 slot 13 -> 必须返回 min_dirty=5
    frame_v3 = dict(updated, version=3, latest=13, dirty_history=((1, 0), (2, 5), (3, 13)))
    assert StockCatchDialog._min_dirty_slot_since(base, frame_v3) == 5
    # 缺失历史版本区间时必须保守回退 0
    frame_gap = dict(updated, version=10, latest=13, dirty_history=((9, 13), (10, 13)))
    assert StockCatchDialog._min_dirty_slot_since(base, frame_gap) == 0


def test_fusion_shadow_sig_bits_high_pct_cooldown_and_tracker_seq(tmp_path, monkeypatch):
    monkeypatch.setattr('ats.fusion.shadow_writer.ram_directory', lambda _d: None)
    shadow = FusionShadow(
        config={
            'enabled': True,
            'shadow_only': True,
            'session_gate': False,
            'observation_state_heartbeat_s': 300,
            'observation_low_tier_heartbeat_s': 3600,
            'observation_recheck_interval_s': 300,
        },
        root=str(tmp_path),
    )
    try:
        t0 = time.mktime((2026, 12, 1, 10, 0, 0, 0, 0, -1))
        # 带 sig_start=1 且横盘 >=2.0% 的低阶股
        sig_row = {
            'code': '300807', 'trade': 10.22, 'price': 10.22, 'open': 10.0,
            'ma5': 10.0, 'ma10': 10.0, 'ma20': 10.0, 'vwap': 10.2,
            'percent': 2.2, 'ret_std20': 1.0, 'vol_ratio': 1.0, 'rs5': 0.0,
            'is_box10_ready': False, 'min_vwap_cushion': 0.0, 'sig_start': 1,
        }
        assert shadow.should_skip_observation_enrich('300807', sig_row, t0) is False
        rec = shadow.observe('300807', sig_row, now=t0, source='strategy_observation',
                             decision={'action': 'HOLD', 'reason': 'obs'}, force=True)
        assert rec is not None and rec['fusion']['tier'] < 2

        # observe() 不得将 sig_bits 覆写为 0；且横盘 >=2.0% 在 60s 冷却内应跳过
        assert shadow.should_skip_observation_enrich('300807', sig_row, t0 + 15) is True
        # 超过 60s 后放行复核
        assert shadow.should_skip_observation_enrich('300807', sig_row, t0 + 65) is False

        # Tracker 落盘序卫：较旧 seq 不得覆盖已落盘的新 seq
        written = []
        monkeypatch.setattr(shadow.tracker, 'write_payload', lambda path, payload: written.append(payload['marker']))
        shadow._flush_tracker_payload((2, {'marker': 'newer'}))
        shadow._flush_tracker_payload((1, {'marker': 'older'}))
        assert written == ['newer']
    finally:
        shadow.close()


def test_tracker_build_payload_isolates_mutable_containers():
    from ats.fusion.tracker import RaceTracker

    tracker = RaceTracker()
    tracker.update(
        '300806', ts=1_700_000_000.0, price=10.5, pct=3.2,
        tier=2, rar=60.0, patterns=['P1'], traps=['T1'], day='2026-11-30',
    )
    # 跨日归档生成 day_summaries
    st = tracker.update(
        '300806', ts=1_700_086_400.0, price=10.8, pct=2.8,
        tier=2, rar=65.0, patterns=['P2'], traps=['T2'], day='2026-12-01',
    )
    payload = tracker.build_payload(metadata={'day': '2026-12-01'})
    snap_st = payload['states'][0]

    # 模拟锁外写盘期间，另一线程原地修改 TrackState 的可变容器
    st.patterns_seen['P_NEW'] = 1
    st.traps_seen['T_NEW'] = 1
    st.day_summaries.append({'day': '2026-12-02', 'stage': '观察'})
    st.day_summaries[0]['stage'] = 'MUTATED'
    st.evidence.append({'kind': 'E_NEW', 'ts': 1_700_086_500.0})
    st.evidence[0]['kind'] = 'MUTATED'

    assert 'P_NEW' not in snap_st['patterns_seen']
    assert 'T_NEW' not in snap_st['traps_seen']
    assert len(snap_st['day_summaries']) == 1
    assert snap_st['day_summaries'][0]['stage'] != 'MUTATED'
    assert all(e['kind'] != 'E_NEW' and e['kind'] != 'MUTATED' for e in snap_st['evidence'])


def test_observation_probe_uses_change_pct_not_per1d():
    assert FusionShadow._extract_observation_probe({'percent': 1.5, 'change_pct': 3.0, 'per1d': 9.9})[0] == 1.5
    assert FusionShadow._extract_observation_probe({'change_pct': 2.4, 'per1d': 9.9})[0] == 2.4
    assert FusionShadow._extract_observation_probe({'percent': float('nan'), 'change_pct': 1.8, 'per1d': 9.9})[0] == 1.8
    assert FusionShadow._extract_observation_probe({'per1d': 9.9})[0] == 0.0


def test_strategy_observation_skip_does_not_block_follow_codes(monkeypatch):
    import threading
    from stock_live_strategy import StockLiveStrategy

    observed_sources = []

    class _DummyTracker:
        @staticmethod
        def states():
            return []

    class _DummyFusion:
        enabled = True
        _lock = threading.Lock()
        _counter_reclaim_first = {'300806': 1_700_000_000.0}
        tracker = _DummyTracker()

        @staticmethod
        def observation_codes(_day):
            return {'300806'}

        @staticmethod
        def should_skip_observation_enrich(code, _row, _now):
            return code == '300806'

        @staticmethod
        def observe(code, row, snap, decision, now=None, source='', name=''):
            observed_sources.append((code, source))
            return {'code': code, 'source': source}

    strat = StockLiveStrategy.__new__(StockLiveStrategy)
    strat._fusion_vanguard_ts = 0.0
    strat._fusion_shadow = _DummyFusion()
    strat._fusion_cross_map = {'300806': {'market_pct': 0.0, 'sector_resonance': 0.0, 'sector_pct': 0.0}}
    strat._fusion_enrich_snap = lambda code, snap, row, all_klines=None: {}
    strat.realtime_service = None

    df = pd.DataFrame(
        [{'trade': 10.5, 'price': 10.5, 'percent': 1.2, 'ratio': 1.0, 'name': '测试股', 'sig_start': 0}],
        index=['300806'],
    )
    now = time.mktime((2026, 12, 1, 10, 15, 0, 0, 0, -1))
    strat._fusion_scan_market_vanguards(df, [], {}, now)

    assert ('300806', 'strategy_observation') not in observed_sources
    assert ('300806', 'counter_reclaim') in observed_sources


def test_multiday_closed_defers_prune_when_busy_until_received():
    from types import SimpleNamespace
    from ats.ui.market_tide_dialog import MarketTideDialog

    pruned = []
    dummy_dialog = object()

    class _DummyAnim:
        @staticmethod
        def isActive():
            return False

    fake = SimpleNamespace(
        _multiday_dialog=dummy_dialog,
        _multiday_pending=('2026-11-28', 10, 'S'),
        _multiday_linked=True,
        _multiday_prefetched=('2026-11-28', ('2026-12-01',), None, ''),
        _multiday_prefetching=True,
        _multiday_alert_seen=set(),
        _pending_prune_day_models=False,
        _closing=False,
        busy=True,
        _job=object(),
        _active_read_revision=None,
        animation=_DummyAnim(),
        source=SimpleNamespace(prune_day_models=lambda: pruned.append('pruned')),
        _sync_play_button=lambda _v: None,
        _sync_dock_suppression=lambda: None,
        _draw=lambda: None,
        is_hidden_state=False,
        isVisible=lambda: False,
        _stock_catch_visible=lambda: False,
    )

    MarketTideDialog._multiday_closed(fake, dummy_dialog)
    assert pruned == []
    assert fake._pending_prune_day_models is True

    MarketTideDialog._received(fake, ('2026-11-28', ('2026-12-01',), None, ''))
    assert pruned == ['pruned']
    assert fake._pending_prune_day_models is False


def test_visible_heartbeat_reads_host_df_every_6s():
    import time
    from types import SimpleNamespace
    from ats.ui.market_tide_dialog import MarketTideDialog

    calls = []
    reads = []

    class _Timer:
        def interval(self):
            return 3000

        def setInterval(self, _v):
            pass

    fake = SimpleNamespace(
        _closing=False,
        busy=False,
        isVisible=lambda: True,
        is_hidden_state=False,
        _stock_catch_visible=lambda: False,
        _refresh_interval_ms=lambda: 3000,
        _docked_refresh_interval_ms=lambda: 45000,
        timer=_Timer(),
        _ipc_refresh_pending=False,
        day=SimpleNamespace(currentData=lambda: ''),
        _recover_stalled_quotes=lambda _d: None,
        _multiday_linked=False,
        _multiday_prefetched=None,
        _multiday_pending=None,
        _revision_provider=lambda: 42,
        _last_ingested_rev=42,
        frame={'latest': 10, 'auction_quote': (-1, 0), 'start': 0, 'day': '2026-12-03'},
        _last_heartbeat_ts=time.monotonic() - 7.0,
        _read_error='',
        _status=lambda: None,
        _update_stock_catch=lambda: None,
        _read_host_df=lambda: (reads.append('host_df') or 'SAFE_DF'),
        _start_read=lambda req_day, safe_df, need_snapshot, revision=None: calls.append((req_day, safe_df, revision)),
    )

    MarketTideDialog.refresh(fake)
    assert reads == ['host_df']
    assert calls == [('', 'SAFE_DF', 42)]
