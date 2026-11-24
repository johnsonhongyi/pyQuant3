import os
import time
from datetime import datetime, timedelta
from types import SimpleNamespace

import pandas as pd
import pytest

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')

from ats.tdx_watchlist_monitor import _local_daily_quote, _read_local_daily, filter_watchlist, read_watchlist


class Quote(dict):
    pass


@pytest.fixture
def market():
    now = datetime.now().replace(hour=10, minute=0, second=0, microsecond=0)
    quote = Quote(code='600000', open=10, low=10, high=11, last_close=10.5, price=10.8)
    quote.source_ts = now.timestamp()
    frame = pd.DataFrame([dict(code='600000', open=10, low=10, high=10.95, close=10.1, nhigh=10.9, nlow=9.8,
                               last_close=10.5, trade=10.7, pct=1.9, name='浦发',
                               dt=now.date().isoformat(), ticktime=now.isoformat(), custom=42)]).set_index('code')
    return now, quote, frame


def test_read_block_deduplicates_and_rejects_indexes(tmp_path):
    path = tmp_path / 'watch.blk'
    path.write_bytes(b'1600000\r\n0000001\r\n1600000\r\n0399001\r\n1999999\r\n')
    assert read_watchlist(path) == ['600000', '000001']


def test_watchlist_market_codes_and_malformed_ipc_dates(tmp_path, market):
    from ats.tdx_watchlist_monitor import reference_watchlist

    path = tmp_path / 'bj.blk'
    path.write_text('2920274\n0920274\n920274\n1920274\n', encoding='utf-8')
    rejected = []
    assert read_watchlist(path, rejected=rejected) == ['920274']
    assert rejected == ['1920274']
    now, _, frame = market
    quotes = pd.concat([frame.rename(index={'600000': '000001'}),
                        frame.assign(dt=pd.NaT, ticktime=None)]).reset_index()
    missing, valid = reference_watchlist(['600000', '000001'], quotes, now, load_daily=False)
    assert 'price' not in missing
    assert valid['source'] == 'IPC参考'


def test_tdx_receipt_cannot_promote_a_stale_exchange_clock(market):
    from ats.tdx_realtime_fetcher import SourceTimedQuote
    from ats.tdx_watchlist_monitor import live_watchlist

    now, quote, frame = market
    receipt = now.timestamp()
    raw = SourceTimedQuote(dict(quote, servertime='9:30:00.000'), receipt, receipt)
    rows, _ = live_watchlist(['600000'], [raw], frame, 1, now, True)
    assert rows[0]['source'] == 'IPC'
    raw['servertime'] = '10:00:00.000'
    rows, _ = live_watchlist(['600000'], [raw], None, 1, now, True)
    assert rows[0]['source'] == 'TDX' and rows[0]['_quote_ts'] == receipt
    del raw['servertime']
    assert live_watchlist(['600000'], [raw], None, 1, now, True) == ([], 1)


def test_tdx_preferred_and_ipc_fallback(market):
    now, quote, frame = market
    rows, missing = filter_watchlist(['600000'], [quote], frame, 1, now, True)
    assert missing == 0 and rows[0]['source'] == 'TDX' and rows[0]['custom'] == 42
    assert (rows[0]['open'], rows[0]['high'], rows[0]['low'], rows[0]['close']) == (10, 11, 10, 10.8)
    assert (rows[0]['nhigh'], rows[0]['nlow']) == (10.9, 9.8)
    quote.source_ts = (now - timedelta(days=1)).timestamp()
    rows, missing = filter_watchlist(['600000'], [quote], frame, 1, now, True)
    assert missing == 0 and rows[0]['source'] == 'IPC' and rows[0]['price'] == 10.7


def test_stale_ipc_not_merged_into_fresh_tdx(market):
    from ats import tdx_watchlist_monitor as monitor

    now, quote, frame = market
    frame.loc['600000', 'dt'] = (now - timedelta(days=1)).date().isoformat()
    rows, missing = monitor.live_watchlist(['600000'], [quote], frame, 1, now, True)
    assert missing == 0 and rows[0]['name'] == '浦发' and 'custom' not in rows[0]
    assert 'nhigh' not in rows[0] and 'nlow' not in rows[0]
    result = monitor.evaluate_watchlist(rows, frame, monitor.DEFAULT_EXPRESSION)
    assert not result.matches and result.issues == {'600000': '缺失策略字段 nhigh'}
    assert monitor.evaluate_watchlist(rows, frame, 'close > open').matches == {'600000'}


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
    frame.loc['600000', 'nhigh'] = 10.4
    assert not filter_watchlist(['600000'], [quote], frame, 1, now, True)[0]
    quote['high'] = 11
    quote['low'] = 9.9
    frame.loc['600000', 'nhigh'] = 11
    assert not filter_watchlist(['600000'], [quote], frame, 1, now, True)[0]
    assert not filter_watchlist(['600000'], [quote], frame, 1, now, False)[0]


def test_reference_strategy_keeps_ipc_indicators_and_excludes_nonmatching_stocks(monkeypatch, market):
    from ats import tdx_watchlist_monitor as monitor

    now, _, frame = market
    frame.loc['600000', ['last_close', 'lastp', 'lastp1d', 'nhigh', 'dff', 'ch_bc2']] = [
        float('nan'), 5.0, 10.5, 10.9, 1.7, 4,
    ]
    frame.loc['000001'] = frame.loc['600000']
    frame.loc['000001', 'open'] = 10.1
    monkeypatch.setattr(monitor, '_local_daily_quote', lambda *args: None)
    monkeypatch.setattr(monitor, '_read_local_daily', lambda *args: None)
    references = monitor.reference_watchlist(['600000', '000001'], frame, now)
    rows, status = monitor.filter_reference_watchlist(references, frame, 'open == low and nhigh > lastp1d')
    assert len(rows) == 1 and rows[0]['code'] == '600000'
    assert rows[0]['last_close'] == 10.5
    assert rows[0]['nhigh'] == 10.9 and rows[0]['nlow'] == 9.8
    assert rows[0]['dff'] == 1.7 and rows[0]['ch_bc2'] == 4
    assert rows[0]['freshness'] == '参考'
    assert '参考策略命中 1 只' in status


def test_realtime_strategy_uses_the_displayed_tdx_quote(market):
    from ats import tdx_watchlist_monitor as monitor

    now, quote, frame = market
    quote['low'] = 9.9
    rows, missing = monitor.live_watchlist(['600000'], [quote], frame, 1, now, True)
    assert not missing and rows[0]['open'] == 10 and rows[0]['low'] == 9.9
    result = monitor.evaluate_watchlist(rows, frame, monitor.DEFAULT_EXPRESSION)
    assert not result.matches and not result.issues
    reports, issue = monitor.diagnose_watchlist_row(rows[0], monitor.DEFAULT_EXPRESSION, result)
    assert not issue and not reports[0]['ok']
    assert reports[0]['sub_conditions'][0]['values'] == {'open': 10, 'low': 9.9}
    bad = monitor.evaluate_watchlist(rows, frame, 'open')
    assert not bad.matches and '600000' in bad.issues


@pytest.fixture(scope='module')
def qt_app():
    from PyQt6.QtWidgets import QApplication
    return QApplication.instance() or QApplication(['tdx-watchlist-test'])


@pytest.fixture
def app(qt_app):
    from PyQt6.QtCore import QCoreApplication, QEvent
    from ats.ui.tdx_watchlist_dialog import TdxWatchlistDialog

    yield qt_app
    for window in qt_app.topLevelWidgets():
        if isinstance(window, TdxWatchlistDialog):
            window.deleteLater()
    QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)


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
    column = next(i for i, (_, key) in enumerate(dialog.table.model().columns) if key == 'foo')
    assert dialog.table.model().index(0, column).data() == '7'
    dialog.table.setCurrentIndex(dialog.table.model().index(0, 0))
    dialog.table.sortByColumn(2, Qt.SortOrder.AscendingOrder)
    assert dialog.table.currentIndex().data() == '000001'
    resets = []
    dialog._model.modelReset.connect(lambda: resets.append(True))
    dialog._replace_rows([dict(code='600000', pct=8), dict(code='000001', pct=4)])
    assert dialog.table.model().index(0, 0).data() == '000001'
    assert dialog.table.currentIndex().data() == '000001'
    assert not resets
    dialog._day = datetime.now().date() - timedelta(days=1)
    dialog._check_day()
    assert dialog.table.model().rowCount() == 0


def test_watchlist_stock_menu_and_linkage_use_own_state_and_ats_dispatch(dialog, app, monkeypatch):
    from PyQt6.QtCore import Qt
    from PyQt6.QtTest import QTest
    from PyQt6.QtWidgets import QApplication, QMenu
    import data_utils
    import global_favorites
    from ats.ui import favorite_actions, ipo_detector_ipc, tdx_watchlist_dialog as mod

    calls, saved = [], {}
    host = dialog.main_window
    for method in ('link_stock', 'open_sbc_for_stock', 'on_stock_clicked', '_run_dna_audit_batch',
                   'on_sector_clicked', 'open_daily_limit_up_analyzer',
                   'open_hot_sector_leaderboard', 'open_sector_rotation_miner'):
        setattr(host, method, lambda *args, name=method, **kwargs: calls.append((name, args, kwargs)))
    monkeypatch.setattr(mod, 'save_config_nodes_async', lambda data, **kwargs: saved.update(data) or True)
    monkeypatch.setattr(global_favorites, 'GlobalFavoriteManager',
                        lambda: SimpleNamespace(is_favorite_stock=lambda code: False))
    monkeypatch.setattr(data_utils, 'send_code_via_pipe',
                        lambda payload, logger: calls.append(('pipe', payload, {})) or False)
    monkeypatch.setattr(favorite_actions, 'submit_favorite_action',
                        lambda _owner, *args, **kwargs: calls.append(('favorite', args, kwargs)))
    monkeypatch.setattr(ipo_detector_ipc, 'send_stock_to_ipo_detector',
                        lambda *args: calls.append(('ipo', args, {})) or True)

    path = '090.blk'
    first = dict(code='600000', name='甲', pct=3, watchlist=path, block_paths=(path,))
    second = dict(code='000001', name='乙', pct=1)
    dialog._block_members[path] = ['600000', '600001']
    dialog._replace_rows([first, second])
    app.processEvents()
    assert calls == []
    table = dialog.table
    index = table.model().index(0, 0)
    QTest.mouseClick(table.viewport(), Qt.MouseButton.LeftButton, pos=table.visualRect(index).center())
    QTest.qWait(dialog.linkage_timer.interval() + 50)
    QTest.keyClick(table, Qt.Key.Key_Down)
    QTest.qWait(dialog.linkage_timer.interval() + 50)
    QTest.keyClick(table, Qt.Key.Key_R)
    assert [(name, args) for name, args, _ in calls] == [
        ('link_stock', ('600000', '甲')), ('link_stock', ('000001', '乙')),
        ('open_sbc_for_stock', ('000001', '乙')),
    ]

    def activate(action_text):
        def execute(menu, _pos):
            action = next(action for action in menu.actions() if action_text in action.text())
            action.trigger()
        monkeypatch.setattr(QMenu, 'exec', execute)
        pos = table.visualRect(table.model().index(0, 0)).center()
        table.customContextMenuRequested.emit(pos)

    activate('复制股票代码')
    assert QApplication.clipboard().text() == '600000'
    activate('发送到异动联动')
    deadline = time.monotonic() + 2
    while dialog._pipe_busy and time.monotonic() < deadline:
        app.processEvents()
        time.sleep(.01)
    assert ('pipe', dict(code='600000', name='甲', high='0.0', lastp1d='0.0',
                         percent=0.0, price=0.0, volume=0), {}) in calls
    assert '异动联动发送失败' in dialog.status.currentMessage()
    activate('个股详情')
    activate('新股次新超短')
    activate('DNA 特征审计')
    activate('全系统重点关注')
    activate('设为自选监控专属置顶')
    assert saved['tdx_watchlist_pinned_codes'] == ['600000']
    table.sortByColumn(2, Qt.SortOrder.AscendingOrder)
    assert table.model().index(0, 0).data() == '600000'
    activate('板块成分股明细')
    activate('列表中仅筛选')
    assert table.model().rowCount() == 1
    dialog.clear_sector_button.click()
    assert table.model().rowCount() == 2
    assert ('on_sector_clicked', ('090.blk',), {'member_codes': ['600000', '600001']}) in calls
    assert {'on_stock_clicked', 'ipo', '_run_dna_audit_batch', 'favorite'} <= {name for name, _, _ in calls}


def test_stock_menu_limits_long_concepts_to_one_sector_and_fits_screen(dialog, app, monkeypatch):
    from PyQt6.QtWidgets import QMenu
    import global_favorites

    opened, menus = [], []
    monkeypatch.setattr(global_favorites, 'GlobalFavoriteManager',
                        lambda: SimpleNamespace(is_favorite_stock=lambda code: False))
    dialog.main_window.on_sector_clicked = lambda name, **kw: opened.append((name, kw))
    tags = '共封装光学(CPO);AI PC;华为手机;PCB概念;先进封装;' * 20
    first = dict(code='002815', name='崇达技术' * 30, pct=10, sector=tags,
                 industry='通信设备', block_paths=('090.blk', '099.blk'), watchlist='090.blk, 099.blk')
    second = dict(code='600000', name='乙', pct=2, industry='半导体', category='芯片;通信设备')
    third = dict(code='600001', name='丙', pct=1, category='通信设备制造')
    dialog._block_members['090.blk'] = ['002815']
    dialog._replace_rows([first, second, third])
    app.processEvents()

    def execute(menu, _pos):
        labels = [action.text() for action in menu.actions()]
        menus.append(labels)
        assert menu.maximumWidth() <= 440 and menu.sizeHint().width() <= 440
        assert sum('板块成分股明细' in label for label in labels) == 1
        assert not any(tags in label or '099.blk' in label for label in labels)
        next(action for action in menu.actions() if '板块成分股明细' in action.text()).trigger()

    monkeypatch.setattr(QMenu, 'exec', execute)
    table = dialog.table
    for column in (0, 9):
        table.customContextMenuRequested.emit(table.visualRect(table.model().index(0, column)).center())
    assert any('【通信设备】' in label for label in menus[0])
    assert opened == [('通信设备', {'member_codes': None}), ('090.blk', {'member_codes': ['002815']})]
    dialog._apply_sector_filter(('通信设备', None))
    assert [row['code'] for row in table.model().rows] == ['002815', '600000']


def test_watchlist_toggle_and_diagnosis_use_same_closed_market_snapshot(dialog, app, monkeypatch, tmp_path):
    from ats.ui import tdx_watchlist_dialog as mod

    now = datetime(2026, 11, 23, 16, 0)

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return now

    saved = {}
    evaluations = []
    evaluate = mod.evaluate_watchlist

    def evaluate_once(*args, **kwargs):
        evaluations.append(args[2])
        return evaluate(*args, **kwargs)

    monkeypatch.setattr(mod, 'datetime', Clock)
    monkeypatch.setattr(mod, 'save_config_nodes_async', lambda data, **kwargs: saved.update(data) or True)
    monkeypatch.setattr(mod, 'load_config_snapshot', lambda *args: saved)
    monkeypatch.setattr(mod, 'evaluate_watchlist', evaluate_once)
    dialog.tdx_quotes_enabled.setChecked(False)
    frame = pd.DataFrame([
        dict(code='002281', name='光迅科技', open=78.02, low=76.43, high=83.41, nhigh=83.41, trade=82.60, lastp1d=79.92),
        dict(code='688256', name='寒武纪', open=901.11, low=875.90, high=932.90, nhigh=932.90, trade=914.80, lastp1d=920.00),
        dict(code='688836', name='宇树科技', open=582.00, low=582.00, high=708.00, nhigh=708.00, trade=708.00, lastp1d=590.00),
    ]).set_index('code')
    frame['dt'] = '2026-11-23'
    dialog.main_window.current_df = frame
    path = tmp_path / '090.blk'
    path.write_text('0002281\n1688256\n1688836\n', encoding='utf-8')
    dialog.strategy.setCurrentText('open == low and nhigh > lastp1d')
    dialog._append_path(str(path))
    dialog._block_actions[str(path)].setChecked(True)

    def drain(predicate):
        deadline = time.monotonic() + 3
        while not predicate() and time.monotonic() < deadline:
            app.processEvents()
            time.sleep(.01)
        assert predicate()

    drain(lambda: not dialog._busy and dialog._last_result is not None)
    snapshot = dialog._last_result
    assert snapshot.reference and snapshot.evaluation.matches == {'688836'}
    assert evaluations == [mod.DEFAULT_EXPRESSION]
    assert [row['code'] for row in dialog.table.model().rows] == ['688836']
    dialog.filter_enabled.click()
    assert dialog._last_result is snapshot and not dialog._busy
    assert {row['code'] for row in dialog.table.model().rows} == {'002281', '688256', '688836'}
    assert saved['tdx_watchlist_filter_enabled'] is False
    dialog.filter_enabled.click()
    assert dialog._last_result is snapshot and dialog.table.model().rowCount() == 1
    dialog.diagnostic_code.setText('002281')
    dialog._diagnose_from_input()
    drain(lambda: getattr(dialog, '_diagnostic_dialog', None) is not None)
    report = dialog._diagnostic_dialog
    summary = report.summary_text.toPlainText()
    assert '策略判定 不符合' in summary and 'IPC参考' in summary and '2026-11-23' in summary
    assert '78.02' in summary and '76.43' in summary and '83.41' in summary and '79.92' in summary
    assert report.report_data[0]['sub_conditions'][0]['ok'] is False
    assert report.report_data[0]['sub_conditions'][1]['ok'] is True
    report._filter_fields('lastp1d')
    assert report.fields_text.toPlainText() == 'lastp1d = 79.92'
    dialog.filter_enabled.click()
    reopened = mod.TdxWatchlistDialog(dialog.main_window)
    assert not reopened.filter_enabled.isChecked()
    reopened.close()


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


@pytest.fixture
def watchlist_workspace(app, monkeypatch, tmp_path):
    from PyQt6.QtWidgets import QMainWindow
    from ats.ui import styles, tdx_watchlist_dialog as mod
    from ats.ui.ats_window_manager import ATSWindowManager
    from ats.ui.main_window import ATSMainWindow

    config_path = str(tmp_path / 'window_config.json')
    read_config = styles.load_config_snapshot
    write_config = styles.save_config_nodes_async
    monkeypatch.setattr(styles, 'load_config_snapshot', lambda *args: read_config(config_path))
    monkeypatch.setattr(mod, 'load_config_snapshot', styles.load_config_snapshot)
    monkeypatch.setattr(mod, 'save_config_nodes_async',
                        lambda updates, **kwargs: write_config(updates, config_path=config_path))
    monkeypatch.setattr(mod, 'setup_header_persistence', lambda *args, **kwargs: None)
    hosts = []

    class Host(ATSMainWindow):
        def __init__(self):
            QMainWindow.__init__(self)
            self._ipo_detector_enabled = False
            self.search_histories = {}
            self.window_manager = ATSWindowManager()
            self.addToolBar('窗口').addWidget(self._create_tdx_watchlist_button())
            monkeypatch.setattr(self.window_manager, '_get_dpi_scale_config_files', lambda: [config_path])
            hosts.append(self)

        def _apply_unified_layout_on_ready(self):
            pass

        def closeEvent(self, event):
            QMainWindow.closeEvent(self, event)

    yield Host, styles.load_config_snapshot, styles.flush_config_writer
    for host in hosts:
        watchlist = getattr(host, '_tdx_watchlist_dialog', None)
        if watchlist is not None:
            watchlist.close()
        host.close()
        host.deleteLater()
    app.processEvents()
    assert styles.flush_config_writer()


@pytest.mark.parametrize('dock_hidden', [False, True])
def test_watchlist_startup_restores_last_exit_state(watchlist_workspace, monkeypatch, tmp_path, dock_hidden):
    from PyQt6.QtTest import QTest

    Host, read_config, flush = watchlist_workspace
    previous = Host()
    watchlist = previous.open_tdx_watchlist_monitor()
    if dock_hidden:
        watchlist._magnetic_dock.detect_and_snap(force_nearest=True)
        assert watchlist._magnetic_dock.hide_to_edge()
    else:
        watchlist.chk_on_top.click()
    rect = watchlist.window_restore_geometry()
    previous._is_closing = True
    watchlist.close()
    assert flush() and read_config()['tdx_watchlist_window_state']['is_open']

    current = Host()
    current.show()
    assert getattr(current, '_tdx_watchlist_dialog', None) is None
    if dock_hidden:
        import sys_utils
        from ats.ui import intraday_strategy_dialog as sbc
        from tk_gui_modules import gui_config

        restored_after_sbc = []
        with monkeypatch.context() as isolated:
            isolated.setattr(sys_utils, 'get_app_root', lambda: str(tmp_path))
            isolated.setattr(gui_config, 'WINDOW_CONFIG_FILE', str(tmp_path / 'window_config.json'))
            isolated.setattr(sbc, 'get_ats_closing_flag_path', lambda: str(tmp_path / '.ats_closing'))
            isolated.setattr(sbc, 'restore_all_open_sbc_windows',
                             lambda *args, **kwargs: restored_after_sbc.append(hasattr(current, '_tdx_watchlist_dialog')))
            current._restore_persistent_monitors_on_data_ready()
            current._restore_tdx_watchlist_on_startup()
            assert current._watchlist_startup_waiting and not hasattr(current, '_tdx_watchlist_dialog')
            QTest.qWait(1150)
        assert restored_after_sbc == [False]
    else:
        QTest.qWait(1850)
    restored = current._tdx_watchlist_dialog
    assert restored.window_restore_geometry().size() == rect.size()
    assert restored.is_hidden_state == dock_hidden and restored.stays_on_top != dock_hidden
    assert current.btn_tdx_watchlist.property('watchlistState') == ('docked' if dock_hidden else 'open')
    assert restored.is_open_for_restore() and not restored.timer.isActive()
    restored.close()
    current._is_closing = True
    restored.close()  # ATS 再次遍历顶层窗口时不能把已手动关闭的窗口标成打开。
    assert flush() and not read_config()['tdx_watchlist_window_state']['is_open']
    next_start = Host()
    next_start._restore_tdx_watchlist_on_startup()
    assert not hasattr(next_start, '_tdx_watchlist_dialog')


def test_watchlist_ats_snapshot_reopens_and_applies_layout(watchlist_workspace):
    Host, read_config, flush = watchlist_workspace
    host = Host()
    host.btn_tdx_watchlist.click()
    watchlist = host._tdx_watchlist_dialog
    watchlist.chk_on_top.click()
    watchlist.resize(610, 310)
    assert host.save_window_snapshot(1)['success']
    watchlist.close()
    assert flush()
    assert 'tdx_watchlist_dialog' not in host.window_manager.collect_all_ats_windows(host)

    target = Host()
    count, names = target.restore_window_snapshot(1)
    assert count >= 1 and 'tdx_watchlist_dialog' in names
    loaded = target._tdx_watchlist_dialog
    assert loaded.isVisible() and loaded.chk_on_top.isChecked() and loaded._applied_on_top
    assert target.btn_tdx_watchlist.property('watchlistState') == 'open'
    assert (loaded.width(), loaded.height()) == (610, 310)
    loaded.chk_on_top.click()
    loaded._magnetic_dock.detect_and_snap(force_nearest=True)
    assert loaded._magnetic_dock.hide_to_edge()
    edge = loaded.anchor_edge
    assert target.save_window_snapshot(2)['success']
    target.open_tdx_watchlist_monitor()
    loaded.chk_on_top.click()
    assert loaded.chk_on_top.isChecked()
    assert 'tdx_watchlist_dialog' in target.restore_window_snapshot(2)[1]
    assert loaded.is_hidden_state and loaded.anchor_edge == edge and not loaded._applied_on_top
    assert target.btn_tdx_watchlist.property('watchlistState') == 'docked'
    assert not read_config()['tdx_watchlist_window_state']['is_open']


def test_watchlist_toolbar_tracks_window_and_dock(watchlist_workspace, app):
    from PyQt6.QtCore import Qt
    from PyQt6.QtTest import QTest

    Host, _, _ = watchlist_workspace
    host = Host()
    host.show()
    button = host.btn_tdx_watchlist
    assert button.property('watchlistState') == 'closed'
    QTest.mouseClick(button, Qt.MouseButton.LeftButton)
    watchlist = host._tdx_watchlist_dialog
    assert watchlist.isVisible() and button.property('watchlistState') == 'open'

    dock = watchlist._magnetic_dock
    dock.detect_and_snap(force_nearest=True)
    assert dock.hide_to_edge() and dock.handle.isVisible()
    assert button.property('watchlistState') == 'docked' and '磁吸收起' in button.toolTip()
    QTest.mouseClick(dock.handle, Qt.MouseButton.LeftButton)
    assert watchlist.isVisible() and button.property('watchlistState') == 'open'
    assert dock.hide_to_edge()
    QTest.mouseClick(button, Qt.MouseButton.LeftButton)
    assert watchlist.isVisible() and button.property('watchlistState') == 'open'

    dock.undock_to_free_window()
    watchlist.showMinimized()
    app.processEvents()
    assert button.property('watchlistState') == 'minimized'
    QTest.mouseClick(button, Qt.MouseButton.LeftButton)
    assert watchlist.isVisible() and not watchlist.isMinimized() and button.property('watchlistState') == 'open'
    watchlist.close()
    assert button.property('watchlistState') == 'closed' and '点击打开' in button.toolTip()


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
    import threading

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
    np.array([(20261117, 1010, 1060, 980, 1000, 1200, 100, 0),
              (20261118, 1010, 1060, 980, 1000, 1200, 100, 0),
              (20261119, 1010, 1060, 980, 1000, 1200, 100, 0),
              (20261120, 1020, 1110, 1020, 1090, 2000, 200, 0)], dtype=tdd.DAY_DTYPE).tofile(day)
    first, second = tmp_path / '090.blk', tmp_path / '099.blk'
    first.write_text('1600000\n0000001\n', encoding='utf-8')
    second.write_text('1600000\n0000002\n', encoding='utf-8')
    quote = Quote(code='000001', open=10, low=10, high=11, last_close=10, price=10.6)
    quote.source_ts = now.timestamp()
    requests = []
    release = threading.Event()

    def fetch(codes):
        requests.append(codes)
        if len(codes) == 3:
            release.wait(4)
        return [quote]

    monkeypatch.setattr(mod, 'datetime', Clock)
    monkeypatch.setattr(mod.cct, 'get_day_istrade_date', lambda day: day.weekday() < 5)
    monkeypatch.setattr(tdd, 'basedir', str(tmp_path))
    monkeypatch.setattr(tdd, 'exp_path', str(tmp_path))
    monkeypatch.setattr(monitor, '_local_daily_quote', _local_daily_quote)
    monkeypatch.setattr(monitor, '_read_local_daily', _read_local_daily)
    monkeypatch.setattr(TDXRealtimeFetcher, 'get_instance', lambda: SimpleNamespace(get_security_quotes_safe=fetch))
    dialog.filter_enabled.setChecked(False)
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
    try:
        deadline = time.monotonic() + 3
        while time.monotonic() < deadline:
            app.processEvents()
            if dialog._busy and any(
                row.get('source') == '本地日线' and row['watchlist'] == '090.blk, 099.blk'
                for row in dialog._model.rows
            ):
                break
            time.sleep(.01)
        else:
            pytest.fail('等待 TDX 时未显示本地日线')
    finally:
        release.set()
    deadline = time.monotonic() + 4
    while dialog._busy and time.monotonic() < deadline:
        app.processEvents()
        time.sleep(.01)
    assert requests[-1] == ['600000', '000001', '000002']
    rows = {row['code']: row for row in dialog.table.model().rows}
    assert rows['600000']['price'] == 10.9 and rows['600000']['trade_date'] == '2026-11-20'
    assert rows['600000']['last_close'] == 10
    assert rows['600000']['watchlist'] == '090.blk, 099.blk'
    assert rows['000001']['source'] == 'TDX参考' and rows['000001']['trade_date'] == '未知'
    assert rows['000002']['freshness'] == '待行情' and 'price' not in rows['000002']
    assert '非连续交易时段' in dialog.status.currentMessage()


def test_magnetic_reopen_and_child_keyboard(dialog, app, monkeypatch):
    from PyQt6.QtCore import Qt
    from PyQt6.QtTest import QTest
    from ats.ui import tdx_watchlist_dialog as mod
    saved = {}
    monkeypatch.setattr(mod, 'save_config_nodes_async', lambda data, **kwargs: saved.update(data) or True)
    monkeypatch.setattr(mod, 'load_config_snapshot', lambda *args: saved)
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
    dialog.activateWindow()
    dialog.table.setFocus()
    app.processEvents()
    QTest.keyClick(dialog.table, Qt.Key.Key_T)
    assert dialog.stays_on_top and dialog.chk_on_top.isChecked() and dialog.anchor_edge is None
    editor = dialog.strategy.lineEdit()
    editor.setFocus()
    QTest.keyClicks(editor, 't')
    assert editor.text() == 't' and dialog.stays_on_top
    dialog.close()
    dialog.show()
    app.processEvents()
    assert dialog.isVisible() and dialog.chk_on_top.isChecked()
    dialog.close()
    reopened = mod.TdxWatchlistDialog(dialog.main_window)
    reopened.show()
    app.processEvents()
    assert reopened.stays_on_top and reopened.chk_on_top.isChecked()
    reopened.chk_on_top.click()
    assert not reopened.stays_on_top and not saved['tdx_watchlist_stays_on_top']
    reopened.close()


def test_background_multiple_files_fallback_strategy_and_refresh(dialog, app, monkeypatch, tmp_path):
    import threading
    from ats import tdx_watchlist_monitor as monitor
    from ats.ui import tdx_watchlist_dialog as mod
    from ats.tdx_realtime_fetcher import TDXRealtimeFetcher

    now = datetime.now().replace(hour=10, minute=0, second=0, microsecond=0)
    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return now

    monkeypatch.setattr(mod, 'datetime', Clock)
    frame = pd.DataFrame([
        dict(code=code, open=10, low=10, high=11, nhigh=11, last_close=10.5, trade=price,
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
    reads = []
    monkeypatch.setattr(monitor, '_local_daily_quote', lambda code, day: reads.append(code))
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
    assert dialog.edit_timer.interval() == 6000
    dialog.edit_timer.setInterval(80)
    applied = dialog._expression()
    generation = dialog._generation
    dialog.strategy.setCurrentText('p')
    dialog.strategy.setCurrentText('pct')
    dialog.strategy.setCurrentText('pct > 2.5')
    assert dialog._expression() == applied and dialog._generation == generation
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
    assert not reads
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


def test_tdx_quote_switch_persists_and_leaves_ipc_refresh_available(dialog, app, monkeypatch, tmp_path, market):
    from ats.tdx_realtime_fetcher import TDXRealtimeFetcher
    from ats.ui import tdx_watchlist_dialog as mod

    _, quote, frame = market
    saved = {}
    requests = []

    def fetch(codes):
        requests.append(codes)
        return [quote]

    def expect_source(window, source):
        deadline = time.monotonic() + 3
        while time.monotonic() < deadline:
            app.processEvents()
            if not window._busy and window._model.rows and window._model.rows[0]['source'] == source:
                return
            time.sleep(.01)
        pytest.fail(f'未刷新到 {source} 行情')

    monkeypatch.setattr(TDXRealtimeFetcher, 'get_instance', lambda: SimpleNamespace(get_security_quotes_safe=fetch))
    monkeypatch.setattr(mod, 'save_config_nodes_async', lambda updates, **kwargs: saved.update(updates) or True)
    monkeypatch.setattr(mod, 'load_config_snapshot', lambda *args: saved)
    dialog.main_window.current_df = frame
    dialog.main_window._last_linkage_market_frame_at = time.monotonic()
    assert dialog.tdx_quotes_enabled.isChecked()
    dialog.tdx_quotes_enabled.click()
    assert not dialog.interval.isEnabled()
    assert saved['tdx_watchlist_tdx_quotes_enabled'] is False
    path = tmp_path / 'quotes.blk'
    path.write_text('1600000\n', encoding='utf-8')
    dialog._append_path(str(path))
    dialog._block_actions[str(path)].setChecked(True)
    expect_source(dialog, 'IPC')
    assert not requests
    dialog.tdx_quotes_enabled.click()
    expect_source(dialog, 'TDX')
    assert requests == [['600000']]
    assert dialog._model.rows[0]['close'] == 10.8
    assert dialog._model.rows[0]['nhigh'] == 10.9
    dialog.tdx_quotes_enabled.click()
    expect_source(dialog, 'IPC')
    dialog.close()

    reopened = mod.TdxWatchlistDialog(dialog.main_window)
    assert not reopened.tdx_quotes_enabled.isChecked()
    reopened.show()
    expect_source(reopened, 'IPC')
    assert requests == [['600000']]
    local_reads = []
    monkeypatch.setattr(mod, 'fill_reference_daily', lambda rows, now: local_reads.append(rows) or rows)
    reopened.main_window.current_df = None
    reopened.refresh()
    deadline = time.monotonic() + 3
    while reopened._busy and time.monotonic() < deadline:
        app.processEvents()
        time.sleep(.01)
    assert not reopened._busy and not reopened._model.rows
    assert not local_reads and requests == [['600000']]
    reopened.close()


def _wait_for_watchlist(app, predicate):
    deadline = time.monotonic() + 3
    while time.monotonic() < deadline:
        app.processEvents()
        if predicate():
            return
        time.sleep(.01)
    pytest.fail('自选监控状态更新超时')


def test_fund_index_tab_uses_tdx_with_stock_ipc_and_exports_filtered_results(dialog, app, monkeypatch, tmp_path, market):
    import linkage_service
    from JohnsonUtil import stock_sender
    from ats.tdx_realtime_fetcher import SourceTimedQuote, TDXRealtimeFetcher
    from ats.ui import tdx_watchlist_dialog as mod

    now, _, frame = market
    # 属于不同市场的同代码证券必须保持独立。
    path = tmp_path / 'mixed.blk'
    path.write_text('1600000\n0000001\n1999999\n1000001\n1510300\n0159915\n2899050\n', encoding='utf-8')
    assert read_watchlist(path) == ['600000', '000001']
    targets = ['1000001', '1510300', '0159915', '2899050']
    assert read_watchlist(path, nonstocks=True) == targets

    calls = []
    ipc_requests = []
    dialog.main_window.current_df = frame
    dialog.main_window._last_linkage_market_frame_at = time.monotonic()
    dialog.main_window._request_watchlist_full_sync = lambda *args, **kwargs: ipc_requests.append(args)

    def fetch(codes, **kwargs):
        calls.append((codes, kwargs))
        return [SourceTimedQuote(dict(code=code, price=1.003, open=1.001, low=1.001, high=1.004,
                                      last_close=1.01 if code in ('0159915', '2899050') else 1.002,
                                      vol=10, servertime='9:59:59.125'), now.timestamp(), now.timestamp())
                for code in codes]

    monkeypatch.setattr(TDXRealtimeFetcher, 'get_instance', lambda: SimpleNamespace(get_security_quotes_safe=fetch))
    monkeypatch.setattr(mod.cct, 'get_all_valid_tdx_dirs', lambda: [])
    dialog.tdx_quotes_enabled.setChecked(False)
    dialog._append_path(str(path), checked=True)
    dialog.refresh()
    _wait_for_watchlist(app, lambda: not dialog._busy and dialog._last_result is not None)
    assert dialog._last_result.rows[0]['source'] == 'IPC'
    assert not calls
    stock_expression = dialog._expression()
    dialog.instrument_tabs.setCurrentIndex(1)
    _wait_for_watchlist(app, lambda: not dialog._busy and dialog._model.rowCount() == 2)
    assert calls == [(targets, {'market_codes': True})]
    assert dialog._last_result.evaluation.matches == {'1000001', '1510300'}
    assert all(row['source'] == 'TDX' and row['price'] == 1.003 for row in dialog._model.rows)
    assert all(dialog._model.index(row, 3).data() == '1.003' for row in range(2))

    messages = []
    sender = stock_sender.StockSender.__new__(stock_sender.StockSender)
    sender.tdx_window_handle = 123
    sender._UWM_STOCK = 456
    sender.callback = None
    service = SimpleNamespace(sender=sender, _init_sender=lambda: None)
    monkeypatch.setattr(stock_sender.win32gui, 'IsWindow', lambda hwnd: True)
    monkeypatch.setattr(stock_sender.win32gui, 'PostMessage', lambda *args: messages.append(args))
    monkeypatch.setattr(linkage_service, 'get_link_manager', lambda: SimpleNamespace(
        push=lambda code, flags, auto: linkage_service.LinkageService._execute(service, dict(code=code, flags=flags, auto=auto))))
    dialog.main_window.cb_tdx = SimpleNamespace(isChecked=lambda: True)
    dialog.main_window.cb_ths = SimpleNamespace(isChecked=lambda: True)
    dialog.main_window.cb_vis = SimpleNamespace(isChecked=lambda: True)
    for code in ('1510300', '1000001'):
        row = next(i for i, item in enumerate(dialog._model.rows) if item['code'] == code)
        dialog.table.clicked.emit(dialog._model.index(row, 0))
        _wait_for_watchlist(app, lambda: not dialog.linkage_timer.isActive())
    assert messages == [(123, 456, 7510300, 0), (123, 456, 7999999, 0)]
    dialog.main_window.cb_tdx = SimpleNamespace(isChecked=lambda: False)
    dialog.table.row_navigated.emit(dialog._model.index(0, 0))
    _wait_for_watchlist(app, lambda: not dialog.linkage_timer.isActive())
    assert len(messages) == 2

    dialog._refresh_all()
    _wait_for_watchlist(app, lambda: not dialog._busy and dialog._model.rowCount() == 2)
    assert calls[-1] == (targets, {'market_codes': True, 'refresh': True})
    assert not ipc_requests

    saved = tmp_path / 'filtered.blk'
    monkeypatch.setattr(mod.QFileDialog, 'getSaveFileName', lambda *args, **kwargs: (str(saved), ''))
    monkeypatch.setattr(dialog, '_block_picker_directory', lambda: str(tmp_path))
    monkeypatch.setattr(mod.cct, 'get_tdx_dir_blocknew', lambda: str(tmp_path) + '/')
    dialog.save_block_button.click()
    _wait_for_watchlist(app, lambda: not dialog._saving_block)
    assert saved.read_bytes().splitlines() == [b'1000001', b'1510300']

    dialog.instrument_tabs.setCurrentIndex(0)
    _wait_for_watchlist(app, lambda: not dialog._busy and dialog._last_result is not None)
    assert not dialog.tdx_quotes_enabled.isChecked()
    assert dialog._expression() == stock_expression
    assert dialog._last_result.rows[0]['source'] == 'IPC'


def test_fund_index_tab_uses_dated_timeline_when_live_quotes_are_empty(dialog, app, monkeypatch, tmp_path, market):
    from ats.tdx_realtime_fetcher import TDXRealtimeFetcher
    from ats.ui import tdx_watchlist_dialog as mod

    now, _, _ = market
    yesterday = (now.date() - timedelta(days=1)).isoformat()
    today = now.date().isoformat()
    monkeypatch.setattr(mod.cct, 'get_last_trade_date', lambda *_: yesterday)
    monkeypatch.setattr(mod.cct, 'get_all_valid_tdx_dirs', lambda: [])
    prices = {'1510300': (40.57, 40.23), '1000001': (3562.98, 3538.95), '1880885': (326.84, 320.20)}
    today_calls = []

    def timeline(code, session):
        assert session in (today, yesterday)
        if session == today:
            today_calls.append(code)
        price = prices[code][session != today]
        count = 31 if session == today else 240
        return [dict(price=price, vol=10)] * count

    fetcher = SimpleNamespace(get_security_quotes_safe=lambda *args, **kwargs: [],
                              fetch_market_timeline=timeline)
    monkeypatch.setattr(TDXRealtimeFetcher, 'get_instance', lambda: fetcher)
    block = tmp_path / 'etf-index.blk'
    block.write_text('1510300\n1999999\n1880885\n', encoding='utf-8')
    dialog.instrument_tabs.setCurrentIndex(1)
    dialog.filter_enabled.setChecked(False)
    dialog._append_path(str(block), checked=True)
    dialog.refresh()
    _wait_for_watchlist(app, lambda: not dialog._busy and dialog._model.rowCount() == 3)

    rows = {row['code']: row for row in dialog._model.rows}
    assert set(today_calls) == set(rows) == set(prices)
    assert (rows['1510300']['price'], rows['1510300']['lastp1d']) == (4.057, 4.023)
    assert rows['1000001']['price'] == 3562.98 and rows['1880885']['price'] == 326.84
    assert all(row['source'] == 'TDX分时参考' and row['freshness'] == '参考'
               and row['trade_date'] == today and row['ticktime'] == f'{today} 10:00:00'
               and row['volume'] == 300 and row['open'] is None and row.get('amount') is None
               for row in rows.values())
    assert not dialog._last_result.evaluation.matches
    dialog.filter_enabled.setChecked(True)
    assert dialog._model.rowCount() == 0 and '3 只待评估' in dialog._status_text


def test_fund_index_tab_names_and_dated_reference_when_tdx_returns_no_quotes(dialog, app, monkeypatch, tmp_path, market):
    from struct import pack
    from ats.tdx_realtime_fetcher import TDXRealtimeFetcher
    from ats.ui import tdx_watchlist_dialog as mod

    now, _, _ = market
    close = now.replace(hour=16)

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return close

    monkeypatch.setattr(mod, 'datetime', Clock)
    monkeypatch.setattr(mod.cct, 'get_all_valid_tdx_dirs', lambda: [])
    t0002 = tmp_path / 'T0002'
    block_dir = t0002 / 'blocknew'
    cache_dir = t0002 / 'hq_cache'
    day_dir = tmp_path / 'Vipdoc' / 'sh' / 'lday'
    for folder in (block_dir, cache_dir, day_dir):
        folder.mkdir(parents=True)
    block = block_dir / 'mix.blk'
    block.write_text('1588000\n1589020\n', encoding='utf-8')
    block_name = '指数观察'.encode('gbk')
    (block_dir / 'blocknew.cfg').write_bytes(block_name.ljust(50, b'\0') + b'MIX'.ljust(70, b'\0'))
    record = bytearray(314)
    record[:6] = b'588000'
    name = '科创50ETF'.encode('gbk')
    record[23:23 + len(name)] = name
    (cache_dir / 'shm.tnf').write_bytes(bytes(50) + record)

    yesterday = int((close.date() - timedelta(days=1)).strftime('%Y%m%d'))
    today = int(close.date().strftime('%Y%m%d'))
    previous = pack('<5IfII', yesterday, 1000, 1002, 998, 1000, 50, 10, 0)
    latest = pack('<5IfII', today, 1001, 1004, 1001, 1003, 36834648, 10, 0)
    (day_dir / 'sh588000.day').write_bytes(previous + latest)
    (day_dir / 'sh589020.day').write_bytes(previous)
    lookup = []

    def names(codes):
        lookup.extend(codes)
        return {'1589020': '测试ETF'}

    fetcher = SimpleNamespace(get_security_quotes_safe=lambda *args, **kwargs: [], get_market_security_names=names)
    monkeypatch.setattr(TDXRealtimeFetcher, 'get_instance', lambda: fetcher)
    dialog.instrument_tabs.setCurrentIndex(1)
    assert dialog.instrument_tabs.parentWidget() is dialog.blocks_button.parentWidget()
    assert dialog.table is dialog._quote_pages.currentWidget()
    dialog._append_path(str(block), checked=True)
    dialog.refresh()
    _wait_for_watchlist(app, lambda: not dialog._busy and dialog._last_result is not None)
    rows = {row['code']: row for row in dialog._last_result.rows}
    assert rows['1588000']['name'] == '科创50ETF'
    assert rows['1588000']['source'] == '本地日线' and rows['1588000']['price'] == 1.003
    assert rows['1588000']['freshness'] == '参考'
    assert rows['1588000']['watchlist'] == '指数观察'
    assert rows['1588000']['amount'] == 36834648
    assert dialog._block_actions[str(block)].text() == '指数观察 (mix.blk)'
    amount_col = next(i for i, (_, key) in enumerate(dialog._model.columns) if key == 'amount')
    assert dialog._model.columns[amount_col][0] == '成交额(亿)'
    assert dialog._model.index(0, amount_col).data() == '0.37'
    assert rows['1589020']['name'] == '测试ETF' and 'price' not in rows['1589020']
    assert lookup == ['1589020'] and 'TDX 未返回盘口' in dialog.status.currentMessage()


def test_ipc_takes_over_while_tdx_is_busy_and_expires_each_tick(dialog, app, monkeypatch, tmp_path, market):
    import threading
    from ats.tdx_realtime_fetcher import TDXRealtimeFetcher
    from ats.ui import tdx_watchlist_dialog as mod

    now, quote, frame = market
    state = {'now': now + timedelta(minutes=3)}

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return state['now']

    quote.source_ts = state['now'].timestamp()
    frame['ticktime'] = (state['now'] - timedelta(seconds=115)).isoformat()
    monkeypatch.setattr(mod, 'datetime', Clock)
    entered, release = threading.Event(), threading.Event()
    requests = []

    def fetch(codes):
        requests.append(codes)
        if len(requests) > 1:
            entered.set()
            assert release.wait(4)
        return [quote]

    monkeypatch.setattr(TDXRealtimeFetcher, 'get_instance', lambda: SimpleNamespace(get_security_quotes_safe=fetch))
    dialog.main_window.current_df = frame
    dialog.main_window._last_linkage_market_frame_at = time.monotonic()
    path = tmp_path / 'takeover.blk'
    path.write_text('1600000\n', encoding='utf-8')
    dialog._append_path(str(path))
    dialog._block_actions[str(path)].setChecked(True)
    _wait_for_watchlist(app, lambda: not dialog._busy and dialog._model.rows[0]['source'] == 'TDX')
    result = dialog._last_result
    assert dialog._expire_quotes(result, state['now'] + timedelta(seconds=15))
    assert result.rows[0]['source'] == 'TDX' and 'nhigh' not in result.rows[0]
    assert result.evaluation.issues['600000'] == 'IPC 策略字段已过期'
    dialog.refresh()
    assert entered.wait(2)
    try:
        dialog.tdx_quotes_enabled.click()
        assert not dialog._model.rows
        _wait_for_watchlist(app, lambda: not dialog._busy and dialog._model.rows[0]['source'] == 'IPC')
        assert True in dialog._refresh_jobs
        state['now'] += timedelta(seconds=15)
        dialog._check_market()
        assert not dialog._model.rows
        assert dialog._last_result.evaluation.issues['600000'] == '实时报价已过期'
    finally:
        release.set()
    _wait_for_watchlist(app, lambda: not dialog._refresh_jobs)
    assert not dialog._model.rows and len(requests) == 2


def test_tdx_structure_and_velocity_use_actual_history_and_follow_selected_mode(dialog, app, monkeypatch, tmp_path):
    from types import MethodType
    from ats import tdx_watchlist_monitor as monitor
    from ats.tdx_realtime_fetcher import TDXRealtimeFetcher
    from ats.ui import tdx_watchlist_dialog as mod

    state = {'now': datetime(2026, 11, 23, 10, 10), 'price': 11.4}

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return state['now']

    dates = pd.bdate_range(end='2026-11-20', periods=21).append(pd.DatetimeIndex(['2026-11-23']))
    closes = [9 + .1 * n for n in range(21)] + [50]
    daily = pd.DataFrame({'close': closes, 'high': [price + .1 for price in closes]}, index=dates)
    monkeypatch.setattr(mod, 'datetime', Clock)
    monkeypatch.setattr(mod.cct, 'get_last_trade_date', lambda *args: '2026-11-20')
    monkeypatch.setattr(monitor, '_read_local_daily', lambda *args: daily)
    segments = []
    requests = []
    saved = {}
    pending_once = {'value': True}

    def save(updates, **kwargs):
        if updates.get('tdx_watchlist_velocity_mode') == '15m' and pending_once['value']:
            pending_once['value'] = False
            return False
        saved.update(updates)
        return True

    monkeypatch.setattr(mod, 'save_config_nodes_async', save)

    def fetch(codes, *, refresh=False):
        requests.append((codes, refresh))
        quote = Quote(code='600000', price=state['price'], open=10, low=10, high=12, last_close=11)
        quote.source_ts = state['now'].timestamp()
        return [quote]

    def five_minute_bars(code, stamp):
        segments.append(code)
        return [dict(datetime='2026-11-23 10:00', open=10.6),
                dict(datetime='2026-11-23 10:05', open=11.2),
                dict(datetime='2026-11-23 10:10', open=11.3)]

    fetcher = SimpleNamespace(get_security_quotes_safe=fetch, _get_intraday_5m_bars=five_minute_bars)
    fetcher._get_segment_open_from_tdx = MethodType(TDXRealtimeFetcher._get_segment_open_from_tdx, fetcher)
    monkeypatch.setattr(TDXRealtimeFetcher, 'get_instance', lambda: fetcher)
    path = tmp_path / 'trend.blk'
    path.write_text('1600000\n', encoding='utf-8')
    dialog.strategy.setCurrentText('tdx_main_wave == True and tdx_velocity_pct >= 0')
    dialog._save_strategy()
    dialog._append_path(str(path))
    dialog._block_actions[str(path)].setChecked(True)

    def expect_velocity(expected):
        _wait_for_watchlist(app, lambda: not dialog._busy and bool(dialog._model.rows))
        row, = dialog._model.rows
        assert row['tdx_structure'] == '主升浪'
        assert row['tdx_velocity_pct'] == expected

    expect_velocity(12.73)
    dialog.velocity_mode.setCurrentIndex(dialog.velocity_mode.findData('15m'))
    expect_velocity(1.82)
    assert segments == ['600000']
    assert '设置待保存' in dialog.status.currentMessage()
    dialog._save_options()
    assert saved['tdx_watchlist_velocity_mode'] == '15m'
    assert '设置待保存' not in dialog.status.currentMessage()
    state.update(now=state['now'] + timedelta(seconds=60), price=11.62)
    dialog.velocity_mode.setCurrentIndex(dialog.velocity_mode.findData('60s'))
    expect_velocity(2.0)
    state.update(now=datetime(2026, 11, 23, 13, 1), price=11.8)
    dialog.refresh()
    _wait_for_watchlist(app, lambda: not dialog._busy)
    assert not dialog._model.rows
    row, = dialog._last_result.rows
    assert 'tdx_velocity_pct' not in row and 'tdx_velocity_pct' in dialog._last_result.evaluation.issues['600000']
    path.write_text('1600000\n2920274\n', encoding='utf-8')
    dialog.refresh_button.click()
    _wait_for_watchlist(app, lambda: not dialog._busy)
    assert requests[-1] == (['600000', '920274'], True)
    assert 'TDX 本次返回 1/2 只' in dialog.status.currentMessage()


def test_after_close_older_reference_does_not_block_new_daily_or_block_edits(dialog, app, monkeypatch, tmp_path):
    from ats import tdx_watchlist_monitor as monitor
    from ats.tdx_realtime_fetcher import TDXRealtimeFetcher
    from ats.ui import tdx_watchlist_dialog as mod

    now = datetime(2026, 11, 23, 16, 5)
    state = {'date': '2026-11-20'}

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return now

    monkeypatch.setattr(mod, 'datetime', Clock)
    monkeypatch.setattr(monitor, '_local_daily_quote', lambda code, day: dict(
        trade_date=state['date'], open=10, low=10, high=11, close=10.8, last_close=10.5))
    monkeypatch.setattr(TDXRealtimeFetcher, 'get_instance',
                        lambda: SimpleNamespace(get_security_quotes_safe=lambda codes: []))
    dialog.filter_enabled.setChecked(False)
    path = tmp_path / 'settled.blk'
    path.write_text('1600000\n', encoding='utf-8')
    dialog._append_path(str(path))
    dialog._block_actions[str(path)].setChecked(True)
    _wait_for_watchlist(app, lambda: not dialog._busy and bool(dialog._model.rows))
    assert dialog._model.rows[0]['trade_date'] == state['date']
    state['date'] = now.date().isoformat()
    dialog._poll()
    _wait_for_watchlist(app, lambda: not dialog._busy and dialog._model.rows[0]['trade_date'] == state['date'])
    path.write_text('2920274\n', encoding='utf-8')
    dialog._poll()
    _wait_for_watchlist(app, lambda: not dialog._busy and dialog._model.rows[0]['code'] == '920274')


def test_manual_ipc_full_refresh_survives_coalesced_diff_and_lunch(dialog, app, monkeypatch, tmp_path):
    import pickle
    import queue
    import socket
    import struct
    import threading
    from types import MethodType
    from unittest.mock import Mock
    import data_utils
    from ats import ipc_bridge, tdx_realtime_fetcher as tdx
    from ats.ui import tdx_watchlist_dialog as mod
    from ats.ui.main_window import ATSMainWindow

    state = {'now': datetime(2026, 11, 23, 9, 29), 'allowed': True}

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return state['now']

    monkeypatch.setattr(mod, 'datetime', Clock)
    monkeypatch.setattr(ipc_bridge, 'datetime', Clock)
    monkeypatch.setattr(tdx, 'is_trading_time', lambda: (state['allowed'], 'replay'))
    commands, acknowledgements, recovery = queue.Queue(), queue.Queue(), queue.Queue()
    monkeypatch.setattr(data_utils, 'send_code_via_pipe',
                        lambda body, **kwargs: commands.put(body) or True)
    bridge = ipc_bridge.IPCBridge.__new__(ipc_bridge.IPCBridge)
    bridge._ack_data_frame = lambda body: acknowledgements.put(body['ver'])
    bridge._request_full_baseline = lambda: recovery.put(True)
    parent = dialog.main_window
    parent.bridge = bridge
    parent._tdx_watchlist_dialog = dialog
    parent._is_market_session_active = lambda: state['allowed']
    parent._ipc_frame_lock = threading.Lock()
    parent._pending_ipc_frame = None
    parent._pending_linkage_quotes = None
    parent.lbl_ipc_status = Mock()
    parent.status_bar = Mock()
    for name in ('_sync_name_cache', '_refresh_linkage_quote_receipts', '_queue_distribution_projection',
                 '_trigger_realtime_ui_update', '_restore_persistent_monitors_on_data_ready'):
        setattr(parent, name, Mock())
    for name in ('_queue_latest_ipc_frame', '_consume_latest_ipc_frame', '_handle_realtime_data',
                 '_request_watchlist_full_sync', '_request_full_sync_async'):
        setattr(parent, name, MethodType(getattr(ATSMainWindow, name), parent))

    dialog.tdx_quotes_enabled.click()
    dialog.filter_enabled.setChecked(False)
    path = tmp_path / 'full.blk'
    path.write_text('1600000\n', encoding='utf-8')
    dialog._append_path(str(path))
    dialog._block_actions[str(path)].setChecked(True)
    listener = bridge.start_realtime_listener(port=0, data_callback=parent._queue_latest_ipc_frame)

    def send(kind, version, price, *, consume=True):
        quote = dict(code='600000', trade=price, ticktime=state['now'].isoformat())
        if kind == 'UPDATE_DF_ALL':
            quote.update(dt=state['now'].date().isoformat(), open=10, low=10, high=12,
                         last_close=10.5, nhigh=12)
        frame = pd.DataFrame([quote])
        body = dict(type=kind, data=frame, sync_session='replay', ver=version, source_version=version)
        payload = pickle.dumps(('UPDATE_DF_DATA', body))
        with socket.create_connection(('127.0.0.1', bridge.server_socket.getsockname()[1]), timeout=2) as sock:
            sock.sendall(b'DATA' + struct.pack('!I', len(payload)) + payload)
        assert acknowledgements.get(timeout=3) == version
        if consume:
            parent._consume_latest_ipc_frame()

    def expect(source, price):
        _wait_for_watchlist(app, lambda: (not dialog._busy and bool(dialog._model.rows)
                                         and dialog._model.rows[0].get('source') == source
                                         and dialog._model.rows[0].get('price') == price))

    try:
        _wait_for_watchlist(app, lambda: bool(getattr(bridge, 'server_socket', None)
                                             and bridge.server_socket.getsockname()[1]))
        send('UPDATE_DF_ALL', 1, 10.7)
        expect('IPC参考', 10.7)
        state['now'] = datetime(2026, 11, 23, 9, 30, 1)
        dialog._check_market()
        assert commands.get(timeout=3)['cmd'] == 'REQ_FULL_SYNC'
        dialog.refresh_button.click()
        dialog.refresh_button.click()
        assert commands.empty()
        send('UPDATE_DF_DIFF', 2, 10.8)
        expect('IPC', 10.8)
        assert dialog._ipc_sync_status == '等待 IPC 全量'
        send('UPDATE_DF_ALL', 3, 10.9, consume=False)
        send('UPDATE_DF_DIFF', 4, 11.0)
        expect('IPC', 11.0)
        assert dialog._ipc_sync_status == 'IPC 全量已接收'

        state.update(now=datetime(2026, 11, 23, 11, 40), allowed=False)
        dialog._check_market()
        resident = parent.current_df
        dialog.refresh_button.click()
        assert commands.get(timeout=3)['port'] == 26670
        send('UPDATE_DF_ALL', 5, 11.1)
        expect('IPC参考', 11.1)
        assert parent.current_df is resident and bridge._cache_requires_full_baseline
        assert parent.market_frame_revision['ver'] == 4

        state.update(now=datetime(2026, 11, 23, 13, 0, 1), allowed=True)
        dialog._check_market()
        assert commands.get(timeout=3)['cmd'] == 'REQ_FULL_SYNC'
        send('UPDATE_DF_DIFF', 6, 11.2)
        assert recovery.get(timeout=3) is True
        assert parent.current_df is resident
        send('UPDATE_DF_ALL', 7, 11.3)
        expect('IPC', 11.3)
    finally:
        bridge.stop_listener()
        listener.join(timeout=2)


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
@pytest.mark.parametrize('market_codes', [False, True])
def test_tdx_retry_paths_retain_source_time(monkeypatch, failover, market_codes):
    import collections
    import threading
    from unittest.mock import Mock
    from ats import tdx_realtime_fetcher as tdx
    observed = time.time() - 7
    code = '510300' if market_codes else '600000'
    target = '1' + code if market_codes else code
    raw = {'code': code, 'market': 1, 'price': 10.53, 'last_close': 10, 'server_ts': observed}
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
    quotes = tdx.TDXRealtimeFetcher._get_security_quotes_safe(dummy, [target], market_codes=market_codes)
    assert len(quotes) == 1 and quotes[0].source_ts == observed
    assert quotes[0]['code'] == target
    assert quotes[0]['price'] == (1.053 if market_codes else 10.53)
    api.get_security_quotes.assert_called_with([(1, code)])


def test_tdx_open_and_manual_refresh_recheck_dormant_codes_and_keep_completed_batches(monkeypatch):
    import collections
    import threading
    from unittest.mock import Mock
    from ats import tdx_realtime_fetcher as tdx

    now = datetime(2026, 11, 23, 9, 30, 1).timestamp()
    stale = {'code': '600000', 'price': 10.0}
    fresh = dict(stale, price=10.5, last_close=10, server_ts=now)
    api = SimpleNamespace(get_security_quotes=Mock(return_value=[fresh]))
    dummy = SimpleNamespace(
        _off_hours_settled_codes=set(), _off_hours_cached_quotes={'600000': stale},
        _off_hours_success_counts=collections.defaultdict(int),
        _unlisted_or_dormant_codes={'600000', '000001'}, _no_quote_counts={'600000': 6, '000001': 4},
        _no_quote_last_attempt={'600000': now - 10, '000001': now}, _conn_lock=threading.RLock(),
        _is_connected=True, _consecutive_empty_batches=0, api=api, current_host=None,
        _record_request_feedback=lambda *args, **kwargs: None,
        add_log=lambda *args, **kwargs: None,
        record_and_evaluate_bidding_surge=lambda quote: {})
    monkeypatch.setattr(tdx.time, 'time', lambda: now)
    monkeypatch.setattr(tdx.cct, 'filter_delisted_stocks', lambda codes: codes)
    monkeypatch.setattr(tdx, 'is_tdx_trading_allowed',
                        lambda: (True, '', {'stage': 'CONTINUOUS_TRADING'}))
    fetch = tdx.TDXRealtimeFetcher._get_security_quotes_safe
    assert fetch(dummy, ['600000'])[0]['price'] == 10.5
    dummy._unlisted_or_dormant_codes.add('600000')
    dummy._no_quote_last_attempt['600000'] = now
    fetch(dummy, ['600000'])
    assert api.get_security_quotes.call_count == 1
    assert fetch(dummy, ['600000'], refresh=True)[0]['price'] == 10.5
    assert api.get_security_quotes.call_count == 2
    assert '000001' in dummy._unlisted_or_dormant_codes and dummy._no_quote_counts['000001'] == 4
    dummy._conn_lock = SimpleNamespace(acquire=Mock(side_effect=[True, False]), release=Mock())
    codes = [str(600000 + i) for i in range(41)]
    api.get_security_quotes.side_effect = lambda targets: [dict(fresh, code=code) for _, code in targets]
    assert len(fetch(dummy, codes, refresh=True)) == 40
    dummy._conn_lock.release.assert_called_once()


def test_window_manager_opens_missing_watchlist():
    from ats.ui.ats_window_manager import ATSWindowManager
    marker = object()
    class Main:
        def open_tdx_watchlist_monitor(self):
            self._tdx_watchlist_dialog = marker
    manager = ATSWindowManager.__new__(ATSWindowManager)
    assert manager._open_missing_window('tdx_watchlist_dialog', {}, Main()) is marker


def test_header_width_is_saved_only_on_close(app, monkeypatch, tmp_path):
    from PyQt6.QtTest import QTest
    from ats.ui import tdx_watchlist_dialog as mod, styles

    path = str(tmp_path / 'window_config.json')
    read = styles.load_config_snapshot
    write = styles.save_config_nodes_async
    header_writes = []

    def save(updates, *, config_path=None):
        if 'tdx_watchlist_table' in updates:
            header_writes.append(updates)
        return write(updates, config_path=path)

    monkeypatch.setattr(mod, 'load_config_snapshot', lambda *args: read(path))
    monkeypatch.setattr(styles, 'load_config_snapshot', lambda *args: read(path))
    monkeypatch.setattr(mod, 'save_config_nodes_async', save)
    monkeypatch.setattr(styles, 'save_config_nodes_async', save)
    parent = SimpleNamespace(search_histories={}, current_df=None, _is_market_session_active=lambda: False)
    one = mod.TdxWatchlistDialog(parent)
    one.show()
    app.processEvents()
    one.table.setColumnWidth(0, 168)
    one.table.setColumnWidth(1, 192)
    QTest.qWait(450)
    assert not header_writes
    assert 'tdx_watchlist_table' not in read(path)
    one.close()
    assert styles.flush_config_writer()
    assert len(header_writes) == 1 and 'tdx_watchlist_table' in read(path)

    two = mod.TdxWatchlistDialog(parent)
    two.show()
    app.processEvents()
    assert two.table.columnWidth(0) == 168
    assert two.table.columnWidth(1) == 192
    two.close()
    assert styles.flush_config_writer()
    assert len(header_writes) == 1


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


def test_add_block_reuses_configured_and_last_picker_directory(app, monkeypatch, tmp_path):
    from ats.ui import tdx_watchlist_dialog as mod

    configured = tmp_path / 'configured'
    recent = tmp_path / 'recent'
    tdx_root = tmp_path / 'tdx'
    default = tdx_root / 'T0002' / 'blocknew'
    for directory in (configured, recent, default):
        directory.mkdir(parents=True)
    saved = {'tdx_watchlist_paths': [str(configured / '090.blk')]}
    choices = iter([[str(recent / '099.blk')], [], []])
    openings = []

    def pick(_parent, _title, directory, _filter):
        openings.append(directory)
        return next(choices), ''

    monkeypatch.setattr(mod, 'load_config_snapshot', lambda *args: saved)
    monkeypatch.setattr(mod, 'save_config_nodes_async', lambda data, **kwargs: saved.update(data) or True)
    monkeypatch.setattr(mod, 'setup_header_persistence', lambda *args, **kwargs: None)
    monkeypatch.setattr(mod.QFileDialog, 'getOpenFileNames', pick)
    monkeypatch.setattr(mod.cct, 'get_tdx_dir_blocknew', lambda: str(default))
    monkeypatch.setattr(mod.cct, 'get_all_valid_tdx_dirs', lambda: [str(tdx_root)])
    parent = SimpleNamespace(search_histories={})

    window = mod.TdxWatchlistDialog(parent)
    window._add_path()
    assert openings[-1] == str(configured)
    assert saved['tdx_watchlist_last_block_dir'] == str(recent)
    window.close()

    reopened = mod.TdxWatchlistDialog(parent)
    reopened._add_path()
    assert openings[-1] == str(recent)
    assert saved['tdx_watchlist_last_block_dir'] == str(recent)
    reopened.close()

    configured.rmdir()
    recent.rmdir()
    monkeypatch.setattr(mod.cct, 'get_tdx_dir_blocknew', lambda: str(tmp_path / 'missing'))
    fallback = mod.TdxWatchlistDialog(parent)
    fallback._add_path()
    assert openings[-1] == str(default)
    fallback.close()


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
    QTest.qWait(550)
    dialog.table.setFocus()
    assert dialog._expression() == 'pct > 2' and dialog.edit_timer.isActive()
    QTest.qWait(dialog.edit_timer.interval() + 80)
    assert dialog._expression() == 'pct > 7'
    assert styles.flush_config_writer()
    draft = styles.load_config_snapshot(str(settings))
    assert draft['tdx_watchlist_strategy_group'] == mod._LOCAL_STRATEGIES
    assert draft['tdx_watchlist_current_strategy'] == 'pct > 7'
    assert draft['tdx_watchlist_strategies'] == ['price > 6']
    editor.setFocus()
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
        frame = pd.DataFrame([dict(code='600000', open=10, low=10, high=11, nhigh=11, last_close=10.5,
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


def test_watchlist_pending_diagnosis_recovers_with_fresh_ipc(dialog, app, monkeypatch, tmp_path):
    from ats.ui import tdx_watchlist_dialog as mod

    now = datetime(2026, 11, 24, 10, 8, 55)

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return now

    monkeypatch.setattr(mod, 'datetime', Clock)
    dialog.tdx_quotes_enabled.setChecked(False)
    dialog.filter_enabled.setChecked(True)
    expression = '(open == low or lasto1d == lastl1d) and close > lastp1d'
    dialog.strategy.setCurrentText(expression)
    dialog.edit_timer.stop()
    assert dialog._apply_strategy_text()

    def publish(tick, *, price, last_low=99.9, notify=True):
        dialog.main_window.current_df = pd.DataFrame([dict(
            code='300394', name='天孚通信', open=133.3, low=127.0, high=136.0,
            trade=price, lastp1d=116.3, lasto1d=99.9, lastl1d=last_low,
            dt='2026-11-24', ticktime=tick.isoformat(sep=' '),
        )]).set_index('code')
        dialog.main_window._last_linkage_market_frame_at = time.monotonic()
        if notify:
            dialog.on_ipc_frame_updated()

    path = tmp_path / 'watch.blk'
    path.write_text('0300394\n', encoding='utf-8')
    publish(datetime(2026, 11, 24, 10, 5, 42), price=130.24, notify=False)
    dialog._append_path(str(path))
    dialog._block_actions[str(path)].setChecked(True)
    _wait_for_watchlist(app, lambda: not dialog._busy and dialog._last_result is not None)
    assert dialog.table.model().rowCount() == 0
    assert '1 只待评估' in dialog._status_text and '策略命中 0 只' not in dialog._status_text

    def diagnosis_text():
        previous = getattr(dialog, '_diagnostic_dialog', None)
        dialog._diagnose_stock('300394')
        _wait_for_watchlist(app, lambda: getattr(dialog, '_diagnostic_dialog', None) not in (None, previous))
        return dialog._diagnostic_dialog.summary_text.toPlainText()

    pending = diagnosis_text()
    assert '策略判定 待评估' in pending and '等待有效实时行情' in pending
    assert '❌ 否' not in pending

    publish(datetime(2026, 11, 24, 10, 8, 51), price=128.76)
    _wait_for_watchlist(app, lambda: dialog.table.model().rowCount() == 1)
    assert dialog._last_result.evaluation.matches == {'300394'}
    passed = diagnosis_text()
    assert '策略判定 符合' in passed and '是否通过: ✅ 是' in passed
    assert [item['ok'] for item in dialog._diagnostic_dialog.report_data[0]['sub_conditions']] == [
        False, True, True,
    ]

    now += timedelta(minutes=3)
    dialog._check_market()
    assert dialog.table.model().rowCount() == 0
    expired = diagnosis_text()
    assert '策略判定 待评估' in expired and '实时报价已过期' in expired and '❌ 否' not in expired

    tick = now - timedelta(seconds=1)
    publish(tick, price=128.76, last_low=99.8)
    _wait_for_watchlist(app, lambda: dialog._last_result.rows[0].get('ticktime') == tick.isoformat(sep=' '))
    assert dialog.table.model().rowCount() == 0
    failed = diagnosis_text()
    assert '策略判定 不符合' in failed and '是否通过: ❌ 否' in failed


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
    dialog.filter_enabled.setChecked(False)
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
    def check_age(codes, quotes, frame, age, now, active, maximum):
        state['ages'].append(age)
        return [], 0
    monkeypatch.setattr(mod, 'datetime', Clock)
    monkeypatch.setattr(mod, 'live_watchlist', check_age)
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
    requests = []

    def fetch(codes):
        requests.append(codes)
        return state['quotes']

    monkeypatch.setattr(tdx.TDXRealtimeFetcher, 'get_instance', lambda: SimpleNamespace(get_security_quotes_safe=fetch))
    monkeypatch.setattr(mod.cct, 'get_day_istrade_date', lambda *args: True)
    events = queue.Queue()
    monkeypatch.setattr(ipc_bridge.IPCBridge, '_ack_data_frame', staticmethod(lambda body: events.put(('ack', body['ver']))))
    monkeypatch.setattr(ipc_bridge.IPCBridge, '_request_full_baseline', staticmethod(lambda: events.put(('request', None))))
    bridge = ipc_bridge.IPCBridge.__new__(ipc_bridge.IPCBridge)
    listener = bridge.start_realtime_listener(port=0, data_callback=lambda frame: events.put(('frame', frame)))
    parent = dialog.main_window
    parent._tdx_watchlist_dialog = dialog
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
    dialog.tdx_quotes_enabled.click()
    dialog._append_path(str(path))
    dialog._block_actions[str(path)].setChecked(True)
    dialog.strategy.setCurrentText('pct > 2')
    dialog._save_strategy()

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
        print('DEBUG_TEST:', 'matches:', dialog._last_result.evaluation.matches, 'ref_matches:', getattr(dialog._last_result.evaluation, 'reference_matches', None), 'freshness:', [r.get('freshness') for r in dialog._last_result.rows], 'use_tdx:', dialog._last_result.use_tdx)
        assert dialog.table.model().rowCount() == 0
        assert dialog._last_result.rows[0]['source'] == 'IPC参考'
        assert dialog._last_result.rows[0]['trade_date'] == old.date().isoformat()

        # 今日全量与策略恢复；低于策略阈值的行不显示。
        send('UPDATE_DF_ALL', 2, frame(state['now'], 10.9, 3))
        ATSMainWindow._handle_realtime_data(parent, receive('frame'))
        assert receive('ack') == 2
        drain_until(lambda: not dialog._busy and dialog.table.model().index(0, 8).data() == 'IPC')
        assert dialog.table.model().index(0, 8).data() == 'IPC'
        send('UPDATE_DF_DIFF', 3, pd.DataFrame([dict(code='600000', trade=10.6, pct=1)]))
        ATSMainWindow._handle_realtime_data(parent, receive('frame'))
        assert receive('ack') == 3
        drain_until(lambda: not dialog._busy and dialog.table.model().rowCount() == 0)
        send('UPDATE_DF_DIFF', 4, pd.DataFrame([dict(code='600000', trade=10.9, pct=4)]))
        ATSMainWindow._handle_realtime_data(parent, receive('frame'))
        assert receive('ack') == 4
        drain_until(lambda: not dialog._busy and dialog.table.model().rowCount() == 1)
        assert not requests

        # IPC 版本缺口请求完整基线；行情超过有效期后禁止继续显示。
        send('UPDATE_DF_DIFF', 6, pd.DataFrame([dict(code='600000', pct=4)]))
        receive('request')
        state['now'] += timedelta(seconds=max(120, dialog.timer.interval() / 1000 * 2) + 1)
        dialog.refresh()
        drain_until(lambda: not dialog._busy)
        print('DEBUG_TEST:', 'matches:', dialog._last_result.evaluation.matches, 'ref_matches:', getattr(dialog._last_result.evaluation, 'reference_matches', None), 'freshness:', [r.get('freshness') for r in dialog._last_result.rows], 'use_tdx:', dialog._last_result.use_tdx)
        assert dialog.table.model().rowCount() == 0
        # 半包断开不能破坏监听器；后续连接提供新的完整快照。
        with socket.create_connection(('127.0.0.1', port), timeout=2) as sock:
            sock.sendall(b'DATA' + struct.pack('!I', 1024) + b'partial')
        send('UPDATE_DF_ALL', 7, frame(state['now'], 10.85, 4), session='reconnected')
        ATSMainWindow._handle_realtime_data(parent, receive('frame'))
        assert receive('ack') == 7
        drain_until(lambda: not dialog._busy and dialog.table.model().rowCount() == 1)
        quote = Quote(code='600000', open=10, low=10, high=11, last_close=10.5, price=10.95)
        quote.source_ts = state['now'].timestamp()
        state['quotes'] = [quote]
        dialog.tdx_quotes_enabled.click()
        drain_until(lambda: not dialog._busy and dialog.table.model().index(0, 8).data() == 'TDX')
        assert dialog.table.model().index(0, 3).data() == '10.95'
        state['quotes'] = []
        dialog.tdx_quotes_enabled.click()
        drain_until(lambda: not dialog._busy and dialog.table.model().index(0, 8).data() == 'IPC')
        assert requests == [['600000']]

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
        drain_until(lambda: not dialog._busy and dialog.table.model().index(0, 8).data() == 'IPC')
        assert dialog.table.model().index(0, 0).data() == '600000'
        assert requests == [['600000']]
    finally:
        bridge.stop_listener()
        listener.join(timeout=2)
