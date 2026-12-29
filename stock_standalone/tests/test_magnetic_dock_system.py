# -*- coding: utf-8 -*-
"""
统一磁吸窗口与自适应把手分组协调引擎全链路测试套件：
1. Windows 任务栏自动识别与四边安全工作区避让（固定 + 自动隐藏）；
2. 顶部磁吸隐藏条可见性修复（位于 safe_rect 内部，绝不负坐标消失/穿屏）；
3. 同侧多窗自适应把手长度与严格不重叠不变量；
4. F 键按屏幕边框自动分组、自适应整理窗口分布与把手均分；
5. Q 键同侧分组最前显示，再次 Q 键同侧同组全部磁吸隐藏；
6. 跨进程 (TK <-> ATS) 同侧把手避让与 F/Q 组命令协同；
7. 真实 PyQt6 窗口 (SignalDashboardPanel + FusionLadderDialog) 联调与边界测试。
"""

import os
from types import SimpleNamespace

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from tk_gui_modules.magnetic_dock import (
    CrossProcessDockRegistry,
    HandleSlotRequest,
    MagneticDockManager,
    WindowArrangeSpec,
    bind_qt_magnetic_dock,
    build_screen_work_area,
    compute_adaptive_handles,
    compute_arranged_window_geometries,
    detect_edge_for_rect,
    get_magnetic_dock_manager,
)


@pytest.fixture(scope="module")
def qapp():
    from PyQt6.QtWidgets import QApplication

    return QApplication.instance() or QApplication(["magnetic-dock-test"])


@pytest.fixture
def dock_config(monkeypatch, tmp_path):
    import sys_utils
    from ats.ui import chart_widgets, daily_limit_up_dialog, dragon_monitor, hot_sector_leaderboard
    from tk_gui_modules import window_mixin

    config = str(tmp_path / "window_config.json")
    get_conf_path = sys_utils.get_conf_path

    def get_test_conf_path(name, *args, **kwargs):
        if name == "window_config.json":
            return config
        return get_conf_path(name, *args, **kwargs)

    monkeypatch.setattr(sys_utils, "get_conf_path", get_test_conf_path)
    for module in (chart_widgets, daily_limit_up_dialog, dragon_monitor, hot_sector_leaderboard, window_mixin):
        monkeypatch.setattr(module, "WINDOW_CONFIG_FILE", config)
    return config


def _rects_overlap(a, b) -> bool:
    ax, ay, aw, ah = a
    bx, by, bw, bh = b
    return ax < bx + bw and ax + aw > bx and ay < by + bh and ay + ah > by


# ==============================================================================
# 1. Windows 任务栏识别与四边安全工作区避让
# ==============================================================================


@pytest.mark.parametrize(
    "monitor,work,expected_edge",
    [
        ((0, 0, 1920, 1080), (0, 0, 1920, 1040), "bottom"),
        ((0, 0, 1920, 1080), (0, 40, 1920, 1040), "top"),
        ((0, 0, 1920, 1080), (64, 0, 1856, 1080), "left"),
        ((0, 0, 1920, 1080), (0, 0, 1856, 1080), "right"),
    ],
)
def test_build_screen_work_area_detects_fixed_taskbar(monitor, work, expected_edge):
    area = build_screen_work_area(monitor, work, monitor_index=0)
    assert expected_edge in area.taskbar_edges
    assert area.safe_rect == work


def test_build_screen_work_area_autohide_taskbar_padding():
    tb = {"edge": "bottom", "rect": (0, 1078, 1920, 2), "autohide": True}
    area = build_screen_work_area(
        (0, 0, 1920, 1080),
        (0, 0, 1920, 1080),
        monitor_index=0,
        taskbar_info=tb,
        autohide_pad=6,
    )
    assert "bottom" in area.taskbar_edges
    assert area.taskbar_autohide is True
    assert area.safe_rect == (0, 0, 1920, 1074)


def test_detect_edge_supports_four_edges_and_titlebar_frame_offset():
    # 模拟带 40px 底部任务栏的主屏 (safe_rect: 0, 0, 1920, 1040)
    safe = (0, 0, 1920, 1040)

    # 顶部贴边：真实 Windows 下带 31px 标题栏，frame.top=5, client.top=36
    edge, target = detect_edge_for_rect(
        frame_rect=(300, 5, 600, 431),
        client_rect=(300, 36, 600, 400),
        safe_rect=safe,
        margin=35,
    )
    assert edge == "top"
    assert target[1] == 31  # 贴顶后客户区 y=31，标题栏顶边恰好贴齐 safe.top=0

    # 底部贴边（自动避让 40px 底部任务栏，停在 y=1040 上方）
    edge, target = detect_edge_for_rect(
        frame_rect=(300, 625, 600, 400),
        client_rect=(300, 625, 600, 400),
        safe_rect=safe,
        margin=35,
    )
    assert edge == "bottom"
    assert target[1] + target[3] == 1040

    # 左侧与右侧
    edge, target = detect_edge_for_rect((10, 200, 500, 400), (10, 200, 500, 400), safe, margin=35)
    assert edge == "left" and target[0] == 0

    edge, target = detect_edge_for_rect((1410, 200, 500, 400), (1410, 200, 500, 400), safe, margin=35)
    assert edge == "right" and target[0] + target[2] == 1920


# ==============================================================================
# 2. 顶部可见性 & 同侧多窗自适应把手严格不重叠
# ==============================================================================


@pytest.mark.parametrize("edge", ["top", "bottom", "left", "right"])
@pytest.mark.parametrize("count", [1, 3, 8, 16])
def test_adaptive_handles_never_overlap_and_stay_inside_safe_rect(edge, count):
    # 双屏副屏负坐标测试 (-1920, 0, 1920, 1040)
    safe = (-1920, 0, 1920, 1040)
    # 故意把所有窗口初始比例堆在同一点 0.5，测试防重叠与自适应缩放
    reqs = [
        HandleSlotRequest(entry_id=f"w{i}", preferred_center_ratio=0.5, title=f"窗口{i}", order_hint=i)
        for i in range(count)
    ]
    rects = compute_adaptive_handles(edge, safe, reqs)
    assert len(rects) == count

    sx, sy, sw, sh = safe
    rect_list = list(rects.values())
    for x, y, w, h in rect_list:
        assert w > 0 and h > 0
        # 严格落在当前屏幕 safe_rect 内（绝不越界到隔壁屏或屏幕外负 y）
        assert x >= sx and x + w <= sx + sw
        assert y >= sy and y + h <= sy + sh
        if edge == "top":
            assert y == sy  # 顶部把手精准位于顶边内侧，绝不消失
        elif edge == "bottom":
            assert y + h == sy + sh
        elif edge == "left":
            assert x == sx
        elif edge == "right":
            assert x + w == sx + sw

    # 任意两条同侧把手严格不相交
    for i in range(len(rect_list)):
        for j in range(i + 1, len(rect_list)):
            assert not _rects_overlap(rect_list[i], rect_list[j]), f"overlap on {edge} count={count}: {rect_list[i]} vs {rect_list[j]}"


def test_adaptive_handle_shrinks_when_many_windows_on_same_edge():
    safe = (0, 0, 1280, 720)
    small_group = [HandleSlotRequest(f"a{i}", 0.2 * i, f"窗{i}", i) for i in range(2)]
    dense_group = [HandleSlotRequest(f"b{i}", 0.05 * i, f"窗{i}", i) for i in range(12)]

    r_small = compute_adaptive_handles("right", safe, small_group)
    r_dense = compute_adaptive_handles("right", safe, dense_group)

    h_small = next(iter(r_small.values()))[3]
    h_dense = next(iter(r_dense.values()))[3]
    assert h_dense < h_small


# ==============================================================================
# 3. F 键同侧窗口自适应位置分布整理
# ==============================================================================


@pytest.mark.parametrize("edge", ["left", "right", "top", "bottom"])
@pytest.mark.parametrize("count", [2, 4, 7])
def test_arrange_windows_keeps_all_inside_safe_rect_and_aligned(edge, count):
    safe = (0, 40, 1920, 1000)  # 顶部有 40px 任务栏
    specs = [
        WindowArrangeSpec(entry_id=f"win_{i}", rect=(100, 100, 520, 360), min_width=320, min_height=220, title=f"W{i}")
        for i in range(count)
    ]
    arranged = compute_arranged_window_geometries(edge, safe, specs)
    assert len(arranged) == count

    sx, sy, sw, sh = safe
    for x, y, w, h in arranged.values():
        assert x >= sx and x + w <= sx + sw
        assert y >= sy and y + h <= sy + sh
        if edge == "left":
            assert x == sx
        elif edge == "right":
            assert x + w == sx + sw
        elif edge == "top":
            assert y == sy
        elif edge == "bottom":
            assert y + h == sy + sh

    # 2 窗应严格无重叠平铺
    if count == 2:
        r0, r1 = list(arranged.values())
        assert not _rects_overlap(r0, r1)


# ==============================================================================
# 4. 跨进程注册表协同 (TK <-> ATS 同侧把手避让 + F/Q 组命令广播)
# ==============================================================================


def test_cross_process_registry_handle_avoidance_and_commands(tmp_path, monkeypatch):
    from tk_gui_modules import magnetic_dock

    reg_file = str(tmp_path / "dock_registry.json")
    reg_tk = CrossProcessDockRegistry(path=reg_file)
    reg_ats = CrossProcessDockRegistry(path=reg_file)
    # 模拟两个不同进程 PID
    reg_tk._pid = 10001
    reg_ats._pid = 20002

    reg_tk.sync_local_entries({
        "tk_sig": {
            "screen_id": "mon:0",
            "edge": "right",
            "title": "信号面板",
            "ratio": 0.5,
            "is_hidden": True,
            "hwnd": 0,
        }
    })
    remote = reg_ats.get_remote_entries_for_group("mon:0", "right")
    assert len(remote) == 1
    assert remote[0]["entry_id"] == "tk_sig"

    # TK 广播 Q 键隐藏命令 -> ATS 轮询收到
    reg_tk.publish_group_command("mon:0", "right", "hide")
    cmds = reg_ats.poll_remote_commands()
    assert cmds == [("mon:0", "right", "hide")]
    # 同一 seq 不重复消费
    assert reg_ats.poll_remote_commands() == []
    if magnetic_dock.sys.platform == "win32":
        data = reg_tk._read_raw(force=True)
        record = data["entries"]["tk_sig"]
        record["updated_ts"] -= 60
        assert reg_ats._prune_stale(data["entries"], record["updated_ts"] + 60) == {}
        record["hwnd"] = 101
        monkeypatch.setattr(magnetic_dock, "is_win32_hwnd_alive", lambda hwnd, pid: (hwnd, pid) == (101, 10001))
        reg_tk._write_raw(data)
        assert reg_ats.get_remote_entries_for_group("mon:0", "right")[0]["entry_id"] == "tk_sig"
        monkeypatch.setattr(magnetic_dock, "is_win32_hwnd_alive", lambda hwnd, pid: False)
        assert reg_ats.get_remote_entries_for_group("mon:0", "right") == []


# ==============================================================================
# 5. PyQt6 端到端集成：顶部可见把手 + 同侧分组 + F 整理 + Q 显隐翻转 + 置顶互斥
# ==============================================================================


@pytest.mark.parametrize("newer_q", [False, True])
def test_registry_retries_failed_commands_in_order(tmp_path, monkeypatch, newer_q):
    from tk_gui_modules import magnetic_dock

    stamp = magnetic_dock.time.time()
    monkeypatch.setattr(magnetic_dock.time, "time", lambda: stamp)
    path = str(tmp_path / "dock_registry.json")
    sender = CrossProcessDockRegistry(path)
    peer = CrossProcessDockRegistry(path)
    reader = CrossProcessDockRegistry(path)
    sender._pid, peer._pid, reader._pid = 101, 202, 303
    layout = {"window": [0.2, 0.0, 0.4, 0.3]}
    with monkeypatch.context() as scoped:
        scoped.setattr(sender, "_write_raw", lambda data: False)
        sender.publish_group_command("mon:0", "top", "arrange", layout=layout)
        sender.publish_group_command("mon:0", "top", "hide")
    assert reader.poll_remote_commands() == []
    if newer_q:
        peer.publish_group_command("mon:0", "top", "show")
    sender.poll_remote_commands()
    commands = reader.poll_remote_commands(include_layout=True)
    assert ("mon:0", "top", "arrange", layout) in commands
    assert ("mon:0", "top", "show" if newer_q else "hide", None) in commands
    assert len(commands) == 2
    assert reader.poll_remote_commands() == []
    sender.publish_group_command("mon:0", "top", "hide" if newer_q else "show")
    assert reader.poll_remote_commands() == [("mon:0", "top", "hide" if newer_q else "show")]


def _make_dummy_dock_widget(title: str):
    from PyQt6.QtCore import QRect, QTimer
    from PyQt6.QtWidgets import QWidget

    class DummyDockWin(QWidget):
        def __init__(self, t):
            super().__init__(None)
            self.setWindowTitle(t)
            self.anchor_edge = None
            self.is_hidden_state = False
            self.normal_geometry = None
            self.stays_on_top = False
            self.hover_ticks = 0
            self.leave_ticks = 0
            self._in_snap_action = False
            self._is_dragging = False
            self._last_show_time = 0.0
            self._has_hovered_since_show = False
            self.anim_group = None
            self.hover_timer = QTimer(self)
            self.hover_timer.setInterval(100)
            self.snap_timer = QTimer(self)
            self.snap_timer.setSingleShot(True)
            self.resize(480, 320)
            self._magnetic_dock = bind_qt_magnetic_dock(
                self,
                title=t,
                accent_color="#38bdf8",
                margin=35,
                allow_bottom=True,
                min_width=300,
                min_height=200,
            )

        def _detect_and_snap(self):
            self._magnetic_dock.detect_and_snap()

        def hide_to_edge(self):
            self._magnetic_dock.hide_to_edge()

        def show_normal_position(self):
            self._magnetic_dock.show_normal_position(from_group_toggle=False)

        def keyPressEvent(self, event):
            if self._magnetic_dock.handle_key_press(event):
                return
            super().keyPressEvent(event)

        def closeEvent(self, event):
            self._magnetic_dock.on_window_closed()
            super().closeEvent(event)

    return DummyDockWin(title)


def test_qt_top_edge_handle_visible_and_group_f_q_cycle(qapp):
    from PyQt6.QtCore import Qt
    from PyQt6.QtGui import QKeyEvent

    w1 = _make_dummy_dock_widget("信号面板")
    w2 = _make_dummy_dock_widget("今日涨停")
    w3 = _make_dummy_dock_widget("龙头追踪")
    try:
        area = w1._magnetic_dock.get_screen_area()
        sx, sy, sw, sh = area.safe_rect

        # 把 3 个窗口全部贴靠到顶边
        for idx, w in enumerate((w1, w2, w3)):
            w.show()
            w.setGeometry(sx + 60 + idx * 40, sy + 8, 420, 260)
            w._detect_and_snap()
            assert w.anchor_edge == "top"

        # 全部磁吸隐藏 -> 必须生成 3 条位于屏幕顶边内侧且互不重叠的独立置顶把手
        for w in (w1, w2, w3):
            w.hide_to_edge()
            assert w.is_hidden_state is True
            h = w._magnetic_dock.handle
            assert h is not None
            assert h.isVisible() is True
            assert bool(h.windowFlags() & Qt.WindowType.WindowStaysOnTopHint)
            hg = h.geometry()
            assert hg.top() == sy  # 彻底修复顶部隐藏不可见 Bug（无负坐标！）
            assert hg.height() >= 14
            assert hg.width() >= 28

        # 3 条顶边把手严格不重叠
        h_rects = [
            (w._magnetic_dock.handle.geometry().x(), w._magnetic_dock.handle.geometry().y(),
             w._magnetic_dock.handle.geometry().width(), w._magnetic_dock.handle.geometry().height())
            for w in (w1, w2, w3)
        ]
        assert not _rects_overlap(h_rects[0], h_rects[1])
        assert not _rects_overlap(h_rects[1], h_rects[2])
        assert not _rects_overlap(h_rects[0], h_rects[2])

        # 按一次 Q 键 -> 同侧顶部分组 3 个窗口全部最前显示，且把手隐藏
        ev_q = QKeyEvent(QKeyEvent.Type.KeyPress, Qt.Key.Key_Q, Qt.KeyboardModifier.NoModifier)
        w1.keyPressEvent(ev_q)
        qapp.processEvents()
        for w in (w1, w2, w3):
            assert w.is_hidden_state is False
            assert w.isVisible() is True
            assert w._magnetic_dock.group_pinned_open is True
            assert not w._magnetic_dock.handle.isVisible()

        # 按 F 键 -> 自动整理顶边同侧 3 个窗口位置分布，全部贴顶且在 safe_rect 内
        ev_f = QKeyEvent(QKeyEvent.Type.KeyPress, Qt.Key.Key_F, Qt.KeyboardModifier.NoModifier)
        w1.keyPressEvent(ev_f)
        qapp.processEvents()
        for w in (w1, w2, w3):
            assert w.anchor_edge == "top"
            frame = w.frameGeometry()
            assert frame.top() == sy
            assert frame.left() >= sx and frame.left() + frame.width() <= sx + sw

        # 再次按 Q 键 -> 同侧顶部分组 3 个窗口全部一键磁吸隐藏，把手重新可见
        ev_q2 = QKeyEvent(QKeyEvent.Type.KeyPress, Qt.Key.Key_Q, Qt.KeyboardModifier.NoModifier)
        w1.keyPressEvent(ev_q2)
        qapp.processEvents()
        for w in (w1, w2, w3):
            assert w.is_hidden_state is True
            assert w._magnetic_dock.handle.isVisible() is True

        # 点击单条把手 -> 仅展开该对应窗口，其余保持把手隐藏
        w2._magnetic_dock.show_normal_position(from_group_toggle=False)
        assert w2.is_hidden_state is False
        assert w1.is_hidden_state is True
        assert w3.is_hidden_state is True

        # 置顶互斥：w1 开启置顶必须清除把手与贴边
        w1.stays_on_top = True
        w1._magnetic_dock.on_stays_on_top_changed(True)
        assert w1.anchor_edge is None
        assert w1.is_hidden_state is False
        assert not w1._magnetic_dock.handle.isVisible()
    finally:
        for w in (w1, w2, w3):
            w.close()
            w.deleteLater()
        qapp.processEvents()


def test_signal_dashboard_and_fusion_ladder_share_same_edge_group(qapp, monkeypatch, dock_config):
    """验证 TK 信号面板 (SignalDashboardPanel) 与 ATS 融合梯队 (FusionLadderDialog) 同侧协同 F/Q。"""
    import global_favorites
    import signal_dashboard_panel as sdp_mod
    from ats.ui.fusion_ladder_dialog import FusionLadderDialog
    from PyQt6.QtCore import Qt
    from PyQt6.QtTest import QTest

    monkeypatch.setattr(sdp_mod, "WINDOW_CONFIG_FILE", dock_config)
    monkeypatch.setattr(sdp_mod.VolumeDetailsDialog, "_load_stays_on_top", lambda self: False)
    monkeypatch.setattr(sdp_mod.VolumeDetailsDialog, "load_window_position_qt", lambda *a, **k: None)
    monkeypatch.setattr(sdp_mod.SignalDashboardPanel, "load_window_position_qt", lambda *a, **k: None)
    for name in ("_load_alert_history", "_setup_bus_connection", "_save_alert_history",
                 "_save_ui_state", "_restore_ui_state"):
        monkeypatch.setattr(sdp_mod.SignalDashboardPanel, name, lambda *a, **k: None)
    # 日历和热榜的数据线程与磁吸交互无关，避免 teardown 提前销毁工作线程。
    for name in ("_refresh_replay_days", "_refresh_visible_shadow_tab", "_startup_init_scan"):
        monkeypatch.setattr(FusionLadderDialog, name, lambda *a, **k: None)

    panel = sdp_mod.SignalDashboardPanel()
    ladder = FusionLadderDialog()
    try:
        panel.show()
        ladder.show()
        area = panel._magnetic_dock.get_screen_area()
        sx, sy, sw, sh = area.safe_rect

        # 都贴靠到右侧
        panel.setGeometry(sx + sw - 460 - 5, sy + 60, 460, 320)
        ladder.setGeometry(sx + sw - 520 - 5, sy + 120, 520, 320)
        panel._detect_and_snap()
        ladder._detect_and_snap()
        assert panel.anchor_edge == "right"
        assert ladder.anchor_edge == "right"

        # 焦点在真实表格内，经过 Qt 键盘派发。
        table = panel.tabs.currentWidget()
        QTest.keyClick(table, Qt.Key.Key_F)
        qapp.processEvents()
        assert panel.frameGeometry().right() + 1 == sx + sw
        assert ladder.frameGeometry().right() + 1 == sx + sw
        assert panel.frameGeometry().top() != ladder.frameGeometry().top()

        # Q 键首次置前 -> 再按 Q 键同侧一起磁吸隐藏为不重叠把手
        QTest.keyClick(table, Qt.Key.Key_Q)
        qapp.processEvents()
        assert panel.is_hidden_state is False
        assert ladder.is_hidden_state is False

        QTest.keyClick(table, Qt.Key.Key_Q)
        qapp.processEvents()
        assert panel.is_hidden_state is True
        assert ladder.is_hidden_state is True

        hp = panel._magnetic_dock.handle.geometry()
        hl = ladder._magnetic_dock.handle.geometry()
        assert not _rects_overlap((hp.x(), hp.y(), hp.width(), hp.height()), (hl.x(), hl.y(), hl.width(), hl.height()))

        QTest.mouseClick(panel._magnetic_dock.handle, Qt.MouseButton.LeftButton)
        qapp.processEvents()
        assert panel.isVisible()
        assert ladder.is_hidden_state
        QTest.keyClick(table, Qt.Key.Key_Q)
        qapp.processEvents()
        assert panel.is_hidden_state is False
        assert ladder.is_hidden_state is False
    finally:
        panel.close()
        ladder.close()
        panel.deleteLater()
        ladder.deleteLater()
        qapp.processEvents()


def test_tk_signal_button_reopens_hidden_and_minimized_panel(qapp, monkeypatch, dock_config):
    import ast
    import ctypes
    import json
    import logging
    import traceback
    from pathlib import Path
    from queue import SimpleQueue
    from PyQt6.QtCore import QCoreApplication, QEvent, Qt
    from PyQt6.QtTest import QTest
    from PyQt6.QtWidgets import QWidget
    import signal_dashboard_panel as sdp
    from tk_gui_modules import magnetic_dock

    monkeypatch.setattr(sdp, "WINDOW_CONFIG_FILE", dock_config)
    for name in ("_load_alert_history", "_save_alert_history", "_setup_bus_connection"):
        monkeypatch.setattr(sdp.SignalDashboardPanel, name, lambda *a, **kw: None)
    screen = qapp.primaryScreen().availableGeometry()
    Path(dock_config).write_text(json.dumps({
        "signal_dashboard_panel": dict(x=screen.x() + 80, y=screen.y(), width=600, height=420,
                                       anchor_edge="top", is_hidden_state=True),
        sdp.SETTINGS_SECTION: {"active_tab_index": 0},
    }), encoding="utf-8")
    opened = []
    namespace = {
        "toast_message": lambda host, message: opened.append(host._signal_dashboard_win.isVisible()),
        "logger": logging.getLogger(__name__),
        "traceback": traceback,
    }
    # Run the toolbar's real entry point without starting market services.
    monitor = ast.parse(Path("instock_MonitorTK.py").read_text(encoding="utf-8-sig"))
    owner = next(node for node in monitor.body if isinstance(node, ast.ClassDef) and node.name == "StockMonitorApp")
    entry = next(node for node in owner.body if getattr(node, "name", "") == "open_live_signal_viewer")
    alive = next(node for node in monitor.body if getattr(node, "name", "") == "is_qt_win_alive")
    exec(compile(ast.Module(body=[alive, entry], type_ignores=[]), "instock_MonitorTK.py", "exec"), namespace)
    host = SimpleNamespace(
        bind=lambda *a, **kw: None, _on_signal_dashboard_dock_key=lambda event: None,
        tk_dispatch_queue=SimpleQueue(), _aggregate_market_dashboard_stats=lambda **kw: None,
    )
    launch = namespace["open_live_signal_viewer"]
    user32 = ctypes.windll.user32 if qapp.platformName() == "windows" else None
    launch(host)
    panel = host._signal_dashboard_win
    dock = panel._magnetic_dock
    try:
        QTest.qWait(350)
        assert panel.isVisible() and not panel.is_hidden_state
        assert panel.anchor_edge == "top"
        if user32 is not None:
            hwnd = ctypes.c_void_p(int(panel.winId()))
            user32.ShowWindow(hwnd, 0)
            assert panel.isVisible() and not user32.IsWindowVisible(hwnd)
            launch(host)
            assert user32.IsWindowVisible(hwnd)
        table = panel.tabs.currentWidget()
        QTest.keyClick(table, Qt.Key.Key_Q)
        assert panel.isVisible() and dock.group_pinned_open
        assert not panel.hover_timer.isActive()
        launch(host)
        assert panel.hover_timer.isActive()
        QTest.keyClick(table, Qt.Key.Key_Q)
        assert panel.isVisible() and dock.group_pinned_open
        QTest.keyClick(table, Qt.Key.Key_Q)
        assert panel.is_hidden_state and dock.handle.isVisible() and not panel.isVisible()
        # A delayed activation notification must not reopen a panel after docking.
        with monkeypatch.context() as scoped:
            scoped.setattr(panel, "isActiveWindow", lambda: True)
            QCoreApplication.sendEvent(panel, QEvent(QEvent.Type.ActivationChange))
        assert panel.is_hidden_state and dock.handle.isVisible() and not panel.isVisible()
        if user32 is not None:
            hwnd = ctypes.c_void_p(int(dock.handle.winId()))
            user32.ShowWindow(hwnd, 0)
            assert dock.handle.isVisible() and not user32.IsWindowVisible(hwnd)
            dock.manager._on_cross_process_poll()
            assert user32.IsWindowVisible(hwnd)
            qapp.processEvents()
            cover = QWidget(None, Qt.WindowType.Tool | Qt.WindowType.FramelessWindowHint
                            | Qt.WindowType.WindowStaysOnTopHint)
            try:
                cover.setGeometry(dock.handle.geometry())
                cover.show()
                qapp.processEvents()
                magnetic_dock.ensure_win32_topmost_noactivate(int(cover.winId()))
                assert magnetic_dock._win32_handle_is_frontmost(int(cover.winId()))
                assert not magnetic_dock._win32_handle_is_frontmost(hwnd.value)
                dock.manager._on_cross_process_poll()
                qapp.processEvents()
                assert magnetic_dock._win32_handle_is_frontmost(hwnd.value)
            finally:
                cover.close()
        launch(host)
        assert panel.isVisible() and not dock.handle.isVisible()

        ensure_visible = magnetic_dock._ensure_qt_window_visible
        with monkeypatch.context() as scoped:
            scoped.setattr(magnetic_dock, "_ensure_qt_window_visible",
                           lambda widget: widget is not dock.handle and ensure_visible(widget))
            assert not dock.hide_to_edge()
        assert panel.isVisible() and not panel.is_hidden_state
        if user32 is not None:
            assert user32.IsWindowVisible(ctypes.c_void_p(int(panel.winId())))
        assert dock.hide_to_edge()
        with monkeypatch.context() as scoped:
            scoped.setattr(magnetic_dock, "_ensure_qt_window_visible",
                           lambda widget: widget is not dock.handle and ensure_visible(widget))
            dock.manager._on_cross_process_poll()
        assert panel.isVisible() and not panel.is_hidden_state and not dock.handle.isVisible()
        if user32 is not None:
            assert user32.IsWindowVisible(ctypes.c_void_p(int(panel.winId())))
        panel.showMinimized()
        launch(host)
        assert panel.isVisible() and not panel.isMinimized()
        with monkeypatch.context() as scoped:
            scoped.setattr(dock, "show_normal_position", lambda: False)
            launch(host)
        assert host._signal_dashboard_win is not panel
        assert host._signal_dashboard_win.isVisible()
        if user32 is not None:
            assert user32.IsWindowVisible(ctypes.c_void_p(int(host._signal_dashboard_win.winId())))
        assert opened == [True] * (6 if user32 is not None else 5)
    finally:
        if host._signal_dashboard_win is not panel:
            host._signal_dashboard_win.close()
            host._signal_dashboard_win.deleteLater()
        panel.close()
        panel.deleteLater()
        qapp.processEvents()


def test_ipo_detector_docks_and_restores_existing_layout(qapp, monkeypatch, tmp_path):
    import json
    from PyQt6.QtCore import Qt
    from PyQt6.QtTest import QTest
    from ats.network import tk_ipc_subscriber
    from ats.ui import ipo_subnew_detector_dialog as ipo
    from tk_gui_modules import magnetic_dock

    monkeypatch.setenv("INSTOCK_APP_ROOT", str(tmp_path))
    monkeypatch.setattr(magnetic_dock, "_GLOBAL_MANAGER", MagneticDockManager(CrossProcessDockRegistry(None)))
    path = tmp_path / "ipo_layout.json"
    monkeypatch.setattr(ipo, "get_ipo_detector_layout_file", lambda: str(path))
    monkeypatch.setattr(ipo, "load_config_node", lambda _key, default: default)
    monkeypatch.setattr(ipo, "is_stock_actually_listed", lambda *_args, **_kwargs: True)
    monkeypatch.setattr(tk_ipc_subscriber, "get_ipo_ipc_subscriber",
                        lambda **_kwargs: SimpleNamespace(_listener_running=True, get_current_df=lambda _codes: None))
    dialog_type = ipo.IPOSubnewDetectorDialog
    monkeypatch.setattr(dialog_type, "_check_is_trading_time", lambda self: (False, "test"))
    monkeypatch.setattr(dialog_type, "_check_today_ipo_subscriptions", lambda self: None)
    shortcuts = []
    monkeypatch.setattr(dialog_type, "_on_shortcut_f_linkage", lambda self: shortcuts.append("link"))
    monkeypatch.setattr(dialog_type, "_on_shortcut_q_rearrange", lambda self: shortcuts.append("tile"))
    screen = qapp.primaryScreen().availableGeometry()
    path.write_text(json.dumps({
        "monitored_codes": ["301689"],
        "geometry": {"x": screen.x() + 70, "y": screen.y() + 100, "width": 950, "height": 320},
    }), encoding="utf-8")

    window = dialog_type()
    try:
        window.show()
        window.activateWindow()
        window.table.setFocus()
        QTest.qWait(100)
        assert window.anchor_edge is None and window.monitored_codes == ["301689"]
        QTest.keyClick(window.table, Qt.Key.Key_F, Qt.KeyboardModifier.AltModifier)
        QTest.keyClick(window.table, Qt.Key.Key_Q, Qt.KeyboardModifier.AltModifier)
        assert shortcuts == ["link", "tile"]
        window.move(screen.x() + 70, screen.y())
        QTest.qWait(360)
        assert window.anchor_edge == "top"
        QTest.keyClick(window.table, Qt.Key.Key_F)
        QTest.keyClick(window.table, Qt.Key.Key_Q)
        assert window.isVisible() and window._magnetic_dock.group_pinned_open
        QTest.keyClick(window.table, Qt.Key.Key_Q)
        assert not window.isVisible() and window._magnetic_dock.ensure_handle_visible()
        assert shortcuts == ["link", "tile"]
    finally:
        window.close()
    saved = json.loads(path.read_text(encoding="utf-8"))
    assert saved["geometry"]["anchor_edge"] == "top" and saved["geometry"]["is_hidden_state"]
    assert saved["monitored_codes"] == ["301689"]

    restored = dialog_type()
    try:
        restored.show()
        QTest.qWait(230)
        dock = restored._magnetic_dock
        assert dock.is_hidden() and dock.ensure_handle_visible()
        QTest.mouseClick(dock.handle, Qt.MouseButton.LeftButton)
        qapp.processEvents()
        assert restored.isVisible() and not dock.is_hidden()
    finally:
        restored.close()
        restored.deleteLater()
        window.deleteLater()
        qapp.processEvents()


def test_f_and_q_share_layout_and_restore_state_with_remote_windows(qapp, monkeypatch, tmp_path):
    from PyQt6.QtCore import Qt
    from PyQt6.QtTest import QTest
    from tk_gui_modules import magnetic_dock

    path = str(tmp_path / "dock_registry.json")
    first = MagneticDockManager(CrossProcessDockRegistry(path))
    second = MagneticDockManager(CrossProcessDockRegistry(path))
    first._registry._pid, second._registry._pid = 101, 202
    monkeypatch.setattr(magnetic_dock, "is_win32_hwnd_alive", lambda *args: True)
    windows = []
    try:
        for manager in (first, second):
            monkeypatch.setattr(magnetic_dock, "_GLOBAL_MANAGER", manager)
            win = _make_dummy_dock_widget("同侧窗口")
            windows.append(win)
            win.show()
            dock = win._magnetic_dock
            sx, sy, sw, _ = dock.get_screen_area().safe_rect
            dock.apply_arranged_frame("right", (sx + sw - 360, sy + 40, 360, 230))
            manager._sync_registry()
        QTest.keyClick(windows[0], Qt.Key.Key_F)
        second._on_cross_process_poll()
        qapp.processEvents()
        one, two = (w.frameGeometry() for w in windows)
        assert one.right() == two.right()
        assert not one.intersects(two)
        source, restored = (w._magnetic_dock for w in windows)
        assert first.toggle_group_for_adapter(source) == "show"
        second._on_cross_process_poll()
        restored.restore_snapshot_geometry(restored.get_normal_rect(), edge="right", hidden=True)
        assert restored.is_hidden()
        assert first.toggle_group_for_adapter(source) == "show"
        second._on_cross_process_poll()
        assert not restored.is_hidden()
        restored.restore_snapshot_geometry(restored.get_normal_rect(), edge="right", hidden=True)
        assert first.toggle_group_for_adapter(source) == "show"
        # Q can be pressed again before the remote process receives the first command.
        assert first.toggle_group_for_adapter(source) == "hide"
        first._on_cross_process_poll()
        second._on_cross_process_poll()
        assert source.is_hidden() and restored.is_hidden()
        one, two = (w._magnetic_dock.handle.geometry() for w in windows)
        assert not one.intersects(two)
        assert abs(one.center().y() - two.center().y()) > min(one.height(), two.height())
    finally:
        for win in windows:
            win.close()
            win.deleteLater()
        qapp.processEvents()


def test_ats_snapshot_restores_hidden_handle_and_host_keys(qapp, monkeypatch, tmp_path):
    import json

    from PyQt6.QtCore import Qt
    from PyQt6.QtTest import QTest
    from PyQt6.QtWidgets import QLineEdit, QMainWindow, QTableWidget
    from ats.ui.ats_window_manager import ATSWindowManager

    host = QMainWindow()
    table = QTableWidget(2, 2)
    host.setCentralWidget(table)
    window = _make_dummy_dock_widget("历史磁吸窗口")
    dock = window._magnetic_dock
    manager = ATSWindowManager()
    config = str(tmp_path / "window_config.json")
    monkeypatch.setattr(manager, "_get_dpi_scale_config_files", lambda: [config])
    monkeypatch.setattr(manager, "_config_file", config)
    monkeypatch.setattr(manager, "collect_all_ats_windows", lambda *_: {"ats_main_window": host, "dock": window})
    try:
        sx, sy, _, _ = dock.get_screen_area().safe_rect
        host.show()
        window.show()
        window.setGeometry(sx + 80, sy, 420, 260)
        dock.manager.register_qt_host(host)
        host.activateWindow()
        table.setFocus()
        QTest.keyClick(table, Qt.Key.Key_F)
        assert window.anchor_edge == "top"
        dock.hide_to_edge()
        snapshot = manager.save_snapshot(main_window=host)["snapshot_data"]
        assert snapshot["windows"]["dock"].get("anchor_edge") == "top"

        dock.undock_to_free_window()
        assert manager.restore_snapshot(main_window=host)[0] == 2
        QTest.qWait(520)
        assert window.anchor_edge == "top"
        assert not window.isVisible() and dock.handle.isVisible()

        # 旧版快照只保存了隐藏状态，兼容从原窗口位置恢复边缘。
        config_file = tmp_path / "window_config.json"
        config_data = json.loads(config_file.read_text(encoding="utf-8"))
        group = f"ats_screen_group_{manager.get_current_screen_count()}"
        config_data[group]["snapshot_1"]["windows"]["dock"].pop("anchor_edge")
        config_file.write_text(json.dumps(config_data), encoding="utf-8")
        dock.undock_to_free_window()
        assert manager.restore_snapshot(main_window=host)[0] == 2
        assert window.anchor_edge == "top" and dock.handle.isVisible()

        dock.manager.register_qt_host(host)
        host.activateWindow()
        editor = QLineEdit()
        table.setCellWidget(0, 0, editor)
        editor.setFocus()
        QTest.keyClick(editor, Qt.Key.Key_Q)
        assert editor.text() == "q" and dock.is_hidden()
        table.setFocus()
        QTest.keyClick(table, Qt.Key.Key_F)
        arranged_handle = dock.handle.geometry()
        dock.manager._on_cross_process_poll()
        assert dock.handle.geometry() == arranged_handle
        QTest.keyClick(table, Qt.Key.Key_Q)
        assert window.isVisible() and dock.group_pinned_open
        QTest.keyClick(window, Qt.Key.Key_Q)
        assert not window.isVisible() and dock.handle.isVisible()
        QTest.mouseClick(dock.handle, Qt.MouseButton.LeftButton)
        qapp.processEvents()
        assert window.isVisible() and window.anchor_edge == "top"
        dock.prepare_restored_dock(True)
        dock.show_normal_position()
        QTest.qWait(100)
        assert window.isVisible() and window.anchor_edge == "top"
    finally:
        window.close()
        window.deleteLater()
        host.close()
        host.deleteLater()
        qapp.processEvents()


@pytest.mark.parametrize("edge", ["top", "left"])
def test_distribution_handles_show_bucket_and_live_stats(qapp, dock_config, edge):
    from PyQt6.QtGui import QFont, QFontMetrics
    from ats.ui.chart_widgets import DistributionDetailsDialog
    from tk_gui_modules.magnetic_dock import _fit_handle_caption

    down = DistributionDetailsDialog(bucket_idx=2, parent=None)
    up = DistributionDetailsDialog(bucket_idx=9, parent=None)
    try:
        down._update_window_title_and_stats(0, 1667)
        up._update_window_title_and_stats(41, 41)
        handles = []
        for window in (down, up):
            window.show()
            qapp.processEvents()
            dock = window._magnetic_dock
            dock.apply_arranged_frame(edge, dock.get_arrange_spec().rect)
            assert dock.hide_to_edge()
            handles.append(dock.handle)
        font = QFont("Microsoft YaHei", 8)
        font.setBold(True)
        measure = QFontMetrics(font).horizontalAdvance
        expected = (("跌幅4–6%", "0/1667"), ("涨幅>8%", "41只"))
        for window, handle, (bucket, count) in zip((down, up), handles, expected):
            assert (handle._title, handle._stats) == (bucket, count)
            assert window.windowTitle() in handle.toolTip()
            length = handle.width() if edge == "top" else handle.height()
            assert _fit_handle_caption(bucket, count, length - 14, measure) == f"{bucket} · {count}"
            assert not handle.grab().isNull()
        assert not handles[0].geometry().intersects(handles[1].geometry())

        down._update_window_title_and_stats(7, 1667)
        down._magnetic_dock.manager._on_cross_process_poll()
        assert handles[0]._stats == "7/1667"
        assert handles[1]._stats == "41只"
    finally:
        for window in (down, up):
            window.close()
            window.deleteLater()
        qapp.processEvents()


def test_all_ats_magnetic_dialogs_top_and_bottom_dock_handles(qapp, dock_config):
    """验证 ATS 核心磁吸弹窗 (今日涨停/龙头追踪/热门板块/涨跌分布/轮动挖掘) 均已接入统一把手、F/Q 与顶部可见修复。"""
    from PyQt6.QtCore import Qt
    from PyQt6.QtGui import QKeyEvent
    from ats.ui.daily_limit_up_dialog import DailyLimitUpDialog
    from ats.ui.dragon_monitor import DragonLeaderMonitorDialog
    from ats.ui.hot_sector_leaderboard import HotSectorLeaderboardDialog
    from ats.ui.chart_widgets import DistributionDetailsDialog
    from ats.ui.sector_rotation_miner_dialog import SectorRotationMinerDialog

    dialogs = []
    try:
        d_zt = DailyLimitUpDialog(parent=None)
        d_drg = DragonLeaderMonitorDialog(parent=None)
        d_hot = HotSectorLeaderboardDialog(parent=None)
        d_dist = DistributionDetailsDialog(bucket_idx=2, parent=None)
        d_rot = SectorRotationMinerDialog(parent=None, current_df=None)
        dialogs = [d_zt, d_drg, d_hot, d_dist, d_rot]

        for dlg in dialogs:
            assert hasattr(dlg, "_magnetic_dock") and dlg._magnetic_dock is not None
            dlg.stays_on_top = False
            dlg.show()

        area = d_zt._magnetic_dock.get_screen_area()
        sx, sy, sw, sh = area.safe_rect

        # 全部吸附至顶边并磁吸隐藏 -> 5 条顶边把手全部在 safe.top 内侧清晰可见且互不重叠
        for idx, dlg in enumerate(dialogs):
            w_use = max(420, dlg.minimumWidth())
            dlg.setGeometry(sx + 20 + idx * 20, sy + 5, min(w_use, sw - 40), 260)
            dlg._detect_and_snap()
            assert dlg.anchor_edge == "top", f"{dlg.__class__.__name__} failed top snap"
            dlg.hide_to_edge()
            assert dlg.is_hidden_state is True
            h = dlg._magnetic_dock.handle
            assert h is not None and h.isVisible() is True
            assert h.geometry().top() == sy

        rects = [
            (d._magnetic_dock.handle.geometry().x(), d._magnetic_dock.handle.geometry().y(),
             d._magnetic_dock.handle.geometry().width(), d._magnetic_dock.handle.geometry().height())
            for d in dialogs
        ]
        for i in range(len(rects)):
            for j in range(i + 1, len(rects)):
                assert not _rects_overlap(rects[i], rects[j]), f"handle overlap between {i} and {j}: {rects[i]} vs {rects[j]}"

        # 按 Q 全部展开置前 -> 再按 Q 全部收回把手
        d_zt.keyPressEvent(QKeyEvent(QKeyEvent.Type.KeyPress, Qt.Key.Key_Q, Qt.KeyboardModifier.NoModifier))
        qapp.processEvents()
        assert all(not d.is_hidden_state for d in dialogs)

        d_zt.keyPressEvent(QKeyEvent(QKeyEvent.Type.KeyPress, Qt.Key.Key_Q, Qt.KeyboardModifier.NoModifier))
        qapp.processEvents()
        assert all(d.is_hidden_state for d in dialogs)

        # 测试底边吸附与自动避让安全区底边
        d_zt.show_normal_position()
        d_zt.setGeometry(sx + 100, sy + sh - 260 - 5, 420, 260)
        d_zt._detect_and_snap()
        assert d_zt.anchor_edge == "bottom"
        d_zt.hide_to_edge()
        assert d_zt._magnetic_dock.handle.geometry().bottom() == sy + sh - 1

        # 测试宿主主窗按 Q 键一键唤出最近隐藏分组 & 再次按 Q 收起
        from PyQt6.QtWidgets import QWidget
        host = QWidget()
        try:
            mgr = get_magnetic_dock_manager()
            ev_host_q1 = QKeyEvent(QKeyEvent.Type.KeyPress, Qt.Key.Key_Q, Qt.KeyboardModifier.NoModifier)
            assert mgr.handle_host_key_press(host, ev_host_q1) is True
            qapp.processEvents()
            assert d_drg.is_hidden_state is False
            ev_host_q2 = QKeyEvent(QKeyEvent.Type.KeyPress, Qt.Key.Key_Q, Qt.KeyboardModifier.NoModifier)
            assert mgr.handle_host_key_press(host, ev_host_q2) is True
            qapp.processEvents()
            assert d_drg.is_hidden_state is True
        finally:
            host.close()
            host.deleteLater()
    finally:
        for dlg in dialogs:
            try:
                dlg.close()
                dlg.deleteLater()
            except Exception:
                pass
        qapp.processEvents()


def test_bring_win32_window_to_front_non_topmost_pulse_and_foreground(monkeypatch):
    from ctypes import wintypes
    from tk_gui_modules import magnetic_dock

    monkeypatch.setattr(magnetic_dock.sys, "platform", "win32")
    calls = []
    ex_style = {"val": 0x00000008}  # WS_EX_TOPMOST initially set

    class FakeUser32:
        def GetAncestor(self, hwnd, flags):
            calls.append(("GetAncestor", int(hwnd.value), flags))
            return wintypes.HWND(9001)

        def IsWindow(self, hwnd):
            return int(hwnd.value) == 9001

        def IsIconic(self, hwnd):
            return False

        def IsWindowVisible(self, hwnd):
            return True

        def ShowWindow(self, hwnd, cmd):
            calls.append(("ShowWindow", int(hwnd.value), cmd))
            return True

        def SetWindowPos(self, hwnd, insert_after, x, y, cx, cy, flags):
            after_val = ctypes_signed_hwnd(insert_after)
            calls.append(("SetWindowPos", int(hwnd.value), after_val, flags))
            if after_val == -1:
                ex_style["val"] |= 0x00000008
            elif after_val == -2:
                # 模拟某些窗口保留了一位 WS_EX_TOPMOST，需要由代码显式清除
                pass
            return True

        def BringWindowToTop(self, hwnd):
            calls.append(("BringWindowToTop", int(hwnd.value)))
            return True

        def SetForegroundWindow(self, hwnd):
            calls.append(("SetForegroundWindow", int(hwnd.value)))
            return True

        def GetForegroundWindow(self):
            return wintypes.HWND(7777)

        def GetWindowThreadProcessId(self, hwnd, _pid):
            return 2222

        def AttachThreadInput(self, id_attach, id_attach_to, attach):
            calls.append(("AttachThreadInput", id_attach, id_attach_to, bool(attach)))
            return True

    def ctypes_signed_hwnd(val):
        import ctypes
        return ctypes.c_ssize_t(int(val.value or 0)).value

    class FakeKernel32:
        def GetCurrentThreadId(self):
            return 1111

    def fake_get_long(hwnd, idx):
        return ex_style["val"]

    def fake_set_long(hwnd, idx, val):
        ex_style["val"] = int(val)
        calls.append(("SetWindowLong", int(hwnd.value), int(val)))
        return int(val)

    monkeypatch.setattr(
        magnetic_dock,
        "_win32_front_api",
        lambda: (FakeUser32(), FakeKernel32(), wintypes, fake_get_long, fake_set_long),
    )

    # 1. 非置顶弹出（如悬停）：必须执行 HWND_TOPMOST -> HWND_NOTOPMOST -> HWND_TOP，剥离 WS_EX_TOPMOST，不强抢线程输入
    assert magnetic_dock.bring_win32_window_to_front(1234, keep_topmost=False, activate=True, force_foreground=False) is True
    assert (ex_style["val"] & 0x00000008) == 0
    z_seq = [c[2] for c in calls if c[0] == "SetWindowPos"]
    assert z_seq[:2] == [-1, -2]
    assert z_seq[-1] == 0
    assert not any(c[0] == "AttachThreadInput" for c in calls)

    # 2. 点击/按键强唤醒：AttachThreadInput 成对挂载与解绑
    calls.clear()
    assert magnetic_dock.bring_win32_window_to_front(1234, keep_topmost=False, activate=True, force_foreground=True) is True
    assert ("AttachThreadInput", 1111, 2222, True) in calls
    assert ("AttachThreadInput", 1111, 2222, False) in calls
    assert (ex_style["val"] & 0x00000008) == 0

    # 3. 远程同步 Q (activate=False)：仍执行最前显示 Z-Order 脉冲，但不激活焦点
    calls.clear()
    assert magnetic_dock.bring_win32_window_to_front(1234, keep_topmost=False, activate=False, force_foreground=False) is True
    assert [c[2] for c in calls if c[0] == "SetWindowPos"][:2] == [-1, -2]
    assert not any(c[0] == "SetForegroundWindow" for c in calls)


def test_qt_and_tk_magnetic_popout_triggers_bring_to_front_without_topmost(qapp, monkeypatch):
    from PyQt6.QtCore import Qt
    from PyQt6.QtTest import QTest
    from tk_gui_modules import magnetic_dock

    recorded = []
    monkeypatch.setattr(
        magnetic_dock,
        "_bring_qt_window_to_front",
        lambda w, *, keep_topmost=False, activate=True, force_foreground=False: (
            recorded.append(("qt", w.windowTitle(), keep_topmost, activate, force_foreground)) or True
        ),
    )

    w1 = _make_dummy_dock_widget("信号面板")
    w2 = _make_dummy_dock_widget("龙头追踪")
    try:
        area = w1._magnetic_dock.get_screen_area()
        sx, sy, _, _ = area.safe_rect
        for w in (w1, w2):
            w.show()
            w.setGeometry(sx + 60, sy + 6, 420, 260)
            w._detect_and_snap()
            w.hide_to_edge()

        # 悬停触发弹出：最前显示、非置顶、非强抢焦点
        recorded.clear()
        w1._magnetic_dock.handle._hovered = True
        w1._magnetic_dock.handle._on_hover_expand_timeout()
        assert recorded == [("qt", "信号面板", False, True, False)]
        assert w1.stays_on_top is False

        # 单击把手弹出：最前显示、非置顶、强制前置激活
        w1.hide_to_edge()
        recorded.clear()
        QTest.mouseClick(w1._magnetic_dock.handle, Qt.MouseButton.LeftButton)
        qapp.processEvents()
        assert recorded == [("qt", "信号面板", False, True, True)]
        assert w1.stays_on_top is False

        # Q 键整组弹出（含远程 broadcast=False 场景）：所有窗口均最前显示、非置顶
        w1.hide_to_edge()
        recorded.clear()
        mgr = w1._magnetic_dock.manager
        mgr._show_group_members(area.screen_id, "top", [w1._magnetic_dock, w2._magnetic_dock], broadcast=False)
        assert len(recorded) == 2
        assert all(item[2] is False and item[3] is False and item[4] is False for item in recorded)
    finally:
        for w in (w1, w2):
            w.close()
            w.deleteLater()
        qapp.processEvents()

    # TkMagneticDockAdapter + TkMagneticDockHandle 验证（非置顶与置顶两种模式）
    tk_front_calls = []
    monkeypatch.setattr(
        magnetic_dock,
        "bring_win32_window_to_front",
        lambda hwnd, *, keep_topmost=False, activate=True, force_foreground=False: (
            tk_front_calls.append((hwnd, keep_topmost, activate, force_foreground)) or True
        ),
    )

    class FakeVar:
        def __init__(self, val):
            self._v = val

        def get(self):
            return self._v

    class FakeTkWin:
        def __init__(self, on_top: bool):
            self.anchor_edge = "right"
            self.collapsed = True
            self.is_hidden_state = True
            self.normal_geom = (1200, 120, 480, 320)
            self.on_top_var = FakeVar(on_top)
            self.attrs = {}

        def winfo_exists(self):
            return True

        def state(self):
            return "normal"

        def winfo_id(self):
            return 5566

        def winfo_screenwidth(self):
            return 1920

        def deiconify(self):
            pass

        def geometry(self, *_args):
            pass

        def attributes(self, k, v=None):
            if v is not None:
                self.attrs[k] = v
            return self.attrs.get(k)

        def update_idletasks(self):
            pass

        def lift(self):
            pass

        def focus_force(self):
            pass

        def _root(self):
            return self

        def after(self, *_args):
            return "after_id"

        def after_cancel(self, *_args):
            pass

    mgr = MagneticDockManager(CrossProcessDockRegistry(None))
    tk_win = FakeTkWin(on_top=False)
    tk_ad = magnetic_dock.TkMagneticDockAdapter(tk_win, mgr, title="TK龙头")
    tk_ad.handle = SimpleNamespace(hide_handle=lambda: None)
    tk_handle = magnetic_dock.TkMagneticDockHandle(tk_ad)
    tk_handle._hovered = True
    tk_handle._on_hover_expand()
    assert tk_front_calls[-1] == (5566, False, True, False)
    assert tk_win.attrs.get("-topmost") is False

    tk_handle._on_left_click(None)
    assert tk_front_calls[-1] == (5566, False, True, True)
    assert tk_win.attrs.get("-topmost") is False

    tk_win_top = FakeTkWin(on_top=True)
    tk_ad_top = magnetic_dock.TkMagneticDockAdapter(tk_win_top, mgr, title="TK置顶龙头")
    tk_ad_top.handle = SimpleNamespace(hide_handle=lambda: None)
    tk_ad_top.show_normal_position(from_group_toggle=False)
    assert tk_front_calls[-1] == (5566, True, True, True)
    assert tk_win_top.attrs.get("-topmost") is True


def test_alert_notifier_prefers_show_normal_position(monkeypatch):
    from ats import alert_notifier

    called = []

    class SignalDashboardPanel:
        is_hidden_state = True

        def show_normal_position(self):
            called.append("show_normal_position")

        def _expand_window(self):
            called.append("_expand_window")

        def showNormal(self):
            called.append("showNormal")

        def show(self):
            called.append("show")

        def raise_(self):
            called.append("raise_")

        def activateWindow(self):
            called.append("activateWindow")

        def winId(self):
            return 0

    target = SignalDashboardPanel()
    alert_notifier.activate_and_locate_target_window(target, code="", reason="")
    assert called[0] == "show_normal_position"
    assert "_expand_window" not in called


def test_signal_dashboard_dark_surface_dirty_preserved_and_paint_flushed(qapp, monkeypatch, dock_config):
    import signal_dashboard_panel as sdp_mod
    from tk_gui_modules import magnetic_dock

    monkeypatch.setattr(sdp_mod, "WINDOW_CONFIG_FILE", dock_config)
    for name in ("_load_alert_history", "_save_alert_history", "_setup_bus_connection", "_restore_ui_state"):
        monkeypatch.setattr(sdp_mod.SignalDashboardPanel, name, lambda *a, **kw: None)

    flushed = []
    monkeypatch.setattr(magnetic_dock, "_flush_qt_window_paint", lambda w: flushed.append(w.windowTitle()))

    panel = sdp_mod.SignalDashboardPanel()
    try:
        assert panel.autoFillBackground() is True
        assert panel.palette().color(panel.palette().ColorRole.Window).name().lower() == "#0d121f"

        # 隐藏期间到达的心跳脏标记不得被丢弃
        panel._engine_dirty = True
        panel._on_render_timer_timeout()
        assert panel._engine_dirty is True

        panel.show()
        area = panel._magnetic_dock.get_screen_area()
        sx, sy, _, _ = area.safe_rect
        panel.setGeometry(sx + 40, sy + 4, 520, 320)
        panel._detect_and_snap()
        panel.hide_to_edge()

        flushed.clear()
        panel.show_normal_position()
        assert flushed == [panel.windowTitle()]
    finally:
        panel.close()
        panel.deleteLater()
        qapp.processEvents()


def test_dock_handle_live_title_stats_sync_for_all_dialogs(qapp, dock_config):
    from tk_gui_modules.magnetic_dock import _handle_caption

    cases = [
        ("TDX自选监控", "TDX自选股监控 | 自选·股票 (过滤后 6 只 / 共 20 只)", ("自选·股票", "6/20")),
        ("TDX自选监控", "TDX自选股监控 | 自选·ETF/指数 (共 15 只)", ("自选·ETF/指数", "15只")),
        ("龙头追踪", "🐉 2D/3D 加速龙头追踪器 | 龙头追踪 (共 12 只)", ("龙头追踪", "12只")),
        ("热门板块", "🔥 Top 3 强势板块龙头突击跟单榜 (Hot Alpha Leaderboard) | 热门板块 (过滤后 5 只 / 共 38 只)", ("热门板块", "5/38")),
        ("轮动挖掘", "🔥 板块轮动前排引导与资金主线回踩启动深挖工作台 | 轮动挖掘 (共 18 只)", ("轮动挖掘", "18只")),
        ("新股检测", "新股次新股超短检测工具 (SBC 极限 10日 VWAP 预判与异动引擎) | 新股检测 (共 22 只)", ("新股检测", "22只")),
        ("融合梯队", "🧬 融合梯度监视器 · SFL | 梯度热榜 (共 24 只)", ("梯度热榜", "24只")),
        ("全局潮汐 3D", "全局资金潮汐 · VWAP水平尺 3D 地形与板块轮动雷达 | 盘中行情 (共 5120 只)", ("盘中行情", "5120只")),
    ]
    for default_title, full_title, expected in cases:
        assert _handle_caption(default_title, full_title) == expected

    win = _make_dummy_dock_widget("龙头追踪")
    try:
        win.show()
        dock = win._magnetic_dock
        sx, sy, _, _ = dock.get_screen_area().safe_rect
        win.setGeometry(sx + 40, sy + 4, 420, 260)
        win._detect_and_snap()
        win.hide_to_edge()
        qapp.processEvents()
        win.setWindowTitle("🐉 2D/3D 加速龙头追踪器 | 龙头追踪 (共 12 只)")
        qapp.processEvents()
        assert (dock.handle._title, dock.handle._stats) == ("龙头追踪", "12只")
    finally:
        win.close()
        win.deleteLater()
        qapp.processEvents()


def test_signal_dashboard_dock_handle_shows_temp_and_breakdown(qapp, monkeypatch, dock_config):
    """验证 TK 信号面板磁吸隐藏后，把手实时同步市场温度与结构破位数据。"""
    import signal_dashboard_panel as sdp_mod
    from signal_bus import BusEvent, SignalBus
    from datetime import datetime

    monkeypatch.setattr(sdp_mod, "WINDOW_CONFIG_FILE", dock_config)
    monkeypatch.setattr(sdp_mod.VolumeDetailsDialog, "_load_stays_on_top", lambda self: False)
    monkeypatch.setattr(sdp_mod.VolumeDetailsDialog, "load_window_position_qt", lambda *a, **k: None)
    monkeypatch.setattr(sdp_mod.SignalDashboardPanel, "load_window_position_qt", lambda *a, **k: None)
    for name in ("_load_alert_history", "_setup_bus_connection", "_save_alert_history",
                 "_save_ui_state", "_restore_ui_state"):
        monkeypatch.setattr(sdp_mod.SignalDashboardPanel, name, lambda *a, **k: None)

    panel = sdp_mod.SignalDashboardPanel()
    try:
        panel.show()
        dock = panel._magnetic_dock
        sx, sy, _, _ = dock.get_screen_area().safe_rect
        panel.setGeometry(sx + 40, sy + 4, 520, 320)
        panel._detect_and_snap()
        panel.hide_to_edge()
        qapp.processEvents()

        assert panel.is_hidden_state is True
        assert dock.handle is not None and dock.handle.isVisible()
        assert dock.handle._title == "信号面板"

        panel._all_events.append(
            BusEvent(
                event_type=SignalBus.EVENT_RISK,
                timestamp=datetime.now(),
                source="test",
                payload={"code": "688702", "name": "盛科通信", "pattern": "SBC-Breakdown", "detail": "结构破位"},
            )
        )
        panel.update_market_stats({"up": 1633, "down": 3760, "temperature": 29.0})
        qapp.processEvents()

        assert dock.handle._title == "信号·低迷29.0°C · 破位1"
        assert dock.handle._stats == ""

        panel._update_dock_window_title("")
        qapp.processEvents()
        assert dock.handle._title == "信号面板"
    finally:
        panel.stop()
        panel.close()
        panel.deleteLater()
        qapp.processEvents()


def test_stock_catch_dialog_magnetic_dock_and_top_toggle(qapp, monkeypatch, tmp_path):
    from tk_gui_modules import magnetic_dock
    from ats.ui.market_tide_stock_catch import StockCatchDialog

    registry = magnetic_dock.CrossProcessDockRegistry("")
    monkeypatch.setattr(magnetic_dock, "_GLOBAL_MANAGER", magnetic_dock.MagneticDockManager(registry))
    cfg = str(tmp_path / "stock_catch_dock.json")

    dlg = StockCatchDialog(lambda _d, _t, _i: "承接确认", cfg, None)
    try:
        dlg.show()
        qapp.processEvents()
        area = dlg._magnetic_dock.get_screen_area(force=True)
        sx, sy, _, _ = area.safe_rect
        dlg.setGeometry(sx + 4, sy + 60, 720, 320)
        edge = dlg._magnetic_dock.detect_and_snap()
        assert edge == "left"
        assert dlg.anchor_edge == "left"
        snapped_geo = dlg.geometry()
        assert dlg._last_valid_rect == snapped_geo

        # 贴边后再触发普通 showEvent（非把手恢复且已过 _in_snap_action）不应拉回旧位置
        dlg._in_snap_action = False
        stale_rect = snapped_geo.translated(200, 120)
        dlg._last_valid_rect = stale_rect
        dlg.hide()
        dlg.show()
        qapp.processEvents()
        assert dlg.geometry().topLeft() != stale_rect.topLeft()
        assert abs(dlg.geometry().x() - snapped_geo.x()) <= 16
        assert abs(dlg.geometry().y() - snapped_geo.y()) <= 16

        assert dlg.hide_to_edge() is True
        qapp.processEvents()
        assert dlg.is_hidden_state is True
        assert dlg._magnetic_dock.handle is not None and dlg._magnetic_dock.handle.isVisible()

        dlg.save()
        # 置顶与磁吸互斥，取消置顶后自动恢复磁吸与隐藏态
        dlg._toggle_stay_on_top()
        assert dlg.stays_on_top is True
        assert dlg.anchor_edge is None
        assert not dlg._magnetic_dock.handle.isVisible()

        dlg._toggle_stay_on_top()
        assert dlg.stays_on_top is False
        assert dlg.anchor_edge == "left"
        assert dlg.is_hidden_state is True
        assert dlg._magnetic_dock.handle.isVisible()

        dlg.show_normal_position()
        qapp.processEvents()
        assert dlg.is_hidden_state is False
        assert dlg.isVisible()
        assert not dlg._magnetic_dock.handle.isVisible()

        assert dlg.hide_to_edge() is True
        qapp.processEvents()
        assert dlg.is_hidden_state is True
    finally:
        dlg.close()
        dlg.deleteLater()
        qapp.processEvents()

    # 重新打开应恢复锚定边与隐藏状态
    dlg2 = StockCatchDialog(lambda _d, _t, _i: "承接确认", cfg, None)
    try:
        assert dlg2.anchor_edge == "left"
        assert dlg2.is_hidden_state is True
        assert dlg2._magnetic_dock.handle is not None and dlg2._magnetic_dock.handle.isVisible()
    finally:
        dlg2.close()
        dlg2.deleteLater()
        qapp.processEvents()


def test_tide_plot_resize_same_size_preserves_cache(qapp):
    from PyQt6.QtCore import QSize
    from PyQt6.QtGui import QPixmap, QResizeEvent
    from ats.ui.market_tide_dialog import TidePlot

    plot = TidePlot()
    try:
        plot.resize(800, 480)
        sentinel_mesh = object()
        sentinel_pm = QPixmap(800, 480)
        plot._mesh_cache = sentinel_mesh
        plot._bg_pixmap = sentinel_pm
        plot._bg_pixmap_key = ("same",)

        ev_same = QResizeEvent(QSize(800, 480), QSize(800, 480))
        plot.resizeEvent(ev_same)
        assert plot._mesh_cache is sentinel_mesh
        assert plot._bg_pixmap is sentinel_pm

        ev_diff = QResizeEvent(QSize(820, 480), QSize(800, 480))
        plot.resizeEvent(ev_diff)
        assert plot._mesh_cache is None
        assert plot._bg_pixmap is None
    finally:
        if hasattr(plot, "_lod_timer"):
            plot._lod_timer.stop()
        plot.close()
        plot.deleteLater()
        qapp.processEvents()


def test_magnetic_dock_async_registry_sync(monkeypatch, tmp_path):
    from tk_gui_modules import magnetic_dock

    reg_path = str(tmp_path / "async_dock_reg.json")
    reg = magnetic_dock.CrossProcessDockRegistry(reg_path)
    mgr = magnetic_dock.MagneticDockManager(reg)

    class _FakeAd:
        entry_id = "fake_ad"

        def is_alive(self):
            return True

        def is_eligible_for_group(self):
            return True

        def get_anchor_edge(self):
            return "left"

        def get_screen_area(self, *, force: bool = False):
            return magnetic_dock.ScreenWorkArea("mon:0", 0, (0, 0, 1920, 1080), (0, 0, 1920, 1040), (0, 0, 1920, 1040))

        def get_normal_rect(self):
            return (0, 100, 500, 400)

        def get_arrange_spec(self):
            return magnetic_dock.WindowArrangeSpec("fake_ad", (0, 100, 500, 400), 320, 220, "Test")

        def get_handle_title(self):
            return "Test"

        def is_hidden(self):
            return True

        def get_hwnd(self):
            return 0

    mgr._adapters["fake_ad"] = _FakeAd()
    monkeypatch.delenv("PYTEST_CURRENT_TEST", raising=False)
    mgr._sync_registry()
    reg.publish_group_command("mon:0", "left", "show")
    assert mgr.flush_registry_sync(timeout=2.0) is True

    raw = reg._read_raw(force=True)
    assert "fake_ad" in raw.get("entries", {})
    assert "mon:0|left" in raw.get("commands", {})

    # 模拟后台写入失败：应置 _registry_dirty=True 且清空 _last_sync_sig 以便重试
    orig_sync = reg.sync_local_entries
    fail_once = {"flag": True}

    def _flaky_sync(records):
        if fail_once["flag"]:
            fail_once["flag"] = False
            return False
        return orig_sync(records)

    monkeypatch.setattr(reg, "sync_local_entries", _flaky_sync)
    mgr._adapters["fake_ad_2"] = _FakeAd()
    mgr._adapters["fake_ad_2"].entry_id = "fake_ad_2"
    mgr._sync_registry()
    assert mgr.flush_registry_sync(timeout=2.0) is True
    assert mgr._registry_dirty is True
    assert mgr._last_sync_sig == ""

    # 再次同步应成功恢复
    mgr._sync_registry()
    assert mgr.flush_registry_sync(timeout=2.0) is True
    assert mgr._registry_dirty is False
    assert "fake_ad_2" in reg._read_raw(force=True).get("entries", {})


def test_market_tide_reopen_restores_docked_stock_catch_handle(qapp, monkeypatch, tmp_path):
    from tk_gui_modules import magnetic_dock
    from ats.ui.market_tide_dialog import MarketTideDialog

    registry = magnetic_dock.CrossProcessDockRegistry("")
    mgr = magnetic_dock.MagneticDockManager(registry)
    monkeypatch.setattr(magnetic_dock, "_GLOBAL_MANAGER", mgr)
    monkeypatch.setattr(MarketTideDialog, "refresh", lambda self, *args, **kwargs: None)
    cfg = str(tmp_path / "tide_reopen_stock_catch.json")

    dlg = MarketTideDialog(config_storage_path=cfg)
    try:
        dlg.show()
        qapp.processEvents()
        dlg._open_stock_catch(activate=True)
        qapp.processEvents()
        sc = dlg._stock_catch_window
        assert sc is not None

        area = sc._magnetic_dock.get_screen_area(force=True)
        sx, sy, _, _ = area.safe_rect
        sc.setGeometry(sx + 4, sy + 60, 720, 320)
        assert sc._magnetic_dock.detect_and_snap() == "left"
        assert sc.hide_to_edge() is True
        qapp.processEvents()
        assert sc.is_hidden_state is True
        assert sc._magnetic_dock.handle is not None and sc._magnetic_dock.handle.isVisible()

        # 关闭主潮汐窗（复用实例）：子窗把手销毁且标记 _closed=True
        dlg.close()
        qapp.processEvents()
        assert sc._closing is True
        assert sc._magnetic_dock._closed is True
        assert sc._magnetic_dock.handle is None

        # 重开主潮汐窗：应自动恢复停靠态「个股捕手」把手并重新入组，而非幽灵失联
        dlg.show()
        qapp.processEvents()
        assert sc._closing is False
        assert sc._magnetic_dock._closed is False
        assert sc.is_hidden_state is True
        assert sc._magnetic_dock.handle is not None and sc._magnetic_dock.handle.isVisible()
        assert sc._magnetic_dock in mgr.get_group_members(sc._magnetic_dock.screen_id, "left")

        # 主动点击按钮应能正常从把手展开
        dlg._open_stock_catch(activate=True)
        qapp.processEvents()
        assert sc.is_hidden_state is False
        assert sc.isVisible()
    finally:
        dlg.close()
        dlg.deleteLater()
        qapp.processEvents()


def test_arrange_and_toggle_group_force_fresh_screen_area(monkeypatch):
    from tk_gui_modules import magnetic_dock

    registry = magnetic_dock.CrossProcessDockRegistry("")
    mgr = magnetic_dock.MagneticDockManager(registry)
    calls = []

    class _TrackedAd:
        entry_id = "tracked_ad"
        screen_id = "mon:0"

        def is_alive(self):
            return True

        def can_dock(self):
            return True

        def is_stays_on_top(self):
            return False

        def is_eligible_for_group(self):
            return True

        def get_anchor_edge(self):
            return "left"

        def get_screen_area(self, *, force: bool = False):
            calls.append(force)
            return magnetic_dock.ScreenWorkArea("mon:0", 0, (0, 0, 1920, 1080), (0, 0, 1920, 1040), (0, 0, 1920, 1040))

        def get_normal_rect(self):
            return (0, 100, 500, 400)

        def get_arrange_spec(self):
            return magnetic_dock.WindowArrangeSpec("tracked_ad", (0, 100, 500, 400), 320, 220, "Tracked")

        def get_handle_title(self):
            return "Tracked"

        def is_hidden(self):
            return False

        def get_hwnd(self):
            return 0

        def apply_arranged_frame(self, edge, rect):
            pass

        def update_handle_geometry(self, edge, rect, total, should_show=True):
            pass

        def hide_handle_only(self):
            pass

        def hide_to_edge(self, *, from_group_toggle: bool = False):
            return True

        def show_normal_position(self, **kwargs):
            return True

    ad = _TrackedAd()
    mgr._adapters[ad.entry_id] = ad
    mgr.arrange_group_for_adapter(ad)
    assert True in calls

    calls.clear()
    mgr.toggle_group_for_adapter(ad)
    assert True in calls


def test_stock_catch_dock_handle_shows_live_mode_stats(qapp, monkeypatch, tmp_path):
    from tk_gui_modules import magnetic_dock
    from ats.ui.market_tide_stock_catch import StockCatchDialog

    registry = magnetic_dock.CrossProcessDockRegistry("")
    monkeypatch.setattr(magnetic_dock, "_GLOBAL_MANAGER", magnetic_dock.MagneticDockManager(registry))
    cfg = str(tmp_path / "stock_catch_handle_stats.json")

    class _FakeEngine:
        data_revision = 1

        def get_stats(self):
            return {"summary_text": "📊 跟踪 3 只"}

        def get_latest_rotation_text(self):
            return ""

        def build_today_actionable_opportunities(self, **kwargs):
            return {
                "day": "2026-12-14",
                "clock": "10:15",
                "rows": [
                    {"code": "000001", "name": "平安银行", "sector": "银行", "action_tag": "🔥黄金起爆"},
                    {"code": "000002", "name": "万科A", "sector": "地产", "action_tag": "🎯承接低吸"},
                ],
                "counts": {"buyable": 2, "sealed": 1, "ignite": 1, "dip": 1, "pre_board": 0, "game": 0},
            }

        def get_tracked_rows(self, only_strong=False):
            rows = [
                {"code": "000001", "name": "平安银行", "current_sector": "银行", "strong_keep": True, "ebb_level": 0},
                {"code": "000002", "name": "万科A", "current_sector": "地产", "strong_keep": False, "ebb_level": 1},
                {"code": "000003", "name": "国农科技", "current_sector": "科技", "strong_keep": True, "ebb_level": 0},
            ]
            return [r for r in rows if r["strong_keep"]] if only_strong else rows

    from ats.fusion import catcher_alignment
    monkeypatch.setattr(catcher_alignment.CatcherAlignmentEngine, "get_instance", classmethod(lambda cls: _FakeEngine()))

    dlg = StockCatchDialog(lambda _d, _t, _i: "承接确认", cfg, None)
    try:
        dlg.show()
        qapp.processEvents()
        area = dlg._magnetic_dock.get_screen_area(force=True)
        sx, sy, _, _ = area.safe_rect
        dlg.setGeometry(sx + 4, sy + 60, 720, 320)
        assert dlg._magnetic_dock.detect_and_snap() == "left"
        assert dlg.hide_to_edge() is True
        qapp.processEvents()

        # 隐藏态切换为「今日机会」：把手应自动显示 `今日机会` 与 `2/3`
        dlg.opportunity_button.setChecked(True)
        dlg._render(force=True)
        qapp.processEvents()
        handle = dlg._magnetic_dock.handle
        assert handle is not None and handle.isVisible()
        assert handle._title == "今日机会"
        assert handle._stats == "2/3"

        # 隐藏态切换为「多日跟踪 + 仅留强」：把手应显示 `多日留强` 与 `2/3`
        dlg.multiday_button.setChecked(True)
        dlg.strong_only_button.setChecked(True)
        dlg._render(force=True)
        qapp.processEvents()
        assert handle._title == "多日留强"
        assert handle._stats == "2/3"
    finally:
        dlg.close()
        dlg.deleteLater()
        qapp.processEvents()


def test_tdx_watchlist_docked_startup_refreshes_handle_stats_without_popup(qapp, monkeypatch, tmp_path):
    from tk_gui_modules import magnetic_dock
    from ats.ui.tdx_watchlist_dialog import TdxWatchlistDialog

    registry = magnetic_dock.CrossProcessDockRegistry("")
    monkeypatch.setattr(magnetic_dock, "_GLOBAL_MANAGER", magnetic_dock.MagneticDockManager(registry))

    dlg = TdxWatchlistDialog(None)
    try:
        refresh_calls = []
        baseline_calls = []
        monkeypatch.setattr(dlg, "_has_selection", lambda: True)
        monkeypatch.setattr(dlg, "_selected_paths", lambda: [str(tmp_path / "ZXG.blk")])
        monkeypatch.setattr(dlg, "_request_tdx_ipc_baseline", lambda: baseline_calls.append(True))
        monkeypatch.setattr(dlg, "refresh", lambda *args, **kwargs: refresh_calls.append((args, kwargs)))

        saved = {
            "x": 0,
            "y": 60,
            "width": 720,
            "height": 420,
            "anchor_edge": "bottom",
            "is_hidden_state": True,
            "stays_on_top": False,
        }
        dlg.restore_window_state(saved)
        qapp.processEvents()

        assert dlg.is_hidden_state is True
        assert not dlg.isVisible()
        assert dlg._is_active_or_docked() is True
        assert dlg.timer.isActive() is True
        assert dlg.timer.interval() >= 15000
        assert len(baseline_calls) == 1
        assert len(refresh_calls) == 1

        # 模拟后台刷新回写 windowTitle，把手在未手动弹出的情况下应立即同步统计信息
        dlg.setWindowTitle("TDX自选股监控 | 自选·股票 (过滤后 11 只 / 共 88 只)")
        qapp.processEvents()
        handle = dlg._magnetic_dock.handle
        assert handle is not None and handle.isVisible()
        assert handle._title == "自选·股票"
        assert handle._stats == "11/88"
    finally:
        dlg.close()
        dlg.deleteLater()
        qapp.processEvents()


# ==============================================================================
# 6. 边缘调整保护带、缩放光标、Resize/非客户区宽限期与时间驱动延迟回归测试
# ==============================================================================


def _setup_clock_and_cursor(monkeypatch, initial_pos):
    from PyQt6.QtCore import QPoint
    from PyQt6.QtGui import QCursor
    from tk_gui_modules import magnetic_dock

    clock = {"mono": 100.0, "wall": 1700000000.0}
    pos = {"pt": QPoint(initial_pos[0], initial_pos[1])}
    monkeypatch.setattr(magnetic_dock.time, "monotonic", lambda: clock["mono"])
    monkeypatch.setattr(magnetic_dock.time, "time", lambda: clock["wall"])
    monkeypatch.setattr(QCursor, "pos", staticmethod(lambda: QPoint(pos["pt"])))
    monkeypatch.setattr(magnetic_dock, "_is_win32_resize_cursor_active", lambda **_kw: False)
    monkeypatch.setattr(magnetic_dock, "_is_win32_left_mouse_down", lambda **_kw: False)
    return clock, pos


def _make_anchored_right_win(qapp):
    w = _make_dummy_dock_widget("边缘调整测试")
    area = w._magnetic_dock.get_screen_area(force=True)
    sx, sy, sw, sh = area.safe_rect
    w.show()
    w.setGeometry(sx + sw - 480, sy + 80, 480, 320)
    assert w._magnetic_dock.detect_and_snap() == "right"
    w._in_snap_action = False
    w._last_show_time = 0.0
    w._has_hovered_since_show = True
    qapp.processEvents()
    return w


def test_dock_edge_resize_zone_delays_auto_hide_and_extends_on_micro_move(qapp, monkeypatch):
    from PyQt6.QtCore import QPoint

    w = _make_anchored_right_win(qapp)
    try:
        fg = w.frameGeometry()
        clock, pos = _setup_clock_and_cursor(monkeypatch, (fg.center().x(), fg.center().y()))
        ad = w._magnetic_dock
        ad.check_hover()
        assert w.is_hidden_state is False

        # 移到窗口左外侧 6px（处于 16px 边缘调整保护带内）
        pos["pt"] = QPoint(fg.left() - 6, fg.center().y())
        ad.check_hover()
        clock["mono"] += 0.5
        ad.check_hover()
        assert w.is_hidden_state is False
        clock["mono"] += 1.0  # total 1.5s < 2.0s
        ad.check_hover()
        assert w.is_hidden_state is False

        # 在 1.5s 时微调 3px 寻找拖动把手 -> 静止计时重置，再过 1.0s (total 2.5s) 仍不收起
        pos["pt"] = QPoint(fg.left() - 9, fg.center().y())
        ad.check_hover()
        clock["mono"] += 1.0
        ad.check_hover()
        assert w.is_hidden_state is False

        # 静止满 2.0s 后正常收起
        clock["mono"] += 1.05
        ad.check_hover()
        assert w.is_hidden_state is True

        # 恢复并验证 5.0s 上限防死锁：持续微动但无缩放光标超过 5.0s 仍收起
        ad.show_normal_position(from_group_toggle=False)
        w._in_snap_action = False
        w._last_show_time = 0.0
        w._has_hovered_since_show = True
        pos["pt"] = QPoint(fg.left() - 6, fg.center().y())
        ad.check_hover()
        for i in range(1, 12):
            clock["mono"] += 0.5
            pos["pt"] = QPoint(fg.left() - (6 if i % 2 else 9), fg.center().y())
            ad.check_hover()
            if w.is_hidden_state:
                break
        assert w.is_hidden_state is True
    finally:
        w.close()
        w.deleteLater()
        qapp.processEvents()


def test_dock_win32_resize_cursor_prevents_auto_hide_in_cursor_zone(qapp, monkeypatch):
    from PyQt6.QtCore import QPoint
    from tk_gui_modules import magnetic_dock

    w = _make_anchored_right_win(qapp)
    try:
        fg = w.frameGeometry()
        clock, pos = _setup_clock_and_cursor(monkeypatch, (fg.center().x(), fg.center().y()))
        monkeypatch.setattr(magnetic_dock, "_is_win32_resize_cursor_active", lambda **_kw: True)
        ad = w._magnetic_dock
        ad.check_hover()

        # 窗口外侧 18px（22px 缩放光标判定区内）且系统光标为缩放光标 -> 经过 10s 仍不收起
        pos["pt"] = QPoint(fg.left() - 18, fg.center().y())
        for _ in range(10):
            clock["mono"] += 1.0
            ad.check_hover()
            assert w.is_hidden_state is False

        # 远离窗口 60px -> 即便其他窗口触发了缩放光标，也正常按远离窗口收起
        pos["pt"] = QPoint(fg.left() - 60, fg.center().y())
        ad.check_hover()
        assert w.is_hidden_state is False
        clock["mono"] += 1.3
        ad.check_hover()
        assert w.is_hidden_state is True
    finally:
        w.close()
        w.deleteLater()
        qapp.processEvents()


def test_dock_resize_event_and_non_client_activity_grant_grace_period(qapp, monkeypatch):
    from PyQt6.QtCore import QCoreApplication, QEvent, QPoint, QSize
    from PyQt6.QtGui import QResizeEvent

    w = _make_anchored_right_win(qapp)
    try:
        fg = w.frameGeometry()
        clock, pos = _setup_clock_and_cursor(monkeypatch, (fg.center().x(), fg.center().y()))
        ad = w._magnetic_dock
        ad.check_hover()

        # 发送不同尺寸的 QResizeEvent -> normal_geometry 更新 + 1.8s 宽限期生效
        new_size = QSize(w.width() + 40, w.height() + 20)
        old_size = w.size()
        w.resize(new_size)
        QCoreApplication.sendEvent(w, QResizeEvent(new_size, old_size))
        qapp.processEvents()
        assert w.normal_geometry.width() == new_size.width()
        assert w.normal_geometry.height() == new_size.height()

        fg = w.frameGeometry()
        pos["pt"] = QPoint(fg.left() - 8, fg.center().y())
        clock["mono"] += 1.0  # < 1.8s 宽限期内不收起
        ad.check_hover()
        assert w.is_hidden_state is False

        # 发送非客户区移动/按下/释放 -> 宽限期继续生效且 _nc_button_down 正确复位
        QCoreApplication.sendEvent(w, QEvent(QEvent.Type.NonClientAreaMouseMove))
        QCoreApplication.sendEvent(w, QEvent(QEvent.Type.NonClientAreaMouseButtonPress))
        assert ad._nc_button_down is True
        QCoreApplication.sendEvent(w, QEvent(QEvent.Type.NonClientAreaMouseButtonRelease))
        assert ad._nc_button_down is False

        clock["mono"] += 1.0  # < 1.8s 仍不收起
        ad.check_hover()
        assert w.is_hidden_state is False

        # 宽限期过后，_nc_button_down 即使曾残留 True 也在无左键时自愈复位，并在边缘静止满 2.0s 后收起
        ad._nc_button_down = True
        clock["mono"] += 1.0  # 宽限期已过
        ad.check_hover()
        assert ad._nc_button_down is False
        assert w.is_hidden_state is False
        clock["mono"] += 2.05
        ad.check_hover()
        assert w.is_hidden_state is True
    finally:
        w.close()
        w.deleteLater()
        qapp.processEvents()


def test_dock_normal_far_leave_vs_edge_slip_delay_and_timer_interval_invariance(qapp, monkeypatch):
    from PyQt6.QtCore import QPoint

    w = _make_anchored_right_win(qapp)
    try:
        fg = w.frameGeometry()
        clock, pos = _setup_clock_and_cursor(monkeypatch, (fg.center().x(), fg.center().y()))
        ad = w._magnetic_dock

        # 场景1：从窗口中心直接远离至 80px 外（无边缘意图 -> 0.65s 收起）
        ad.check_hover()
        pos["pt"] = QPoint(fg.left() - 80, fg.center().y())
        ad.check_hover()
        clock["mono"] += 0.5
        ad.check_hover()
        assert w.is_hidden_state is False
        clock["mono"] += 0.2  # total 0.7s >= 0.65s
        ad.check_hover()
        assert w.is_hidden_state is True

        # 场景2：先停在窗口内侧边缘 6px 处再滑出至 30px 外（有边缘意图 -> 1.2s 防滑脱）
        ad.show_normal_position(from_group_toggle=False)
        w._in_snap_action = False
        w._last_show_time = 0.0
        w._has_hovered_since_show = True
        pos["pt"] = QPoint(fg.left() + 6, fg.center().y())
        ad.check_hover()
        pos["pt"] = QPoint(fg.left() - 30, fg.center().y())
        ad.check_hover()  # 仅调用一次 (模拟 300ms 间隔)
        clock["mono"] += 0.8
        ad.check_hover()
        assert w.is_hidden_state is False
        clock["mono"] += 0.45  # total 1.25s >= 1.2s
        ad.check_hover()
        assert w.is_hidden_state is True
    finally:
        w.close()
        w.deleteLater()
        qapp.processEvents()


def test_detect_and_snap_respects_win32_left_button_and_skips_redundant_animation(qapp, monkeypatch):
    from tk_gui_modules import magnetic_dock

    w = _make_anchored_right_win(qapp)
    try:
        anim_calls = []
        w.start_slide_animation = lambda *args, **kwargs: anim_calls.append((args, kwargs))

        # Win32 物理左键按下时 detect_and_snap 延后 snap_timer 不抢跑
        monkeypatch.setattr(magnetic_dock, "_is_win32_left_mouse_down", lambda **_kw: True)
        w.anchor_edge = None
        assert w._magnetic_dock.detect_and_snap() is None
        assert w.snap_timer.isActive() is True
        w.snap_timer.stop()

        # 松手后窗口已贴齐右边缘 -> 直接恢复 anchor_edge 与 normal_geometry，不触发滑动动画
        monkeypatch.setattr(magnetic_dock, "_is_win32_left_mouse_down", lambda **_kw: False)
        assert w._magnetic_dock.detect_and_snap() == "right"
        assert w.anchor_edge == "right"
        assert w.normal_geometry == w.geometry()
        assert anim_calls == []
    finally:
        w.close()
        w.deleteLater()
        qapp.processEvents()


def test_signal_dashboard_dock_show_guard_and_edge_resize_alignment(qapp, monkeypatch, dock_config):
    """验证 TK 信号面板对齐 ATS 的 showEvent 保护期、moveEvent 不误清锚点、resizeEvent 防最大化覆盖及边缘延迟收起。"""
    import signal_dashboard_panel as sdp_mod
    from PyQt6.QtCore import QPoint, QRect, QSize
    from PyQt6.QtGui import QMoveEvent, QResizeEvent
    from tk_gui_modules import magnetic_dock

    monkeypatch.setattr(sdp_mod, "WINDOW_CONFIG_FILE", dock_config)
    monkeypatch.setattr(sdp_mod.VolumeDetailsDialog, "_load_stays_on_top", lambda self: False)
    monkeypatch.setattr(sdp_mod.VolumeDetailsDialog, "load_window_position_qt", lambda *a, **k: None)
    monkeypatch.setattr(sdp_mod.SignalDashboardPanel, "load_window_position_qt", lambda *a, **k: None)
    for name in ("_load_alert_history", "_setup_bus_connection", "_save_alert_history",
                 "_save_ui_state", "_restore_ui_state"):
        monkeypatch.setattr(sdp_mod.SignalDashboardPanel, name, lambda *a, **k: None)

    panel = sdp_mod.SignalDashboardPanel()
    try:
        panel.show()
        qapp.processEvents()
        ad = panel._magnetic_dock
        area = ad.get_screen_area()
        sx, sy, sw, sh = area.safe_rect

        # 1. 右侧贴边并隐藏后重新展开：showEvent 不得提前清除 _in_snap_action 保护期
        panel.setGeometry(sx + sw - 500, sy + 60, 500, 360)
        assert panel._detect_and_snap() is None or panel.anchor_edge == "right"
        if panel.anchor_edge != "right":
            ad.detect_and_snap(force_nearest=True)
        assert panel.anchor_edge == "right"
        assert ad.hide_to_edge() is True
        assert panel.is_hidden_state is True

        assert ad.show_normal_position(from_group_toggle=False) is True
        assert panel.is_hidden_state is False
        assert panel._in_snap_action is True
        assert panel.snap_timer.interval() == 350

        # 2. 保护期结束后模拟靠右拖动左边缘放宽（先 Move 再 Resize）：anchor_edge 不清、normal_geometry 同步更新
        panel._in_snap_action = False
        ad._move_guard_until = 0.0
        panel._last_show_time = 0.0
        old_geo = QRect(panel.geometry())
        new_geo = QRect(old_geo.x() - 60, old_geo.y(), old_geo.width() + 60, old_geo.height())
        clock, pos = _setup_clock_and_cursor(monkeypatch, (old_geo.center().x(), old_geo.center().y()))
        ad._resize_grace_until = 0.0
        ad._last_resize_mono = 0.0
        ad._last_nc_activity_mono = 0.0
        ad._last_edge_intent_mono = 0.0
        if ad._move_guard_timer is not None:
            ad._move_guard_timer.stop()
        panel.setGeometry(new_geo)
        qapp.sendEvent(panel, QMoveEvent(new_geo.topLeft(), old_geo.topLeft()))
        qapp.sendEvent(panel, QResizeEvent(new_geo.size(), old_geo.size()))
        qapp.processEvents()
        assert panel.anchor_edge == "right"
        assert panel.normal_geometry == panel.geometry()
        assert panel.snap_timer.isActive() is True

        # 2b. 边缘调整带（外围 16px）与 resize 宽限期 (1.8s) 内不误收起；宽限期过期且远离后时间驱动收起
        fg = panel.frameGeometry()
        pos["pt"] = QPoint(fg.center().x(), fg.center().y())
        ad.check_hover()  # 标记 _has_hovered_since_show = True
        pos["pt"] = QPoint(fg.left() - 10, fg.center().y())  # 外围 16px 边缘调整带
        clock["mono"] += 0.5
        ad.check_hover()
        assert panel.is_hidden_state is False
        # 超过 DOCK_POST_RESIZE_GRACE_SEC(1.8s) + 远离窗口
        clock["mono"] += magnetic_dock.DOCK_POST_RESIZE_GRACE_SEC + 0.1
        pos["pt"] = QPoint(fg.left() - 80, fg.center().y())
        ad.check_hover()
        assert panel.is_hidden_state is False
        clock["mono"] += magnetic_dock.DOCK_EDGE_SLIP_LEAVE_DELAY_SEC + 0.1
        ad.check_hover()
        assert panel.is_hidden_state is True

        # 3. 展开后模拟最大化：moveEvent/resizeEvent 停 snap_timer 且不覆盖 normal_geometry
        assert ad.show_normal_position(from_group_toggle=False) is True
        saved_normal = QRect(panel.normal_geometry)
        panel._in_snap_action = False
        ad._move_guard_until = 0.0
        ad._expected_rect = None
        if ad._move_guard_timer is not None:
            ad._move_guard_timer.stop()
        panel.snap_timer.start(350)
        monkeypatch.setattr(panel, "isMaximized", lambda: True)
        qapp.sendEvent(panel, QMoveEvent(QPoint(sx, sy), saved_normal.topLeft()))
        qapp.sendEvent(panel, QResizeEvent(QSize(sw, sh), saved_normal.size()))
        qapp.processEvents()
        assert panel.snap_timer.isActive() is False
        assert panel.normal_geometry == saved_normal

        # 4. 取消最大化并移至屏幕中央 -> detect_and_snap 干净脱吸
        monkeypatch.setattr(panel, "isMaximized", lambda: False)
        panel.setGeometry(sx + max(80, (sw - 460) // 2), sy + max(80, (sh - 320) // 2), 460, 320)
        qapp.processEvents()
        assert ad.detect_and_snap() is None
        assert panel.anchor_edge is None
    finally:
        panel.close()
        panel.deleteLater()
        qapp.processEvents()


def test_unanchored_window_q_targets_itself_and_auto_snap_sets_hover_flag(qapp, monkeypatch, tmp_path):
    """回归：未贴边磁吸窗口按 Q 必须仅操作自身（绝不劫持其他已贴边分组），且 detect_and_snap 后置 _has_hovered_since_show。"""
    from PyQt6.QtCore import Qt
    from PyQt6.QtGui import QKeyEvent
    from PyQt6.QtWidgets import QMainWindow
    from tk_gui_modules.magnetic_dock import detect_edge_for_rect, get_magnetic_dock_manager

    # 1. detect_edge_for_rect outer_edges 溢出边界仍吸附
    edge, snapped = detect_edge_for_rect(
        (1600, 100, 420, 300),
        (1600, 100, 420, 300),
        (0, 0, 1920, 1040),
        margin=35,
        outer_edges=("left", "right", "top", "bottom"),
    )
    assert edge == "right"
    assert snapped[0] + snapped[2] == 1920

    # 2. w_other 已贴左边并隐藏；w_self 未贴边但更靠近右边 -> 对 w_self 按 Q 仅贴边收起 w_self，不得唤醒 w_other
    w_other = _make_dummy_dock_widget("其他左窗")
    w_self = _make_dummy_dock_widget("加密V3测试")
    host = QMainWindow()
    mgr = get_magnetic_dock_manager()
    try:
        area = w_other._magnetic_dock.get_screen_area()
        sx, sy, sw, sh = area.safe_rect
        w_other.show()
        w_other.setGeometry(sx + 4, sy + 80, 360, 240)
        w_other._detect_and_snap()
        assert w_other.anchor_edge == "left"
        w_other.hide_to_edge()
        assert w_other.is_hidden_state is True

        # w_self 位于屏幕右侧附近但尚未贴边（距右 60px < 距顶 120px）
        w_self.show()
        w_self.setGeometry(sx + sw - 420, sy + 120, 360, 240)
        assert w_self.anchor_edge is None
        ev_q = QKeyEvent(QKeyEvent.Type.KeyPress, Qt.Key.Key_Q, Qt.KeyboardModifier.NoModifier)
        w_self.keyPressEvent(ev_q)
        qapp.processEvents()

        # w_self 被吸附到右侧并收起为把手；w_other 保持左侧隐藏不动
        assert w_self.anchor_edge == "right"
        assert w_self.is_hidden_state is True
        assert w_self._magnetic_dock.handle.isVisible() is True
        assert w_other.anchor_edge == "left"
        assert w_other.is_hidden_state is True

        # detect_and_snap 成功后置 _has_hovered_since_show=True 且更新 _last_active_group
        w_self.show_normal_position()
        w_self._has_hovered_since_show = False
        w_self.setGeometry(sx + sw - 370, sy + 120, 360, 240)
        w_self._detect_and_snap()
        assert w_self.anchor_edge == "right"
        assert w_self._has_hovered_since_show is True
        assert mgr._last_active_group == (area.screen_id, "right")

        # 宿主按 Q 作用于最近激活的右侧分组（w_self），不误控左侧 w_other
        ev_host_q = QKeyEvent(QKeyEvent.Type.KeyPress, Qt.Key.Key_Q, Qt.KeyboardModifier.NoModifier)
        assert mgr.handle_host_key_press(host, ev_host_q) is True
        qapp.processEvents()
        assert w_self.is_hidden_state is False
        assert w_other.is_hidden_state is True
    finally:
        for w in (w_other, w_self, host):
            w.close()
            w.deleteLater()
        qapp.processEvents()




