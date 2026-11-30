"""Runtime work bounds, snapshot fidelity and GUI shutdown responsiveness."""
import ast
import datetime
import threading
import time
from collections import defaultdict, deque
from concurrent.futures import Future
from functools import lru_cache
from pathlib import Path
from types import MethodType, SimpleNamespace
from unittest.mock import Mock

import pandas as pd
ROOT = Path(__file__).resolve().parents[1]


def test_sanitize_frame_preserves_original_and_filters_names():
    sanitize = method('instock_MonitorTK.py', 'StockMonitorApp', '_sanitize_market_frame')
    frame = pd.DataFrame({'code': ['000001', '000002'], 'name': ['one', 'two']})
    assert sanitize(frame) is not frame
    bad = frame.copy()
    bad.loc[1, 'name'] = ''
    result = sanitize(bad)
    assert result['code'].tolist() == ['000001']


def test_market_bus_offers_raw_quote_before_strategy(monkeypatch):
    import logging
    from queue import Empty, Queue

    from ats.fusion import tide_l1_capture

    loop = method('instock_MonitorTK.py', 'StockMonitorApp', '_market_bus_worker_loop',
                  time=SimpleNamespace(time=lambda: 10, sleep=lambda _: None),
                  logger=logging.getLogger(__name__), Empty=Empty)
    frame = pd.DataFrame({'ticktime': [1], 'a1': [10.02], 'a1_v': [31]}, index=['688037'])
    owner = SimpleNamespace(queue=Queue(), _market_business_results_lock=threading.Lock(),
                            _ordered_business_queue=None, _last_name_bulk_ts=10,
                            live_strategy=SimpleNamespace(on_tide_market_frame=Mock()))
    recorder = SimpleNamespace(offer=Mock(), close=Mock(), is_trading_day=True)
    monkeypatch.setattr(tide_l1_capture, 'TideL1Recorder', lambda: recorder)

    def publish(*args, **kwargs):
        assert args[0] is frame
        owner._is_closing = True

    owner.market_bus = SimpleNamespace(publish=publish)
    owner.queue.put({'full_snapshot': frame})
    loop(owner)
    assert recorder.offer.call_args.args[0] is frame
    assert owner.live_strategy.on_tide_market_frame.call_args.args == (frame, 10)
    recorder.close.assert_called_once()


def test_emotion_projection_matches_original_dynamic_mapping_and_events(monkeypatch):
    import copy
    import realtime_data_service as rds
    import signal_bus
    import strategy_config

    tree = source_tree('realtime_data_service.py')
    cls = next(n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == 'IntradayEmotionTracker')
    fn = copy.deepcopy(next(n for n in cls.body if isinstance(n, ast.FunctionDef) and n.name == 'update_batch'))
    class RemoveProjection(ast.NodeTransformer):
        removed = 0

        def visit_If(self, node):
            if (node.body and isinstance(node.body[0], ast.Assign) and
                    any(isinstance(t, ast.Name) and t.id == 'tracker_columns'
                        for t in node.body[0].targets)):
                self.removed += 1
                return None
            return self.generic_visit(node)

    transform = RemoveProjection()
    fn = transform.visit(fn)
    assert transform.removed == 1
    namespace = dict(vars(rds))
    exec(compile(ast.fix_missing_locations(ast.Module(body=[fn], type_ignores=[])), 'reference', 'exec'), namespace)
    old = namespace['update_batch']
    monkeypatch.setattr(rds, 'logger', Mock())
    monkeypatch.setitem(strategy_config.COLUMN_MAPPING, 'REALTIME',
                        {'trade': 'mapped_price', 'vol': 'mapped_volume',
                         'volume': 'mapped_ratio', 'percent': 'mapped_percent'})
    bus = Mock()
    bus_type = Mock(return_value=bus)
    bus_type.EVENT_PATTERN = 'PATTERN'
    monkeypatch.setattr(signal_bus, 'SignalBus', bus_type)
    baseline = rds.DailyEmotionBaseline()
    codes = ['000001', '000002', '000003', '000004']
    baseline._baselines = dict.fromkeys(codes, 55.)
    baseline._structural_anchors = {c: {'last_close': 9., 'last_low': 8.8,
                                         'ma60': 9., 'hmax': 9.8, 'max5': 9.7,
                                         'y_high': 9.5, 'p_high': 9.4} for c in codes}
    reference, actual = rds.IntradayEmotionTracker(), rds.IntradayEmotionTracker()
    frame = pd.DataFrame({'code': codes, 'mapped_price': [10., 0., 10.1, -1.],
                          'mapped_volume': [100., 500., 200., 999.],
                          'mapped_ratio': [2.1, 2., 2.2, 2.],
                          'mapped_percent': [6., 1., 6., 1.], 'percent': [6., 1., 6., 1.],
                          'open': [9.5] * 4, 'avg_price': [9.9] * 4, 'ma60': [9.] * 4,
                          'high': [10.2] * 4, 'low': [9.5] * 4,
                          'time': ['2026-11-25 10:01:00'] * 4,
                          '_v_avg': [123.] * 4, 'unrelated': [1.] * 4})
    for price in (10., 10.2, 9.6):
        frame.loc[0, 'mapped_price'] = price
        bus.reset_mock()
        expected = old(reference, frame, baseline)
        events = bus.publish.call_args_list.copy()
        if price == 10.:
            assert any(call.kwargs['payload']['action'] == 'BUY' for call in events)
        bus.reset_mock()
        assert actual.update_batch(frame, baseline) == expected
        assert bus.publish.call_args_list == events
        for key in ('scores', '_intraday_high', '_opt_states', '_last_sbc_status',
                    '_sbc_alert_set', '_last_date', '_signal_start_price'):
            assert getattr(reference, key) == getattr(actual, key), key
        for code in reference._sbc_signals_registry:
            left = dict(reference._sbc_signals_registry[code]); left.pop('ts', None)
            right = dict(actual._sbc_signals_registry[code]); right.pop('ts', None)
            assert left == right
    no_volume = frame.drop(columns='mapped_volume')
    bus.reset_mock()
    expected = old(reference, no_volume, baseline)
    events = bus.publish.call_args_list.copy()
    bus.reset_mock()
    assert actual.update_batch(no_volume, baseline) == expected
    assert bus.publish.call_args_list == events
    assert reference._opt_states == actual._opt_states
    duplicate = pd.concat([frame, frame[['unrelated']]], axis=1)
    reference, actual = rds.IntradayEmotionTracker(), rds.IntradayEmotionTracker()
    bus.reset_mock()
    expected = old(reference, duplicate, baseline)
    events = bus.publish.call_args_list.copy()
    bus.reset_mock()
    assert actual.update_batch(duplicate, baseline) == expected
    assert bus.publish.call_args_list == events
    assert reference.scores == actual.scores


def test_baseline_skips_empty_mask_and_still_builds_new_anchor():
    import realtime_data_service as rds

    class CheckEmptyMask(pd.DataFrame):
        def __getitem__(self, key):
            if isinstance(key, pd.Series) and key.dtype == bool and not key.any():
                raise AssertionError('empty mask materialized')
            return super().__getitem__(key)

    baseline = rds.DailyEmotionBaseline()
    baseline._initial_calc_done = True
    baseline._last_calc_date = datetime.date.today().isoformat()
    baseline._structural_anchors = {'000001': {'last_close': 9.}}
    frame = CheckEmptyMask({'code': ['000001'], 'trade': [10.], 'lastp1d': [9.],
                            'max5': [11.], 'hmax': [12.]})
    baseline.calculate_baseline(frame)
    assert baseline._structural_anchors == {'000001': {'last_close': 9.}}
    baseline.calculate_baseline(pd.DataFrame({'code': ['000002'], 'trade': [10.],
                                             'lastp1d': [9.], 'max5': [11.], 'hmax': [12.]}))
    assert '000002' in baseline._structural_anchors


@lru_cache(maxsize=8)
def source_tree(path):
    return ast.parse((ROOT / path).read_text(encoding='utf-8'))


def method(path, cls_name, name, **extra):
    cls = next(n for n in source_tree(path).body if isinstance(n, ast.ClassDef) and n.name == cls_name)
    fn = next(n for n in cls.body if isinstance(n, ast.FunctionDef) and n.name == name)
    fn = ast.FunctionDef(name=fn.name, args=fn.args, body=fn.body, decorator_list=[],
                         returns=fn.returns, type_comment=None)
    ast.fix_missing_locations(fn)
    ns = dict(pd=pd, time=time, threading=threading, datetime=datetime, logger=Mock())
    ns.update(extra)
    exec(compile(ast.Module(body=[fn], type_ignores=[]), path, 'exec'), ns)
    return ns[name]


def pump_owner():
    from tk_frame_fingerprint import same_fingerprint
    owner = SimpleNamespace(global_values=SimpleNamespace(getkey=lambda _key: 'd'),
                            compute_executor=Mock(), _run_compute_async=Mock(),
                            _on_compute_done=Mock(), _sort_dataframe=lambda df: df)
    def submit_mock(*_args):
        fut = Future()
        fut.set_result(None)
        return fut
    owner.compute_executor.submit.side_effect = submit_mock
    owner._on_compute_done.side_effect = lambda f, v, frc=False: setattr(owner, '_compute_inflight', 0)
    owner._sanitize_market_frame = method('instock_MonitorTK.py', 'StockMonitorApp', '_sanitize_market_frame')
    pump = method('instock_MonitorTK.py', 'StockMonitorApp', '_process_tree_data_async',
                  same_fingerprint=same_fingerprint,
                  frame_fingerprint=Mock(side_effect=AssertionError('full-table hash in pump')))
    return owner, MethodType(pump, owner)


def packet(version=1):
    df = pd.DataFrame({'code': ['000001', '000002'], 'trade': [10., 20.],
                       'name': ['one', 'two'], 'history': [[1, 2], [3, 4]]})
    result = dict(full_snapshot=df, filtered_ui_data=df, timestamp=100.)
    if version is not None:
        result['source_version'] = version
    return result


def test_versioned_pump_skips_only_same_snapshot_and_handles_all_metadata_changes():
    owner, pump = pump_owner()
    first = packet()
    pump(first)
    pump(first)
    assert owner.compute_executor.submit.call_count == 1
    second = packet(2)
    second['full_snapshot'].loc[1, 'trade'] = 99.
    pump(second)
    assert owner.compute_executor.submit.call_count == 2
    assert owner.compute_executor.submit.call_args.args[1].loc[1, 'trade'] == 99.
    owner.sortby_col = 'name'
    pump(second)
    pump(second, force=True)
    assert owner.compute_executor.submit.call_count == 4


def test_unversioned_inputs_never_skip_changed_or_unhashable_data():
    owner, pump = pump_owner()
    first = packet(None)
    pump(first)
    first['full_snapshot'].loc[1, 'history'].append(5)
    pump(first)
    assert owner.compute_executor.submit.call_count == 2
    assert owner._last_processed_df_hash is None


def test_clearing_query_on_same_snapshot_still_recomputes(monkeypatch):
    import sys
    monkeypatch.setitem(sys.modules, 'query_engine_util', SimpleNamespace(
        query_engine=SimpleNamespace(execute=lambda df, query: df)))
    monkeypatch.setitem(sys.modules, 'realtime_data_service', SimpleNamespace(
        get_global_kline_cache=lambda: None))
    owner, pump = pump_owner()
    data = packet()
    pump(data, query='trade > 0')
    pump(data, query='')
    assert owner.compute_executor.submit.call_count == 2


def test_market_bus_copies_each_distinct_input_once_without_mutating_source():
    from market_state_bus import MarketStateBus
    df = pd.DataFrame({'trade': [10.]}, index=['000001'])
    copy = Mock(wraps=df.copy)
    df.copy = copy
    bus = MarketStateBus()
    bus.publish(df, df, df, df)
    copy.assert_called_once()
    version, full, filtered, _stamp, res, filtered_res = bus.get_latest_dual()
    assert full is filtered is res is filtered_res and full is not df
    df.iloc[0, 0] = 20.
    assert full.iloc[0, 0] == 10.
    bus.publish(df, df, df, df)
    assert bus.get_latest_dual()[0] == version + 1
    assert bus.get_latest_dual()[1].iloc[0, 0] == 20.


def test_bus_period_is_atomic_and_pump_uses_producing_period():
    from market_state_bus import MarketStateBus
    frame = packet()['full_snapshot']
    bus = MarketStateBus()
    bus.publish(frame, resample_ui='w')
    old = bus.get_latest_dual_with_context()
    bus.publish(frame, resample_ui='d')
    assert old[-1] == 'w'
    assert bus.get_latest_dual_with_context()[-1] == 'd'
    owner, pump = pump_owner()
    data = packet()
    data['resample_ui'] = 'w'
    pump(data)
    assert owner.compute_executor.submit.call_args.args[4] == 'w'
    assert not getattr(owner, '_first_market_frame_shown', False)


def test_three_frame_pump_overload_currently_coalesces_before_business():
    submit = method('instock_MonitorTK.py', 'StockMonitorApp', '_submit_latest_pump_task')
    drain = method('instock_MonitorTK.py', 'StockMonitorApp', '_drain_latest_pump_task')
    owner = SimpleNamespace(_pump_queue_lock=threading.Lock(), _pending_pump_task=None,
                            _pump_runner_scheduled=False, pump_executor=Mock(),
                            _process_tree_data_async=Mock())
    owner._drain_latest_pump_task = MethodType(drain, owner)
    for price in (9., 11., 9.):
        submit(owner, {'price': price})
    assert owner.pump_executor.submit.call_count == 1
    owner._drain_latest_pump_task()
    assert owner._process_tree_data_async.call_args.args[0] == {'price': 9.}
    assert owner._process_tree_data_async.call_count == 1


def test_binary_send_fingerprint_covers_objects_late_columns_and_schema(monkeypatch):
    import hashlib
    import pickle
    import tk_frame_fingerprint as fingerprints
    monkeypatch.setattr(pd.util, 'hash_pandas_object',
                        Mock(side_effect=AssertionError('object string conversion')))
    df = packet()['full_snapshot']
    original = fingerprints.send_content_fingerprint(df)
    assert original == hashlib.blake2b(pickle.dumps(df, protocol=5), digest_size=16).digest()
    monkeypatch.setattr(pickle, 'dumps', Mock(side_effect=AssertionError('full payload allocation')))
    assert original == fingerprints.send_content_fingerprint(df.copy())
    modified = df.copy(deep=True)
    modified['history'] = [[1, 2], [3, 4, 5]]
    assert original != fingerprints.send_content_fingerprint(modified)
    assert original != fingerprints.send_content_fingerprint(df.rename(columns={'trade': 'price'}))
    assert fingerprints.send_content_fingerprint(None) is None


def test_strategy_reuses_selector_and_refreshes_its_data_reference():
    seen = []
    def create_selector(**kwargs):
        selector = SimpleNamespace(df_all_realtime=kwargs['df'])
        def candidates(**_kw):
            seen.append(selector.df_all_realtime)
            return pd.DataFrame()
        selector.get_candidates_df = candidates
        return selector
    selector_cls = Mock(side_effect=create_selector)
    owner = SimpleNamespace(_lock=threading.Lock(), _monitored_stocks={},
                            _is_checking_resamples=set(), _data_check_rounds=0)
    scan = method('stock_live_strategy.py', 'StockLiveStrategy', '_check_strategies',
                  StockSelector=selector_cls, StockLiveStrategy=SimpleNamespace())
    first = packet()['full_snapshot'].set_index('code', drop=False)
    scan(owner, first, ['000001'])
    second = first.copy()
    second.loc['000001', 'trade'] = 50.
    scan(owner, second, ['000001'])
    assert selector_cls.call_count == 1
    assert seen == [first, second]
    assert owner._candidate_selectors['d'].df_all_realtime is None
    scan(owner, second, ['000001'], resample='w')
    assert selector_cls.call_count == 2
    assert 'resample' not in selector_cls.call_args.kwargs


def test_voice_overflow_is_summarized_without_an_unbounded_per_stock_cache():
    clock = SimpleNamespace(monotonic=lambda: 1.)
    log = Mock()
    owner = SimpleNamespace(_voice_overflow_log_lock=threading.Lock(),
                            _voice_overflow_log_time=float('-inf'), _voice_overflow_log_count=0)
    report = method('alert_manager.py', 'AlertManager', '_log_voice_overflow', time=clock, logger=log)
    for i in range(100):
        report(owner, 'skipped', str(i))
    assert log.warning.call_count == 1
    clock.monotonic = lambda: 31.
    report(owner, 'replaced', 'latest')
    assert log.warning.call_count == 2
    assert log.warning.call_args.args[-1] == 99


def test_dead_voice_worker_restarts_before_enqueue_without_overriding_mute():
    import queue
    from typing import Optional

    send = method('alert_manager.py', 'AlertManager', '_do_send_alert', Empty=queue.Empty, Optional=Optional)
    owner = SimpleNamespace(stop_event=threading.Event(), voice_enabled=True,
        process=SimpleNamespace(is_alive=lambda: False), voice_queue=queue.Queue(),
        global_last_alert=0, _log_voice_overflow=Mock())

    def restart():
        owner.process = SimpleNamespace(is_alive=lambda: True)

    owner.start = Mock(side_effect=restart)
    send(owner, 'test message', key='600000')
    owner.start.assert_called_once()
    assert owner.voice_queue.get_nowait()['key'] == '600000'
    owner.voice_enabled = False
    owner.process = None
    send(owner, 'muted message', key='600001')
    assert owner.start.call_count == 1
    assert owner.voice_queue.empty()
    owner.stop_event.set()
    owner.voice_enabled = True
    send(owner, 'shutdown message', key='600002')
    assert owner.start.call_count == 1


def test_sapi_wait_observes_round_cancel_without_stopping_worker():
    node = next(n for n in source_tree('alert_manager.py').body
                if isinstance(n, ast.FunctionDef) and n.name == '_speak_sapi')
    namespace = {}
    exec(compile(ast.Module(body=[node], type_ignores=[]), 'alert_manager.py', 'exec'), namespace)
    stop, interrupt = threading.Event(), threading.Event()
    speaker = Mock()

    def wait(timeout):
        interrupt.set()
        return timeout == 200

    speaker.WaitUntilDone.side_effect = wait
    namespace['_speak_sapi'](speaker, 'cancel me', stop, interrupt)
    assert speaker.Speak.call_args_list[-1].args == ('', 3)
    assert not stop.is_set()
    assert speaker.WaitUntilDone.call_count == 2


def test_close_round_clears_unplayed_batch_and_content_debounce():
    import queue
    owner = SimpleNamespace(process=SimpleNamespace(is_alive=lambda: True),
        _batch_lock=threading.Lock(), _batch_data={'600000': ['old']},
        _batch_timer=Mock(), message_cooldowns={'old message': time.time()},
        cancel_queue=queue.Queue(), interrupt_event=threading.Event())
    timer = owner._batch_timer
    cancel = method('alert_manager.py', 'AlertManager', 'stop_current_speech')
    cancel(owner)
    assert not owner._batch_data
    assert not owner.message_cooldowns
    assert owner._batch_timer is None
    timer.cancel.assert_called_once()
    assert owner.cancel_queue.get_nowait()[0] == '__ALL__'
    assert owner.interrupt_event.is_set()


def test_voice_worker_concurrent_start_uses_one_worker():
    owner = SimpleNamespace(_worker_start_lock=threading.Lock(), process=None,
        stop_event=threading.Event(), interrupt_event=threading.Event(),
        voice_queue=None, cancel_queue=None, current_state={}, feedback_queue=None,
        _worker_debug_enabled=False)
    created = []

    class FakeThread:
        def __init__(self, **kwargs):
            self.alive = False
            created.append(self)

        def is_alive(self):
            return self.alive

        def start(self):
            time.sleep(0.005)
            self.alive = True

    locked_start = method('alert_manager.py', 'AlertManager', '_start_worker_locked',
        threading=SimpleNamespace(Thread=FakeThread), _voice_worker=Mock())
    owner._start_worker_locked = MethodType(locked_start, owner)
    start = method('alert_manager.py', 'AlertManager', 'start')
    workers = [threading.Thread(target=start, args=(owner,)) for _ in range(8)]
    for worker in workers:
        worker.start()
    for worker in workers:
        worker.join(timeout=1)
    assert len(created) == 1
    assert created[0].is_alive()


def test_linkage_poll_keeps_attention_and_context_deadlines_separate():
    clock = SimpleNamespace(monotonic=lambda: 100.0)
    wait = method('system_linkage_context.py', 'SystemLinkageContextClient',
                  '_wait_for_next_poll', time=clock)
    owner = SimpleNamespace(poll_interval=60, _next_context_poll=160.0,
        _next_attention_poll=105.0, _attention_enabled=True, _attention_wakeup=Mock())
    wait(owner)
    owner._attention_wakeup.wait.assert_called_with(5.0)
    owner._attention_enabled = False
    wait(owner)
    owner._attention_wakeup.wait.assert_called_with(60.0)


def test_linkage_ui_callbacks_coalesce_to_latest_snapshot():
    import queue
    enqueue = method('instock_MonitorTK.py', 'StockMonitorApp', '_queue_linkage_context_update')
    consume = method('instock_MonitorTK.py', 'StockMonitorApp', '_consume_linkage_context_update')
    owner = SimpleNamespace(_is_closing=False, tk_dispatch_queue=queue.Queue(),
        _linkage_context_ui_lock=threading.Lock(), _pending_linkage_context_update=None,
        _linkage_context_ui_scheduled=False, _apply_linkage_context_update=Mock())
    owner._consume_linkage_context_update = MethodType(consume, owner)
    for revision in range(100):
        enqueue(owner, {'revision': revision}, {'state': 'online'})
    assert owner.tk_dispatch_queue.qsize() == 1
    owner.tk_dispatch_queue.get_nowait()()
    owner._apply_linkage_context_update.assert_called_once_with({'revision': 99}, {'state': 'online'})
    assert owner._pending_linkage_context_update is None
    assert not owner._linkage_context_ui_scheduled


def test_linkage_stop_retains_running_thread_and_rejects_restart():
    stop = method('system_linkage_context.py', 'SystemLinkageContextClient', 'stop')
    start = method('system_linkage_context.py', 'SystemLinkageContextClient', 'start')
    worker = Mock()
    worker.is_alive.return_value = True
    owner = SimpleNamespace(_thread=worker, _stop=threading.Event(),
        _attention_wakeup=threading.Event(), _drain_source_events=Mock(),
        _favorite_manager=None, _favorite_listener=None)
    stop(owner)
    assert owner._thread is worker
    assert start(owner) is False
    worker.join.assert_called_once_with(timeout=1.0)


def test_history_fetch_is_single_flight_and_submit_failure_allows_retry():
    owner = SimpleNamespace(daily_pattern_detector=object(), _daily_hist_cache_status=True,
        daily_history_cache={}, _pending_hist_fetches=set(), _lock=threading.Lock(),
        _io_executor=Mock(), _async_fetch_history=Mock())
    fetch = method('stock_live_strategy.py', 'StockLiveStrategy', '_update_daily_history_cache')
    workers = [threading.Thread(target=fetch, args=(owner, '600000')) for _ in range(20)]
    for worker in workers:
        worker.start()
    for worker in workers:
        worker.join(timeout=1)
    assert owner._io_executor.submit.call_count == 1
    owner._pending_hist_fetches.clear()
    owner._io_executor.submit.side_effect = RuntimeError('pool temporarily unavailable')
    fetch(owner, '600000')
    assert owner._pending_hist_fetches == set()
    owner._io_executor.submit.side_effect = None
    fetch(owner, '600000')
    assert owner._pending_hist_fetches == {'600000_d'}


def test_t1_warning_summary_preserves_changed_facts_and_bounds_memory():
    clock = SimpleNamespace(monotonic=lambda: 1.)
    log = Mock()
    owner = SimpleNamespace(_t1_warning_lock=threading.Lock(), _t1_warning_state={})
    report = method('trading_kernel/execution/paper_adapter.py', 'PaperExecutionAdapter',
                    '_log_t1_rejection', time=clock, logger=log, datetime=datetime.datetime)
    for _ in range(100):
        report(owner, 'SELL', '000001', 'FAIL_CLOSED', 100., 0., 0., 100.)
    assert log.warning.call_count == 1
    report(owner, 'SELL', '000001', 'READY', 100., 0., 50., 100.)
    assert log.warning.call_count == 2
    assert log.warning.call_args.args[-1] == 99
    for i in range(1000):
        report(owner, 'SELL', str(i), 'FAIL_CLOSED', 100., 0., 0., 100.)
    assert len(owner._t1_warning_state) == 512


def test_sector_increment_reads_only_five_bars_and_copies_only_affected_memberships():
    class History(deque):
        full_scans = 0
        def __iter__(self):
            self.full_scans += 1
            return super().__iter__()
    class Membership(dict):
        copies = 0
        def copy(self):
            self.copies += 1
            return super().copy()
    tree = source_tree('bidding_momentum_detector.py')
    cls = next(n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == 'BiddingMomentumDetector')
    fn = next(n for n in cls.body if isinstance(n, ast.FunctionDef) and n.name == '_aggregate_sectors')
    tick_attrs = {n.attr for n in ast.walk(fn) if isinstance(n, ast.Attribute)
                  and isinstance(n.value, ast.Name) and n.value.id == 'ts'}
    ticks = {}
    for code in ('600000', '600001', '600002'):
        tick = SimpleNamespace(**{name: 0 for name in tick_attrs})
        tick.score, tick.current_pct, tick.current_price = .6, .1, 10.
        tick.name, tick.category = code, 'sector'
        tick.get_splitted_cats = lambda: ['sector', 'sector2']
        tick.klines = History({'close': float(i)} for i in range(1000))
        ticks[code] = tick
    unused = Membership({'other': {'score': 1.}})
    owner = SimpleNamespace(_lock=threading.RLock(), _tick_series=ticks, _global_snap_cache={},
        _sector_active_stocks_persistent=defaultdict(dict, unused=unused),
        active_sectors={}, sector_map={'sector': set(ticks), 'sector2': set(ticks)}, score_threshold=10.,
        _concept_data_date=datetime.date.today(), daily_watchlist={}, in_history_mode=False,
        last_data_ts=time.time(), baseline_time=time.time(), comparison_interval=1200,
        sector_anchors={}, sector_score_threshold=1e9, stock_selector_seeds={},
        realtime_service=None, data_version=0, is_active_session=lambda: False,
        _calculate_leader_score=lambda data, *_args: data['score'])
    aggregate = method('bidding_momentum_detector.py', 'BiddingMomentumDetector', '_aggregate_sectors',
        cct=SimpleNamespace(CFG=SimpleNamespace(bidding_window_col=[])), SECTOR_BLACKLIST=set(),
        get_limit_up_threshold=lambda code: 9.9, _datetime=datetime)
    aggregate(owner, list(ticks))
    assert unused.copies == 0
    assert all(tick.klines.full_scans == 0 for tick in ticks.values())
    assert all(row['prices5'] == [995., 996., 997., 998., 999.]
               for row in owner._global_snap_cache.values())
    for code, row in owner._global_snap_cache.items():
        assert owner._sector_active_stocks_persistent['sector'][code] is row
        assert owner._sector_active_stocks_persistent['sector2'][code] is row
        assert 'leader_score' not in row
    assert owner.data_version == 1


def test_thread_shutdown_has_one_total_budget_and_never_joins_the_gui_thread():
    clock = SimpleNamespace(monotonic=lambda: 0.)
    elapsed = [0.]
    clock.monotonic = lambda: elapsed[0]
    class SlowThread:
        daemon = False
        name = 'slow'
        def join(self, timeout):
            elapsed[0] += timeout
        def is_alive(self):
            return True
    main = Mock(daemon=False)
    current = Mock(daemon=False)
    threads = [main, current, *(SlowThread() for _ in range(10))]
    fake_threading = SimpleNamespace(current_thread=lambda: current, main_thread=lambda: main,
                                     enumerate=lambda: threads, _DummyThread=type('Dummy', (), {}))
    wait = method('instock_MonitorTK.py', 'StockMonitorApp', 'wait_all_threads',
                  time=clock, threading=fake_threading)
    wait(SimpleNamespace(), timeout=.5)
    assert elapsed[0] == .5
    main.join.assert_not_called()
    current.join.assert_not_called()


def test_nuitka_fork_dispatch_precedes_gui_imports_and_preserves_manager_initializer(monkeypatch):
    import builtins
    import multiprocessing.spawn
    import sys
    import types
    import pytest

    source = source_tree('instock_MonitorTK.py')
    prefix = []
    for node in source.body:
        if isinstance(node, ast.ImportFrom) and node.module == 'safe_copy':
            break
        prefix.append(node)
    fake_builtins = types.ModuleType('builtins')
    fake_builtins.__dict__.update(vars(builtins))
    fake_builtins.__nuitka_original_args = ['app.exe', '--multiprocessing-fork',
                                            'parent_pid=123', 'pipe_handle=456']
    fake_main = types.ModuleType('__parents_main__')
    fake_dpi = types.ModuleType('dpi_utils')
    fake_dpi.set_process_dpi_awareness = Mock()
    monkeypatch.setitem(sys.modules, 'builtins', fake_builtins)
    monkeypatch.setitem(sys.modules, 'dpi_utils', fake_dpi)
    monkeypatch.setitem(sys.modules, '__parents_main__', fake_main)
    monkeypatch.setitem(sys.modules, '__main__', sys.modules['__main__'])
    monkeypatch.setattr(sys, 'argv', ['app.exe'])
    monkeypatch.setattr(threading, 'stack_size', lambda *_: None)
    monkeypatch.setitem(__import__('os').environ, 'QT_LOGGING_RULES', '')
    sentinel = RuntimeError('spawn entered')
    dispatch = Mock(side_effect=sentinel)
    monkeypatch.setattr(multiprocessing.spawn, 'spawn_main', dispatch)
    namespace = {'__name__': '__parents_main__'}
    with pytest.raises(RuntimeError, match='spawn entered'):
        exec(compile(ast.Module(body=prefix, type_ignores=[]), 'instock_MonitorTK.py', 'exec'), namespace)
    dispatch.assert_called_once_with(parent_pid=123, pipe_handle=456)
    fake_dpi.set_process_dpi_awareness.assert_called_once_with()
    assert callable(namespace['init_manager_process'])
    assert sys.modules['__main__'] is fake_main
    assert not hasattr(fake_builtins, '__nuitka_original_args')


def test_pyinstaller_freeze_support_runs_before_gui_imports(monkeypatch):
    import multiprocessing
    import sys
    source = source_tree('instock_MonitorTK.py')
    prefix = []
    for node in source.body:
        if isinstance(node, ast.ImportFrom) and node.module == 'safe_copy':
            break
        prefix.append(node)
    monkeypatch.setattr(sys, 'argv', ['app.exe'])
    monkeypatch.setattr(threading, 'stack_size', lambda *_: None)
    monkeypatch.setitem(__import__('os').environ, 'QT_LOGGING_RULES', '')
    dispatch = Mock()
    monkeypatch.setattr(multiprocessing, 'freeze_support', dispatch)
    namespace = {'__name__': '__main__'}
    exec(compile(ast.Module(body=prefix, type_ignores=[]), 'instock_MonitorTK.py', 'exec'), namespace)
    dispatch.assert_called_once_with()
    assert callable(namespace['init_manager_process'])


def test_pyinstaller_fork_restores_dpi_before_dispatch(monkeypatch):
    import multiprocessing
    import sys
    import types
    import pytest
    source = source_tree('instock_MonitorTK.py')
    prefix = []
    for node in source.body:
        if isinstance(node, ast.ImportFrom) and node.module == 'safe_copy':
            break
        prefix.append(node)
    calls = []
    fake_dpi = types.ModuleType('dpi_utils')
    fake_dpi.set_process_dpi_awareness = lambda: calls.append('dpi')
    monkeypatch.setitem(sys.modules, 'dpi_utils', fake_dpi)
    monkeypatch.setattr(sys, 'argv', ['app.exe', '--multiprocessing-fork', 'pipe_handle=1'])
    monkeypatch.setattr(threading, 'stack_size', lambda *_: None)
    monkeypatch.setitem(__import__('os').environ, 'QT_LOGGING_RULES', '')
    def dispatch():
        calls.append('spawn')
        raise RuntimeError('spawn entered')
    monkeypatch.setattr(multiprocessing, 'freeze_support', dispatch)
    with pytest.raises(RuntimeError, match='spawn entered'):
        exec(compile(ast.Module(body=prefix, type_ignores=[]), 'instock_MonitorTK.py', 'exec'),
             {'__name__': '__main__'})
    assert calls == ['dpi', 'spawn']


def test_emotion_daily_reset_preserves_other_codes_and_avoids_full_set_scans():
    from typing import Optional

    class CountedAlerts(set):
        def __init__(self, *args):
            super().__init__(*args)
            self.iterations = 0

        def __iter__(self):
            self.iterations += 1
            return super().__iter__()

    tracker = SimpleNamespace()
    init = method('realtime_data_service.py', 'IntradayEmotionTracker', '__init__', deque=deque)
    init(tracker)
    old_alerts = CountedAlerts({'000999_20261116_10_BUY_普通', '009999_20261116_10_BUY_普通'})
    tracker._sbc_alert_set = old_alerts
    tracker._sbc_alert_codes = {'000999', '009999'}
    df = pd.DataFrame({'code': [f'{i:06d}' for i in range(1000)],
                       'trade': 10., 'volume': 1., 'vol': 100., 'percent': 0.,
                       'time': '2026-11-17 09:30:00'})
    baseline = SimpleNamespace(get_all_baselines=lambda: {}, get_all_baseline_details=lambda: {},
                               get_anchor=lambda _code: None)
    log = Mock()
    update = method('realtime_data_service.py', 'IntradayEmotionTracker', 'update_batch',
                    Optional=Optional, DailyEmotionBaseline=object,
                    datetime=datetime.datetime, logger=log)
    update(tracker, df, baseline)
    log.error.assert_not_called()
    assert tracker._sbc_alert_set == {'009999_20261116_10_BUY_普通'}
    assert tracker._sbc_alert_codes == {'009999'}
    assert old_alerts.iterations == 1
    assert len(tracker.scores) == 1000
    clear = method('realtime_data_service.py', 'IntradayEmotionTracker', 'clear')
    clear(tracker)
    assert not tracker._sbc_alert_set and not tracker._sbc_alert_codes


def test_signal_batch_identity_reuses_by_code_and_advances_for_new_high():
    from stock_logic_utils import RealtimeSignalManager
    manager = RealtimeSignalManager()
    frame = pd.DataFrame({'code': ['000001', '000002'], 'now': [10., 20.],
                          'volume': [100., 200.], 'high': [10., 20.], 'low': [9., 19.]})
    frame.attrs.update(quote_batch_id=('session', '2026-11-25', 'all', 1), quote_track='d')
    manager.update_signals(frame.iloc[:1].copy())
    manager.update_signals(frame.iloc[::-1].copy())
    assert (manager.state_df['vol_ptr'] == 2).all()
    frame.attrs['quote_batch_id'] = ('session', '2026-11-25', 'all', 2)
    frame.loc[0, 'high'] = 11.
    manager.update_signals(frame.copy())
    assert manager.state_df.loc['000001', 'today_high'] == 11.
    assert (manager.state_df['vol_ptr'] == 3).all()


def test_signal_batch_identity_keeps_period_tracks_separate():
    from stock_logic_utils import RealtimeSignalManager
    manager = RealtimeSignalManager()
    frame = pd.DataFrame({'code': ['000001'], 'now': [10.], 'volume': [100.],
                          'high': [10.], 'low': [9.]})
    frame.attrs.update(quote_batch_id=('session', '2026-11-25', 'all', 1), quote_track='d')
    manager.update_signals(frame.copy())
    frame.attrs['quote_track'] = 'w'
    frame['high'] = 12.
    manager.update_signals(frame.copy())
    assert manager._state_dfs['d'].loc['000001', 'today_high'] == 10.
    assert manager._state_dfs['w'].loc['000001', 'today_high'] == 12.


def test_signal_batch_rejects_late_same_session():
    import pytest
    from stock_logic_utils import RealtimeSignalManager
    manager = RealtimeSignalManager()
    frame = pd.DataFrame({'code': ['000001'], 'now': [10.], 'volume': [100.],
                          'high': [10.], 'low': [9.]})
    frame.attrs.update(quote_batch_id=('session', '2026-11-25', 'all', 2), quote_track='d')
    manager.update_signals(frame.copy())
    frame.attrs['quote_batch_id'] = ('session', '2026-11-25', 'all', 1)
    with pytest.raises(ValueError, match='out-of-order signal batch'):
        manager.update_signals(frame.copy())
    assert manager.state_df.loc['000001', 'vol_ptr'] == 2


def test_publisher_distinguishes_batch_identity_and_unmarked_inputs(monkeypatch):
    import realtime_data_service as rds
    monkeypatch.setattr(rds.cct, 'get_work_time_duration', lambda: True)
    monkeypatch.setattr(rds.cct, 'get_trade_date_status', lambda: True)
    pub = rds.DataPublisher.__new__(rds.DataPublisher)
    pub.simulation_mode = True
    pub._code_to_name = {}
    pub.emotion_tracker = Mock()
    pub.emotion_baseline = Mock()
    pub.emotion_baseline.get_last_calc_date.return_value = '2026-11-25'
    pub.emotion_baseline._initial_calc_done = True
    pub.kline_cache = Mock()
    pub.kline_cache.get_v_reversal_pool.return_value = set()
    pub.subscribers = {}
    pub.racing_detector = None
    pub._last_update_date = None
    pub.update_count = pub.data_version = pub.total_rows_processed = 0
    pub.verbose = False
    pub.batch_rates_dq = deque(maxlen=10)
    pub.save_cache = Mock()
    frame = pd.DataFrame({'code': ['000001'], 'name': ['stock'], 'trade': [10.],
                          'volume': [100.], 'high': [10.]})
    frame.attrs['quote_batch_id'] = ('session', '2026-11-25', 'all', 1)
    pub._apply_batch(frame.copy())
    pub._apply_batch(frame.copy())
    frame.attrs['quote_batch_id'] = ('session', '2026-11-25', 'all', 2)
    frame['high'] = 11.
    pub._apply_batch(frame.copy())
    frame.attrs.clear()
    pub._apply_batch(frame.copy())
    pub._apply_batch(frame.copy())
    assert pub.update_count == 4
    assert pub.kline_cache.update_batch.call_count == 4
    frame.attrs['quote_batch_id'] = ('session', '2026-11-25', 'all', 3)
    pub.emotion_tracker.update_batch.side_effect = RuntimeError('injected partial failure')
    before = pub.emotion_tracker.update_batch.call_count
    assert pub._apply_batch(frame.copy()) is False
    assert pub._apply_batch(frame.copy()) is False
    assert pub.emotion_tracker.update_batch.call_count == before + 1


def test_ordered_business_associates_results_without_mutating_raw_frame():
    queue = object()
    owner = SimpleNamespace(queue=queue, _market_business_lock=threading.Lock(),
                            _market_business_results_lock=threading.Lock(),
                            _market_business_results={})
    owner._sanitize_market_frame = method('instock_MonitorTK.py', 'StockMonitorApp', '_sanitize_market_frame')
    def detect(frame):
        frame = frame.set_index('code', drop=False)
        frame['signal_strength'] = 7
        frame['signal'] = 'BUY_N'
        frame['emotion'] = '乐观'
        return frame
    process = method('instock_MonitorTK.py', 'StockMonitorApp', '_process_ordered_market_frame',
                     detect_signals=detect)
    service = SimpleNamespace(is_ready=True, update_batch=Mock(return_value=True),
                              get_emotion_scores=lambda codes: {code: 65 for code in codes})
    raw = pd.DataFrame({'code': ['000001'], 'name': ['test'], 'trade': [10.]})
    raw.attrs['quote_batch_id'] = ('session', '2026-11-25', 'all', 1)
    original = raw.copy(deep=True)
    assert process(owner, raw, service, queue)
    pd.testing.assert_frame_equal(raw, original)
    result = owner._market_business_results[raw.attrs['quote_batch_id']]
    assert result.loc['000001', 'emotion'] == '乐观'
    assert result.loc['000001', 'emotion_status'] == 65
    assert not process(owner, raw, service, object())


def test_ordered_pause_is_skipped_without_changing_legacy_result():
    from realtime_data_service import DataPublisher
    pub = DataPublisher.__new__(DataPublisher)
    pub.simulation_mode = False
    pub.paused = True
    pub.emotion_baseline = SimpleNamespace(get_last_calc_date=lambda: '2026-11-25')
    raw = pd.DataFrame({'code': ['000001'], 'trade': [10.]})
    assert pub._apply_batch(raw) is False
    raw.attrs.update(ordered_recovery_input=True, quote_batch_id=('s', '2026-11-25', 'all', 1))
    assert pub._apply_batch(raw) == 'skipped'


def test_ordered_skipped_frame_is_acknowledged_and_failure_is_not():
    owner = SimpleNamespace(queue=object(), _market_business_lock=threading.Lock(),
                            _market_business_results_lock=threading.Lock(), _market_business_results={})
    owner._sanitize_market_frame = method('instock_MonitorTK.py', 'StockMonitorApp', '_sanitize_market_frame')
    def detect(frame):
        frame = frame.set_index('code', drop=False)
        frame['signal_strength'], frame['signal'], frame['emotion'] = 0, '', '中性'
        return frame
    process = method('instock_MonitorTK.py', 'StockMonitorApp', '_process_ordered_market_frame',
                     detect_signals=detect)
    service = SimpleNamespace(update_batch=Mock(side_effect=['skipped', False]),
                              get_emotion_scores=lambda codes: {code: 50 for code in codes})
    frame = pd.DataFrame({'code': ['000001'], 'trade': [10.]})
    frame.attrs['quote_batch_id'] = ('s', '2026-11-25', 'all', 1)
    assert process(owner, frame, service, owner.queue)
    assert owner._market_business_watermark == frame.attrs['quote_batch_id']
    frame.attrs['quote_batch_id'] = ('s', '2026-11-25', 'all', 2)
    assert not process(owner, frame, service, owner.queue)
    assert owner._market_business_watermark[-1] == 1
    assert owner._market_business_continuity_broken


def test_ordered_restart_waits_for_inflight_business():
    lock = threading.Lock()
    lock.acquire()
    old_queue = object()
    owner = SimpleNamespace(proc=None, queue=old_queue, _market_business_lock=lock)
    start = method('instock_MonitorTK.py', 'StockMonitorApp', '_start_process')
    try:
        import pytest
        with pytest.raises(RuntimeError, match='restart deferred'):
            start(owner)
        assert owner.queue is old_queue
    finally:
        lock.release()


def test_ordered_cold_subscription_waits_before_next_tick():
    from bidding_momentum_detector import BiddingMomentumDetector
    entered, release, completed = threading.Event(), threading.Event(), threading.Event()
    callbacks = {}
    def subscribe(code, callback):
        entered.set()
        assert release.wait(2)
        callbacks[code] = callback
    service = SimpleNamespace(subscribe=subscribe)
    detector = BiddingMomentumDetector(service, lazy_load=True, silent_mode=True)
    detector._evaluate_code = Mock()
    detector.register_codes(pd.DataFrame({'code': ['000001'], 'name': ['test'], 'trade': [10.]}))
    assert entered.wait(1)
    result = []
    def wait():
        result.append(detector.wait_for_subscriptions(timeout=2))
        completed.set()
    worker = threading.Thread(target=wait)
    worker.start()
    assert not completed.wait(0.05)
    release.set()
    worker.join(2)
    try:
        assert result == [True]
        callbacks['000001']('000001', {'close': 11., 'high': 11., 'low': 10., 'volume': 100., 'time': 1})
        detector._evaluate_code.assert_called_once_with('000001')
    finally:
        detector._stop_event.set()
        detector._subscribe_queue.put(None)
        detector._async_sector_agg_queue.put(None)
        detector._subscribe_thread.join(2)
        detector._async_sector_agg_thread.join(2)


def test_ordered_subscription_failure_is_reported():
    from bidding_momentum_detector import BiddingMomentumDetector
    service = SimpleNamespace(subscribe=Mock(side_effect=[RuntimeError('subscription failed'), None]))
    detector = BiddingMomentumDetector(service, lazy_load=True, silent_mode=True)
    frame = pd.DataFrame({'code': ['000001'], 'name': ['test'], 'trade': [10.]})
    detector.register_codes(frame)
    try:
        assert detector.wait_for_subscriptions(timeout=2) is False
        detector.register_codes(frame)
        assert detector.wait_for_subscriptions(timeout=2) is True
        assert service.subscribe.call_count == 2
        assert '000001' in detector._subscribed
    finally:
        detector._stop_event.set()
        detector._subscribe_queue.put(None)
        detector._async_sector_agg_queue.put(None)
        detector._subscribe_thread.join(2)
        detector._async_sector_agg_thread.join(2)


def test_business_completion_forces_reread_when_ui_refresh_already_pending():
    from queue import Queue
    owner = SimpleNamespace(_bus_ui_refresh_lock=threading.Lock(),
                            _bus_ui_refresh_pending=False, _last_ui_bus_version=7,
                            tk_dispatch_queue=Queue())
    versions = []
    owner.update_tree = lambda: versions.append(owner._last_ui_bus_version)
    callback = method('instock_MonitorTK.py', 'StockMonitorApp', '_on_bus_data_ready')
    callback(owner, 7)
    callback(owner, 7, force=True)
    assert owner.tk_dispatch_queue.qsize() == 1
    owner.tk_dispatch_queue.get_nowait()()
    assert versions == [0]


def test_ordered_signal_projection_matches_full_frame():
    from stock_logic_utils import RealtimeSignalManager
    wide_manager, narrow_manager = RealtimeSignalManager(), RealtimeSignalManager()
    def detect(manager, frame):
        frame = manager.update_signals(frame.copy())
        frame['emotion'] = '中性'
        frame.loc[frame['volume'] > 1.2, 'emotion'] = '乐观'
        frame.loc[frame['volume'] < 0.8, 'emotion'] = '悲观'
        return frame
    owner = SimpleNamespace(queue=object(), _market_business_lock=threading.Lock(),
                            _market_business_results_lock=threading.Lock(), _market_business_results={})
    owner._sanitize_market_frame = method('instock_MonitorTK.py', 'StockMonitorApp', '_sanitize_market_frame')
    process = method('instock_MonitorTK.py', 'StockMonitorApp', '_process_ordered_market_frame',
                     detect_signals=lambda frame: detect(narrow_manager, frame))
    service = SimpleNamespace(update_batch=Mock(return_value=True),
                              get_emotion_scores=lambda codes: {code: 65 for code in codes})
    for seq, price in enumerate((10., 10.5, 10.1), 1):
        raw = pd.DataFrame({'code': ['000001'], 'name': ['test'], 'now': [price],
                            'open': [10.], 'high': [price], 'low': [9.9], 'volume': [1.5],
                            'lastp1d': [10.], 'ratio': [1.1], 'prev_signal': ['BUY_N'],
                            'unrelated': [seq]})
        raw.attrs.update(quote_batch_id=('session', '2026-11-25', 'all', seq), quote_track='d')
        full = owner._sanitize_market_frame(raw)
        full['emotion_status'] = pd.Series(65, index=full.index).astype(int)
        expected = detect(wide_manager, full)[['signal_strength', 'signal', 'emotion_status', 'emotion']]
        assert process(owner, raw, service, owner.queue)
        assert service.update_batch.call_args.args[0]['unrelated'].iloc[0] == seq
        pd.testing.assert_frame_equal(owner._market_business_results[raw.attrs['quote_batch_id']], expected)
    pd.testing.assert_frame_equal(wide_manager.state_df, narrow_manager.state_df)


def test_twap_cache_retains_private_narrow_generation_on_failure(monkeypatch):
    import realtime_data_service as rds
    cache = rds.MinuteKlineCache.__new__(rds.MinuteKlineCache)
    cache._lock = threading.RLock()
    cache._v_reversal_pool = set()
    cache.verbose = False
    cache.enable_auto_cleanup = cache.enable_auto_channel_add = False
    def derive(frame, strict=False):
        assert frame.attrs['metadata'] == {'value': [1]}
        frame['nclose'] = frame['close'] + 1
        return frame
    monkeypatch.setattr(cache, '_attach_multiday_twap_to_df', derive)
    raw = pd.DataFrame({'code': ['000001'], 'close': [10.], 'category': [['original']],
                        'unrelated_wide': [42.]})
    raw.attrs['metadata'] = {'value': [1]}
    cache.set_df_all_cache(raw)
    previous = cache._df_all_cache
    assert raw.loc[0, 'nclose'] == 11.
    assert 'unrelated_wide' not in previous.columns
    raw.at[0, 'category'].append('changed')
    raw.attrs['metadata']['value'].append(2)
    raw.index.name = 'changed'
    assert previous.at[0, 'category'] == ['original']
    assert previous.attrs['metadata']['value'] == [1]
    assert previous.index.name is None
    def fail(frame, strict=False):
        raise ValueError('injected')
    monkeypatch.setattr(cache, '_attach_multiday_twap_to_df', fail)
    cache.set_df_all_cache(raw)
    assert cache._df_all_cache is previous


def test_twap_cache_older_completion_cannot_replace_newer(monkeypatch):
    import realtime_data_service as rds
    cache = rds.MinuteKlineCache.__new__(rds.MinuteKlineCache)
    cache._lock = threading.RLock()
    cache._v_reversal_pool = set()
    cache.verbose = False
    cache.enable_auto_cleanup = cache.enable_auto_channel_add = False
    entered, release = threading.Event(), threading.Event()
    def derive(frame, strict=False):
        if frame['close'].iloc[0] == 10.:
            entered.set()
            assert release.wait(2)
        frame['nclose'] = frame['close']
        return frame
    monkeypatch.setattr(cache, '_attach_multiday_twap_to_df', derive)
    older = pd.DataFrame({'code': ['000001'], 'close': [10.]})
    newer = pd.DataFrame({'code': ['000001'], 'close': [20.]})
    worker = threading.Thread(target=cache.set_df_all_cache, args=(older,))
    try:
        worker.start()
        assert entered.wait(1)
        cache.set_df_all_cache(newer)
    finally:
        release.set()
        worker.join(2)
    assert not worker.is_alive()
    assert cache._df_all_cache['close'].iloc[0] == 20.


def test_emotion_daily_reset_uses_index_and_preserves_other_alerts():
    from typing import Optional

    class CountedAlerts(set):
        def __init__(self, *args):
            super().__init__(*args)
            self.iterations = 0
        def __iter__(self):
            self.iterations += 1
            return super().__iter__()

    tracker = SimpleNamespace()
    method('realtime_data_service.py', 'IntradayEmotionTracker', '__init__', deque=deque)(tracker)
    keys = {f'{i:06d}_20261116_10_{action}_普通' for i in range(1000) for action in ('BUY', 'SELL')}
    keep = '009999_20261116_10_BUY_普通'
    original = CountedAlerts(keys | {keep})
    tracker._sbc_alert_set = original
    tracker._sbc_alert_codes = {f'{i:06d}' for i in range(1000)} | {'009999'}
    frame = pd.DataFrame({'code': [f'{i:06d}' for i in range(1000)], 'trade': 10.,
                          'volume': 1., 'vol': 100., 'percent': 0., 'time': '2026-11-17 09:30:00'})
    baseline = SimpleNamespace(get_all_baselines=lambda: {}, get_all_baseline_details=lambda: {},
                               get_anchor=lambda _code: None)
    logger = Mock()
    update = method('realtime_data_service.py', 'IntradayEmotionTracker', 'update_batch',
                    Optional=Optional, DailyEmotionBaseline=object, datetime=datetime.datetime, logger=logger)
    update(tracker, frame, baseline)
    logger.error.assert_not_called()
    assert tracker._sbc_alert_set == {keep}
    assert tracker._sbc_alert_codes == {'009999'}
    assert original.iterations == 1


def test_emotion_daily_reset_preserves_prefix_semantics_for_codes_with_underscores():
    from typing import Optional
    tracker = SimpleNamespace()
    method('realtime_data_service.py', 'IntradayEmotionTracker', '__init__', deque=deque)(tracker)
    tracker._sbc_alert_set = {'0a_b12_20261116_10_BUY_普通', '000002_20261116_10_SELL_高'}
    tracker._sbc_alert_codes = {'0a_b12', '000002'}
    frame = pd.DataFrame({'code': ['0a_b12'], 'trade': [10.], 'volume': [1.],
                          'vol': [100.], 'percent': [0.], 'time': ['2026-11-17 09:30:00']})
    baseline = SimpleNamespace(get_all_baselines=lambda: {}, get_all_baseline_details=lambda: {},
                               get_anchor=lambda _code: None)
    logger = Mock()
    update = method('realtime_data_service.py', 'IntradayEmotionTracker', 'update_batch',
                    Optional=Optional, DailyEmotionBaseline=object, datetime=datetime.datetime, logger=logger)
    update(tracker, frame, baseline)
    logger.error.assert_not_called()
    assert tracker._sbc_alert_set == {'000002_20261116_10_SELL_高'}
    assert tracker._sbc_alert_codes == {'000002'}


def test_emotion_alert_dedupe_tracks_signals_and_next_day_reset(monkeypatch):
    import sys
    import types
    from typing import Optional
    published = []
    signal_module = types.ModuleType('signal_bus')
    signal_module.SignalBus = type('FakeSignalBus', (), {
        'EVENT_PATTERN': 'pattern', 'publish': lambda self, **kw: published.append(kw)})
    hub_module = types.ModuleType('signal_grading_hub')
    hub_module.get_signal_grading_hub = lambda: SimpleNamespace(_simulation_mode=True)
    monkeypatch.setitem(sys.modules, 'signal_bus', signal_module)
    monkeypatch.setitem(sys.modules, 'signal_grading_hub', hub_module)
    tracker = SimpleNamespace()
    method('realtime_data_service.py', 'IntradayEmotionTracker', '__init__', deque=deque)(tracker)
    anchors = {'last_close': 10., 'last_low': 9., 'ma60': 9., 'hmax60': 10.2}
    state = {'enabled': True}
    baseline = SimpleNamespace(get_all_baselines=lambda: {}, get_all_baseline_details=lambda: {},
        get_anchor=lambda _code: anchors if state['enabled'] else None, get_sector_of_code=lambda _code: '')
    log = Mock()
    update = method('realtime_data_service.py', 'IntradayEmotionTracker', 'update_batch',
                    Optional=Optional, DailyEmotionBaseline=object, datetime=datetime.datetime, logger=log)
    def frame(price, at):
        return pd.DataFrame({'code': ['000001'], 'trade': [price], 'volume': [3.], 'vol': [1000.],
                             'percent': [10. if price > 10 else -10.], 'avg_price': [10.],
                             'open': [10.], 'high': [11.], 'low': [8.], 'ma60': [9.], 'time': [at]})
    buy = frame(11., '2026-11-16 10:00:00')
    update(tracker, buy, baseline)
    update(tracker, buy, baseline)
    assert len(published) == 1
    update(tracker, frame(8., '2026-11-16 11:00:00'), baseline)
    assert len(published) == 2
    assert len(tracker._sbc_alert_set) == 2
    state['enabled'] = False
    update(tracker, frame(10., '2026-11-17 10:00:00'), baseline)
    log.error.assert_not_called()
    assert not tracker._sbc_alert_set and not tracker._sbc_alert_codes




def test_emotion_mapping_snapshot_during_concurrent_change(monkeypatch):
    import realtime_data_service as rds
    import strategy_config

    mapping = {'trade': 'trade', 'percent': 'old_pct'}
    monkeypatch.setitem(strategy_config.COLUMN_MAPPING, 'REALTIME', mapping)
    frame = pd.DataFrame({'code': ['000001'], 'trade': [10.], 'volume': [1.],
                          'old_pct': [1.], 'new_pct': [7.]})
    selected, changed = threading.Event(), threading.Event()
    original_getitem = pd.DataFrame.__getitem__
    worker_id = []
    def blocked_getitem(self, key):
        if threading.get_ident() in worker_id and isinstance(key, str) and key == 'trade' and not selected.is_set():
            selected.set()
            assert changed.wait(5)
        return original_getitem(self, key)
    monkeypatch.setattr(pd.DataFrame, '__getitem__', blocked_getitem)
    actual = rds.IntradayEmotionTracker()
    results = []
    def run():
        worker_id.append(threading.get_ident())
        results.append(actual.update_batch(frame))
    worker = threading.Thread(target=run)
    worker.start()
    assert selected.wait(5)
    mapping['percent'] = 'new_pct'
    changed.set()
    worker.join(5)
    assert not worker.is_alive() and results == [True]
    first_score = actual.scores.copy()
    reference = rds.IntradayEmotionTracker()
    mapping['percent'] = 'old_pct'
    assert reference.update_batch(frame)
    assert first_score == reference.scores
    mapping['percent'] = 'new_pct'
    assert actual.update_batch(frame)
    assert reference.update_batch(frame)
    assert actual.scores == reference.scores
    assert actual.scores != first_score


def test_ordered_source_time_naive_is_shanghai_and_priority():
    import realtime_data_service as rds
    frame = pd.DataFrame({'time': ['2026-11-25 09:31:02'],
                          'ticktime': ['2026-11-25 10:31:02']})
    frame.attrs['quote_batch_id'] = ('s', '2026-11-25', 'all', 1)
    assert rds._ordered_source_times(frame) == [pd.Timestamp('2026-11-25 09:31:02', tz='Asia/Shanghai').timestamp()]


def test_ordered_ticktime_drives_per_stock_tracker_events(monkeypatch):
    import realtime_data_service as rds
    import signal_bus
    import strategy_config
    monkeypatch.setitem(strategy_config.COLUMN_MAPPING, 'REALTIME', {})
    bus = Mock()
    bus_type = Mock(return_value=bus)
    bus_type.EVENT_PATTERN = 'PATTERN'
    monkeypatch.setattr(signal_bus, 'SignalBus', bus_type)
    codes = ['000001', '000002']
    baseline = rds.DailyEmotionBaseline()
    baseline._baselines = dict.fromkeys(codes, 55.)
    baseline._structural_anchors = {c: {'last_close': 9., 'last_low': 8.8, 'ma60': 9.,
                                        'hmax': 9.8, 'max5': 9.7, 'y_high': 9.5,
                                        'p_high': 9.4} for c in codes}
    raw = pd.DataFrame({'code': codes, 'trade': [10., 10.1], 'vol': [100., 200.],
                        'volume': [2.1, 2.2], 'percent': [6., 6.], 'open': [9.5]*2,
                        'avg_price': [9.9]*2, 'ma60': [9.]*2, 'high': [10.2]*2,
                        'low': [9.5]*2, 'ticktime': ['2026-11-25 10:01:00', '2026-11-25 10:02:00']})
    raw.attrs.update(ordered_recovery_input=True, quote_batch_id=('s', '2026-11-25', 'all', 1))
    source = rds._ordered_source_times(raw)
    frame = raw.copy()
    frame['ordered_source_timestamp'] = source
    tracker = rds.IntradayEmotionTracker()
    assert tracker.update_batch(frame, baseline)
    events = {c.kwargs['payload']['code']: c.kwargs['payload']['ts'] for c in bus.publish.call_args_list}
    assert events == dict(zip(codes, source))
    assert 'ordered_source_timestamp' not in raw


def test_ordered_source_time_rejects_missing_cross_day_and_unproven_clock():
    import pytest
    import realtime_data_service as rds
    frame = pd.DataFrame({'ticktime': ['2026-11-25 09:30:00', None]})
    frame.attrs['quote_batch_id'] = ('s', '2026-11-25', 'all', 1)
    for values in (['2026-11-25 09:30:00', None], ['2026-11-25 09:30:00', '2026-11-24 09:30:00'],
                   ['2026-11-25 09:30:00', '09:30:00']):
        frame['ticktime'] = values
        with pytest.raises(ValueError):
            rds._ordered_source_times(frame)
    frame['dt'] = ['2026-11-25', '2026-11-25']
    assert len(rds._ordered_source_times(frame)) == 2


def test_ordered_publisher_source_time_is_shared_and_raw_unchanged(monkeypatch):
    import realtime_data_service as rds
    monkeypatch.setattr(rds.cct, 'get_work_time_duration', lambda: True)
    monkeypatch.setattr(rds.cct, 'get_trade_date_status', lambda: True)
    pub = rds.DataPublisher.__new__(rds.DataPublisher)
    pub.simulation_mode = True
    pub._code_to_name = {}
    pub.emotion_tracker = Mock()
    pub.emotion_baseline = Mock()
    pub.emotion_baseline.get_last_calc_date.return_value = '2026-11-25'
    pub.emotion_baseline._initial_calc_done = True
    pub.kline_cache = Mock()
    pub.kline_cache.get_v_reversal_pool.return_value = set()
    pub.subscribers = {}
    pub.racing_detector = None
    pub._last_update_date = None
    pub.update_count = pub.data_version = pub.total_rows_processed = 0
    pub.verbose = False
    pub.batch_rates_dq = deque(maxlen=10)
    pub.save_cache = Mock()
    raw = pd.DataFrame({'code': ['000001', '000002'], 'name': ['a', 'b'], 'trade': [10., 11.],
                        'ticktime': ['2026-11-25 09:31:01', '2026-11-25 09:32:02']})
    raw['extension'] = pd.array([1, None], dtype='Int64')
    raw.attrs.update(ordered_recovery_input=True, quote_batch_id=('s', '2026-11-25', 'all', 1))
    original = raw.copy(deep=True)
    assert pub._apply_batch(raw) is True
    emotion = pub.emotion_tracker.update_batch.call_args.args[0]
    kline = pub.kline_cache.update_batch.call_args.args[0]
    assert emotion['ordered_source_timestamp'].tolist() == rds._ordered_source_times(raw)
    assert emotion is kline
    pd.testing.assert_frame_equal(raw, original)
    assert pub._apply_batch(raw) is True
    assert pub.emotion_tracker.update_batch.call_count == 1
    pd.testing.assert_frame_equal(raw, original)
    bad = raw.copy()
    bad.attrs['quote_batch_id'] = ('s', '2026-11-25', 'all', 2)
    bad.loc[1, 'ticktime'] = None
    assert pub._apply_batch(bad) is True
    assert pub.emotion_tracker.update_batch.call_count == 2
    assert pub.emotion_tracker.update_batch.call_args.args[0]['code'].tolist() == ['000001']
    assert pub._ordered_source_exclusions[2] == (('000002', 'missing'),)
    bad.attrs['quote_batch_id'] = ('s', '2026-11-25', 'all', 3)
    bad['ticktime'] = None
    assert pub._apply_batch(bad) is False


def test_ordered_kline_uses_per_stock_source_time(monkeypatch):
    import realtime_data_service as rds
    cache = rds.MinuteKlineCache(max_len=10, simulation_mode=True)
    monkeypatch.setattr(cache, 'set_df_all_cache', Mock(return_value=True))
    update = Mock()
    monkeypatch.setattr(cache, '_update_internal', update)
    raw = pd.DataFrame({'code': ['000001', '000002'], 'trade': [10., 11.], 'volume': [100., 200.],
                        'ticktime': ['2026-11-25 09:31:01', '2026-11-25 10:32:02']})
    raw.attrs.update(ordered_recovery_input=True, quote_batch_id=('s', '2026-11-25', 'all', 1))
    expected = rds._ordered_source_times(raw)
    frame = raw.copy()
    frame['ordered_source_timestamp'] = expected
    assert cache.update_batch(frame, {}) is True
    assert [call.args[3] for call in update.call_args_list] == [int(t - t % 60) for t in expected]
    assert [call.kwargs['hhmm'] for call in update.call_args_list] == [931, 1032]


def test_ordered_display_does_not_replace_cache():
    tree = source_tree('instock_MonitorTK.py')
    cls = next(n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == 'StockMonitorApp')
    fn = next(n for n in cls.body if isinstance(n, ast.FunctionDef) and n.name == '_run_compute_async')
    conditions = [node for node in ast.walk(fn) if isinstance(node, ast.If)]
    cache_if = next(node for node in conditions if ast.unparse(node.test) == 'cache is not None'
                    and 'set_df_all_cache' in ast.unparse(node))
    strategy_if = next(node for node in conditions if ast.unparse(node.test) == 'not full_df.empty'
                       and '_run_live_strategy_process' in ast.unparse(node))
    old = pd.DataFrame({'code': ['000001', '000002'], 'trade': [10., 11.]})
    old.attrs['quote_batch_id'] = ('s', '2026-11-25', 'all', 1)
    old.attrs['quote_track'] = 'd'
    newer = old.copy()
    newer.attrs['quote_batch_id'] = ('s', '2026-11-25', 'all', 2)
    cache = SimpleNamespace(_lock=threading.RLock(), _df_all_cache=newer,
                            attach_multiday_twap_to_df=Mock(), set_df_all_cache=Mock())
    result = pd.DataFrame(index=['000001'])
    result.attrs['ordered_excluded_codes'] = (('000002', 'cross_day'),)
    owner = SimpleNamespace(_run_live_strategy_process=Mock())
    namespace = {'cache': cache, 'full_df': old, 'full_df_res': None, 'pd': pd,
                 'self': owner, 'ordered_business_complete': True, 'business_result': result,
                 'logger': Mock()}
    for statement in (cache_if, strategy_if):
        exec(compile(ast.fix_missing_locations(ast.Module(body=[statement], type_ignores=[])),
                     'actual_compute_branch', 'exec'), namespace)
    cache.set_df_all_cache.assert_not_called()
    cache.attach_multiday_twap_to_df.assert_called_once_with(old)
    assert cache._df_all_cache is newer
    assert owner._run_live_strategy_process.call_args.args[0] is old


def test_ordered_manual_strategy_dispatch_excludes_invalid_codes():
    dispatch = method('instock_MonitorTK.py', 'StockMonitorApp', '_run_live_strategy_process')
    frame = pd.DataFrame({'code': ['000001', '000002'], 'trade': [10., 11.]})
    frame.attrs['ordered_excluded_codes'] = (('000002', 'cross_day'),)
    original = frame.copy(deep=True)
    engine = SimpleNamespace(process_data=Mock())
    owner = SimpleNamespace(df_all=frame, live_strategy=engine, executor=None)
    dispatch(owner, manual_scan=True)
    sent = engine.process_data.call_args
    assert sent.args[0]['code'].tolist() == ['000001']
    assert sent.kwargs['manual_scan'] is True
    pd.testing.assert_frame_equal(frame, original)
    frame.attrs.clear()
    dispatch(owner, manual_scan=True)
    assert engine.process_data.call_args.args[0]['code'].tolist() == ['000001', '000002']


def test_ordered_partial_signal_projection_preserves_raw_and_watermark():
    q = object()
    owner = SimpleNamespace(queue=q, _market_business_lock=threading.Lock(),
                            _market_business_results_lock=threading.Lock(), _market_business_results={})
    owner._sanitize_market_frame = method('instock_MonitorTK.py', 'StockMonitorApp', '_sanitize_market_frame')
    batch = ('s', '2026-11-25', 'all', 1)
    service = SimpleNamespace(update_batch=Mock(return_value=True),
                              _ordered_source_exclusions=(batch, (1,), (('000002', 'cross_day'),)),
                              get_emotion_scores=lambda codes: dict.fromkeys(codes, 65))
    def detect(frame):
        assert frame['code'].tolist() == ['000001']
        frame = frame.set_index('code', drop=False)
        frame['signal_strength'], frame['signal'], frame['emotion'] = 7, 'BUY_N', '中性'
        return frame
    process = method('instock_MonitorTK.py', 'StockMonitorApp', '_process_ordered_market_frame',
                     detect_signals=detect)
    raw = pd.DataFrame({'code': ['000001', '000002'], 'name': ['a', 'b'], 'trade': [10., 11.],
                        'extra': pd.array([1, None], dtype='Int64')})
    raw.attrs['quote_batch_id'] = batch
    original = raw.copy(deep=True)
    assert process(owner, raw, service, q)
    pd.testing.assert_frame_equal(raw, original)
    assert owner._market_business_watermark == batch
    assert not owner._market_business_continuity_broken
    assert owner._market_business_results[batch].attrs['ordered_excluded_codes'] == (('000002', 'cross_day'),)
