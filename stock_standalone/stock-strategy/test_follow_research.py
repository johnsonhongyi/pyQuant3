import unittest
from unittest.mock import patch
from datetime import timedelta

import auto_follow as af
from follow_research import stock_plan, rotation_snapshot, refresh_research
from test_auto_follow import NOW, CFG, Calendar, quote


class ResearchTests(unittest.TestCase):
    def test_go_nanoseconds_keep_timezone_and_freshness(self):
        q = quote()
        q['meta']['fetched_at'] = '2026-10-14T10:30:00.036671110+08:00'
        self.assertEqual(af.stamp(q['meta']['fetched_at']).microsecond, 36671)
        af.fresh(q['meta'], NOW + timedelta(seconds=1))
        with self.assertRaises(ValueError):
            af.fresh(q['meta'], NOW + timedelta(seconds=121))
        self.assertEqual(af.stamp('2026-10-14T02:30:00.1Z').hour, 10)

    def test_plan_reuses_gate_and_does_not_mutate_account(self):
        state = af.initial()
        before = af.json.dumps(state)
        with patch.object(af, 'entry_ok', side_effect=ValueError('P8 VWAP gate')) as gate:
            p = stock_plan({'symbol': '600001.SH'}, quote(), [], [], CFG, NOW, '2026-10-13', state)
        gate.assert_called_once()
        self.assertFalse(p['structure_ready'])
        self.assertEqual(p['blocker'], 'P8 VWAP gate')
        self.assertEqual(p['reference_shares'], 9800)
        self.assertNotIn('intraday_vwap', p['metrics'])
        self.assertEqual(before, af.json.dumps(state))

    def test_post_close_bars_are_reference_not_live_trading_data(self):
        from datetime import datetime
        now = datetime(2026, 10, 14, 15, 50, tzinfo=af.BJ)
        q = quote()
        q['trade_time'] = now.replace(hour=15, minute=0).isoformat()
        q['meta']['fetched_at'] = now.isoformat()
        minute = [{'time': (now.replace(hour=15, minute=0) - timedelta(minutes=15 - i * 5)).isoformat(),
                   'close': 10, 'amount': 10000, 'volume': 1000,
                   'meta': {'source': 'tdx', 'stale': False, 'fetched_at': now.isoformat()}}
                  for i in range(4)]
        p = stock_plan({'symbol': '600001.SH'}, q, minute, [], CFG, now, '2026-10-13', af.initial())
        self.assertFalse(p['fresh_quote'])
        self.assertFalse(p['structure_ready'])
        self.assertEqual(p['market_phase'], 'post_close')
        self.assertEqual(p['intraday_reference']['last_bar_time'], minute[-1]['time'])
        self.assertEqual(p['intraday_reference']['source'], 'tdx')
        self.assertIn('intraday bars expired for current decision', p['errors'])
        self.assertTrue(all(item['status'] == 'unknown' for item in p['checks']))

    def test_local_daily_shares_contract_and_mixed_units(self):
        bar = {'amount': 10000, 'volume': 1000, 'low': 9.9, 'high': 10.1,
               'meta': {'source': 'instock-tdx-daily'}}
        self.assertEqual(af.exact_vwap([bar]), 10)
        bar['volume'] = 10
        with self.assertRaises(ValueError):
            af.exact_vwap([bar])

    def test_expired_quote_is_reference_even_when_mocked_structure_ready(self):
        q = quote()
        q['trade_time'] = (NOW - timedelta(days=1)).isoformat()
        p = stock_plan({'symbol': '600001.SH'}, q, [], [], CFG, NOW, '2026-10-13', af.initial())
        self.assertFalse(p['fresh_quote'])
        self.assertFalse(p['structure_ready'])

    def payload(self, at=NOW, date='2026-10-14', flow=100):
        meta = {'source': 'test', 'stale': False, 'fetched_at': at.isoformat(),
                'available_fields': ['net_inflow'], 'trade_date': date}
        return {'meta': meta, 'data': [{'code': 'A', 'name': 'sample', 'net_inflow': flow,
                 'main_net_inflow': 0, 'change_percent': 1, 'meta': meta}]}

    def test_supported_flow_field_avoids_default_main_zero(self):
        p = rotation_snapshot(self.payload(), {}, NOW)
        self.assertEqual(p['rows'][0]['flow_field'], 'net_inflow')
        self.assertEqual(p['rows'][0]['net_flow'], 100)
        self.assertIsNone(p['rows'][0]['change_percent'])
        bad = self.payload()
        bad['data'][0]['meta'] = dict(bad['meta'], stale=True)
        stale = rotation_snapshot(bad, p, NOW)
        self.assertTrue(stale['error'])
        self.assertNotIn('flow_change', stale['rows'][0])

    def test_rotation_requires_trade_date_and_changed_snapshot(self):
        first = rotation_snapshot(self.payload(), {}, NOW)
        repeated = rotation_snapshot(self.payload(), first, NOW)
        self.assertNotIn('flow_change', repeated['rows'][0])
        later = NOW + timedelta(minutes=5)
        second = rotation_snapshot(self.payload(later, flow=140), first, later)
        self.assertEqual(second['rows'][0]['flow_change'], 40)
        unknown = rotation_snapshot(self.payload(later, date=None), first, later)
        self.assertTrue(unknown['error'])
        self.assertNotIn('flow_change', unknown['rows'][0])
        next_day = rotation_snapshot(self.payload(later, date='2026-10-15'), first, later)
        self.assertNotIn('flow_change', next_day['rows'][0])

    def test_data_error_never_creates_trade_and_keeps_reference_identity(self):
        state = af.initial()
        state['candidates'] = [{'symbol': '600001.SH', 'route': 'theme_trend'}]
        def fail(path):
            raise OSError('unavailable')
        refresh_research(state, CFG, fail, NOW, Calendar)
        self.assertEqual(state['cash'], 500000)
        self.assertEqual(state['positions'], [])
        self.assertEqual(state['research']['pool_mode'], 'retained_reference')
        self.assertTrue(state['candidates'][0]['plan']['errors'])

    def test_fresh_allows_minor_clock_skew_and_blocks_large_future_timestamp(self):
        q = quote()
        q['meta']['fetched_at'] = (NOW + timedelta(seconds=1.5)).isoformat()
        af.fresh(q['meta'], NOW)
        q['meta']['fetched_at'] = (NOW + timedelta(seconds=2.5)).isoformat()
        with self.assertRaises(ValueError):
            af.fresh(q['meta'], NOW)

    def test_refresh_research_uses_clock_and_merges_instock_candidates(self):
        import instock_strategies
        state = af.initial()
        today = NOW.date().isoformat()
        # Simulate API calls taking 5 seconds so fetched_at is 5s after initial NOW
        fetched_time = NOW + timedelta(seconds=5)
        meta_now = {'source': 'test', 'stale': False, 'fetched_at': fetched_time.isoformat(),
                    'available_fields': ['net_inflow'], 'trade_date': today}
        ticks = iter([fetched_time, fetched_time, fetched_time, fetched_time])

        def api(path):
            if '/api/v1/market/flows' in path:
                return {'meta': meta_now, 'data': [{'code': 'BK1', 'name': '算力', 'net_inflow': 100, 'change_percent': 2.0, 'meta': meta_now}]}
            if path.startswith('/api/v1/themes/overview'):
                return {'meta': {**meta_now, 'source': 'theme-radar:fusion'},
                        'data': [{'theme': '算力', 'name': '算力', 'change_percent': 2.5,
                                  'rising_nodes': 5, 'falling_nodes': 1,
                                  'leader_stocks': [{'symbol': '600001.SH', 'name': '样本'}]}]}
            if path.startswith('/api/v1/short-term/limit-up-ladder'):
                return {'data': {'meta': meta_now, 'current': {'trade_date': today},
                                 'previous': {'trade_date': '2026-10-13', 'levels': []}}}
            if path.startswith('/api/v1/quotes/realtime'):
                sym = '600002.SH' if '600002.SH' in path else '600001.SH'
                return {'data': [{**quote(), 'symbol': sym, 'trade_time': fetched_time.isoformat(),
                                  'meta': {**meta_now, 'source': 'sina'}}]}
            if path.startswith('/api/v1/quotes/kline'):
                return {'data': []}
            raise AssertionError('unexpected path ' + path)

        def fake_fetch(table_name, trade_date, **kwargs):
            if table_name == 'cn_stock_strategy_enter' and trade_date == '2026-10-13':
                return [{'code': '600002', 'name': '潜伏样本', 'date': '2026-10-13', 'rate_1': -1.0, 'rate_2': 1.2}]
            return []

        with patch.object(instock_strategies, 'fetch_table_rows', side_effect=fake_fetch):
            refresh_research(state, CFG, api, NOW, Calendar, force=True, clock=lambda: next(ticks, fetched_time))

        self.assertEqual(state['research']['pool_mode'], 'current')
        self.assertEqual(state['research']['errors'], [])
        self.assertEqual(state['instock_scan']['trade_date'], today)
        by_sym = {c['symbol']: c for c in state['candidates']}
        self.assertIn('600002.SH', by_sym)
        self.assertEqual(by_sym['600002.SH']['route'], 'instock_pullback')
        self.assertIn('plan', by_sym['600002.SH'])

    def test_stock_plan_uses_execution_entry_band_for_pullback_candidate(self):
        from datetime import datetime
        now = datetime(2026, 10, 14, 10, 30, tzinfo=af.BJ)
        meta = {'source': 'sina', 'stale': False, 'fetched_at': now.isoformat(), 'available_fields': ['volume_shares']}
        daily = []
        for i in range(25):
            day = (now - timedelta(days=25 - i)).date().isoformat() + 'T00:00:00+08:00'
            daily.append({'time': day, 'open': 10.0, 'high': 10.2, 'low': 9.8, 'close': 10.0,
                          'volume': 1000, 'amount': 10000, 'meta': meta})
        minute = [
            {'time': (now - timedelta(minutes=15 - i * 5)).isoformat(),
             'open': 10.0, 'high': 10.05, 'low': 9.95, 'close': 10.0,
             'volume': 1000, 'amount': 10000, 'meta': meta}
            for i in range(4)
        ]
        q = {**quote(9.92), 'trade_time': now.isoformat(), 'meta': meta}
        cfg = {
            **CFG,
            'execution': {
                'signal': {'entry_threshold': 60, 'vwap_band': {'low': 0.995, 'high': 1.030}},
                'regime_policy': {'attack': {'min_score': 60, 'exposure': 1.0}},
            },
        }
        stock = {'symbol': '600001.SH', 'route': 'instock_pullback', 'instock_playbook': 'pullback'}
        p = stock_plan(stock, q, minute, daily, cfg, now, daily[-1]['time'][:10], af.initial())
        self.assertAlmostEqual(p['metrics']['intraday_vwap'], 10.0)
        self.assertAlmostEqual(p['metrics']['entry_low'], 10.0 * 0.990)
        self.assertAlmostEqual(p['metrics']['entry_high'], 10.0 * 1.030)


if __name__ == '__main__':
    unittest.main()
