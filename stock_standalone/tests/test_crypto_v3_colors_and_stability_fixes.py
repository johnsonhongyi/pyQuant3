# -*- coding: utf-8 -*-
"""
tests/test_crypto_v3_colors_and_stability_fixes.py
--------------------------------------------------
隔离测试：
1. 加密潮汐 V3 主看板与跟单视图全面对齐 ATS / A 股红涨绿跌配色；
2. linkage_service 导入阶段不劫持 faulthandler，子进程入口受 is_enabled() 保护；
3. run_ats.py 支持 ATS_DISABLE_FAULTHANDLER 开关并保留 crash.log 重定向；
4. magnetic_dock.py 磁吸把手在左键拖拽态抑制悬停展开，单击通过 singleShot(0) 异步脱离同步输入栈。
"""

from __future__ import annotations

import faulthandler
import importlib
import os
from pathlib import Path
from types import SimpleNamespace


def test_crypto_v3_ashare_red_up_green_down_colors(tmp_path: Path):
    """验证加密潮汐 V3 主看板与跟单视图全面对齐 ATS / A 股红涨绿跌配色。"""
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PyQt6.QtWidgets import QApplication
    from crypto_tide_v3.config import CryptoEngineConfig
    from crypto_tide_v3.ui.main_dialog import CryptoTideV3Dialog
    from crypto_tide_v3.ui.follow_strategy_view import CryptoV3FollowStrategyDialog

    app = QApplication.instance() or QApplication([])
    cfg = CryptoEngineConfig(symbols=["BTCUSDT", "ETHUSDT", "SOLUSDT"], pinned_symbols=[])

    pos_win = SimpleNamespace(
        symbol="BTCUSDT", qty=1.0, entry_price=50000.0, unrealized_pnl_pct=2.5, shield_active=False
    )
    trade_buy = SimpleNamespace(
        symbol="BTCUSDT",
        to_dict=lambda: {"ts_sec": 100, "time_str": "2026-12-28 10:00:00", "symbol": "BTCUSDT", "side": "BUY", "rule_id": "K1", "price": 50000.0, "pnl_pct": 0.0, "pnl_usd": 0.0, "reason": "buy"},
    )
    trade_sell_win = SimpleNamespace(
        symbol="BTCUSDT",
        to_dict=lambda: {"ts_sec": 200, "time_str": "2026-12-28 11:00:00", "symbol": "BTCUSDT", "side": "SELL", "rule_id": "TP1", "price": 51000.0, "pnl_pct": 2.0, "pnl_usd": 1000.0, "reason": "win"},
    )
    trade_sell_loss = SimpleNamespace(
        symbol="BTCUSDT",
        to_dict=lambda: {"ts_sec": 300, "time_str": "2026-12-28 12:00:00", "symbol": "BTCUSDT", "side": "SELL", "rule_id": "SL", "price": 49000.0, "pnl_pct": -2.0, "pnl_usd": -1000.0, "reason": "loss"},
    )

    st_btc = SimpleNamespace(
        symbol="BTCUSDT", price=51000.0, day_pct=3.2, kinetic_label="上攻", compact_sector="主流",
        compact_fs=80.0, triggered_variants=["V3"], imp_amp_pct=2.0, plat_amp_pct=1.0,
        vol_shrink_ratio=0.7, red_circle_ok=True, yellow_wake_flag=True, trigger_break_px=50500.0,
        stop_px=49500.0, tp1_px=52000.0, horse_race_score=85.0, rank_dp_pct=90.0, rank_vb_pct=88.0,
        delta_rank_vb_30m=5.0, water_conc=1.2, water_share_bps=300.0,
        audit_gates=[{"gate": "G1", "ok": True, "value": "1"}, {"gate": "G2", "ok": False, "value": "0"}],
    )

    snap = {
        "frame_meta": {"wave_label": "缩量退潮", "mkt_water_vr": 0.9, "mkt_up_ratio": 40.0, "tz_label": "UTC+8", "local_hhmm_str": "20:00"},
        "diagnostics": {"equity": 99380.0, "total_return_pct": -0.62, "cash": 99380.0, "open_positions": 2, "total_fees": 10.0, "win_rate_pct": 50.0, "profit_factor": 1.0, "closed_trades": 2, "avg_pnl_pct": 0.0, "max_drawdown_pct": -1.0},
        "storage": {"codec": "ctv4+zstd", "total_disk_kb": 500.0, "last_compression_ratio": 10.0},
        "network": {"last_source": "binance_data", "last_route": "direct", "last_latency_ms": 100.0},
        "status_text": "ok",
        "config": {"pinned_symbols": []},
        "radar_rows": [
            {"symbol": "BTCUSDT", "name": "比特币", "price_text": "51000", "day_pct": 3.2, "pct_24h": 4.1, "vwap_bias_pct": 0.8, "kinetic_label": "强", "compact_sector": "主流", "compact_fs": 80, "horse_race_score": 85.0, "rank_vb_pct": 88.0, "water_conc": 1.2, "triggered_variants": []},
            {"symbol": "ETHUSDT", "name": "以太坊", "price_text": "1500", "day_pct": -4.5, "pct_24h": -5.0, "vwap_bias_pct": -1.2, "kinetic_label": "弱", "compact_sector": "L1", "compact_fs": 30, "horse_race_score": 10.0, "rank_vb_pct": 20.0, "water_conc": 0.8, "triggered_variants": []},
            {"symbol": "SOLUSDT", "name": "索拉纳", "price_text": "50", "day_pct": 0.0, "pct_24h": 0.0, "vwap_bias_pct": 0.0, "kinetic_label": "平", "compact_sector": "L1", "compact_fs": 50, "horse_race_score": 50.0, "rank_vb_pct": 50.0, "water_conc": 1.0, "triggered_variants": []},
        ],
        "positions": [
            {"symbol": "BTCUSDT", "qty": 1.0, "entry_price": 50000.0, "last_price": 51000.0, "unrealized_pnl_pct": 2.0, "stop_price": 49000.0, "tp1_price": 52000.0, "entry_pattern": "K1", "shield_active": False},
            {"symbol": "ETHUSDT", "qty": 2.0, "entry_price": 1600.0, "last_price": 1500.0, "unrealized_pnl_pct": -6.25, "stop_price": 1450.0, "tp1_price": 1700.0, "entry_pattern": "K1", "shield_active": False},
        ],
        "trades": [trade_sell_loss.to_dict(), trade_sell_win.to_dict(), trade_buy.to_dict()],
        "replay": {"results": [
            {"variant": "v3_a", "closed_trades": 3, "win_rate_pct": 66.7, "profit_factor": 2.1, "total_return_pct": 4.5, "avg_pnl_pct": 1.5, "max_drawdown_pct": -1.2},
            {"variant": "v3_b", "closed_trades": 3, "win_rate_pct": 33.3, "profit_factor": 0.5, "total_return_pct": -3.2, "avg_pnl_pct": -1.1, "max_drawdown_pct": -4.0},
        ]},
    }

    intraday_payload = {
        "symbol": "BTCUSDT", "name": "比特币", "period_mode": "3d", "chart_mode": "intraday",
        "prices": [100.0, 102.0, 99.0, 103.0],
        "vwaps": [100.0, 100.5, 100.2, 101.0],
        "v3_curve": [100.0, 100.5, 100.2, 101.0],
        "v5_curve": [100.0, 100.5, 100.2, 101.0],
        "v20_curve": [100.0, 100.5, 100.2, 101.0],
        "volumes": [10.0, 20.0, 15.0, 25.0],
        "obvs": [0.0, 20.0, 5.0, 30.0],
        "maobvs": [0.0, 10.0, 8.0, 15.0],
        "dates": ["2026-12-28"] * 4, "hhmms": ["10:00", "10:01", "10:02", "10:03"],
        "day_boxes": [(0, 3, "2026-12-28", 103.0, 99.0)],
        "chart_signals": [
            {"idx": 1, "price": 102.0, "kind": "BUY_SIG", "label": "买"},
            {"idx": 2, "price": 99.0, "kind": "SELL_S2", "label": "卖"},
        ],
    }
    kline_payload = {
        "symbol": "BTCUSDT", "name": "比特币", "period_mode": "day", "chart_mode": "kline",
        "prices": [100.0, 102.0, 99.0],
        "bars": [
            {"date": "2026-12-26", "open": 99.0, "high": 101.0, "low": 98.0, "close": 100.0, "volume": 10.0},
            {"date": "2026-12-27", "open": 100.0, "high": 103.0, "low": 99.5, "close": 102.0, "volume": 20.0},
            {"date": "2026-12-28", "open": 102.0, "high": 102.5, "low": 98.5, "close": 99.0, "volume": 15.0},
        ],
        "ma5": [100.0, 101.0, 100.3], "ma10": [100.0, 101.0, 100.3],
        "ma20": [100.0, 101.0, 100.3], "ma60": [100.0, 101.0, 100.3],
        "obvs": [0.0, 20.0, 5.0], "maobvs": [0.0, 10.0, 8.0],
        "chart_signals": [],
    }
    cur_payload = {"val": intraday_payload}

    class _StubService:
        def __init__(self):
            self.cfg = cfg
            self.engine = SimpleNamespace(last_frame=SimpleNamespace(symbol_states={"BTCUSDT": st_btc}, wave_label="缩量退潮", mkt_water_vr=0.9))
            self.trader = SimpleNamespace(positions={"BTCUSDT": pos_win}, trades=[trade_buy, trade_sell_win, trade_sell_loss])
        def is_running(self): return False
        def start(self): pass
        def stop(self, **kw): pass
        def request_backfill(self): pass
        def request_compress(self): pass
        def flush_now(self, **kw): pass
        def get_ui_snapshot(self): return snap
        def ensure_symbol_period_async(self, sym, mode, on_ready=None): pass
        def get_chart_payload(self, sym, mode): return cur_payload["val"]

    svc = _StubService()
    dlg = CryptoTideV3Dialog(service=svc, auto_start_service=False, layout_path=tmp_path / "color_layout.json")
    try:
        assert "#00e676" in dlg.card_account["value"].styleSheet().lower()
        snap["diagnostics"]["total_return_pct"] = 1.85
        dlg._refresh_ui()
        assert "#ff5252" in dlg.card_account["value"].styleSheet().lower()

        by_sym = {dlg.tbl_radar.item(r, 0).text(): r for r in range(dlg.tbl_radar.rowCount())}
        for c in (3, 4, 5):
            assert dlg.tbl_radar.item(by_sym["BTCUSDT"], c).foreground().color().name().lower() == "#ff5252"
            assert dlg.tbl_radar.item(by_sym["ETHUSDT"], c).foreground().color().name().lower() == "#00e676"
            assert dlg.tbl_radar.item(by_sym["SOLUSDT"], c).foreground().color().name().lower() == "#cbd5e1"

        pos_sym = {dlg.tbl_pos.item(r, 0).text(): r for r in range(dlg.tbl_pos.rowCount())}
        assert dlg.tbl_pos.item(pos_sym["BTCUSDT"], 4).foreground().color().name().lower() == "#ff5252"
        assert dlg.tbl_pos.item(pos_sym["ETHUSDT"], 4).foreground().color().name().lower() == "#00e676"

        tr_by_rule = {dlg.tbl_trades.item(r, 3).text(): r for r in range(dlg.tbl_trades.rowCount())}
        assert dlg.tbl_trades.item(tr_by_rule["K1"], 2).foreground().color().name().lower() == "#ff5252"
        assert dlg.tbl_trades.item(tr_by_rule["TP1"], 2).foreground().color().name().lower() == "#00e676"
        assert dlg.tbl_trades.item(tr_by_rule["TP1"], 5).foreground().color().name().lower() == "#ff5252"
        assert dlg.tbl_trades.item(tr_by_rule["TP1"], 6).foreground().color().name().lower() == "#ff5252"
        assert dlg.tbl_trades.item(tr_by_rule["SL"], 5).foreground().color().name().lower() == "#00e676"
        assert dlg.tbl_trades.item(tr_by_rule["SL"], 6).foreground().color().name().lower() == "#00e676"

        assert dlg.tbl_replay.item(0, 4).foreground().color().name().lower() == "#ff5252"
        assert dlg.tbl_replay.item(0, 5).foreground().color().name().lower() == "#ff5252"
        assert dlg.tbl_replay.item(1, 4).foreground().color().name().lower() == "#00e676"
        assert dlg.tbl_replay.item(1, 5).foreground().color().name().lower() == "#00e676"
    finally:
        dlg.deleteLater()

    fdlg = CryptoV3FollowStrategyDialog(svc, symbol="BTCUSDT")
    try:
        assert "#ff5252" in fdlg.lbl_pos.styleSheet().lower()
        pos_win.unrealized_pnl_pct = -1.5
        fdlg.refresh_view()
        assert "#00e676" in fdlg.lbl_pos.styleSheet().lower()

        f_by_rule = {fdlg.tbl_trades.item(r, 2).text(): r for r in range(fdlg.tbl_trades.rowCount())}
        assert fdlg.tbl_trades.item(f_by_rule["K1"], 1).foreground().color().name().lower() == "#ff5252"
        assert fdlg.tbl_trades.item(f_by_rule["TP1"], 1).foreground().color().name().lower() == "#00e676"
        assert fdlg.tbl_trades.item(f_by_rule["TP1"], 4).foreground().color().name().lower() == "#ff5252"
        assert fdlg.tbl_trades.item(f_by_rule["SL"], 4).foreground().color().name().lower() == "#00e676"

        assert fdlg.tbl_gates.item(0, 1).foreground().color().name().lower() == "#00e676"
        assert fdlg.tbl_gates.item(1, 1).foreground().color().name().lower() == "#f87171"

        fdlg.chart.resize(640, 420)
        assert not fdlg.chart.grab().isNull()
        cur_payload["val"] = kline_payload
        fdlg.refresh_view()
        assert not fdlg.chart.grab().isNull()
    finally:
        fdlg.deleteLater()
        app.processEvents()


def test_linkage_service_import_does_not_hijack_faulthandler(monkeypatch):
    """导入/reload linkage_service 不得在模块顶层覆盖主进程 faulthandler 配置。"""
    import linkage_service

    enable_calls = []
    monkeypatch.setattr(faulthandler, "enable", lambda *a, **kw: enable_calls.append((a, kw)))
    importlib.reload(linkage_service)
    assert enable_calls == []

    # _start_linkage_worker 内仅在 faulthandler.is_enabled() 为 False 时才启用
    monkeypatch.setattr(faulthandler, "is_enabled", lambda: True)
    monkeypatch.setattr(linkage_service, "LinkageService", lambda q, v: SimpleNamespace(run=lambda: None))
    linkage_service._start_linkage_worker(None, None)
    assert enable_calls == []

    monkeypatch.setattr(faulthandler, "is_enabled", lambda: False)
    linkage_service._start_linkage_worker(None, None)
    assert len(enable_calls) == 1


def test_run_ats_faulthandler_guard_and_disable_switch():
    """验证 run_ats.py 保留 crash.log 重定向并支持 ATS_DISABLE_FAULTHANDLER=1 显式禁用。"""
    src = Path("run_ats.py").read_text(encoding="utf-8")
    assert 'ATS_DISABLE_FAULTHANDLER' in src
    assert 'not faulthandler.is_enabled()' in src
    assert 'crash.log' in src


def test_magnetic_dock_handle_guards_left_button_drag_and_defers_click(monkeypatch):
    """验证磁吸把手在左键拖拽态抑制悬停展开，单击通过 singleShot(0) 异步脱离同步输入栈。"""
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PyQt6.QtCore import QEvent, QPointF, Qt
    from PyQt6.QtGui import QEnterEvent, QMouseEvent
    from PyQt6.QtWidgets import QApplication, QWidget
    from tk_gui_modules.magnetic_dock import bind_qt_magnetic_dock

    app = QApplication.instance() or QApplication([])
    w = QWidget()
    w.anchor_edge = "right"
    w.is_hidden_state = True
    w.normal_geometry = None
    w.stays_on_top = False
    w.hover_ticks = 0
    w.leave_ticks = 0
    w._is_dragging = False
    w._in_snap_action = False
    w.anim_group = None
    dock = bind_qt_magnetic_dock(w, title="测试", accent_color="#f59e0b")
    try:
        handle = dock._ensure_handle()
        calls = []
        monkeypatch.setattr(dock, "show_normal_position", lambda **kw: calls.append(kw) or True)

        # 左键按住拖拽态：enterEvent 不启动悬停定时器，超时也不弹出
        monkeypatch.setattr(dock, "_is_left_mouse_down", lambda: True)
        handle.enterEvent(QEnterEvent(QPointF(5, 5), QPointF(5, 5), QPointF(5, 5)))
        assert not handle._hover_expand_timer.isActive()
        handle._hovered = True
        handle._on_hover_expand_timeout()
        assert calls == []

        # 左键释放后单击把手：同步回调内不立即展开，下一拍 event loop 才展开
        monkeypatch.setattr(dock, "_is_left_mouse_down", lambda: False)
        ev = QMouseEvent(
            QEvent.Type.MouseButtonPress,
            QPointF(5, 5),
            QPointF(5, 5),
            Qt.MouseButton.LeftButton,
            Qt.MouseButton.LeftButton,
            Qt.KeyboardModifier.NoModifier,
        )
        handle.mousePressEvent(ev)
        assert calls == []
        app.processEvents()
        assert len(calls) == 1
        assert calls[0]["force_foreground"] is True
    finally:
        dock.on_window_closed()
        w.deleteLater()
        app.processEvents()


def test_crypto_and_tide_v3_crosshair_alignment():
    """验证加密V3与潮汐V3走势图对齐 SBC：CrossCursor、自由Y轴悬停、单击锁定、左右键步进与渲染无异常。"""
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PyQt6.QtCore import QEvent, QPointF, Qt
    from PyQt6.QtGui import QMouseEvent, QPixmap
    from PyQt6.QtWidgets import QApplication
    from crypto_tide_v3.ui.follow_strategy_view import CryptoVWAPFollowChartWidget
    from ats.ui.follow_strategy_manager_dialog import MiniMultiDayVWAPWidget

    app = QApplication.instance() or QApplication([])

    intraday_pl = {
        "symbol": "BTCUSDT", "code": "300250", "name": "测试标的",
        "period_mode": "3d", "chart_mode": "intraday", "days_count": 3,
        "prices": [10.0 + i * 0.1 for i in range(40)],
        "vwaps": [10.0 + i * 0.05 for i in range(40)],
        "v3_curve": [9.9 + i * 0.05 for i in range(40)],
        "v5_curve": [9.8 + i * 0.05 for i in range(40)],
        "v20_curve": [9.7 + i * 0.05 for i in range(40)],
        "volumes": [100.0 + i * 2.0 for i in range(40)],
        "obvs": [float(i * 10) for i in range(40)],
        "maobvs": [float(i * 8) for i in range(40)],
        "dates": ["2026-12-29"] * 40,
        "hhmms": [f"10:{i:02d}" for i in range(40)],
        "local_dates": ["2026-12-29"] * 40,
        "local_hhmms": [f"10:{i:02d}" for i in range(40)],
        "tz_label": "UTC+8",
        "day_boxes": [(0, 39, "2026-12-29", 14.0, 9.9)],
        "chart_signals": [],
    }
    kline_pl = {
        "symbol": "BTCUSDT", "code": "300250", "name": "测试标的",
        "period_mode": "day", "chart_mode": "day",
        "prices": [10.0 + i * 0.2 for i in range(20)],
        "opens": [9.9 + i * 0.2 for i in range(20)],
        "highs": [10.3 + i * 0.2 for i in range(20)],
        "lows": [9.7 + i * 0.2 for i in range(20)],
        "bars": [
            {"date": f"2026-12-{i + 1:02d}", "open": 9.9 + i * 0.2, "high": 10.3 + i * 0.2,
             "low": 9.7 + i * 0.2, "close": 10.0 + i * 0.2, "volume": 100.0 + i * 5.0}
            for i in range(20)
        ],
        "dates": [f"2026-12-{i + 1:02d}" for i in range(20)],
        "ma5": [10.0 + i * 0.18 for i in range(20)],
        "ma10": [10.0 + i * 0.15 for i in range(20)],
        "ma20": [10.0 + i * 0.12 for i in range(20)],
        "ma60": [10.0 + i * 0.10 for i in range(20)],
        "v5_curve": [10.0 + i * 0.14 for i in range(20)],
        "v20_curve": [10.0 + i * 0.11 for i in range(20)],
        "volumes": [100.0 + i * 5.0 for i in range(20)],
        "obvs": [float(i * 15) for i in range(20)],
        "maobvs": [float(i * 10) for i in range(20)],
        "turnovers": [2.5] * 20,
        "td_buys": [0] * 20,
        "td_sells": [0] * 20,
        "chart_signals": [],
    }

    for chart_cls in (CryptoVWAPFollowChartWidget, MiniMultiDayVWAPWidget):
        w = chart_cls()
        try:
            w.resize(820, 480)
            for pl in (intraday_pl, kline_pl):
                w.set_payload(pl)
                pix = QPixmap(820, 480)
                w.render(pix)

                # 悬停到主图区触发 CrossCursor 与自由 Y 轴坐标
                pt = QPointF(300.0, 120.0)
                w.mouseMoveEvent(QMouseEvent(
                    QEvent.Type.MouseMove, pt, pt, Qt.MouseButton.NoButton, Qt.MouseButton.NoButton, Qt.KeyboardModifier.NoModifier
                ))
                assert w.cursor().shape() == Qt.CursorShape.CrossCursor
                assert w._hover_pos is not None and abs(w._hover_pos.y() - 120.0) < 1.0
                w.render(pix)

                # 单击锁定并左右步进
                w.mousePressEvent(QMouseEvent(
                    QEvent.Type.MouseButtonPress, pt, pt, Qt.MouseButton.LeftButton, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier
                ))
                w.mouseReleaseEvent(QMouseEvent(
                    QEvent.Type.MouseButtonRelease, pt, pt, Qt.MouseButton.LeftButton, Qt.MouseButton.NoButton, Qt.KeyboardModifier.NoModifier
                ))
                assert w._crosshair_locked is True
                locked_i = w._crosshair_idx
                w.move_crosshair(-1)
                assert w._crosshair_idx == max(0, locked_i - 1)
                w.move_crosshair(1)
                assert w._crosshair_idx == locked_i
                w.render(pix)

                # 离开画布恢复 ArrowCursor 并清锁验证
                w.leaveEvent(QEvent(QEvent.Type.Leave))
                assert w.cursor().shape() == Qt.CursorShape.ArrowCursor
                w.clear_crosshair_lock()
                assert w._crosshair_locked is False
        finally:
            w.deleteLater()
            app.processEvents()
