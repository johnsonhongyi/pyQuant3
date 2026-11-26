# -*- coding: utf-8 -*-
"""
ats/ui/unified_ledger_tab.py — TK / ATS 共享只读「一票一主卡 + 实证红黑榜」面板组件

工程原则：
- 绝不在 Qt 主线程执行任何阻塞式 SQLite 读取或 Spool 归并；
- 统一在后台 daemon 线程调用 UnifiedSignalLedger 只读 DTO 查询，再通过 pyqtSignal 回投主线程渲染；
- 支持全列自由拖拽并跨会话自动持久化（独立配置文件，不被 window_config 覆盖，刷新数据绝不重置列宽）；
- 支持像素级横向滚动、滚轮查看超长摘要/共振标签，并将中文关键信息优先置前展示；
- 支持点击下方实证红黑榜路径联动过滤上方对应股票明细，双击/单击股票行发射 code_clicked 联动主界面；
- 单一组件供 SignalDashboardPanel（TK）与 FusionLadderDialog（ATS）共用（DRY）。
"""

from __future__ import annotations

import math
import os
import sys
import tempfile
import threading
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from PyQt6.QtCore import QEvent, QObject, QTimer, Qt, pyqtSignal
from PyQt6.QtGui import QBrush, QColor
from PyQt6.QtWidgets import (
    QAbstractItemView,
    QApplication,
    QComboBox,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QMenu,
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

_COL_CODE = 0
_COL_NAME = 1
_COL_TIER = 2
_COL_SIG = 3
_COL_COUNT = 4
_COL_TRIGGER_PX = 5
_COL_LIVE_PX = 6
_COL_SINCE_PCT = 7
_COL_TIME = 8
_COL_DESC = 9

_DEFAULT_CARDS_WIDTHS: List[int] = [68, 84, 96, 155, 68, 68, 68, 78, 92, 920]
_DEFAULT_SCORECARD_WIDTHS: List[int] = [260, 96, 68, 78, 78, 78, 78, 68]

_CARDS_HEADERS: List[str] = [
    "代码", "名称", "分级", "主信号", "共振数", "触发价", "现价", "距今涨跌%", "时间",
    "摘要 / 共振标签 (Shift+滚轮横移)",
]


def _norm_quote_code(raw: Any) -> str:
    s = str(raw or "").strip().split(".")[0]
    low = s.lower()
    if len(low) >= 8 and low[:2] in ("sh", "sz", "bj") and low[2:].isdigit():
        return low[2:].zfill(6)
    return s.zfill(6) if s.isdigit() else s


def extract_live_quotes_from_df(df: Any, codes: List[str]) -> Dict[str, Dict[str, float]]:
    """无锁只读地从 TK/ATS 实时行情 DataFrame 提取现价与当日涨跌幅。"""
    out: Dict[str, Dict[str, float]] = {}
    if df is None or getattr(df, "empty", True) or not codes:
        return out

    unique_codes: List[str] = []
    seen_codes: set = set()
    for c in codes:
        cd = _norm_quote_code(c)
        if cd and cd not in seen_codes:
            seen_codes.add(cd)
            unique_codes.append(cd)
    if not unique_codes:
        return out

    try:
        df_index = df.index
        code_lookup: Optional[Dict[str, Any]] = None
        missing_from_idx = [cd for cd in unique_codes if cd not in df_index]
        if missing_from_idx and hasattr(df, "columns") and "code" in df.columns:
            try:
                col_s = df["code"].astype(str).str.strip().str.zfill(6)
                mask = col_s.isin(missing_from_idx)
                sub = df.loc[mask]
                if not getattr(sub, "empty", True):
                    code_lookup = {}
                    for i in range(len(sub)):
                        r_obj = sub.iloc[i]
                        r_cd = _norm_quote_code(r_obj.get("code", ""))
                        if r_cd and r_cd not in code_lookup:
                            code_lookup[r_cd] = r_obj
            except Exception:
                code_lookup = None

        for cd in unique_codes:
            row = None
            try:
                if cd in df_index:
                    row = df.loc[cd]
                    if hasattr(row, "iloc") and getattr(row, "ndim", 1) > 1:
                        row = row.iloc[0]
                elif code_lookup is not None and cd in code_lookup:
                    row = code_lookup[cd]
            except Exception:
                row = None
            if row is None:
                continue

            px = 0.0
            for col_k in ("trade", "price", "close", "now"):
                try:
                    val = row.get(col_k) if hasattr(row, "get") else row[col_k]
                except Exception:
                    val = None
                if val is not None:
                    try:
                        fv = float(val)
                        if math.isfinite(fv) and fv > 0.0:
                            px = fv
                            break
                    except Exception:
                        continue
            if px <= 0.0:
                continue

            entry: Dict[str, float] = {"price": px}
            for pct_k in ("percent", "pct", "change_pct", "chg", "day_pct"):
                try:
                    pval = row.get(pct_k) if hasattr(row, "get") else row[pct_k]
                except Exception:
                    pval = None
                if pval is not None:
                    try:
                        fp = float(pval)
                        if math.isfinite(fp):
                            entry["day_pct"] = fp
                            break
                    except Exception:
                        continue
            out[cd] = entry
    except Exception:
        return out
    return out

_SIGNAL_CN_MAP: Dict[str, str] = {
    "top_signal": "顶部信号",
    "bull_trap_exit": "诱多离场",
    "open_is_low": "开盘即低",
    "strong_auction_open": "强力竞价",
    "low_open_breakout": "低开突破",
    "low_open_high_walk": "低开高走",
    "BREAKOUT_STAR": "起跳新星",
    "AUCTION_SNIPER": "竞价狙击",
    "TAIL_LURKING": "尾盘潜伏",
    "auction_high_open": "竞价高开",
    "high_drop": "冲高回落",
    "bear_trap_reversal": "陷阱反转",
    "master_momentum": "主力动能",
    "pullback_upper": "回踩上沿",
    "gap_up": "跳空高开",
    "MOMENTUM": "动能",
    "ALERT": "预警",
    "PATTERN": "形态",
    "TAKE_PROFIT": "持仓止盈",
    "STOP_LOSS": "持仓止损",
    "TIME_STOP": "时间止损",
}


def _is_pytest() -> bool:
    return bool(os.environ.get("PYTEST_CURRENT_TEST") or "pytest" in sys.modules)


def _default_layout_config_path() -> str:
    if _is_pytest():
        return str(Path(tempfile.gettempdir()) / "ats_test_unified_ledger_layout.json")
    try:
        from sys_utils import get_app_root, get_conf_path

        return get_conf_path("unified_ledger_layout.json", get_app_root())
    except Exception:
        return "unified_ledger_layout.json"


def format_card_summary_and_badges(
    summary: str,
    badges: List[str],
    stock_name: str = "",
) -> Tuple[str, str]:
    """将核心中文摘要放在最前面，其次附带中文可读化共振标签，返回 (display_text, tooltip_text)。"""
    clean_sum = str(summary or "").strip()
    name_s = str(stock_name or "").strip()
    if name_s and clean_sum.startswith(name_s + " "):
        clean_sum = clean_sum[len(name_s) + 1 :].strip()

    raw_badges = [str(b).strip() for b in (badges or []) if str(b).strip()]
    cn_badges: List[str] = []
    seen: set = set()
    for b in raw_badges:
        label = _SIGNAL_CN_MAP.get(b, b)
        if label not in seen:
            seen.add(label)
            cn_badges.append(label)

    badges_str = ", ".join(cn_badges)
    if clean_sum and cn_badges:
        # 若摘要本身仅等于单一标签文本则不重复拼接
        if clean_sum in raw_badges or clean_sum in cn_badges:
            display = f"{clean_sum}  |  共振({len(cn_badges)}): {badges_str}" if len(cn_badges) > 1 else clean_sum
        else:
            display = f"{clean_sum}  |  共振({len(cn_badges)}): {badges_str}"
    elif clean_sum:
        display = clean_sum
    elif cn_badges:
        display = f"共振({len(cn_badges)}): {badges_str}"
    else:
        display = "--"

    tip_lines: List[str] = []
    if clean_sum:
        tip_lines.append(clean_sum)
    if raw_badges:
        pairs = [f"{_SIGNAL_CN_MAP[b]}({b})" if b in _SIGNAL_CN_MAP else b for b in raw_badges]
        tip_lines.append(f"共振信号({len(raw_badges)}): " + ", ".join(pairs))
    tooltip = "\n".join(tip_lines) if tip_lines else display
    return display, tooltip


class _HorizontalWheelFilter(QObject):
    """增强表格水平滚轮：支持原生水平滚轮、Shift+滚轮、表头滚轮及无垂直溢出时普通滚轮横向平滑滚动。"""

    def __init__(self, table: QTableWidget):
        super().__init__(table)
        self._table = table

    def eventFilter(self, obj: QObject, event: QEvent) -> bool:
        if event.type() != QEvent.Type.Wheel:
            return False
        hbar = self._table.horizontalScrollBar()
        if hbar is None or hbar.maximum() <= 0:
            return False

        pixel_delta = event.pixelDelta()
        angle_delta = event.angleDelta()
        mods = event.modifiers()

        dx = int(pixel_delta.x()) if not pixel_delta.isNull() else int(angle_delta.x())
        dy = int(pixel_delta.y()) if not pixel_delta.isNull() else int(angle_delta.y())

        # 1. 原生触控板/横向滚轮明确触发横移
        if abs(dx) > 0 and abs(dx) >= abs(dy):
            hbar.setValue(hbar.value() - int(dx / 2 if pixel_delta.isNull() else dx))
            event.accept()
            return True

        on_header = obj is self._table.horizontalHeader()
        shift_held = bool(mods & Qt.KeyboardModifier.ShiftModifier)

        # 2. 仅在按住 Shift+滚轮或鼠标位于表头滚动时才驱动水平滚动，防止普通上下滚轮误触发横移
        if dy != 0 and (shift_held or on_header):
            step = int(dy / 2) if pixel_delta.isNull() else int(dy)
            if step == 0:
                step = 24 if dy > 0 else -24
            hbar.setValue(hbar.value() - step)
            event.accept()
            return True
        return False


class _SortableTableItem(QTableWidgetItem):
    """支持按数值/时间戳/分级优先级排序，且缺失值（--）在升降序下始终沉底的单元格项。"""

    def __init__(self, text: str, sort_key: Any = None, is_missing: bool = False):
        super().__init__(text)
        self._sort_key = text if sort_key is None else sort_key
        self._is_missing = bool(is_missing)

    def __lt__(self, other: QTableWidgetItem) -> bool:
        if not isinstance(other, _SortableTableItem):
            return super().__lt__(other)
        tbl = self.tableWidget()
        order = getattr(tbl, "_sort_order_active", Qt.SortOrder.DescendingOrder) if tbl is not None else Qt.SortOrder.DescendingOrder
        if self._is_missing != other._is_missing:
            return self._is_missing if order == Qt.SortOrder.DescendingOrder else (not self._is_missing)
        if self._is_missing and other._is_missing:
            return False
        a_k = self._sort_key
        b_k = other._sort_key
        if type(a_k) is type(b_k) or (isinstance(a_k, (int, float)) and isinstance(b_k, (int, float))):
            try:
                return bool(a_k < b_k)
            except Exception:
                pass
        return str(a_k) < str(b_k)


class _NoHAutoScrollTableWidget(QTableWidget):
    """禁止点击超宽摘要单元格或切换行时触发 Qt 自动水平滚动，同时保留纵向定位与手动横向滚动。"""

    def scrollTo(self, index, hint=QAbstractItemView.ScrollHint.EnsureVisible):
        hbar = self.horizontalScrollBar()
        saved_h = hbar.value() if hbar is not None else 0
        super().scrollTo(index, hint)
        if hbar is not None and hbar.value() != saved_h:
            hbar.setValue(saved_h)


class _TableKeyNavFilter(QObject):
    """表格键盘上下键联动：方向键/翻页键移动选中行后一拍读取当前行触发联动，Esc 键按需清除过滤。"""

    _NAV_KEYS = frozenset({
        Qt.Key.Key_Up,
        Qt.Key.Key_Down,
        Qt.Key.Key_PageUp,
        Qt.Key.Key_PageDown,
        Qt.Key.Key_Home,
        Qt.Key.Key_End,
    })

    def __init__(self, table: QTableWidget, on_row_changed, on_enter=None, on_escape=None):
        super().__init__(table)
        self._table = table
        self._on_row_changed = on_row_changed
        self._on_enter = on_enter
        self._on_escape = on_escape

    def _emit_current(self) -> None:
        row = self._table.currentRow()
        if row >= 0 and callable(self._on_row_changed):
            self._on_row_changed(row)

    def eventFilter(self, obj: QObject, event: QEvent) -> bool:
        if event.type() != QEvent.Type.KeyPress:
            return False
        k = event.key()
        if k in self._NAV_KEYS:
            QTimer.singleShot(0, self._emit_current)
            return False
        if k in (Qt.Key.Key_Return, Qt.Key.Key_Enter) and callable(self._on_enter):
            row = self._table.currentRow()
            if row >= 0:
                self._on_enter(row)
                event.accept()
                return True
        if k == Qt.Key.Key_Escape and callable(self._on_escape):
            if self._on_escape():
                event.accept()
                return True
        return False


class UnifiedLedgerTabWidget(QWidget):
    """只读「一票一主卡 + 实证红黑榜」共享视图。"""

    code_clicked = pyqtSignal(str, str)
    code_double_clicked = pyqtSignal(str, str)
    _data_ready = pyqtSignal(object)

    def __init__(
        self,
        parent: Optional[QWidget] = None,
        db_path: Optional[str | Path] = None,
        auto_refresh_ms: int = 30000,
        persist_prefix: str = "unified_ledger",
        layout_config_path: Optional[str | Path] = None,
        df_provider: Optional[Any] = None,
        quote_provider: Optional[Any] = None,
    ):
        super().__init__(parent)
        self._db_path = db_path
        self._persist_prefix = str(persist_prefix or "unified_ledger").strip()
        self._layout_config_path = str(layout_config_path) if layout_config_path else _default_layout_config_path()
        self._df_provider = df_provider
        self._quote_provider = quote_provider
        self._load_lock = threading.Lock()
        self._loading = False
        self._pending_refresh = False
        self._pending_ingest = False
        self._pending_force = False
        self._selected_route: str = ""
        self._updating_dates = False
        self._is_closing = False
        self._splitter_restored = False
        self._search_keyword: str = ""
        self._last_linked_card_key: Tuple[int, str] = (-1, "")
        self._custom_cards_menu_handler = None
        self._repaired_days_ts: Dict[str, float] = {}
        self._render_seq: int = 0

        self._route_nav_timer = QTimer(self)
        self._route_nav_timer.setSingleShot(True)
        self._route_nav_timer.setInterval(120)
        self._pending_nav_route: str = ""
        self._route_nav_timer.timeout.connect(self._commit_nav_route_filter)

        self._splitter_save_timer = QTimer(self)
        self._splitter_save_timer.setSingleShot(True)
        self._splitter_save_timer.setInterval(350)
        self._splitter_save_timer.timeout.connect(self._save_splitter_state)

        self._build_ui()
        self._setup_persistence()
        self._data_ready.connect(self._apply_payload)

        self._timer = QTimer(self)
        if auto_refresh_ms > 0:
            self._timer.setInterval(int(auto_refresh_ms))
            self._timer.timeout.connect(self._on_timer_tick)
            self._timer.start()

    def set_quote_providers(self, df_provider: Optional[Any] = None, quote_provider: Optional[Any] = None) -> None:
        """动态注入或更新实时行情 df / 批量快照获取回调（供宿主窗口按需绑定）。"""
        if df_provider is not None:
            self._df_provider = df_provider
        if quote_provider is not None:
            self._quote_provider = quote_provider

    def _capture_live_df_ref(self) -> Any:
        """在 UI 主线程无锁只读抓取当前宿主可用的实时行情 DataFrame 引用。"""
        if callable(self._df_provider):
            try:
                df = self._df_provider()
                if df is not None and not getattr(df, "empty", True):
                    return df
            except Exception:
                pass
        for host in (self.parent(), self.window()):
            if host is None or host is self:
                continue
            for m_name in ("_get_unified_ledger_live_df", "_get_df_all_realtime", "_get_snapshot_df"):
                fn = getattr(host, m_name, None)
                if callable(fn):
                    try:
                        df = fn()
                        if df is not None and not getattr(df, "empty", True):
                            return df
                    except Exception:
                        pass
            for attr in ("df_realtime", "current_df", "df_all_realtime", "df_all"):
                try:
                    df = getattr(host, attr, None)
                    if df is not None and not getattr(df, "empty", True):
                        return df
                except Exception:
                    pass
        return None

    def _get_ledger(self) -> UnifiedSignalLedger:
        if self._db_path is not None:
            return get_unified_ledger(self._db_path)
        return get_unified_ledger()

    def _configure_table_common(
        self,
        tbl: QTableWidget,
        default_widths: List[int],
        desc_default_cols: Optional[set] = None,
    ) -> None:
        tbl.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        tbl.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        tbl.setAutoScroll(False)
        tbl.setSortingEnabled(False)
        tbl.verticalHeader().setVisible(False)
        tbl.setHorizontalScrollMode(QAbstractItemView.ScrollMode.ScrollPerPixel)
        tbl.setVerticalScrollMode(QAbstractItemView.ScrollMode.ScrollPerPixel)
        tbl.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
        tbl.setTextElideMode(Qt.TextElideMode.ElideNone)
        tbl.setWordWrap(False)

        hdr = tbl.horizontalHeader()
        hdr.setStretchLastSection(False)
        hdr.setSectionsMovable(True)
        hdr.setSectionsClickable(True)
        hdr.setSortIndicatorShown(True)
        hdr.setSortIndicator(-1, Qt.SortOrder.DescendingOrder)
        for col, w in enumerate(default_widths):
            hdr.setSectionResizeMode(col, QHeaderView.ResizeMode.Interactive)
            tbl.setColumnWidth(col, w)

        tbl._active_sort = None
        tbl._sort_order_active = Qt.SortOrder.DescendingOrder
        tbl._desc_default_cols = set(desc_default_cols or ())
        hdr.sectionClicked.connect(lambda col, t=tbl: self._on_table_header_clicked(t, col))

        wfilter = _HorizontalWheelFilter(tbl)
        tbl._hwheel_filter = wfilter
        tbl.installEventFilter(wfilter)
        tbl.viewport().installEventFilter(wfilter)
        hdr.installEventFilter(wfilter)

    def _on_table_header_clicked(self, tbl: QTableWidget, col: int) -> None:
        """表头点击排序：数值/分级/时间默认首次降序，再次点击在降序与升序间切换。"""
        active = getattr(tbl, "_active_sort", None)
        if active is not None and active[0] == col:
            order = (
                Qt.SortOrder.AscendingOrder
                if active[1] == Qt.SortOrder.DescendingOrder
                else Qt.SortOrder.DescendingOrder
            )
        else:
            desc_cols = getattr(tbl, "_desc_default_cols", ())
            order = Qt.SortOrder.DescendingOrder if col in desc_cols else Qt.SortOrder.AscendingOrder
        tbl._active_sort = (col, order)
        self._apply_table_sort(tbl)

    def _apply_table_sort(self, tbl: QTableWidget) -> None:
        """执行单次排序并保持表头指示器与当前水平滚动条位置。"""
        active = getattr(tbl, "_active_sort", None)
        if not active:
            return
        col, order = active
        if col < 0 or col >= tbl.columnCount():
            return
        hbar = tbl.horizontalScrollBar()
        saved_h = hbar.value() if hbar is not None else 0
        tbl._sort_order_active = order
        hdr = tbl.horizontalHeader()
        hdr.blockSignals(True)
        try:
            hdr.setSortIndicator(col, order)
        finally:
            hdr.blockSignals(False)
        tbl.sortItems(col, order)
        if hbar is not None and hbar.value() != saved_h:
            hbar.setValue(saved_h)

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

        self.btn_refresh = QPushButton("🔄 同步并刷新")
        self.btn_refresh.setToolTip("立即强制归并实时 Spool 异动、同步近14日信号主卡并刷新红黑榜")
        self.btn_refresh.setStyleSheet(
            "QPushButton { background: #233044; color: #fff; border: 1px solid #3c5478; padding: 3px 10px; border-radius: 3px; }"
            "QPushButton:hover { background: #2d405c; }"
            "QPushButton:disabled { background: #1c2533; color: #78909c; border-color: #2b3b4e; }"
        )
        self.btn_refresh.clicked.connect(self._on_manual_refresh_clicked)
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
        self.lbl_status = QLabel("就绪（点击下方红黑榜筛选个股 | 点击表头可排序 | Shift+滚轮/表头滚轮可横移）")
        self.lbl_status.setStyleSheet("color: #aaa; font-size: 11px;")
        bar.addWidget(self.lbl_status)
        root_layout.addLayout(bar)

        table_style = (
            "QTableWidget { background-color: #0d121f; color: #e8eef7; gridline-color: #2a2d42; border: 1px solid #2a2d42; }"
            "QHeaderView { background-color: #1a1e2b; border: none; }"
            "QHeaderView::section { background-color: #1a1e2b; color: #cfd8dc; border: 1px solid #2a2d42; padding: 4px; }"
            "QTableCornerButton::section { background-color: #1a1e2b; border: 1px solid #2a2d42; }"
            "QAbstractScrollArea::corner { background-color: #121725; border: none; }"
            "QScrollBar:horizontal { height: 10px; background: #121725; margin: 0px; }"
            "QScrollBar::handle:horizontal { background: rgba(110, 150, 210, 140); min-width: 36px; border-radius: 4px; }"
            "QScrollBar::handle:horizontal:hover { background: rgba(140, 190, 255, 200); }"
            "QScrollBar::add-line:horizontal, QScrollBar::sub-line:horizontal { width: 0px; }"
            "QScrollBar:vertical { width: 8px; background: #121725; margin: 0px; }"
            "QScrollBar::handle:vertical { background: rgba(160, 175, 200, 110); min-height: 28px; border-radius: 4px; }"
            "QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical { height: 0px; }"
        )

        self.splitter = QSplitter(Qt.Orientation.Vertical)
        self.splitter.setHandleWidth(5)

        self.tbl_cards = _NoHAutoScrollTableWidget(0, len(_CARDS_HEADERS))
        self.tbl_cards.setHorizontalHeaderLabels(list(_CARDS_HEADERS))
        for col_idx, tip_text in (
            (_COL_TRIGGER_PX, "信号触发时的参考成交价（自动匹配当日/历史信号行情）"),
            (_COL_LIVE_PX, "取自当前内存实时行情 df 的最新成交价"),
            (_COL_SINCE_PCT, "相对当时信号触发价的涨跌幅：(现价 - 触发价) / 触发价 × 100%"),
        ):
            hdr_item = self.tbl_cards.horizontalHeaderItem(col_idx)
            if hdr_item is not None:
                hdr_item.setToolTip(tip_text)
        self.tbl_cards.setStyleSheet(table_style)
        self._configure_table_common(
            self.tbl_cards,
            _DEFAULT_CARDS_WIDTHS,
            desc_default_cols={_COL_TIER, _COL_COUNT, _COL_TRIGGER_PX, _COL_LIVE_PX, _COL_SINCE_PCT, _COL_TIME},
        )
        self.tbl_cards.itemClicked.connect(self._on_card_item_activated)
        self.tbl_cards.itemDoubleClicked.connect(self._on_card_item_double_clicked)
        self.tbl_cards.selectionModel().currentChanged.connect(
            lambda cur, _prev: self._on_card_row_selected(cur.row() if cur.isValid() else -1)
        )
        self._cards_key_nav = _TableKeyNavFilter(
            self.tbl_cards,
            on_row_changed=lambda row: self._on_card_row_selected(row),
            on_enter=lambda row: self._on_card_row_double_activated(row),
            on_escape=self._clear_route_if_active,
        )
        self.tbl_cards.installEventFilter(self._cards_key_nav)
        self.tbl_cards.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.tbl_cards.customContextMenuRequested.connect(self._on_cards_context_menu_dispatch)
        self.splitter.addWidget(self.tbl_cards)

        self.tbl_scorecard = _NoHAutoScrollTableWidget(0, 8)
        self.tbl_scorecard.setHorizontalHeaderLabels(
            ["信号路径 (点击/上下键筛选个股)", "建议分级", "样本数", "T+1胜率%", "T+1均高%", "T+1均收%", "T+3均收%", "盈亏比"]
        )
        self.tbl_scorecard.setStyleSheet(table_style)
        self._configure_table_common(
            self.tbl_scorecard,
            _DEFAULT_SCORECARD_WIDTHS,
            desc_default_cols={1, 2, 3, 4, 5, 6, 7},
        )
        self.tbl_scorecard.itemClicked.connect(self._on_scorecard_row_clicked)
        self.tbl_scorecard.itemDoubleClicked.connect(self._on_scorecard_row_clicked)
        self.tbl_scorecard.selectionModel().currentChanged.connect(
            lambda cur, _prev: self._on_scorecard_nav_changed(cur.row() if cur.isValid() else -1)
        )
        self._scorecard_key_nav = _TableKeyNavFilter(
            self.tbl_scorecard,
            on_row_changed=lambda row: self._on_scorecard_nav_changed(row),
            on_enter=lambda row: self._on_scorecard_nav_changed(row, immediate=True),
            on_escape=self._clear_route_if_active,
        )
        self.tbl_scorecard.installEventFilter(self._scorecard_key_nav)
        self.tbl_scorecard.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.tbl_scorecard.customContextMenuRequested.connect(self._on_scorecard_context_menu)
        self.splitter.addWidget(self.tbl_scorecard)

        self.splitter.setStretchFactor(0, 3)
        self.splitter.setStretchFactor(1, 2)
        self.splitter.splitterMoved.connect(lambda *_: self._splitter_save_timer.start())
        root_layout.addWidget(self.splitter)

    def _build_migrated_cards_widths(self) -> List[int]:
        """当首次升级至 10 列 v2 持久化键时，按列名继承旧 8 列定制列宽且保持新列位于触发价与时间之间。"""
        widths = list(_DEFAULT_CARDS_WIDTHS)
        try:
            from ats.ui.styles import load_config_node

            v2_key = f"{self._persist_prefix}_cards_state_v2"
            if load_config_node(v2_key, None, config_path=self._layout_config_path) is not None:
                return widths
            legacy_layout = load_config_node(
                f"{self._persist_prefix}_cards_state_layout_v1",
                None,
                config_path=self._layout_config_path,
            )
            if isinstance(legacy_layout, list):
                by_label: Dict[str, int] = {}
                for entry in legacy_layout:
                    if not isinstance(entry, dict):
                        continue
                    raw_id = str(entry.get("id") or "")
                    label = raw_id.split("|", 1)[0].strip()
                    w = entry.get("width")
                    if label and isinstance(w, int) and w > 0:
                        if label == "最新价":
                            label = "触发价"
                        elif label.startswith("摘要"):
                            label = _CARDS_HEADERS[_COL_DESC]
                        by_label[label] = w
                for idx, header_lbl in enumerate(_CARDS_HEADERS):
                    if header_lbl in by_label:
                        widths[idx] = by_label[header_lbl]
        except Exception:
            pass
        return widths

    def _setup_persistence(self) -> None:
        """复用系统统一的 setup_header_persistence 持久化两张表列宽与列序，不与 window_config 互斥覆盖。"""
        try:
            from ats.ui.styles import setup_header_persistence

            cards_widths = self._build_migrated_cards_widths()
            setup_header_persistence(
                self.tbl_cards,
                config_key=f"{self._persist_prefix}_cards_state_v2",
                default_widths=cards_widths,
                storage_path=self._layout_config_path,
                save_on_change=True,
            )
            setup_header_persistence(
                self.tbl_scorecard,
                config_key=f"{self._persist_prefix}_scorecard_state",
                default_widths=list(_DEFAULT_SCORECARD_WIDTHS),
                storage_path=self._layout_config_path,
                save_on_change=True,
            )
        except Exception:
            pass

    def _save_splitter_state(self) -> None:
        if self._is_closing or not self._splitter_restored:
            return
        try:
            from ats.ui.styles import save_config_nodes_async

            sizes = self.splitter.sizes()
            if sizes and sum(sizes) > 0:
                save_config_nodes_async(
                    {f"{self._persist_prefix}_splitter_sizes": sizes},
                    config_path=self._layout_config_path,
                )
        except Exception:
            pass

    def _restore_splitter_state(self) -> None:
        if self._splitter_restored:
            return
        self._splitter_restored = True
        try:
            from ats.ui.styles import load_config_node

            sizes = load_config_node(
                f"{self._persist_prefix}_splitter_sizes",
                None,
                config_path=self._layout_config_path,
            )
            if isinstance(sizes, list) and len(sizes) == 2 and all(isinstance(x, int) and x > 20 for x in sizes):
                self.splitter.setSizes(sizes)
        except Exception:
            pass

    def save_layout_state(self, sync: bool = False) -> None:
        """主动保存当前两张表列宽与上下分栏比例。"""
        for tbl in (self.tbl_cards, self.tbl_scorecard):
            fn = getattr(tbl, "save_header_state", None)
            if callable(fn):
                try:
                    fn(sync=sync)
                except Exception:
                    pass
        if self._splitter_restored:
            try:
                from ats.ui.styles import save_config_nodes_async

                sizes = self.splitter.sizes()
                if sizes and sum(sizes) > 0:
                    save_config_nodes_async(
                        {f"{self._persist_prefix}_splitter_sizes": sizes},
                        config_path=self._layout_config_path,
                    )
            except Exception:
                pass

    def apply_text_filter(self, keyword: str) -> int:
        """按代码/名称/主信号/中文摘要关键词对上方主卡表格执行行级过滤，返回命中行数。"""
        kw = str(keyword or "").strip().lower()
        self._search_keyword = kw
        pure_kw = kw.replace("sh", "").replace("sz", "").replace("bj", "")
        matched = 0
        for r in range(self.tbl_cards.rowCount()):
            if not kw:
                self.tbl_cards.setRowHidden(r, False)
                matched += 1
                continue
            code = (self.tbl_cards.item(r, _COL_CODE).text() if self.tbl_cards.item(r, _COL_CODE) else "").lower()
            name = (self.tbl_cards.item(r, _COL_NAME).text() if self.tbl_cards.item(r, _COL_NAME) else "").lower()
            sig = (self.tbl_cards.item(r, _COL_SIG).text() if self.tbl_cards.item(r, _COL_SIG) else "").lower()
            desc = (self.tbl_cards.item(r, _COL_DESC).text() if self.tbl_cards.item(r, _COL_DESC) else "").lower()
            ok = bool(
                (pure_kw and pure_kw in code)
                or (kw in code)
                or (kw in name)
                or (kw in sig)
                or (kw in desc)
            )
            self.tbl_cards.setRowHidden(r, not ok)
            if ok:
                matched += 1
        return matched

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
        self._on_card_row_selected(item.row(), force=True)

    def _on_card_item_double_clicked(self, item: QTableWidgetItem) -> None:
        if item is None:
            return
        self._on_card_row_double_activated(item.row())

    def _get_card_code_name(self, row: int) -> Tuple[str, str]:
        if row < 0 or row >= self.tbl_cards.rowCount():
            return "", ""
        c_it = self.tbl_cards.item(row, 0)
        n_it = self.tbl_cards.item(row, 1)
        code = c_it.text().strip() if c_it else ""
        name = n_it.text().strip() if n_it else ""
        return code, name

    def _on_card_row_selected(self, row: int, force: bool = False) -> None:
        code, name = self._get_card_code_name(row)
        if not code:
            return
        key = (row, code)
        if not force and self._last_linked_card_key == key:
            return
        self._last_linked_card_key = key
        self.code_clicked.emit(code, name)

    def _on_card_row_double_activated(self, row: int) -> None:
        code, name = self._get_card_code_name(row)
        if not code:
            return
        self.code_clicked.emit(code, name)
        self.code_double_clicked.emit(code, name)

    def _clear_route_if_active(self) -> bool:
        if self._selected_route:
            self.clear_route_filter()
            return True
        return False

    def _on_scorecard_nav_changed(self, row: int, immediate: bool = False) -> None:
        """键盘上下键在红黑榜切换当前行时，防抖联动过滤上方个股明细。"""
        if row < 0 or row >= self.tbl_scorecard.rowCount():
            return
        route_it = self.tbl_scorecard.item(row, 0)
        route_id = route_it.text().strip() if route_it else ""
        if not route_id or route_id == self._selected_route:
            return
        self._pending_nav_route = route_id
        if immediate:
            self._route_nav_timer.stop()
            self._commit_nav_route_filter()
        else:
            self._route_nav_timer.start()

    def _commit_nav_route_filter(self) -> None:
        route_id = str(self._pending_nav_route or "").strip()
        if not route_id or route_id == self._selected_route:
            return
        self._selected_route = route_id
        self.btn_clear_route.setText(f"✖ 路径: {route_id}")
        self.btn_clear_route.show()
        self.refresh_async(ingest=False)

    def install_cards_context_menu(self, handler) -> None:
        """由宿主（TK 信号面板 / ATS 梯度面板）注入统一的个股右键菜单处理器。"""
        self._custom_cards_menu_handler = handler

    def _on_cards_context_menu_dispatch(self, pos) -> None:
        if callable(self._custom_cards_menu_handler):
            self._custom_cards_menu_handler(pos)
            return
        self._show_default_cards_context_menu(pos)

    def _show_default_cards_context_menu(self, pos) -> None:
        """独立打开未注入宿主菜单时的兜底右键菜单。"""
        item = self.tbl_cards.itemAt(pos)
        menu = QMenu(self)
        menu.setStyleSheet(
            "QMenu { background-color: #1a1e2b; color: #e8eef7; border: 1px solid #3c5478; }"
            "QMenu::item:selected { background-color: #2d405c; }"
        )
        if item is not None:
            row = item.row()
            code, name = self._get_card_code_name(row)
            if code:
                act_link = menu.addAction(f"⚡ 联动切股: {name}({code})")
                act_link.triggered.connect(lambda: self._on_card_row_selected(row, force=True))
                act_copy = menu.addAction(f"📋 复制代码: {code}")
                act_copy.triggered.connect(lambda: QApplication.clipboard().setText(code))
                desc_it = self.tbl_cards.item(row, _COL_DESC)
                if desc_it and desc_it.text().strip():
                    full_txt = f"{code} {name} | {desc_it.toolTip() or desc_it.text()}"
                    act_sum = menu.addAction("📋 复制完整信号摘要")
                    act_sum.triggered.connect(lambda: QApplication.clipboard().setText(full_txt))
                menu.addSeparator()
        if self._selected_route:
            act_clr = menu.addAction(f"✖ 清除路径过滤 ({self._selected_route})")
            act_clr.triggered.connect(self.clear_route_filter)
        act_ref = menu.addAction("🔄 归并 Spool 并刷新")
        act_ref.triggered.connect(lambda: self.refresh_async(ingest=True))
        menu.exec(self.tbl_cards.viewport().mapToGlobal(pos))

    def _on_scorecard_context_menu(self, pos) -> None:
        """下方红黑榜统一右键菜单（筛选个股 / 复制路径与统计 / 清除过滤）。"""
        item = self.tbl_scorecard.itemAt(pos)
        menu = QMenu(self)
        menu.setStyleSheet(
            "QMenu { background-color: #1a1e2b; color: #e8eef7; border: 1px solid #3c5478; }"
            "QMenu::item:selected { background-color: #2d405c; }"
        )
        if item is not None:
            row = item.row()
            self.tbl_scorecard.selectRow(row)
            r_it = self.tbl_scorecard.item(row, 0)
            route_id = r_it.text().strip() if r_it else ""
            if route_id:
                act_filter = menu.addAction(f"🔍 筛选查看 [{route_id}] 命中个股")
                act_filter.triggered.connect(
                    lambda: (
                        setattr(self, "_pending_nav_route", route_id),
                        self._commit_nav_route_filter(),
                    )
                )
                act_cp_route = menu.addAction(f"📋 复制信号路径: {route_id}")
                act_cp_route.triggered.connect(lambda: QApplication.clipboard().setText(route_id))
                row_vals = [
                    self.tbl_scorecard.item(row, c).text().strip() if self.tbl_scorecard.item(row, c) else ""
                    for c in range(self.tbl_scorecard.columnCount())
                ]
                stats_str = (
                    f"{row_vals[0]} | 分级:{row_vals[1]} | 样本:{row_vals[2]} | "
                    f"T+1胜率:{row_vals[3]}% | T+1均高:{row_vals[4]}% | T+1均收:{row_vals[5]}% | "
                    f"T+3均收:{row_vals[6]}% | 盈亏比:{row_vals[7]}"
                )
                act_cp_stats = menu.addAction("📋 复制该路径实证统计")
                act_cp_stats.triggered.connect(lambda: QApplication.clipboard().setText(stats_str))
                menu.addSeparator()
        if self._selected_route:
            act_clr = menu.addAction("✖ 清除路径过滤（显示全部）")
            act_clr.triggered.connect(self.clear_route_filter)
        act_ref = menu.addAction("🔄 归并 Spool 并刷新")
        act_ref.triggered.connect(lambda: self.refresh_async(ingest=True))
        menu.exec(self.tbl_scorecard.viewport().mapToGlobal(pos))

    def _on_timer_tick(self) -> None:
        if self.isVisible():
            self.refresh_async(ingest=True)

    def showEvent(self, event) -> None:
        super().showEvent(event)
        self._restore_splitter_state()
        if not self._timer.isActive() and self._timer.interval() > 0:
            self._timer.start()
        self.refresh_async(ingest=True)

    def hideEvent(self, event) -> None:
        self._route_nav_timer.stop()
        self.save_layout_state(sync=False)
        if self._timer.isActive():
            self._timer.stop()
        super().hideEvent(event)

    def closeEvent(self, event) -> None:
        self._is_closing = True
        self._route_nav_timer.stop()
        self._splitter_save_timer.stop()
        self.save_layout_state(sync=False)
        if self._timer.isActive():
            self._timer.stop()
        super().closeEvent(event)

    def _on_manual_refresh_clicked(self) -> None:
        """用户手动点击同步按钮：立即展示加载反馈，强制绕过 15s 节流执行真实同步并报告结果。"""
        self.btn_refresh.setEnabled(False)
        self.btn_refresh.setText("⏳ 同步刷新中...")
        self.lbl_status.setStyleSheet("color: #38bdf8; font-size: 11px; font-weight: bold;")
        self.lbl_status.setText("⏳ 正在强制归并 Spool 并同步最新信号主卡与红黑榜...")
        self.refresh_async(ingest=True, force=True)

    def _restore_refresh_button_ui(self) -> None:
        self.btn_refresh.setEnabled(True)
        self.btn_refresh.setText("🔄 同步并刷新")

    def refresh_async(self, ingest: bool = False, force: bool = False) -> None:
        """在后台线程同步近期信号、加载主卡与红黑榜 DTO 并关联内存 df 实时行情，绝不阻塞 UI 主线程。"""
        tier_filter = str(self.cmb_filter.currentData() or "")
        trade_date = str(self.cmb_date.currentData() or "")
        route_filter = str(self._selected_route or "")
        df_ref = self._capture_live_df_ref()
        quote_fn = self._quote_provider if callable(self._quote_provider) else None
        with self._load_lock:
            if self._loading:
                self._pending_refresh = True
                self._pending_ingest = self._pending_ingest or bool(ingest)
                self._pending_force = self._pending_force or bool(force)
                return
            self._loading = True
            self._pending_refresh = False
            self._pending_ingest = False
            self._pending_force = False
            self._render_seq += 1
            req_seq = self._render_seq

        def _worker() -> None:
            payload: Dict[str, Any] = {}
            try:
                t0 = time.perf_counter()
                ledger = self._get_ledger()
                min_iv = 0.0 if force else 15.0
                ingest_stats = ledger.ingest_spools_throttled(min_interval_sec=min_iv) if ingest else {"skipped": 1}
                sync_stats = ledger.ensure_recent_events_synced(min_interval_sec=min_iv) if ingest else {"skipped": 1}
                avail_dates = ledger.query_available_dates(limit=14)
                cards_dto = ledger.query_primary_stock_cards(
                    trade_date=trade_date or None,
                    limit=120,
                    tier_filter=tier_filter,
                    route_filter=route_filter or None,
                )
                repair_updated = 0
                cur_cards = cards_dto.get("cards") or []
                target_day = str(cards_dto.get("trade_date") or trade_date or "").strip()
                if target_day and any(float(c.get("price") or 0.0) <= 0.0 for c in cur_cards):
                    now_r = time.time()
                    last_r = float(self._repaired_days_ts.get(target_day, 0.0))
                    if force or (now_r - last_r) >= 60.0:
                        self._repaired_days_ts[target_day] = now_r
                        rep_stats = ledger.repair_missing_prices_from_trading_db(trade_date=target_day)
                        repair_updated = int(rep_stats.get("updated") or 0)
                        if repair_updated > 0:
                            cards_dto = ledger.query_primary_stock_cards(
                                trade_date=trade_date or None,
                                limit=120,
                                tier_filter=tier_filter,
                                route_filter=route_filter or None,
                            )
                final_cards = cards_dto.get("cards") or []
                card_codes = [_norm_quote_code(c.get("code")) for c in final_cards if c.get("code")]
                live_quotes = extract_live_quotes_from_df(df_ref, card_codes)
                if quote_fn is not None and card_codes:
                    missing_codes = [cd for cd in card_codes if cd not in live_quotes]
                    if missing_codes:
                        try:
                            extra_q = quote_fn(missing_codes)
                            if isinstance(extra_q, dict):
                                for k, v in extra_q.items():
                                    if not isinstance(v, dict):
                                        continue
                                    ep = float(v.get("price") or 0.0)
                                    if ep > 0.0:
                                        nk = _norm_quote_code(k)
                                        ent_q: Dict[str, float] = {"price": ep}
                                        if v.get("day_pct") is not None:
                                            try:
                                                ent_q["day_pct"] = float(v["day_pct"])
                                            except Exception:
                                                pass
                                        live_quotes[nk] = ent_q
                        except Exception:
                            pass
                scorecard = ledger.query_route_scorecard(limit=50)
                payload = {
                    "_seq": req_seq,
                    "cards_dto": cards_dto,
                    "scorecard": scorecard,
                    "live_quotes": live_quotes,
                    "ingest_stats": ingest_stats,
                    "sync_stats": sync_stats,
                    "repair_updated": repair_updated,
                    "avail_dates": avail_dates,
                    "manual": bool(force),
                    "elapsed_ms": int((time.perf_counter() - t0) * 1000),
                }
            except Exception as exc:
                payload = {"_seq": req_seq, "error": str(exc), "manual": bool(force)}
            finally:
                with self._load_lock:
                    self._loading = False
                    again = self._pending_refresh
                    again_ingest = self._pending_ingest
                    again_force = self._pending_force
                    self._pending_refresh = False
                    self._pending_ingest = False
                    self._pending_force = False
                if not self._is_closing:
                    try:
                        self._data_ready.emit(payload)
                    except RuntimeError:
                        pass
                    if again and not self._is_closing:
                        self.refresh_async(ingest=again_ingest, force=again_force)

        threading.Thread(target=_worker, daemon=True, name="UnifiedLedgerTabLoader").start()

    def _apply_payload(self, payload: Any) -> None:
        self._restore_refresh_button_ui()
        if isinstance(payload, dict):
            seq = payload.get("_seq")
            with self._load_lock:
                cur_seq = self._render_seq
            if isinstance(seq, int) and seq < cur_seq:
                return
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
        """将已查询的 DTO 批量落表（不改动列宽，确保用户手动调节的列宽持久保留）。"""
        self._restore_refresh_button_ui()
        if "_seq" not in payload:
            with self._load_lock:
                self._render_seq += 1
        if payload.get("error"):
            self.lbl_status.setStyleSheet("color: #FF5252; font-size: 11px; font-weight: bold;")
            self.lbl_status.setText(f"加载失败: {payload['error']}")
            return

        avail_dates = payload.get("avail_dates")
        if isinstance(avail_dates, list):
            self._sync_date_combo(avail_dates)

        cards_dto = payload.get("cards_dto") or {}
        cards: List[Dict[str, Any]] = cards_dto.get("cards") or []
        scorecard: List[Dict[str, Any]] = payload.get("scorecard") or []
        ingest_stats = payload.get("ingest_stats") or {}

        live_quotes = payload.get("live_quotes")
        if not isinstance(live_quotes, dict):
            card_codes = [_norm_quote_code(c.get("code")) for c in cards if c.get("code")]
            live_quotes = extract_live_quotes_from_df(self._capture_live_df_ref(), card_codes)

        # 1. 渲染主卡表
        tier_rank_map = {"P0_PROTECT": 3, "P1_ACTION": 2, "P2_WATCH": 1}
        self.tbl_cards.setUpdatesEnabled(False)
        self.tbl_cards.blockSignals(True)
        try:
            self.tbl_cards.setRowCount(len(cards))
            for r, c in enumerate(cards):
                tier = str(c.get("priority_tier") or "P2_WATCH")
                color = QColor(_TIER_COLORS.get(tier, "#CFD8DC"))
                code_s = str(c.get("code") or "")
                code6 = _norm_quote_code(code_s)
                stock_name = str(c.get("name") or "")
                desc, tip = format_card_summary_and_badges(
                    summary=str(c.get("summary") or ""),
                    badges=list(c.get("confluence_badges") or []),
                    stock_name=stock_name,
                )
                px = float(c.get("price") or 0.0)
                px_txt = f"{px:.2f}" if px > 0 else "--"

                q = live_quotes.get(code6) or live_quotes.get(code_s) or {}
                cur_px = float(q.get("price") or 0.0)
                cur_px_txt = f"{cur_px:.2f}" if cur_px > 0 else "--"
                since_pct: Optional[float] = (
                    ((cur_px - px) / px * 100.0) if (px > 0.0 and cur_px > 0.0) else None
                )
                since_txt = f"{since_pct:+.2f}%" if since_pct is not None else "--"
                if since_pct is None or abs(since_pct) < 1e-9:
                    since_color = QColor("#90A4AE")
                elif since_pct > 0.0:
                    since_color = QColor("#FF5252")
                else:
                    since_color = QColor("#00E676")

                day_pct = q.get("day_pct")
                px_tip_lines = [
                    f"触发价: {px_txt}",
                    f"当前价(df): {cur_px_txt}",
                    f"触发后涨跌: {since_txt}",
                ]
                if day_pct is not None:
                    try:
                        px_tip_lines.append(f"今日涨跌幅(df): {float(day_pct):+.2f}%")
                    except Exception:
                        pass
                px_tip = "\n".join(px_tip_lines)

                primary_sig = str(c.get("primary_signal") or "")
                ev_cnt = int(c.get("event_count") or 1)
                time_s = str(c.get("time_str") or "--:--:--")
                last_ts_v = float(c.get("last_ts") or 0.0)
                col_specs = (
                    (code_s, code_s, False),
                    (stock_name, stock_name, False),
                    (tier, tier_rank_map.get(tier, 0), False),
                    (primary_sig, primary_sig, False),
                    (str(ev_cnt), ev_cnt, False),
                    (px_txt, px, px <= 0.0),
                    (cur_px_txt, cur_px, cur_px <= 0.0),
                    (since_txt, since_pct if since_pct is not None else 0.0, since_pct is None),
                    (time_s, last_ts_v if last_ts_v > 0.0 else time_s, last_ts_v <= 0.0 and time_s in ("", "--:--:--")),
                    (desc, desc, False),
                )
                for col, (text, sort_key, is_miss) in enumerate(col_specs):
                    it = _SortableTableItem(text, sort_key=sort_key, is_missing=is_miss)
                    if col in (_COL_CODE, _COL_TIER):
                        it.setForeground(QBrush(color))
                    elif col == _COL_SINCE_PCT:
                        it.setForeground(QBrush(since_color))
                    if col == _COL_SIG and primary_sig in _SIGNAL_CN_MAP:
                        it.setToolTip(f"{_SIGNAL_CN_MAP[primary_sig]} ({primary_sig})")
                    elif col in (_COL_LIVE_PX, _COL_SINCE_PCT):
                        it.setToolTip(px_tip)
                    elif col == _COL_DESC:
                        it.setToolTip(tip)
                    if col in (_COL_COUNT, _COL_TRIGGER_PX, _COL_LIVE_PX, _COL_SINCE_PCT, _COL_TIME):
                        it.setTextAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
                    self.tbl_cards.setItem(r, col, it)
            self._apply_table_sort(self.tbl_cards)
        finally:
            self.tbl_cards.blockSignals(False)
            self.tbl_cards.setUpdatesEnabled(True)

        if self._search_keyword:
            self.apply_text_filter(self._search_keyword)

        # 2. 渲染红黑榜
        self.tbl_scorecard.setUpdatesEnabled(False)
        self.tbl_scorecard.blockSignals(True)
        try:
            self.tbl_scorecard.setRowCount(len(scorecard))
            for r, s in enumerate(scorecard):
                tier = str(s.get("recommended_tier") or "P2_WATCH")
                color = QColor(_TIER_COLORS.get(tier, "#CFD8DC"))
                t3 = s.get("avg_t3_close_pct")
                t3_val = float(t3) if t3 is not None else 0.0
                t3_str = f"{t3_val:+.2f}" if t3 is not None else "--"
                route_id = str(s.get("route_id") or "")
                sample_cnt = int(s.get("sample_count") or 0)
                win_pct = float(s.get("win_rate") or 0.0) * 100.0
                t1_hi = float(s.get("avg_t1_high_pct") or 0.0)
                t1_cls = float(s.get("avg_t1_close_pct") or 0.0)
                pf = float(s.get("profit_factor") or 0.0)
                sc_specs = (
                    (route_id, route_id, False),
                    (tier, tier_rank_map.get(tier, 0), False),
                    (str(sample_cnt), sample_cnt, False),
                    (f"{win_pct:.1f}", win_pct, False),
                    (f"{t1_hi:+.2f}", t1_hi, False),
                    (f"{t1_cls:+.2f}", t1_cls, False),
                    (t3_str, t3_val, t3 is None),
                    (f"{pf:.2f}", pf, False),
                )
                for col, (text, sort_key, is_miss) in enumerate(sc_specs):
                    it = _SortableTableItem(text, sort_key=sort_key, is_missing=is_miss)
                    if col in (0, 1):
                        it.setForeground(QBrush(color))
                    if col == 0:
                        sig_part = route_id.split(":", 1)[-1]
                        cn = _SIGNAL_CN_MAP.get(sig_part)
                        if cn:
                            it.setToolTip(f"{cn} | {route_id}\n单击此行可筛选上方对应个股")
                    if col >= 2:
                        it.setTextAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
                    self.tbl_scorecard.setItem(r, col, it)
            self._apply_table_sort(self.tbl_scorecard)
        finally:
            self.tbl_scorecard.blockSignals(False)
            self.tbl_scorecard.setUpdatesEnabled(True)

        day = cards_dto.get("trade_date") or "--"
        n_ev = cards_dto.get("total_events") or 0
        n_stk = cards_dto.get("total_stocks") or 0
        ins = int(ingest_stats.get("inserted") or 0)
        sync_stats = payload.get("sync_stats") or {}
        sync_ins = int(sync_stats.get("inserted") or 0)
        repaired_total = int(sync_stats.get("updated") or 0) + int(payload.get("repair_updated") or 0)
        added_total = ins + sync_ins
        rfilter = cards_dto.get("route_filter") or ""
        scope = cards_dto.get("scope") or "day"
        rf_txt = f" | 路径:{rfilter}({scope})" if rfilter else ""

        if payload.get("manual"):
            now_hms = time.strftime("%H:%M:%S")
            ms = int(payload.get("elapsed_ms") or 0)
            rep_txt = f", 补价{repaired_total}" if repaired_total > 0 else ""
            self.lbl_status.setStyleSheet("color: #00E676; font-size: 11px; font-weight: bold;")
            self.lbl_status.setText(
                f"✅ {now_hms} 已同步(+{added_total}{rep_txt}, {ms}ms) | 日期:{day} | 主卡:{n_stk}股(事件:{n_ev}) | 红黑榜:{len(scorecard)}条{rf_txt}"
            )
            QTimer.singleShot(
                2200,
                lambda: (not self._is_closing) and self.lbl_status.setStyleSheet("color: #aaa; font-size: 11px;"),
            )
        else:
            sp_txt = f" | Spool+{ins}" if "inserted" in ingest_stats else ""
            self.lbl_status.setStyleSheet("color: #aaa; font-size: 11px;")
            self.lbl_status.setText(f"日期:{day} | 主卡:{n_stk}股(事件:{n_ev}) | 红黑榜:{len(scorecard)}条{rf_txt}{sp_txt}")
