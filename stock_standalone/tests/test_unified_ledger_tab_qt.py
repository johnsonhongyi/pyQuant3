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
from ats.ui.unified_ledger_tab import UnifiedLedgerTabWidget, format_card_summary_and_badges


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
    # 验证第 7 列中文摘要置前
    cell_txt = w.tbl_cards.item(0, 7).text()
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
    w1.tbl_cards.setColumnWidth(7, 640)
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
    assert w2.tbl_cards.columnWidth(7) == 640
    assert w2.tbl_scorecard.columnWidth(0) == 333
    assert w2.tbl_scorecard.columnWidth(2) == 99
    w2.close()
