# -*- coding: utf-8 -*-
"""
ats/ui/unified_ledger_tab.py — TK / ATS 共享只读「一票一主卡 + 实证红黑榜」面板组件

工程原则：
- 绝不在 Qt 主线程执行任何阻塞式 SQLite 读取或 Spool 归并；
- 统一在后台 daemon 线程调用 UnifiedSignalLedger 只读 DTO 查询，再通过 pyqtSignal 回投主线程渲染；
- 支持点击下方实证红黑榜路径联动过滤上方对应股票明细，双击/单击股票行发射 code_clicked 联动主界面；
- 单一组件供 SignalDashboardPanel（TK）与 FusionLadderDialog（ATS）共用（DRY）。
"""

from __future__ import annotations

import threading
from pathlib import Path
from typing import Any, Dict, List, Optional

from PyQt6.QtCore import Qt, QTimer, pyqtSignal
from PyQt6.QtGui import QBrush, QColor
from PyQt6.QtWidgets import (
    QAbstractItemView,
    QComboBox,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QPushButton,
    QSplitter,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from ats.unified_signal_ledger import UnifiedSignalLedger, get_unified_ledger

_TIER_COLORS = {
    "P0_PROTECT": "#FF5252",
    "P1_ACTION": "#00E676",
    "P2_WATCH": "#90A4AE",
}


class UnifiedLedgerTabWidget(QWidget):
    """只读「一票一主卡 + 实证红黑榜」共享视图。"""

    code_clicked = pyqtSignal(str, str)
    _data_ready = pyqtSignal(object)

    def __init__(
        self,
        parent: Optional[QWidget] = None,
        db_path: Optional[str | Path] = None,
        auto_refresh_ms: int = 30000,
    ):
        super().__init__(parent)
        self._db_path = db_path
        self._load_lock = threading.Lock()
        self._loading = False
        self._pending_refresh = False
        self._pending_ingest = False
        self._selected_route: str = ""
        self._updating_dates = False
        self._is_closing = False

        self._build_ui()
        self._data_ready.connect(self._apply_payload)

        self._timer = QTimer(self)
        if auto_refresh_ms > 0:
            self._timer.setInterval(int(auto_refresh_ms))
            self._timer.timeout.connect(self._on_timer_tick)
            self._timer.start()

    def _get_ledger(self) -> UnifiedSignalLedger:
        if self._db_path is not None:
            return get_unified_ledger(self._db_path)
        return get_unified_ledger()

    def _build_ui(self) -> None:
        root_layout = QVBoxLayout(self)
        root_layout.setContentsMargins(6, 6, 6, 6)
        root_layout.setSpacing(6)

        bar = QHBoxLayout()
        bar.setSpacing(8)
        self.lbl_title = QLabel("🎯 统一异动主卡（一票一卡）与实证红黑榜")
        self.lbl_title.setStyleSheet("color: #00FFCC; font-weight: bold; font-size: 12px;")
        bar.addWidget(self.lbl_title)

        self.cmb_date = QComboBox()
        self.cmb_date.addItem("最新交易日", "")
        self.cmb_date.setMinimumWidth(105)
        self.cmb_date.setStyleSheet(
            "QComboBox { background: #1a1e2b; color: #eee; border: 1px solid #333; padding: 2px 6px; }"
        )
        self.cmb_date.currentIndexChanged.connect(self._on_date_changed)
        bar.addWidget(self.cmb_date)

        self.cmb_filter = QComboBox()
        self.cmb_filter.addItem("全部级别", "")
        self.cmb_filter.addItem("仅 P0+P1 行动", "P0_P1")
        self.cmb_filter.addItem("仅 P1 红榜", "P1_ONLY")
        self.cmb_filter.setStyleSheet(
            "QComboBox { background: #1a1e2b; color: #eee; border: 1px solid #333; padding: 2px 8px; }"
        )
        self.cmb_filter.currentIndexChanged.connect(lambda _i: self.refresh_async(ingest=False))
        bar.addWidget(self.cmb_filter)

        self.btn_refresh = QPushButton("🔄 归并Spool并刷新")
        self.btn_refresh.setStyleSheet(
            "QPushButton { background: #233044; color: #fff; border: 1px solid #3c5478; padding: 3px 10px; border-radius: 3px; }"
            "QPushButton:hover { background: #2d405c; }"
        )
        self.btn_refresh.clicked.connect(lambda: self.refresh_async(ingest=True))
        bar.addWidget(self.btn_refresh)

        self.btn_clear_route = QPushButton("✖ 清除路径过滤")
        self.btn_clear_route.setStyleSheet(
            "QPushButton { background: #3b2634; color: #ffd54f; border: 1px solid #7d4a6a; padding: 3px 8px; border-radius: 3px; font-weight: bold; }"
            "QPushButton:hover { background: #523347; }"
        )
        self.btn_clear_route.hide()
        self.btn_clear_route.clicked.connect(self.clear_route_filter)
        bar.addWidget(self.btn_clear_route)

        bar.addStretch()
        self.lbl_status = QLabel("就绪（点击下方红黑榜可联动查看个股）")
        self.lbl_status.setStyleSheet("color: #aaa; font-size: 11px;")
        bar.addWidget(self.lbl_status)
        root_layout.addLayout(bar)

        table_style = (
            "QTableWidget { background-color: #0d121f; color: #e8eef7; gridline-color: #2a2d42; border: 1px solid #2a2d42; }"
            "QHeaderView::section { background-color: #1a1e2b; color: #cfd8dc; border: 1px solid #2a2d42; padding: 4px; }"
        )

        splitter = QSplitter(Qt.Orientation.Vertical)
        splitter.setHandleWidth(4)

        self.tbl_cards = QTableWidget(0, 8)
        self.tbl_cards.setHorizontalHeaderLabels(
            ["代码", "名称", "分级", "主信号", "共振数", "最新价", "时间", "共振标签 / 摘要"]
        )
        self.tbl_cards.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.tbl_cards.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.tbl_cards.verticalHeader().setVisible(False)
        self.tbl_cards.setStyleSheet(table_style)
        h_cards = self.tbl_cards.horizontalHeader()
        h_cards.setSectionResizeMode(QHeaderView.ResizeMode.Interactive)
        h_cards.setStretchLastSection(True)
        for col, w in enumerate((68, 82, 92, 160, 58, 70, 96)):
            self.tbl_cards.setColumnWidth(col, w)
        self.tbl_cards.itemClicked.connect(self._on_card_item_activated)
        self.tbl_cards.itemDoubleClicked.connect(self._on_card_item_activated)
        splitter.addWidget(self.tbl_cards)

        self.tbl_scorecard = QTableWidget(0, 8)
        self.tbl_scorecard.setHorizontalHeaderLabels(
            ["信号路径 (点击筛选个股)", "建议分级", "样本数", "T+1胜率%", "T+1均高%", "T+1均收%", "T+3均收%", "盈亏比"]
        )
        self.tbl_scorecard.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.tbl_scorecard.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.tbl_scorecard.verticalHeader().setVisible(False)
        self.tbl_scorecard.setStyleSheet(table_style)
        h_sc = self.tbl_scorecard.horizontalHeader()
        h_sc.setStretchLastSection(False)
        h_sc.setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        for col, w in enumerate((96, 62, 74, 74, 74, 74, 66), start=1):
            h_sc.setSectionResizeMode(col, QHeaderView.ResizeMode.Interactive)
            self.tbl_scorecard.setColumnWidth(col, w)
        self.tbl_scorecard.itemClicked.connect(self._on_scorecard_row_clicked)
        self.tbl_scorecard.itemDoubleClicked.connect(self._on_scorecard_row_clicked)
        splitter.addWidget(self.tbl_scorecard)

        splitter.setStretchFactor(0, 3)
        splitter.setStretchFactor(1, 2)
        root_layout.addWidget(splitter)

    def _on_date_changed(self, _index: int) -> None:
        if not self._updating_dates:
            self.refresh_async(ingest=False)

    def clear_route_filter(self) -> None:
        self._selected_route = ""
        self.btn_clear_route.hide()
        self.tbl_scorecard.clearSelection()
        self.refresh_async(ingest=False)

    def _on_scorecard_row_clicked(self, item: QTableWidgetItem) -> None:
        if item is None:
            return
        row = item.row()
        route_it = self.tbl_scorecard.item(row, 0)
        if route_it is None:
            return
        route_id = route_it.text().strip()
        if not route_id:
            return
        if self._selected_route == route_id:
            self.clear_route_filter()
            return
        self._selected_route = route_id
        self.btn_clear_route.setText(f"✖ 路径: {route_id}")
        self.btn_clear_route.show()
        self.refresh_async(ingest=False)

    def _on_card_item_activated(self, item: QTableWidgetItem) -> None:
        if item is None:
            return
        row = item.row()
        c_it = self.tbl_cards.item(row, 0)
        n_it = self.tbl_cards.item(row, 1)
        if c_it is not None:
            self.code_clicked.emit(c_it.text().strip(), n_it.text().strip() if n_it else "")

    def _on_timer_tick(self) -> None:
        if self.isVisible():
            self.refresh_async(ingest=True)

    def showEvent(self, event) -> None:
        super().showEvent(event)
        if not self._timer.isActive() and self._timer.interval() > 0:
            self._timer.start()
        self.refresh_async(ingest=True)

    def hideEvent(self, event) -> None:
        if self._timer.isActive():
            self._timer.stop()
        super().hideEvent(event)

    def closeEvent(self, event) -> None:
        self._is_closing = True
        if self._timer.isActive():
            self._timer.stop()
        super().closeEvent(event)

    def refresh_async(self, ingest: bool = False) -> None:
        """在后台线程同步近期信号、加载主卡与红黑榜 DTO，绝不阻塞 UI 主线程。"""
        tier_filter = str(self.cmb_filter.currentData() or "")
        trade_date = str(self.cmb_date.currentData() or "")
        route_filter = str(self._selected_route or "")
        with self._load_lock:
            if self._loading:
                self._pending_refresh = True
                self._pending_ingest = self._pending_ingest or bool(ingest)
                return
            self._loading = True
            self._pending_refresh = False
            self._pending_ingest = False

        def _worker() -> None:
            payload: Dict[str, Any] = {}
            try:
                ledger = self._get_ledger()
                ingest_stats = ledger.ingest_spools_throttled() if ingest else {"skipped": 1}
                if ingest:
                    ledger.ensure_recent_events_synced()
                avail_dates = ledger.query_available_dates(limit=14)
                cards_dto = ledger.query_primary_stock_cards(
                    trade_date=trade_date or None,
                    limit=120,
                    tier_filter=tier_filter,
                    route_filter=route_filter or None,
                )
                scorecard = ledger.query_route_scorecard(limit=50)
                payload = {
                    "cards_dto": cards_dto,
                    "scorecard": scorecard,
                    "ingest_stats": ingest_stats,
                    "avail_dates": avail_dates,
                }
            except Exception as exc:
                payload = {"error": str(exc)}
            finally:
                with self._load_lock:
                    self._loading = False
                    again = self._pending_refresh
                    again_ingest = self._pending_ingest
                    self._pending_refresh = False
                    self._pending_ingest = False
                if not self._is_closing:
                    try:
                        self._data_ready.emit(payload)
                    except RuntimeError:
                        pass
                    if again and not self._is_closing:
                        self.refresh_async(ingest=again_ingest)

        threading.Thread(target=_worker, daemon=True, name="UnifiedLedgerTabLoader").start()

    def _apply_payload(self, payload: Any) -> None:
        if isinstance(payload, dict):
            self.render_payload(payload)

    def _sync_date_combo(self, avail_dates: List[str]) -> None:
        if not avail_dates:
            return
        cur_data = str(self.cmb_date.currentData() or "")
        existing = [str(self.cmb_date.itemData(i) or "") for i in range(self.cmb_date.count())]
        desired = [""] + list(avail_dates)
        if existing == desired:
            return
        self._updating_dates = True
        try:
            self.cmb_date.blockSignals(True)
            self.cmb_date.clear()
            self.cmb_date.addItem("最新交易日", "")
            for d in avail_dates:
                self.cmb_date.addItem(d, d)
            idx = self.cmb_date.findData(cur_data)
            self.cmb_date.setCurrentIndex(idx if idx >= 0 else 0)
        finally:
            self.cmb_date.blockSignals(False)
            self._updating_dates = False

    def render_payload(self, payload: Dict[str, Any]) -> None:
        """将已查询的 DTO 批量落表（可在主线程及单元测试直接调用）。"""
        if payload.get("error"):
            self.lbl_status.setText(f"加载失败: {payload['error']}")
            return

        avail_dates = payload.get("avail_dates")
        if isinstance(avail_dates, list):
            self._sync_date_combo(avail_dates)

        cards_dto = payload.get("cards_dto") or {}
        cards: List[Dict[str, Any]] = cards_dto.get("cards") or []
        scorecard: List[Dict[str, Any]] = payload.get("scorecard") or []
        ingest_stats = payload.get("ingest_stats") or {}

        # 1. 渲染主卡表
        self.tbl_cards.setUpdatesEnabled(False)
        self.tbl_cards.blockSignals(True)
        try:
            self.tbl_cards.setRowCount(len(cards))
            for r, c in enumerate(cards):
                tier = str(c.get("priority_tier") or "P2_WATCH")
                color = QColor(_TIER_COLORS.get(tier, "#CFD8DC"))
                badges = ",".join(c.get("confluence_badges") or [])
                summary = str(c.get("summary") or "")
                desc = f"[{badges}] {summary}".strip() if badges else summary
                px = float(c.get("price") or 0.0)
                px_txt = f"{px:.2f}" if px > 0 else "--"
                vals = (
                    str(c.get("code") or ""),
                    str(c.get("name") or ""),
                    tier,
                    str(c.get("primary_signal") or ""),
                    str(c.get("event_count") or 1),
                    px_txt,
                    str(c.get("time_str") or "--:--:--"),
                    desc,
                )
                for col, text in enumerate(vals):
                    it = QTableWidgetItem(text)
                    if col in (0, 2):
                        it.setForeground(QBrush(color))
                    if col in (4, 5, 6):
                        it.setTextAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
                    self.tbl_cards.setItem(r, col, it)
        finally:
            self.tbl_cards.blockSignals(False)
            self.tbl_cards.setUpdatesEnabled(True)

        # 2. 渲染红黑榜
        self.tbl_scorecard.setUpdatesEnabled(False)
        self.tbl_scorecard.blockSignals(True)
        try:
            self.tbl_scorecard.setRowCount(len(scorecard))
            for r, s in enumerate(scorecard):
                tier = str(s.get("recommended_tier") or "P2_WATCH")
                color = QColor(_TIER_COLORS.get(tier, "#CFD8DC"))
                t3 = s.get("avg_t3_close_pct")
                t3_str = f"{float(t3):+.2f}" if t3 is not None else "--"
                vals = (
                    str(s.get("route_id") or ""),
                    tier,
                    str(s.get("sample_count") or 0),
                    f"{float(s.get('win_rate') or 0.0) * 100.0:.1f}",
                    f"{float(s.get('avg_t1_high_pct') or 0.0):+.2f}",
                    f"{float(s.get('avg_t1_close_pct') or 0.0):+.2f}",
                    t3_str,
                    f"{float(s.get('profit_factor') or 0.0):.2f}",
                )
                for col, text in enumerate(vals):
                    it = QTableWidgetItem(text)
                    if col in (0, 1):
                        it.setForeground(QBrush(color))
                    if col >= 2:
                        it.setTextAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
                    self.tbl_scorecard.setItem(r, col, it)
        finally:
            self.tbl_scorecard.blockSignals(False)
            self.tbl_scorecard.setUpdatesEnabled(True)

        day = cards_dto.get("trade_date") or "--"
        n_ev = cards_dto.get("total_events") or 0
        n_stk = cards_dto.get("total_stocks") or 0
        ins = ingest_stats.get("inserted")
        sp_txt = f" | Spool+{ins}" if ins is not None else ""
        rfilter = cards_dto.get("route_filter") or ""
        scope = cards_dto.get("scope") or "day"
        rf_txt = f" | 路径:{rfilter}({scope})" if rfilter else ""
        self.lbl_status.setText(f"日期:{day} | 主卡:{n_stk}股(事件:{n_ev}) | 红黑榜:{len(scorecard)}条{rf_txt}{sp_txt}")
