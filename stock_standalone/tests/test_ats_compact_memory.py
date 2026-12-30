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
