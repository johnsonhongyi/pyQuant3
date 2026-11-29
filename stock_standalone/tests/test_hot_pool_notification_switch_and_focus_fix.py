# -*- coding: utf-8 -*-
"""
tests/test_hot_pool_notification_switch_and_focus_fix.py
========================================================
专项测试套件：
1. 梯度热榜信号通知开关 UI 复选框、配置加载与原子持久化；
2. 梯度热榜信号通知开关关闭时静音/拦截门禁；
3. Toast 单击异步调度防失焦机制 (先释放 Tool 焦点再唤醒目标窗口)；
4. 梯度热榜 locate_stock_in_table 显式触发股票联动 (force=True)；
5. 梯度热榜表格点击 _on_table_item_clicked 强制联动放行；
6. 过滤条件阻碍或条数超限时 _hp_force_target_code 保底注入定位与联动。
"""

import os
import sys
import pytest
from unittest.mock import MagicMock, patch

from PyQt6.QtCore import Qt, QPoint, QPointF
from PyQt6.QtWidgets import QApplication, QTableWidgetItem, QWidget
from PyQt6.QtGui import QMouseEvent

from ats.alert_notifier import (
    InAppToastWidget,
    activate_and_locate_target_window,
    get_alert_notifier,
)
from ats.ui.fusion_ladder_dialog import (
    FusionLadderDialog,
    is_hot_pool_notification_enabled,
)


@pytest.fixture(scope="module")
def qapp():
    app = QApplication.instance()
    if app is None:
        app = QApplication(sys.argv)
    return app


def test_hot_pool_notification_switch_and_persistence(qapp, monkeypatch, tmp_path):
    """测试 1：梯度热榜通知开关 UI 复选框正确挂载、读取配置并支持持久化。"""
    configs = {}

    def mock_load(key, default=None):
        return configs.get(key, default)

    def mock_save_async(key, value):
        configs[key] = value

    monkeypatch.setattr("ats.ui.fusion_ladder_dialog.load_config_node", mock_load)
    monkeypatch.setattr("ats.ui.fusion_ladder_dialog.save_config_node_async", mock_save_async)

    # 1. 默认状态为 True
    assert is_hot_pool_notification_enabled() is True

    # 2. 创建窗口，复选框初始状态应为 True
    dlg = FusionLadderDialog()
    assert hasattr(dlg, "chk_hp_notify"), "FusionLadderDialog 缺少 chk_hp_notify 通知开关组件！"
    assert dlg.chk_hp_notify.isChecked() is True
    assert "信号通知" in dlg.chk_hp_notify.text()

    # 3. 用户切换关闭通知开关 -> 触发异步持久化
    dlg.chk_hp_notify.setChecked(False)
    assert configs.get("fusion_hot_pool_notify_enabled") is False
    assert is_hot_pool_notification_enabled() is False

    # 4. 用户再次开启通知开关 -> 触发异步持久化
    dlg.chk_hp_notify.setChecked(True)
    assert configs.get("fusion_hot_pool_notify_enabled") is True
    assert is_hot_pool_notification_enabled() is True

    dlg.close()


def test_hot_pool_notification_mute_when_disabled(qapp, monkeypatch):
    """测试 2：当梯度热榜通知开关被关闭时，AlertNotifier.notify_special_signal 与影子状态机均静音拦截。"""
    notifier = get_alert_notifier()
    monkeypatch.setattr("ats.ui.fusion_ladder_dialog.is_hot_pool_notification_enabled", lambda: False)

    # 投递梯度热榜来源的信号，应该直接被拦截返回 False，不进入通知队列
    res = notifier.notify_special_signal(
        code="603366",
        name="日出东方",
        reason="【梯度热榜】日出东方 站上趋势观察",
        source="梯度热榜",
        alert_only=True,
    )
    assert res is False, "梯度热榜通知开关关闭时，应直接拦截投递！"

    # 若 source 为其他，不受该特定开关影响
    monkeypatch.setattr("ats.ui.fusion_ladder_dialog.is_hot_pool_notification_enabled", lambda: True)
    # 当开关重新开启时，允许放行（测试环境下进入队列或被沙箱保护）


def test_toast_click_asynchronous_dispatch_no_focus_loss(qapp, monkeypatch):
    """测试 3：Toast 单击先隐藏/关闭自身释放焦点，再通过 QTimer 调度唤醒目标，杜绝焦点死锁失焦。"""
    scheduled_calls = []

    def mock_single_shot(ms, callback):
        scheduled_calls.append((ms, callback))

    monkeypatch.setattr("PyQt6.QtCore.QTimer.singleShot", mock_single_shot)

    toast = InAppToastWidget("测试标题", "【梯度热榜】测试消息", code="603366")
    toast.show()

    close_called = []
    original_close = toast.close

    def mock_close():
        close_called.append(True)
        return original_close()

    monkeypatch.setattr(toast, "close", mock_close)

    # 模拟鼠标左键在 Toast 上按下并释放（单击事件）
    press_event = QMouseEvent(
        QMouseEvent.Type.MouseButtonPress,
        QPointF(10, 10),
        QPointF(10, 10),
        Qt.MouseButton.LeftButton,
        Qt.MouseButton.LeftButton,
        Qt.KeyboardModifier.NoModifier,
    )
    toast.mousePressEvent(press_event)

    release_event = QMouseEvent(
        QMouseEvent.Type.MouseButtonRelease,
        QPointF(10, 10),
        QPointF(10, 10),
        Qt.MouseButton.LeftButton,
        Qt.MouseButton.LeftButton,
        Qt.KeyboardModifier.NoModifier,
    )
    toast.mouseReleaseEvent(release_event)

    # 断言 1：Toast 自身必须已经调用 close() 释放焦点
    assert len(close_called) > 0, "Toast 在单击后必须先关闭自身！"

    # 断言 2：唤醒目标操作必须被放入 QTimer.singleShot 异步调度队列中
    assert len(scheduled_calls) > 0, "单击后必须通过 QTimer.singleShot 异步调度激活目标！"
    ms, cb = scheduled_calls[0]
    assert ms == 20, f"调度间隔应为 20ms，当前为: {ms}"

    toast.close()


def test_locate_stock_in_table_triggers_linkage(qapp, monkeypatch):
    """测试 4：locate_stock_in_table 必须显式触发股票联动 (force=True)。"""
    dlg = FusionLadderDialog()
    monkeypatch.setattr(dlg, "refresh_hot_pool", lambda: None)
    dlg.tabs.setCurrentIndex(1)

    # 填入测试行
    dlg.tbl_hot_pool.setRowCount(2)
    dlg.tbl_hot_pool.setItem(0, 1, QTableWidgetItem("688178"))
    dlg.tbl_hot_pool.setItem(1, 1, QTableWidgetItem("603366"))

    linked_calls = []

    def mock_link_main_stock(code, name="", force=False):
        linked_calls.append((code, name, force))

    monkeypatch.setattr(dlg, "_link_main_stock", mock_link_main_stock)

    # 调用 locate_stock_in_table 定位 603366
    res = dlg.locate_stock_in_table("603366", auto_popup=False, reason="晋级核心")
    assert res is True, "必须成功定位到 603366！"

    # 断言：必须显式调用了 _link_main_stock，并且 force=True！
    assert len(linked_calls) == 1, "locate_stock_in_table 必须调用 _link_main_stock 联动！"
    code, name, force = linked_calls[0]
    assert code == "603366"
    assert force is True, "联动必须传 force=True 强制放行去重保护！"

    dlg.close()


def test_table_item_clicked_force_link(qapp, monkeypatch):
    """测试 5：表格行点击 _on_table_item_clicked 传 force=True，杜绝防抖导致的无响应。"""
    dlg = FusionLadderDialog()
    monkeypatch.setattr(dlg, "refresh_hot_pool", lambda: None)

    dlg.tbl_hot_pool.setRowCount(1)
    dlg.tbl_hot_pool.setItem(0, 1, QTableWidgetItem("603759"))
    item = dlg.tbl_hot_pool.item(0, 1)

    linked = []
    monkeypatch.setattr(dlg, "_link_main_stock", lambda c, n="", force=False: linked.append((c, n, force)))

    # 用户手动点击表格 item
    dlg._on_table_item_clicked(item)

    assert len(linked) == 1
    code, name, force = linked[0]
    assert code == "603759"
    assert force is True, "用户手动点击表格必须 force=True 确保立即联动！"

    dlg.close()


def test_locate_stock_force_inject_when_hidden_or_limited(qapp, monkeypatch):
    """测试 6：当标的被席位/板块脉冲隐藏或不在当前表格时，自动清除阻碍并保底注入定位。"""
    dlg = FusionLadderDialog()
    dlg.tabs.setCurrentIndex(1)

    # 模拟席位筛选处于非全部席位
    dlg.cb_hp_seat.setCurrentText("👑 核心领涨席")
    # 模拟当前表格为空
    dlg.tbl_hot_pool.setRowCount(0)

    # 模拟刷新热榜时将 603366 渲染进入表格
    def mock_refresh():
        dlg.tbl_hot_pool.setRowCount(1)
        dlg.tbl_hot_pool.setItem(0, 1, QTableWidgetItem("603366"))

    monkeypatch.setattr(dlg, "refresh_hot_pool", mock_refresh)

    linked = []
    monkeypatch.setattr(dlg, "_link_main_stock", lambda c, n="", force=False: linked.append((c, n, force)))

    res = dlg.locate_stock_in_table("603366", auto_popup=False)
    assert res is True, "清除筛选并保底注入后必须定位成功！"

    # 断言席位筛选被自动恢复为全部席位
    assert "全部席位" in dlg.cb_hp_seat.currentText()
    # 断言联动被触发
    assert len(linked) == 1 and linked[0][0] == "603366"

    dlg.close()


def test_set_hot_pool_notification_enabled_and_live_ui_sync(qapp, monkeypatch):
    """测试 7：set_hot_pool_notification_enabled 同步更新内存、存活UI复选框并触发落盘。"""
    from ats.ui.fusion_ladder_dialog import set_hot_pool_notification_enabled

    saved_configs = {}
    monkeypatch.setattr("ats.ui.fusion_ladder_dialog.save_config_node_async", lambda k, v: saved_configs.update({k: v}))

    dlg = FusionLadderDialog()
    assert dlg.chk_hp_notify.isChecked() is True

    # 1. 调用 set_hot_pool_notification_enabled(False)
    set_hot_pool_notification_enabled(False)
    assert is_hot_pool_notification_enabled() is False
    assert dlg.chk_hp_notify.isChecked() is False
    assert saved_configs.get("fusion_hot_pool_notify_enabled") is False

    # 2. 调用 set_hot_pool_notification_enabled(True)
    set_hot_pool_notification_enabled(True)
    assert is_hot_pool_notification_enabled() is True
    assert dlg.chk_hp_notify.isChecked() is True
    assert saved_configs.get("fusion_hot_pool_notify_enabled") is True

    dlg.close()


def test_purge_hot_pool_alerts_and_last_mile_gate(qapp, monkeypatch):
    """测试 8：关闭通知时 AlertNotifier 清除队列中的热榜项；最后一米防御阻断弹窗。"""
    notifier = get_alert_notifier()
    notifier._notify_queue.clear()
    notifier._is_busy = False

    # 压入两条热榜通知和一条龙头突击通知
    item_hp = dict(code="002748", name="世龙实业", reason="【梯度热榜】重新站回趋势", score=90.0, win_rate="85%", parent=None, source="梯度热榜")
    item_alpha = dict(code="600519", name="贵州茅台", reason="突破前高", score=92.0, win_rate="88%", parent=None, source="龙头突击")
    notifier._notify_queue.append(item_hp)
    notifier._notify_queue.append(item_alpha)

    assert len(notifier._notify_queue) == 2

    # 执行 purge_hot_pool_alerts
    notifier.purge_hot_pool_alerts()
    assert len(notifier._notify_queue) == 1
    assert notifier._notify_queue[0]["code"] == "600519", "队列中热榜通知必须被清除，仅保留其他业务通知！"

    # 测试最后一米防御：如果通知已进入 _process_queue，但此时开关关闭，静默丢弃
    notifier._notify_queue.clear()
    notifier._notify_queue.append(item_hp)

    monkeypatch.setattr("ats.ui.fusion_ladder_dialog.is_hot_pool_notification_enabled", lambda: False)
    mock_toast_created = []

    def mock_in_app_toast(*args, **kwargs):
        mock_toast_created.append(args)
        widget = QWidget()
        return widget

    monkeypatch.setattr("ats.alert_notifier.InAppToastWidget", mock_in_app_toast)

    notifier._process_queue()
    # 最后一米门禁拦截，不能创建 Toast
    assert len(mock_toast_created) == 0, "最后一米门禁必须阻断已取出的热榜通知弹窗！"
    notifier.clear_queue()


def test_notification_queue_defers_input_and_keeps_order(qapp, monkeypatch):
    from collections import deque
    from types import SimpleNamespace
    from PyQt6.QtCore import Qt
    import ats.alert_notifier as module

    scheduled, shown = [], []
    buttons = [Qt.MouseButton.LeftButton]
    monkeypatch.setattr(module.QTimer, 'singleShot', lambda delay, callback: scheduled.append((delay, callback)))
    monkeypatch.setattr(module.QApplication, 'mouseButtons', lambda: buttons[0])
    monkeypatch.setattr(module, 'InAppToastWidget', lambda *args, **kwargs: shown.append(args) or object())
    obj = SimpleNamespace(_notify_queue=deque(), _is_busy=False, _current_toast=None,
                          tray_icon=None, is_toast_enabled=lambda: True,
                          _on_current_item_finished=lambda: None)
    obj._process_queue = lambda: module.AlertNotifier._process_queue(obj)
    enqueue = lambda title: module.AlertNotifier._enqueue_notification_item(
        obj, {'type': 'info', 'title': title, 'message': 'test', 'duration_ms': 1000})
    enqueue('first')
    enqueue('second')
    assert not shown and len(scheduled) == 1
    scheduled.pop(0)[1]()
    assert not shown and len(obj._notify_queue) == 2 and scheduled[0][0] == 100
    buttons[0] = Qt.MouseButton.NoButton
    scheduled.pop(0)[1]()
    assert len(shown) == 1 and shown[0][0] == 'first'
    assert len(obj._notify_queue) == 1 and obj._notify_queue[0]['title'] == 'second'


def test_consume_hot_pool_alerts_preserves_fresh_keys_when_disabled(qapp, monkeypatch):
    """测试 9：通知关闭期间不把鲜活告警置为已见，重新开启后能敏捷放行。"""
    import time
    from ats.fusion.hot_pool import HotPoolState
    from ats.ui.fusion_ladder_dialog import set_hot_pool_notification_enabled

    dlg = FusionLadderDialog()
    dlg._enable_cross_process_toast = True
    dlg._hot_pool_initialized = True
    hp_state = HotPoolState()
    now = time.time()
    today = time.strftime("%Y-%m-%d")

    # 构造一条新鲜告警 (ts 略大于 started)
    alert = {
        "trade_date": today,
        "code": "002748",
        "name": "世龙实业",
        "transition": "REARMED",
        "pulse_id": "p1",
        "reason": "structure_reclaim",
        "ts": now + 0.1,
        "watch_score": 90.0,
    }
    hp_state.alerts_log.append(alert)

    notified = []
    mock_notifier = MagicMock()
    mock_notifier.notify_special_signal.side_effect = lambda **kw: notified.append(kw)
    monkeypatch.setattr("ats.alert_notifier.get_alert_notifier", lambda: mock_notifier)

    # 1. 开关关闭期间消费：不弹窗，且不能将 key 永久标记为已见
    set_hot_pool_notification_enabled(False)
    dlg._consume_hot_pool_alerts(hp_state, used_in_process_ssot=False, day=today)
    assert len(notified) == 0, "开关关闭时绝对不能投递通知！"
    key = (today, "002748", "REARMED", "p1")
    assert key not in getattr(dlg, "_seen_hot_pool_alert_keys", set()), "关闭期间鲜活信号不能被加入 seen 永久屏蔽！"

    # 2. 开关重新开启后再次消费：鲜活信号顺利被放行投递
    set_hot_pool_notification_enabled(True)
    dlg._consume_hot_pool_alerts(hp_state, used_in_process_ssot=False, day=today)
    assert len(notified) == 1, "开关重新开启后，鲜活热榜信号应被正常放行投递！"
    assert notified[0]["code"] == "002748"

    dlg.close()


def test_desktop_header_sort_pages_and_mouse_navigation(qapp, monkeypatch):
    """真实 Qt 窗口：表头排序覆盖全结果，鼠标翻页、跳页、首页和筛选联动。"""
    import time
    from PyQt6.QtCore import QPoint, Qt
    from PyQt6.QtTest import QTest
    from PyQt6.QtWidgets import QAbstractItemView
    from ats.fusion.hot_pool import HotPoolState, StockSeatState
    from ats.ui import fusion_ladder_dialog as ui

    monkeypatch.setattr(ui, "load_config_node", lambda key, default=None: {
        "limit": 2, "seat": 1, "quality": "all", "equity_only": True,
        "exclude_chasing": False,
    } if key == "fusion_hot_pool_filters" else default)
    monkeypatch.setattr(ui, "save_config_node_async", lambda *args: None)
    monkeypatch.setattr(FusionLadderDialog, "_refresh_replay_days", lambda self: None)
    monkeypatch.setattr(FusionLadderDialog, "_startup_init_scan", lambda self: None)
    monkeypatch.setattr(FusionLadderDialog, "refresh_live", lambda self: None)
    dlg = FusionLadderDialog()
    monkeypatch.setattr(dlg, "_start_hot_pool_poll", lambda *args: None)
    monkeypatch.setattr(dlg, "_consume_hot_pool_alerts", lambda *args: None)
    now = time.time()
    day = dlg.cmb_day.currentText().strip()
    state = HotPoolState()
    state.current_trade_date = day
    state.last_valid_ts = now
    for number, score in enumerate((30, 10, 50, 20, 40), 1):
        st = StockSeatState(code=f"{number:06d}", trade_date=day, seat="CORE_LEADER")
        st.price = 10 + number
        st.last_valid_ts = now
        st.watch_score = score
        st.evidence = {"last_quote_ts": now, "freshness": "same_day"}
        state.seats[st.code] = st
    dlg._hot_pool_loaded_snapshot = (day, dlg.log_dir, state, False)
    dlg.resize(1450, 850)
    dlg.show()
    dlg.tabs.setCurrentIndex(1)
    qapp.processEvents()
    dlg.refresh_hot_pool()
    qapp.processEvents()
    table = dlg.tbl_hot_pool
    next_btn, page, home = dlg._hp_pager
    assert all(w.isVisible() and w.width() > 0 for w in (next_btn, page, home))
    assert next_btn.geometry().right() < page.geometry().left()
    assert page.geometry().right() < home.geometry().left()
    assert page.count() == 3
    header = table.horizontalHeader()
    table.setHorizontalScrollMode(QAbstractItemView.ScrollMode.ScrollPerPixel)
    table.horizontalScrollBar().setValue(max(0, header.sectionPosition(5) + header.sectionSize(5) - header.viewport().width()))
    x = header.sectionViewportPosition(5) + header.sectionSize(5) // 2
    assert 0 <= x < header.viewport().width()
    QTest.mouseClick(header.viewport(), Qt.MouseButton.LeftButton, pos=QPoint(x, header.height() // 2))
    qapp.processEvents()
    codes = lambda: [table.item(i, 1).text() for i in range(table.rowCount())]
    assert codes() == ["000002", "000004"]
    QTest.mouseClick(next_btn, Qt.MouseButton.LeftButton)
    assert codes() == ["000001", "000005"]
    # Windows 原生下拉弹窗不一定接受 QTest 注入，选择项直接触发相同信号。
    page.setCurrentIndex(2)
    qapp.processEvents()
    assert codes() == ["000003"]
    QTest.mouseClick(home, Qt.MouseButton.LeftButton)
    assert codes() == ["000002", "000004"]
    QTest.mouseClick(header.viewport(), Qt.MouseButton.LeftButton, pos=QPoint(x, header.height() // 2))
    assert codes() == ["000003", "000005"]
    QTest.mouseClick(header.viewport(), Qt.MouseButton.LeftButton, pos=QPoint(x, header.height() // 2))
    assert codes() == ["000002", "000004"]
    sort_box = dlg._hp_filter_widgets["sort"]
    sort_box.activated.emit(sort_box.currentIndex())
    assert dlg._hp_header_sort is None and codes() == ["000003", "000005"]
    table.horizontalScrollBar().setValue(0)
    code_x = header.sectionViewportPosition(1) + header.sectionSize(1) // 2
    QTest.mouseClick(header.viewport(), Qt.MouseButton.LeftButton, pos=QPoint(code_x, header.height() // 2))
    assert codes() == ["000001", "000002"]
    QTest.mouseClick(next_btn, Qt.MouseButton.LeftButton)
    assert codes() == ["000003", "000004"]
    QTest.mouseClick(header.viewport(), Qt.MouseButton.LeftButton, pos=QPoint(code_x, header.height() // 2))
    assert codes() == ["000005", "000004"]
    QTest.mouseClick(next_btn, Qt.MouseButton.LeftButton)
    assert dlg._hp_page == 1
    dlg.ed_search.setText("00000")
    assert dlg._hp_page == 0 and page.count() == 3
    dlg.ed_search.clear()
    dlg.resize(960, 700)
    qapp.processEvents()
    assert all(w.isVisible() and w.width() > 0 for w in (next_btn, page, home))
    pager_rect = home.parentWidget().rect()
    assert all(pager_rect.contains(w.geometry()) for w in (next_btn, page, home))
    dlg._hp_filter_widgets["query"].setText("000001")
    dlg._flush_hot_pool_options()
    assert dlg._hp_page == 0 and page.count() == 1 and codes() == ["000001"]
    dlg._hp_options_timer.stop()
    dlg.close()


def test_toast_click_never_raises_ats_main_window(qapp, monkeypatch):
    """验证点击语音报警弹窗（龙头突击/每日天梯/梯度热榜/主窗信号）只唤醒详情窗口，绝不拉起或置前 ATSMainWindow。"""
    from PyQt6.QtWidgets import QWidget

    main_raised = []

    class ATSMainWindow(QWidget):
        def __init__(self):
            super().__init__(None)
            self.located = []
            self.daily_limit_up_dialog = None
            self.hot_sector_dialog = None

        def showNormal(self):
            main_raised.append("showNormal")

        def show(self):
            main_raised.append("show")

        def raise_(self):
            main_raised.append("raise_")

        def activateWindow(self):
            main_raised.append("activateWindow")

        def locate_stock_in_tree(self, code, auto_popup=False):
            self.located.append((code, auto_popup))

    class DailyLimitUpDialog(QWidget):
        def __init__(self):
            super().__init__(None)
            self.located = []

        def locate_stock_in_table(self, code, auto_popup=False, reason=""):
            self.located.append((code, auto_popup, reason))

    class HotSectorLeaderboardDialog(QWidget):
        def __init__(self):
            super().__init__(None)
            self.located = []

        def locate_stock_in_table(self, code, auto_popup=False):
            self.located.append((code, auto_popup))

    main_win = ATSMainWindow()
    ladder_dlg = DailyLimitUpDialog()
    leader_dlg = HotSectorLeaderboardDialog()

    # 1. Toast 默认带 WindowDoesNotAcceptFocus，避免点击/关闭产生焦点真空激活主窗
    toast = InAppToastWidget("⭐ 每日天梯", "【逻辑】: 测试", code="600519", parent=None, source="每日天梯")
    assert bool(toast.windowFlags() & Qt.WindowType.WindowDoesNotAcceptFocus)
    assert toast.source_text == "每日天梯"
    toast.close()

    # 2. 即使 parent 误传入 ATSMainWindow 或 None，source="每日天梯" 仍精确路由到 DailyLimitUpDialog，不拉起主窗
    activate_and_locate_target_window(main_win, "600519", "双加速", source="每日天梯")
    assert ladder_dlg.located == [("600519", True, "双加速")]
    assert main_raised == []

    # 3. source="龙头突击" 精确路由到 HotSectorLeaderboardDialog（修正类名拼写后），不拉起主窗
    activate_and_locate_target_window(None, "000001", "龙头先手", source="龙头突击")
    assert leader_dlg.located == [("000001", True)]
    assert main_raised == []

    # 4. 即便目标确为 ATSMainWindow（如主窗触发的赛马/通达信详情弹窗），仅静默定位并弹出 StockDetailDialog，绝不拉起主窗
    activate_and_locate_target_window(main_win, "300750", "赛马异动", source="")
    assert main_win.located == [("300750", True)]
    assert main_raised == []

    # 5. DragonLeaderMonitorDialog 与主窗口 Win32 Owner 解耦
    from ats.ui.dragon_monitor import DragonLeaderMonitorDialog
    monkeypatch.setattr(DragonLeaderMonitorDialog, "_save_window_states", lambda self, **kw: None)
    dragon_dlg = DragonLeaderMonitorDialog(parent=main_win)
    dragon_dlg.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose, False)
    assert dragon_dlg.parent() is None
    assert getattr(dragon_dlg, "_py_parent", None) is main_win
    dragon_dlg.close()

    leader_dlg.close()
    ladder_dlg.close()
    main_win.close()
    qapp.processEvents()
