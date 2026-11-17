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
