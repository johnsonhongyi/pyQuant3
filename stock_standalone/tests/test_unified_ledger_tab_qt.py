# -*- coding: utf-8 -*-
"""tests/test_unified_ledger_tab_qt.py — 统一主卡与红黑榜共享 Qt 面板只读渲染、持久化、滚轮横移与联动测试"""

from __future__ import annotations

import os
import sys
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from PyQt6.QtCore import QPoint, QPointF, Qt
from PyQt6.QtGui import QWheelEvent
from PyQt6.QtWidgets import QApplication

from ats.ui.styles import flush_config_writer
from ats.ui.unified_ledger_tab import (
    UnifiedLedgerTabWidget,
    extract_live_quotes_from_df,
    format_card_summary_and_badges,
)


def test_format_card_summary_and_badges_chinese_first():
    disp, tip = format_card_summary_and_badges(
        summary="联合化学 顶部信号(65分): 冲高回落6.3%,十字星",
        badges=["auction_high_open", "top_signal", "bull_trap_exit"],
        stock_name="联合化学",
    )
    assert disp.startswith("顶部信号(65分): 冲高回落6.3%,十字星")
    assert "共振(3): 竞价高开, 顶部信号, 诱多离场" in disp
    assert "auction_high_open" in tip


def test_unified_ledger_tab_render_filter_click_and_wheel(tmp_path):
    app = QApplication.instance() or QApplication([])
    assert app is not None

    cfg_path = tmp_path / "unified_ledger_layout.json"
    w = UnifiedLedgerTabWidget(
        db_path=tmp_path / "unified_ledger.db",
        auto_refresh_ms=0,
        persist_prefix="test_ul",
        layout_config_path=cfg_path,
    )
    w.resize(760, 480)
    w.show()
    app.processEvents()

    clicked = []
    w.code_clicked.connect(lambda c, n: clicked.append((c, n)))

    payload = {
        "cards_dto": {
            "trade_date": "2026-11-26",
            "total_events": 3,
            "total_stocks": 2,
            "cards": [
                {
                    "code": "600001",
                    "name": "龙头甲",
                    "priority_tier": "P1_ACTION",
                    "primary_signal": "AUCTION_SNIPER",
                    "event_count": 2,
                    "price": 12.34,
                    "time_str": "09:26:00",
                    "confluence_badges": ["AUCTION_SNIPER", "open_is_low", "strong_auction_open"],
                    "summary": "龙头甲 早盘竞价强结构放量突破分时均线且板块多股协同持续走高" * 3,
                },
                {
                    "code": "000002",
                    "name": "观察乙",
                    "priority_tier": "P2_WATCH",
                    "primary_signal": "gap_up",
                    "event_count": 1,
                    "price": 8.50,
                    "time_str": "10:01:00",
                    "confluence_badges": ["gap_up"],
                    "summary": "高开回落谨慎观察",
                },
            ],
        },
        "scorecard": [
            {
                "route_id": "live_strategy:open_is_low",
                "recommended_tier": "P1_ACTION",
                "sample_count": 26,
                "win_rate": 0.615,
                "avg_t1_high_pct": 4.2,
                "avg_t1_close_pct": 1.60,
                "avg_t3_close_pct": 2.76,
                "profit_factor": 1.38,
            }
        ],
        "ingest_stats": {"inserted": 2},
    }

    w.render_payload(payload)
    app.processEvents()
    assert w.tbl_cards.rowCount() == 2
    assert w.tbl_scorecard.rowCount() == 1
    assert "2026-11-26" in w.lbl_status.text()
    assert "Spool+2" in w.lbl_status.text()
    # 验证第 9 列中文摘要置前
    cell_txt = w.tbl_cards.item(0, 9).text()
    assert cell_txt.startswith("早盘竞价强结构")
    assert "共振(3): 竞价狙击, 开盘即低, 强力竞价" in cell_txt

    # 验证横向滚动条已生成且 Shift+滚轮 可向右滚动查看长摘要
    hbar = w.tbl_cards.horizontalScrollBar()
    assert hbar.maximum() > 0
    before_scroll = hbar.value()
    wheel_ev = QWheelEvent(
        QPointF(300.0, 20.0),
        QPointF(300.0, 20.0),
        QPoint(0, 0),
        QPoint(0, -120),
        Qt.MouseButton.NoButton,
        Qt.KeyboardModifier.ShiftModifier,
        Qt.ScrollPhase.NoScrollPhase,
        False,
    )
    handled = w.tbl_cards._hwheel_filter.eventFilter(w.tbl_cards.viewport(), wheel_ev)
    assert handled is True
    assert hbar.value() > before_scroll

    # 验证关键词过滤
    assert w.apply_text_filter("观察乙") == 1
    assert w.tbl_cards.isRowHidden(0) is True
    assert w.tbl_cards.isRowHidden(1) is False
    assert w.apply_text_filter("") == 2

    # 验证单击主卡 & 点击红黑榜联动过滤
    w._on_card_item_activated(w.tbl_cards.item(0, 0))
    assert clicked == [("600001", "龙头甲")]

    w._on_scorecard_row_clicked(w.tbl_scorecard.item(0, 0))
    assert w._selected_route == "live_strategy:open_is_low"
    assert w.btn_clear_route.isHidden() is False
    w._on_scorecard_row_clicked(w.tbl_scorecard.item(0, 0))
    assert w._selected_route == ""
    assert w.btn_clear_route.isHidden() is True
    w.close()


def test_unified_ledger_tab_persists_column_widths_across_instances(tmp_path):
    app = QApplication.instance() or QApplication([])
    assert app is not None

    cfg_path = tmp_path / "unified_ledger_layout.json"
    w1 = UnifiedLedgerTabWidget(
        db_path=tmp_path / "unified_ledger.db",
        auto_refresh_ms=0,
        persist_prefix="persist_check",
        layout_config_path=cfg_path,
    )
    w1.resize(900, 520)
    w1.show()
    app.processEvents()

    # 用户手动调整上下两张表多列列宽
    w1.tbl_cards.setColumnWidth(0, 111)
    w1.tbl_cards.setColumnWidth(3, 215)
    w1.tbl_cards.setColumnWidth(9, 640)
    w1.tbl_scorecard.setColumnWidth(0, 333)
    w1.tbl_scorecard.setColumnWidth(2, 99)
    app.processEvents()
    w1.save_layout_state(sync=True)
    flush_config_writer(timeout_sec=2.0)
    w1.close()

    # 重建新实例后自动恢复持久化列宽，且 render_payload 刷新数据后绝不改回默认宽
    w2 = UnifiedLedgerTabWidget(
        db_path=tmp_path / "unified_ledger.db",
        auto_refresh_ms=0,
        persist_prefix="persist_check",
        layout_config_path=cfg_path,
    )
    w2.resize(900, 520)
    w2.show()
    app.processEvents()
    w2.render_payload({"cards_dto": {"trade_date": "2026-11-26", "cards": []}, "scorecard": []})
    app.processEvents()

    assert w2.tbl_cards.columnWidth(0) == 111
    assert w2.tbl_cards.columnWidth(3) == 215
    assert w2.tbl_cards.columnWidth(9) == 640
    assert w2.tbl_scorecard.columnWidth(0) == 333
    assert w2.tbl_scorecard.columnWidth(2) == 99
    w2.close()


def test_unified_ledger_tab_key_nav_and_context_menu(tmp_path, monkeypatch):
    from PyQt6.QtCore import QEvent
    from PyQt6.QtGui import QKeyEvent
    from PyQt6.QtWidgets import QMenu

    app = QApplication.instance() or QApplication([])
    assert app is not None

    w = UnifiedLedgerTabWidget(
        db_path=tmp_path / "unified_ledger.db",
        auto_refresh_ms=0,
        persist_prefix="nav_test",
        layout_config_path=tmp_path / "nav_layout.json",
    )
    w.resize(800, 500)
    w.show()
    app.processEvents()

    clicked = []
    dbl_clicked = []
    w.code_clicked.connect(lambda c, n: clicked.append((c, n)))
    w.code_double_clicked.connect(lambda c, n: dbl_clicked.append((c, n)))

    w.render_payload({
        "cards_dto": {
            "trade_date": "2026-11-26",
            "total_events": 2,
            "total_stocks": 2,
            "cards": [
                {"code": "600001", "name": "龙头甲", "priority_tier": "P1_ACTION", "primary_signal": "open_is_low", "event_count": 1, "price": 10.0, "time_str": "09:31:00", "confluence_badges": ["open_is_low"], "summary": "强结构"},
                {"code": "000002", "name": "跟随乙", "priority_tier": "P2_WATCH", "primary_signal": "ALERT", "event_count": 1, "price": 8.0, "time_str": "10:00:00", "confluence_badges": ["ALERT"], "summary": "观察"},
            ],
        },
        "scorecard": [
            {"route_id": "live_strategy:open_is_low", "recommended_tier": "P1_ACTION", "sample_count": 26, "win_rate": 0.615, "avg_t1_high_pct": 4.2, "avg_t1_close_pct": 1.6, "avg_t3_close_pct": 2.76, "profit_factor": 1.38},
            {"route_id": "live_strategy:top_signal", "recommended_tier": "P0_PROTECT", "sample_count": 84, "win_rate": 0.512, "avg_t1_high_pct": 3.9, "avg_t1_close_pct": -0.83, "avg_t3_close_pct": -2.82, "profit_factor": 0.89},
        ],
    })
    app.processEvents()

    # 1. 上表：上下键移动当前行 -> 自动触发 code_clicked；回车 -> 触发 code_double_clicked
    w.tbl_cards.setCurrentCell(0, 0)
    app.processEvents()
    w.tbl_cards.setCurrentCell(1, 0)
    ev_down = QKeyEvent(QEvent.Type.KeyPress, Qt.Key.Key_Down, Qt.KeyboardModifier.NoModifier)
    w._cards_key_nav.eventFilter(w.tbl_cards, ev_down)
    app.processEvents()
    assert ("000002", "跟随乙") in clicked

    ev_enter = QKeyEvent(QEvent.Type.KeyPress, Qt.Key.Key_Return, Qt.KeyboardModifier.NoModifier)
    w._cards_key_nav.eventFilter(w.tbl_cards, ev_enter)
    assert ("000002", "跟随乙") in dbl_clicked

    # 2. 下表：上下键切换红黑榜 -> 防抖联动更新路径过滤；Esc 一键清除过滤
    w.tbl_scorecard.setCurrentCell(1, 0)
    w._on_scorecard_nav_changed(1, immediate=True)
    assert w._selected_route == "live_strategy:top_signal"
    assert w.btn_clear_route.isHidden() is False

    ev_esc = QKeyEvent(QEvent.Type.KeyPress, Qt.Key.Key_Escape, Qt.KeyboardModifier.NoModifier)
    assert w._scorecard_key_nav.eventFilter(w.tbl_scorecard, ev_esc) is True
    assert w._selected_route == ""

    # 3. 宿主右键菜单注入派发 & 下表红黑榜右键菜单安全构造
    dispatched_pos = []
    w.install_cards_context_menu(lambda p: dispatched_pos.append((p.x(), p.y())))
    w._on_cards_context_menu_dispatch(QPoint(12, 18))
    assert dispatched_pos == [(12, 18)]

    menu_actions = []
    monkeypatch.setattr(QMenu, "exec", lambda self_menu, *_args: menu_actions.extend(a.text() for a in self_menu.actions() if a.text()))
    row_rect = w.tbl_scorecard.visualItemRect(w.tbl_scorecard.item(0, 0))
    w._on_scorecard_context_menu(row_rect.center())
    assert any("筛选查看" in t for t in menu_actions)
    assert any("复制信号路径" in t for t in menu_actions)
    w.close()


def test_fusion_ladder_link_stock_and_context_menu_audit(monkeypatch):
    from ats.ui.fusion_ladder_dialog import FusionLadderDialog
    from PyQt6.QtWidgets import QMenu, QTableWidget, QTableWidgetItem, QWidget

    app = QApplication.instance() or QApplication([])
    assert app is not None

    # 轻量验证 link_stock 兼容方法与 _on_table_context_menu 的 "查看个股详情" 动作绝不触发 AttributeError
    dlg = FusionLadderDialog.__new__(FusionLadderDialog)
    QWidget.__init__(dlg)
    linked = []
    clicked_detail = []

    class _FakeMain:
        def link_stock(self, code, name, force=False):
            linked.append((code, name, force))

        def on_stock_clicked(self, code, name, info):
            clicked_detail.append((code, name, info))

    dlg._get_main_app = lambda: _FakeMain()
    dlg._set_status = lambda *_a, **_kw: None
    dlg.fav_manager = None
    dlg._on_click_limit_up = lambda: None
    dlg._on_click_hot_sector = lambda: None
    dlg._on_click_miner = lambda: None
    dlg.open_sbc_chart = lambda *_a, **_kw: None

    # 1. link_stock 入口存在且正确转发
    dlg.link_stock("600001", "龙头甲")
    assert linked == [("600001", "龙头甲", True)]

    # 2. 触发右键菜单里的 "查看 ... 个股详情" 动作，验证无 AttributeError
    tbl = QTableWidget(1, 2)
    tbl.setHorizontalHeaderLabels(["代码", "名称"])
    tbl.setItem(0, 0, QTableWidgetItem("002418"))
    tbl.setItem(0, 1, QTableWidgetItem("康盛股份"))

    captured_actions = []

    def _fake_exec(self_menu, *_args):
        captured_actions.extend(self_menu.actions())

    monkeypatch.setattr(QMenu, "exec", _fake_exec)
    rect = tbl.visualItemRect(tbl.item(0, 0))
    dlg._on_table_context_menu(tbl, rect.center())
    detail_act = next(a for a in captured_actions if "个股详情" in a.text())
    detail_act.trigger()
    assert ("002418", "康盛股份", True) in linked
    assert ("002418", "康盛股份", {}) in clicked_detail


def test_signal_dashboard_panel_unified_tab_dna_and_search(tmp_path):
    from signal_dashboard_panel import SignalDashboardPanel
    from PyQt6.QtWidgets import QLineEdit, QLabel, QTabWidget, QWidget

    app = QApplication.instance() or QApplication([])
    assert app is not None

    panel = SignalDashboardPanel.__new__(SignalDashboardPanel)
    QWidget.__init__(panel)
    ul_tab = UnifiedLedgerTabWidget(
        db_path=tmp_path / "unified_ledger.db",
        auto_refresh_ms=0,
        persist_prefix="sd_test",
        layout_config_path=tmp_path / "sd_layout.json",
    )
    ul_tab.render_payload({
        "cards_dto": {
            "trade_date": "2026-11-26",
            "cards": [
                {"code": "600519", "name": "贵州茅台", "priority_tier": "P1_ACTION", "primary_signal": "open_is_low", "event_count": 1, "price": 1500.0, "time_str": "09:31:00", "confluence_badges": ["open_is_low"], "summary": "强结构"},
            ],
        },
        "scorecard": [],
    })
    tabs = QTabWidget()
    tabs.addTab(ul_tab, "🎯 统一主卡/红黑榜")
    panel.tabs = tabs
    panel.unified_ledger_tab = ul_tab
    panel.search_input = QLineEdit("600519")
    panel.status_label = QLabel()

    # 1. _refresh_signal_query 直接在统一主卡上极速过滤
    panel._refresh_signal_query()
    assert "1 只" in panel.status_label.text()

    # 2. _run_dna_audit_selected 识别 UnifiedLedgerTabWidget 并透传给 parent_app._run_dna_audit_batch
    audited = []

    class _FakeParentApp:
        def _run_dna_audit_batch(self, code_to_name):
            audited.append(dict(code_to_name))

    panel.parent_app = _FakeParentApp()
    panel._run_dna_audit_selected()
    assert audited == [{"600519": "贵州茅台"}]

    # 3. 手动点击同步刷新按钮 -> 立即禁用与提示 "同步刷新中"，渲染完成后恢复按钮并显示带时间戳 ✅ 已同步
    called_force = []

    def _spy_refresh(ingest=False, force=False):
        called_force.append((ingest, force))

    ul_tab.refresh_async = _spy_refresh
    ul_tab._on_manual_refresh_clicked()
    assert called_force == [(True, True)]
    assert ul_tab.btn_refresh.isEnabled() is False
    assert "同步刷新中" in ul_tab.btn_refresh.text()
    assert "正在强制归并" in ul_tab.lbl_status.text()

    ul_tab.render_payload({
        "cards_dto": {"trade_date": "2026-11-26", "total_events": 2, "total_stocks": 1, "cards": []},
        "scorecard": [],
        "ingest_stats": {"inserted": 1},
        "sync_stats": {"inserted": 2},
        "manual": True,
        "elapsed_ms": 18,
    })
    assert ul_tab.btn_refresh.isEnabled() is True
    assert ul_tab.btn_refresh.text() == "🔄 同步并刷新"
    assert "已同步(+3, 18ms)" in ul_tab.lbl_status.text()

    # 4. 校验表头为“触发价”且能正确格式化显示正值价格，后台日期切换自动补价无异常
    assert ul_tab.tbl_cards.horizontalHeaderItem(5).text() == "触发价"
    ul_tab.render_payload({
        "cards_dto": {
            "trade_date": "2026-09-15",
            "total_events": 1,
            "total_stocks": 1,
            "cards": [
                {"code": "002084", "name": "海鸥住工", "priority_tier": "P0_PROTECT", "primary_signal": "bull_trap_exit", "event_count": 1, "price": 5.19, "time_str": "14:59:25", "confluence_badges": ["bull_trap_exit"], "summary": "冲高回落"},
            ],
        },
        "scorecard": [],
        "manual": True,
        "repair_updated": 1,
        "elapsed_ms": 12,
    })
    assert ul_tab.tbl_cards.item(0, 5).text() == "5.19"
    assert "补价1" in ul_tab.lbl_status.text()
    ul_tab.close()


def test_extract_live_quotes_from_df_handles_index_column_and_edge_cases():
    import pandas as pd

    df_idx = pd.DataFrame(
        [
            {"trade": 11.0, "price": 10.5, "percent": 3.5},
            {"trade": 0.0, "price": 0.0, "close": 9.8, "pct": -1.2},
            {"trade": float("nan"), "price": float("nan"), "close": 0.0},
            {"trade": 22.2, "price": 22.0, "percent": 5.0},
            {"trade": 99.9, "price": 99.0, "percent": 1.0},  # 重复索引只取首行
        ],
        index=["600001", "000002", "300003", "600888", "600888"],
    )
    res = extract_live_quotes_from_df(df_idx, ["600001", "000002", "300003", "600888", "999999"])
    assert res["600001"] == {"price": 11.0, "day_pct": 3.5}
    assert res["000002"] == {"price": 9.8, "day_pct": -1.2}
    assert "300003" not in res
    assert res["600888"] == {"price": 22.2, "day_pct": 5.0}
    assert "999999" not in res

    # code 列回退（含 sh/sz 前缀）
    df_col = pd.DataFrame(
        [{"code": "000001", "price": 12.45, "change_pct": 2.1}],
        index=[0],
    )
    res_col = extract_live_quotes_from_df(df_col, ["sz000001"])
    assert res_col["000001"] == {"price": 12.45, "day_pct": 2.1}


def test_unified_ledger_tab_live_price_and_since_pct_display(tmp_path):
    import pandas as pd

    app = QApplication.instance() or QApplication([])
    assert app is not None

    live_df = pd.DataFrame(
        [
            {"trade": 11.00, "percent": 3.50},
            {"trade": 9.50, "percent": -2.10},
            {"trade": 20.00, "percent": 1.25},
        ],
        index=["600001", "000002", "300003"],
    )
    w = UnifiedLedgerTabWidget(
        db_path=tmp_path / "unified_ledger.db",
        auto_refresh_ms=0,
        persist_prefix="live_pct_test",
        layout_config_path=tmp_path / "live_pct_layout.json",
        df_provider=lambda: live_df,
    )
    w.render_payload({
        "cards_dto": {
            "trade_date": "2026-10-09",
            "total_events": 4,
            "total_stocks": 4,
            "cards": [
                {"code": "600001", "name": "涨股甲", "priority_tier": "P1_ACTION", "primary_signal": "open_is_low", "event_count": 1, "price": 10.00, "time_str": "09:35:00", "confluence_badges": ["open_is_low"], "summary": "主升"},
                {"code": "000002", "name": "跌股乙", "priority_tier": "P0_PROTECT", "primary_signal": "top_signal", "event_count": 1, "price": 10.00, "time_str": "14:50:00", "confluence_badges": ["top_signal"], "summary": "顶部"},
                {"code": "300003", "name": "无触发价丙", "priority_tier": "P2_WATCH", "primary_signal": "ALERT", "event_count": 1, "price": 0.0, "time_str": "11:00:00", "confluence_badges": ["ALERT"], "summary": "观察"},
                {"code": "600999", "name": "不在DF丁", "priority_tier": "P2_WATCH", "primary_signal": "ALERT", "event_count": 1, "price": 15.00, "time_str": "13:00:00", "confluence_badges": ["ALERT"], "summary": "缺失"},
            ],
        },
        "scorecard": [],
    })
    headers = [w.tbl_cards.horizontalHeaderItem(i).text() for i in range(w.tbl_cards.columnCount())]
    assert headers[:9] == ["代码", "名称", "分级", "主信号", "共振数", "触发价", "现价", "距今涨跌%", "时间"]
    assert w.tbl_cards.item(0, 6).text() == "11.00"
    assert w.tbl_cards.item(0, 7).text() == "+10.00%"
    assert w.tbl_cards.item(0, 7).foreground().color().name().upper() == "#FF5252"
    assert "今日涨跌幅(df): +3.50%" in w.tbl_cards.item(0, 7).toolTip()

    assert w.tbl_cards.item(1, 6).text() == "9.50"
    assert w.tbl_cards.item(1, 7).text() == "-5.00%"
    assert w.tbl_cards.item(1, 7).foreground().color().name().upper() == "#00E676"

    assert w.tbl_cards.item(2, 5).text() == "--"
    assert w.tbl_cards.item(2, 6).text() == "20.00"
    assert w.tbl_cards.item(2, 7).text() == "--"

    assert w.tbl_cards.item(3, 5).text() == "15.00"
    assert w.tbl_cards.item(3, 6).text() == "--"
    assert w.tbl_cards.item(3, 7).text() == "--"
    w.close()


def test_host_df_providers_and_legacy_layout_migration(tmp_path):
    import json
    from types import SimpleNamespace
    import pandas as pd
    from PyQt6.QtWidgets import QWidget
    from signal_dashboard_panel import SignalDashboardPanel
    from ats.ui.fusion_ladder_dialog import FusionLadderDialog

    app = QApplication.instance() or QApplication([])
    assert app is not None

    # 1. 验证 TK SignalDashboardPanel._get_unified_ledger_live_df
    panel = SignalDashboardPanel.__new__(SignalDashboardPanel)
    QWidget.__init__(panel)
    df_rt = pd.DataFrame([{"trade": 10.5}], index=["600001"])
    df_all = pd.DataFrame([{"trade": 9.9}], index=["600001"])

    parent_app = SimpleNamespace(
        selector=SimpleNamespace(df_all_realtime=df_rt),
        df_all=df_all,
    )
    panel.parent_app = parent_app
    assert panel._get_unified_ledger_live_df() is df_rt
    parent_app.selector = None
    assert panel._get_unified_ledger_live_df() is df_all

    # 2. 验证 ATS FusionLadderDialog._get_unified_ledger_live_df
    dlg = FusionLadderDialog.__new__(FusionLadderDialog)
    QWidget.__init__(dlg)

    dlg._py_parent = SimpleNamespace(df_realtime=df_rt)
    assert dlg._get_unified_ledger_live_df() is df_rt

    # 3. 验证旧 8 列 layout_v1 迁移至 10 列 v2：继承列宽，且新列位于触发价与时间之间
    cfg_path = tmp_path / "legacy_layout.json"
    cfg_path.write_text(
        json.dumps(
            {
                "tk_unified_ledger_cards_state": "000000ff",
                "tk_unified_ledger_cards_state_layout_v1": [
                    {"id": "代码|0", "visual": 0, "width": 118, "hidden": False},
                    {"id": "名称|0", "visual": 1, "width": 84, "hidden": False},
                    {"id": "分级|0", "visual": 2, "width": 96, "hidden": False},
                    {"id": "主信号|0", "visual": 3, "width": 188, "hidden": False},
                    {"id": "共振数|0", "visual": 4, "width": 68, "hidden": False},
                    {"id": "最新价|0", "visual": 5, "width": 77, "hidden": False},
                    {"id": "时间|0", "visual": 6, "width": 92, "hidden": False},
                    {"id": "摘要 / 共振标签 (Shift+滚轮横移)|0", "visual": 7, "width": 555, "hidden": False},
                ],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    w_mig = UnifiedLedgerTabWidget(
        db_path=tmp_path / "mig.db",
        auto_refresh_ms=0,
        persist_prefix="tk_unified_ledger",
        layout_config_path=cfg_path,
    )
    w_mig.resize(960, 480)
    w_mig.show()
    app.processEvents()
    hdr = w_mig.tbl_cards.horizontalHeader()
    assert w_mig.tbl_cards.columnCount() == 10
    assert [hdr.visualIndex(i) for i in range(10)] == list(range(10))
    assert w_mig.tbl_cards.columnWidth(0) == 118
    assert w_mig.tbl_cards.columnWidth(3) == 188
    assert w_mig.tbl_cards.columnWidth(5) == 77
    assert w_mig.tbl_cards.columnWidth(9) == 555
    w_mig.close()


def test_unified_ledger_tab_sorting_and_no_horizontal_autoscroll(tmp_path):
    import pandas as pd
    from PyQt6.QtWidgets import QAbstractItemView

    app = QApplication.instance() or QApplication([])
    assert app is not None

    live_df = pd.DataFrame(
        [
            {"trade": 11.00, "percent": 3.5},
            {"trade": 9.50, "percent": -2.1},
            {"trade": 23.75, "percent": -4.0},
        ],
        index=["600001", "000002", "601899"],
    )
    w = UnifiedLedgerTabWidget(
        db_path=tmp_path / "sort_ledger.db",
        auto_refresh_ms=0,
        persist_prefix="sort_test",
        layout_config_path=tmp_path / "sort_layout.json",
        df_provider=lambda: live_df,
    )
    w.resize(720, 520)
    w.show()
    app.processEvents()

    base_payload = {
        "cards_dto": {
            "trade_date": "2026-10-09",
            "total_events": 4,
            "total_stocks": 4,
            "cards": [
                {"code": "601899", "name": "紫金矿业", "priority_tier": "P1_ACTION", "primary_signal": "low_open_breakout", "event_count": 2, "price": 30.82, "last_ts": 100.0, "time_str": "14:59:18", "confluence_badges": ["MOMENTUM"], "summary": "紫金矿业 低开高走突破昨高(29.84)" * 4},
                {"code": "600001", "name": "涨股甲", "priority_tier": "P1_ACTION", "primary_signal": "open_is_low", "event_count": 5, "price": 10.00, "last_ts": 300.0, "time_str": "14:53:32", "confluence_badges": ["open_is_low"], "summary": "强势主升"},
                {"code": "000002", "name": "跌股乙", "priority_tier": "P0_PROTECT", "primary_signal": "top_signal", "event_count": 1, "price": 10.00, "last_ts": 200.0, "time_str": "14:55:00", "confluence_badges": ["top_signal"], "summary": "顶部风险"},
                {"code": "300999", "name": "缺价丁", "priority_tier": "P2_WATCH", "primary_signal": "ALERT", "event_count": 3, "price": 0.0, "last_ts": 400.0, "time_str": "15:00:00", "confluence_badges": ["ALERT"], "summary": "缺触发价"},
            ],
        },
        "scorecard": [
            {"route_id": "live_strategy:bull_trap_exit", "recommended_tier": "P0_PROTECT", "sample_count": 48, "win_rate": 0.479, "avg_t1_high_pct": 4.12, "avg_t1_close_pct": -0.83, "avg_t3_close_pct": -2.54, "profit_factor": 1.04},
            {"route_id": "live_strategy:open_is_low", "recommended_tier": "P1_ACTION", "sample_count": 26, "win_rate": 0.615, "avg_t1_high_pct": 4.83, "avg_t1_close_pct": 1.60, "avg_t3_close_pct": 2.76, "profit_factor": 1.38},
            {"route_id": "live_strategy:no_t3_route", "recommended_tier": "P2_WATCH", "sample_count": 12, "win_rate": 0.500, "avg_t1_high_pct": 1.20, "avg_t1_close_pct": 0.20, "avg_t3_close_pct": None, "profit_factor": 0.90},
        ],
    }
    w.render_payload(base_payload)
    app.processEvents()

    # 1. 上表按「距今涨跌%」(col 7) 首次点击降序、二次升序，缺失项(--)始终沉底
    w._on_table_header_clicked(w.tbl_cards, 7)
    assert [w.tbl_cards.item(r, 0).text() for r in range(4)] == ["600001", "000002", "601899", "300999"]
    w._on_table_header_clicked(w.tbl_cards, 7)
    assert [w.tbl_cards.item(r, 0).text() for r in range(4)] == ["601899", "000002", "600001", "300999"]

    # 刷新数据后自动保持升序状态
    w.render_payload(base_payload)
    assert [w.tbl_cards.item(r, 0).text() for r in range(4)] == ["601899", "000002", "600001", "300999"]

    # 2. 上表按「时间」(col 8) 降序 / 升序
    w._on_table_header_clicked(w.tbl_cards, 8)
    assert [w.tbl_cards.item(r, 0).text() for r in range(4)] == ["300999", "600001", "000002", "601899"]

    # 3. 下表红黑榜按「T+1胜率%」(col 3) 与「T+3均收%」(col 6，含 None/--) 排序且 -- 沉底
    w._on_table_header_clicked(w.tbl_scorecard, 3)
    assert [w.tbl_scorecard.item(r, 0).text() for r in range(3)] == [
        "live_strategy:open_is_low",
        "live_strategy:no_t3_route",
        "live_strategy:bull_trap_exit",
    ]
    w._on_table_header_clicked(w.tbl_scorecard, 6)  # 降序：2.76, -2.54, --
    assert [w.tbl_scorecard.item(r, 0).text() for r in range(3)] == [
        "live_strategy:open_is_low",
        "live_strategy:bull_trap_exit",
        "live_strategy:no_t3_route",
    ]
    w._on_table_header_clicked(w.tbl_scorecard, 6)  # 升序：-2.54, 2.76, --
    assert [w.tbl_scorecard.item(r, 0).text() for r in range(3)] == [
        "live_strategy:bull_trap_exit",
        "live_strategy:open_is_low",
        "live_strategy:no_t3_route",
    ]

    # 4. 点击超宽第 9 列摘要后，水平滚动条严格保持 0，不被自动拉向右侧；Shift+滚轮仍可手动横移
    hbar = w.tbl_cards.horizontalScrollBar()
    assert hbar.maximum() > 0
    hbar.setValue(0)
    desc_idx = w.tbl_cards.model().index(0, 9)
    w.tbl_cards.setCurrentIndex(desc_idx)
    w.tbl_cards.scrollTo(desc_idx, QAbstractItemView.ScrollHint.EnsureVisible)
    app.processEvents()
    assert hbar.value() == 0

    wheel_ev = QWheelEvent(
        QPointF(300.0, 20.0),
        QPointF(300.0, 20.0),
        QPoint(0, 0),
        QPoint(0, -120),
        Qt.MouseButton.NoButton,
        Qt.KeyboardModifier.ShiftModifier,
        Qt.ScrollPhase.NoScrollPhase,
        False,
    )
    assert w.tbl_cards._hwheel_filter.eventFilter(w.tbl_cards.viewport(), wheel_ev) is True
    assert hbar.value() > 0
    w.close()
