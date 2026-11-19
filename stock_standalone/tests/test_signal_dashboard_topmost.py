import ctypes
import json
import sys
from types import SimpleNamespace

import pytest
from PyQt6.QtCore import Qt
from PyQt6.QtGui import QKeyEvent
from PyQt6.QtTest import QTest
from PyQt6.QtWidgets import QApplication

import ats.ui.styles as ats_styles
import signal_dashboard_panel as sdp_mod
from signal_dashboard_panel import SignalDashboardPanel, VolumeDetailsDialog


@pytest.fixture(scope="module")
def qapp():
    return QApplication.instance() or QApplication([])


def _is_win32_topmost(widget) -> bool:
    app = QApplication.instance()
    if sys.platform != "win32" or (app is not None and app.platformName() != "windows"):
        return bool(getattr(widget, "stays_on_top", False))
    hwnd = int(widget.winId())
    GWL_EXSTYLE = -20
    WS_EX_TOPMOST = 0x00000008
    user32 = ctypes.windll.user32
    if sys.maxsize > 2**32:
        ex_style = user32.GetWindowLongPtrW(hwnd, GWL_EXSTYLE)
    else:
        ex_style = user32.GetWindowLongW(hwnd, GWL_EXSTYLE)
    return bool(ex_style & WS_EX_TOPMOST)


def _make_panel(monkeypatch, tmp_path):
    import global_favorites

    cfg_path = str(tmp_path / "window_config.json")
    monkeypatch.setattr(sdp_mod, "WINDOW_CONFIG_FILE", cfg_path)
    monkeypatch.setattr(global_favorites, "GlobalFavoriteManager", lambda: SimpleNamespace(version=0))
    monkeypatch.setattr(VolumeDetailsDialog, "_load_stays_on_top", lambda self: False)
    monkeypatch.setattr(VolumeDetailsDialog, "load_window_position_qt", lambda *a, **k: None)
    monkeypatch.setattr(SignalDashboardPanel, "load_window_position_qt", lambda *a, **k: None)
    for name in ("_load_alert_history", "_setup_bus_connection", "_save_alert_history",
                 "_save_ui_state", "_restore_ui_state"):
        monkeypatch.setattr(SignalDashboardPanel, name, lambda *a, **k: None)
    panel = SignalDashboardPanel()
    return panel, cfg_path


def test_shortcut_t_toggles_topmost_and_persists(qapp, monkeypatch, tmp_path):
    seamless_calls = []
    orig_seamless = ats_styles.set_seamless_stay_on_top

    def spy_seamless(widget, on_top):
        seamless_calls.append(bool(on_top))
        return orig_seamless(widget, on_top)

    monkeypatch.setattr(ats_styles, "set_seamless_stay_on_top", spy_seamless)

    panel, cfg_path = _make_panel(monkeypatch, tmp_path)
    try:
        panel.show()
        qapp.processEvents()
        assert panel.stays_on_top is False
        assert panel.chk_on_top.isChecked() is False
        assert _is_win32_topmost(panel) is False

        # 首次按 T：开启置顶（含子表格聚焦场景）
        current_table = panel.tabs.currentWidget()
        current_table.setFocus()
        qapp.processEvents()
        QTest.keyClick(current_table, Qt.Key.Key_T)
        qapp.processEvents()

        assert panel.stays_on_top is True
        assert panel._is_stay_on_top is True
        assert panel.chk_on_top.isChecked() is True
        assert seamless_calls[-1] is True
        assert _is_win32_topmost(panel) is True

        saved = json.loads(open(cfg_path, "r", encoding="utf-8").read())
        assert saved["signal_dashboard_panel"]["stays_on_top"] is True

        # hide + show 后置顶态不丢失
        panel.hide()
        qapp.processEvents()
        panel.show()
        qapp.processEvents()
        assert seamless_calls[-1] is True
        assert _is_win32_topmost(panel) is True

        # 再次按 T：关闭置顶
        QTest.keyClick(panel, Qt.Key.Key_T)
        qapp.processEvents()

        assert panel.stays_on_top is False
        assert panel._is_stay_on_top is False
        assert panel.chk_on_top.isChecked() is False
        assert seamless_calls[-1] is False
        assert _is_win32_topmost(panel) is False

        saved = json.loads(open(cfg_path, "r", encoding="utf-8").read())
        assert saved["signal_dashboard_panel"]["stays_on_top"] is False
    finally:
        panel.close()
        panel.deleteLater()
        qapp.processEvents()


def test_search_input_typing_t_does_not_toggle_topmost(qapp, monkeypatch, tmp_path):
    panel, _ = _make_panel(monkeypatch, tmp_path)
    try:
        panel.show()
        qapp.processEvents()
        panel.search_input.setFocus()
        qapp.processEvents()

        QTest.keyClick(panel.search_input, Qt.Key.Key_T)
        qapp.processEvents()

        assert panel.stays_on_top is False
        assert panel.chk_on_top.isChecked() is False
        assert panel.search_input.text().lower() == "t"
    finally:
        panel.close()
        panel.deleteLater()
        qapp.processEvents()


def test_keypress_modifiers_and_magnetic_snap_mutex(qapp, monkeypatch, tmp_path):
    panel, cfg_path = _make_panel(monkeypatch, tmp_path)
    try:
        panel.show()
        qapp.processEvents()

        # Ctrl+T 不应触发置顶
        ctrl_t = QKeyEvent(QKeyEvent.Type.KeyPress, Qt.Key.Key_T, Qt.KeyboardModifier.ControlModifier)
        panel.keyPressEvent(ctrl_t)
        assert panel.stays_on_top is False

        # 模拟贴边状态时开启置顶 -> 自动互斥清理贴边
        panel.anchor_edge = "right"
        panel.is_hidden_state = True
        panel.normal_geometry = panel.geometry()
        panel.chk_on_top.toggle()
        qapp.processEvents()

        assert panel.stays_on_top is True
        assert panel.is_hidden_state is False
        assert panel.anchor_edge is None
        assert not panel.hover_timer.isActive()

        # 置顶态下触发 _detect_and_snap / hide_to_edge 均不生效
        panel.anchor_edge = "left"
        panel.hide_to_edge()
        assert panel.is_hidden_state is False
        panel._detect_and_snap()
        assert panel.is_hidden_state is False

        # 持久化恢复：新建实例应恢复 stays_on_top=True 且带上 WindowStaysOnTopHint
        panel2, _ = _make_panel(monkeypatch, tmp_path)
        try:
            assert panel2.stays_on_top is True
            assert panel2.chk_on_top.isChecked() is True
            assert bool(panel2.windowFlags() & Qt.WindowType.WindowStaysOnTopHint) is True
            panel2.show()
            qapp.processEvents()
            assert _is_win32_topmost(panel2) is True
        finally:
            panel2.close()
            panel2.deleteLater()
            qapp.processEvents()
    finally:
        panel.close()
        panel.deleteLater()
        qapp.processEvents()
