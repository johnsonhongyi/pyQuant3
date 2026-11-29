import hashlib
import gzip
import json
import os
import struct
import time
from datetime import datetime, timedelta

import pytest

from ats.fusion.market_tide import TideDay, TideSource
from ats.fusion.replay import day_bounds
import numpy as np
from ats.fusion.tdx_sector_roster import _write_snapshot, apply_local_names, download_roster, load_prior_roster


@pytest.fixture(autouse=True)
def _small_coverage_threshold(monkeypatch):
    import ats.fusion.tdx_sector_roster as module
    monkeypatch.setattr(module, '_MIN_GROUPS', 50)
    monkeypatch.setattr(module, '_MIN_EQUITIES', 1000)


def _block(name, codes):
    title = name.encode('gbk').ljust(9, b'\0')
    stocks = b''.join(code.encode('ascii').ljust(7, b'\0') for code in codes)
    return title + struct.pack('<HH', len(codes), 0) + stocks.ljust(2800, b'\0')


def _server_data():
    chunks = []
    for group in range(51):
        codes = [f'{300000 + group * 20 + i:06d}' for i in range(20)]
        chunks.append(_block(f'板{group:02d}', codes))
    chunks.append(_block('封顶', [f'{300000 + i:06d}' for i in range(400)]))
    return b'\0' * 384 + struct.pack('<H', len(chunks)) + b''.join(chunks)


class _API:
    def __init__(self, data, bad_chunk=False):
        self.data = data
        self.bad_chunk = bad_chunk

    def get_block_info_meta(self, _name):
        return {'size': len(self.data), 'hash_value': hashlib.md5(self.data).hexdigest().encode('ascii')}

    def get_block_info(self, _name, offset, size):
        chunk = self.data[offset:offset + size]
        return chunk[:-1] if self.bad_chunk else chunk


def test_tdx_download_detects_capped_and_rejects_partial():
    payload = download_roster(_API(_server_data()))
    assert len(payload['groups']) == 51
    assert payload['capped'] == ['封顶']
    assert '封顶' not in payload['groups']
    with pytest.raises(ValueError, match='分片'):
        download_roster(_API(_server_data(), bad_chunk=True))
    api = _API(_server_data())
    original = api.get_block_info
    api.get_block_info = lambda name, offset, size: (bytes([original(name, offset, size)[0] ^ 1]) + original(name, offset, size)[1:]) if offset == 0 else original(name, offset, size)
    with pytest.raises(ValueError, match='摘要'):
        download_roster(api)


def test_tdx_full_names_require_recent_unambiguous_mapping(tmp_path):
    data = download_roster(_API(_server_data()))
    cfg = tmp_path / 'tdxzs3.cfg'
    cfg.write_bytes(('板块全称|880001|4|2|0|板00\n封顶概念|880002|4|2|0|封顶\n').encode('gbk'))
    earlier = time.time() - 5
    os.utime(cfg, (earlier, earlier))
    renamed = apply_local_names(data, cfg, datetime.now())
    assert '板块全称' in renamed['groups'] and '板00' not in renamed['groups']
    assert renamed['capped'] == ['封顶概念']
    cfg.write_bytes(('相同名称|880001|4|2|0|板00\n相同名称|880002|4|2|0|板01\n').encode('gbk'))
    os.utime(cfg, (earlier, earlier))
    conflict = apply_local_names(data, cfg, datetime.now())
    assert '板00' in conflict['groups'] and '板01' in conflict['groups']
    older = time.time() - 30 * 86400
    os.utime(cfg, (older, older))
    stale = apply_local_names(data, cfg, datetime.now())
    assert '板00' in stale['groups'] and '过期' in stale['name_source']


def test_tdx_snapshot_is_prior_only_and_stale_or_corrupt_falls_back(tmp_path):
    payload = download_roster(_API(_server_data()))
    _write_snapshot(tmp_path, payload, datetime(2026, 11, 27, 15, 30))
    assert load_prior_roster(tmp_path, '2026-11-27') is None
    prior = load_prior_roster(tmp_path, '2026-11-30')
    assert prior['captured_at'] == '2026-11-27T15:30:00'
    assert load_prior_roster(tmp_path, '2026-12-07') is None
    path = tmp_path / 'snapshots' / 'tdx_sector_rosters' / 'tdx_concept_20261127.json'
    edited = json.loads(path.read_text(encoding='utf-8'))
    edited['groups']['板00'][0] = '300999'
    path.write_text(json.dumps(edited, ensure_ascii=False), encoding='utf-8')
    assert load_prior_roster(tmp_path, '2026-11-30') is None
    path.write_text('{broken', encoding='utf-8')
    assert load_prior_roster(tmp_path, '2026-11-30') is None


def test_daily_refresh_reuses_existing_snapshot_without_network(tmp_path, monkeypatch):
    import ats.fusion.tdx_sector_roster as module
    _write_snapshot(tmp_path, download_roster(_API(_server_data())), datetime.now())
    calls = []
    monkeypatch.setattr(module, '_fetch_once', lambda _root: calls.append(True))
    module.schedule_refresh(tmp_path)
    deadline = time.monotonic() + 3.0
    while time.monotonic() < deadline:
        with module._LOCK:
            if not module._WORKERS[str(tmp_path)]['busy']:
                break
        time.sleep(0.01)
    else:
        pytest.fail('后台检查未完成')
    assert not calls
    module.schedule_refresh(tmp_path)
    assert not calls


def test_refresh_failure_preserves_previous_roster_and_cooldown(tmp_path, monkeypatch):
    import ats.fusion.tdx_sector_roster as module
    captured = datetime.now() - timedelta(days=1)
    _write_snapshot(tmp_path, download_roster(_API(_server_data())), captured)
    calls = []

    def fail(_root):
        calls.append(True)
        raise ConnectionError('模拟断线')

    monkeypatch.setattr(module, '_fetch_once', fail)
    module.schedule_refresh(tmp_path)
    deadline = time.monotonic() + 3.0
    while time.monotonic() < deadline:
        with module._LOCK:
            if not module._WORKERS[str(tmp_path)]['busy']:
                break
        time.sleep(0.01)
    else:
        pytest.fail('后台更新未结束')
    assert calls == [True]
    assert load_prior_roster(tmp_path, datetime.now().date().isoformat()) is not None
    module.schedule_refresh(tmp_path)
    assert calls == [True]


def test_tdx_exact_board_wins_but_capped_board_keeps_labeled_fallback():
    members = {f'{300000 + i:06d}': (str(i), '板00;封顶') for i in range(25)}
    payload = download_roster(_API(_server_data()))
    payload['captured_at'] = '2026-11-27T15:30:00'
    td = TideDay('2026-11-30', members, '2026-11-27', tdx_roster=payload)
    board = td.sectors.index('板00')
    capped = td.sectors.index('封顶')
    assert len(td.groups[board]) == 20
    assert len(td.groups[capped]) == 25
    assert '通达信' in td.sector_sources[board]
    assert '竞价快照' in td.sector_sources[capped]
    assert '封顶' in td.tdx_capped


def test_same_quotes_only_changed_board_membership_changes_aggregate():
    from ats.fusion.market_tide import MINUTES
    members = {f'{300000 + i:06d}': (str(i), '板00;封顶') for i in range(25)}
    payload = download_roster(_API(_server_data()))
    payload['captured_at'] = '2026-11-27T15:30:00'
    old = TideDay('2026-11-30', members, '2026-11-27')
    new = TideDay('2026-11-30', members, '2026-11-27', tdx_roster=payload)
    ids = np.arange(25)
    for model in (old, new):
        model.prev_close[:] = 10.0
        for slot in (10, 15, 20):
            model.insert(ids, np.full(25, int(MINUTES[slot]) * 60 + 59), 10.0 + ids * 0.05)
        model.calculate()
    assert np.array_equal(old.raw, new.raw, equal_nan=True)
    assert np.isclose(old.day_pct[20, old.sectors.index('封顶')], new.day_pct[20, new.sectors.index('封顶')])
    assert new.day_pct[20, new.sectors.index('板00')] < old.day_pct[20, old.sectors.index('板00')]


def test_source_uses_prior_tdx_only_and_freezes_membership_intraday(tmp_path, monkeypatch):
    import ats.fusion.tdx_sector_roster as module
    monkeypatch.setattr(module, 'schedule_refresh', lambda _root: None)
    payload = download_roster(_API(_server_data()))
    _write_snapshot(tmp_path, payload, datetime(2026, 11, 26, 15, 30))
    snap_dir = tmp_path / 'snapshots'
    codes = [f'{300000 + i:06d}' for i in range(25)]
    bidding = {'data_date': '2026-11-26', 'meta_cols': {'code': codes, 'n': codes,
               'c': ['板00;封顶'] * len(codes)}}
    (snap_dir / 'bidding_20261126.json.gz').write_bytes(gzip.compress(json.dumps(bidding, ensure_ascii=False).encode('utf-8')))
    start, _ = day_bounds('2026-11-27')
    dtype = [('time', 'i8'), ('close', 'f8'), ('volume', 'f8')]
    bars = np.array([(start + minute * 60, 10.0 + minute / 1000, 1000.0)
                     for minute in (570, 573, 576, 579)], dtype=dtype)
    cache = {code: bars for code in codes}
    source = TideSource(root=tmp_path, memory_cache_provider=lambda: cache,
                        include_industry=False, include_signals=False, enable_tdx=True)
    _, snapshot = source.refresh('2026-11-27', now_ts=start + 36000)
    model = source.model
    assert snapshot['tdx_captured_at'] == '2026-11-26T15:30:00'
    assert len(model.groups[model.sectors.index('板00')]) == 20
    assert len(model.groups[model.sectors.index('封顶')]) == 25
    before = model.raw.copy()
    _write_snapshot(tmp_path, payload, datetime(2026, 11, 27, 10, 30))
    source.refresh('2026-11-27', now_ts=start + 39600)
    assert source.model is model
    assert np.array_equal(before, model.raw, equal_nan=True)
    assert model.tdx_captured_at == '2026-11-26T15:30:00'
