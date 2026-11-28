from types import SimpleNamespace
from unittest.mock import Mock

import ats.ui.daily_limit_up_dialog as dialog


def test_mode_scan_ignores_stale_result_and_runs_latest(monkeypatch):
    scheduled = []
    monkeypatch.setattr(dialog.QTimer, 'singleShot', lambda delay, callback: scheduled.append(callback))
    monkeypatch.setattr(dialog.cct, 'get_trade_date_status', lambda: True, raising=False)
    widget = SimpleNamespace(
        current_mode='RADAR', _scan_request_revision=2, _scan_worker_busy=True,
        _scan_refresh_pending=True, current_records=['old'],
        _refresh_data_for_mode=Mock(), isVisible=lambda: True, isMinimized=lambda: False,
    )
    today = dialog.time.strftime('%Y-%m-%d')
    dialog.DailyLimitUpDialog._on_mode_scan_done(widget, ('BUBBLE', today, 1, ['stale'], None))
    assert widget.current_records == ['old']
    assert not widget._scan_worker_busy
    assert not widget._scan_refresh_pending
    assert scheduled == [widget._refresh_data_for_mode]


def test_mode_scan_failure_preserves_display(monkeypatch):
    monkeypatch.setattr(dialog.cct, 'get_trade_date_status', lambda: True, raising=False)
    widget = SimpleNamespace(
        current_mode='RADAR', _scan_request_revision=1, _scan_worker_busy=True,
        _scan_refresh_pending=False, current_records=['old'], isVisible=lambda: True,
        isMinimized=lambda: False, lbl_status=SimpleNamespace(setText=Mock()),
    )
    today = dialog.time.strftime('%Y-%m-%d')
    dialog.DailyLimitUpDialog._on_mode_scan_done(widget, ('RADAR', today, 1, None, 'failed'))
    assert widget.current_records == ['old']
    assert not widget._scan_worker_busy


def test_mode_scan_applies_current_result_and_coalesces_pending(monkeypatch):
    scheduled = []
    monkeypatch.setattr(dialog.QTimer, 'singleShot', lambda delay, callback: scheduled.append(callback))
    monkeypatch.setattr(dialog.cct, 'get_trade_date_status', lambda: True, raising=False)
    widget = SimpleNamespace(
        current_mode='BUBBLE', _scan_request_revision=3, _scan_worker_busy=True,
        _scan_refresh_pending=True, current_records=['old'], current_df=None,
        engine=SimpleNamespace(get_market_limit_up_summary=Mock(return_value={'count': 1})),
        _update_kpi_display=Mock(), _apply_filter=Mock(), _refresh_data_for_mode=Mock(), isVisible=lambda: True, isMinimized=lambda: False,
    )
    today = dialog.time.strftime('%Y-%m-%d')
    dialog.DailyLimitUpDialog._on_mode_scan_done(widget, ('BUBBLE', today, 3, ['new'], None))
    assert widget.current_records == ['new']
    widget._apply_filter.assert_called_once()
    assert scheduled == [widget._refresh_data_for_mode]
    assert not widget._scan_refresh_pending


def test_hidden_result_is_deferred_until_window_restored(monkeypatch):
    monkeypatch.setattr(dialog.cct, 'get_trade_date_status', lambda: True, raising=False)
    widget = SimpleNamespace(
        current_mode='RADAR', _scan_request_revision=4, _scan_worker_busy=True,
        _scan_refresh_pending=True, current_records=['old'],
        isVisible=lambda: False, isMinimized=lambda: False, _apply_filter=Mock(),
    )
    today = dialog.time.strftime('%Y-%m-%d')
    dialog.DailyLimitUpDialog._on_mode_scan_done(widget, ('RADAR', today, 4, ['new'], None))
    assert widget.current_records == ['new']
    assert widget._needs_render
    widget._apply_filter.assert_not_called()


def test_today_scan_failure_does_not_clear_records():
    widget = SimpleNamespace(current_mode='TODAY', _scan_request_revision=1,
        _scan_worker_busy=True, _scan_refresh_pending=False, current_records=['old'],
        isVisible=lambda: True, isMinimized=lambda: False, lbl_status=SimpleNamespace(setText=Mock()))
    dialog.DailyLimitUpDialog._on_today_scan_failed(widget, dialog.time.strftime('%Y-%m-%d'), 1)
    assert widget.current_records == ['old']
    assert not widget._scan_worker_busy
    widget.lbl_status.setText.assert_called_once()


def _make_filter_widget(mode='TODAY', kpi_filters=None, tier_filter='全部梯队'):
    populated = []
    widget = SimpleNamespace(
        current_mode=mode,
        current_records=[
            {'code': '688836', 'name': '宇树', 'pct': 19.92, 'is_limit_up': True, 'is_broken': False, 'tier_tag': '💎 冰点反身性龙'},
            {'code': '920346', 'name': '威贸', 'pct': 10.92, 'is_limit_up': False, 'is_broken': False, 'tier_tag': '💎 冰点反身潜伏'},
            {'code': '605277', 'name': '新亚', 'pct': 7.75, 'is_limit_up': False, 'is_broken': False, 'tier_tag': '💎 冰点反身潜伏'},
            {'code': '000001', 'name': '炸板股', 'pct': 4.50, 'is_limit_up': False, 'is_broken': True, 'tier_tag': '💔 炸板未回封'},
        ],
        active_kpi_filters=set(kpi_filters or ()),
        combo_time_slice=SimpleNamespace(currentText=lambda: '⏱️ 全天全时段'),
        combo_tier_filter=SimpleNamespace(currentText=lambda: tier_filter),
        lbl_status=SimpleNamespace(setText=Mock()),
        lbl_filter_info=SimpleNamespace(setText=Mock()),
        btn_kpi_total=SimpleNamespace(setText=Mock()),
        table=SimpleNamespace(setColumnHidden=Mock()),
        setWindowTitle=Mock(),
        _compute_since_pct_for_records=Mock(),
        _get_active_query_expr=lambda: '',
        _populate_table_rows=lambda rows: populated.extend(rows),
        _update_time_label=Mock(),
        _get_active_history_date_if_not_latest=lambda: '',
        _check_and_notify_slice_highlights=Mock(),
    )
    return widget, populated


def test_today_mode_only_shows_limit_up_records_by_default():
    widget, populated = _make_filter_widget(mode='TODAY')
    dialog.DailyLimitUpDialog._apply_filter(widget)
    assert [r['code'] for r in populated] == ['688836']
    title_arg = widget.setWindowTitle.call_args[0][0]
    assert '【今日涨停】 (共 1 只)' in title_arg
    status_arg = widget.lbl_status.setText.call_args[0][0]
    assert '精选 Top 1 / 共 1 只' in status_arg


def test_today_mode_broken_kpi_filter_still_shows_broken_records():
    widget, populated = _make_filter_widget(mode='TODAY', kpi_filters={'BROKEN'})
    dialog.DailyLimitUpDialog._apply_filter(widget)
    assert [r['code'] for r in populated] == ['000001']


def test_radar_mode_keeps_non_limit_up_strong_records():
    widget, populated = _make_filter_widget(mode='RADAR')
    dialog.DailyLimitUpDialog._apply_filter(widget)
    assert [r['code'] for r in populated] == ['688836', '920346', '605277', '000001']
