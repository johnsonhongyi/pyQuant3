# -*- coding: utf-8 -*-
"""tests/test_unified_ledger_tab_qt.py — 统一主卡与红黑榜共享 Qt 面板只读渲染与联动测试"""

from __future__ import annotations

import os
import sys
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from PyQt6.QtWidgets import QApplication

from ats.ui.unified_ledger_tab import UnifiedLedgerTabWidget


def test_unified_ledger_tab_render_and_code_clicked(tmp_path):
    app = QApplication.instance() or QApplication([])
    assert app is not None

    w = UnifiedLedgerTabWidget(db_path=tmp_path / "unified_ledger.db", auto_refresh_ms=0)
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
                    "confluence_badges": ["AUCTION_SNIPER", "open_is_low"],
                    "summary": "09:25竞价狙击",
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
                    "summary": "empirical_blacklist",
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
    assert w.tbl_cards.rowCount() == 2
    assert w.tbl_scorecard.rowCount() == 1
    assert "2026-11-26" in w.lbl_status.text()
    assert "Spool+2" in w.lbl_status.text()

    w._on_card_item_activated(w.tbl_cards.item(0, 0))
    assert clicked == [("600001", "龙头甲")]

    # 验证点击下方红黑榜行会切换到对应路径过滤并显示清除按钮，再点击一次恢复
    w._on_scorecard_row_clicked(w.tbl_scorecard.item(0, 0))
    assert w._selected_route == "live_strategy:open_is_low"
    assert w.btn_clear_route.isHidden() is False
    w._on_scorecard_row_clicked(w.tbl_scorecard.item(0, 0))
    assert w._selected_route == ""
    assert w.btn_clear_route.isHidden() is True
    w.close()
