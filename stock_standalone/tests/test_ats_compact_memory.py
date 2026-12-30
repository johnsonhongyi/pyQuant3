"""Focused lossless-memory and lazy cache regression checks."""
import pickle
import sys
import zlib

import pandas as pd

from ats.compact_cache import CompactBarRecords, read_cache_payload, write_cache_payload


def test_columnar_rows_are_lossless_and_legacy_pickle_compatible(tmp_path):
    rows = [dict(date='2026-09-30', time_only=f'{9+i//60:02}:{i%60:02}',
                 close=12.3456789012345, bar_vol=2**53 + i, active=True)
            for i in range(240)]
    rows[3]['optional'] = None
    compact = CompactBarRecords(rows)
    assert list(compact) == rows
    assert compact[-1] == rows[-1]
    assert compact[2:5] == rows[2:5]
    compact[0]['close'] = 0
    assert compact[0]['close'] == rows[0]['close']
    pd.testing.assert_frame_equal(pd.DataFrame(compact), pd.DataFrame(rows))
    restored = pickle.loads(pickle.dumps(compact))
    assert type(restored) is list and restored == rows
    assert compact.nbytes < sum(sys.getsizeof(row) for row in rows) / 3
    path = tmp_path / 'cache.z'
    with path.open('wb') as destination:
        write_cache_payload({'history': compact}, destination)
    assert read_cache_payload(path) == {'history': rows}
    assert pickle.loads(zlib.decompress(path.read_bytes())) == {'history': rows}
    with path.open('wb') as destination:
        write_cache_payload({'frame': pd.DataFrame(rows)}, destination)
    pd.testing.assert_frame_equal(read_cache_payload(path)['frame'], pd.DataFrame(rows))
    path.write_bytes(path.read_bytes()[:-2])
    import pytest
    with pytest.raises((EOFError, zlib.error)):
        read_cache_payload(path)


def test_default_singleton_never_decodes_unrequested_history(monkeypatch, tmp_path):
    from ats.tdx_realtime_fetcher import TDXGlobalCachePool
    monkeypatch.setattr(TDXGlobalCachePool, '_instance', None)
    monkeypatch.setattr(TDXGlobalCachePool, '_get_ramdisk_cache_path',
                        lambda self: str(tmp_path / 'shared.z'))
    calls = []
    monkeypatch.setattr(TDXGlobalCachePool, '_load_from_ramdisk',
                        lambda self, **kwargs: calls.append(kwargs) or True)
    pool = TDXGlobalCachePool.get_instance()
    pool._maybe_sync_from_ramdisk(force=True)
    assert calls == []
    pool._ensure_startup_code_loaded('600108')
    assert calls[-1]['codes'] == {'600108'}
    assert pool._startup_loaded_codes == {'600108'}


def test_legacy_reader_accepts_new_rows_without_ats_module(tmp_path):
    import subprocess
    rows = [{}, {'value': None}, {'value': 2**80, 'extra': '保留'},
            {'value': -0.0}, {'value': float('inf')}, {'value': float('nan')}]
    compact = CompactBarRecords(rows)
    restored = list(compact)
    assert [set(row) for row in restored] == [set(row) for row in rows]
    assert restored[2] == rows[2]
    import math
    assert math.copysign(1, restored[3]['value']) == -1
    assert math.isinf(restored[4]['value']) and math.isnan(restored[5]['value'])
    path = tmp_path / 'legacy.z'
    with path.open('wb') as destination:
        write_cache_payload({'records': compact}, destination)
    result = subprocess.run([sys.executable, '-I', '-c',
        "import pickle,zlib,sys; d=pickle.loads(zlib.decompress(open(sys.argv[1],'rb').read())); "
        "assert type(d['records']) is list; assert d['records'][2]['value']==2**80; "
        "assert not any(m=='ats' or m.startswith('ats.') for m in sys.modules)", str(path)],
        capture_output=True, text=True, timeout=10)
    assert result.returncode == 0, result.stderr


def test_direct_frame_preserves_types_missing_values_and_write_isolation(monkeypatch):
    import numpy as np
    cases = [[], [{}, {}], [{}, {'optional': None}],
             [{'value': None}, {}, {'value': 2**80}],
             [{'value': 2**63 + 1}, {'value': 2**63 + 2}],
             [{'value': -0.0}, {'value': float('inf')}, {'value': float('nan')}],
             [{'flag': True, 'mixed': '保留'}, {'flag': False, 'mixed': 3}],
             [{'date': '2026-09-30', 'close': 12.3456789012345, 'vol': 2**53 + i}
              for i in range(3)]]
    for rows in cases:
        compact = CompactBarRecords(rows)
        frame = compact.to_frame()
        pd.testing.assert_frame_equal(frame, pd.DataFrame(rows))
        mask = np.arange(len(rows)) % 2 == 0
        tail = [{'value': -1, 'new_field': None}]
        expected = [row for row, keep in zip(rows, mask) if keep] + tail
        pd.testing.assert_frame_equal(compact.to_frame(tail, mask), pd.DataFrame(expected))
        pd.testing.assert_frame_equal(
            compact.to_frame(tail, np.zeros(len(rows), dtype=bool)), pd.DataFrame(tail))
        if rows:
            tail = [dict(rows[-1])]
            pd.testing.assert_frame_equal(compact.to_frame(tail), pd.DataFrame(rows + tail))
    compact = CompactBarRecords(cases[-1])
    monkeypatch.setattr(CompactBarRecords, '__getitem__',
                        lambda *args: (_ for _ in ()).throw(AssertionError('row expansion')))
    frame = compact.to_frame()
    frame.loc[0, 'close'] = 0.0
    frame.loc[0, 'date'] = 'changed'
    fresh = compact.to_frame()
    assert fresh.loc[0, 'close'] == cases[-1][0]['close']
    assert fresh.loc[0, 'date'] == cases[-1][0]['date']
    tail = [dict(cases[-1][0])]
    pd.testing.assert_frame_equal(
        compact.to_frame(tail, np.ones(3, dtype=bool)), pd.DataFrame(cases[-1] + tail))


def test_wire_dict_roundtrip_and_stale_cache_eviction():
    from ats.tdx_realtime_fetcher import _prune_cache_mapping, _is_stale_cache_date, _decode_bar_records

    rows = [dict(date='2026-12-29', time_only=f'{9 + i // 60:02}:{i % 60:02}',
                 close=10.5 + i * 0.01, bar_vol=100.0 + i) for i in range(10)]
    compact = CompactBarRecords(rows)
    wire = compact.to_wire_dict()
    assert CompactBarRecords.is_wire_dict(wire)
    restored = _decode_bar_records(wire)
    assert isinstance(restored, CompactBarRecords)
    assert list(restored) == rows
    # Ensure legacy __reduce__ contract remains untouched
    assert type(pickle.loads(pickle.dumps(compact))) is list

    assert _is_stale_cache_date('2026-10-20', '2026-12-30', max_days=21) is True
    assert _is_stale_cache_date('2026-12-20', '2026-12-30', max_days=21) is False
    assert _is_stale_cache_date('', '2026-12-30', max_days=21) is False

    mapping = {
        'old_zombie': {'date': '2026-10-15', 'updated_at': 100.0},
        'recent_a': {'date': '2026-12-29', 'updated_at': 200.0},
        'recent_b': {'date': '2026-12-30', 'updated_at': 300.0},
        'recent_c': {'date': '2026-12-28', 'updated_at': 250.0},
    }
    pruned = _prune_cache_mapping(mapping, date_field='date', ref_date_str='2026-12-30', max_days=21, max_entries=2)
    assert list(pruned.keys()) == ['recent_b', 'recent_c']


def test_compact_emotion_history_ring_buffer_and_diffs():
    import time
    from realtime_data_service import IntradayEmotionTracker

    tracker = IntradayEmotionTracker()
    now = time.time()
    tracker.history.append((now - 600.0, {'000001': 40.0, '600519': 75.5}))
    tracker.history.append((now - 60.0, {'000001': 55.0, '600519': 80.0}))
    assert len(tracker.history) == 2
    assert bool(tracker.history) is True
    ts0, snap0 = tracker.history[0]
    assert abs(ts0 - (now - 600.0)) < 1e-3
    assert abs(snap0['000001'] - 40.0) < 1e-3
    tracker.scores = {'000001': 60.0, '600519': 70.5, '300750': 58.0}
    diffs = tracker.get_score_diffs(minutes=10)
    assert abs(diffs['000001'] - 20.0) < 1e-3
    assert abs(diffs['600519'] - (-5.0)) < 1e-3
    assert abs(diffs['300750'] - 8.0) < 1e-3  # default 50.0 baseline
    tracker.clear()
    assert len(tracker.history) == 0


def test_hot_pool_compact_cold_history_keeps_today_intact():
    from ats.fusion.hot_pool import HotPoolState

    state = HotPoolState()
    state.current_trade_date = '2026-12-30'
    state.observation_history = {
        '000001': [
            {
                'trade_date': f'2026-12-{10 + i:02d}',
                'stage': 'NONE',
                'qualified': False,
                'supported_buckets': [1, 2, 3, 4],
                'supported_bars': 2,
                'changes': [{'ts': float(j), 'stage': 'NONE', 'score': 40.0} for j in range(12)],
                'strength': {'stage': 'NONE', 'score': 40.0, 'daily_turnover': {'x': 1}, 'local_turnover': {'y': 2}},
            }
            for i in range(8)
        ] + [
            {
                'trade_date': '2026-12-30',
                'stage': 'RECLAIM',
                'qualified': True,
                'supported_buckets': [99, 100],
                'supported_bars': 2,
                'strength': {'stage': 'RECLAIM', 'score': 70.0, 'daily_turnover': {'x': 9}},
            }
        ]
    }
    compacted = state.compact_cold_history(current_trade_date='2026-12-30', keep_none_days=5)
    assert compacted >= 8
    rows = state.observation_history['000001']
    closed_row = rows[0]
    today_row = rows[-1]
    assert 'supported_buckets' not in closed_row
    assert closed_row['supported_bars'] == 4
    assert 'daily_turnover' not in closed_row['strength']
    assert 'local_turnover' not in closed_row['strength']
    assert len(closed_row['changes']) == 8
    # Today's mutable row must stay untouched
    assert today_row['supported_buckets'] == [99, 100]
    assert today_row['strength']['daily_turnover'] == {'x': 9}


def test_live_water_history_stock_frame_copy_without_lease():
    import numpy as np
    from ats.ui.market_tide_multiday import _stock_frame_history, STOCK_TRACK_KEYS

    sentinel = object()
    arrays = {k: np.arange(10, dtype=np.float32) for k in STOCK_TRACK_KEYS}
    frame = dict(arrays)
    frame['latest'] = 4
    frame['codes'] = ['000001']
    frame['_lease'] = sentinel

    codes, out_arrays, lease = _stock_frame_history(frame)
    assert lease is None
    assert codes == ('000001',)
    first_key = next(iter(out_arrays))
    arrays[first_key][0] = 999.0
    assert float(out_arrays[first_key][0]) == 0.0
    assert out_arrays[first_key].flags.writeable is False


def test_clear_loaded_heavy_caches_clears_minute_ohlc_and_skip_working_set_trim(monkeypatch):
    import sys_utils
    from ats import market_regime_and_trap_evaluator as mr

    mr._MINUTE_OHLC_MEM_CACHE['dummy'] = ((1.0, 2), ([], {}))
    details = sys_utils.clear_loaded_heavy_caches(
        include_sina=False, include_tdx_static=False, include_codec=False, include_hot_pool=False
    )
    assert details.get('minute_ohlc', 0) >= 1
    assert 'dummy' not in mr._MINUTE_OHLC_MEM_CACHE

    res = sys_utils.trim_process_working_set(collect_gc=True, tag='UT-NoTrim', trim_working_set=False)
    assert res['trimmed'] is False


def test_kernel_indicator_cache_prunes_stale_days_and_caps_size():
    from trading_kernel.kernel_service import TradingKernelService

    svc = TradingKernelService.__new__(TradingKernelService)
    svc._indicator_cache = {
        ('000001', '2026-12-28'): {'ma5d': 10.0},
        ('000002', '2026-12-29'): {'ma5d': 11.0},
        ('000003', '2026-12-30'): {'ma5d': 12.0},
        ('000004', '2026-12-30'): {'ma5d': 13.0},
        ('000005', '2026-12-30'): {'ma5d': 14.0},
    }
    removed = svc._prune_indicator_cache('2026-12-30', max_size=2)
    assert removed == 3
    assert set(svc._indicator_cache.keys()) == {('000004', '2026-12-30'), ('000005', '2026-12-30')}


def test_mp_init_utils_standalone_zero_heavy_imports():
    import subprocess
    code = (
        "import sys; sys.path.insert(0, r'd:\\MacTools\\WorkFile\\WorkSpace\\pyQuant3\\stock_standalone'); "
        "import mp_init_utils; assert callable(mp_init_utils.init_manager_process); "
        "heavy = [m for m in ('pandas','numpy','PyQt6','tkinter','tables') if m in sys.modules]; "
        "assert not heavy, heavy"
    )
    res = subprocess.run([sys.executable, '-c', code], capture_output=True, text=True, timeout=15)
    assert res.returncode == 0, res.stderr


def test_set_window_opacity_safe_skips_redundant_opaque_call():
    from tk_gui_modules.window_opacity import set_window_opacity_safe

    class _DummyWin:
        def __init__(self, op):
            self._op = op
            self.calls = []
        def windowOpacity(self):
            return self._op
        def setWindowOpacity(self, v):
            self.calls.append(v)
            self._op = v
        def testAttribute(self, _attr):
            return False

    w = _DummyWin(1.0)
    assert set_window_opacity_safe(w, 1.0) is True
    assert w.calls == []
    assert set_window_opacity_safe(w, 0.35) is True
    assert w.calls == [0.35]
    assert set_window_opacity_safe(w, 0.35) is True
    assert w.calls == [0.35]
    assert set_window_opacity_safe(w, 1.0) is True
    assert w.calls == [0.35, 1.0]


def test_compact_tick_klines_lossless_and_ring_eviction():
    from bidding_momentum_detector import TickSeries

    ts = TickSeries('000001', max_len=3)
    ts.push_kline({'time': 1.0, 'close': 10.0, 'volume': 100.0, 'amount': 1000.0, 'datetime': '09:31'})
    ts.push_kline({'time': 2.0, 'close': 11.0, 'volume': 200.0, 'amount': 2200.0})
    ts.push_kline({'time': 3.0, 'close': 12.0, 'volume': 300.0, 'amount': 3600.0})
    assert len(ts.klines) == 3
    assert abs(ts.vwap - (6800.0 / 600.0)) < 1e-4
    # Push 4th bar -> evicts bar 1 (vol=100, amt=1000)
    ts.push_kline({'time': 4.0, 'close': 13.0, 'volume': 400.0, 'amount': 5200.0})
    assert len(ts.klines) == 3
    assert abs(ts.vwap - ((2200.0 + 3600.0 + 5200.0) / 900.0)) < 1e-4
    items = list(ts.klines)
    assert [i['close'] for i in items] == [11.0, 12.0, 13.0]
    assert ts.klines[-1].get('close') == 13.0
    assert ts.klines[0].get('time') == 2.0
    ts.klines.clear()
    assert len(ts.klines) == 0
    assert bool(ts.klines) is False


def test_exhaustion_and_uptrend_slot_cache_caps_aligned_entries():
    import numpy as np
    from ats.fusion.tide_exhaustion_sprint import ExhaustionMatrix
    from ats.fusion.tide_main_uptrend import MainUptrendMatrix, STAGE_NONE

    base_codes = ('000001', '000002', '000003', '000004')
    z = np.ones(4, dtype=np.float32)
    b = np.zeros(4, dtype=bool)
    ex = ExhaustionMatrix(
        day='2026-12-30', codes=base_codes,
        prev_close=z, prev_high=z, prev_low=z,
        vwap_3d=z, vwap_5d=z, vwap_10d=z, vwap_20d=z,
        ret5d=z, vol_shrink=z, body_shrink=z,
        exhaustion_score=z, exhaustion_ok=b,
    )
    ex.aligned_to(('000001', '000002'))
    ex.aligned_to(('000002', '000003'))
    ex.aligned_to(('000003', '000004'))
    ex_aligned = [k for k in ex._slot_cache if isinstance(k, tuple) and k and k[0] == 'aligned']
    assert len(ex_aligned) <= 2

    u8 = np.zeros(4, dtype=np.uint8)
    i16 = np.zeros(4, dtype=np.int16)
    up = MainUptrendMatrix(
        day='2026-12-30', codes=base_codes,
        prev_close=z, prev_high=z, prev_low=z,
        ma5=z, ma10=z, ma20=z, ma60=z,
        ma20_slope5=z, ma20_slope10=z, ma_spread_pct=z,
        above_ma20_10d=u8, low60=z, low20=z, low10=z,
        high20_prev=z, high60=z, days_from_low60=i16,
        ret_from_low60=z, ret20=z, trend_r2_20=z,
        vol_expand_ratio=z, higher_low_ok=b,
        daily_stage=np.full(4, STAGE_NONE, dtype=np.uint8), daily_score=z,
    )
    up.aligned_to(('000001', '000002'))
    up.aligned_to(('000002', '000003'))
    up.aligned_to(('000003', '000004'))
    up_aligned = [k for k in up._slot_cache if isinstance(k, tuple) and k and k[0] == 'aligned']
    assert len(up_aligned) <= 2


def test_compact_observation_history_lossless_and_mutable_hot_tier():
    from ats.fusion.hot_pool_history_store import CompactObservationHistory
    from ats.snapshot_codec import _FrozenSnapshot, thaw

    raw = {
        '000001': [
            {
                'trade_date': '2026-12-28',
                'first_ts': 1700000000.0,
                'last_ts': 1700003600.0,
                'first_qualified_ts': 0.0,
                'supported_bars': 12,
                'peak_score': 65.5,
                'last_price': 10.25,
                'score': 60.0,
                'stage': 'RECLAIM',
                'source': 'live_snapshot',
                'qualified': True,
                'open_low_intraday_confirmed': True,
                'open_low_latest_held': False,
                'open_low_verified': True,
                'open_low_proxy': False,
                'open_low_close_held': None,
                'open_low_close_ts': 0.0,
                'sources': ['live_snapshot'],
                'open_low_by_quality': {'verified:v2:["live"]': {'confirmed': True, 'close_held': None, 'close_ts': 0.0}},
                'changes': [{'ts': 1700000000.0, 'stage': 'RECLAIM', 'score': 60.0}],
                'strength': {'stage': 'RECLAIM', 'score': 60.0, 'qualified': True, 'reason': 'qualified', 'cost_aligned': True},
            }
        ],
        '000002': [
            {
                'trade_date': '2026-12-30',
                'first_ts': 1700100000.0,
                'last_ts': 1700100060.0,
                'stage': 'NONE',
                'qualified': False,
                'open_low_close_held': False,
            }
        ],
    }
    coh = CompactObservationHistory.from_dict(raw, current_trade_date='2026-12-30')
    assert coh.cold_code_count == 1
    assert coh.hot_code_count == 1
    # Read-only lookup must NOT promote cold stock into _hot
    r1 = coh.get('000001')
    assert coh.cold_code_count == 1
    assert r1[0]['open_low_close_held'] is None
    assert r1[0]['qualified'] is True
    assert r1[0]['strength']['reason'] == 'qualified'
    assert r1[0]['changes'] == raw['000001'][0]['changes']
    assert coh == raw
    # Frozen snapshot roundtrip reusing cold marshal bytes
    snap1 = _FrozenSnapshot({'observation_history': coh, 'last_valid_ts': 1.0})
    snap2 = _FrozenSnapshot({'observation_history': coh, 'last_valid_ts': 2.0})
    assert snap1.history['000001'].digest == snap2.history['000001'].digest
    assert snap1.history['000001'].data is snap2.history['000001'].data
    thawed = thaw(snap1, 'marshal-history-v1')
    assert thawed['observation_history']['000001'][0]['stage'] == 'RECLAIM'
    # setdefault promotes cold stock for in-place mutation
    mut = coh.setdefault('000001', [])
    mut.append({'trade_date': '2026-12-30', 'stage': 'BREAKOUT'})
    assert coh.hot_code_count == 2
    assert len(coh['000001']) == 2


def test_downcast_df_float64_safe_preserves_timestamps_and_large_values():
    import numpy as np
    from data_utils import downcast_df_float64_safe

    df = pd.DataFrame({
        'close': np.array([10.5, 11.2], dtype=np.float64),
        'ma5d': np.array([10.1, 10.8], dtype=np.float64),
        'amount': np.array([1e8, 2e8], dtype=np.float64),
        'vol': np.array([50000.0, 60000.0], dtype=np.float64),
        'big_metric': np.array([2e6, 3e6], dtype=np.float64),
        'ticktime_num': np.array([1.7e9, 1.7e9 + 60], dtype=np.float64),
    })
    df.attrs['quote_batch_id'] = ('s1', 1, 2, 3)
    out = downcast_df_float64_safe(df)
    assert out['close'].dtype == np.float32
    assert out['ma5d'].dtype == np.float32
    assert out['amount'].dtype == np.float64
    assert out['vol'].dtype == np.float64
    assert out['big_metric'].dtype == np.float64
    assert out['ticktime_num'].dtype == np.float64
    assert out.attrs.get('quote_batch_id') == ('s1', 1, 2, 3)


def test_hotkey_subprocess_process_lifecycle_and_early_route():
    from mp_init_utils import HotkeySubprocessProcess, build_hotkey_rotator_cmd

    cmd = build_hotkey_rotator_cmd('INFO')
    assert '--hotkey-rotator' in cmd
    assert 'INFO' in cmd

    proc = HotkeySubprocessProcess(level_val='WARN')
    assert proc.pid is None
    assert proc.is_alive() is False


def test_tide_source_live_frames_by_day_evicts_old_days():
    from ats.fusion.market_tide import TideSource

    src = TideSource(max_cached_days=2)
    df = pd.DataFrame({'ticktime': ['2026-12-28 09:31:00'], 'close': [10.0]}, index=['000001'])
    for d in ('2026-12-25', '2026-12-26', '2026-12-27', '2026-12-28'):
        src._remember_live_frame(d, df, 1.0)
    assert sorted(src._live_frames_by_day.keys()) == ['2026-12-27', '2026-12-28']
