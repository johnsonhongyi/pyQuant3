import os
import time
from datetime import datetime, timedelta
from types import SimpleNamespace

import pandas as pd
import pytest

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')

from ats.tdx_watchlist_monitor import _local_daily_quote, filter_watchlist, read_watchlist


class Quote(dict):
    pass


@pytest.fixture
def market():
    now = datetime.now().replace(hour=10, minute=0, second=0, microsecond=0)
    quote = Quote(code='600000', open=10, low=10, high=11, last_close=10.5, price=10.8)
    quote.source_ts = now.timestamp()
    frame = pd.DataFrame([dict(code='600000', open=10, low=10, high=11,
                               last_close=10.5, trade=10.7, pct=1.9, name='浦发',
                               dt=now.date().isoformat(), ticktime=now.isoformat(), custom=42)]).set_index('code')
    return now, quote, frame


def test_read_block_deduplicates_and_rejects_indexes(tmp_path):
    path = tmp_path / 'watch.blk'
    path.write_bytes(b'1600000\r\n0000001\r\n1600000\r\n0399001\r\n1999999\r\n')
    assert read_watchlist(path) == ['600000', '000001']


def test_tdx_preferred_and_ipc_fallback(market):
    now, quote, frame = market
    rows, missing = filter_watchlist(['600000'], [quote], frame, 1, now, True)
    assert missing == 0 and rows[0]['source'] == 'TDX' and rows[0]['custom'] == 42
    quote.source_ts = (now - timedelta(days=1)).timestamp()
    rows, missing = filter_watchlist(['600000'], [quote], frame, 1, now, True)
    assert missing == 0 and rows[0]['source'] == 'IPC' and rows[0]['price'] == 10.7


def test_stale_ipc_not_merged_into_fresh_tdx(market):
    now, quote, frame = market
    frame.loc['600000', 'dt'] = (now - timedelta(days=1)).date().isoformat()
    rows, missing = filter_watchlist(['600000'], [quote], frame, 1, now, True)
    assert missing == 0 and rows[0]['name'] == '浦发' and 'custom' not in rows[0]


def test_invalid_tdx_falls_back_and_inconsistent_ipc_is_rejected(market):
    now, quote, frame = market
    quote['low'] = 12
    rows, missing = filter_watchlist(['600000'], [quote], frame, 1, now, True)
    assert missing == 0 and rows[0]['source'] == 'IPC'
    frame.loc['600000', 'high'] = 9
    rows, missing = filter_watchlist(['600000'], [quote], frame, 1, now, True)
    assert not rows and missing == 1


def test_strategy_uses_ipc_and_rejects_stale_or_invalid(market):
    now, quote, frame = market
    assert filter_watchlist(['600000'], [quote], frame, 1, now, True, 'pct > 1')[0]
    assert not filter_watchlist(['600000'], [quote], frame, 1, now, True, 'pct > 5')[0]
    with pytest.raises(ValueError):
        filter_watchlist(['600000'], [quote], frame, 1, now, True, 'bad_missing >')
    with pytest.raises(ValueError):
        filter_watchlist(['600000'], [quote], frame, 121, now, True, 'pct > 1')
    frame.loc['600000', 'dt'] = (now - timedelta(days=1)).date().isoformat()
    rows, missing = filter_watchlist(['600000'], [quote], frame, 1, now, True, 'pct > 1')
    assert not rows and missing == 1


def test_condition_and_session_gates(market):
    now, quote, frame = market
    quote['high'] = 10.4
    quote['price'] = 10.2
    assert not filter_watchlist(['600000'], [quote], frame, 1, now, True)[0]
    quote['high'] = 11
    quote['low'] = 9.9
    assert not filter_watchlist(['600000'], [quote], frame, 1, now, True)[0]
    assert not filter_watchlist(['600000'], [quote], frame, 1, now, False)[0]


@pytest.fixture(scope='module')
def app():
    from PyQt6.QtWidgets import QApplication
    return QApplication.instance() or QApplication(['tdx-watchlist-test'])


@pytest.fixture
def dialog(app, monkeypatch):
    from ats import tdx_watchlist_monitor as monitor
    from ats.ui import tdx_watchlist_dialog as mod
    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime.now(tz).replace(hour=10, minute=0, second=0, microsecond=0)
    monkeypatch.setattr(mod, 'datetime', Clock)
    monkeypatch.setattr(mod.cct, 'get_day_istrade_date', lambda *args: True)
    monkeypatch.setattr(monitor, '_local_daily_quote', lambda *args: None)
    monkeypatch.setattr(mod, 'load_config_snapshot', lambda *args: {})
    monkeypatch.setattr(mod, 'save_config_nodes_async', lambda *args, **kwargs: True)
    monkeypatch.setattr(mod, 'setup_header_persistence', lambda *args, **kwargs: None)
    parent = SimpleNamespace(search_histories={}, current_df=None,
                             _is_market_session_active=lambda: True)
    window = mod.TdxWatchlistDialog(parent)
    window.show()
    app.processEvents()
    yield window
    window.close()
    app.processEvents()


def test_ui_sort_cross_day_and_dynamic_column_alias(dialog, app, monkeypatch):
    from PyQt6.QtCore import Qt
    from ats.ui import tdx_watchlist_dialog as mod
    monkeypatch.setattr(mod.cct, 'ats_col', ['foo'], raising=False)
    monkeypatch.setattr(mod.cct, 'vis_column_map', {'foo': '中文列'}, raising=False)
    rows = [dict(code='600000', pct=1, 中文列=42), dict(code='000001', pct=5, 中文列=7)]
    dialog._replace_rows(rows)
    assert dialog.table.model().index(0, 0).data() == '000001'
    assert dialog.table.model().index(0, dialog.table.model().columnCount() - 1).data() == '7'
    dialog.table.setCurrentIndex(dialog.table.model().index(0, 0))
    dialog.table.sortByColumn(2, Qt.SortOrder.AscendingOrder)
    assert dialog.table.currentIndex().data() == '000001'
    dialog._replace_rows([dict(code='600000', pct=8), dict(code='000001', pct=4)])
    assert dialog.table.model().index(0, 0).data() == '000001'
    assert dialog.table.currentIndex().data() == '000001'
    dialog._day = datetime.now().date() - timedelta(days=1)
    dialog._check_day()
    assert dialog.table.model().rowCount() == 0


def test_oversized_legacy_geometry_and_long_messages_can_shrink(dialog, app, monkeypatch, tmp_path):
    import json
    from ats.ui.ats_window_manager import ATSWindowManager

    path = tmp_path / 'windows.json'
    path.write_text(json.dumps({'ats_manual_snapshot_1': {'windows': {
        'tdx_watchlist_dialog': {'x': 0, 'y': 0, 'width': 3680, 'height': 1060},
    }}}), encoding='utf-8')
    manager = ATSWindowManager()
    monkeypatch.setattr(manager, '_get_dpi_scale_config_files', lambda: [str(path)])
    monkeypatch.setattr(manager, 'collect_all_ats_windows', lambda *args: {'tdx_watchlist_dialog': dialog})
    assert manager.restore_snapshot() == (1, ['tdx_watchlist_dialog'])
    available = dialog.screen().availableGeometry()
    restored = dialog.geometry()
    assert restored.width() <= 840 and restored.height() <= 480
    assert available.contains(restored)
    minimum = dialog.minimumSizeHint().width()
    dialog.strategy.addItem('price > 3 and ' * 100 + 'pct > 0')
    dialog._append_path('C:/TDX/' + '自选分组' * 50 + '.blk')
    dialog._set_status('通达信自选股文件读取失败 ' * 100)
    dialog.resize(500, 288)
    app.processEvents()
    assert dialog.minimumSizeHint().width() == minimum
    assert dialog.width() == 500 and dialog.height() == 288
    assert dialog.refresh_button.geometry().right() < dialog.width()
    assert dialog.table.horizontalScrollBar().maximum() > 0


def test_only_explicit_file_selection_starts_monitor(app, monkeypatch, tmp_path):
    import threading
    from ats import tdx_watchlist_monitor as monitor
    from ats.tdx_realtime_fetcher import TDXRealtimeFetcher
    from ats.ui import tdx_watchlist_dialog as mod

    path = tmp_path / 'manual.blk'
    path.write_text('1600000\n', encoding='utf-8')
    saved = {'tdx_watchlist_paths': [str(path)]}
    entered, release = threading.Event(), threading.Event()

    def fetch(codes):
        assert codes == ['600000']
        entered.set()
        release.wait(2)
        return []

    monkeypatch.setattr(mod, 'load_config_snapshot', lambda *args: saved)
    monkeypatch.setattr(mod, 'save_config_nodes_async', lambda data, **kwargs: saved.update(data) or True)
    monkeypatch.setattr(mod, 'setup_header_persistence', lambda *args, **kwargs: None)
    monkeypatch.setattr(mod.TdxWatchlistDialog, '_session_active', lambda *args: True)
    monkeypatch.setattr(monitor, '_local_daily_quote', lambda *args: None)
    monkeypatch.setattr(TDXRealtimeFetcher, 'get_instance', lambda: SimpleNamespace(get_security_quotes_safe=fetch))
    dialog = mod.TdxWatchlistDialog(SimpleNamespace(search_histories={}, current_df=None))
    dialog.show()
    try:
        dialog.refresh()
        app.processEvents()
        assert dialog._selected_paths() == []
        assert not dialog.timer.isActive() and not dialog.day_timer.isActive()
        assert not dialog.refresh_button.isEnabled() and not dialog._busy
        assert not entered.is_set()

        dialog._block_actions[str(path)].setChecked(True)
        assert dialog.timer.isActive() and entered.wait(2)
        dialog._block_actions[str(path)].setChecked(False)
        assert not dialog.timer.isActive() and not dialog.day_timer.isActive()
        release.set()
        deadline = time.monotonic() + 2
        while dialog._busy and time.monotonic() < deadline:
            app.processEvents()
            time.sleep(.01)
        assert not dialog._busy
        assert dialog.table.model().rowCount() == 0
        assert '请添加或勾选' in dialog.status.currentMessage()
        assert saved['tdx_watchlist_selected_paths'] == []
    finally:
        release.set()
        dialog.close()


@pytest.mark.parametrize('now', [datetime(2026, 11, 21, 10), datetime(2026, 11, 23, 8, 55)])
def test_checked_blocks_initialize_with_dated_local_and_undated_tdx(dialog, app, monkeypatch, tmp_path, now):
    import numpy as np
    from PyQt6.QtCore import QPoint, Qt
    from PyQt6.QtTest import QTest
    from JSONData import tdx_data_Day as tdd
    from ats import tdx_watchlist_monitor as monitor
    from ats.tdx_realtime_fetcher import TDXRealtimeFetcher
    from ats.ui import tdx_watchlist_dialog as mod

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return now

    day = tmp_path / 'Vipdoc' / 'sh' / 'lday' / 'sh600000.day'
    day.parent.mkdir(parents=True)
    np.array([(20261119, 1010, 1060, 980, 1000, 1200, 100, 0),
              (20261120, 1020, 1110, 1020, 1090, 2000, 200, 0)], dtype=tdd.DAY_DTYPE).tofile(day)
    first, second = tmp_path / '090.blk', tmp_path / '099.blk'
    first.write_text('1600000\n0000001\n', encoding='utf-8')
    second.write_text('1600000\n0000002\n', encoding='utf-8')
    quote = Quote(code='000001', open=10, low=10, high=11, last_close=10, price=10.6)
    quote.source_ts = now.timestamp()
    requests = []

    def fetch(codes):
        requests.append(codes)
        return [quote]

    monkeypatch.setattr(mod, 'datetime', Clock)
    monkeypatch.setattr(mod.cct, 'get_day_istrade_date', lambda day: day.weekday() < 5)
    monkeypatch.setattr(tdd, 'basedir', str(tmp_path))
    monkeypatch.setattr(tdd, 'exp_path', str(tmp_path))
    monkeypatch.setattr(monitor, '_local_daily_quote', _local_daily_quote)
    monkeypatch.setattr(TDXRealtimeFetcher, 'get_instance', lambda: SimpleNamespace(get_security_quotes_safe=fetch))
    dialog._append_path(str(first))
    dialog._append_path(str(second))
    menu = dialog.blocks_menu
    dialog._update_polling()
    menu.popup(dialog.mapToGlobal(QPoint(10, 35)))
    app.processEvents()
    for path in (first, second):
        rect = menu.actionGeometry(dialog._block_actions[str(path)])
        QTest.mouseClick(menu, Qt.MouseButton.LeftButton, pos=rect.center())
        assert menu.isVisible()
    menu.close()
    assert dialog._selected_paths() == [str(first), str(second)]
    deadline = time.monotonic() + 4
    while dialog._busy and time.monotonic() < deadline:
        app.processEvents()
        time.sleep(.01)
    assert requests[-1] == ['600000', '000001', '000002']
    rows = {row['code']: row for row in dialog.table.model().rows}
    assert rows['600000']['price'] == 10.9 and rows['600000']['trade_date'] == '2026-11-20'
    assert rows['600000']['watchlist'] == '090.blk, 099.blk'
    assert rows['000001']['source'] == 'TDX参考' and rows['000001']['trade_date'] == '未知'
    assert rows['000002']['freshness'] == '待行情' and 'price' not in rows['000002']
    assert '非连续交易时段' in dialog.status.currentMessage()


def test_magnetic_reopen_and_child_keyboard(dialog, app, monkeypatch):
    from PyQt6.QtCore import Qt
    from PyQt6.QtTest import QTest
    dock = dialog._magnetic_dock
    dock.detect_and_snap(force_nearest=True)
    assert dialog.anchor_edge
    calls = []
    monkeypatch.setattr(dock.manager, 'arrange_group_for_adapter', lambda adapter: calls.append(adapter))
    dialog.table.setFocus()
    QTest.keyClick(dialog.table, Qt.Key.Key_F)
    assert calls == [dock]
    assert dock.hide_to_edge() and dialog.is_hidden_state
    assert dock.show_normal_position() and not dialog.is_hidden_state
    dialog.close()
    dialog.show()
    app.processEvents()
    assert dialog.isVisible()


def test_background_multiple_files_fallback_strategy_and_refresh(dialog, app, monkeypatch, tmp_path):
    import threading
    from ats.ui import tdx_watchlist_dialog as mod
    from ats.tdx_realtime_fetcher import TDXRealtimeFetcher

    now = datetime.now().replace(hour=10, minute=0, second=0, microsecond=0)
    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return now

    monkeypatch.setattr(mod, 'datetime', Clock)
    frame = pd.DataFrame([
        dict(code=code, open=10, low=10, high=11, last_close=10.5, trade=price,
             pct=pct, dt=now.date().isoformat(), ticktime=now.isoformat())
        for code, price, pct in [('600000', 10.8, 2), ('000001', 10.7, 1)]
    ]).set_index('code')
    dialog.main_window.current_df = frame
    dialog.main_window._last_linkage_market_frame_at = time.monotonic()
    one, two = tmp_path / 'one.blk', tmp_path / 'two.blk'
    one.write_text('1600000\n0000001\n', encoding='utf-8')
    two.write_text('1600000\n', encoding='utf-8')
    gate = threading.Event()
    entered = threading.Event()
    class Fetcher:
        def get_security_quotes_safe(self, codes):
            entered.set()
            assert gate.wait(2)
            raise RuntimeError('test TDX failure')
    monkeypatch.setattr(TDXRealtimeFetcher, 'get_instance', lambda: Fetcher())
    dialog._append_path(str(one), checked=True)
    dialog._append_path(str(two))
    dialog._block_actions[str(two)].setChecked(True)
    assert entered.wait(2)
    dialog._poll()
    assert not dialog._pending_refresh
    dialog.strategy.setCurrentText('p')
    dialog.strategy.setCurrentText('pct')
    dialog.strategy.setCurrentText('pct > 1')
    gate.set()
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        app.processEvents()
        if not dialog._busy and dialog.table.model().rowCount() == 1:
            break
        time.sleep(0.01)
    assert dialog.table.model().rowCount() == 1
    assert dialog.table.model().index(0, 0).data() == '600000'
    assert dialog.table.model().index(0, 8).data() == 'IPC'
    assert 'one.blk' in dialog.table.model().index(0, 9).data()
    assert 'two.blk' in dialog.table.model().index(0, 9).data()
    one.write_text('0000001\n', encoding='utf-8')
    two.write_text('0000001\n', encoding='utf-8')
    dialog.strategy.setCurrentText('')
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        app.processEvents()
        if not dialog._busy and dialog.table.model().rowCount() == 1 and dialog.table.model().index(0, 0).data() == '000001':
            break
        time.sleep(0.01)
    assert dialog.table.model().rowCount() == 1 and dialog.table.model().index(0, 0).data() == '000001'


@pytest.mark.skipif(os.name != 'nt', reason='Windows window message')
def test_hidden_window_native_message_is_delivered_to_dock(dialog, app, monkeypatch):
    import ctypes
    from ctypes import wintypes
    called = []
    monkeypatch.setattr(dialog, 'show_normal_position', lambda: called.append(True))
    dialog.is_hidden_state = True
    msg = wintypes.MSG()
    msg.message = ctypes.windll.user32.RegisterWindowMessageW('PyQuant.TdxWatchlist.Activate.v1')
    handled, result = dialog.nativeEvent(b'windows_generic_MSG', ctypes.addressof(msg))
    app.processEvents()
    assert handled and result == 0 and called == [True]
    dialog.is_hidden_state = False


@pytest.mark.skipif(os.name != 'nt', reason='Windows hotkey routing')
def test_rotator_posts_hidden_window_message(monkeypatch):
    import sys
    old_hook = sys.excepthook
    import hotkey_rotator
    sys.excepthook = old_hook
    posted = []
    user32 = SimpleNamespace(IsWindow=lambda hwnd: True, IsWindowVisible=lambda hwnd: False,
                             RegisterWindowMessageW=lambda name: 456,
                             PostMessageW=lambda *args: posted.append(args))
    monkeypatch.setattr(hotkey_rotator.ctypes.windll, 'user32', user32)
    monkeypatch.setattr(hotkey_rotator.win32gui, 'GetWindowText', lambda hwnd: 'TDX自选股监控')
    hotkey_rotator.force_focus_hwnd(123)
    assert posted == [(123, 456, 0, 0)]


@pytest.mark.parametrize('failover', [False, True])
def test_tdx_retry_paths_retain_source_time(monkeypatch, failover):
    import collections
    import threading
    from unittest.mock import Mock
    from ats import tdx_realtime_fetcher as tdx
    observed = time.time() - 7
    raw = {'code': '600000', 'price': 10.5, 'last_close': 10, 'server_ts': observed}
    api = SimpleNamespace(get_security_quotes=Mock(side_effect=[[], [raw]]))
    dummy = SimpleNamespace(
        _off_hours_settled_codes=set(), _off_hours_cached_quotes={},
        _off_hours_success_counts=collections.defaultdict(int),
        _unlisted_or_dormant_codes=set(), _no_quote_counts=collections.defaultdict(int),
        _no_quote_last_attempt=collections.defaultdict(float), _conn_lock=threading.RLock(),
        _is_connected=True, _consecutive_empty_batches=1 if failover else 0,
        _global_connect_cooldown_until=0, api=api, current_host=None,
        _record_request_feedback=lambda *args, **kwargs: None,
        add_log=lambda *args, **kwargs: None,
        _probe_host_alive=lambda api: False, auto_failover=lambda: True,
        record_and_evaluate_bidding_surge=lambda quote: {})
    monkeypatch.setattr(tdx.cct, 'filter_delisted_stocks', lambda codes: codes)
    monkeypatch.setattr(tdx, 'is_tdx_trading_allowed', lambda: (True, '', {'is_server_init': False}))
    quotes = tdx.TDXRealtimeFetcher._get_security_quotes_safe(dummy, ['600000'])
    assert len(quotes) == 1 and quotes[0].source_ts == observed


def test_window_manager_opens_missing_watchlist():
    from ats.ui.ats_window_manager import ATSWindowManager
    marker = object()
    class Main:
        def open_tdx_watchlist_monitor(self):
            self._tdx_watchlist_dialog = marker
    manager = ATSWindowManager.__new__(ATSWindowManager)
    assert manager._open_missing_window('tdx_watchlist_dialog', {}, Main()) is marker


def test_header_width_survives_reopen(app, monkeypatch):
    from ats.ui import tdx_watchlist_dialog as mod, styles
    stored = {}
    monkeypatch.setattr(mod, 'load_config_snapshot', lambda *args: {})
    monkeypatch.setattr(mod, 'save_config_nodes_async', lambda *args, **kwargs: True)
    monkeypatch.setattr(styles, 'load_config_snapshot', lambda *args: stored)
    monkeypatch.setattr(styles, 'save_config_nodes_async', lambda data, **kwargs: stored.update(data) or True)
    parent = SimpleNamespace(search_histories={}, current_df=None, _is_market_session_active=lambda: False)
    one = mod.TdxWatchlistDialog(parent)
    one.show()
    app.processEvents()
    one.table.restore_header_state()
    one.table.setColumnWidth(0, 168)
    one.table.save_header_state(sync=False)
    one.close()
    two = mod.TdxWatchlistDialog(parent)
    two.show()
    app.processEvents()
    two.table.restore_header_state()
    assert two.table.columnWidth(0) == 168
    two.close()


def test_monitor_config_and_strategy_survive_reopen(app, monkeypatch, tmp_path):
    from ats.ui import tdx_watchlist_dialog as mod
    stored = {}
    paths = [str(tmp_path / 'a.blk'), str(tmp_path / 'b.blk')]
    monkeypatch.setattr(mod, 'load_config_snapshot', lambda *args: stored)
    monkeypatch.setattr(mod, 'save_config_nodes_async', lambda data, **kwargs: stored.update(data) or True)
    monkeypatch.setattr(mod, 'setup_header_persistence', lambda *args, **kwargs: None)
    monkeypatch.setattr(mod.QFileDialog, 'getOpenFileNames', lambda *args: (paths, ''))
    parent = SimpleNamespace(search_histories={}, current_df=None, _is_market_session_active=lambda: False)
    one = mod.TdxWatchlistDialog(parent)
    one._add_path()
    one.interval.setCurrentIndex(one.interval.findData(30))
    one.strategy.setCurrentText('pct > 2')
    one._save_strategy()
    one.close()
    two = mod.TdxWatchlistDialog(parent)
    assert two._configured_paths() == paths
    assert two._selected_paths() == paths
    assert two.interval.currentData() == 30
    assert two.strategy.currentText() == 'pct > 2'
    two._block_actions[paths[1]].setChecked(False)
    two._remove_path()
    assert stored['tdx_watchlist_paths'] == paths[1:]
    assert stored['tdx_watchlist_selected_paths'] == []
    assert not two.timer.isActive()
    two.close()


def test_strategy_history_groups_and_local_autosave_are_isolated(app, monkeypatch, tmp_path):
    import copy
    from PyQt6.QtCore import Qt
    from PyQt6.QtTest import QTest
    from ats.ui import styles, tdx_watchlist_dialog as mod

    history = {
        'history1': [{'query': 'pct > 1', 'note': '第一组'}, {'query': 'pct > 2'}],
        'history2': [{'query': 'pct < 1'}, {'query': 'pct < 0'}],
        'history3': [],
    }
    original = copy.deepcopy(history)
    settings = tmp_path / 'window_config.json'
    assert styles.save_config_nodes({
        'ats_history_group': 'history1',
        'tdx_watchlist_strategies': ['pct > 1', 'price > 6'],
        'tdx_watchlist_current_strategy': 'pct < 0',
    }, config_path=str(settings))
    monkeypatch.setattr(mod, 'load_config_snapshot', lambda *args: styles.load_config_snapshot(str(settings)))
    monkeypatch.setattr(mod, 'save_config_nodes_async',
                        lambda updates, **kwargs: styles.save_config_nodes_async(updates, config_path=str(settings)))
    monkeypatch.setattr(mod, 'setup_header_persistence', lambda *args, **kwargs: None)
    parent = SimpleNamespace(search_histories=history, last_group='history1')

    def switch(window, group):
        window.strategy_group.setCurrentIndex(window.strategy_group.findData(group))

    dialog = mod.TdxWatchlistDialog(parent)
    dialog.show()
    app.processEvents()
    assert dialog.strategy_group.currentData() == 'history2'
    assert dialog.strategy.currentText() == 'pct < 0'
    switch(dialog, 'history1')
    assert dialog.strategy.findText('pct < 0') == -1
    assert dialog.strategy.itemData(1, Qt.ItemDataRole.ToolTipRole).startswith('第一组')
    dialog.strategy.setCurrentIndex(dialog.strategy.findText('pct > 2'))
    switch(dialog, 'history2')
    assert dialog.strategy.currentText() == 'pct < 0'
    switch(dialog, 'history1')
    assert dialog.strategy.currentText() == 'pct > 2'
    assert not dialog.delete_strategy_button.isEnabled()
    dialog._delete_strategy()

    editor = dialog.strategy.lineEdit()
    editor.setFocus()
    editor.selectAll()
    QTest.keyClicks(editor, 'pct > 7')
    QTest.qWait(dialog.edit_timer.interval() + 80)
    assert styles.flush_config_writer()
    draft = styles.load_config_snapshot(str(settings))
    assert draft['tdx_watchlist_strategy_group'] == mod._LOCAL_STRATEGIES
    assert draft['tdx_watchlist_current_strategy'] == 'pct > 7'
    assert draft['tdx_watchlist_strategies'] == ['price > 6']
    QTest.keyClick(editor, Qt.Key.Key_Return)
    assert dialog.strategy_group.currentData() == mod._LOCAL_STRATEGIES
    assert dialog.strategy.findText('pct > 7') >= 0

    dialog.strategy.setEditText('pct > 9')
    dialog.close()
    assert styles.flush_config_writer()
    reopened = mod.TdxWatchlistDialog(parent)
    assert reopened.strategy_group.currentData() == mod._LOCAL_STRATEGIES
    assert reopened.strategy.currentText() == 'pct > 9'
    assert reopened.strategy.findText('pct > 7') >= 0
    assert reopened.strategy.findText('pct > 1') == -1
    switch(reopened, 'history1')
    assert reopened.strategy.currentText() == 'pct > 2'
    switch(reopened, 'history2')
    assert reopened.strategy.currentText() == 'pct < 0'
    assert parent.search_histories == original and parent.last_group == 'history1'
    assert styles.load_config_snapshot(str(settings))['ats_history_group'] == 'history1'
    reopened.close()
    assert styles.flush_config_writer()


def test_loopback_ipc_full_and_incremental_feed_watchlist(dialog, app, monkeypatch, tmp_path):
    import pickle
    import queue
    import socket
    import struct
    from ats.ipc_bridge import IPCBridge
    from ats import tdx_realtime_fetcher as tdx
    from ats.ui import tdx_watchlist_dialog as mod

    now = datetime.now().replace(hour=10, minute=0, second=0, microsecond=0)
    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return now
    monkeypatch.setattr(mod, 'datetime', Clock)
    monkeypatch.setattr(tdx, 'is_trading_time', lambda: (True, 'test'))
    monkeypatch.setattr(tdx.TDXRealtimeFetcher, 'get_instance', lambda: SimpleNamespace(get_security_quotes_safe=lambda codes: []))
    monkeypatch.setattr(IPCBridge, '_ack_data_frame', lambda body: None)
    received = queue.Queue()
    bridge = IPCBridge.__new__(IPCBridge)
    listener = bridge.start_realtime_listener(port=0, data_callback=received.put)
    try:
        deadline = time.monotonic() + 3
        port = 0
        while time.monotonic() < deadline:
            try:
                port = bridge.server_socket.getsockname()[1]
            except (AttributeError, OSError):
                pass
            if port:
                break
            time.sleep(.01)
        assert port
        frame = pd.DataFrame([dict(code='600000', open=10, low=10, high=11, last_close=10.5,
                                   trade=10.7, pct=1.9, dt=now.date().isoformat(), ticktime=now.isoformat())])
        def send(data, kind, version):
            body = {'type': kind, 'data': data, 'sync_session': 'isolated', 'ver': version}
            payload = pickle.dumps(('UPDATE_DF_DATA', body))
            with socket.create_connection(('127.0.0.1', port), timeout=2) as sock:
                sock.sendall(b'DATA' + struct.pack('!I', len(payload)) + payload)
            return received.get(timeout=3)
        baseline = send(frame, 'UPDATE_DF_ALL', 1)
        assert baseline.loc['600000', 'trade'] == 10.7
        merged = send(pd.DataFrame([dict(code='600000', trade=10.9)]), 'UPDATE_DF_DIFF', 2)
        assert merged.loc['600000', 'trade'] == 10.9 and merged.loc['600000', 'low'] == 10
        dialog.main_window.current_df = merged
        dialog.main_window._last_linkage_market_frame_at = time.monotonic()
        path = tmp_path / 'ipc.blk'
        path.write_text('1600000\n', encoding='utf-8')
        dialog._append_path(str(path))
        dialog._block_actions[str(path)].setChecked(True)
        deadline = time.monotonic() + 4
        while time.monotonic() < deadline:
            app.processEvents()
            if not dialog._busy and dialog.table.model().rowCount() == 1:
                break
            time.sleep(.01)
        assert dialog.table.model().index(0, 3).data() == '10.9'
        assert dialog.table.model().index(0, 8).data() == 'IPC'
    finally:
        bridge.stop_listener()
        listener.join(timeout=2)


def test_late_result_cannot_bypass_new_day_or_premarket(dialog, app, monkeypatch):
    from ats.ui import tdx_watchlist_dialog as mod
    state = {'now': datetime(2026, 11, 24, 9, 20)}
    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return state['now']
    monkeypatch.setattr(mod, 'datetime', Clock)
    dialog.main_window._is_market_session_active = lambda: True  # TDX gate includes auction
    monkeypatch.setattr(dialog, 'refresh', lambda: None)
    dialog._append_path('selected.blk', checked=True)
    dialog._day = state['now'].date() - timedelta(days=1)
    previous_generation = dialog._generation
    result = mod._RefreshResult(previous_generation, state['now'].date(), True,
                                [dict(code='600000', pct=1)], 0, 1, '')
    dialog._on_result(result)
    assert dialog._generation > previous_generation and dialog.table.model().rowCount() == 0
    result.generation = dialog._generation
    dialog._on_result(result)
    assert dialog.table.model().rowCount() == 0


def test_async_quote_returns_after_day_change_before_timer(dialog, app, monkeypatch, tmp_path):
    import threading
    from ats.ui import tdx_watchlist_dialog as mod
    from ats.tdx_realtime_fetcher import TDXRealtimeFetcher
    state = {'now': datetime(2026, 11, 23, 15, 0)}
    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return state['now']
    monkeypatch.setattr(mod, 'datetime', Clock)
    entered, release = threading.Event(), threading.Event()
    class Fetcher:
        def get_security_quotes_safe(self, codes):
            entered.set()
            assert release.wait(3)
            quote = Quote(code='600000', open=10, low=10, high=11, last_close=10.5, price=10.9)
            quote.source_ts = state['now'].timestamp()
            return [quote]
    monkeypatch.setattr(TDXRealtimeFetcher, 'get_instance', lambda: Fetcher())
    dialog.main_window._is_market_session_active = lambda: True
    path = tmp_path / 'cross-day.blk'
    path.write_text('1600000\n', encoding='utf-8')
    dialog._append_path(str(path))
    dialog._block_actions[str(path)].setChecked(True)
    try:
        assert entered.wait(2)
        state['now'] = datetime(2026, 11, 24, 9, 20)
        release.set()
        deadline = time.monotonic() + 4
        while time.monotonic() < deadline and dialog._busy:
            app.processEvents()
            time.sleep(.01)
        assert not dialog._busy and dialog.table.model().rowCount() == 1
        assert dialog.table.model().index(0, 8).data() == 'TDX参考'
        assert dialog.table.model().index(0, 10).data() == '未知'
        assert dialog._day == state['now'].date()
    finally:
        release.set()


def test_ipc_age_remains_monotonic_when_wall_clock_moves_back(dialog, app, monkeypatch, tmp_path):
    from ats.ui import tdx_watchlist_dialog as mod
    from ats.tdx_realtime_fetcher import TDXRealtimeFetcher
    state = {'now': datetime(2026, 11, 23, 10, 0), 'ages': []}
    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return state['now']
    class Fetcher:
        def get_security_quotes_safe(self, codes):
            state['now'] -= timedelta(seconds=30)
            return []
    def check_age(codes, quotes, frame, age, now, active, expression, maximum):
        state['ages'].append(age)
        return [], 0
    monkeypatch.setattr(mod, 'datetime', Clock)
    monkeypatch.setattr(mod, 'filter_watchlist', check_age)
    monkeypatch.setattr(TDXRealtimeFetcher, 'get_instance', lambda: Fetcher())
    dialog.main_window._is_market_session_active = lambda: True
    dialog.main_window._last_linkage_market_frame_at = time.monotonic() - 2
    path = tmp_path / 'clock.blk'
    path.write_text('1600000\n', encoding='utf-8')
    dialog._append_path(str(path))
    dialog._block_actions[str(path)].setChecked(True)
    deadline = time.monotonic() + 3
    while time.monotonic() < deadline and (dialog._busy or not state['ages']):
        app.processEvents()
        time.sleep(.01)
    assert state['ages'] and 2 <= state['ages'][0] < 5


def test_isolated_loopback_reconnect_next_day_and_strategy(dialog, app, monkeypatch, tmp_path):
    import pickle
    import queue
    import socket
    import struct
    from unittest.mock import Mock
    from ats import ipc_bridge, tdx_realtime_fetcher as tdx
    from ats.ui import tdx_watchlist_dialog as mod
    from ats.ui.main_window import ATSMainWindow

    state = {'now': datetime(2026, 11, 23, 8, 55), 'active': False, 'quotes': []}
    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return state['now']
    monkeypatch.setattr(mod, 'datetime', Clock)
    monkeypatch.setattr(ipc_bridge, 'datetime', Clock)
    monkeypatch.setattr(tdx, 'is_trading_time', lambda: (state['active'], 'test'))
    monkeypatch.setattr(tdx.TDXRealtimeFetcher, 'get_instance', lambda: SimpleNamespace(
        get_security_quotes_safe=lambda codes: state['quotes']))
    monkeypatch.setattr(mod.cct, 'get_day_istrade_date', lambda *args: True)
    events = queue.Queue()
    monkeypatch.setattr(ipc_bridge.IPCBridge, '_ack_data_frame', staticmethod(lambda body: events.put(('ack', body['ver']))))
    monkeypatch.setattr(ipc_bridge.IPCBridge, '_request_full_baseline', staticmethod(lambda: events.put(('request', None))))
    bridge = ipc_bridge.IPCBridge.__new__(ipc_bridge.IPCBridge)
    listener = bridge.start_realtime_listener(port=0, data_callback=lambda frame: events.put(('frame', frame)))
    parent = dialog.main_window
    parent._is_market_session_active = lambda: state['active']
    parent.current_df = None
    parent.lbl_ipc_status = Mock()
    parent.status_bar = Mock()
    for name in ('_sync_name_cache', '_refresh_linkage_quote_receipts', '_queue_distribution_projection',
                 '_trigger_realtime_ui_update', '_restore_persistent_monitors_on_data_ready'):
        setattr(parent, name, Mock())
    parent.query_expr = ''
    path = tmp_path / 'monitor.blk'
    path.write_text('1600000\n', encoding='utf-8')
    dialog._append_path(str(path))
    dialog._block_actions[str(path)].setChecked(True)
    dialog.strategy.setCurrentText('pct > 2')

    def drain_until(predicate, seconds=4):
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline:
            app.processEvents()
            if predicate():
                return
            time.sleep(.01)
        raise AssertionError('timed out waiting for monitor state: ' + dialog.status.currentMessage())

    def send(kind, version, frame, session='session-a'):
        body = {'type': kind, 'data': frame, 'sync_session': session, 'ver': version}
        payload = pickle.dumps(('UPDATE_DF_DATA', body))
        with socket.create_connection(('127.0.0.1', port), timeout=2) as sock:
            sock.sendall(b'DATA' + struct.pack('!I', len(payload)) + payload)

    def receive(expected):
        kind, value = events.get(timeout=3)
        assert kind == expected
        return value

    def frame(day, price, pct):
        return pd.DataFrame([dict(code='600000', name='测试', open=10, low=10, high=11,
                                  last_close=10.5, trade=price, pct=pct,
                                  dt=day.date().isoformat(), ticktime=day.isoformat())])

    try:
        deadline = time.monotonic() + 3
        port = 0
        while time.monotonic() < deadline and not port:
            try:
                port = bridge.server_socket.getsockname()[1]
            except (AttributeError, OSError):
                time.sleep(.01)
        assert port
        # 盘前和今日基线到达前，旧行情仅作参考。
        dialog._replace_rows([dict(code='600000', pct=1)])
        dialog._day = state['now'].date() - timedelta(days=1)
        dialog.refresh()
        assert dialog.table.model().rowCount() == 0
        old = state['now'] - timedelta(days=1)
        send('UPDATE_DF_ALL', 1, frame(old, 10.8, 3))
        ATSMainWindow._handle_realtime_data(parent, receive('frame'))
        assert receive('ack') == 1
        state.update(now=datetime(2026, 11, 23, 9, 31), active=True)
        dialog.refresh()
        drain_until(lambda: not dialog._busy)
        assert dialog.table.model().index(0, 8).data() == 'IPC参考'
        assert dialog.table.model().index(0, 10).data() == old.date().isoformat()

        # 今日全量与策略恢复；低于策略阈值的行不显示。
        send('UPDATE_DF_ALL', 2, frame(state['now'], 10.9, 3))
        ATSMainWindow._handle_realtime_data(parent, receive('frame'))
        assert receive('ack') == 2
        dialog.refresh()
        drain_until(lambda: not dialog._busy and dialog.table.model().rowCount() == 1)
        assert dialog.table.model().index(0, 8).data() == 'IPC'
        send('UPDATE_DF_DIFF', 3, pd.DataFrame([dict(code='600000', pct=1)]))
        ATSMainWindow._handle_realtime_data(parent, receive('frame'))
        assert receive('ack') == 3
        dialog.refresh()
        drain_until(lambda: not dialog._busy and dialog.table.model().rowCount() == 0)
        send('UPDATE_DF_DIFF', 4, pd.DataFrame([dict(code='600000', pct=4)]))
        ATSMainWindow._handle_realtime_data(parent, receive('frame'))
        assert receive('ack') == 4
        dialog.refresh()
        drain_until(lambda: not dialog._busy and dialog.table.model().rowCount() == 1)

        # IPC 版本缺口请求完整基线；行情超过有效期后禁止继续显示。
        send('UPDATE_DF_DIFF', 6, pd.DataFrame([dict(code='600000', pct=4)]))
        receive('request')
        state['now'] += timedelta(seconds=max(120, dialog.timer.interval() / 1000 * 2) + 1)
        dialog.refresh()
        drain_until(lambda: not dialog._busy)
        assert dialog.table.model().rowCount() == 0
        # 半包断开不能破坏监听器；后续连接提供新的完整快照。
        with socket.create_connection(('127.0.0.1', port), timeout=2) as sock:
            sock.sendall(b'DATA' + struct.pack('!I', 1024) + b'partial')
        send('UPDATE_DF_ALL', 7, frame(state['now'], 10.85, 4), session='reconnected')
        ATSMainWindow._handle_realtime_data(parent, receive('frame'))
        assert receive('ack') == 7
        dialog.refresh()
        drain_until(lambda: not dialog._busy and dialog.table.model().rowCount() == 1)
        quote = Quote(code='600000', open=10, low=10, high=11, last_close=10.5, price=10.95)
        quote.source_ts = state['now'].timestamp()
        state['quotes'] = [quote]
        dialog.refresh()
        drain_until(lambda: not dialog._busy and dialog.table.model().index(0, 8).data() == 'TDX')
        assert dialog.table.model().index(0, 3).data() == '10.95'
        state['quotes'] = []
        dialog.refresh()
        drain_until(lambda: not dialog._busy and dialog.table.model().index(0, 8).data() == 'IPC')

        # 次日盘前清空；仅增量不可继承上一日基线，直到新全量到达。
        state.update(now=datetime(2026, 11, 24, 8, 55), active=False)
        dialog._check_day()
        assert dialog.table.model().rowCount() == 0
        state.update(now=datetime(2026, 11, 24, 9, 31), active=True)
        send('UPDATE_DF_DIFF', 8, pd.DataFrame([dict(code='600000', pct=4)]), session='reconnected')
        receive('request')
        dialog.refresh()
        drain_until(lambda: not dialog._busy)
        assert dialog.table.model().index(0, 11).data() != '实时'
        send('UPDATE_DF_ALL', 9, frame(state['now'], 10.9, 4), session='next-day')
        ATSMainWindow._handle_realtime_data(parent, receive('frame'))
        assert receive('ack') == 9
        dialog.refresh()
        drain_until(lambda: not dialog._busy and dialog.table.model().rowCount() == 1)
        assert dialog.table.model().index(0, 0).data() == '600000'
    finally:
        bridge.stop_listener()
        listener.join(timeout=2)
