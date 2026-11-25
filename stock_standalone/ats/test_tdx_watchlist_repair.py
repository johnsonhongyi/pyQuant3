import os
import time
from datetime import date

import pandas as pd
import pytest

from ats.bse_2025_legacy_codes import BSE_2025_SWITCHED
from ats.tdx_watchlist_repair import (commit_block_plan, plan_block_change, repair_block_file,
                                      verified_delisted_candidates)


def test_official_mapping_and_repair_preserve_unrelated_records():
    assert len(BSE_2025_SWITCHED) == len(set(BSE_2025_SWITCHED.values())) == 248
    assert BSE_2025_SWITCHED['837174'] == '920274'
    assert BSE_2025_SWITCHED['835174'] == '920174'
    raw = (b'\xef\xbb\xbf1600000\r\n2837174\r\n2835174\r\n2837174\r\n'
           b'1600260\r\n1510000\r\n1999999\r\n12#CNY0\r\n1920274\r\n')
    plan = plan_block_change(raw, safe_delisted={'600260'}, today=date(2026, 11, 24))
    assert plan.after == (b'\xef\xbb\xbf1600000\r\n2920274\r\n2920174\r\n'
                          b'1510000\r\n1999999\r\n12#CNY0\r\n1920274\r\n')
    assert plan_block_change(plan.after, safe_delisted={'600260'}).after == plan.after
    assert ('摘牌', '600260', '') in plan.changes


def test_old_bse_code_not_readded_when_new_code_exists_or_has_delisted():
    raw = b'2837174\n2920274\n2835305\n'
    plan = plan_block_change(raw)
    assert plan.after == b'2920274\n2835305\n'
    assert plan_block_change(raw, safe_delisted={'920305'}, today=date(2026, 11, 24)).after == b'2920274\n'


def test_manual_removal_only_touches_the_selected_security_and_market():
    raw = b'1600000\r\n0000001\r\n1600000\r\n2837174\r\n0600000\r\n12#CNY0\r\n'
    plan = plan_block_change(raw, remove_code='600000')
    assert plan.after == b'0000001\r\n2837174\r\n0600000\r\n12#CNY0\r\n'
    assert len(plan.changes) == 2
    with pytest.raises(ValueError):
        plan_block_change(raw, remove_code='600000;')
    with pytest.raises(UnicodeError):
        plan_block_change(b'\xff\xfe')


def test_index_removal_does_not_delete_same_numbered_stock():
    raw = b'1999999\r\n1000001\r\n0000001\r\n000001\r\n'
    assert plan_block_change(raw, remove_code='1000001').after == b'0000001\r\n000001\r\n'


def test_explicit_skipped_record_removal_preserves_other_raw_entries():
    raw = b'\xef\xbb\xbf1600000\r\n12#CNY0\r\n27#HSI\r\n12#CNY01\r\n'
    plan = plan_block_change(raw, remove_raw='12#CNY0')
    assert plan.after == b'\xef\xbb\xbf1600000\r\n27#HSI\r\n12#CNY01\r\n'
    with pytest.raises(ValueError):
        plan_block_change(raw, remove_raw='12#CNY0\n27#HSI')


def test_delisted_cleanup_requires_fresh_complete_ipc_and_valid_tdx():
    codes = ['600260', '600000', '000004']
    frame = pd.DataFrame({'code': ['600000', '000004'] + [f'{i:06}' for i in range(1000, 2000)],
                          'close': 10}).set_index('code')
    good = [{'code': '600000', 'price': 10}]
    assert verified_delisted_candidates(codes, frame, time.monotonic(), good) == {'600260'}
    assert not verified_delisted_candidates(codes, frame.iloc[:10], time.monotonic(), good)
    assert not verified_delisted_candidates(codes, frame, time.monotonic() - 601, good)
    assert not verified_delisted_candidates(codes, frame, time.monotonic(), [])
    assert not verified_delisted_candidates(codes, frame, time.monotonic(), [{'code': '600000', 'price': 0}])
    assert not verified_delisted_candidates(codes, frame, time.monotonic(),
                                             good + [{'code': '600260', 'price': 0}])
    assert not verified_delisted_candidates(codes, frame, time.monotonic(), good, expected_day='2026-11-24')


def test_exchange_snapshot_update_keeps_verified_data_when_one_market_fails(monkeypatch):
    from ats import tdx_delisted_source as source

    saved = {'600260': '20230215'}
    monkeypatch.setattr(source, 'DELISTED_SNAPSHOT', saved)
    monkeypatch.setattr(source, '_fetch_sh', lambda session: {'600260': '20230215', '600001': '20091229'})
    def failed(_session):
        raise OSError('offline')
    monkeypatch.setattr(source, '_fetch_sz', failed)
    assert source.refresh_exchange_delisted(object()) == (1, ('深交所',))
    assert saved == {'600260': '20230215', '600001': '20091229'}


def test_exchange_sh_rejects_incomplete_page():
    from ats.tdx_delisted_source import _fetch_sh

    rows = [{'A_STOCK_CODE': f'6{i:05}', 'DELIST_DATE': '20230215'} for i in range(100)]
    class Response:
        def __init__(self, total):
            self.total = total
        def raise_for_status(self):
            pass
        def json(self):
            return {'pageHelp': {'total': self.total}, 'result': rows}
    class Session:
        def __init__(self, total):
            self.total = total
        def get(self, *args, **kwargs):
            return Response(self.total)
    assert len(_fetch_sh(Session(100))) == 100
    with pytest.raises(ValueError, match='不完整'):
        _fetch_sh(Session(101))


@pytest.mark.skipif(os.name != 'nt', reason='Windows block locking')
def test_commit_creates_exact_backup_and_is_idempotent(tmp_path):
    path = tmp_path / '090.blk'
    original = b'1600000\r\n2837174\r\n12#CNY0\r\n'
    path.write_bytes(original)
    plan, backup = repair_block_file(path)
    assert path.read_bytes() == b'1600000\r\n2920274\r\n12#CNY0\r\n'
    assert open(backup, 'rb').read() == original
    assert len(plan.changes) == 1
    assert repair_block_file(path)[1] is None
    assert not list(tmp_path.glob('.tdx-watchlist-*.tmp'))


@pytest.mark.skipif(os.name != 'nt', reason='Windows block locking')
def test_commit_rejects_changed_file_and_an_existing_writer(tmp_path):
    import win32con
    import win32file

    path = tmp_path / '090.blk'
    path.write_bytes(b'2837174\r\n')
    plan = plan_block_change(path.read_bytes())
    path.write_bytes(b'2837174\r\n1600000\r\n')
    with pytest.raises(RuntimeError, match='修改'):
        commit_block_plan(path, plan)
    assert path.read_bytes() == b'2837174\r\n1600000\r\n'
    assert not list(tmp_path.glob('*.codex-backup-*'))
    handle = win32file.CreateFile(str(path), win32con.GENERIC_WRITE,
                                  win32con.FILE_SHARE_READ | win32con.FILE_SHARE_WRITE,
                                  None, win32con.OPEN_EXISTING, 0, None)
    try:
        with pytest.raises(Exception):
            repair_block_file(path)
    finally:
        handle.Close()
    assert path.read_bytes() == b'2837174\r\n1600000\r\n'


@pytest.mark.skipif(os.name != 'nt', reason='Windows block locking')
def test_commit_rejects_replaced_file_even_when_its_bytes_match(tmp_path, monkeypatch):
    from pathlib import Path
    from ats import tdx_watchlist_repair as repair

    path = tmp_path / '090.blk'
    data = b'2837174\r\n'
    path.write_bytes(data)
    plan = plan_block_change(data)
    replacement = tmp_path / 'other.tmp'
    replacement.write_bytes(data)
    read_bytes = Path.read_bytes
    swapped = []
    def swap_after_lock(current):
        if current == path and not swapped:
            repair._replace_locked_windows(str(replacement), str(path))
            swapped.append(True)
        return read_bytes(current)
    monkeypatch.setattr(Path, 'read_bytes', swap_after_lock)
    with pytest.raises(RuntimeError, match='修改'):
        commit_block_plan(path, plan)
    assert swapped and read_bytes(path) == data
    assert not list(tmp_path.glob('*.codex-backup-*'))
