from datetime import datetime, timedelta

import pandas as pd
import pytest

from ats.tdx_realtime_fetcher import SourceTimedQuote
from ats.tdx_watchlist_monitor import (
    _tdx_quote_time,
    evaluate_watchlist,
    live_watchlist,
    merge_reference_quotes,
    merge_tdx_quote_snapshots,
)


@pytest.mark.parametrize(('raw', 'formatted', 'expected'), [
    (15154101, '15:15:24.606', (15, 15, 24, 606000)),
    (14950964, '14:57:03.470', (14, 57, 3, 470000)),
    (152997967, '152:59:52.681', (15, 29, 58, 780200)),
    (135051452, '135:05:08.712', (13, 50, 30, 871200)),
])
def test_pytdx_clock_formats(raw, formatted, expected):
    now = datetime(2026, 11, 24, 17)
    quote = SourceTimedQuote({'servertime': formatted, 'reversed_bytes0': raw},
                             now.timestamp(), now.timestamp())
    tick = _tdx_quote_time(quote, now)
    assert (tick.hour, tick.minute, tick.second, tick.microsecond) == expected


def _ipc_frame(now):
    return pd.DataFrame([dict(code='600000', name='测试', dt=now.date().isoformat(),
                              ticktime=now.isoformat(), open=10, low=9, high=11,
                              trade=10.1, last_close=10, nclose=10.4, DFF=2.3,
                              vol=100, volume=100, amount=1000)]).set_index('code')


def _quote(now, **updates):
    values = dict(code='600000', open=10, low=9, high=11, price=10.8,
                  last_close=10, vol=200, amount=2200)
    values.update(updates)
    return SourceTimedQuote(values, now.timestamp(), now.timestamp())


def test_after_close_uses_tdx_and_same_day_ipc_even_when_local_daily_exists():
    now = datetime(2026, 11, 24, 17)
    frame = _ipc_frame(datetime(2026, 11, 24, 15))
    rows = [dict(code='600000', name='测试', source='本地日线', trade_date='2026-11-24',
                 freshness='参考', open=10, low=9, high=11, price=10.2)]
    quote = _quote(now, servertime='15:29:10.326', reversed_bytes0=15291721)
    merged = merge_reference_quotes(rows, [quote], now, frame=frame)[0]
    assert merged['source_display'] == 'TDX+IPC参考'
    assert merged['trade_date'] == '2026-11-24' and merged['freshness'] == '参考'
    assert merged['ticktime'] == '2026-11-24 15:29:10.326000'
    assert (merged['price'], merged['nclose'], merged['DFF']) == (10.8, 10.4, 2.3)
    assert (merged['vol'], merged['volume'], merged['amount']) == (200, 200, 2200)


def test_time_only_tdx_does_not_inherit_an_old_ipc_date():
    now = datetime(2026, 11, 24, 17)
    frame = _ipc_frame(now - timedelta(days=1))
    row = dict(frame.iloc[0], code='600000', source='IPC参考', freshness='参考',
               trade_date='2026-11-23', price=10.1)
    quote = _quote(now, servertime='15:29:10.326', reversed_bytes0=15291721)
    merged = merge_reference_quotes([row], [quote], now, frame=frame)[0]
    assert merged['trade_date'] == '2026-11-23'
    assert merged['source'] == 'IPC参考' and merged['price'] == 10.1


def test_reference_fusion_accepts_same_day_ipc_indicators_without_ipc_prices():
    now = datetime(2026, 11, 24, 17)
    frame = pd.DataFrame([dict(code='600000', dt='2026-11-24', ticktime='15:00:00',
                               nclose=10.4, DFF=2.3)]).set_index('code')
    row = dict(code='600000', freshness='待行情')
    quote = _quote(now, servertime='15:29:10.326', reversed_bytes0=15291721)
    merged = merge_reference_quotes([row], [quote], now, frame=frame)[0]
    assert merged['source_display'] == 'TDX+IPC参考'
    assert (merged['price'], merged['nclose'], merged['DFF']) == (10.8, 10.4, 2.3)


def test_previous_day_tdx_source_timestamp_does_not_override_today_ipc():
    now = datetime(2026, 11, 24, 17)
    frame = _ipc_frame(now)
    row = dict(frame.iloc[0], code='600000', source='IPC参考', freshness='参考',
               trade_date='2026-11-24', price=10.1)
    quote = SourceTimedQuote(dict(code='600000', open=10, low=9, high=11, price=10.8,
                                  last_close=10),
                             (now - timedelta(days=1)).timestamp(), now.timestamp())
    merged = merge_reference_quotes([row], [quote], now, frame=frame)[0]
    assert merged['source'] == 'IPC参考' and merged['price'] == 10.1


def test_invalid_older_or_future_tdx_quote_does_not_replace_last_valid_snapshot():
    now = datetime(2026, 11, 24, 10, 0, 18)
    original = _quote(now, servertime='10:00:18.000', reversed_bytes0=10003000)
    bad = _quote(now, price=12, servertime='10:00:19.000')
    older = _quote(now, price=10.5, servertime='10:00:10.000')
    future = _quote(now, price=10.5, servertime='10:05:00.000')
    for incoming in (bad, older, future):
        result = merge_tdx_quote_snapshots(['600000'], [original], [incoming], now)
        assert result == [original] and result[0] is original
    newer = _quote(now, price=10.7, servertime='10:00:19.000')
    result = merge_tdx_quote_snapshots(['600000'], [original], [newer], now)
    assert result == [newer] and result[0] is newer
    for invalid_previous in (bad, future):
        result = merge_tdx_quote_snapshots(['600000'], [invalid_previous], [original], now)
        assert result == [original] and result[0] is original


def test_live_tdx_does_not_merge_undated_ipc_or_use_expired_indicators():
    now = datetime(2026, 11, 24, 10, 0, 18)
    quote = _quote(now, servertime='10:00:18.000', reversed_bytes0=10003000)
    frame = _ipc_frame(now)
    rows, _ = live_watchlist(['600000'], [quote], frame, 1, now, True)
    assert rows[0]['source_display'] == 'TDX+IPC' and rows[0]['price'] == 10.8
    assert evaluate_watchlist(rows, frame, 'close > nclose', live_only=True, now=now).matches == {'600000'}

    frame['dt'] = None
    frame['ticktime'] = None
    assert live_watchlist(['600000'], [quote], frame, 1, now, True) == ([], 1)
    dated = SourceTimedQuote(dict(quote, trade_date=now.date().isoformat()),
                             now.timestamp(), now.timestamp())
    rows, _ = live_watchlist(['600000'], [dated], frame, 1, now, True)
    assert rows[0]['source_display'] == 'TDX' and 'nclose' not in rows[0]

    frame = _ipc_frame(now - timedelta(minutes=5))
    rows, _ = live_watchlist(['600000'], [quote], frame, 300, now, True)
    assert rows[0]['nclose'] == 10.4
    assert rows[0]['source_display'] == 'TDX+IPC（指标过期）'
    result = evaluate_watchlist(rows, frame, 'close > nclose', live_only=True, now=now)
    assert not result.matches and result.issues['600000'] == 'IPC 策略字段已过期'
    assert evaluate_watchlist(rows, frame, 'close > 10', live_only=True, now=now).matches == {'600000'}


@pytest.mark.parametrize('server_initializing', [False, True])
def test_refresh_requests_tdx_even_if_off_hours_cache_is_settled(monkeypatch, server_initializing):
    from collections import defaultdict
    from threading import RLock
    from types import SimpleNamespace
    from unittest.mock import Mock
    from ats import tdx_realtime_fetcher as tdx

    old = _quote(datetime(2026, 11, 23, 17), price=10.1)
    raw = dict(code='600000', price=10.8, last_close=10, open=10, low=9, high=11,
               servertime='15:29:10.326', reversed_bytes0=15291721)
    api = SimpleNamespace(get_security_quotes=Mock(return_value=[raw]))
    fetcher = SimpleNamespace(
        _off_hours_settled_codes={'600000'}, _off_hours_cached_quotes={'600000': old},
        _off_hours_success_counts=defaultdict(int), _unlisted_or_dormant_codes=set(),
        _no_quote_counts=defaultdict(int), _no_quote_last_attempt=defaultdict(float),
        _conn_lock=RLock(), _is_connected=True, _consecutive_empty_batches=0,
        api=api, current_host=None, _record_request_feedback=lambda *args, **kwargs: None,
        add_log=lambda *args, **kwargs: None, record_and_evaluate_bidding_surge=lambda quote: {})
    monkeypatch.setattr(tdx.cct, 'filter_delisted_stocks', lambda codes: codes)
    monkeypatch.setattr(tdx, 'is_tdx_trading_allowed',
                        lambda: (False, '', {'is_server_init': server_initializing}))
    result = tdx.TDXRealtimeFetcher._get_security_quotes_safe(fetcher, ['600000'], refresh=True)
    api.get_security_quotes.assert_called_once_with([(1, '600000')])
    assert len(result) == 1 and result[0]['price'] == 10.8
    assert result[0].received_ts == result[0].source_ts


def test_pytdx_batch_survives_zero_clock_and_rejects_unrequested_rows(monkeypatch):
    from collections import defaultdict
    from threading import RLock
    from types import SimpleNamespace
    from ats import tdx_realtime_fetcher as tdx

    def response(command):
        good = dict(market=1, code='600000', price=10.8, last_close=10,
                    open=10, low=9, high=11, reversed_bytes0=15291721,
                    servertime=command._format_time('15291721'))
        unknown = dict(market=0, code='000001', price=10.5, last_close=10,
                       open=10, low=9, high=11, reversed_bytes0=0,
                       servertime=command._format_time('0'))
        extra = dict(good, code='600999')
        wrong_market = dict(good, market=0)
        return [good, unknown, extra, wrong_market]

    monkeypatch.setattr(tdx._ClockTolerantQuotesCmd, 'call_api', response)
    monkeypatch.setattr(tdx.cct, 'filter_delisted_stocks', lambda codes: codes)
    monkeypatch.setattr(tdx, 'is_tdx_trading_allowed', lambda: (False, '', {}))
    fetcher = SimpleNamespace(
        _off_hours_settled_codes=set(), _off_hours_cached_quotes={},
        _off_hours_success_counts=defaultdict(int), _unlisted_or_dormant_codes=set(),
        _no_quote_counts=defaultdict(int), _no_quote_last_attempt=defaultdict(float),
        _conn_lock=RLock(), _is_connected=True, _consecutive_empty_batches=0,
        api=tdx.TdxHq_API(heartbeat=False, raise_exception=True), current_host=None,
        _record_request_feedback=lambda *args, **kwargs: None,
        add_log=lambda *args, **kwargs: None, record_and_evaluate_bidding_surge=lambda quote: {})
    result = tdx.TDXRealtimeFetcher._get_security_quotes_safe(fetcher, ['600000', '000001'], refresh=True)
    assert [q['code'] for q in result] == ['600000', '000001']
    assert result[0]['servertime'] == '15:29:10.326'
    assert result[1]['servertime'] == '' and result[1]['reversed_bytes0'] == 0
    assert _tdx_quote_time(result[1], datetime.now()) is None


def test_public_tdx_api_preserves_timestamps_through_singleflight():
    import threading
    from types import SimpleNamespace
    from ats.request_gate import SingleFlight
    from ats.tdx_realtime_fetcher import TDXRealtimeFetcher

    stamp = datetime(2026, 11, 24, 15, 29).timestamp()
    source = SourceTimedQuote({'code': '600000', 'price': 10.8}, stamp - 1, stamp)
    entered, release, joined = threading.Event(), threading.Event(), threading.Event()
    calls, results = [], []

    def fetch(*args, **kwargs):
        calls.append(1)
        entered.set()
        assert release.wait(2)
        return [source]

    fetcher = SimpleNamespace(_quote_flight=SingleFlight(), _get_security_quotes_safe=fetch)
    def run():
        results.append(TDXRealtimeFetcher.get_security_quotes_safe(fetcher, ['600000'], refresh=True))

    first = threading.Thread(target=run)
    first.start()
    assert entered.wait(1)
    ready = next(iter(fetcher._quote_flight._calls.values()))['ready']
    original_wait = ready.wait
    def joined_wait(timeout):
        joined.set()
        return original_wait(timeout)
    ready.wait = joined_wait
    second = threading.Thread(target=run)
    second.start()
    try:
        assert joined.wait(1)
    finally:
        release.set()
        first.join(2)
        second.join(2)
    assert len(calls) == 1 and len(results) == 2
    assert all(isinstance(result[0], SourceTimedQuote) for result in results)
    assert all((result[0].source_ts, result[0].received_ts) == (stamp - 1, stamp) for result in results)
    results[0][0]['price'] = 1
    assert results[1][0]['price'] == 10.8
    assert source['price'] == 10.8
