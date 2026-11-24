import os
import gzip
import json
from pathlib import Path
from types import SimpleNamespace

from ats import bounded_evaluation_store as archive_cache
from ats.shutdown import ShutdownDrain
from ats.storage_archive import write_json_gzip
import threading
import time

import numpy as np
import pandas as pd
import pytest

from ats.frame_merge import merge_sparse_frame
from ats.request_gate import RequestGate


def test_display_projection_is_detached_from_canonical_writers():
    from types import SimpleNamespace
    from ats.ledger_update_service import LedgerUpdateService
    ledger = SimpleNamespace(_mutation_lock=threading.RLock(),
                             entries={'600000': SimpleNamespace(latest_price=10., facts={'qty': 100})})
    universe = SimpleNamespace(radar_pool={'600000': {'price': 10.}}, watch_pool={}, trade_pool={})
    entries, pools = LedgerUpdateService(ledger).capture_projection(universe)
    ledger.entries['600000'].facts['qty'] = 200
    universe.radar_pool['600000']['price'] = 20.
    entries['600000'].latest_price = 30.
    assert entries['600000'].facts['qty'] == 100
    assert pools['radar_pool']['600000']['price'] == 10.
    assert ledger.entries['600000'].latest_price == 10.


def test_display_projection_waits_for_complete_writer_transaction():
    from types import SimpleNamespace
    from ats.ledger_update_service import LedgerUpdateService
    ledger = SimpleNamespace(_mutation_lock=threading.RLock(), entries={'price': 10., 'qty': 100})
    universe = SimpleNamespace(radar_pool={}, watch_pool={}, trade_pool={})
    started, captured = threading.Event(), threading.Event()
    results = []
    def capture():
        started.set()
        results.append(LedgerUpdateService(ledger).capture_projection(universe)[0])
        captured.set()
    with ledger._mutation_lock:
        ledger.entries['price'] = 20.
        reader = threading.Thread(target=capture)
        reader.start()
        assert started.wait(2)
        assert not captured.is_set()
        ledger.entries['qty'] = 200
    reader.join(2)
    assert not reader.is_alive()
    assert results == [{'price': 20., 'qty': 200}]


def test_failed_close_preserves_records_and_resumes_polling():
    from types import SimpleNamespace, MethodType
    from ats.ui.main_window import ATSMainWindow
    calls = []
    done = threading.Event()
    done.set()
    watcher = SimpleNamespace(isRunning=lambda: False, start=lambda: calls.append('watcher'))
    records = [{'code': '600000'}]
    state = SimpleNamespace(_close_requested=True, _close_deadline=time.monotonic()+10,
                            _is_exiting=True, _close_poll_was_active=True,
                            _close_resume_watchers={'tdx_watcher'}, tdx_watcher=watcher,
                            _next_day_watch_timer=SimpleNamespace(start=lambda: calls.append('poll')),
                            _shutdown_drain=SimpleNamespace(done=done, errors=['disk failed']),
                            status_bar=SimpleNamespace(showMessage=lambda *args: None),
                            _recorded_alpha_list=records)
    state._resume_close_watchers = MethodType(ATSMainWindow._resume_close_watchers, state)
    state._cancel_close_attempt = MethodType(ATSMainWindow._cancel_close_attempt, state)
    ATSMainWindow.closeEvent(state, SimpleNamespace(ignore=lambda: calls.append('ignored')))
    assert not state._is_exiting and not state._close_requested
    assert state._shutdown_drain is None
    assert state._recorded_alpha_list is records
    assert calls == ['ignored', 'poll', 'watcher']


def test_alpha_old_flush_cannot_overwrite_new_snapshot(monkeypatch, tmp_path):
    from types import SimpleNamespace
    from ats.ui.main_window import ATSMainWindow
    from ats.bounded_evaluation_store import evaluation_store
    import sys_utils
    pending = []
    writes = []
    class DeferredThread:
        def __init__(self, target, **kwargs):
            self.target = target
        def start(self):
            pending.append(self.target)
    monkeypatch.setattr(threading, 'Thread', DeferredThread)
    monkeypatch.setattr(sys_utils, 'get_app_root', lambda: str(tmp_path))
    monkeypatch.setattr(evaluation_store, 'put', lambda path, records, writer: writes.append(records))
    state = SimpleNamespace(_recorded_alpha_list=[{'pct': 1}])
    ATSMainWindow._flush_alpha_records_to_disk(state, '2026-10-03')
    state._recorded_alpha_list = [{'pct': 2}]
    ATSMainWindow._flush_alpha_records_to_disk(state, '2026-10-03')
    for target in reversed(pending):
        target()
    assert writes == [[{'pct': 2}]]


def test_shared_capital_analysis_preserves_force_contract():
    from ats.capital_dragon_engine import CapitalDragonEngine
    engine = CapitalDragonEngine()
    flags = []
    engine._analyze_capital_dragon_universe = lambda frame, pct, force: flags.append(force) or {}
    frame = pd.DataFrame({'close': [10.]})
    for version, force in [(1, False), (2, False), (3, True)]:
        frame.attrs.update(sync_session='test', source_version=version)
        engine.analyze_capital_dragon_universe(frame, force=force)
    assert flags == [False, False, True]


@pytest.mark.parametrize("seed", range(8))
def test_sparse_batch_matches_legacy_with_schema_and_dtype_changes(monkeypatch, seed):
    rng = np.random.RandomState(seed)
    cache = pd.DataFrame(rng.randn(100, 16), columns=[f"n{i}" for i in range(16)])
    cache["name"] = "original"
    cache["int"] = np.arange(100)
    diff = cache.iloc[::7].copy()
    diff.iloc[:, :16] += .125
    diff.iloc[::2, ::3] = np.nan
    diff["name"] = "changed"
    diff["int"] = diff["int"].astype(float) + .5
    diff["new"] = 5.0
    diff.loc[101] = diff.iloc[-1]
    monkeypatch.setenv("ATS_BATCH_DIFF", "0")
    expected = merge_sparse_frame(cache.copy(), diff)
    monkeypatch.setenv("ATS_BATCH_DIFF", "1")
    actual = merge_sparse_frame(cache.copy(), diff)
    pd.testing.assert_frame_equal(actual, expected)


def test_distribution_boundary_and_empty_semantics():
    from ats.ui.market_tasks import distribution_projection
    frame = pd.DataFrame({"percent": [-999, -8, -6, -4, -2, 0, 2, 4, 6, 8, 999, np.nan]})
    counts, stats = distribution_projection(frame)
    assert counts == [1] * 10
    assert stats == {"up": 5, "down": 5, "flat": 1, "avg": 0.0, "temp": 5 / 11 * 100}
    counts, stats = distribution_projection(pd.DataFrame({"percent": [np.nan]}))
    assert counts == [0] * 10
    assert stats["avg"] == stats["temp"] == 0


def test_equity_reader_coalesces_refresh_and_preserves_success_on_failure(monkeypatch):
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    from PyQt6.QtTest import QSignalSpy
    from PyQt6.QtWidgets import QApplication
    from ats.ui.market_tasks import EquitySnapshotLoader

    app = QApplication.instance() or QApplication(['equity-reader'])
    entered, release = threading.Event(), threading.Event()
    thread_ids = []
    points = (['2026-11-24'], [1000010.0], [1000004.0])

    def read(*, raise_on_error):
        assert raise_on_error
        thread_ids.append(threading.get_ident())
        if len(thread_ids) == 1:
            entered.set()
            assert release.wait(2)
        elif len(thread_ids) == 3:
            raise OSError("slow SQLite read failed")
        return points

    loader = EquitySnapshotLoader()
    ready = QSignalSpy(loader.ready)
    bridge = SimpleNamespace(get_equity_curve_data=read)
    loader.request(bridge)
    assert entered.wait(1)
    try:
        for _ in range(6):
            loader.request(bridge, refresh_after_running=True)
        assert len(thread_ids) == 1
    finally:
        release.set()
    while len(ready) < 2:
        assert ready.wait(1000)
    assert len(thread_ids) == 2 and threading.get_ident() not in thread_ids
    assert [(item[0], item[2]) for item in ready] == [(1, ""), (1, "")]
    loader.request(bridge)
    assert ready.wait(1000)
    assert ready[2] == [1, tuple(map(tuple, points)), "slow SQLite read failed"]
    loader.close()


def test_equity_popup_uses_shared_ten_row_distribution_and_clears_empty_curve(monkeypatch):
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    from PyQt6.QtWidgets import QApplication, QWidget
    from ats.ui.main_window import EquityPopDialog
    from ats.ui.market_tasks import distribution_projection

    app = QApplication.instance() or QApplication(['equity-popup'])
    parent = QWidget()
    requests = []
    parent.load_db_data = lambda **kwargs: requests.append(kwargs)
    popup = EquityPopDialog(parent)
    popup.show()
    app.processEvents()
    snapshot = (('2026-11-24',), (1000010.0,), (1000004.0,))
    popup.accept_equity_snapshot(1, snapshot, "")
    assert popup.equity_chart._x_data
    popup.accept_equity_snapshot(2, ((), (), ()), "")
    assert popup.equity_chart._x_data == []
    frame = pd.DataFrame({'percent': [-9., -7., -5., -3., -1., 1., 3., 5., 7., 9.]})
    counts, stats = distribution_projection(frame)
    popup.accept_distribution(1, counts, stats, frame, {}, "")
    popup.pop_tabs.setCurrentWidget(popup.dist_chart)
    assert popup.dist_chart.current_counts == [1] * 10
    popup._on_refresh()
    assert requests == [{'force': True, 'equity_only': True}]
    popup.close()


def test_heatmap_keeps_latest_sector_version_with_the_same_quote_version(monkeypatch):
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    from PyQt6.QtTest import QTest
    from PyQt6.QtWidgets import QApplication
    from ats.ui import heatmap_widget, styles
    from global_favorites import GlobalFavoriteManager

    app = QApplication.instance() or QApplication(['heatmap-version'])
    monkeypatch.setattr(heatmap_widget.SectorHeatmapWidget, 'load_live_sectors', lambda *a, **k: None)
    monkeypatch.setattr(GlobalFavoriteManager, 'get_favorite_sectors', lambda self: set())
    monkeypatch.setattr(styles, 'save_config_node', lambda *a, **k: None)
    widget = heatmap_widget.SectorHeatmapWidget()
    widget.show()
    raw = {name: {'score': 60, 'avg_pct': 1.0, 'leader': str(600001 + i)}
           for i, name in enumerate(('半导体', '证券', '光伏设备'))}
    meta = {'sync_session': 'session', 'source_version': 3, 'sector_version': 1}
    widget.queue_live_sector_data(raw, meta)
    latest = dict(raw, 半导体={'score': 90, 'avg_pct': 2.0, 'leader': '600123'})
    widget.queue_live_sector_data(latest, dict(meta, sector_version=2))
    for _ in range(100):
        if getattr(widget, '_live_sector_applied', 0) == 2:
            break
        QTest.qWait(10)
    assert widget._live_sector_applied == 2
    assert widget.sector_to_codes['半导体'] == ['600123']
    assert next(row for row in widget.sectors if row[0] == '半导体')[1] == 90
    widget.close()


def test_hidden_trade_flow_keeps_latest_rows_and_full_result_sort(monkeypatch):
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    from PyQt6.QtWidgets import QApplication
    from ats.ui import trade_flow
    from ats.ui.base_table import BaseATSTableWidget

    app = QApplication.instance() or QApplication(['trade-flow-visibility'])
    monkeypatch.setattr(trade_flow.TradeFlowTable, 'load_real_trades', lambda self: None)
    monkeypatch.setattr(trade_flow, 'auto_fit_columns_once', lambda *a, **k: None)
    monkeypatch.setattr(BaseATSTableWidget, 'setup_persistence', lambda *a, **k: None)
    widget = trade_flow.TradeFlowTable()
    rows = [(f"09:{i // 60:02d}:{i % 60:02d}", str(600000 + i), str(i),
             "买入", str(1000 - i), "100", "1000", "+1%", "order") for i in range(120)]
    widget.update_flow_list(rows[:2])
    widget.update_flow_list(rows)
    assert widget.table.rowCount() == 0
    widget.show()
    app.processEvents()
    assert widget.table.rowCount() == 100
    widget._on_header_clicked(4)
    widget._go_last_page()
    assert widget.table.rowCount() == 20
    assert widget.table.item(0, 1).text() == rows[100][1]
    assert widget.table.item(19, 1).text() == rows[119][1]
    widget.close()


def test_gate_queue_timeout_and_recovery():
    gate = RequestGate(capacity=1)
    failures = []
    def waiter():
        try:
            with gate.enter(time.monotonic() + .02):
                failures.append("unexpected admission")
        except TimeoutError:
            failures.append("timeout")
    with gate.enter(time.monotonic() + 1):
        thread = threading.Thread(target=waiter)
        thread.start()
        thread.join(1)
        assert not thread.is_alive()
    assert failures == ["timeout"]
    with gate.enter(time.monotonic() + 1):
        pass


def test_gate_ack_precedes_queued_display():
    gate = RequestGate()
    order = []
    def waiter(name, priority):
        with gate.enter(time.monotonic() + 2, priority):
            order.append(name)
    with gate.enter(time.monotonic() + 2):
        display = threading.Thread(target=waiter, args=("display", 1))
        display.start()
        ack = threading.Thread(target=waiter, args=("ack", 0))
        ack.start()
        deadline = time.monotonic() + 1
        while len(gate._waiting) != 2 and time.monotonic() < deadline:
            time.sleep(.001)
        assert len(gate._waiting) == 2
    display.join(1)
    ack.join(1)
    assert order == ["ack", "display"]


def test_singleflight_shares_inflight_and_detaches_results():
    from ats.request_gate import SingleFlight
    flight = SingleFlight()
    entered, release = threading.Event(), threading.Event()
    calls, results = [], []
    def call():
        calls.append(1)
        entered.set()
        assert release.wait(2)
        return [{'price': 10}]
    def run():
        results.append(flight.run('same', call))
    first = threading.Thread(target=run)
    first.start()
    assert entered.wait(1)
    joined = threading.Event()
    ready = flight._calls['same']['ready']
    original_wait = ready.wait
    def joined_wait(timeout):
        joined.set()
        return original_wait(timeout)
    ready.wait = joined_wait
    second = threading.Thread(target=run)
    second.start()
    assert joined.wait(1)
    release.set()
    first.join(2)
    second.join(2)
    assert len(calls) == 1 and len(results) == 2
    results[0][0]['price'] = 0
    assert results[1][0]['price'] == 10
    assert flight.run('same', lambda: [11]) == [11]


def test_frame_rows_preserve_dynamic_columns_and_nulls():
    from ats.frame_rows import iter_frame_rows
    frame = pd.DataFrame({'price': [10., np.nan], 'dynamic': ['x', None],
                          'flag': pd.array([1, None], dtype='Int64')}, index=['600001', '600002'])
    expected = frame.to_dict('index')
    for code, row in iter_frame_rows(frame):
        assert list(row) == list(frame.columns)
        for column, value in expected[code].items():
            actual = row.get(column)
            assert (pd.isna(actual) and pd.isna(value)) or actual == value
        assert row.get('absent', 7) == 7


def test_shutdown_drain_reports_failure_and_keeps_task_order():
    from ats.shutdown import ShutdownDrain
    order = []
    def fail():
        order.append('failed')
        raise OSError('disk unavailable')
    drain = ShutdownDrain([('first', fail), ('last', lambda: order.append('last'))],
                          time.monotonic() + 2)
    assert drain.done.wait(2)
    assert order == ['failed', 'last']
    assert drain.errors == ['first: disk unavailable']


def test_shutdown_deadline_prevents_new_work():
    from ats.shutdown import ShutdownDrain
    calls = []
    drain = ShutdownDrain([('save', lambda: calls.append(1))], time.monotonic() - 1)
    assert drain.done.wait(1)
    assert not calls
    assert drain.errors == ['save: deadline exceeded']


def test_alpha_cold_events_keep_order_time_and_dedup():
    from collections import deque
    from types import SimpleNamespace, MethodType
    from ats.ui.main_window import ATSMainWindow
    state = SimpleNamespace(_alpha_pending_events=deque(), _recorded_alpha_stocks=None,
        _start_alpha_history_load=lambda: None, _request_alpha_flush_debounced=lambda day: None)
    state._record_alpha_signal = MethodType(ATSMainWindow._record_alpha_signal, state)
    for pct, when in [(1., '09:31:00'), (2., '09:32:00'), (3., '09:33:00')]:
        assert not state._record_alpha_signal('600001', 'name', pct, 0., pct, '大盘共振',
                                              _date='2026-10-02', _time=when)
    state._recorded_alpha_today = '2026-10-02'
    state._recorded_alpha_stocks = {}
    ATSMainWindow._drain_alpha_pending_events(state)
    assert [(r['time'], r['pct']) for r in state._recorded_alpha_list] == [
        ('09:31:00', '+1.00%'), ('09:33:00', '+3.00%')]
    assert not state._alpha_pending_events


def _never_read_pipe(connection, root):
    time.sleep(30)


def test_spawn_blocked_send_has_total_deadline_and_restarts(tmp_path, monkeypatch):
    import ats.next_day_watch_process as module
    original = module._worker_entry
    monkeypatch.setenv('INSTOCK_APP_ROOT', str(tmp_path))
    monkeypatch.setattr(module, '_worker_entry', _never_read_pipe)
    service = module.NextDayWatchProcess(str(tmp_path))
    try:
        started = time.monotonic()
        result = service.request('snapshot', timeout=.5, manifest={'large': 'x' * 1000000})
        assert 'timeout' in result.get('error', '')
        assert time.monotonic() - started < 4
        monkeypatch.setattr(module, '_worker_entry', original)
        result = service.request('health', timeout=8)
        assert result.get('pid') and not result.get('error')
    finally:
        service.close()


@pytest.mark.parametrize('next_day', ['2026-10-03', '2026-10-04'])
def test_alpha_flush_keeps_latest_snapshot_for_each_day(tmp_path, monkeypatch, next_day):
    from ats.ui.main_window import ATSMainWindow
    import sys_utils
    pending, writes = [], {}

    class DeferredThread:
        def __init__(self, target, **kwargs):
            self.target = target

        def start(self):
            pending.append(self.target)

    monkeypatch.setattr(threading, 'Thread', DeferredThread)
    monkeypatch.setattr(sys_utils, 'get_app_root', lambda: str(tmp_path))
    monkeypatch.setattr(archive_cache.evaluation_store, 'put',
                        lambda path, records, writer: writes.update({Path(path).stem: records}))
    state = SimpleNamespace(_recorded_alpha_list=[{'pct': 1}])
    ATSMainWindow._flush_alpha_records_to_disk(state, '2026-10-03')
    state._recorded_alpha_list = [{'pct': 2}]
    ATSMainWindow._flush_alpha_records_to_disk(state, next_day)
    for task in reversed(pending):
        task()
    expected = {f'ats_alpha_tracker_{next_day}': [{'pct': 2}]}
    if next_day != '2026-10-03':
        expected['ats_alpha_tracker_2026-10-03'] = [{'pct': 1}]
    assert writes == expected


def test_shutdown_preserves_pending_alpha_days_and_propagates_flush_failure(tmp_path, monkeypatch):
    from ats.ui.main_window import ATSMainWindow
    import ats.shutdown
    import sys_utils
    writes, stopped = {}, []
    monkeypatch.setattr(sys_utils, 'get_app_root', lambda: str(tmp_path))
    monkeypatch.setattr(archive_cache.evaluation_store, 'put',
                        lambda path, records, writer: writes.update({Path(path).stem: records}))
    flush_calls = []
    def fail_flush(timeout_sec, require_clean=False):
        flush_calls.append((timeout_sec, require_clean))
        return False
    monkeypatch.setattr(archive_cache.evaluation_store, 'flush', fail_flush)
    monkeypatch.setattr(ats.shutdown, 'ShutdownDrain',
                        lambda tasks, deadline: SimpleNamespace(tasks=dict(tasks)))
    snapshot = SimpleNamespace(_capture_ledger=lambda ledger: (None, 1))
    old_job = {'records': [{'pct': 1}], 'submitted': False}
    state = SimpleNamespace(session_snapshot=snapshot, signal_ledger=None,
                            _recorded_alpha_list=[{'pct': 2}], _alpha_flush_date='2026-10-04',
                            _alpha_flush_jobs={'2026-10-03': old_job},
                            _alpha_flush_lock=threading.Lock(),
                            _alpha_flush_timer=SimpleNamespace(stop=lambda: stopped.append(True)),
                            _close_deadline=time.monotonic() + 5)
    ATSMainWindow._begin_shutdown_drain(state)
    assert state._shutdown_drain.tasks['alpha']() is False
    assert writes == {'ats_alpha_tracker_2026-10-03': [{'pct': 1}],
                      'ats_alpha_tracker_2026-10-04': [{'pct': 2}]}
    assert stopped == [True]
    assert state._alpha_flush_jobs['2026-10-03'] is not old_job
    assert flush_calls and flush_calls[0][1] is True


def due_store(tmp_path, monkeypatch, writer, completed=None):
    monkeypatch.setattr(archive_cache, 'archive_window', lambda: ('market', '2026-09-30'))
    store = archive_cache.EvaluationStore()
    store._started = True
    path = str(tmp_path / 'snapshot.json')
    store.put(path, {'value': 1}, writer, completed)
    store._cache[path]['last_write'] -= archive_cache.WRITE_INTERVAL
    return store, path


def test_busy_archive_is_a_shutdown_failure(tmp_path, monkeypatch):
    store, path = due_store(tmp_path, monkeypatch, write_json_gzip)
    store._flush_lock.acquire()
    try:
        drain = ShutdownDrain([('archive', lambda: store.flush(timeout_sec=.01))],
                              time.monotonic() + 2)
        assert drain.done.wait(2)
        assert drain.errors == ['archive: drain failed']
        assert not Path(path + '.gz').exists()
        assert store._cache[path]['dirty']
    finally:
        store._flush_lock.release()


def test_archive_flush_waits_for_owner_before_committing(tmp_path, monkeypatch):
    store, path = due_store(tmp_path, monkeypatch, write_json_gzip)
    entered, results = threading.Event(), []
    store._flush_lock.acquire()
    worker = threading.Thread(target=lambda: (entered.set(), results.append(store.flush(timeout_sec=1))))
    worker.start()
    try:
        assert entered.wait(1)
    finally:
        store._flush_lock.release()
    worker.join(2)
    assert not worker.is_alive()
    assert results == [True]
    assert Path(path + '.gz').exists()


@pytest.mark.parametrize('failure', ['false', 'exception'])
def test_failed_archive_keeps_data_and_receipt_until_retry(tmp_path, monkeypatch, failure):
    fail, receipts = [True], []

    def writer(path, value):
        if fail[0]:
            if failure == 'exception':
                raise OSError('injected disk failure')
            return False
        return write_json_gzip(path, value)

    store, path = due_store(tmp_path, monkeypatch, writer, receipts.append)
    assert store.flush() is False
    assert store._cache[path]['dirty']
    assert store.read(path, {}) == {'value': 1}
    assert receipts == []
    fail[0] = False
    assert store.flush() is True
    assert receipts == [{'value': 1}]
    with gzip.open(path + '.gz', 'rt', encoding='utf-8') as stream:
        assert json.load(stream) == {'value': 1}


def test_flush_preserves_archive_window_gate(tmp_path, monkeypatch):
    store, path = due_store(tmp_path, monkeypatch, write_json_gzip)
    monkeypatch.setattr(archive_cache, 'archive_window', lambda: (None, '2026-09-30'))
    assert store.flush() is True  # No permitted checkpoint; original policy is unchanged.
    assert not Path(path + '.gz').exists()
    assert store._cache[path]['dirty']


def test_shutdown_rejects_dirty_archive_outside_checkpoint_window(tmp_path, monkeypatch):
    store, path = due_store(tmp_path, monkeypatch, write_json_gzip)
    monkeypatch.setattr(archive_cache, 'archive_window', lambda: (None, '2026-09-30'))
    drain = ShutdownDrain([('archive', lambda: store.flush(timeout_sec=.1, require_clean=True))],
                          time.monotonic() + 2)
    assert drain.done.wait(2)
    assert drain.errors == ['archive: drain failed']
    assert store._cache[path]['dirty']
    assert not Path(path + '.gz').exists()
