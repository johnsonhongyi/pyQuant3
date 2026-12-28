# -*- coding: utf-8 -*-
import os
import time

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import numpy as np
import pandas as pd
import pytest
from PyQt6.QtCore import QPoint, QPointF, Qt
from PyQt6.QtGui import QMouseEvent, QWheelEvent
from PyQt6.QtTest import QTest
from PyQt6.QtWidgets import QApplication

from ats.fusion.market_tide import MINUTES, TideDay, TideSource
from ats.fusion.replay import day_bounds
from ats.ui.market_tide_dialog import MarketTideDialog, TidePlot, _metric_matrix, _pick_actionable_lead, compute_v3_catch_items

_QAPP = None


def _get_qapp():
    global _QAPP
    app = QApplication.instance()
    if app is None:
        app = QApplication([])
    _QAPP = app
    return app


def _build_full_scale_snapshot(n_stocks=5500, n_sectors=388, n_slots=None):
    rng = np.random.default_rng(20261127)
    members = {}
    for i in range(n_stocks):
        code = f"{300000 + i:06d}"
        s1 = f"概念{i % (n_sectors - 40)}"
        s2 = f"概念{(i * 7 + 13) % (n_sectors - 40)}"
        members[code] = (f"股{i}", f"{s1};{s2}")
    ind_map = {f"{300000 + i:06d}": f"行业{(i % 40)}" for i in range(n_stocks)}

    t0 = time.perf_counter()
    td = TideDay("2026-11-26", members, "2026-11-25", industry_map=ind_map)
    n_t = len(MINUTES) if n_slots is None else min(int(n_slots), len(MINUTES))
    base_px = rng.uniform(8.0, 60.0, size=(1, n_stocks)).astype(np.float32)
    td.prev_close[:] = base_px[0]
    drift = rng.normal(0.0002, 0.004, size=(n_t, n_stocks)).astype(np.float32)
    px_mat = np.cumprod(1.0 + drift, axis=0) * base_px
    vol_vec = rng.uniform(5000.0, 50000.0, size=n_stocks).astype(np.float64)
    idx_stocks = np.arange(n_stocks, dtype=np.int64)
    for t in range(n_t):
        sec = int(MINUTES[t]) * 60 + 59
        td.insert(idx_stocks, np.full(n_stocks, sec, dtype=np.int64), px_mat[t], volumes=vol_vec)
    td.calculate()
    build_ms = (time.perf_counter() - t0) * 1000.0
    return td, td.snapshot(), build_ms


def test_import_cache_overrides_stale_anchors_and_computes_vwap_rulers():
    members = {f"300{i:03d}": (f"测试{i}", "CPO") for i in range(10)}
    # 故意传一个过期旧昨收 8.0，验证分钟缓存有前日记录时能自动覆盖为真实昨收 10.0 并算出 3V/5V/prev_high
    stale_anchors = {f"300{i:03d}": {"prev_close": 8.0, "prev_high": 8.5, "prev_low": 7.8} for i in range(10)}
    td = TideDay("2026-11-27", members, "2026-11-25", prev_anchors=stale_anchors)

    d_prev, _ = day_bounds("2026-11-26")
    d_cur, _ = day_bounds("2026-11-27")
    dtype = [("time", "i8"), ("open", "f8"), ("high", "f8"), ("low", "f8"), ("close", "f8"), ("volume", "f8")]
    cache = {}
    for code in members:
        rows = [
            (d_prev + 575 * 60, 9.8, 10.2, 9.7, 9.9, 1000.0),
            (d_prev + 600 * 60, 9.9, 10.3, 9.8, 10.0, 2000.0),  # 真实昨收 10.0, 昨高 10.3
            (d_cur + 572 * 60, 10.1, 10.3, 10.0, 10.2, 1200.0),
            (d_cur + 575 * 60, 10.2, 10.5, 10.1, 10.4, 2400.0),
            (d_cur + 578 * 60, 10.4, 10.6, 10.3, 10.5, 600.0),
            (d_cur + 581 * 60, 10.5, 10.7, 10.4, 10.6, 500.0),
        ]
        cache[code] = np.array(rows, dtype=dtype)
    td.import_cache(cache)
    td.calculate()
    snap = td.snapshot()

    assert abs(float(td.prev_close[0]) - 10.0) < 1e-4
    assert abs(float(td.prev_high[0]) - 10.3) < 1e-4
    assert np.isfinite(snap["vwap_3d"][0]) and snap["vwap_3d"][0] > 9.8
    # 3 分钟间隙处(slot 7, 8)应前向保持成交量 1200.0，避免出现量额空洞
    assert snap["volumes"][7, 0] == 1200.0
    assert snap["volumes"][8, 0] == 1200.0


def test_lunch_cache_tail_bridges_quotes_without_cross_session_pulse():
    members = {f"300{i:03d}": (f"测试{i}", "CPO") for i in range(10)}
    anchors = {code: {"prev_close": 10.0} for code in members}
    td = TideDay("2026-11-27", members, "2026-11-26", prev_anchors=anchors)
    start, _ = day_bounds("2026-11-27")
    dtype = [("time", "i8"), ("close", "f8"), ("volume", "f8")]
    bars = np.array([(start + m * 60, p, 1000.0) for m, p in
                     ((684, 10.0), (687, 10.1), (783, 10.2), (786, 10.3))], dtype=dtype)
    td.import_cache({code: bars for code in members})
    td.calculate()
    assert np.isclose(td.prices[120, 0], 10.1)
    assert np.isclose(td.prices[124, 0], 10.1)
    assert np.isnan(td.heat[123, 0])
    sid = td.sectors.index('CPO')
    assert np.isnan(td.heat_smooth[123, sid])  # 13:02 前尚无午后新报价
    assert np.isnan(td.heat_smooth[124, sid])  # 完成分钟需等下一分钟发布
    assert np.isnan(td.heat_smooth[125, sid])  # 下一根分钟线尚未发布，不能提前使用
    assert td.stamps[120, 0] == 687 * 60 + 59


def test_lunch_live_quote_bridges_display_without_changing_strategy():
    members = {f'300{i:03d}': (f'测试{i}', 'CPO') for i in range(10)}
    anchors = {code: {'prev_close': 10.0} for code in members}
    td = TideDay('2026-11-27', members, '2026-11-26', prev_anchors=anchors)
    indices = np.arange(10)
    for minute, value in ((685, 10.0), (690, 10.1), (780, 10.2)):
        td.insert(indices, np.full(10, minute * 60 + 10), np.full(10, value))
    td.calculate()
    sid = td.sectors.index('CPO')
    assert np.isfinite(td.heat_smooth[120, sid])
    assert np.isfinite(td.heat_smooth[121, sid])
    assert np.isnan(td.heat[121, sid])
    assert np.isnan(td.strength[121]).all()


def test_lunch_sparse_quotes_bridge_after_first_observation():
    members = {f'300{i:03d}': (f'测试{i}', 'CPO') for i in range(10)}
    td = TideDay('2026-11-27', members, '2026-11-26',
                 prev_anchors={code: {'prev_close': 10.0} for code in members})
    indices = np.arange(10)
    for minute, value in ((685, 10.0), (690, 10.1), (783, 10.2), (786, 10.3)):
        td.insert(indices, np.full(10, minute * 60 + 10), np.full(10, value))
    td.calculate()
    sid = td.sectors.index('CPO')
    assert np.isnan(td.heat_smooth[121:124, sid]).all()
    assert np.isfinite(td.heat_smooth[124:128, sid]).all()
    assert np.isnan(td.heat[124:128, sid]).all()
    ticks = np.arange(128)
    assert TidePlot._lunch_gap_pair(ticks, np.isfinite(td.heat_smooth[:128, sid])) == (120, 124)


def test_heat_surface_bridges_missing_lunch_visually_without_data_changes():
    from ats.ui.market_tide_multiday import ReplayTerrain

    app = _get_qapp()
    _, frame, _ = _build_full_scale_snapshot(n_stocks=60, n_sectors=42, n_slots=20)
    values = np.full((len(MINUTES), len(frame['sectors'])), 0.5, dtype=np.float32)
    values[121:124] = np.nan
    frame['heat_smooth'] = values
    plot = TidePlot()
    plot.resize(1000, 700)
    plot.show_frame(frame, 140, -1, metric_mode='heat_smooth', render_style='surface')
    plot.show()
    app.processEvents()
    geom = plot._geometry()
    ticks, valid, quads = geom[5], geom[4], geom[9]
    lunch_col = int(np.flatnonzero(ticks == 121)[0])
    assert not valid[:, lunch_col].any()  # 数据和命中测试仍然缺样
    assert quads is not None and quads[5].any()  # 曲面与底面存在专用缺样连接片
    assert np.isnan(values[121:124]).all()
    plot.show_frame(frame, 123, -1, metric_mode='heat_smooth', render_style='surface')
    geom_before = plot._geometry()
    assert geom_before[9] is None or not geom_before[9][5].any()  # 不使用未来报价
    replay_days = ('2026-11-25', '2026-11-26')
    replay = ReplayTerrain(replay_days, replay_days, np.tile(values, (2, 1)))
    plot.show_frame(frame, 5, -1, metric_mode='heat_smooth', render_style='surface', replay=replay)
    mesh = plot._geometry()
    _, columns, _, _, _, bridges = mesh[9]
    assert bridges[mesh[5][columns + 1] == 121].any()  # 换日后仍保留前一日午休的过渡面片
    assert np.isnan(replay.values[121:124]).all()
    plot.close()


def test_multiday_readonly_missing_day_and_causal_plot(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from PyQt6.QtCore import QThreadPool
    from JohnsonUtil import commonTips as cct
    from ats.ui.market_tide_multiday import MultiDayDialog, load_days, trading_days
    app = _get_qapp()
    days = trading_days('2026-11-25', '2026-11-27', lambda _day: True)
    members = {f'300{i:03d}': (f'测试{i}', 'CPO') for i in range(10)}
    monkeypatch.setattr('ats.ui.market_tide_multiday.read_roster_and_anchors',
                        lambda root, day: (members, '2026-11-24', {}))
    dtype = [('time', 'i8'), ('close', 'f8'), ('volume', 'f8')]
    bars = []
    for day in (days[0], days[2]):
        start, _ = day_bounds(day)
        bars.extend((start + minute * 60, 10.0 + i * .01, 1000.0)
                    for i, minute in enumerate((575, 576, 577, 578)))
    cache = {code: np.array(bars, dtype=dtype) for code in members}
    rows = load_days(days, cache, str(tmp_path), include_industry=False)
    assert len(rows) == 3 and rows[0]['samples'] > 0 and rows[2]['samples'] > 0
    assert rows[1]['latest'] < 0 and rows[1]['error'] == '无分钟采样'
    assert rows[0]['stocks'] == 10 and rows[0]['total'] == 10
    source = SimpleNamespace(root=str(tmp_path), path=None, include_industry=False, enable_tdx=False)
    dialog = MultiDayDialog(days, source, 'CPO', 'day_pct')
    positions = []
    dialog.position_selected.connect(lambda *args: positions.append(args))
    monkeypatch.setattr('ats.ui.market_tide_multiday.load_minute_cache', lambda _path: cache)
    monkeypatch.setattr(cct, 'get_day_istrade_date', lambda _day: True)
    dialog.load()
    assert QThreadPool.globalInstance().waitForDone(10000)
    app.processEvents()
    assert not dialog._loading and len(dialog.rows) == 3
    rows = dialog.rows
    dialog.show()
    app.processEvents()
    dialog.slider.setValue(len(MINUTES) - 1)
    dialog._step()
    assert dialog.slider.value() == len(MINUTES)  # 自动跨到下一交易日
    assert '无分钟采样' in dialog.status.text()
    dialog._emit_position()
    assert not positions  # 缺失日期不能回退成其他日期的明细
    dialog.plot.causal_mask = True
    dialog.slider.setValue(5)
    dialog._emit_position()
    assert positions[-1] == (days[0], 5, 'CPO')
    dialog.plot.repaint()
    before = dialog.plot.grab().toImage()
    for row in rows:
        if 'day_pct' in row['arrays']:
            row['arrays']['day_pct'][10:] = 9999
    dialog.plot.repaint()
    assert before == dialog.plot.grab().toImage()  # 因果遮罩模式下回放不得画出未来数据
    dialog.close()


def test_multiday_position_links_to_single_day_details(tmp_path):
    _get_qapp()
    _, frame, _ = _build_full_scale_snapshot(n_stocks=60, n_sectors=42, n_slots=20)
    source = TideSource(root=tmp_path, include_industry=False)
    source.refresh = lambda *args, **kwargs: ((frame['day'],), frame)
    dialog = MarketTideDialog(source=source, config_storage_path=str(tmp_path / 'ui.json'))
    dialog.day.addItem(frame['day'], frame['day'])
    dialog.frame = frame
    dialog.slider.setMaximum(frame['latest'])
    dialog._rebuild_sector_combo()
    sector = frame['sectors'][0]
    dialog._multiday_position(frame['day'], 10, sector)
    assert dialog.slider.value() == 10 and not dialog.follow.isChecked()
    assert frame['sectors'][dialog.sector.currentData()] == sector
    assert dialog.stocks.data_frame is frame
    dialog.close()


def test_momentum_and_catcher_show_distinct_evidence():
    from ats.ui.market_tide_dialog import _catch_item, _momentum_value_text, _stock_catch_state
    from ats.fusion.tide_discovery import TideSignalSource, tide_voice_played_at
    _, frame, _ = _build_full_scale_snapshot(n_stocks=60, n_sectors=42, n_slots=20)
    slot, sid = 14, 0
    stock = int(frame['groups'][sid][0])
    code = frame['codes'][stock]
    lead = (code, frame['names'][stock], 1.0, 10.0, '起势观察')
    frame['day_pct'] = frame['day_pct'].copy()
    frame['day_pct'][slot, sid] = 8.0
    assert _momentum_value_text(frame, slot, sid, 0.02) == '5m +0.02 · 日 +8.00%'
    assert _momentum_value_text(frame, slot, sid, np.nan) == '5m — · 日 +8.00%'
    frame['signals'] = {code: [(frame['start'] + int(frame['minutes'][slot]) * 60 + 1,
                                 2, 'SHADOW', 'v3_strategy', 'V3_SHADOW_PRICE_ONLY')]}
    assert not _catch_item(frame, slot - 1, sid, lead)['shadow_label']
    assert _catch_item(frame, slot, sid, lead)['shadow_label'] == '触带待确认'
    assert _stock_catch_state(frame, slot, stock) == '触带待确认'
    ts = frame['signals'][code][0][0]
    frame['signals'][code].append((ts + 1, 2, 'SHADOW', 'v3_strategy', 'V3_SHADOW_SHADOW_ENTRY'))
    assert _catch_item(frame, slot, sid, lead)['shadow_label'] == '盘口影子确认'
    assert _stock_catch_state(frame, slot, stock) == '盘口影子确认'
    assert TideSignalSource._ledger_event('VOICE_RECEIPT', 'tide_voice', 'FAILED') is None
    receipt = TideSignalSource._ledger_event('VOICE_RECEIPT', 'tide_voice', 'SUCCESS')
    frame['signals'][code].append((ts + 1.5, receipt[0], receipt[1], 'tide_voice', receipt[2]))
    assert tide_voice_played_at(frame, slot - 1, code) is None
    assert tide_voice_played_at(frame, slot, code) == ts + 1.5
    assert _catch_item(frame, slot, sid, lead)['voice_played']
    from ats.ui.market_tide_stock_catch import StockCatchModel

    _get_qapp()
    model = StockCatchModel(_stock_catch_state)
    empty_times = np.full(len(frame['codes']), -1, dtype=int)
    model.set_frame(frame, slot, np.array([stock]), empty_times, empty_times)
    assert model.data(model.index(0, 0)) == code
    assert model.data(model.index(0, 1)).startswith('🔊 ')
    frame['signals'][code].append((ts + 2, 9, 'VETO', 'fusion', 'VETO'))
    assert _stock_catch_state(frame, slot, stock) == '融合否决'
    assert not _catch_item(frame, slot + 5, sid, lead)['shadow_label']


def test_stock_day_summary_in_flat_and_surface(tmp_path, monkeypatch):
    app = _get_qapp()
    _, frame, _ = _build_full_scale_snapshot(n_stocks=60, n_sectors=42, n_slots=20)
    frame['day_pct_stock'] = frame['day_pct_stock'].copy()
    frame['day_pct_stock'][19, 0] = 13.9
    frame['day_pct_stock'][19, 1] = np.nan
    plot = TidePlot()
    plot.resize(1000, 700)
    plot.set_selected_stocks([0, 1])
    calls = []
    original = TidePlot._paint_stock_day_summary
    def record(widget, painter, rect):
        calls.append(widget._stock_day_summary())
        return original(widget, painter, rect)
    monkeypatch.setattr(TidePlot, '_paint_stock_day_summary', record)
    plot.show_frame(frame, 19, -1, render_style='flat')
    plot.show()
    app.processEvents()
    plot.repaint()
    assert calls and calls[-1][0] == (frame['names'][0], pytest.approx(13.9))
    assert np.isnan(calls[-1][1][1])
    calls.clear()
    plot.show_frame(frame, 19, -1, render_style='surface')
    plot.repaint()
    assert calls and calls[-1][0][1] == pytest.approx(13.9)
    plot.set_selected_stocks([])
    assert plot._stock_day_summary() == []
    plot.close()


def test_vwap_ruler_labels_and_missing_values():
    from ats.ui.market_tide_dialog import _stock_tip, _stock_ruler_prices, _ruler_baseline_text
    _get_qapp()
    _, frame, _ = _build_full_scale_snapshot(n_stocks=60, n_sectors=42, n_slots=20)
    slot, stock = 19, 0
    for key in ('prices', 'day_pct_stock', 'vwap_bias_stock'):
        frame[key] = frame[key].copy()
    frame['prices'][slot, stock] = 48.68
    frame['day_pct_stock'][slot, stock] = 6.8
    frame['vwap_bias_stock'][slot, stock] = 3.0
    plot = TidePlot()
    plot.show_frame(frame, slot, -1, metric_mode='vwap_bias')
    baseline, label = plot._stock_dual_baseline(stock, np.array([slot]))
    assert label == '昨收相对模型均价'
    assert baseline[0] == pytest.approx(-3.56, abs=0.02)
    tip = _stock_tip(frame, slot, stock)
    assert '模型均价约 47.26' in tip and '当日 +6.80%' in tip
    assert '昨收相对模型均价 -3.56%' in tip
    frame['prices'][slot, stock] = 27.83
    frame['day_pct_stock'][slot, stock] = 16.93
    frame['vwap_bias_stock'][slot, stock] = 6.02
    _, previous, average = _stock_ruler_prices(frame, slot, stock)
    baseline, _ = plot._stock_dual_baseline(stock, np.array([slot]))
    assert previous == pytest.approx(23.80, abs=0.01)
    assert average == pytest.approx(26.25, abs=0.01)
    assert baseline[0] == pytest.approx(-9.33, abs=0.02)
    assert _ruler_baseline_text(frame, slot, stock, 'vwap_bias', baseline[0]) == '昨收≈23.80 · 低均9.3%'
    assert _ruler_baseline_text(dict(frame, prices=None), slot, stock, 'vwap_bias', -10.8) == '昨收/均 -10.8%'
    missing = dict(frame, vwap_bias_stock=None, vwap_bias=None)
    plot.show_frame(missing, slot, -1, metric_mode='vwap_bias')
    assert plot._stock_overlay_series(stock, np.array([slot])) is None
    matrix, _ = _metric_matrix(missing, 'vwap_bias', slot)
    assert not np.isfinite(matrix).any()
    assert '无法判断相对均价位置' in _stock_tip(missing, slot, stock)
    plot.resize(900, 700)
    plot.set_selected_stocks([stock])
    plot.show()
    _get_qapp().processEvents()
    plot.repaint()
    plot.show_frame(missing, slot, -1, metric_mode='vwap_bias', render_style='flat')
    plot.repaint()
    plot.close()


def test_fixed_callouts_keep_positions_on_updates_and_reordering():
    app = _get_qapp()
    _, frame, _ = _build_full_scale_snapshot(n_stocks=60, n_sectors=42, n_slots=20)
    frame['vwap_bias'] = frame['vwap_bias'].copy()
    frame['vwap_bias'][:20, :2] = np.linspace(0.1, 1.0, 20)[:, None]
    plot = TidePlot()
    plot.resize(1000, 700)
    plot.show_frame(frame, 18, -1, highlighted_sectors=[0, 1])
    plot.set_selected_stocks([0])
    plot.show()
    app.processEvents()
    plot.repaint()
    before = dict(plot._fixed_callout_rects)
    colors = dict(plot._sector_color_slots)
    assert len(before) == 3
    stock_leader = ('stock', frame['codes'][0])
    assert plot._callout_leaders == [stock_leader]
    assert all(rect.width() <= 250 for rect in before.values())
    rects = list(before.values())
    assert all(not rects[i].intersects(rects[j]) for i in range(len(rects)) for j in range(i))
    plot.show_frame(frame, 19, -1, highlighted_sectors=[1, 0])
    plot.repaint()
    assert before == plot._fixed_callout_rects
    assert colors == plot._sector_color_slots
    plot.picked.connect(lambda sid: plot.show_frame(frame, 19, sid, highlighted_sectors=[1, 0]))
    sector_rect, sector_id = plot._sector_callouts[0]
    QTest.mouseClick(plot, Qt.MouseButton.LeftButton, pos=sector_rect.center().toPoint())
    plot.repaint()
    assert plot._callout_leaders == [sector_id, stock_leader]
    plot.show_frame(frame, 19, -1, highlighted_sectors=[1, 0])
    plot.repaint()
    assert plot._callout_leaders == [stock_leader]
    point = next(iter(before.values())).center()
    moved = point + QPointF(-30, 35)
    angle = plot.angle
    plot.mousePressEvent(QMouseEvent(QMouseEvent.Type.MouseButtonPress, point, point, Qt.MouseButton.LeftButton, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier))
    plot.mouseMoveEvent(QMouseEvent(QMouseEvent.Type.MouseMove, moved, moved, Qt.MouseButton.NoButton, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier))
    plot.mouseReleaseEvent(QMouseEvent(QMouseEvent.Type.MouseButtonRelease, moved, moved, Qt.MouseButton.LeftButton, Qt.MouseButton.NoButton, Qt.KeyboardModifier.NoModifier))
    assert plot.callout_offset_x < 0 and plot.callout_offset_y > 0 and plot.angle == angle
    plot.wheelEvent(QWheelEvent(point, point, QPoint(), QPoint(0, 120), Qt.MouseButton.NoButton, Qt.KeyboardModifier.ControlModifier, Qt.ScrollPhase.NoScrollPhase, False))
    assert plot.callout_scale > 1.0
    values = np.full((20, 1), np.nan)
    values[18, 0], values[19, 0] = 10.0, 10.1
    assert plot._callout_direction(values, 0) == 1
    values[19, 0] = 9.9
    assert plot._callout_direction(values, 0) == -1
    values[19, 0] = np.nan
    assert plot._callout_direction(values, 0) == 0
    plot.resize(700, 480)
    plot.repaint()
    assert all(plot.rect().contains(rect.toRect()) for rect in plot._fixed_callout_rects.values())
    plot.close()


def test_flat_curves_scroll_all_boards_and_keep_red_green_direction():
    app = _get_qapp()
    _, frame, _ = _build_full_scale_snapshot(n_stocks=300, n_sectors=100, n_slots=20)
    sectors = len(frame['sectors'])
    frame['vwap_bias'] = frame['vwap_bias'].copy()
    frame['day_pct'] = frame['day_pct'].copy()
    for sid in range(sectors):
        sign = 1 if sid % 2 == 0 else -1
        frame['vwap_bias'][:20, sid] = np.linspace(0, sign * 2, 20)
        frame['day_pct'][:20, sid] = sign * 2
    plot = TidePlot()
    plot.resize(1100, 800)
    plot.flat_sector_ids = list(range(sectors))
    plot.show_frame(frame, 19, -1, render_style='flat')
    plot.show()
    app.processEvents()
    plot.repaint()
    assert 15 < len(plot._flat_tiles) < sectors
    rect_up, sid_up = plot._flat_tiles[0]
    rect_down, sid_down = plot._flat_tiles[1]
    assert sid_up == 0 and sid_down == 1
    img = plot.grab().toImage()
    up = img.pixelColor(int(rect_up.left()), int(rect_up.center().y()))
    down = img.pixelColor(int(rect_down.left()), int(rect_down.center().y()))
    assert up.red() > up.green() and down.green() > down.red()
    frame['vwap_bias'][20:, :] = 9999
    plot.show_frame(frame, 19, -1, render_style='flat')
    plot.repaint()
    assert img == plot.grab().toImage()  # 播放到 19 时，之后的数据不得影响图形或缩放
    point = rect_up.center()
    old_zoom = plot.zoom
    plot.wheelEvent(QWheelEvent(point, point, QPoint(), QPoint(0, -120), Qt.MouseButton.NoButton, Qt.KeyboardModifier.NoModifier, Qt.ScrollPhase.NoScrollPhase, False))
    plot.repaint()
    assert plot.flat_page == 0 and plot.zoom < old_zoom
    assert img != plot.grab().toImage()
    def nav(name):
        rect = dict(plot._flat_nav_rects)[name]
        QTest.mouseMove(plot, rect.center().toPoint())
        assert plot._flat_nav_hover
        QTest.mouseClick(plot, Qt.MouseButton.LeftButton, pos=rect.center().toPoint())
        plot.repaint()
    nav('下翻')
    assert plot.flat_page == plot._flat_page_size
    nav('上翻')
    assert plot.flat_page == 0
    nav('底部')
    plot.repaint()
    assert plot._flat_tiles[-1][1] == sectors - 1
    nav('顶部')
    assert plot.flat_page == 0
    nav('底部')
    QTest.mouseMove(plot, QPoint(10, 200))
    assert not plot._flat_nav_hover
    chosen = []
    plot.picked.connect(chosen.append)
    last_rect, last_sid = plot._flat_tiles[-1]
    QTest.mouseClick(plot, Qt.MouseButton.LeftButton, pos=last_rect.center().toPoint())
    assert chosen == [last_sid]
    plot.close()


def test_t_shortcut_restores_previous_dock_and_respects_text_input(tmp_path, monkeypatch):
    app = _get_qapp()
    import ats.ui.styles as styles
    monkeypatch.setattr(styles, 'set_seamless_stay_on_top', lambda widget, value: setattr(widget, 'stays_on_top', value))
    src = TideSource(root=tmp_path, include_industry=False)
    src.refresh = lambda *a, **kw: ((), None)
    dlg = MarketTideDialog(source=src, config_storage_path=str(tmp_path / 'ui.json'))
    dlg.show()
    dlg.activateWindow()
    app.processEvents()
    dlg.anchor_edge = 'left'
    dlg.normal_geometry = dlg.geometry()
    restored = []
    monkeypatch.setattr(dlg._magnetic_dock, 'apply_arranged_geometry', lambda edge, rect: restored.append((edge, rect)))
    dlg.stocks_view.setFocus()
    QTest.keyClick(dlg.stocks_view, Qt.Key.Key_T)
    assert dlg.stays_on_top and dlg.anchor_edge is None
    QTest.keyClick(dlg.stocks_view, Qt.Key.Key_T)
    assert not dlg.stays_on_top and restored and restored[-1][0] == 'left'
    dlg.search_edit.setFocus()
    QTest.keyClick(dlg.search_edit, Qt.Key.Key_T)
    assert not dlg.stays_on_top and dlg.search_edit.text().lower() == 't'
    dlg.anchor_edge = 'left'
    dlg.normal_geometry = dlg.geometry()
    dlg.is_hidden_state = True
    hidden = []
    monkeypatch.setattr(dlg._magnetic_dock, 'hide_to_edge', lambda: hidden.append(True))
    dlg._toggle_stay_on_top()
    dlg._toggle_stay_on_top()
    assert hidden == [True]
    dlg.close()


def test_ats_tide_startup_dock_button_wakeup_and_reopen(tmp_path, monkeypatch):
    from PyQt6.QtCore import QCoreApplication, QEvent, QThreadPool, QTimer
    from PyQt6.sip import isdeleted
    from PyQt6.QtWidgets import QMainWindow, QPushButton
    import ats.performance
    from ats.ui import market_tide_dialog as tide_module
    from ats.ui import market_tide_stock_catch as catch_module
    from ats.ui.main_window import ATSMainWindow
    from tk_gui_modules import magnetic_dock

    app = _get_qapp()
    registry = magnetic_dock.CrossProcessDockRegistry('')
    monkeypatch.setattr(magnetic_dock, '_GLOBAL_MANAGER', magnetic_dock.MagneticDockManager(registry))
    saved = {'market_tide_ui_layout_v1': {'window_rect': [20, 20, 960, 640],
              'anchor_edge': 'top', 'is_hidden_state': True, 'render_style': 'flat'}}
    monkeypatch.setattr(tide_module, '_load_cfg_node', lambda key, default, **kw: saved.get(key, default))
    monkeypatch.setattr(tide_module, '_save_cfg_nodes', lambda nodes, **kw: saved.update(nodes))
    _, frame, _ = _build_full_scale_snapshot(n_stocks=60, n_sectors=42, n_slots=20)
    source = TideSource(root=tmp_path, include_industry=False)
    source.refresh = lambda *a, **kw: (('2026-11-26',), frame)
    original = tide_module.MarketTideDialog
    config_path = str(tmp_path / 'ui.json')
    catch_module.save_config_node(catch_module._CONFIG_NODE, {'visible': True}, config_path=config_path)

    def factory(**kwargs):
        return original(source=source, config_storage_path=config_path, **kwargs)

    monkeypatch.setattr(tide_module, 'MarketTideDialog', factory)
    monkeypatch.setattr(ats.performance, 'ENABLED', False)

    class StartupHost(ATSMainWindow):
        def __init__(self):
            QMainWindow.__init__(self)
            self._is_closing = self._is_exiting = False
            self._ipo_detector_enabled = False
            self.current_df = None
            self._market_ui_revision = 0

        def link_stock(self, *args):
            pass

        def on_stock_clicked(self, *args):
            pass

        def _apply_unified_layout_on_ready(self):
            pass

        def _restore_tdx_watchlist_on_startup(self):
            pass

        def closeEvent(self, event):
            event.accept()

    host = StartupHost()
    scheduled = []
    with monkeypatch.context() as context:
        context.setattr(QTimer, 'singleShot', lambda delay, callback: scheduled.append((delay, callback)))
        host.show()
    restore = next(callback for delay, callback in scheduled if delay == 1900)
    restore()
    dlg = host.market_tide_dialog
    QThreadPool.globalInstance().waitForDone(3000)
    app.processEvents()
    assert dlg.is_hidden_state and not dlg.isVisible()
    assert dlg._magnetic_dock.handle is not None and dlg._magnetic_dock.handle.isVisible()
    assert dlg.frame is frame
    assert dlg._stock_catch_window.isVisible() and dlg.timer.interval() == 3000

    QTest.mouseClick(dlg._magnetic_dock.handle, Qt.MouseButton.LeftButton)
    app.processEvents()
    assert not dlg.is_hidden_state and dlg.isVisible() and dlg.plot.data is frame
    assert dlg._magnetic_dock.hide_to_edge()
    assert dlg.is_hidden_state and dlg._magnetic_dock.handle.isVisible()
    button = QPushButton('潮汐 3D')
    button.clicked.connect(host.open_market_tide)
    button.show()
    QTest.mouseClick(button, Qt.MouseButton.LeftButton)
    app.processEvents()
    assert not dlg.is_hidden_state and dlg.isVisible() and dlg.plot.data is frame
    assert not dlg._magnetic_dock.handle.isVisible()
    assert dlg.plot.grab().toImage().pixelColor(5, 5).lightness() < 100
    dlg.close()
    assert dlg._magnetic_dock._closed
    assert host.market_tide_dialog is None
    QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete.value)
    assert isdeleted(dlg)
    QTest.mouseClick(button, Qt.MouseButton.LeftButton)
    app.processEvents()
    dlg = host.market_tide_dialog
    assert dlg.isVisible() and not dlg._magnetic_dock._closed
    assert dlg._magnetic_dock.entry_id in magnetic_dock._GLOBAL_MANAGER._adapters
    assert dlg._magnetic_dock.hide_to_edge()
    assert dlg._magnetic_dock.handle.isVisible()
    dlg.close()
    host._restore_market_tide_on_startup()
    assert host.market_tide_dialog is None  # 启动延时期间的手动关闭不能被重开
    button.close()
    host.close()


def test_flat_view_selection_stock_overlay_and_style_persistence(tmp_path):
    app = _get_qapp()
    members = {f'600{i:03d}': (f'测试{i}', f'板块{i % 3}') for i in range(30)}
    td = TideDay('2026-11-27', members, '2026-11-26')
    idx = np.arange(30)
    for step, slot in enumerate((5, 8, 11, 14, 17)):
        td.insert(idx, np.full(30, int(MINUTES[slot]) * 60 + 59),
                  10.0 + step * 0.1 + (idx % 3) * 0.05)
    td.calculate()
    frame = td.snapshot()
    path = str(tmp_path / 'flat_ui.json')
    src = TideSource(root=tmp_path, include_industry=False)
    src.refresh = lambda *a, **kw: ((), None)
    dlg = MarketTideDialog(source=src, config_storage_path=path)
    dlg.frame = frame
    dlg._rebuild_sector_combo()
    dlg.slider.setMaximum(frame['latest'])
    dlg.slider.setValue(frame['latest'])
    dlg.style_box.setCurrentIndex(dlg.style_box.findData('flat'))
    dlg.show()
    app.processEvents()
    dlg._draw(force_tables=True)
    dlg.plot.repaint()
    assert dlg.plot._flat_tiles
    rect, sid = dlg.plot._flat_tiles[0]
    QTest.mouseClick(dlg.plot, Qt.MouseButton.LeftButton, pos=rect.center().toPoint())
    assert dlg.sector.currentData() == sid
    first = int(dlg.stocks.ids[0])
    dlg._on_stock_clicked(dlg.stocks.index(0, 0))
    dlg.plot.repaint()
    key = ('stock', frame['codes'][first])
    assert key in dlg.plot._fixed_callout_rects
    QTest.mouseDClick(dlg.plot, Qt.MouseButton.LeftButton, pos=dlg.plot._fixed_callout_rects[key].center().toPoint())
    assert frame['codes'][first] in dlg._overlay_stock_codes
    flow_col = dlg.top.HEADERS.index('量价强度')
    assert '不是主力净流入' in dlg.top.data(dlg.top.index(0, flow_col), Qt.ItemDataRole.ToolTipRole)
    amount_col = dlg.top.HEADERS.index('采样额')
    assert '不是全天成交额' in dlg.top.data(dlg.top.index(0, amount_col), Qt.ItemDataRole.ToolTipRole)
    assert dlg.top.data(dlg.top.index(0, amount_col)) == '—'
    frame['amounts'] = frame['amounts'].copy()
    target_sid = dlg.top.rows[0][0]
    frame['amounts'][frame['latest'], frame['groups'][target_sid]] = 20000
    assert dlg.top.data(dlg.top.index(0, amount_col)) == '20万'
    dlg.close()
    dlg2 = MarketTideDialog(source=src, config_storage_path=path)
    dlg2.show()
    app.processEvents()
    assert dlg2.style_box.currentData() == 'flat'
    dlg2.close()


def test_live_frame_cumulative_volume_and_star_unit_mismatch_never_crash_vwap():
    """复现 15:00 收盘注入全天累计量额与科创板错位量纲时，绝不产生 VWAP 翻倍断崖(-48%)或量比爆表。"""
    members = {f"688{i:03d}": (f"科创{i}", "光刻机") for i in range(10)}
    td = TideDay("2026-11-27", members, "2026-11-26")
    d_prev, _ = day_bounds("2026-11-26")
    d_cur, _ = day_bounds("2026-11-27")
    dtype = [("time", "i8"), ("open", "f8"), ("high", "f8"), ("low", "f8"), ("close", "f8"), ("volume", "f8")]
    cache = {}
    for code in members:
        rows = [
            (d_prev + 895 * 60, 85.0, 86.0, 84.5, 85.28, 1000.0),
            (d_cur + 885 * 60, 88.0, 92.0, 88.0, 90.0, 4000.0),
            (d_cur + 888 * 60, 92.0, 96.0, 91.5, 95.0, 5000.0),
            (d_cur + 891 * 60, 95.0, 98.5, 94.5, 98.0, 3000.0),
            (d_cur + 894 * 60, 98.0, 101.0, 97.5, 100.5, 2500.0),
            (d_cur + 897 * 60, 100.5, 102.34, 100.0, 102.34, 2000.0),
        ]
        cache[code] = np.array(rows, dtype=dtype)
    td.import_cache(cache)

    # 15:00 收到实时快照：volume 是全天累计巨量 (11518382)，且 amount 量纲故意放大 20 倍
    codes = list(members.keys())
    live_df = pd.DataFrame(
        {
            "ticktime": ["2026-11-27 15:00:00"] * len(codes),
            "trade": [102.34] * len(codes),
            "volume": [11518382.0] * len(codes),
            "amount": [11518382.0 * 102.34 * 20.0] * len(codes),
        },
        index=codes,
    )
    live_df.attrs["trade_date"] = "2026-11-27"
    td.import_frame(live_df, d_cur + 900 * 60 + 59)
    td.calculate()
    snap = td.snapshot()

    last_slot = 241
    vwap_last = float(td.vwap_today[last_slot, 0])
    vb_last = float(snap["vwap_bias_stock"][last_slot, 0])
    # VWAP 严格落在 [90.0, 102.34] 区间内，且水尺偏离仍为正，绝不会变成 -48%
    assert 90.0 <= vwap_last <= 102.34
    assert vb_last > 0.0
    assert float(snap["vol_ratio"][last_slot, 0]) < 3.0


def test_market_tide_dialog_interaction_and_lifecycle(tmp_path):
    app = _get_qapp()
    members = {}
    for i in range(60):
        c = f"300{i:03d}"
        members[c] = (f"股{i}", f"概念{i % 6}")
    ind_map = {f"300{i:03d}": f"行业{i % 3}" for i in range(60)}
    td = TideDay("2026-11-26", members, "2026-11-25", industry_map=ind_map)
    td.prev_close[:] = 10
    idx = np.arange(60)
    # 构造 概念0 同时拥有 封板先锋(300000: +20%) 与 未封板贴尺可跟核心(300006: +6.5%)
    for step_idx, (slot_i, px_base, vol_base) in enumerate(
        ((5, 10.0, 1000.0), (8, 10.1, 1400.0), (11, 10.05, 1600.0), (14, 10.2, 800.0), (17, 10.35, 700.0))
    ):
        sec = int(MINUTES[slot_i]) * 60 + 59
        px_arr = np.where(idx % 6 == 0, px_base * (1.01 + 0.008 * step_idx), px_base * (0.995 - 0.002 * step_idx))
        if slot_i == 14:
            px_arr[0] = 12.02  # +20.2% 已封板
            px_arr[6] = 10.30
        elif slot_i == 17:
            px_arr[0] = 12.02  # +20.2% 已封板
            px_arr[6] = 10.36
        td.insert(idx, np.full(60, sec), px_arr, volumes=np.where(idx == 6, vol_base * 8.0, vol_base))
    td.calculate()
    snap = td.snapshot()

    # 封板股可复盘，自动领跑优先显示仍在梯队的标的。
    c0_sid = snap["sectors"].index("概念0")
    l_code, _l_name, _l_pct, _l_px, l_op = _pick_actionable_lead(snap, c0_sid, snap["latest"])
    assert snap['stock_tier'][snap['latest'], 0] == 4
    assert l_code != "300000" and l_op != "近涨幅边界"

    cfg_path = str(tmp_path / "tide_ui_persist.json")
    linked = []
    detailed = []
    fake_host = object()
    src = TideSource(root=tmp_path, include_industry=False)
    src.refresh = lambda *a, **kw: ((), None)
    dlg = MarketTideDialog(
        parent=fake_host,
        source=src,
        link_stock_cb=lambda c, n: linked.append((c, n)),
        detail_stock_cb=lambda c, n: detailed.append((c, n)),
        config_storage_path=cfg_path,
    )
    assert dlg.parent() is None
    # 悬浮捕手父控件应为 3D 画布，且支持折叠和拖拽位置保持
    assert dlg.catch_strip.parent() is dlg.plot

    dlg.frame = snap
    dlg._rebuild_sector_combo()
    dlg.slider.setMaximum(max(0, snap["latest"]))
    dlg.slider.setValue(snap["latest"])
    dlg._draw()
    dlg.show()
    app.processEvents()

    # 1. 不再只显示 Top5，而是全部可见板块且 Top5 置顶高亮
    assert dlg.top.rowCount() == len(snap["sectors"])
    assert str(dlg.top.data(dlg.top.index(0, 0))).startswith("★1")
    # 悬浮 V3 潮汐捕手应捕捉到至少 1 条记录，点 📌 标记可在拖动时间轴后持续跟踪
    assert len(dlg.catch_strip.items) >= 1
    first_item = dlg.catch_strip.items[0]
    lunch_frame = dict(snap)
    for key, value in snap.items():
        if isinstance(value, np.ndarray) and value.ndim == 2 and value.shape[0] == len(MINUTES):
            lunch_frame[key] = value.copy()
            lunch_frame[key][120] = value[snap['latest']]
    lunch_frame['stock_score'][121] = np.nan
    lunch_frame['sector_score'][121] = np.nan
    reference = compute_v3_catch_items(lunch_frame, 121)
    assert reference and all(item.get('reference') and item['badge'] == '午前参考' for item in reference)
    dlg.frame = lunch_frame
    dlg.slider.setMaximum(121)
    dlg.slider.setValue(121)
    dlg._draw(force_tables=True)
    assert set(dlg.plot.highlighted_sector_ids) == {item['sid'] for item in reference}
    assert dlg.plot.reference_sector_ids == set(dlg.plot.highlighted_sector_ids)
    dlg.plot.repaint()
    assert dlg.plot._sector_callouts
    dlg.frame = snap
    dlg.slider.setMaximum(snap['latest'])
    dlg.slider.setValue(snap['latest'])
    dlg._draw(force_tables=True)
    dlg._set_sector_preset('catch')
    assert [sid for sid, _ in dlg.top.rows] == [item['sid'] for item in dlg.catch_strip.items]
    dlg.plot.repaint()
    app.processEvents()
    rect, label_sid = dlg.plot._sector_callouts[0]
    QTest.mouseClick(dlg.plot, Qt.MouseButton.LeftButton, pos=rect.center().toPoint())
    assert dlg.sector.currentData() == label_sid
    assert dlg.top.rows[dlg.top_view.currentIndex().row()][0] == label_sid
    dlg._set_sector_preset('all')
    dlg.catch_strip.stock_detail_requested.emit(first_item["lead_code"], first_item["lead_name"])
    assert len(detailed) == 1 and detailed[0][0] == first_item["lead_code"]
    assert dlg.top_view.isColumnHidden(5) and dlg.stocks_view.isColumnHidden(5)
    automatic = [(item["sid"], item["lead_code"]) for item in dlg.catch_strip.items]
    dlg._select_sector_by_id(c0_sid)
    assert [(item["sid"], item["lead_code"]) for item in dlg.catch_strip.items] == automatic
    dlg._select_sector_by_id(-1)

    # 表头排序后归零滚动条，右侧同步保留选股联动。
    for view, col in ((dlg.top_view, 3), (dlg.stocks_view, 3)):
        max_height = view.maximumHeight()
        view.setMaximumHeight(70)
        app.processEvents()
        bar = view.verticalScrollBar()
        assert bar.maximum() > 0
        bar.setValue(bar.maximum())
        header = view.horizontalHeader()
        header.sectionClicked.emit(col)
        assert bar.value() == 0
        assert header.sortIndicatorSection() == col
        view.setMaximumHeight(max_height)

    dlg.slider.setValue(11)
    dlg._draw()
    pin_target = dict(dlg.catch_strip.items[0])
    dlg._toggle_pin_from_item(pin_target)
    assert pin_target["sid"] in dlg.pinned_tracks
    assert dlg.catch_strip.items[0]["pinned"] is True
    # 拖回到 17 槽后标记仍然置顶跟踪且 3D 渲染锚点正常工作
    dlg.slider.setValue(17)
    dlg._draw()
    dlg.plot.repaint()
    assert dlg.catch_strip.items[0]["sid"] == pin_target["sid"] and dlg.catch_strip.items[0]["pinned"] is True

    # 拖拽移动 & 折叠
    dlg.catch_strip.move(48, 36)
    dlg.catch_strip.set_collapsed(True, emit_sig=True)
    assert dlg.catch_strip.height() == dlg.catch_strip.COLLAPSED_H
    dlg.catch_strip.set_collapsed(False, emit_sig=True)

    # 2. 低洼 / 缩量预设切换 + 自动列 + 关闭后跨会话持久化恢复
    dlg._set_sector_preset("trough")
    cur_mat, _ = _metric_matrix(snap, dlg.metric_box.currentData() or "vwap_bias")
    v_first = float(cur_mat[snap["latest"], dlg.top.rows[0][0]])
    v_last = float(cur_mat[snap["latest"], dlg.top.rows[-1][0]])
    assert v_first <= v_last

    dlg._set_sector_preset("shrink")
    assert dlg._preset_btns["shrink"].isChecked()
    assert not dlg.top_view.isColumnHidden(6)
    dlg._on_sector_header_clicked(3)
    assert not any(btn.isChecked() for btn in dlg._preset_btns.values())
    assert dlg.top_view.isColumnHidden(6)

    dlg._auto_fit_tables(save=True)
    dlg.top_view.setColumnWidth(1, 177)
    dlg.stocks_view.setColumnWidth(1, 111)

    dlg.kind_filter.setCurrentIndex(dlg.kind_filter.findData("industry"))
    assert dlg.top.rowCount() == 3
    assert "[行业]" not in str(dlg.top.data(dlg.top.index(0, 1)))
    assert "[行业]" in dlg.top.data(dlg.top.index(0, 1), Qt.ItemDataRole.ToolTipRole)

    # 3. 霓虹波浪 / 热力地形双模切换 + 成分股单击联动 / 双击叠加
    dlg.style_box.setCurrentIndex(dlg.style_box.findData("wave"))
    dlg.plot.repaint()
    dlg.style_box.setCurrentIndex(dlg.style_box.findData("surface"))
    dlg.plot.repaint()

    dlg._on_stock_clicked(dlg.stocks.index(0, 0))
    assert len(linked) == 1 and linked[0][0].startswith("300")
    dlg._on_stock_double_clicked(dlg.stocks.index(0, 0))
    assert dlg.plot.selected_stock == int(dlg.stocks.ids[0])

    # 4. 点击 3D 地形节点直接命中对应板块
    dlg.kind_filter.setCurrentIndex(0)
    dlg._set_sector_preset("all")
    dlg.plot.resize(760, 600)
    dlg.plot.repaint()
    geom = dlg.plot._geometry()
    xx, yy, _z, _zs, valid, _tk, lane_sids, *_ = geom
    r0 = 0
    c0 = int(np.flatnonzero(valid[r0])[-1])
    target_sid = int(lane_sids[r0])
    pt = QPointF(float(xx[r0, c0]), float(yy[r0, c0]))
    picked = []
    dlg.plot.picked.connect(picked.append)
    ev_press = QMouseEvent(
        QMouseEvent.Type.MouseButtonPress, pt, pt, Qt.MouseButton.LeftButton, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier
    )
    ev_rel = QMouseEvent(
        QMouseEvent.Type.MouseButtonRelease, pt, pt, Qt.MouseButton.LeftButton, Qt.MouseButton.NoButton, Qt.KeyboardModifier.NoModifier
    )
    dlg.plot.mousePressEvent(ev_press)
    dlg.plot.mouseReleaseEvent(ev_rel)
    assert picked == [target_sid]

    dlg.close()
    assert dlg._closing is True
    assert not dlg.timer.isActive()
    assert dlg.frame is None

    # 5. 验证二次打开窗口自动恢复用户调整的列宽与悬浮捕手坐标
    dlg2 = MarketTideDialog(parent=fake_host, source=src, config_storage_path=cfg_path)
    dlg2.show()
    app.processEvents()
    assert dlg2.top_view.columnWidth(1) == 177
    assert dlg2.stocks_view.columnWidth(1) == 111
    assert dlg2.catch_strip.x() == 48 and dlg2.catch_strip.y() == 36
    dlg2.close()


def test_market_tide_5500_stocks_388_sectors_extreme_performance(tmp_path):
    app = _get_qapp()
    import psutil

    proc = psutil.Process()
    rss_before = proc.memory_info().rss

    td, _, build_ms = _build_full_scale_snapshot(n_stocks=5500, n_sectors=388, n_slots=220)

    # 1. 后台单分钟全市场 5500 股真新帧增量更新 + 重算 + snapshot（220..239 全量新槽接纳）
    inc_times = []
    idx_stocks = np.arange(5500, dtype=np.int64)
    base_px = np.full(5500, 15.0, dtype=np.float64)
    vol_vec = np.full(5500, 12000.0, dtype=np.float64)
    for k in range(20):
        slot = 220 + k
        sec = int(MINUTES[slot]) * 60 + 59
        t0 = time.perf_counter()
        added = td.insert(
            idx_stocks,
            np.full(5500, sec, dtype=np.int64),
            base_px * (1.0 + 0.001 * (k + 1)),
            volumes=vol_vec,
        )
        changed = td.calculate()
        snap = td.snapshot(reuse_buffers=True)
        inc_times.append((time.perf_counter() - t0) * 1000.0)
        assert added == 5500
        assert changed is True

    n_sec = len(snap["sectors"])
    assert len(snap["codes"]) == 5500
    assert n_sec >= 380

    iso_src = TideSource(include_industry=False)
    iso_src.refresh = lambda *a, **kw: ((), None)
    dlg = MarketTideDialog(parent=None, source=iso_src, config_storage_path=str(tmp_path / "perf_ui.json"))
    dlg.resize(1320, 780)
    dlg.show()
    app.processEvents()

    dlg.frame = snap
    dlg._rebuild_sector_combo()
    dlg.slider.setMaximum(snap["latest"])
    dlg.slider.setValue(snap["latest"])
    dlg._draw()

    t_cold0 = time.perf_counter()
    dlg.plot.repaint()
    app.processEvents()
    cold_first_frame_ms = (time.perf_counter() - t_cold0) * 1000.0

    # 2. 拖拽旋转 30 帧（3D 地形曲面 LOD）
    rot_times = []
    for i in range(30):
        t0 = time.perf_counter()
        dlg.plot.begin_lod_interaction()
        dlg.plot.angle += 0.025
        dlg.plot.tilt = 0.45 + 0.005 * (i % 10)
        dlg.plot._mesh_cache = None
        dlg.plot.repaint()
        rot_times.append((time.perf_counter() - t0) * 1000.0)

    t_rest0 = time.perf_counter()
    dlg.plot._finish_lod_interaction()
    dlg.plot.repaint()
    restore_full_ms = (time.perf_counter() - t_rest0) * 1000.0

    # 3. 连续拖轴时间游标 25 帧（含 Top5 置顶全板块表 + 成分股表 + 3D 地形）
    scrub_times = []
    for slot in range(180, 205):
        t0 = time.perf_counter()
        dlg.plot.begin_lod_interaction()
        dlg.slider.setValue(slot)
        dlg.plot.repaint()
        app.processEvents()
        scrub_times.append((time.perf_counter() - t0) * 1000.0)

    # 4. 点击命中测试 + 切换板块成分股明细表 15 次
    click_times = []
    geom = dlg.plot._geometry()
    xx, yy, _z, _zs, valid, *_ = geom
    c_last = int(np.flatnonzero(valid[0])[-1])
    tx, ty = float(xx[0, c_last]), float(yy[0, c_last])
    for i in range(15):
        sec_id = (i * 19) % n_sec
        t0 = time.perf_counter()
        _ = dlg.plot._hit_lane(tx, ty)
        dlg._select_sector_by_id(sec_id)
        dlg.plot.repaint()
        app.processEvents()
        click_times.append((time.perf_counter() - t0) * 1000.0)

    rss_delta_mb = (proc.memory_info().rss - rss_before) / (1024.0 * 1024.0)

    def _stats(arr):
        a = np.asarray(arr, dtype=np.float64)
        return float(np.percentile(a, 50)), float(np.percentile(a, 95)), float(np.percentile(a, 99))

    inc_p50, inc_p95, inc_p99 = _stats(inc_times)
    rot_p50, rot_p95, rot_p99 = _stats(rot_times)
    scr_p50, scr_p95, scr_p99 = _stats(scrub_times)
    clk_p50, clk_p95, clk_p99 = _stats(click_times)

    print(
        f"\n[MarketTide 3D地形实测基准 5500股x{n_sec}板块x242分钟] "
        f"全天构建={build_ms:.1f}ms | 首帧={cold_first_frame_ms:.2f}ms | 松手恢复={restore_full_ms:.2f}ms | 内存增量={rss_delta_mb:.1f}MB\n"
        f"  inc_1m(5500股增量):   p50={inc_p50:.2f}ms, p95={inc_p95:.2f}ms, p99={inc_p99:.2f}ms\n"
        f"  rotate(3D地形LOD):   p50={rot_p50:.2f}ms, p95={rot_p95:.2f}ms, p99={rot_p99:.2f}ms\n"
        f"  scrub(拖轴+全板块表): p50={scr_p50:.2f}ms, p95={scr_p95:.2f}ms, p99={scr_p99:.2f}ms\n"
        f"  click_detail(命中):  p50={clk_p50:.2f}ms, p95={clk_p95:.2f}ms, p99={clk_p99:.2f}ms"
    )

    assert inc_p95 <= 80.0
    assert rot_p95 <= 33.0
    assert scr_p95 <= 33.0
    assert clk_p95 <= 100.0
    dlg.close()


def test_open_low_and_4d_structural_strength_catch_strip():
    """验证 Open≈Low 严格因果性（跌破即失效）、前日尾盘缩量、4D 结构强度排序、手动📌置顶及重叠去重。"""
    members = {}
    # 构造 5 个板块：
    # S0 守低主升(0..9): 09:25 开盘=最低，早盘稳步推高，极低回撤，前日尾盘缩量
    # S1 同门影子(0..7 + 10..11): 与 S0 共享 8 股(Jaccard = 8/12 = 0.67 > 0.55)验证重叠去重
    # S2 冲高杂毛(12..21): 早盘拉高后大幅回撤破位(先守低后破开盘价)
    # S3 尾缩蓄势(22..31): 昨日尾盘明显缩量 + 日内温和抬升
    # S4 独立支线(32..41): 独立抬升主线
    for i in range(42):
        c = f"002{i:03d}"
        if i < 10:
            tags = ["守低主升", "同门影子"] if i < 8 else ["守低主升"]
        elif i < 12:
            tags = ["同门影子"]
        elif i < 22:
            tags = ["冲高杂毛"]
        elif i < 32:
            tags = ["尾缩蓄势"]
        else:
            tags = ["独立支线"]
        members[c] = (f"标{i}", ";".join(tags))

    td = TideDay("2026-11-27", members, "2026-11-26")
    d_prev, _ = day_bounds("2026-11-26")
    d_cur, _ = day_bounds("2026-11-27")
    dtype = [("time", "i8"), ("open", "f8"), ("high", "f8"), ("low", "f8"), ("close", "f8"), ("volume", "f8")]
    cache = {}
    slots_m = [565] + list(range(570, 655, 3))
    for i, c in enumerate(td.codes):
        rows = [
            (d_prev + 600 * 60, 10.0, 10.1, 9.9, 10.0, 2000.0),
            (d_prev + 885 * 60, 10.0, 10.05, 9.95, 10.0, 700.0 if (i < 10 or i >= 22) else 3200.0),
        ]
        for st_idx, m in enumerate(slots_m):
            if i < 10:
                # 09:25 开盘=最低=10.08 且一路稳步抬升无明显回撤
                px = 10.08 + st_idx * 0.025
                lo = px if st_idx == 0 else px - 0.005
                vol = 3000.0 if i == 0 else 1500.0
            elif i < 12:
                px = 10.02 + st_idx * 0.012
                lo = px - 0.02
                vol = 1200.0
            elif i < 22:
                # 前 6 根守低拉升，之后深回撤跌破开盘价 10.10 到 9.65
                px = 10.10 + st_idx * 0.08 if st_idx <= 5 else 10.50 - (st_idx - 5) * 0.045
                lo = px if st_idx <= 5 else min(px, 9.65)
                vol = 1800.0
            elif i < 32:
                px = 10.05 + st_idx * 0.014
                lo = px - 0.04
                vol = 900.0
            else:
                px = 10.04 + st_idx * 0.016
                lo = px - 0.03
                vol = 1100.0
            rows.append((d_cur + m * 60, px, px + 0.02, lo, px, vol))
        cache[c] = np.array(rows, dtype=dtype)

    td.import_cache(cache)
    td.calculate()
    snap = td.snapshot()

    s0 = snap["sectors"].index("守低主升")
    s1 = snap["sectors"].index("同门影子")
    s2 = snap["sectors"].index("冲高杂毛")
    # S2 在早盘 slot 6 曾满足 open≈low，到 slot 76(10:46) 跌破开盘价后必须因果清零
    assert snap["open_low_ratio"][6, s2] > 50.0
    assert snap["open_low_ratio"][76, s2] == 0.0
    assert snap["open_low_ratio"][76, s0] == 100.0
    assert snap["prev_tail_shrink_ratio"][s0] == 100.0

    # 领跑股可保持在结构席位，阶段随分时连续更新。
    lc, _ln, _lp, _px, op = _pick_actionable_lead(snap, s0, 76)
    assert lc == "002000" and op == "偏离"

    items = compute_v3_catch_items(snap, 76)
    sids_out = [it["sid"] for it in items]
    # 过热和冲高转弱仍保留结构分，自动席位只跟踪有效梯队。
    assert s0 not in sids_out and s2 not in sids_out
    assert snap["sector_structure"][76, s0] > snap["sector_structure"][76, s2]
    assert np.all(snap["stock_tier"][76, snap["groups"][s0]] == 4)
    # 重叠板块可以按时间接力，同刻保留一个。
    observed = False
    for slot in range(8, 77):
        selected = {it["sid"] for it in compute_v3_catch_items(snap, slot)}
        assert len(selected & {s0, s1}) <= 1
        observed |= bool(selected & {s0, s1})
    assert observed

    # 手动 📌 置顶优先级验证
    pin = {s2: {"sid": s2, "pin_slot": 6, "pin_time_str": "09:36", "pin_sec_pct": 1.0, "lead_code": "002012", "lead_name": "标12", "pin_lead_px": 10.2, "op_state": "可跟"}}
    items_pin = compute_v3_catch_items(snap, 76, pinned_tracks=pin)
    assert items_pin[0]["sid"] == s2 and items_pin[0]["pinned"] is True


def test_3d_camera_persistence_right_click_reset_and_keyboard_stock_overlay(tmp_path):
    """验证 3D 相机/模式/窗口持久化、右键 Reset 菜单及右侧双表上下键联动 + 3D 个股曲线叠加。"""
    app = _get_qapp()
    members = {f"600{i:03d}": (f"测试{i}", f"主线{i % 3}") for i in range(30)}
    td = TideDay("2026-11-27", members, "2026-11-26")
    idx = np.arange(30)
    for step_idx, s in enumerate((5, 8, 11, 14, 17)):
        sec = int(MINUTES[s]) * 60 + 59
        td.insert(idx, np.full(30, sec), np.full(30, 10.0) * (1.0 + 0.01 * step_idx + (idx % 3) * 0.005))
    td.calculate()
    snap = td.snapshot()

    cfg_path = str(tmp_path / "tide_cam_persist.json")
    linked = []
    src = TideSource(root=tmp_path, include_industry=False)
    src.refresh = lambda *a, **kw: ((), None)

    dlg = MarketTideDialog(
        parent=None,
        source=src,
        link_stock_cb=lambda c, n: linked.append((c, n)),
        config_storage_path=cfg_path,
    )
    dlg.frame = snap
    dlg._rebuild_sector_combo()
    dlg.slider.setMaximum(snap["latest"])
    dlg.slider.setValue(snap["latest"])
    dlg._draw()
    dlg.show()
    app.processEvents()

    # 1. 实际单击切换一条预览，双击再保留叠加，键盘继续预览。
    dlg._select_sector_by_id(0)
    view = dlg.stocks_view
    view.setFocus()
    viewport = view.viewport()
    ids = [int(i) for i in dlg.stocks.ids[:4]]

    def click(row, double=False):
        pos = view.visualRect(dlg.stocks.index(row, 0)).center()
        QTest.mouseClick(viewport, Qt.MouseButton.LeftButton, pos=pos)
        if double:
            QTest.mouseDClick(viewport, Qt.MouseButton.LeftButton, pos=pos)
        app.processEvents()

    click(0)
    assert dlg.plot.selected_stocks == [ids[0]]
    click(1)
    assert dlg.plot.selected_stocks == [ids[1]]
    assert not dlg._overlay_stock_codes
    click(2, double=True)
    assert dlg.plot.selected_stocks == [ids[2], ids[1]]
    click(3)
    assert dlg.plot.selected_stocks == [ids[2], ids[3]]
    click(0, double=True)
    assert dlg.plot.selected_stocks == [ids[2], ids[0], ids[3]]
    click(2, double=True)
    assert dlg.plot.selected_stocks == [ids[2], ids[0], ids[3]]
    assert len(dlg._overlay_stock_codes) == 2

    click(0)
    QTest.keyClick(dlg.stocks_view, Qt.Key.Key_Down)
    app.processEvents()
    assert dlg.plot.selected_stocks == [ids[2], ids[0], ids[1]]
    assert len(linked) >= 2
    dlg.plot.repaint()
    stock_key = ('stock', snap['codes'][ids[2]])
    assert stock_key in dlg.plot._fixed_callout_rects
    dlg._select_sector_by_id(1)
    QTest.mouseClick(dlg.plot, Qt.MouseButton.LeftButton, pos=dlg.plot._fixed_callout_rects[stock_key].center().toPoint())
    assert dlg._selected_stock_code == stock_key[1]
    assert int(dlg.stocks.ids[dlg.stocks_view.currentIndex().row()]) == ids[2]

    # 清除叠加个股后清空选中
    dlg._on_clear_stock_overlay()
    assert dlg.plot.selected_stock == -1

    # 上下键切换板块表
    sec_before = dlg.sector.currentData()
    dlg.top_view.setFocus()
    dlg.top_view.setCurrentIndex(dlg.top.index(0, 0))
    QTest.keyClick(dlg.top_view, Qt.Key.Key_Down)
    app.processEvents()
    assert dlg.sector.currentData() != sec_before

    # 2. 修改 3D 视角/缩放、显示模式与窗口大小并关闭
    dlg.plot.set_camera(-1.05, 0.72, 1.42)
    dlg.plot.callout_offset_x, dlg.plot.callout_offset_y, dlg.plot.callout_scale = -0.12, 0.08, 1.2
    dlg.style_box.setCurrentIndex(dlg.style_box.findData("wave"))
    dlg.metric_box.setCurrentIndex(dlg.metric_box.findData("lift"))
    dlg.resize(1460, 860)
    app.processEvents()
    dlg.close()

    # 3. 二次打开自动加载 3D 相机视角/模式/窗口尺寸，并验证 reset_camera 复位
    dlg2 = MarketTideDialog(parent=None, source=src, config_storage_path=cfg_path)
    dlg2.show()
    app.processEvents()
    assert abs(dlg2.plot.angle - (-1.05)) < 1e-3
    assert abs(dlg2.plot.tilt - 0.72) < 1e-3
    assert abs(dlg2.plot.zoom - 1.42) < 1e-3
    assert (dlg2.plot.callout_offset_x, dlg2.plot.callout_offset_y, dlg2.plot.callout_scale) == (-0.12, 0.08, 1.2)
    assert dlg2.style_box.currentData() == "wave"
    assert dlg2.metric_box.currentData() == "lift"
    assert dlg2.width() == 1460 and dlg2.height() == 860

    dlg2.plot.reset_camera()
    assert abs(dlg2.plot.angle - (-0.68)) < 1e-3
    assert abs(dlg2.plot.tilt - 0.44) < 1e-3
    assert abs(dlg2.plot.zoom - 1.15) < 1e-3
    assert abs(dlg2.plot.vertical_pan - 0.02) < 1e-3
    dlg2.close()


def test_3d_asymmetric_z_bounds_view_presets_and_structural_catch_lead(tmp_path):
    """验证 3D 非对称Z轴压缩底部留白、右键3个视图位置持久化、以及潮汐捕手展示结构强度龙头。"""
    app = _get_qapp()
    members = {f"600{i:03d}": (f"测试{i}", "算力租赁" if i < 12 else "其他概念") for i in range(24)}
    td = TideDay("2026-11-27", members, "2026-11-26")
    idx = np.arange(24)
    for step_idx, s in enumerate((5, 8, 11, 14, 17)):
        sec = int(MINUTES[s]) * 60 + 59
        prices = np.full(24, 10.0) * (1.0 + 0.015 * step_idx + (idx % 4) * 0.004)
        td.insert(idx, np.full(24, sec), prices)
    td.calculate()
    snap = td.snapshot()

    cfg_path = str(tmp_path / "tide_presets.json")
    src = TideSource(root=tmp_path, include_industry=False)
    src.refresh = lambda *a, **kw: ((), None)

    dlg = MarketTideDialog(parent=None, source=src, config_storage_path=cfg_path)
    dlg.frame = snap
    dlg._rebuild_sector_combo()
    dlg.slider.setMaximum(snap["latest"])
    dlg.slider.setValue(snap["latest"])
    dlg._draw()
    dlg.show()
    app.processEvents()

    # 1. 非对称 Z 轴：全正值走势时 z_min 不应被镜像拉到 -peak，底部不再大面积留白
    geom = dlg.plot._geometry()
    z_min, z_max = geom[-3], geom[-2]
    peak = geom[8]
    assert z_max > 0.0
    assert z_min > -peak * 0.65

    # 2. 3 个持久化视图位置保存与加载
    dlg.plot.set_camera(-0.35, 0.30, 1.32, -0.05)
    dlg.plot.callout_offset_x, dlg.plot.callout_offset_y, dlg.plot.callout_scale = -0.15, 0.1, 1.25
    dlg.plot.save_view_preset(1)
    dlg.plot.callout_offset_x, dlg.plot.callout_offset_y, dlg.plot.callout_scale = 0.0, 0.0, 1.0
    dlg.plot.set_camera(-1.10, 0.62, 0.92, 0.08)
    dlg.plot.save_view_preset(2)
    dlg.plot.set_camera(0.15, 0.40, 1.50, 0.00)
    dlg.plot.save_view_preset(3)
    dlg.close()

    dlg2 = MarketTideDialog(parent=None, source=src, config_storage_path=cfg_path)
    dlg2.show()
    app.processEvents()
    assert dlg2.plot.load_view_preset(1) is True
    assert abs(dlg2.plot.angle - (-0.35)) < 1e-3
    assert abs(dlg2.plot.tilt - 0.30) < 1e-3
    assert abs(dlg2.plot.zoom - 1.32) < 1e-3
    assert abs(dlg2.plot.vertical_pan - (-0.05)) < 1e-3
    assert (dlg2.plot.callout_offset_x, dlg2.plot.callout_offset_y, dlg2.plot.callout_scale) == (-0.15, 0.1, 1.25)
    assert dlg2.plot.load_view_preset(2) is True
    assert abs(dlg2.plot.angle - (-1.10)) < 1e-3
    assert dlg2.plot.load_view_preset(3) is True
    assert abs(dlg2.plot.zoom - 1.50) < 1e-3
    dlg2.close()

    # 3. 潮汐捕手：即使板块由 承接(tier==2) 触发入席，展示的重点个股必须是结构强度龙头而非低分承接股
    slot = 20
    s_rec = 0
    g0 = snap["groups"][s_rec]
    mut_snap = dict(snap)
    for k in ("sector_score", "stock_tier", "stock_structure", "stock_score", "sector_lead"):
        mut_snap[k] = snap[k].copy()
    mut_snap["sector_score"][slot, s_rec] = 65.0
    mut_snap["stock_tier"][slot, g0] = 3  # 延续
    mut_snap["stock_tier"][slot, g0[0]] = 4  # 强结构龙头(偏离)
    mut_snap["stock_tier"][slot, g0[1]] = 2  # 弱承接股
    mut_snap["stock_structure"][slot, g0] = 30.0
    mut_snap["stock_score"][slot, g0] = 28.0
    mut_snap["stock_structure"][slot, g0[0]] = 82.0
    mut_snap["stock_score"][slot, g0[0]] = 62.0
    mut_snap["stock_structure"][slot, g0[1]] = 25.0
    mut_snap["stock_score"][slot, g0[1]] = 24.0
    mut_snap["sector_lead"][slot, s_rec] = g0[0]

    items = compute_v3_catch_items(mut_snap, slot)
    matched = [it for it in items if it["sid"] == s_rec]
    assert matched, "算力租赁应入席潮汐捕手"
    assert matched[0]["lead_code"] == mut_snap["codes"][g0[0]]

    # 4. 个股双基线：VWAP水平尺下提供昨收基线，当日潮汐下提供VWAP基线
    mut_snap["day_pct_stock"] = snap["day_pct_stock"].copy()
    mut_snap["vwap_bias_stock"] = snap["vwap_bias_stock"].copy()
    mut_snap["day_pct_stock"][slot, g0[0]] = 6.2
    mut_snap["vwap_bias_stock"][slot, g0[0]] = -2.3
    dlg.plot.show_frame(mut_snap, slot, -1, metric_mode="vwap_bias")
    base_pc, label_pc = dlg.plot._stock_dual_baseline(int(g0[0]), np.array([slot]))
    assert label_pc == "昨收相对模型均价" and base_pc is not None
    # prev_close 在 VWAP 尺上的位置 ≈ (0.977 / 1.062 - 1)*100 ≈ -8.00%，说明现价仍在昨收之上
    assert abs(float(base_pc[0]) - ((1.0 - 0.023) / (1.0 + 0.062) - 1.0) * 100.0) < 1e-2

    dlg.plot.show_frame(mut_snap, slot, -1, metric_mode="tide_level")
    base_vw, label_vw = dlg.plot._stock_dual_baseline(int(g0[0]), np.array([slot]))
    assert label_vw == "模型均价相对昨收" and base_vw is not None
    assert float(base_vw[0]) > 6.2  # 现价低于 VWAP 时，VWAP 基线高于当前涨幅 6.2%
    dlg.close()


def test_preemptive_4d_anomaly_capture_open_low_and_signal_fusion():
    """验证早盘预判与封板回放场景下，时间(Open==Low)/力度/量能(放量+前缩今放)/情绪四维异动直接定位真正龙头。"""
    members = {}
    for i in range(12):
        code = f"9200{i:02d}" if i == 0 else f"3000{i:02d}"
        name = "汉鑫科技" if i == 0 else ("万达信息" if i == 1 else f"算力{i}")
        members[code] = (name, "算力租赁")
    for i in range(12, 24):
        members[f"6001{i:02d}"] = (f"传统{i}", "传统行业")

    anchors = {c: {"prev_close": 10.0, "prev_high": 10.2, "prev_low": 9.8} for c in members}
    anchors["920000"] = {"prev_close": 19.0, "prev_high": 19.3, "prev_low": 18.6}
    td = TideDay("2026-11-27", members, "2026-11-26", prev_anchors=anchors)
    idx_hx = td.index.get_loc("920000")
    idx_wd = td.index.get_loc("300001")
    sid_sl = td.sectors.index("算力租赁")
    td.prev_avg_bar_vol[:] = 1000.0
    td.prev_tail_vr[idx_hx] = 0.68  # 汉鑫科技昨日尾盘缩量蓄势

    idx = np.arange(24)
    # 模拟早盘 09:30~09:42：汉鑫科技 开盘 19.27 == 最低 19.27，放量 3.0x，仅涨 +3.3%（尚未暴涨）
    # 万达信息 涨 +3.6%，但先跌破开盘(low=9.85 < open=10.05)且缩量
    for s in range(0, 14):
        sec = int(MINUTES[s]) * 60 + 59
        px = np.full(24, 10.08 + 0.005 * s)
        lows = np.full(24, 9.95)
        opens = np.full(24, 10.02)
        vols = np.full(24, 900.0)
        # 汉鑫科技: 开盘即最低价 19.27，稳步上攻到 +3.3%，放量 3.0x
        px[idx_hx] = 19.27 * (1.0 + 0.0018 * s)
        opens[idx_hx] = 19.27
        lows[idx_hx] = 19.27
        vols[idx_hx] = 3000.0
        # 万达信息: 涨幅略高(+3.6%)，但盘中曾跌破开盘且量能一般
        px[idx_wd] = 10.05 + 0.024 * s
        opens[idx_wd] = 10.05
        lows[idx_wd] = 9.85
        vols[idx_wd] = 800.0
        td.insert(idx, np.full(24, sec), px, volumes=vols, lows=lows, opens=opens)

    td.calculate()
    snap = td.snapshot()
    early_slot = 13

    # 1. 在早盘未暴涨阶段，数据层已直接定位到汉鑫科技的四维异动与量比
    assert snap["open_low_stock"][early_slot, idx_hx] & 1
    assert snap["stock_vol_ratio"][early_slot, idx_hx] >= 2.5
    assert snap["stock_anomaly"][early_slot, idx_hx] > snap["stock_anomaly"][early_slot, idx_wd] + 20.0
    flags0 = int(snap["stock_anomaly_flags"][early_slot, idx_hx])
    assert (flags0 & 1) and (flags0 & 2) and (flags0 & 4)  # 光脚 + 放量 + 前缩今放

    # 2. 即使后续汉鑫科技封板进入偏离(tier==4)且时序(stock_timing)衰减，潮汐捕手仍锁定汉鑫科技而非万达信息
    mut = dict(snap)
    for k in ("stock_tier", "stock_structure", "stock_score", "sector_score"):
        mut[k] = snap[k].copy()
    g_sl = snap["groups"][sid_sl]
    mut["sector_score"][early_slot, sid_sl] = 65.0
    mut["stock_tier"][early_slot, g_sl] = 3
    mut["stock_tier"][early_slot, idx_hx] = 4  # 封板偏离
    mut["stock_tier"][early_slot, idx_wd] = 2  # 万达信息走成承接
    mut["stock_structure"][early_slot, idx_hx] = 42.0
    mut["stock_score"][early_slot, idx_hx] = 25.0  # 模拟封板后结构/时序低分 (42/2)
    mut["stock_structure"][early_slot, idx_wd] = 56.0
    mut["stock_score"][early_slot, idx_wd] = 44.0

    items = compute_v3_catch_items(mut, early_slot)
    matched = [it for it in items if it["sid"] == sid_sl]
    assert matched and matched[0]["lead_code"] == "920000"
    assert matched[0]["lead_open_low"] is True

    # 3. 系统信号贯通：若同板块某候选被 P0_PROTECT/VETO 否决，不得入席
    sig_ts = td.start + int(MINUTES[early_slot]) * 60 + 10
    mut["signals"] = {"920000": ((sig_ts, 5, "P0_PROTECT", "TK", "破位保护"),)}
    items_veto = compute_v3_catch_items(mut, early_slot)
    matched_v = [it for it in items_veto if it["sid"] == sid_sl]
    assert matched_v and matched_v[0]["lead_code"] != "920000"


def test_catch_lead_lock_resort_no_track_esc_ignored_and_magnetic_handle_stats(tmp_path):
    """验证捕手点击领涨锁定右侧、重排取消锁定回顶不跟踪、ESC不关闭窗口、以及磁吸把手显示全市场涨跌情况。"""
    app = _get_qapp()
    members = {f"600{i:03d}": (f"标的{i}", "算力租赁" if i < 12 else "算力芯片") for i in range(24)}
    td = TideDay("2026-11-27", members, "2026-11-26")
    td.prev_close[:] = 10.0
    idx = np.arange(24)
    for step_idx, s in enumerate((5, 8, 11, 14, 17)):
        sec = int(MINUTES[s]) * 60 + 59
        td.insert(idx, np.full(24, sec), np.full(24, 10.0) * (1.0 + 0.01 * step_idx + (idx % 6) * 0.004))
    td.calculate()
    snap = td.snapshot()

    details = []
    src = TideSource(root=tmp_path, include_industry=False)
    src.refresh = lambda *a, **kw: ((), None)
    dlg = MarketTideDialog(
        parent=None,
        source=src,
        detail_stock_cb=lambda c, n: details.append((c, n)),
        config_storage_path=str(tmp_path / "tide_ui_lock.json"),
    )
    dlg.frame = snap
    dlg._rebuild_sector_combo()
    dlg.slider.setMaximum(snap["latest"])
    dlg.slider.setValue(snap["latest"])
    dlg._draw()
    dlg.show()
    app.processEvents()

    # 1. 点击捕手领涨股：同步选中并锁定右侧 stocks_view 对应行
    target_sid = 0
    target_idx = int(snap["groups"][target_sid][3])
    target_code = snap["codes"][target_idx]
    target_name = snap["names"][target_idx]
    dlg.catch_strip.lead_clicked.emit(target_sid, target_code, target_name)
    app.processEvents()
    assert dlg._selected_stock_code == target_code
    assert details and details[-1] == (target_code, target_name)
    sel_rows = dlg.stocks_view.selectionModel().selectedRows()
    assert sel_rows and snap["codes"][int(dlg.stocks.ids[sel_rows[0].row()])] == target_code

    # 2. 右侧表头重新排序后，自动取消选中锁定并回顶，不再定位/跟踪旧代码
    dlg._on_stock_header_clicked(3)
    app.processEvents()
    assert dlg._selected_stock_code == ""
    assert not dlg.stocks_view.selectionModel().selectedRows()
    assert dlg.stocks_view.verticalScrollBar().value() == 0

    # 3. ESC 键不再关闭潮汐窗口
    QTest.keyClick(dlg, Qt.Key.Key_Escape)
    app.processEvents()
    assert dlg.isVisible() is True

    # 4. 磁吸把手标题解析全市场整体涨跌比例与均幅
    from tk_gui_modules.magnetic_dock import _handle_caption
    title_str = dlg.windowTitle()
    assert "涨" in title_str and "均" in title_str
    detail, stats = _handle_caption("全局潮汐 3D", title_str)
    assert detail.startswith("涨") and "均" in detail and "24只" in stats
    dlg.close()


def test_tide_plot_click_focus_restores_saved_numbered_presets(tmp_path):
    app = _get_qapp()
    source = TideSource(root=tmp_path, include_industry=False)
    source.refresh = lambda *args, **kwargs: ((), None)
    config = str(tmp_path / 'view_preset.json')
    dialog = MarketTideDialog(source=source, config_storage_path=config)
    angles = {1: -0.3, 2: 0.2, 3: 0.9}
    for slot, angle in angles.items():
        dialog.plot.set_camera(angle, 0.45, 1.1)
        dialog.plot.save_view_preset(slot)
    dialog.close()
    reopened = MarketTideDialog(source=source, config_storage_path=config)
    reopened.show()
    reopened.activateWindow()
    app.processEvents()
    try:
        QTest.mouseClick(reopened.plot, Qt.MouseButton.LeftButton, pos=QPoint(160, 220))
        assert reopened.plot.hasFocus()
        for slot, key in enumerate((Qt.Key.Key_1, Qt.Key.Key_2, Qt.Key.Key_3), 1):
            QTest.keyClick(reopened.plot, key)
            assert reopened.plot.angle == pytest.approx(angles[slot])
        reopened.stock_lookup.setFocus()
        QTest.keyClicks(reopened.stock_lookup, '123')
        assert reopened.stock_lookup.text() == '123'
        assert reopened.plot.angle == pytest.approx(angles[3])
    finally:
        reopened.close()


def test_independent_stock_catch_top10_pool_and_stock_actions(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from PyQt6.QtWidgets import QMenu
    from ats.fusion.tide_discovery import stock_catch_timeline
    import global_favorites

    _get_qapp()
    _, frame, _ = _build_full_scale_snapshot(n_stocks=60, n_sectors=43, n_slots=12)
    for key in ('stock_score', 'stock_structure', 'stock_timing', 'prices',
                'cum_strength', 'day_pct_stock', 'vwap_bias_stock'):
        matrix = np.full_like(frame[key], np.nan)
        matrix[2:5, :2] = [80.0, 75.0] if key.startswith('stock_') else [2.0, 1.5]
        matrix[5:12, :3] = [80.0, 76.0, 74.0] if key.startswith('stock_') else [2.0, 1.5, 1.4]
        frame[key] = matrix
    frame['stock_first'] = np.full_like(frame['stock_first'], -1)
    frame['stock_first'][2:, :2] = 2
    frame['stock_first'][5:, 2] = 5
    frame['stock_tier'] = np.zeros_like(frame['stock_tier'])
    frame['stock_tier'][2:, 0] = 1
    frame['stock_tier'][2:, 1] = 4  # 高偏离股票仍可作为强势观察
    frame['stock_tier'][5:, 2] = 2
    frame['sector_score'] = np.full_like(frame['sector_score'], np.nan)
    frame['market_valid'] = np.full_like(frame['market_valid'], 60)
    rankings, first, entered = stock_catch_timeline(frame)
    assert rankings[1].size == 0
    assert set(rankings[2]) == {0, 1}
    assert first[:3].tolist() == entered[:3].tolist() == [2, 2, 5]

    source = TideSource(root=tmp_path, include_industry=False)
    source.refresh = lambda *args, **kwargs: ((frame['day'],), frame)
    config = str(tmp_path / 'stock_catch.json')
    preview, pinned, later = frame['codes'][:3]
    confirmed = frame['codes'][3]
    frame['stock_phase'] = frame['stock_phase'].copy()
    frame['stock_phase'][:, 3] = 0
    stamp = frame['start'] + int(frame['minutes'][5]) * 60 + 1
    frame['signals'] = {confirmed: [(stamp, 2, 'SHADOW', 'v3_strategy', 'V3_SHADOW_SHADOW_ENTRY')]}
    links = []
    dialog = MarketTideDialog(source=source, config_storage_path=config,
                              link_stock_cb=lambda code, name: links.append(code))

    def wait_for(condition):
        deadline = time.monotonic() + 5
        while not condition() and time.monotonic() < deadline:
            QTest.qWait(10)
        assert condition()

    dialog.show()
    try:
        wait_for(lambda: dialog.frame is frame)
        dialog.stock_catch_btn.click()
        window = dialog._stock_catch_window
        wait_for(lambda: window.model.data_frame is frame)
        assert '跟随最新' in window.status.text() and set(window.model.ids) == {0, 1, 2}
        dialog.follow.setChecked(False)
        dialog.slider.setValue(2)
        assert set(window.model.ids) == {0, 1} and '单日回放' in window.status.text()
        window.pool_button.setChecked(True)
        window.search.setText(later)
        assert window.model.rowCount() == 0
        window.search.clear()
        assert set(window.model.ids) == {0, 1}

        def point(code):
            row = next(i for i, sid in enumerate(window.model.ids) if frame['codes'][sid] == code)
            return window.view.visualRect(window.model.index(row, 0)).center()

        QTest.mouseClick(window.view.viewport(), Qt.MouseButton.LeftButton, pos=point(preview))
        assert dialog._preview_stock_code == preview and links[-1] == preview
        pin_point = point(pinned)
        QTest.mouseClick(window.view.viewport(), Qt.MouseButton.LeftButton, pos=pin_point)
        QTest.mouseDClick(window.view.viewport(), Qt.MouseButton.LeftButton, pos=pin_point)
        assert dialog._overlay_stock_codes == [pinned]
        assert dialog._preview_stock_code == preview
        assert set(dialog.plot.selected_stocks) == {0, 1}
        monkeypatch.setattr(global_favorites, 'GlobalFavoriteManager',
                            lambda: SimpleNamespace(is_favorite_stock=lambda code: False))

        def choose_favorite(menu, *_args):
            action = next(a for a in menu.actions() if a.text() == '设为潮汐重点关注')
            action.trigger()
            return action

        monkeypatch.setattr(QMenu, 'exec', choose_favorite)
        window.view.customContextMenuRequested.emit(point(pinned))
        assert pinned in dialog._tide_favorite_codes
        assert window.favorite_button.isChecked()
        window.favorite_button.click()
        assert pinned not in dialog._tide_favorite_codes
        assert not window.favorite_button.isChecked()
        window.favorite_button.click()
        assert pinned in dialog._tide_favorite_codes

        window.view.setFocus()
        window.view.setCurrentIndex(window.model.index(0, 0))
        first_code = frame['codes'][int(window.model.ids[0])]
        second_code = frame['codes'][int(window.model.ids[1])]
        QTest.keyClick(window.view, Qt.Key.Key_Down)
        assert dialog._preview_stock_code == second_code
        assert links[-1] == second_code
        assert first_code != second_code

        dialog._multiday_linked = True
        dialog.slider.setValue(5)
        assert later in [frame['codes'][sid] for sid in window.model.ids]
        assert frame['codes'][window.model.ids[0]] == confirmed
        assert window.model.data(window.model.index(0, 11)) == '盘口影子确认'
        assert '多日回放' in window.status.text()
        window.resize(680, 360)
        window.move(80, 90)
        QTest.qWait(260)
        saved_pos = (window.x(), window.y(), window.width(), window.height())
        # 自适应整体缩放：窄窗口下 12 列总宽贴合视口不溢出
        total_w = sum(window.view.columnWidth(c) for c in range(window.model.columnCount()))
        assert total_w <= window.view.viewport().width() + 2
        # 手动调整列宽后关闭自定义缩放并持久化
        window.view.setColumnWidth(1, 145)
        QTest.qWait(260)
        assert not window._auto_fit_enabled
    finally:
        dialog.close()

    reopened = MarketTideDialog(source=source, config_storage_path=config)
    reopened.show()
    try:
        wait_for(lambda: reopened._stock_catch_window is not None and reopened._stock_catch_window.model.data_frame is frame)
        assert reopened._stock_catch_window.pool_button.isChecked()
        assert pinned in reopened._stock_catch_window.model.favorites
        restored_win = reopened._stock_catch_window
        assert (restored_win.x(), restored_win.y(), restored_win.width(), restored_win.height()) == saved_pos
        QTest.qWait(80)
        assert restored_win.view.columnWidth(1) == 145
    finally:
        reopened.close()


def test_tide_stock_lookup_and_favorite_persist(tmp_path, monkeypatch):
    from PyQt6.QtGui import QContextMenuEvent
    from PyQt6.QtWidgets import QMenu

    _get_qapp()
    _, frame, _ = _build_full_scale_snapshot(n_stocks=50, n_sectors=43, n_slots=15)
    source = TideSource(root=tmp_path, include_industry=False)
    path = str(tmp_path / 'tide_ui.json')

    def open_dialog():
        dialog = MarketTideDialog(source=source, config_storage_path=path)
        dialog._restore_ui_layout()
        dialog.frame = frame
        dialog.slider.setRange(0, frame['latest'])
        dialog.slider.setValue(frame['latest'])
        dialog._draw(force_tables=True)
        return dialog

    dialog = open_dialog()
    code = next(code for idx, code in enumerate(frame['codes']) if idx not in dialog.stocks.ids)
    other = next(value for value in frame['codes'] if value != code)
    try:
        QTest.keyClicks(dialog.stock_lookup, code)
        QTest.keyClick(dialog.stock_lookup, Qt.Key.Key_Return)
        assert dialog._selected_stock_code == code
        assert dialog.stocks.data(dialog.stocks_view.currentIndex()) == code
        assert frame['codes'].index(code) in dialog.plot.selected_stocks
        assert dialog.tide_favorite_btn.text() == '重点'
        dialog.tide_favorite_btn.click()
        assert dialog.tide_favorite_btn.isChecked()
        dialog._on_clear_stock_overlay()
        assert frame['codes'].index(code) in dialog.plot.selected_stocks
    finally:
        dialog.close()

    dialog = open_dialog()
    try:
        assert frame['codes'].index(code) in dialog.plot.selected_stocks
        assert not dialog.live_water_btn.isChecked()
        from types import SimpleNamespace
        monkeypatch.setattr(QApplication, 'clipboard', lambda: SimpleNamespace(text=lambda: f'SZ{other} 新目标'))
        dialog.stock_lookup.customContextMenuRequested.emit(QPoint(5, 5))
        assert dialog.stock_lookup.text() == other
        assert dialog.stocks.data(dialog.stocks_view.currentIndex()) == other
        assert not dialog.tide_favorite_btn.isChecked()
        dialog.stock_lookup.setText(code)
        assert dialog.tide_favorite_btn.isChecked()
        assert not dialog.plot.grab().isNull()
        rect = dialog.plot._fixed_callout_rects[('stock', code)]
        monkeypatch.setattr(QMenu, 'exec', lambda menu, *_args: next(
            action for action in menu.actions() if action.text() == f'取消潮汐重点关注 {code}'))
        dialog.plot.contextMenuEvent(QContextMenuEvent(QContextMenuEvent.Reason.Mouse, rect.center().toPoint()))
        assert not dialog.tide_favorite_btn.isChecked()
        assert frame['codes'].index(code) not in dialog.plot.selected_stocks
        dialog.tide_favorite_btn.click()
        assert frame['codes'].index(code) in dialog.plot.selected_stocks
        dialog.tide_favorite_btn.click()
        assert not dialog.tide_favorite_btn.isChecked()
        assert frame['codes'].index(code) not in dialog.plot.selected_stocks
    finally:
        dialog.close()
    dialog = open_dialog()
    try:
        assert not dialog.plot.selected_stocks
    finally:
        dialog.close()


def test_live_water_overlay_preopen_source_and_incremental_handoff(tmp_path, monkeypatch):
    from threading import Event
    from JohnsonUtil import commonTips as cct
    from ats.ui import market_tide_multiday as multiday

    _get_qapp()
    _, raw, _ = _build_full_scale_snapshot(n_stocks=60, n_sectors=43, n_slots=12)
    old = '2026-11-26'
    missing = '2026-11-27'
    day, next_day = '2026-11-30', '2026-12-01'
    shape = raw['vwap_bias'].shape
    old_vwap, old_tide = (np.full(shape, np.nan, dtype=np.float32) for _ in range(2))
    old_vwap[8], old_tide[8] = 0.1, 2.0
    row = dict(day=old, sectors=raw['sectors'], sector_kinds=raw['sector_kinds'],
               arrays={'vwap_bias': old_vwap, 'tide_level': old_tide}, latest=8, error='')
    gap = dict(day=missing, latest=-1, error='无分钟采样')
    requests = []
    release_first = Event()

    def history(days, *_args):
        requests.append(tuple(days))
        if len(requests) == 1:
            release_first.wait(5)
        return [row if key == old else gap for key in days]

    def wait_for(predicate):
        deadline = time.monotonic() + 5
        while not predicate() and time.monotonic() < deadline:
            QTest.qWait(10)
        assert predicate()

    monkeypatch.setattr(multiday, 'load_days', history)
    previous_days = {missing: old, day: missing, next_day: day}
    monkeypatch.setattr(cct, 'get_last_trade_date', previous_days.__getitem__)
    source = TideSource(root=tmp_path, include_industry=False, memory_cache_provider=lambda: {'stub': None})
    path = str(tmp_path / 'water_ui.json')
    dialog = MarketTideDialog(source=source, config_storage_path=path)
    signal_data = {'test': ('original',)}
    vwap = old_vwap.copy()
    vwap[5:12] = 0.5
    tides = old_tide.copy()
    tides[5:12] = 3.0
    market = np.ones(len(MINUTES), dtype=int)
    market[:5] = 0
    intraday = dict(raw, day=day, vwap_bias=vwap, tide_level=tides, market_valid=market,
                    signals=signal_data, latest=11)

    def display(frame, slot):
        dialog.slider.blockSignals(True)
        dialog.frame = frame
        dialog.slider.setRange(0, max(0, frame['latest']))
        dialog.slider.setValue(slot)
        dialog.slider.blockSignals(False)
        dialog._draw(force_tables=True)

    try:
        display(intraday, 5)
        assert not dialog.live_water_btn.isChecked()
        assert dialog.live_water_days_box.currentData() == 4
        assert dialog.top_view.isColumnHidden(dialog.top.WATER_COLUMN)
        dialog.live_water_days_box.setCurrentIndex(dialog.live_water_days_box.findData(2))
        assert requests == []
        base_ranking = dialog.top.rows.copy()
        dialog.live_water_btn.click()
        wait_for(lambda: bool(requests))
        assert requests == [(old, missing)]
        dialog.live_water_days_box.setCurrentIndex(dialog.live_water_days_box.findData(1))
        release_first.set()
        wait_for(lambda: dialog._live_water_history._job is None)
        assert dialog.plot.replay is None and dialog.top.water is None
        assert requests == [(old, missing)]
        dialog.live_water_days_box.setCurrentIndex(dialog.live_water_days_box.findData(2))
        wait_for(lambda: dialog.top.water is not None)
        assert requests == [(old, missing), (old,)]
        assert dialog.top.rows == base_ranking and dialog.top.metric is vwap
        assert dialog.frame['signals'] is signal_data
        assert float(dialog.plot.replay.values[2 * len(MINUTES) + 5, 0]) == pytest.approx(2.5)
        assert missing in dialog._live_water_status.text()

        preopen = dict(intraday, day=next_day, latest=-1, market_valid=np.zeros_like(market),
                       vwap_bias=np.full_like(vwap, np.nan), tide_level=np.full_like(tides, np.nan),
                       prices=np.full_like(raw['prices'], np.nan))
        display(preopen, 0)
        assert requests == [(old, missing), (old,)]  # 前一日已就绪，跨日无需重读
        assert dialog.top.water.days == (missing, day, next_day)
        first = dialog.top.index(0, dialog.top.WATER_COLUMN)
        assert '参考' in dialog.top.data(first)
        tip = dialog.top.data(first, Qt.ItemDataRole.ToolTipRole)
        assert f'{next_day} · 当日板块水位缺样' in tip and day in tip and '分钟缓存' in tip
        assert np.isnan(dialog.top.metric[0]).all()
        stock_tip = dialog.plot._stock_tooltip(0)
        assert next_day in stock_tip and '停牌未核验' in stock_tip and '分钟缓存' in stock_tip

        new_vwap = np.full_like(vwap, np.nan)
        new_vwap[5] = -0.25
        display(dict(preopen, latest=5, vwap_bias=new_vwap, market_valid=market), 5)
        assert dialog.top.water.water_at(5, 0) == (pytest.approx(2.75), False)
        assert dialog.top.metric is new_vwap and dialog.frame['signals'] is signal_data
        dialog.live_water_btn.click()
        assert dialog.plot.replay is None and dialog.top.water is None
        assert dialog.top_view.isColumnHidden(dialog.top.WATER_COLUMN)
    finally:
        release_first.set()
        dialog.close()
    reopened = MarketTideDialog(source=source, config_storage_path=path)
    try:
        reopened._restore_ui_layout()
        assert reopened.live_water_days_box.currentData() == 2
        assert not reopened.live_water_btn.isChecked()
    finally:
        reopened.close()


def test_multiday_start_date_requires_load_button(tmp_path, monkeypatch):
    from threading import Event
    from types import SimpleNamespace
    from PyQt6.QtCore import QThreadPool
    from JohnsonUtil import commonTips as cct
    from ats.ui import market_tide_multiday as multiday

    app = _get_qapp()
    days = tuple(f'2026-11-{day}' for day in range(23, 28))
    release_old, release_new = Event(), Event()
    requests = []

    def load_days(request, _cache, _root, _industry, _tdx, _cancelled, progress):
        requests.append(request)
        progress(0, len(request), request[0])
        if request == days:
            release_old.wait(5)
            progress(1, len(request), request[1])
        else:
            release_new.wait(5)
        return [dict(day=day, sectors=(), arrays={}, latest=0, samples=1,
                     stocks=1, total=1, roster='', error='') for day in request]

    def wait_for(condition):
        deadline = time.monotonic() + 5
        while not condition() and time.monotonic() < deadline:
            QTest.qWait(10)
        assert condition()

    monkeypatch.setattr(multiday, 'load_days', load_days)
    monkeypatch.setattr(cct, 'get_day_istrade_date', lambda day: day in days)
    source = SimpleNamespace(root=str(tmp_path), path=None, include_industry=False,
                             enable_tdx=False, memory_cache_provider=lambda: {'test': None})
    dialog = multiday.MultiDayDialog(days, source, config_storage_path=str(tmp_path / 'ui.json'))
    try:
        dialog.show()
        dialog.start_day.setCurrentIndex(dialog.start_day.findData(days[2]))
        app.processEvents()
        assert not dialog._loading and requests == [] and dialog.rows == []
        dialog.start_day.setCurrentIndex(dialog.start_day.findData(days[0]))
        dialog.load_btn.click()
        wait_for(lambda: dialog.status.text() == '加载 1/5 · 2026-11-23')
        dialog.start_day.setCurrentIndex(dialog.start_day.findData(days[3]))
        dialog.start_day.setCurrentIndex(dialog.start_day.findData(days[2]))
        assert dialog.status.text() == '等待加载'
        assert dialog._pending_days is None and requests == [days]
        dialog.load_btn.click()
        assert dialog.status.text() == '等待上一任务结束 · 0/3 · 2026-11-25'
        release_old.set()
        wait_for(lambda: dialog.status.text() == '加载 1/3 · 2026-11-25')
        assert dialog.rows == [] and dialog.clock.text() == '—'
        assert requests == [days, days[2:]]
        release_new.set()
        wait_for(lambda: not dialog._loading)
        assert tuple(row['day'] for row in dialog.rows) == days[2:]
        assert dialog.slider.maximum() == 3 * len(MINUTES) - 1
        dialog.slider.setValue(0)
        assert dialog.clock.text() == '11-25 09:30'
        assert dialog.status.text().startswith(days[2])
        dialog.start_day.setCurrentIndex(dialog.start_day.findData(days[-1]))
        assert dialog.rows == [] and dialog.clock.text() == '—'
        app.processEvents()
        assert not dialog._loading and requests == [days, days[2:]]
        dialog.load_btn.click()
        wait_for(lambda: not dialog._loading)
        assert [row['day'] for row in dialog.rows] == [days[-1]]
    finally:
        dialog.close()
        release_old.set()
        release_new.set()
        assert QThreadPool.globalInstance().waitForDone(5000)
        app.processEvents()


def test_multiday_persistence_sort_and_metric_sync(tmp_path):
    from types import SimpleNamespace
    from ats.ui.market_tide_multiday import MARKET_SECTOR_KEY, MultiDayDialog

    app = _get_qapp()
    cfg_path = str(tmp_path / "ui.json")
    days = ("2026-11-24", "2026-11-25", "2026-11-27")
    source = SimpleNamespace(root=str(tmp_path), path=None, include_industry=False, enable_tdx=False)

    # 1. 日期倒序排列 & 窗口尺寸持久化
    d1 = MultiDayDialog(days, source, "", "vwap_bias", config_storage_path=cfg_path)
    assert [d1.start_day.itemText(i) for i in range(d1.start_day.count())] == ["2026-11-27", "2026-11-25", "2026-11-24"]
    assert d1.sector.currentData() == MARKET_SECTOR_KEY
    d1.show()
    d1.resize(880, 510)
    app.processEvents()
    d1.close()

    d2 = MultiDayDialog(days, source, "", "vwap_bias", config_storage_path=cfg_path)
    assert d2.width() == 880 and d2.height() == 510
    d2.close()

    # 2. 水尺与主视图双向联动
    _, frame, _ = _build_full_scale_snapshot(n_stocks=40, n_sectors=12, n_slots=15)
    src_main = TideSource(root=tmp_path, include_industry=False)
    src_main.refresh = lambda *args, **kwargs: ((frame["day"],), frame)
    main_dlg = MarketTideDialog(source=src_main, config_storage_path=cfg_path)
    main_dlg.day.addItem(frame["day"], frame["day"])
    main_dlg.frame = frame
    main_dlg._rebuild_sector_combo()
    main_dlg._open_multiday()
    app.processEvents()
    md = main_dlg._multiday_dialog
    assert md is not None

    # 主视图切换 -> 多日窗口联动
    main_dlg.metric_box.setCurrentIndex(main_dlg.metric_box.findData("tide_level"))
    app.processEvents()
    assert md.metric.currentData() == "tide_level"

    # 多日窗口切换 -> 主视图联动
    md.metric.setCurrentIndex(md.metric.findData("lift"))
    app.processEvents()
    assert main_dlg.metric_box.currentData() == "lift"

    md.close()
    main_dlg.close()


def test_multiday_continuous_gradient_and_market_line():
    from ats.fusion.market_tide import MINUTES
    from ats.ui.market_tide_multiday import MARKET_SECTOR_KEY, build_continuous_series

    n = len(MINUTES)
    arr0 = np.full((n, 2), np.nan, dtype=np.float64)
    arr1 = np.full((n, 2), np.nan, dtype=np.float64)
    # 模拟 3 分钟间隔采样：第 0 天尾盘 +2.0%，第 1 天尾盘 +2.0%
    arr0[0, :] = 0.5
    arr0[3, :] = 2.0
    arr1[0, :] = 0.5
    arr1[3, :] = 2.0
    rows = [
        {
            "day": "2026-11-26",
            "sectors": ("A", "B"),
            "arrays": {"tide_level": arr0, "vwap_bias": arr0 * 0.5},
            "market": {"tide_level": arr0.mean(axis=1), "vwap_bias": (arr0 * 0.5).mean(axis=1)},
            "latest": 3,
            "samples": 2,
            "stocks": 10,
            "total": 10,
            "roster": "",
            "error": "",
        },
        {
            "day": "2026-11-27",
            "sectors": ("A", "B"),
            "arrays": {"tide_level": arr1, "vwap_bias": arr1 * 0.5},
            "market": {"tide_level": arr1.mean(axis=1), "vwap_bias": (arr1 * 0.5).mean(axis=1)},
            "latest": 3,
            "samples": 2,
            "stocks": 10,
            "total": 10,
            "roster": "",
            "error": "",
        },
    ]

    # 连续梯度模式：第 2 天应从 +2.0% 基础上链式累计到约 +4.04%，且 3m 间隙不断线
    cont = build_continuous_series(rows, MARKET_SECTOR_KEY, "tide_level", n + 3, continuous=True)
    assert np.isfinite(cont[0][1][1])  # 间隙已前向延续，不碎断
    assert abs(cont[1][1][3] - 4.04) < 1e-4

    # 关闭连续梯度（单日归零）：第 2 天仍为 2.0%
    flat = build_continuous_series(rows, MARKET_SECTOR_KEY, "tide_level", n + 3, continuous=False)
    assert abs(flat[1][1][3] - 2.0) < 1e-4


def test_multiday_opening_bridges_keep_reference_causal():
    from ats.ui.market_tide_multiday import REPLAY_OPENING_MINUTES, opening_bridges

    n = len(MINUTES)
    ticks = np.array([n - 3, n, n + 1, n + 5, 2 * n, 3 * n + 5])
    values = np.array([-2.1, np.nan, np.nan, 0.2, np.nan, 0.9])
    assert list(opening_bridges(ticks, values, n + 1)) == [(n - 3, -2.1, n + 1, -2.1)]
    stitched = [(n - 3, -2.1, n + 5, 0.2)]
    assert list(opening_bridges(ticks, values, n + 5)) == stitched
    assert list(opening_bridges(ticks, values, 3 * n + 5)) == stitched
    assert list(opening_bridges(ticks[:3], values[:3], n + REPLAY_OPENING_MINUTES)) == []
    assert np.isnan(values[1:3]).all()


def test_multiday_selected_stock_uses_code_and_local_callout_slot(monkeypatch):
    from ats.ui.market_tide_multiday import ReplayTerrain

    _get_qapp()
    _, frame, _ = _build_full_scale_snapshot(n_stocks=80, n_sectors=43, n_slots=len(MINUTES))
    n = len(MINUTES)
    code = frame['codes'][0]
    pinned_code = frame['codes'][7]
    days = ('2026-11-24', '2026-11-25', '2026-11-26')
    board_values = np.tile(frame['vwap_bias'], (len(days), 1))
    frame['day_pct_stock'] = frame['day_pct_stock'].copy()
    frame['vwap_bias_stock'] = frame['vwap_bias_stock'].copy()
    frame['prices'] = frame['prices'].copy()
    frame['day_pct_stock'][:, 0] = 0.5
    frame['vwap_bias_stock'][:, 0] = 0.7
    frame['prices'][-2:, 0] = (10.0, 10.2)
    earlier = {'day_pct_stock': np.tile([9.0, 2.0], (n, 1)),
               'vwap_bias_stock': np.tile([8.0, 0.2], (n, 1))}
    prior = {'day_pct_stock': np.tile([3.0, -9.0], (n, 1)),
             'vwap_bias_stock': np.tile([0.4, -8.0], (n, 1))}
    history = (((pinned_code, code), earlier, None), ((code, pinned_code), prior, None))
    replay = ReplayTerrain(days, days, board_values, history)
    plot = TidePlot()
    plot.resize(1000, 700)
    drawn = []
    paint_callouts = plot._paint_fixed_callouts

    def capture(painter, items):
        drawn.extend(item for item in items if item['key'][0] == 'stock')
        paint_callouts(painter, items)

    monkeypatch.setattr(plot, '_paint_fixed_callouts', capture)
    try:
        plot.show_frame(frame, n - 1, -1, replay=replay)
        plot.set_selected_stocks([0, 7], pinned_codes=[pinned_code])
        ticks = np.array([0, n, 3 * n - 1])  # 全局 725 对应当日 241
        assert plot._stock_overlay_series(0, ticks) == pytest.approx([0.2, 2.4, 5.76], abs=1e-5)
        assert np.isfinite(plot._stock_dual_baseline(0, ticks)[0]).all()
        for style in ('surface', 'wave', 'flat'):
            drawn.clear()
            plot.show_frame(frame, n - 1, -1, render_style=style, replay=replay)
            assert not plot.grab().isNull()
            overlays = {item['key'][1]: item for item in drawn}
            assert overlays[code]['direction'] == 1
            assert overlays[code]['color'] != overlays[pinned_code]['color']
            assert overlays[code]['leader'] == Qt.PenStyle.DotLine
            assert overlays[pinned_code]['leader'] == Qt.PenStyle.SolidLine
            assert ('stock', code) in plot._callout_leaders
            assert ('stock', pinned_code) in plot._callout_leaders
        plot.show_frame(frame, 5, -1, metric_mode='tide_level', replay=replay)
        assert len(plot._stock_columns(0)['day_pct_stock']) == 2 * n + 6
        assert plot._stock_overlay_series(0, np.array([0, n, 2 * n + 5])) == pytest.approx([2.0, 5.06, 5.5853])
        reordered = list(frame['codes'])
        reordered[0], reordered[7] = reordered[7], reordered[0]
        earlier_frame = dict(frame, day=days[1], codes=tuple(reordered))
        earlier_replay = ReplayTerrain(days[:2], days, board_values[:2 * n], history[:1])
        plot.show_frame(earlier_frame, n - 1, -1, replay=earlier_replay)
        plot.set_selected_stocks([7, 0], pinned_codes=[pinned_code])
        assert not plot.grab().isNull()
        assert plot._stock_overlay_style(7)[0] == overlays[code]['color']
        assert plot._stock_overlay_style(0) == (overlays[pinned_code]['color'], True)
    finally:
        plot.close()


def test_multiday_seamless_cross_day_sync_no_blanking(tmp_path, monkeypatch):
    from threading import Event
    from ats.ui import market_tide_multiday as multiday

    _get_qapp()
    _, snapshot, _ = _build_full_scale_snapshot(n_stocks=80, n_sectors=43, n_slots=15)
    dates = ('2026-11-27', '2026-11-26')
    n = len(MINUTES)
    shape = snapshot['vwap_bias'].shape
    vwap1, vwap2 = (np.full(shape, np.nan, dtype=np.float32) for _ in range(2))
    vwap1[:15] = np.linspace(0.0, 1.0, 15)[:, None]
    vwap1[-1] = vwap1[14]
    vwap2[:15] = np.linspace(0.25, 1.0, 15)[:, None]
    market2 = snapshot['market_valid'].copy()
    market2[0] = 80
    stock_tier2 = snapshot['stock_tier'].copy()
    stock_tier2[0] = 0
    stock_tier2[10, 0] = 1
    frame1 = dict(snapshot, day=dates[1], latest=n - 1, vwap_bias=vwap1, tide_level=vwap1 * 2)
    frame2 = dict(snapshot, day=dates[0], latest=14, vwap_bias=vwap2, tide_level=vwap2,
                  market_valid=market2, stock_tier=stock_tier2)
    rows = [dict(day=frame['day'], sectors=frame['sectors'], sector_kinds=frame['sector_kinds'],
                 arrays={key: frame[key] for key in multiday._ARRAY_KEYS},
                 latest=frame['latest'], samples=15, stocks=80, total=80, roster='', error='')
            for frame in (frame1, frame2)]
    monkeypatch.setattr(multiday, 'load_days', lambda *_args: rows)

    def wait_for(condition):
        deadline = time.monotonic() + 5
        while not condition() and time.monotonic() < deadline:
            QTest.qWait(10)
        assert condition()

    source = TideSource(root=tmp_path, include_industry=False)
    source.memory_cache_provider = lambda: {'test': np.empty(0)}
    allow_second_day = Event()
    requests = []

    def refresh(requested, *_args, **_kwargs):
        requests.append(requested)
        if requested == dates[0]:
            allow_second_day.wait(5)
            return dates, frame2
        return dates, frame1

    source.refresh = refresh
    main = MarketTideDialog(source=source, config_storage_path=str(tmp_path / 'ui.json'))
    main.show()
    try:
        wait_for(lambda: main.frame is frame1)
        main.timer.stop()
        main.multi_day_btn.click()
        replay = main._multiday_dialog
        QTest.qWait(30)
        assert not replay._loading and replay.rows == []
        replay.load_btn.click()
        wait_for(lambda: bool(replay.rows))
        replay.slider.setValue(n - 1)
        wait_for(lambda: main.plot.replay is not None and main.day.currentData() == dates[1])
        before = main.plot.replay
        assert main.plot._time_span == 2 * n - 1
        replay._step()
        wait_for(lambda: main.busy)
        assert replay.slider.value() == n
        assert main.frame is frame1 and main.plot.replay is before
        assert not main.follow.isChecked()
        replay._step()
        assert replay.slider.value() == n

        allow_second_day.set()
        wait_for(lambda: main.frame is frame2 and not main.busy)
        assert main.slider.value() == 0 and replay.slider.value() == n
        assert main.plot.replay.days == dates[::-1]
        assert main.plot._time_span == 2 * n - 1
        assert main.plot.replay.values[14, 0] == pytest.approx(1.0)
        assert main.plot.replay.values[n, 0] == pytest.approx(2.25)
        catch_value = float(main.catch_strip._replay.values[n, 0])
        assert catch_value == pytest.approx(2.255), catch_value
        assert main.top.metric[0, 0] == pytest.approx(0.25)
        assert main.stocks.data_frame is frame1 and not main.stocks_view.isEnabled()
        assert main.sector_summary.text() == '前日参考 11-26 15:00'
        ticks, _, terrain, *_ = main.plot._get_slice()
        assert n - 1 in ticks and ticks[-1] == n
        assert terrain[0, -1] == pytest.approx(2.25)
        _, columns, _, _, _, bridges = main.plot._geometry()[9]
        assert bridges[ticks[columns + 1] == n].any()
        assert not main.plot.grab().isNull()
        for style in ('wave', 'flat'):
            main.style_box.setCurrentIndex(main.style_box.findData(style))
            assert not main.plot.grab().isNull()

        replay.slider.setValue(n + 10)
        wait_for(lambda: main.slider.value() == 10)
        assert main.stocks.data_frame is frame2 and main.stocks_view.isEnabled()
        assert main.plot._get_slice()[0][-1] == n + 10
        replay.continuous_btn.click()
        assert main.plot.replay is None and main.catch_strip._replay is None
        assert main.plot._get_slice()[0][-1] == 10
        replay.continuous_btn.click()
        assert main.plot.replay is not None
        replay.slider.setValue(n - 1)
        wait_for(lambda: main.frame is frame1)
        assert main.plot.replay.days == (dates[1],)
        wait_for(lambda: main._multiday_prefetched is not None and not main.busy)
        previous_requests = len(requests)
        main.refresh()
        assert not main.busy and len(requests) == previous_requests
        replay._step()
        assert main.frame is frame2 and main.slider.value() == 0
        assert len(requests) == previous_requests

        # 双向播放/暂停状态对齐同步
        replay.play.setChecked(True)
        assert main.play.isChecked() and main.play.text() == '暂停' and not main.animation.isActive()
        replay._step()
        assert main.play.isChecked() and main.play.text() == '暂停'
        main.play.setChecked(False)
        assert not replay.play.isChecked() and replay.play.text() == '播放'
        main.play.setChecked(True)
        assert replay.play.isChecked() and replay.play.text() == '暂停' and not main.animation.isActive()
        main.follow.setChecked(True)
        assert not replay.play.isChecked() and not main.play.isChecked()

        replay.close()
        assert main.plot.replay is None
    finally:
        allow_second_day.set()
        main.close()



def test_multiday_live_open_and_incremental_append(tmp_path):
    from types import SimpleNamespace
    from ats.fusion.market_tide import MINUTES
    from ats.ui.market_tide_multiday import MultiDayDialog

    app = _get_qapp()
    _, snap_hist, _ = _build_full_scale_snapshot(n_stocks=40, n_sectors=12, n_slots=15)
    snap_hist = dict(snap_hist, day="2026-11-26", latest=14)
    snap_live_1 = dict(snap_hist, day="2026-11-27", latest=2)
    snap_live_2 = dict(snap_hist, day="2026-11-27", latest=8)

    src_md = SimpleNamespace(root=str(tmp_path), path=None, include_industry=False, enable_tdx=False)
    md = MultiDayDialog(("2026-11-26",), src_md, "", "vwap_bias", config_storage_path=str(tmp_path / "ui.json"))
    linked = []
    md.position_selected.connect(lambda *a: linked.append(a))
    md.ingest_live_frame(snap_live_1)
    assert md.rows == [] and md.start_day.currentData() == '2026-11-26'
    assert md.start_day.findData('2026-11-27') >= 0

    # 1. 盘前已加载历史日 2026-11-26，游标停在历史日末尾
    md._loaded(([dict(
        day="2026-11-26",
        sectors=tuple(snap_hist["sectors"]),
        arrays={k: snap_hist[k].copy() for k in ("vwap_bias", "tide_level", "lift", "heat_smooth", "flow", "day_pct")},
        market={},
        latest=14,
        samples=15,
        stocks=40,
        total=40,
        roster="2026-11-25",
        error="",
    )], ""))
    assert len(md.rows) == 1 and md.slider.value() == 14

    # 2. 开盘后收到今日 2026-11-27 首帧：自动追加为最新交易日，游标自动跟随且不反向触发联动
    linked.clear()
    md.ingest_live_frame(snap_live_1)
    assert len(md.rows) == 2 and md.rows[-1]["day"] == "2026-11-27"
    assert md.slider.value() == len(MINUTES) + 2
    app.processEvents()
    assert not linked

    # 3. 盘中增量更新 latest=8：自动向前推进游标
    md.ingest_live_frame(snap_live_2)
    assert md.rows[-1]["latest"] == 8
    assert md.slider.value() == len(MINUTES) + 8

    # 4. 用户手动拖回历史回放时，新实盘帧到来仅更新数据，不强行拉走游标
    md.slider.setValue(3)
    snap_live_3 = dict(snap_hist, day="2026-11-27", latest=12)
    md.ingest_live_frame(snap_live_3)
    assert md.rows[-1]["latest"] == 12
    assert md.slider.value() == 3
    md.close()


def test_tide_toast_click_locates_tide_dialog_and_links_tdx(monkeypatch):
    from PyQt6.QtWidgets import QApplication
    from ats.alert_notifier import activate_and_locate_target_window
    from ats.ui.market_tide_dialog import MarketTideDialog

    app = QApplication.instance() or QApplication([])
    _, frame, _ = _build_full_scale_snapshot(n_stocks=60, n_sectors=12, n_slots=20)
    target_sid = 2
    target_idx = int(frame["groups"][target_sid][0])
    target_code = str(frame["codes"][target_idx]).zfill(6)
    target_name = str(frame["names"][target_idx])

    linked = []
    dialog = MarketTideDialog(source=None, link_stock_cb=lambda c, n="": linked.append((c, n)))
    dialog.day.addItem(frame["day"], frame["day"])
    dialog.frame = frame
    dialog.slider.setMaximum(frame["latest"])
    dialog._rebuild_sector_combo()
    dialog.show()
    app.processEvents()

    # 模拟点击“潮汐捕手”Toast弹窗时，路由到 MarketTideDialog 并触发 locate_stock_in_table
    class FakeMain:
        market_tide_dialog = dialog

    monkeypatch.setattr(app, "topLevelWidgets", lambda: [dialog])
    activate_and_locate_target_window(FakeMain(), target_code, reason="潮汐影子确认 | 卖一有量", source="潮汐捕手")
    app.processEvents()

    assert dialog.sector.currentData() == target_sid
    assert dialog._selected_stock_code == target_code
    assert linked == [(target_code, target_name)]
    dialog.close()


def test_market_tide_double_size_toggle_not_persisted(tmp_path):
    """验证 2x 双倍窗口大小切换、再次点击还原，以及双倍尺寸绝不持久化。"""
    app = _get_qapp()
    cfg_path = str(tmp_path / "tide_double_size.json")
    src = TideSource(root=tmp_path, include_industry=False)
    src.refresh = lambda *a, **kw: ((), None)

    dlg = MarketTideDialog(parent=None, source=src, config_storage_path=cfg_path)
    dlg.resize(980, 650)
    dlg.move(40, 40)
    dlg.show()
    app.processEvents()

    orig_w, orig_h = dlg.width(), dlg.height()
    dlg.double_size_btn.setChecked(True)
    app.processEvents()
    assert dlg._double_size_active is True
    assert dlg._is_dock_suppressed() is True
    assert dlg.width() > orig_w or dlg.height() > orig_h

    # 在双倍状态下保存布局与关闭，持久化文件仍只记录原始尺寸
    dlg._save_ui_layout()
    from ats.ui.styles import load_config_node
    saved = load_config_node("market_tide_ui_layout_v1", {}, config_path=cfg_path)
    assert saved["win_size"] == [orig_w, orig_h]

    # 再次点击返回原始大小
    dlg.double_size_btn.setChecked(False)
    app.processEvents()
    assert dlg._double_size_active is False
    assert (dlg.width(), dlg.height()) == (orig_w, orig_h)

    # 再次开启双倍后直接关闭，重开窗口仍为原始大小而非双倍大小
    dlg.double_size_btn.setChecked(True)
    app.processEvents()
    dlg.close()
    app.processEvents()

    saved_after_close = load_config_node("market_tide_ui_layout_v1", {}, config_path=cfg_path)
    assert saved_after_close["win_size"] == [orig_w, orig_h]

    dlg2 = MarketTideDialog(parent=None, source=src, config_storage_path=cfg_path)
    dlg2.show()
    app.processEvents()
    assert dlg2.double_size_btn.isChecked() is False
    assert (dlg2.width(), dlg2.height()) == (orig_w, orig_h)

    # 验证仅在潮汐图 TidePlot 上按 X 快捷键切换放大与还原，对话框级/非潮汐图不触发
    from PyQt6.QtGui import QKeyEvent
    from PyQt6.QtCore import QEvent
    ev_x_ignored = QKeyEvent(QEvent.Type.KeyPress, Qt.Key.Key_X, Qt.KeyboardModifier.NoModifier, "x")
    dlg2.keyPressEvent(ev_x_ignored)
    app.processEvents()
    assert dlg2.double_size_btn.isChecked() is False
    assert dlg2._double_size_active is False

    ev_x = QKeyEvent(QEvent.Type.KeyPress, Qt.Key.Key_X, Qt.KeyboardModifier.NoModifier, "x")
    dlg2.plot.keyPressEvent(ev_x)
    app.processEvents()
    assert dlg2.double_size_btn.isChecked() is True
    assert dlg2._double_size_active is True
    assert dlg2.width() > orig_w or dlg2.height() > orig_h

    ev_x2 = QKeyEvent(QEvent.Type.KeyPress, Qt.Key.Key_X, Qt.KeyboardModifier.NoModifier, "x")
    dlg2.plot.keyPressEvent(ev_x2)
    app.processEvents()
    assert dlg2.double_size_btn.isChecked() is False
    assert dlg2._double_size_active is False
    assert (dlg2.width(), dlg2.height()) == (orig_w, orig_h)
    dlg2.close()


def test_market_tide_play_and_multiday_suppress_magnetic_dock(tmp_path):
    """验证单日播放及多日潮汐回放期间停用磁吸，结束后恢复可磁吸。"""
    app = _get_qapp()
    cfg_path = str(tmp_path / "tide_dock_suppress.json")
    src = TideSource(root=tmp_path, include_industry=False)
    src.refresh = lambda *a, **kw: ((), None)

    dlg = MarketTideDialog(parent=None, source=src, config_storage_path=cfg_path)
    dlg.slider.setRange(0, 10)
    dlg.show()
    app.processEvents()

    # 模拟已贴边停靠展开态
    dlg.anchor_edge = "right"
    dlg.is_hidden_state = False
    dlg._sync_dock_suppression()
    assert dlg._is_dock_suppressed() is False
    assert dlg.hover_timer.isActive() is True

    # 1. 开始播放 -> 停用磁吸，hover_timer 与 snap_timer 停止且 detect_and_snap/check_hover 不生效
    dlg.play.setChecked(True)
    app.processEvents()
    assert dlg._is_dock_suppressed() is True
    assert dlg._dock_suppressed is True
    assert dlg.hover_timer.isActive() is False
    assert dlg.snap_timer.isActive() is False
    assert dlg._magnetic_dock.detect_and_snap() is None
    dlg._magnetic_dock.check_hover()
    assert dlg.is_hidden_state is False

    # 2. 播放结束 -> 恢复可以磁吸，hover_timer 自动恢复启动
    dlg.play.setChecked(False)
    app.processEvents()
    assert dlg._is_dock_suppressed() is False
    assert dlg._dock_suppressed is False
    assert dlg.hover_timer.isActive() is True

    # 3. 多日潮汐回放联动期间 -> 停用磁吸；退出多日联动后恢复可磁吸
    dlg._multiday_linked = True
    dlg._sync_dock_suppression()
    assert dlg._is_dock_suppressed() is True
    assert dlg.hover_timer.isActive() is False

    dlg._multiday_linked = False
    dlg._sync_dock_suppression()
    assert dlg._is_dock_suppressed() is False
    assert dlg.hover_timer.isActive() is True
    dlg.close()


def test_market_tide_baseline_tracks_only_focused_stock(tmp_path, monkeypatch):
    """验证存在多个重点/叠加股时，昨收参考线仅跟随当前点击选中的个股并切换。"""
    app = _get_qapp()
    _, frame, _ = _build_full_scale_snapshot(n_stocks=24, n_sectors=4, n_slots=20)
    c0, c1, c2 = frame["codes"][0], frame["codes"][1], frame["codes"][2]
    src = TideSource(root=tmp_path, include_industry=False)
    src.refresh = lambda *a, **kw: ((), None)

    dlg = MarketTideDialog(parent=None, source=src, config_storage_path=str(tmp_path / "tide_focus_base.json"))
    dlg.frame = frame
    dlg.slider.setMaximum(frame["latest"])
    dlg.slider.setValue(frame["latest"])
    dlg._rebuild_sector_combo()
    dlg._tide_favorite_codes = [c0, c1]
    dlg._preview_stock_code = c2
    dlg._selected_stock_code = c2
    dlg._sync_plot_overlays(frame)
    dlg._draw()
    dlg.show()
    app.processEvents()

    assert dlg.plot.focus_stock == 2
    called_baselines = []
    orig_fn = dlg.plot._stock_dual_baseline

    def _spy(stock_idx, ticks, columns=None):
        called_baselines.append(int(stock_idx))
        return orig_fn(stock_idx, ticks, columns)

    monkeypatch.setattr(dlg.plot, "_stock_dual_baseline", _spy)
    dlg.plot.grab()
    app.processEvents()
    assert set(called_baselines) == {2}

    # 切换选中个股 c1 -> focus_stock 与昨收参考线立即切换为 1
    called_baselines.clear()
    dlg._preview_stock_code = c1
    dlg._selected_stock_code = c1
    dlg._sync_plot_overlays(frame)
    assert dlg.plot.focus_stock == 1
    dlg.plot.grab()
    app.processEvents()
    assert set(called_baselines) == {1}
    dlg.close()


def test_flat_and_3d_opening_gap_with_multiday_ref_not_black_screen(tmp_path):
    """回归：多日回放联动/前日参考(ref_time非空)且当日开盘缺样(09:33)时，板块平面不黑屏且3D分桶不塌缩。"""
    from types import SimpleNamespace
    from ats.fusion.market_tide import MINUTES, TideSource
    from ats.ui.market_tide_dialog import MarketTideDialog
    from ats.ui.market_tide_multiday import ReplayTerrain

    app = _get_qapp()
    _, snap_prev, _ = _build_full_scale_snapshot(n_stocks=48, n_sectors=12, n_slots=242)
    snap_prev = dict(snap_prev, day="2026-11-27", latest=241)

    # 构造次日 2026-11-30：09:30..09:35 全部缺样 (market_valid[0:6] == 0)，模拟 09:33 回放开盘无数据期
    snap_cur = {
        k: (v.copy() if isinstance(v, np.ndarray) else v)
        for k, v in snap_prev.items()
    }
    snap_cur["day"] = "2026-11-30"
    snap_cur["version"] = snap_prev.get("version", 1) + 1
    for key in ("vwap_bias", "tide_level", "day_pct", "lift", "heat", "heat_smooth", "cum_heat", "flow", "breadth"):
        if snap_cur.get(key) is not None:
            snap_cur[key][:6, :] = np.nan
    snap_cur["market_valid"][:6] = 0

    n_min = len(MINUTES)
    n_sec = len(snap_prev["sectors"])
    terrain_vals = np.full((2 * n_min, n_sec), np.nan, dtype=np.float32)
    terrain_vals[:n_min, :] = snap_prev["tide_level"][:n_min, :]
    terrain_vals[n_min:n_min + n_min, :] = snap_cur["tide_level"][:n_min, :]
    terrain_vals.setflags(write=False)
    terrain = ReplayTerrain(
        days=("2026-11-27", "2026-11-30"),
        timeline=("2026-11-27", "2026-11-30"),
        values=terrain_vals,
        stock_rows=(None,),
        live_overlay=False,
        basis_ticks=np.full(n_sec, n_min - 1, dtype=int),
        reference_ticks=np.full(n_sec, n_min - 1, dtype=int),
        sources=("历史分钟缓存", "历史分钟缓存"),
    )

    src = TideSource(root=tmp_path, include_industry=False)
    src.refresh = lambda *a, **kw: ((), None)
    dlg = MarketTideDialog(parent=None, source=src, config_storage_path=str(tmp_path / "tide_flat_gap.json"))
    try:
        # 1. 先停留在前一日末尾，形成 self.top.rows（前日参考行）
        dlg.frame = snap_prev
        dlg._rebuild_sector_combo()
        dlg.slider.setMaximum(241)
        dlg.slider.setValue(241)
        idx_tide = dlg.metric_box.findData("tide_level")
        if idx_tide >= 0:
            dlg.metric_box.setCurrentIndex(idx_tide)
        idx_flat = dlg.style_box.findData("flat")
        assert idx_flat >= 0
        dlg.style_box.setCurrentIndex(idx_flat)
        dlg._draw()
        prev_rows_count = len(dlg.top.rows)
        assert prev_rows_count >= 2
        assert len(dlg.plot.flat_sector_ids) == prev_rows_count

        # 2. 切到次日 09:33 (slot=3, opening_gap) 且开启多日回放联动 (replay 非空 -> water 为 None, ref_time 非空)
        dlg._multiday_dialog = SimpleNamespace(terrain=lambda _f, _m: terrain)
        dlg._multiday_linked = True
        dlg.frame = snap_cur
        dlg.slider.setValue(3)
        dlg._draw()
        dlg.show()
        app.processEvents()

        assert dlg._sector_replay_status.isVisible()
        assert len(dlg.plot.flat_sector_ids) == prev_rows_count
        # 验证 _paint_flat 真正绘制出了曲线与标签而非全黑屏
        pm = dlg.plot.grab()
        img = pm.toImage()
        arr = np.frombuffer(img.constBits().asarray(img.sizeInBytes()), dtype=np.uint8).reshape(img.height(), img.width(), 4)
        # 统计非背景像素（背景 #071018 -> R=7, G=16, B=24）
        non_bg = np.count_nonzero((arr[:, :, 2] > 35) | (arr[:, :, 1] > 35) | (arr[:, :, 0] > 45))
        assert non_bg > 500

        # 3. 无 self.top.rows 时的冷切 opening_gap 也必须从 terrain 回退填充 flat_sector_ids
        dlg.top.rows = []
        dlg._last_sector_sig = None
        dlg._draw()
        assert len(dlg.plot.flat_sector_ids) >= prev_rows_count

        # 4. 3D 模式在 opening_gap 时 _get_slice 按前日最近有效观测维持强弱分层（不塌缩）
        idx_surf = dlg.style_box.findData("surface")
        dlg.style_box.setCurrentIndex(idx_surf)
        dlg._draw()
        ticks, lane_sids, *_ = dlg.plot._get_slice()
        assert len(ticks) >= 2 and len(lane_sids) >= 2
        prev_last = terrain_vals[n_min - 1, lane_sids]
        assert prev_last[-1] >= prev_last[0]
    finally:
        dlg._multiday_dialog = None
        dlg._multiday_linked = False
        dlg.close()


def test_flat_stock_overlay_float_resize_double_zoom_and_persist(tmp_path):
    """验证平面模式独立个股悬浮窗：可拖拽移动、调整宽高、双击变大/还原、折叠，并自动持久化恢复。"""
    from ats.fusion.market_tide import TideSource

    app = _get_qapp()
    _, frame, _ = _build_full_scale_snapshot(n_stocks=30, n_sectors=8, n_slots=25)
    frame["day_pct_stock"] = frame["day_pct_stock"].copy()
    frame["day_pct_stock"][:, 0] = np.linspace(0.2, 4.5, frame["day_pct_stock"].shape[0])
    frame["day_pct_stock"][:, 1] = np.linspace(-0.5, 2.1, frame["day_pct_stock"].shape[0])
    cfg_path = str(tmp_path / "flat_stock_overlay_persist.json")

    src = TideSource(root=tmp_path, include_industry=False)
    src.refresh = lambda *a, **kw: ((), None)
    dlg = MarketTideDialog(parent=None, source=src, config_storage_path=cfg_path)
    try:
        dlg.resize(1200, 760)
        dlg.frame = frame
        dlg._rebuild_sector_combo()
        dlg.slider.setMaximum(frame["latest"])
        dlg.slider.setValue(frame["latest"])
        dlg.style_box.setCurrentIndex(dlg.style_box.findData("flat"))
        dlg._overlay_stock_codes = [frame["codes"][0], frame["codes"][1]]
        dlg.show()
        app.processEvents()
        dlg._draw(force_tables=True)
        app.processEvents()

        ov = dlg.plot.flat_stock_overlay
        assert ov.isVisible()

        # 0. 悬停曲线区与离开窗口，验证 Tooltip 与十字准线不抛 NameError
        if ov._chart_rect is not None:
            QTest.mouseMove(ov, pos=ov._chart_rect.center().toPoint())
            app.processEvents()
            QTest.mouseMove(ov, pos=QPoint(ov.width() // 2, 12))
            app.processEvents()
            ov.leaveEvent(None)

        # 1. 拖动标题栏改变放置位置
        hdr_pt = QPoint(ov.width() // 2, 12)
        QTest.mousePress(ov, Qt.MouseButton.LeftButton, pos=hdr_pt)
        QTest.mouseMove(ov, pos=QPoint(ov.width() // 2 - 80, 52))
        QTest.mouseRelease(ov, Qt.MouseButton.LeftButton, pos=QPoint(ov.width() // 2 - 80, 52))
        app.processEvents()
        moved_pos = (ov.x(), ov.y())

        # 2. 拖拽右下角调整宽度和高度
        old_w, old_h = ov.width(), ov.height()
        br_pt = QPoint(ov.width() - 3, ov.height() - 3)
        QTest.mousePress(ov, Qt.MouseButton.LeftButton, pos=br_pt)
        QTest.mouseMove(ov, pos=QPoint(ov.width() + 77, ov.height() + 57))
        QTest.mouseRelease(ov, Qt.MouseButton.LeftButton, pos=QPoint(ov.width() + 77, ov.height() + 57))
        app.processEvents()
        assert ov.width() > old_w and ov.height() > old_h
        resized = (ov.width(), ov.height())

        # 3. 双击标题栏变大，再双击精准还原
        QTest.mouseDClick(ov, Qt.MouseButton.LeftButton, pos=QPoint(40, 12))
        app.processEvents()
        assert ov._zoomed is True
        assert ov.width() > resized[0] and ov.height() > resized[1]

        QTest.mouseDClick(ov, Qt.MouseButton.LeftButton, pos=QPoint(40, 12))
        app.processEvents()
        assert ov._zoomed is False
        assert (ov.width(), ov.height()) == resized
        assert (ov.x(), ov.y()) == moved_pos

        # 4. 折叠状态与关闭持久化
        ov.set_collapsed(True, emit_sig=True)
        assert ov._collapsed is True and ov.height() == ov.COLLAPSED_H
        ov.set_collapsed(False, emit_sig=True)
        assert ov._collapsed is False and ov.height() == resized[1]
        dlg._save_ui_layout()
    finally:
        dlg.close()

    # 5. 重开窗口自动恢复位置与宽高
    dlg2 = MarketTideDialog(parent=None, source=src, config_storage_path=cfg_path)
    try:
        dlg2.resize(1200, 760)
        dlg2.frame = frame
        dlg2._rebuild_sector_combo()
        dlg2.slider.setMaximum(frame["latest"])
        dlg2.slider.setValue(frame["latest"])
        dlg2._overlay_stock_codes = [frame["codes"][0], frame["codes"][1]]
        dlg2.show()
        app.processEvents()
        dlg2._draw(force_tables=True)
        app.processEvents()
        ov2 = dlg2.plot.flat_stock_overlay
        assert ov2.isVisible()
        assert (ov2.x(), ov2.y()) == moved_pos
        assert (ov2.width(), ov2.height()) == resized
        assert ov2._collapsed is False
    finally:
        dlg2.close()


def test_flat_mode_selected_and_highlighted_distinct_colors():
    """回归：板块平面模式下全部板块同向红/绿时，点选与高亮板块必须有鲜明区分色且置顶渲染。"""
    from ats.ui.market_tide_dialog import FLAT_HIGHLIGHT_COLORS, FLAT_SELECTED_COLOR

    app = _get_qapp()
    _, frame, _ = _build_full_scale_snapshot(n_stocks=200, n_sectors=50, n_slots=20)
    sectors = len(frame['sectors'])
    frame['vwap_bias'] = frame['vwap_bias'].copy()
    frame['day_pct'] = frame['day_pct'].copy()
    # 全部板块均为上涨（模拟普涨日同色场景）
    for sid in range(sectors):
        frame['vwap_bias'][:20, sid] = np.linspace(0.2, 2.0 + sid * 0.05, 20)
        frame['day_pct'][:20, sid] = 2.0 + sid * 0.05

    plot = TidePlot()
    try:
        plot.resize(1100, 800)
        plot.flat_sector_ids = list(range(sectors))
        plot.show_frame(frame, 19, 5, render_style='flat', highlighted_sectors=[1, 2])
        plot.show()
        app.processEvents()
        plot.repaint()

        path_by_sid = {p['index']: p for p in plot._hover_paths if p['kind'] == 'sector'}
        assert 5 in path_by_sid
        assert path_by_sid[5]['color'] == FLAT_SELECTED_COLOR
        assert path_by_sid[1]['color'] == FLAT_HIGHLIGHT_COLORS[0]
        assert path_by_sid[2]['color'] == FLAT_HIGHLIGHT_COLORS[1]
        assert path_by_sid[0]['color'] == '#ff665e'
        # 点选板块最后入栈（置顶）
        sector_order = [p['index'] for p in plot._hover_paths if p['kind'] == 'sector']
        assert sector_order[-1] == 5

        # 像素验证：选中板块标签边框呈亮金色，与普通上涨红明显区分
        tile_by_sid = {sid: rect for rect, sid in plot._flat_tiles}
        img = plot.grab().toImage()
        sel_rect = tile_by_sid[5]
        norm_rect = tile_by_sid[0]
        sel_px = img.pixelColor(int(sel_rect.center().x()), int(sel_rect.top()))
        norm_px = img.pixelColor(int(norm_rect.center().x()), int(norm_rect.top()))
        assert sel_px.red() > 200 and sel_px.green() > 170 and sel_px.blue() < 80
        assert norm_px != sel_px

        # 验证从 surface 切到 flat 时自动翻页使靠后的选中板块可见
        plot.show_frame(frame, 19, sectors - 1, render_style='surface', highlighted_sectors=[1, 2])
        plot.show_frame(frame, 19, sectors - 1, render_style='flat', highlighted_sectors=[1, 2])
        plot.repaint()
        assert (sectors - 1) in {sid for _, sid in plot._flat_tiles}
    finally:
        plot.close()


def test_stock_catch_auto_follow_ats_restart_and_manual_close(tmp_path, monkeypatch):
    """回归：潮汐个股捕手未手动关闭时跟随 ATS 自动重启恢复（展开/磁吸双态），手动关闭后不再误复活。"""
    import os
    from PyQt6.QtCore import QCoreApplication, QEvent, QThreadPool, QTimer
    from PyQt6.QtWidgets import QMainWindow
    import ats.performance
    from ats.ui import market_tide_dialog as tide_module
    from ats.ui import market_tide_stock_catch as catch_module
    from ats.ui.main_window import ATSMainWindow
    from tk_gui_modules import magnetic_dock

    app = _get_qapp()
    prev_exiting = app.property('is_app_exiting')
    prev_env = os.environ.get('ATS_IS_CLOSING')
    monkeypatch.delenv('ATS_IS_CLOSING', raising=False)
    app.setProperty('is_app_exiting', False)

    registry = magnetic_dock.CrossProcessDockRegistry('')
    monkeypatch.setattr(magnetic_dock, '_GLOBAL_MANAGER', magnetic_dock.MagneticDockManager(registry))
    monkeypatch.setattr(ats.performance, 'ENABLED', False)

    config_path = str(tmp_path / 'ui.json')
    saved_layout = {
        'market_tide_ui_layout_v1': {
            'window_rect': [20, 20, 960, 640],
            'anchor_edge': 'top',
            'is_hidden_state': True,
            'render_style': 'flat',
        }
    }
    real_load = catch_module.load_config_node
    real_save_nodes = tide_module._save_cfg_nodes

    def _load_stub(key, default, **kw):
        if key in saved_layout:
            return dict(saved_layout[key])
        return real_load(key, default, **kw)

    def _save_nodes_stub(nodes, **kw):
        for k, v in nodes.items():
            if k.startswith('market_tide_ui_layout') or k.startswith('market_tide_view_presets'):
                saved_layout[k] = dict(v)
        return real_save_nodes(nodes, **kw)

    monkeypatch.setattr(tide_module, '_load_cfg_node', _load_stub)
    monkeypatch.setattr(tide_module, '_save_cfg_nodes', _save_nodes_stub)

    _, frame, _ = _build_full_scale_snapshot(n_stocks=40, n_sectors=20, n_slots=16)
    source = TideSource(root=tmp_path, include_industry=False)
    source.refresh = lambda *a, **kw: (('2026-11-26',), frame)
    original_tide = tide_module.MarketTideDialog

    def factory(**kwargs):
        return original_tide(source=source, config_storage_path=config_path, **kwargs)

    monkeypatch.setattr(tide_module, 'MarketTideDialog', factory)

    class _StartupHost(ATSMainWindow):
        def __init__(self):
            QMainWindow.__init__(self)
            self._is_closing = self._is_exiting = False
            self._ipo_detector_enabled = False
            self.current_df = None
            self._market_ui_revision = 0
            self.market_tide_dialog = None

        def link_stock(self, *args):
            pass

        def on_stock_clicked(self, *args):
            pass

        def _apply_unified_layout_on_ready(self):
            pass

        def _restore_tdx_watchlist_on_startup(self):
            pass

        def closeEvent(self, event):
            event.accept()

    def _simulate_ats_exit(host):
        host._is_closing = True
        host._is_exiting = True
        tide_win = host.market_tide_dialog
        catch_win = getattr(tide_win, '_stock_catch_window', None) if tide_win else None
        if tide_win is not None:
            tide_win._closing_with_ats = True
            if catch_win is not None:
                catch_win._closing_with_ats = True
                if catch_win.is_open_for_restore():
                    catch_win.save(visible=True)
        # 模拟 ATSMainWindow.closeEvent Step 3: topLevelWidgets 先 close 个股捕手，再 close 潮汐主窗
        if catch_win is not None:
            catch_win.close()
        if tide_win is not None:
            tide_win.close()
        QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete.value)
        app.processEvents()
        host.close()

    def _start_host():
        host = _StartupHost()
        scheduled = []
        with monkeypatch.context() as ctx:
            ctx.setattr(QTimer, 'singleShot', lambda delay, cb: scheduled.append((delay, cb)))
            host.show()
        restore = next(cb for delay, cb in scheduled if delay == 1900)
        restore()
        QThreadPool.globalInstance().waitForDone(3000)
        app.processEvents()
        return host

    try:
        # 场景 A：潮汐磁吸停靠 + 个股捕手展开（切到⚡超跌反攻），ATS 退出后重启应自动恢复
        host_a = _start_host()
        dlg_a = host_a.market_tide_dialog
        assert dlg_a is not None and dlg_a.is_hidden_state
        dlg_a._open_stock_catch(activate=True)
        catch_a = dlg_a._stock_catch_window
        catch_a.exhaustion_sprint_button.setChecked(True)
        catch_a.move(140, 180)
        catch_a.resize(860, 340)
        app.processEvents()
        assert catch_a.isVisible() and catch_a.exhaustion_sprint_button.isChecked()
        _simulate_ats_exit(host_a)

        cfg_a = catch_module.load_config_node(catch_module._CONFIG_NODE, {}, config_path=config_path)
        assert cfg_a.get('visible') is True
        assert cfg_a.get('exhaustion_sprint') is True

        host_a2 = _start_host()
        dlg_a2 = host_a2.market_tide_dialog
        catch_a2 = dlg_a2._stock_catch_window
        assert catch_a2 is not None and catch_a2.isVisible()
        assert catch_a2.exhaustion_sprint_button.isChecked()
        assert catch_a2._opp_live_timer.isActive()
        assert dlg_a2.frame is frame

        # 场景 B：个股捕手磁吸收起，ATS 退出后重启应恢复磁吸把手且刷新数据帧
        catch_a2.anchor_edge = 'right'
        catch_a2.normal_geometry = catch_a2.geometry()
        assert catch_a2.hide_to_edge()
        app.processEvents()
        assert catch_a2.is_hidden_state and not catch_a2.isVisible()
        _simulate_ats_exit(host_a2)

        cfg_b = catch_module.load_config_node(catch_module._CONFIG_NODE, {}, config_path=config_path)
        assert cfg_b.get('visible') is True
        assert cfg_b.get('is_hidden_state') is True
        assert cfg_b.get('anchor_edge') == 'right'

        host_b = _start_host()
        dlg_b = host_b.market_tide_dialog
        catch_b = dlg_b._stock_catch_window
        assert catch_b is not None and catch_b.is_hidden_state and not catch_b.isVisible()
        assert catch_b._magnetic_dock.handle is not None and catch_b._magnetic_dock.handle.isVisible()
        assert dlg_b.frame is frame

        # 场景 C：ATS 正常运行期间手动关闭个股捕手，再退出 ATS 后重启不应再自动拉起
        catch_b.show_normal_position()
        app.processEvents()
        assert catch_b.isVisible()
        catch_b.close()
        app.processEvents()
        cfg_c = catch_module.load_config_node(catch_module._CONFIG_NODE, {}, config_path=config_path)
        assert cfg_c.get('visible') is False
        _simulate_ats_exit(host_b)

        host_c = _start_host()
        dlg_c = host_c.market_tide_dialog
        assert dlg_c._stock_catch_window is None
        _simulate_ats_exit(host_c)

        # 场景 D：潮汐普通展开态 + 个股捕手展开（📈主升结构），ATS 退出后重启走 showEvent 自动恢复
        saved_layout['market_tide_ui_layout_v1']['is_hidden_state'] = False
        host_d = _start_host()
        dlg_d = host_d.market_tide_dialog
        assert dlg_d.isVisible() and not dlg_d.is_hidden_state
        dlg_d._open_stock_catch(activate=True)
        catch_d = dlg_d._stock_catch_window
        catch_d.main_uptrend_button.setChecked(True)
        app.processEvents()
        _simulate_ats_exit(host_d)

        host_d2 = _start_host()
        dlg_d2 = host_d2.market_tide_dialog
        catch_d2 = dlg_d2._stock_catch_window
        assert dlg_d2.isVisible() and catch_d2 is not None and catch_d2.isVisible()
        assert catch_d2.main_uptrend_button.isChecked()
        assert catch_d2._opp_live_timer.isActive()
        _simulate_ats_exit(host_d2)
    finally:
        app.setProperty('is_app_exiting', prev_exiting)
        if prev_env is None:
            os.environ.pop('ATS_IS_CLOSING', None)
        else:
            os.environ['ATS_IS_CLOSING'] = prev_env

