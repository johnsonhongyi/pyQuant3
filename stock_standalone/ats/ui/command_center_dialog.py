# -*- coding: utf-8 -*-
"""
ats/ui/command_center_dialog.py — 实盘决策与持仓作战总台（一屏总台）

核心布局：
1. 顶部：生态红黄绿灯 + 连跌天数 + 近3日大涨次日杀跌率 + 快捷按钮（刷新 / 粘贴TDX持仓 / 导入TDX文件 / 登记持仓）
2. 上左：昨日买入 & 现有持仓结构四态监控（TDX导出 / 手动登记 / trade_records / 模拟仓 / SBC盯盘）
3. 上右：今日唯一可买精选清单（过生态门禁、动态诱多过滤、未封板可买度检验；冰点日允许 0 只强买）
4. 下部双 Tab：
   - Tab A: 近期信号全局归集（近10日次日低开/杀跌<-3%/诱多/T+1/T+3体检）
   - Tab B: 语音/弹窗全量回放（防错过，含实时报后涨跌与被拦截明细）

工程规范：
- 所有磁盘 / SQLite / 分钟缓存 IO 在后台 daemon 线程执行，经 pyqtSignal 回投主线程渲染；
- 独立配置持久化（sys_utils.get_conf_path("command_center_layout.json")）；
- 隐藏/关闭自动停表，零后台浪费。
"""

from __future__ import annotations

import json
import logging
import math
import os
import sys
import tempfile
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

from PyQt6.QtCore import QEvent, QObject, QRect, Qt, QTimer, pyqtSignal
from PyQt6.QtGui import QBrush, QColor
from PyQt6.QtWidgets import (
    QAbstractItemView,
    QApplication,
    QCheckBox,
    QComboBox,
    QDialog,
    QDoubleSpinBox,
    QFileDialog,
    QFormLayout,
    QFrame,
    QGroupBox,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QMenu,
    QMessageBox,
    QPushButton,
    QSpinBox,
    QSplitter,
    QTableWidget,
    QTableWidgetItem,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)

from ats.holdings_sync_hub import (
    HoldingRecord,
    evaluate_holdings_structure,
    parse_tdx_clipboard_text,
    parse_tdx_export_file,
    remove_manual_holding,
    sync_all_holdings,
    upsert_manual_holding,
)
from ats.market_regime_and_trap_evaluator import (
    MarketRegimeTrapEvaluator,
    load_minute_cache_daily_ohlc,
)
from ats.today_buyable_selector import build_today_buyable_candidates
from ats.unified_signal_ledger import get_unified_ledger
from tk_gui_modules.window_opacity import set_window_opacity_safe

logger = logging.getLogger("ats.command_center")

_C_RED = QColor("#ff5252")
_C_GREEN = QColor("#00e676")
_C_YELLOW = QColor("#ffd54f")
_C_CYAN = QColor("#4dd0e1")
_C_GRAY = QColor("#90a4ae")
_C_WHITE = QColor("#e2e8f0")

_HOLD_HEADERS = [
    "来源", "代码", "名称", "买日", "成本", "现价", "浮盈%", "最高/回吐", "结构状态", "动作指引 / 失效位",
]
_BUY_HEADERS = [
    "代码", "名称", "类型", "可买度", "触发价", "现价", "涨幅%", "VWAP乖离", "报后%", "失效位", "门禁", "理由",
]
_ROUTE_HEADERS = [
    "信号路线", "中文名", "样本", "低开%", "杀跌<-3%", "诱多%", "收红%", "T1开均", "T1高均", "T1收均", "T3收均", "门禁",
]
_ALERT_HEADERS = [
    "时间", "来源", "代码", "名称", "分级", "触发价", "现价", "报后%", "状态", "播报文案 / 理由",
]
_CONV_HEADERS = [
    "代码", "名称", "状态", "质量分", "共振源", "涨幅%", "均线偏离", "量比", "播报", "递进 / 拦截说明",
]

# 四张表的默认极窄列宽、最小列宽与自动适配上限（不传给 setup_header_persistence.max_widths，以免限制用户手动拉宽）
_TABLE_COL_SPECS: Dict[str, Dict[str, Any]] = {
    "holdings": {
        "config_key": "cc_holdings_header_v1",
        "legacy_key": "hold_widths",
        "default": [62, 56, 64, 76, 60, 60, 58, 92, 108, 175],
        "min": [48, 48, 52, 68, 54, 54, 50, 80, 86, 120],
        "max": {0: 84, 1: 72, 2: 90, 3: 92, 4: 78, 5: 78, 6: 76, 7: 124, 8: 145},
    },
    "buyable": {
        "config_key": "cc_buyable_header_v1",
        "legacy_key": "buy_widths",
        "default": [56, 64, 64, 84, 56, 56, 58, 68, 54, 56, 56, 160],
        "min": [48, 52, 54, 72, 50, 50, 50, 62, 48, 50, 50, 110],
        "max": {0: 72, 1: 88, 2: 88, 3: 110, 4: 74, 5: 74, 6: 74, 7: 84, 8: 72, 9: 74, 10: 76},
    },
    "routes": {
        "config_key": "cc_routes_header_v1",
        "legacy_key": "route_widths",
        "default": [165, 96, 54, 58, 68, 58, 58, 62, 62, 62, 62, 84],
        "min": [120, 76, 44, 48, 60, 48, 48, 52, 52, 52, 52, 68],
        "max": {0: 240, 1: 140, 2: 76, 3: 76, 4: 86, 5: 76, 6: 76, 7: 80, 8: 80, 9: 80, 10: 80},
    },
    "alerts": {
        "config_key": "cc_alerts_header_v1",
        "legacy_key": "alert_widths",
        "default": [78, 82, 56, 66, 78, 58, 58, 58, 76, 360],
        "min": [64, 64, 48, 52, 64, 50, 50, 50, 60, 160],
        "max": {0: 110, 1: 120, 2: 72, 3: 90, 4: 100, 5: 76, 6: 76, 7: 76, 8: 100},
    },
    "convergence": {
        "config_key": "cc_convergence_header_v1",
        "legacy_key": "conv_widths",
        "default": [58, 68, 84, 58, 120, 60, 64, 54, 56, 260],
        "min": [48, 52, 64, 48, 80, 50, 54, 46, 46, 120],
        "max": {0: 74, 1: 90, 2: 108, 3: 74, 4: 180, 5: 78, 6: 82, 7: 72, 8: 72},
    },
}


def _is_legacy_placeholder_widths(ws: Any, col_count: int) -> bool:
    """判定旧版列宽列表是否为 Qt 默认的 100px 占位宽度（最后一列可能因 stretchLastSection 不同）。"""
    if not isinstance(ws, list) or len(ws) != col_count or col_count < 3:
        return True
    try:
        vals = [int(w) for w in ws]
    except Exception:
        return True
    if any(w < 24 for w in vals):
        return True
    # 前 col_count - 1 列全部等于 100 即视为未手动调整过的旧版占位快照
    return all(w == 100 for w in vals[:-1])


class _NoHAutoScrollTableWidget(QTableWidget):
    """禁止点击右侧宽列或切换行时 Qt 自动横向跳动裁切左侧代码列，同时保留纵向滚动与手动横滚。"""

    def scrollTo(self, index, hint=QAbstractItemView.ScrollHint.EnsureVisible):
        hbar = self.horizontalScrollBar()
        saved_h = hbar.value() if hbar is not None else 0
        super().scrollTo(index, hint)
        if hbar is not None and hbar.value() != saved_h:
            hbar.setValue(saved_h)


class _CommandTableKeyNavFilter(QObject):
    """键盘上下键/翻页键移动选中行后延迟一拍联动，防止自动刷新期间 currentCellChanged 被吞。"""

    _NAV_KEYS = frozenset({
        Qt.Key.Key_Up,
        Qt.Key.Key_Down,
        Qt.Key.Key_PageUp,
        Qt.Key.Key_PageDown,
        Qt.Key.Key_Home,
        Qt.Key.Key_End,
    })

    def __init__(self, table: QTableWidget, on_row_changed: Callable[[int], None]):
        super().__init__(table)
        self._table = table
        self._on_row_changed = on_row_changed
        table.installEventFilter(self)

    def eventFilter(self, obj: QObject, event: QEvent) -> bool:  # noqa: N802
        if event.type() == QEvent.Type.KeyPress and event.key() in self._NAV_KEYS:
            QTimer.singleShot(0, self._emit_current)
        return False

    def _emit_current(self) -> None:
        try:
            row = self._table.currentRow()
            if row >= 0 and callable(self._on_row_changed):
                self._on_row_changed(row)
        except Exception:
            pass


def _is_pytest() -> bool:
    return bool(os.environ.get("PYTEST_CURRENT_TEST") or "pytest" in sys.modules)


def _layout_config_path() -> Path:
    if _is_pytest():
        return Path(tempfile.gettempdir()) / "ats_test_command_center_layout.json"
    try:
        from sys_utils import get_app_root, get_conf_path
        return Path(get_conf_path("command_center_layout.json", get_app_root()))
    except Exception:
        return Path(tempfile.gettempdir()) / "command_center_layout.json"


def should_auto_open_command_center(layout_path: Optional[str | Path] = None) -> bool:
    """读取作战总台持久化开关：仅当上次退出 ATS 时仍保持打开/磁吸态才自动随 ATS 启动。"""
    path = Path(layout_path) if layout_path else _layout_config_path()
    try:
        if not path.is_file():
            return False
        from ats.ui.styles import load_config_node
        return bool(load_config_node("is_open", False, config_path=str(path)))
    except Exception:
        return False


_UNSET = object()
_MISSING_TEXTS = frozenset({"", "-", "--", "---", "--:--:--", "null", "None", "N/A"})
_HOLD_STATUS_RANK = {
    "STOP_LOSS": 0,
    "TAKE_PROFIT": 1,
    "T0_LOCKED": 2,
    "HOLD": 3,
}
_BUY_GATE_RANK = {
    "BLOCK": 0,
    "WARN": 1,
    "ALLOW": 2,
}
_ROUTE_GATE_RANK = {
    "BLOCK_TRAP": 0,
    "DOWNWEIGHT": 1,
    "ALLOW": 2,
}


def _clean_float(val: Any) -> Optional[float]:
    if val is None:
        return None
    try:
        fv = float(val)
    except (TypeError, ValueError):
        return None
    if math.isnan(fv) or math.isinf(fv):
        return None
    return fv


class _CommandSortItem(QTableWidgetItem):
    """作战台全列强类型排序项：支持数值/元组/排名/日期/文本精确比较，空值在升/降序下均沉底。"""

    def __init__(self, text: str, sort_key: Any = None):
        super().__init__(str(text))
        self._sort_key = sort_key

    def __lt__(self, other: QTableWidgetItem) -> bool:
        if not isinstance(other, _CommandSortItem):
            return self.text() < other.text()
        tbl = self.tableWidget() or other.tableWidget()
        is_desc = False
        if tbl is not None:
            hdr = tbl.horizontalHeader()
            if hdr is not None:
                is_desc = hdr.sortIndicatorOrder() == Qt.SortOrder.DescendingOrder

        a = self._sort_key
        b = other._sort_key
        a_empty = a is None
        b_empty = b is None
        if a_empty != b_empty:
            return a_empty if is_desc else b_empty
        if a_empty and b_empty:
            return self.text() < other.text()
        if a == b:
            return self.text() < other.text()
        if type(a) is type(b):
            return a < b
        if isinstance(a, (int, float)) and isinstance(b, (int, float)):
            return float(a) < float(b)
        return str(a) < str(b)


def _num_item(val: Optional[float], fmt: str = "{:.2f}", color: Optional[QColor] = None) -> _CommandSortItem:
    fv = _clean_float(val)
    if fv is None:
        it = _CommandSortItem("-", sort_key=None)
        it.setData(Qt.ItemDataRole.UserRole, None)
    else:
        it = _CommandSortItem(fmt.format(fv), sort_key=fv)
        it.setData(Qt.ItemDataRole.UserRole, fv)
    it.setTextAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
    if color is not None:
        it.setForeground(QBrush(color))
    return it


def _txt_item(
    text: str,
    color: Optional[QColor] = None,
    user_data: Any = None,
    sort_key: Any = _UNSET,
) -> _CommandSortItem:
    s = str(text)
    if sort_key is _UNSET:
        key = None if s.strip() in _MISSING_TEXTS else s.strip()
    else:
        key = sort_key
    it = _CommandSortItem(s, sort_key=key)
    if color is not None:
        it.setForeground(QBrush(color))
    if user_data is not None:
        it.setData(Qt.ItemDataRole.UserRole, user_data)
    return it


def _live_price_from_df(live_df: Any, code: str) -> float:
    if live_df is None or getattr(live_df, "empty", True) or not code:
        return 0.0
    try:
        row = None
        if code in live_df.index:
            row = live_df.loc[code]
            if hasattr(row, "iloc") and getattr(row, "ndim", 1) > 1:
                row = row.iloc[0]
        elif hasattr(live_df, "columns") and "code" in live_df.columns:
            col_s = live_df["code"].astype(str).str.strip().str.zfill(6)
            sub = live_df.loc[col_s == code]
            if not getattr(sub, "empty", True):
                row = sub.iloc[0]
        if row is None:
            return 0.0
        for k in ("trade", "price", "close", "now"):
            if k in row:
                fv = float(row.get(k) or 0.0)
                if fv > 0.0:
                    return fv
    except Exception:
        return 0.0
    return 0.0


def _set_row_tooltip(tbl: QTableWidget, row: int, tip: str) -> None:
    """为整行所有非空单元格设置统一的结构化悬浮卡片提示。"""
    if not tip:
        return
    for col in range(tbl.columnCount()):
        it = tbl.item(row, col)
        if it is not None:
            it.setToolTip(tip)


class ManualHoldingDialog(QDialog):
    """轻量手动登记/编辑实盘持仓弹窗。"""

    def __init__(self, parent=None, *, code: str = "", name: str = "", cost_price: float = 0.0,
                 shares: float = 100.0, buy_date: str = "", note: str = ""):
        super().__init__(parent)
        self.setWindowTitle("登记/编辑实盘持仓")
        self.setModal(True)
        self.resize(360, 260)
        try:
            from ats.ui.styles import TOOLTIP_STYLE, apply_dark_tooltip_palette
            self.setStyleSheet(
                "QDialog { background-color: #0f141c; color: #e2e8f0; }"
                "QLabel { color: #cbd5e1; }"
                "QLineEdit { background-color: #131a24; color: #e2e8f0; border: 1px solid #334155; border-radius: 3px; padding: 3px 6px; }"
                "QPushButton { background-color: #1e293b; color: #e2e8f0; border: 1px solid #334155; border-radius: 4px; padding: 4px 12px; }"
                "QPushButton:hover { background-color: #334155; }"
                + TOOLTIP_STYLE
            )
            apply_dark_tooltip_palette(self)
        except Exception:
            pass

        lay = QVBoxLayout(self)
        form = QFormLayout()
        self.ed_code = QLineEdit(str(code))
        self.ed_name = QLineEdit(str(name))
        self.ed_cost = QLineEdit(f"{cost_price:.2f}" if cost_price > 0 else "")
        self.ed_shares = QLineEdit(f"{shares:.0f}" if shares > 0 else "100")
        self.ed_date = QLineEdit(buy_date or datetime.now().strftime("%Y-%m-%d"))
        self.ed_note = QLineEdit(str(note))

        form.addRow("股票代码:", self.ed_code)
        form.addRow("股票名称:", self.ed_name)
        form.addRow("买入成本价:", self.ed_cost)
        form.addRow("持仓股数:", self.ed_shares)
        form.addRow("买入日期:", self.ed_date)
        form.addRow("备注/买点:", self.ed_note)
        lay.addLayout(form)

        btn_row = QHBoxLayout()
        btn_row.addStretch()
        btn_ok = QPushButton("保存")
        btn_cancel = QPushButton("取消")
        btn_ok.clicked.connect(self.accept)
        btn_cancel.clicked.connect(self.reject)
        btn_row.addWidget(btn_ok)
        btn_row.addWidget(btn_cancel)
        lay.addLayout(btn_row)

    def get_values(self) -> Dict[str, Any]:
        def _f(txt: str, default: float = 0.0) -> float:
            try:
                return float(str(txt).strip())
            except Exception:
                return default

        return {
            "code": self.ed_code.text().strip(),
            "name": self.ed_name.text().strip(),
            "cost_price": _f(self.ed_cost.text(), 0.0),
            "shares": _f(self.ed_shares.text(), 100.0),
            "buy_date": self.ed_date.text().strip(),
            "note": self.ed_note.text().strip(),
        }


def _format_dock_window_title(payload: Dict[str, Any]) -> str:
    """按 magnetic_dock._handle_caption 规范格式化作战台标题，驱动磁吸把手实时显示统计摘要。"""
    reg = payload.get("regime") or {}
    light = str(reg.get("regime_light") or "YELLOW_SELECTIVE")
    light_tag = "🔴防" if light == "RED_DEFENSE" else ("🟢攻" if light == "GREEN_OFFENSE" else "🟡分")

    holdings = payload.get("holdings") or []
    hold_cnt = len(holdings)
    sl_cnt = sum(1 for r in holdings if r.get("status_code") == "STOP_LOSS")
    tp_cnt = sum(1 for r in holdings if r.get("status_code") == "TAKE_PROFIT")
    buyable = payload.get("buyable") or {}
    allowed_cnt = int(buyable.get("allowed_count") or 0)

    parts = [light_tag]
    if sl_cnt > 0:
        parts.append(f"损{sl_cnt}")
    if tp_cnt > 0:
        parts.append(f"盈{tp_cnt}")
    parts.append(f"买{allowed_cnt}")
    return f"🎯 实盘决策与持仓作战总台 | {' '.join(parts)} (共 {hold_cnt} 只)"


class CommandCenterDialog(QWidget):
    """一屏实盘决策与持仓作战总台（系统级独立顶层窗口 · 完整磁吸与实时把手统计）。"""

    code_selected = pyqtSignal(str, str)
    open_sbc_requested = pyqtSignal(str, str)
    open_detail_requested = pyqtSignal(str, str)
    _sig_payload_ready = pyqtSignal(dict)

    def __init__(
        self,
        parent=None,
        *,
        live_df_provider: Optional[Callable[[], Any]] = None,
        root_dir: Optional[str | Path] = None,
        minute_cache_path: Optional[str | Path] = None,
        manual_holdings_path: Optional[str | Path] = None,
        layout_config_path: Optional[str | Path] = None,
        evaluator: Optional[MarketRegimeTrapEvaluator] = None,
        ledger: Any = None,
        catcher_engine: Any = None,
        convergence_hub: Any = None,
        auto_start_timer: bool = True,
    ):
        # 传 None 彻底剥离 Win32 HWND Owner 从属关系，成为独立顶层窗口，避免阻塞或压制 ATS 主窗口
        super().__init__(None)
        self._py_parent = parent
        self.setObjectName("CommandCenterDialog")
        self.setAttribute(Qt.WidgetAttribute.WA_QuitOnClose, False)
        self.setWindowTitle("🎯 实盘决策与持仓作战总台 (只读辅助 · 绝不自动下单)")
        self.setMinimumSize(520, 340)
        self.resize(1380, 820)

        self._live_df_provider = live_df_provider
        self._root_dir = Path(root_dir) if root_dir else None
        self._minute_cache_path = Path(minute_cache_path) if minute_cache_path else None
        self._manual_holdings_path = Path(manual_holdings_path) if manual_holdings_path else None
        self._layout_path = Path(layout_config_path) if layout_config_path else _layout_config_path()
        self._evaluator = evaluator or MarketRegimeTrapEvaluator.get_instance()
        self._ledger = ledger if ledger is not None else get_unified_ledger()
        self._catcher_engine = catcher_engine
        self._convergence_hub = convergence_hub
        self._auto_start_timer = bool(auto_start_timer)
        self._conv_cfg_dirty: bool = False
        self._conv_cfg_syncing: bool = False
        self._conv_cfg_last_ver: int = -1
        self._conv_last_snapshot: Dict[str, Any] = {}
        self._conv_tab_index: int = -1
        self._conv_last_tab_text: str = ""
        self._extra_tdx_records: List[HoldingRecord] = []
        self._refreshing = False
        self._closed = False
        self._closing_with_ats: bool = False
        self._is_open_state: bool = True
        self._is_rendering = False
        self._is_auto_fitting = False
        self._needs_full_render = False
        self._last_linked_sig: tuple = ()
        self._last_linked_ts: float = 0.0
        self._last_window_title: str = ""
        self._last_guidance_text: str = ""
        self._table_user_customized: Dict[str, bool] = {}
        self._table_auto_fitted: Dict[str, bool] = {}
        self._table_sort_state: Dict[str, Optional[tuple[int, Qt.SortOrder]]] = {}
        self._key_nav_filters: List[_CommandTableKeyNavFilter] = []
        self._last_payload: Dict[str, Any] = {}

        # 标准磁吸状态属性（与 QtMagneticDockAdapter / ATSWindowManager 契约对齐）
        self.anchor_edge: Optional[str] = None
        self.is_hidden_state: bool = False
        self.normal_geometry: Optional[QRect] = None
        self.stays_on_top: bool = self._load_stays_on_top()
        self.hover_ticks: int = 0
        self.leave_ticks: int = 0
        self._is_dragging: bool = False
        self._in_snap_action: bool = False
        self.anim_group = None
        self._last_show_time: float = 0.0
        self._has_hovered_since_show: bool = False
        self._is_auto_popping: bool = False
        self._top_restore_dock = None

        flags = (
            Qt.WindowType.Window
            | Qt.WindowType.WindowMinimizeButtonHint
            | Qt.WindowType.WindowMaximizeButtonHint
            | Qt.WindowType.WindowCloseButtonHint
        )
        if self.stays_on_top:
            flags |= Qt.WindowType.WindowStaysOnTopHint
        self.setWindowFlags(flags)

        self.hover_timer = QTimer(self)
        self.hover_timer.setInterval(100)
        self.hover_timer.timeout.connect(self._check_hover)

        self.snap_timer = QTimer(self)
        self.snap_timer.setSingleShot(True)
        self.snap_timer.setInterval(350)
        self.snap_timer.timeout.connect(self._detect_and_snap)

        self._status_revert_timer = QTimer(self)
        self._status_revert_timer.setSingleShot(True)
        self._status_revert_timer.setInterval(3000)
        self._status_revert_timer.timeout.connect(self._restore_guidance_text)

        self._layout_save_timer = QTimer(self)
        self._layout_save_timer.setSingleShot(True)
        self._layout_save_timer.setInterval(400)
        self._layout_save_timer.timeout.connect(lambda: self._save_window_layout(sync=False))

        from tk_gui_modules.magnetic_dock import bind_qt_magnetic_dock
        self._magnetic_dock = bind_qt_magnetic_dock(
            self,
            title="作战总台",
            accent_color="#f59e0b",
            margin=35,
            allow_bottom=True,
            min_width=520,
            min_height=340,
            on_state_saved=lambda: self._save_window_layout(sync=False),
            on_status_message=self._on_magnetic_status,
            on_after_show=self._on_after_dock_show,
        )

        self._sig_payload_ready.connect(self._apply_payload)
        self._build_ui()
        self._setup_table_persistence()
        self._restore_layout()

        self._timer = QTimer(self)
        self._timer.setInterval(10000)
        self._timer.timeout.connect(self._on_periodic_refresh)
        self._conv_fast_timer = QTimer(self)
        self._conv_fast_timer.setInterval(2000)
        self._conv_fast_timer.timeout.connect(self._refresh_convergence_fast)
        self._conv_preview_timer = QTimer(self)
        self._conv_preview_timer.setSingleShot(True)
        self._conv_preview_timer.setInterval(250)
        self._conv_preview_timer.timeout.connect(self._update_conv_preview_status)
        self._conv_emits_sig = None
        self._conv_pool_sig = None
        self._conv_last_thr_cfg = None
        if auto_start_timer:
            self._timer.start()
            QTimer.singleShot(50, self.refresh_async)

    def _build_ui(self) -> None:
        from ats.ui.styles import TOOLTIP_STYLE, apply_dark_tooltip_palette, install_dark_tooltip_card

        self.setStyleSheet("""
            QWidget#CommandCenterDialog { background-color: #0f141c; color: #e2e8f0; }
            QGroupBox { border: 1px solid #263242; border-radius: 5px; margin-top: 8px; font-weight: bold; color: #cbd5e1; }
            QGroupBox::title { subcontrol-origin: margin; left: 8px; padding: 0 4px; }
            QTableWidget { background-color: #131a24; color: #e2e8f0; gridline-color: #1f2937; selection-background-color: #1e3a5f; font-size: 9pt; }
            QTableWidget::item { padding: 0px 3px; }
            QHeaderView::section { background-color: #1a2332; color: #94a3b8; border: 1px solid #263242; padding: 2px 3px; font-size: 8.5pt; }
            QHeaderView::section:hover { background-color: #243247; color: #e2e8f0; }
            QPushButton { background-color: #1e293b; color: #e2e8f0; border: 1px solid #334155; border-radius: 4px; padding: 4px 10px; }
            QPushButton:hover { background-color: #334155; }
            QLineEdit, QComboBox, QSpinBox, QDoubleSpinBox { background-color: #131a24; color: #e2e8f0; border: 1px solid #334155; border-radius: 3px; padding: 2px 5px; }
            QTabWidget::pane { border: 1px solid #263242; }
            QTabBar::tab { background-color: #161f2c; color: #94a3b8; padding: 5px 14px; border: 1px solid #263242; }
            QTabBar::tab:selected { background-color: #1e3a5f; color: #00e676; font-weight: bold; }
            QMenu { background-color: #1a2332; color: #e2e8f0; border: 1px solid #334155; padding: 4px; }
            QMenu::item:selected { background-color: #1e3a5f; color: #00e676; }
        """ + TOOLTIP_STYLE)
        apply_dark_tooltip_palette(self)
        root_lay = QVBoxLayout(self)
        root_lay.setContentsMargins(8, 8, 8, 8)
        root_lay.setSpacing(6)

        # ── 1. 顶部生态红黄绿灯 & 快捷操作栏 ──
        top_bar = QHBoxLayout()
        self.lbl_regime = QLabel("⏳ 正在加载市场生态与诱多杀跌体检...")
        self.lbl_regime.setStyleSheet(
            "background-color: #1e293b; color: #ffd54f; font-weight: bold; "
            "font-size: 10pt; padding: 6px 12px; border-radius: 5px; border: 1px solid #334155;"
        )
        self.lbl_regime.setWordWrap(True)
        top_bar.addWidget(self.lbl_regime, 1)

        self.btn_refresh = QPushButton("🔄 刷新")
        self.btn_compact_cols = QPushButton("↔️ 极窄列")
        self.btn_compact_cols.setToolTip("按当前数据内容自动极窄适配全部表格列宽并保存（右键表头也可单独适配或恢复默认）")
        self.btn_paste_tdx = QPushButton("📋 粘贴TDX持仓")
        self.btn_import_tdx = QPushButton("📂 导入TDX文件")
        self.btn_add_holding = QPushButton("➕ 登记持仓")
        self.chk_on_top = QCheckBox("📌置顶")
        self.chk_on_top.setChecked(self.stays_on_top)
        self.chk_on_top.setToolTip("切换窗口置顶 (T 键)；开启置顶自动退出贴边磁吸，取消置顶恢复原贴边")
        self.chk_on_top.setStyleSheet("QCheckBox { color: #cbd5e1; font-size: 8.5pt; padding: 0px 4px; }")
        self.chk_on_top.toggled.connect(self._on_stays_on_top_toggled)
        self.btn_refresh.clicked.connect(lambda: self.refresh_async(force_regime=True))
        self.btn_compact_cols.clicked.connect(self._on_compact_all_tables_clicked)
        self.btn_paste_tdx.clicked.connect(self._on_paste_tdx_clipboard)
        self.btn_import_tdx.clicked.connect(self._on_import_tdx_file)
        self.btn_add_holding.clicked.connect(self._on_add_manual_holding)
        for b in (self.btn_refresh, self.btn_compact_cols, self.btn_paste_tdx, self.btn_import_tdx, self.btn_add_holding):
            top_bar.addWidget(b)
        top_bar.addWidget(self.chk_on_top)
        try:
            from ats.ui.styles import bind_top_shortcut
            bind_top_shortcut(self)
        except Exception:
            pass
        root_lay.addLayout(top_bar)

        self.lbl_guidance = QLabel("")
        self.lbl_guidance.setStyleSheet("color: #cbd5e1; font-size: 9pt; padding: 2px 6px;")
        root_lay.addWidget(self.lbl_guidance)

        # ── 2. 上下主分割器 ──
        self.v_split = QSplitter(Qt.Orientation.Vertical)
        self.top_split = QSplitter(Qt.Orientation.Horizontal)

        # 左栏：昨日买入 & 现有持仓结构
        grp_hold = QGroupBox("💼 昨日买入 & 现有持仓结构监控（单击/上下键联动 / 双击SBC / 右键详情）")
        hl = QVBoxLayout(grp_hold)
        self.lbl_hold_summary = QLabel("持仓: 0 只")
        self.lbl_hold_summary.setStyleSheet("color: #94a3b8; font-size: 8.5pt;")
        hl.addWidget(self.lbl_hold_summary)

        self.tbl_holdings = self._make_table(_HOLD_HEADERS)
        self._bind_stock_table_interactions(self.tbl_holdings, 1, 2)
        self.tbl_holdings.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.tbl_holdings.customContextMenuRequested.connect(self._on_holdings_context_menu)
        hl.addWidget(self.tbl_holdings)
        self.top_split.addWidget(grp_hold)

        # 右栏：今日唯一可买精选
        grp_buy = QGroupBox("🎯 今日唯一可买精选（生态门禁 + 动态诱多率 + 未封板可买）")
        bl = QVBoxLayout(grp_buy)
        buy_ctrl = QHBoxLayout()
        self.chk_only_allowed = QCheckBox("仅看门禁放行")
        self.chk_only_allowed.setChecked(True)
        self.chk_only_buyable = QCheckBox("仅未封板可买")
        self.chk_only_buyable.setChecked(True)
        self.chk_only_allowed.toggled.connect(lambda _v: self.refresh_async())
        self.chk_only_buyable.toggled.connect(lambda _v: self.refresh_async())
        self.lbl_buy_banner = QLabel("")
        self.lbl_buy_banner.setStyleSheet("color: #ffd54f; font-size: 8.5pt; font-weight: bold;")
        buy_ctrl.addWidget(self.chk_only_allowed)
        buy_ctrl.addWidget(self.chk_only_buyable)
        buy_ctrl.addStretch()
        buy_ctrl.addWidget(self.lbl_buy_banner)
        bl.addLayout(buy_ctrl)

        self.tbl_buyable = self._make_table(_BUY_HEADERS)
        self._bind_stock_table_interactions(self.tbl_buyable, 0, 1)
        self.tbl_buyable.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.tbl_buyable.customContextMenuRequested.connect(self._on_buyable_context_menu)
        bl.addWidget(self.tbl_buyable)
        self.top_split.addWidget(grp_buy)
        self.top_split.setSizes([680, 680])
        self.top_split.splitterMoved.connect(lambda *_: self._layout_save_timer.start())
        self.v_split.addWidget(self.top_split)

        # ── 3. 下部双 Tab：全局归集 + 报警回放 ──
        self.bottom_tabs = QTabWidget()

        tab_routes = QWidget()
        rl = QVBoxLayout(tab_routes)
        self.tbl_routes = self._make_table(_ROUTE_HEADERS)
        rl.addWidget(self.tbl_routes)
        self.bottom_tabs.addTab(tab_routes, "📊 近期信号全局归集（近10日次日体检）")

        tab_alerts = QWidget()
        al = QVBoxLayout(tab_alerts)
        al_ctrl = QHBoxLayout()
        self.cmb_alert_src = QComboBox()
        self.cmb_alert_src.addItems(["全部", "潮汐", "梯度热榜", "live_strategy", "龙头", "天梯", "大盘"])
        self.chk_alert_delivered = QCheckBox("仅已发声播报")
        self.ed_alert_search = QLineEdit()
        self.ed_alert_search.setPlaceholderText("按代码 / 名称 / 关键词筛选...")
        self.cmb_alert_src.currentIndexChanged.connect(lambda _i: self.refresh_async())
        self.chk_alert_delivered.toggled.connect(lambda _v: self.refresh_async())
        self.ed_alert_search.returnPressed.connect(self.refresh_async)
        al_ctrl.addWidget(QLabel("来源:"))
        al_ctrl.addWidget(self.cmb_alert_src)
        al_ctrl.addWidget(self.chk_alert_delivered)
        al_ctrl.addWidget(self.ed_alert_search, 1)
        al.addLayout(al_ctrl)

        self.tbl_alerts = self._make_table(_ALERT_HEADERS)
        self._bind_stock_table_interactions(self.tbl_alerts, 2, 3)
        self.tbl_alerts.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.tbl_alerts.customContextMenuRequested.connect(self._on_alerts_context_menu)
        al.addWidget(self.tbl_alerts)
        self.bottom_tabs.addTab(tab_alerts, "🔔 语音/弹窗全量回放（防错过）")

        # Tab C: 信号收敛池（实时播报计数/内容流 + 策略阈值热调 + 自适应跟进）
        tab_conv = QWidget()
        cv_lay = QVBoxLayout(tab_conv)
        cv_lay.setContentsMargins(4, 4, 4, 4)
        cv_lay.setSpacing(4)

        # 第 1 行：实时播报计数条 + 折叠调参按钮
        cv_top_row = QHBoxLayout()
        cv_top_row.setContentsMargins(0, 0, 0, 0)
        cv_top_row.setSpacing(6)
        self.lbl_conv_summary = QLabel("信号收敛池: 尚未加载")
        self.lbl_conv_summary.setStyleSheet("color: #cbd5e1; font-size: 8.5pt; padding: 2px 4px;")
        self.lbl_conv_summary.setWordWrap(True)
        cv_top_row.addWidget(self.lbl_conv_summary, 1)

        self.btn_conv_cfg_toggle = QPushButton("⚙️ 参数调优")
        self.btn_conv_cfg_toggle.setCheckable(True)
        self.btn_conv_cfg_toggle.setChecked(True)
        self.btn_conv_cfg_toggle.setToolTip("展开或收起播报策略阈值热调面板")
        self.btn_conv_cfg_toggle.setStyleSheet(
            "QPushButton { background-color: #1e293b; color: #ffd54f; border: 1px solid #334155; padding: 2px 8px; font-size: 8.5pt; }"
            "QPushButton:checked { background-color: #2c2614; border: 1px solid #f59e0b; }"
        )
        cv_top_row.addWidget(self.btn_conv_cfg_toggle)
        cv_lay.addLayout(cv_top_row)

        # 第 2 行：自适应跟进状态与一键快速微调条
        cv_adapt_row = QHBoxLayout()
        cv_adapt_row.setContentsMargins(0, 0, 0, 0)
        cv_adapt_row.setSpacing(6)
        self.chk_conv_auto_adapt = QCheckBox("🤖 自适应跟进")
        self.chk_conv_auto_adapt.setToolTip("开启后按10分钟播报节拍在安全护栏内自动微调当前生态门槛（最小冷却5分钟）并持久化")
        self.chk_conv_auto_adapt.setStyleSheet("QCheckBox { color: #93c5fd; font-size: 8.5pt; font-weight: bold; }")
        self.chk_conv_auto_adapt.toggled.connect(self._on_conv_auto_adapt_toggled)
        cv_adapt_row.addWidget(self.chk_conv_auto_adapt)

        self.lbl_conv_adapt = QLabel("节拍诊断: 等待数据...")
        self.lbl_conv_adapt.setStyleSheet("color: #94a3b8; font-size: 8.5pt; padding: 1px 4px;")
        self.lbl_conv_adapt.setWordWrap(True)
        cv_adapt_row.addWidget(self.lbl_conv_adapt, 1)

        self.btn_conv_accept_adapt = QPushButton("✨ 采纳建议")
        self.btn_conv_accept_adapt.setToolTip("立即采纳当前自适应节拍建议并保存")
        self.btn_conv_accept_adapt.setStyleSheet("QPushButton { background-color: #163042; color: #7dd3fc; border: 1px solid #0284c7; padding: 2px 8px; font-size: 8.5pt; }")
        self.btn_conv_accept_adapt.clicked.connect(self._on_conv_accept_adapt)
        cv_adapt_row.addWidget(self.btn_conv_accept_adapt)

        self.btn_conv_loosen = QPushButton("🔽 松一档(-3)")
        self.btn_conv_loosen.setToolTip("快速放宽当前生态灯门槛3分（红灯同步减轻追涨扣分2分）并立即生效保存")
        self.btn_conv_loosen.setStyleSheet("QPushButton { background-color: #14332a; color: #6ee7b7; border: 1px solid #10b981; padding: 2px 8px; font-size: 8.5pt; }")
        self.btn_conv_loosen.clicked.connect(lambda: self._on_conv_nudge(-3.0))
        cv_adapt_row.addWidget(self.btn_conv_loosen)

        self.btn_conv_tighten = QPushButton("🔼 紧一档(+3)")
        self.btn_conv_tighten.setToolTip("快速收紧当前生态灯门槛3分（红灯同步加重追涨扣分2分）并立即生效保存")
        self.btn_conv_tighten.setStyleSheet("QPushButton { background-color: #3a1d1f; color: #fca5a5; border: 1px solid #ef4444; padding: 2px 8px; font-size: 8.5pt; }")
        self.btn_conv_tighten.clicked.connect(lambda: self._on_conv_nudge(3.0))
        cv_adapt_row.addWidget(self.btn_conv_tighten)
        cv_lay.addLayout(cv_adapt_row)

        # 第 3 行：可折叠精确调参面板（两行紧凑网格）
        self.conv_cfg_panel = QFrame()
        self.conv_cfg_panel.setStyleSheet("QFrame { background-color: #111827; border: 1px solid #263242; border-radius: 4px; } QLabel { border: none; color: #cbd5e1; font-size: 8.5pt; }")
        cfg_vbox = QVBoxLayout(self.conv_cfg_panel)
        cfg_vbox.setContentsMargins(6, 4, 6, 4)
        cfg_vbox.setSpacing(4)

        cfg_r1 = QHBoxLayout()
        cfg_r1.setSpacing(5)
        self.spn_thr_green = QDoubleSpinBox()
        self.spn_thr_green.setRange(30.0, 95.0)
        self.spn_thr_green.setSingleStep(1.0)
        self.spn_thr_green.setDecimals(1)
        self.spn_thr_yellow = QDoubleSpinBox()
        self.spn_thr_yellow.setRange(30.0, 95.0)
        self.spn_thr_yellow.setSingleStep(1.0)
        self.spn_thr_yellow.setDecimals(1)
        self.spn_thr_red = QDoubleSpinBox()
        self.spn_thr_red.setRange(30.0, 95.0)
        self.spn_thr_red.setSingleStep(1.0)
        self.spn_thr_red.setDecimals(1)
        self.spn_red_chase_pen = QDoubleSpinBox()
        self.spn_red_chase_pen.setRange(0.0, 40.0)
        self.spn_red_chase_pen.setSingleStep(1.0)
        self.spn_red_chase_pen.setDecimals(1)
        self.spn_st_pen = QDoubleSpinBox()
        self.spn_st_pen.setRange(0.0, 40.0)
        self.spn_st_pen.setSingleStep(1.0)
        self.spn_st_pen.setDecimals(1)
        for lbl_txt, spn in (
            ("🟢绿灯", self.spn_thr_green),
            ("🟡黄灯", self.spn_thr_yellow),
            ("🔴红灯", self.spn_thr_red),
            ("红灯追涨扣", self.spn_red_chase_pen),
            ("ST非持扣", self.spn_st_pen),
        ):
            cfg_r1.addWidget(QLabel(lbl_txt))
            spn.setFixedWidth(60)
            cfg_r1.addWidget(spn)
        cfg_r1.addSpacing(6)
        self.btn_conv_preset_loose = QPushButton("宽松")
        self.btn_conv_preset_std = QPushButton("标准")
        self.btn_conv_preset_strict = QPushButton("严格")
        for pname, btn in (
            ("宽松", self.btn_conv_preset_loose),
            ("标准", self.btn_conv_preset_std),
            ("严格", self.btn_conv_preset_strict),
        ):
            btn.setStyleSheet("QPushButton { padding: 2px 8px; font-size: 8pt; }")
            btn.setToolTip(f"一键套用「{pname}」播报审核预设并保存")
            btn.clicked.connect(lambda _checked=False, pn=pname: self._on_conv_apply_preset(pn))
            cfg_r1.addWidget(btn)
        cfg_r1.addStretch(1)
        cfg_vbox.addLayout(cfg_r1)

        cfg_r2 = QHBoxLayout()
        cfg_r2.setSpacing(5)
        self.spn_daily_budget = QSpinBox()
        self.spn_daily_budget.setRange(10, 5000)
        self.spn_daily_budget.setSingleStep(20)
        self.spn_win60 = QSpinBox()
        self.spn_win60.setRange(1, 120)
        self.spn_win60.setSingleStep(1)
        self.spn_win600 = QSpinBox()
        self.spn_win600.setRange(1, 600)
        self.spn_win600.setSingleStep(5)
        self.spn_buy_cap = QSpinBox()
        self.spn_buy_cap.setRange(1, 20)
        self.spn_buy_cap.setSingleStep(1)
        self.spn_buy_cd = QSpinBox()
        self.spn_buy_cd.setRange(0, 3600)
        self.spn_buy_cd.setSingleStep(60)
        for lbl_txt, spn, w in (
            ("日预算", self.spn_daily_budget, 64),
            ("60s上限", self.spn_win60, 54),
            ("10分上限", self.spn_win600, 58),
            ("买点上限", self.spn_buy_cap, 48),
            ("递进冷却(s)", self.spn_buy_cd, 64),
        ):
            cfg_r2.addWidget(QLabel(lbl_txt))
            spn.setFixedWidth(w)
            cfg_r2.addWidget(spn)
        self.btn_conv_apply = QPushButton("✅ 应用并保存")
        self.btn_conv_apply.setStyleSheet("QPushButton { background-color: #133324; color: #00e676; border: 1px solid #00c853; padding: 2px 10px; font-size: 8.5pt; font-weight: bold; }")
        self.btn_conv_apply.clicked.connect(self._on_conv_apply_config)
        self.btn_conv_reset = QPushButton("↺ 恢复默认")
        self.btn_conv_reset.setStyleSheet("QPushButton { padding: 2px 8px; font-size: 8.5pt; }")
        self.btn_conv_reset.clicked.connect(self._on_conv_reset_config)
        self.lbl_conv_cfg_status = QLabel("已同步当前参数")
        self.lbl_conv_cfg_status.setStyleSheet("color: #94a3b8; font-size: 8pt; padding-left: 4px;")
        cfg_r2.addWidget(self.btn_conv_apply)
        cfg_r2.addWidget(self.btn_conv_reset)
        cfg_r2.addWidget(self.lbl_conv_cfg_status, 1)
        cfg_vbox.addLayout(cfg_r2)

        for spn in self._conv_param_spinboxes():
            spn.setKeyboardTracking(False)
            spn.valueChanged.connect(self._on_conv_param_edited)

        self.btn_conv_cfg_toggle.toggled.connect(self.conv_cfg_panel.setVisible)
        cv_lay.addWidget(self.conv_cfg_panel)

        # 左右分栏：左池内打分表，右即时播报内容流
        self.conv_split = QSplitter(Qt.Orientation.Horizontal)
        self.tbl_convergence = self._make_table(_CONV_HEADERS)
        self._bind_stock_table_interactions(self.tbl_convergence, 0, 1)
        self.conv_split.addWidget(self.tbl_convergence)

        emit_box = QWidget()
        emit_lay = QVBoxLayout(emit_box)
        emit_lay.setContentsMargins(2, 0, 0, 0)
        emit_lay.setSpacing(2)
        self.lbl_conv_latest_emit = QLabel("📢 最新播报: 暂无放行记录")
        self.lbl_conv_latest_emit.setStyleSheet(
            "background-color: #172033; color: #fde68a; border: 1px solid #334155; "
            "border-radius: 3px; padding: 3px 6px; font-size: 8.5pt;"
        )
        self.lbl_conv_latest_emit.setWordWrap(False)
        emit_lay.addWidget(self.lbl_conv_latest_emit)
        self.tbl_conv_emits = self._make_table(["时间", "类型", "代码", "名称", "分", "播报内容"])
        self.tbl_conv_emits.setColumnWidth(0, 62)
        self.tbl_conv_emits.setColumnWidth(1, 44)
        self.tbl_conv_emits.setColumnWidth(2, 58)
        self.tbl_conv_emits.setColumnWidth(3, 72)
        self.tbl_conv_emits.setColumnWidth(4, 42)
        self._bind_stock_table_interactions(self.tbl_conv_emits, 2, 3)
        emit_lay.addWidget(self.tbl_conv_emits, 1)
        self.conv_split.addWidget(emit_box)
        self.conv_split.setSizes([760, 560])
        cv_lay.addWidget(self.conv_split, 1)

        self._conv_tab_index = self.bottom_tabs.addTab(tab_conv, "🧠 信号收敛池")
        self.bottom_tabs.currentChanged.connect(self._on_bottom_tab_changed)
        self._sync_conv_cfg_from_hub(force=True)

        self.v_split.addWidget(self.bottom_tabs)
        self.v_split.setSizes([470, 290])
        self.v_split.splitterMoved.connect(lambda *_: self._layout_save_timer.start())
        root_lay.addWidget(self.v_split, 1)
        self._tooltip_filter = install_dark_tooltip_card(self, max_width=440)

    def _table_map(self) -> Dict[str, QTableWidget]:
        return {
            "holdings": self.tbl_holdings,
            "buyable": self.tbl_buyable,
            "routes": self.tbl_routes,
            "alerts": self.tbl_alerts,
            "convergence": self.tbl_convergence,
        }

    @staticmethod
    def _make_table(headers: List[str]) -> QTableWidget:
        tbl = _NoHAutoScrollTableWidget(0, len(headers))
        tbl.setHorizontalHeaderLabels(headers)
        tbl.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        tbl.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        tbl.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        tbl.setHorizontalScrollMode(QAbstractItemView.ScrollMode.ScrollPerPixel)
        tbl.verticalHeader().setVisible(False)
        tbl.verticalHeader().setDefaultSectionSize(24)
        tbl.setAlternatingRowColors(False)
        hdr = tbl.horizontalHeader()
        hdr.setMinimumSectionSize(32)
        hdr.setSectionResizeMode(QHeaderView.ResizeMode.Interactive)
        hdr.setStretchLastSection(True)
        hdr.setSectionsClickable(True)
        hdr.setSortIndicatorShown(True)
        hdr.setSortIndicator(-1, Qt.SortOrder.AscendingOrder)
        hdr.setToolTip("点击表头升/降序排序；右键表头可恢复默认排序或适配列宽")
        tbl.setSortingEnabled(False)
        return tbl

    def _bind_stock_table_interactions(self, tbl: QTableWidget, code_col: int, name_col: int) -> None:
        tbl.cellClicked.connect(lambda r, _c, t=tbl, cc=code_col, nc=name_col: self._trigger_table_linkage(t, r, cc, nc))
        tbl.currentCellChanged.connect(
            lambda cr, _cc, pr, _pc, t=tbl, cc=code_col, nc=name_col: (
                self._trigger_table_linkage(t, cr, cc, nc)
                if (not self._is_rendering and cr >= 0 and cr != pr)
                else None
            )
        )
        tbl.cellDoubleClicked.connect(lambda r, _c, t=tbl, cc=code_col, nc=name_col: self._emit_sbc_from_table(t, r, cc, nc))
        self._key_nav_filters.append(
            _CommandTableKeyNavFilter(tbl, lambda r, t=tbl, cc=code_col, nc=name_col: self._trigger_table_linkage(t, r, cc, nc))
        )

    def _trigger_table_linkage(self, tbl: QTableWidget, row: int, code_col: int, name_col: int) -> None:
        if self._is_rendering or row < 0:
            return
        c_it = tbl.item(row, code_col)
        n_it = tbl.item(row, name_col)
        if c_it is None:
            return
        code = c_it.text().strip()
        if not code or not code.isdigit():
            return
        norm_code = code.zfill(6)
        name = n_it.text().strip() if n_it else norm_code
        sig = (id(tbl), row, norm_code)
        now = time.monotonic()
        if sig == self._last_linked_sig and (now - self._last_linked_ts) < 0.12:
            return
        self._last_linked_sig = sig
        self._last_linked_ts = now
        self.code_selected.emit(norm_code, name)

    def _emit_sbc_from_table(self, tbl: QTableWidget, row: int, code_col: int, name_col: int) -> None:
        c_it = tbl.item(row, code_col)
        n_it = tbl.item(row, name_col)
        if c_it is not None:
            code = c_it.text().strip()
            name = n_it.text().strip() if n_it else code
            if code and code.isdigit():
                self.open_sbc_requested.emit(code.zfill(6), name)

    @staticmethod
    def _capture_table_state(tbl: QTableWidget, code_col: int) -> Dict[str, Any]:
        cur_row = tbl.currentRow()
        cur_code = ""
        if cur_row >= 0:
            it = tbl.item(cur_row, code_col)
            cur_code = it.text().strip() if it else ""
        vbar = tbl.verticalScrollBar()
        hbar = tbl.horizontalScrollBar()
        return {
            "row": cur_row,
            "code": cur_code,
            "v": vbar.value() if vbar is not None else 0,
            "h": hbar.value() if hbar is not None else 0,
        }

    @staticmethod
    def _restore_table_state(tbl: QTableWidget, code_col: int, state: Dict[str, Any]) -> None:
        target_code = str(state.get("code") or "")
        if target_code:
            for r in range(tbl.rowCount()):
                it = tbl.item(r, code_col)
                if it is not None and it.text().strip() == target_code:
                    tbl.selectRow(r)
                    tbl.setCurrentCell(r, min(code_col, max(0, tbl.columnCount() - 1)))
                    break
        vbar = tbl.verticalScrollBar()
        hbar = tbl.horizontalScrollBar()
        if vbar is not None:
            vbar.setValue(int(state.get("v") or 0))
        if hbar is not None:
            hbar.setValue(int(state.get("h") or 0))

    def _on_periodic_refresh(self) -> None:
        try:
            from power_mode_bridge import adaptive_interval_ms as _pmb_ms, is_deep_low_power as _pmb_is_low
            docked = bool(getattr(self, "is_hidden_state", False))
            desired_ms = (
                self._docked_refresh_interval_ms()
                if docked
                else int(_pmb_ms(10000, 30000, 180000))
            )
            if hasattr(self, "_timer") and self._timer.interval() != desired_ms:
                self._timer.setInterval(desired_ms)
            if _pmb_is_low() and self._last_payload:
                return
        except Exception:
            pass
        self.refresh_async()

    # ── 异步数据收集（绝不在 Qt 主线程做阻塞 IO）──
    def refresh_async(self, force_regime: bool = False) -> None:
        if self._closed or self._refreshing:
            return
        self._refreshing = True
        only_allowed = bool(self.chk_only_allowed.isChecked())
        only_buyable = bool(self.chk_only_buyable.isChecked())
        alert_src = self.cmb_alert_src.currentText()
        alert_deliv = bool(self.chk_alert_delivered.isChecked())
        alert_kw = self.ed_alert_search.text().strip()
        extra_tdx = list(self._extra_tdx_records)

        def _worker() -> None:
            try:
                live_df = self._live_df_provider() if callable(self._live_df_provider) else None
                if force_regime:
                    regime = self._evaluator.refresh(live_df=live_df)
                else:
                    regime = self._evaluator.get_cached_snapshot(max_age_sec=60.0, live_df=live_df)

                _, minute_ohlc = load_minute_cache_daily_ohlc(self._minute_cache_path)

                holdings_raw = sync_all_holdings(
                    root_dir=self._root_dir,
                    manual_holdings_path=self._manual_holdings_path,
                    tdx_records=extra_tdx if extra_tdx else None,
                )
                holdings_eval = evaluate_holdings_structure(
                    holdings_raw,
                    live_df=live_df,
                    minute_day_ohlc=minute_ohlc,
                    catcher_engine=self._catcher_engine,
                )

                buyable = build_today_buyable_candidates(
                    live_df=live_df,
                    regime_snapshot=regime,
                    catcher_engine=self._catcher_engine,
                    ledger=self._ledger,
                    root_dir=self._root_dir,
                    only_allowed=only_allowed,
                    only_buyable=only_buyable,
                )

                alerts = self._collect_alerts(
                    live_df=live_df,
                    source_filter=alert_src,
                    only_delivered=alert_deliv,
                    search_text=alert_kw,
                )

                convergence = {}
                try:
                    hub = self._get_convergence_hub()
                    convergence = hub.get_pool_snapshot(limit=120) if hub is not None else {}
                except Exception:
                    convergence = {}

                payload = {
                    "regime": regime,
                    "holdings": holdings_eval,
                    "buyable": buyable,
                    "alerts": alerts,
                    "convergence": convergence,
                }
                if not self._closed:
                    self._sig_payload_ready.emit(payload)
            except Exception as exc:
                logger.warning("[CommandCenter] 后台刷新异常: %s", exc)
            finally:
                self._refreshing = False

        threading.Thread(target=_worker, name="CommandCenterRefresh", daemon=True).start()

    def _collect_alerts(
        self,
        *,
        live_df: Any,
        source_filter: str,
        only_delivered: bool,
        search_text: str,
    ) -> List[Dict[str, Any]]:
        merged: Dict[str, Dict[str, Any]] = {}
        try:
            db_rows = self._ledger.query_alert_broadcasts(
                limit=200,
                source_filter=source_filter,
                only_delivered=only_delivered,
                search_text=search_text,
            )
            for r in db_rows:
                merged[r["alert_id"]] = r
        except Exception:
            pass
        try:
            from ats.alert_notifier import AlertNotifier
            notifier = getattr(AlertNotifier, "_instance", None)
            mem_rows = notifier.get_recent_alerts(limit=150) if notifier is not None else []
            for r in mem_rows:
                if source_filter and source_filter not in ("全部", "ALL") and source_filter not in str(r.get("source") or ""):
                    continue
                if only_delivered and str(r.get("delivery_status") or "") != "DELIVERED":
                    continue
                if search_text:
                    blob = f"{r.get('code','')} {r.get('name','')} {r.get('reason','')} {r.get('voice_text','')}"
                    if search_text not in blob:
                        continue
                aid = str(r.get("alert_id") or "")
                if aid and aid not in merged:
                    merged[aid] = dict(r)
        except Exception:
            pass

        items = sorted(merged.values(), key=lambda x: float(x.get("ts") or 0.0), reverse=True)[:200]
        for it in items:
            code = str(it.get("code") or "")
            trig = float(it.get("trigger_price") or 0.0)
            curr = _live_price_from_df(live_df, code) if (code and code.isdigit()) else 0.0
            if curr <= 0.0:
                curr = trig
            it["live_price"] = curr
            it["post_pct"] = round((curr / trig - 1.0) * 100.0, 2) if (trig > 0.0 and curr > 0.0) else 0.0
        return items

    def _update_window_title_stats(self, payload: Dict[str, Any]) -> None:
        new_title = _format_dock_window_title(payload)
        if new_title != self._last_window_title:
            self._last_window_title = new_title
            self.setWindowTitle(new_title)

    def _apply_payload(self, payload: Dict[str, Any]) -> None:
        if self._closed:
            return
        self._last_payload = payload
        # 无论展开还是磁吸停靠隐藏态，都优先刷新标题统计信息以驱动磁吸把手实时展示
        self._update_window_title_stats(payload)
        if getattr(self, "is_hidden_state", False) or not self.isVisible():
            self._needs_full_render = True
            return
        self._render_full_payload(payload)

    def _render_full_payload(self, payload: Dict[str, Any]) -> None:
        self._needs_full_render = False
        self._is_rendering = True
        try:
            self._render_regime(payload.get("regime") or {})
            self._render_holdings(payload.get("holdings") or [])
            self._render_buyable(payload.get("buyable") or {})
            self._render_routes((payload.get("regime") or {}).get("route_stats") or [])
            self._render_alerts(payload.get("alerts") or [])
            self._render_convergence(payload.get("convergence") or {})
        finally:
            self._is_rendering = False

        # 对已恢复且尚未被用户定制或自动适配过的有数据表格，首次自动执行一次极窄适配
        for name, tbl in self._table_map().items():
            if (
                tbl.rowCount() > 0
                and getattr(tbl, "_has_been_restored", False)
                and not self._table_user_customized.get(name, False)
                and not self._table_auto_fitted.get(name, False)
            ):
                self._auto_fit_table_compact(tbl, name, save=False)
                self._table_auto_fitted[name] = True

    def _render_regime(self, reg: Dict[str, Any]) -> None:
        light = str(reg.get("regime_light") or "YELLOW_SELECTIVE")
        label = str(reg.get("regime_label") or "🟡 分化精选期")
        up_c = int(reg.get("up_count") or 0)
        dn_c = int(reg.get("down_count") or 0)
        temp = float(reg.get("temperature") or 0.0)
        consec = int(reg.get("consecutive_down_days") or 0)
        r3 = reg.get("recent3_big_gain") or {}
        gd = float(r3.get("gap_down_rate") or 0.0) * 100.0
        k3 = float(r3.get("kill3_rate") or 0.0) * 100.0
        t1c = float(r3.get("avg_t1_close") or 0.0)

        bg, fg = ("#3b1518", "#ff6b6b") if light == "RED_DEFENSE" else (
            ("#133324", "#00e676") if light == "GREEN_OFFENSE" else ("#3b3014", "#ffd54f")
        )
        self.lbl_regime.setStyleSheet(
            f"background-color: {bg}; color: {fg}; font-weight: bold; "
            f"font-size: 9.5pt; padding: 6px 12px; border-radius: 5px; border: 1px solid {fg};"
        )
        override_tag = f" [修正原{reg.get('raw_db_state')}]" if reg.get("state_overridden") else ""
        regime_txt = (
            f"{label}{override_tag} | 连跌:{consec}日 | 涨:{up_c} / 跌:{dn_c} (温度{temp:.1f}) | "
            f"近3日大涨次日: 低开{gd:.1f}% · 杀跌<-3%占{k3:.1f}% · T1收均{t1c:+.2f}%"
        )
        self.lbl_regime.setText(regime_txt)
        self.lbl_regime.setToolTip(regime_txt)
        guidance_txt = f"▶ 今日门禁定调: {reg.get('action_guidance') or ''}"
        self._last_guidance_text = guidance_txt
        if not self._status_revert_timer.isActive():
            self.lbl_guidance.setText(guidance_txt)
        self.lbl_guidance.setToolTip(guidance_txt)

    def _finish_table_render(self, tbl: QTableWidget, name: str, code_col: int, saved: Dict[str, Any]) -> None:
        hdr = tbl.horizontalHeader()
        sort_state = self._table_sort_state.get(name)
        hdr.blockSignals(True)
        try:
            if sort_state is not None and 0 <= sort_state[0] < tbl.columnCount():
                hdr.setSortIndicator(sort_state[0], sort_state[1])
            else:
                hdr.setSortIndicator(-1, Qt.SortOrder.AscendingOrder)
            hdr.setSortIndicatorShown(True)
            tbl.setSortingEnabled(True)
        finally:
            hdr.blockSignals(False)
        self._restore_table_state(tbl, code_col, saved)

    def _render_holdings(self, rows: List[Dict[str, Any]]) -> None:
        saved = self._capture_table_state(self.tbl_holdings, 1)
        self.tbl_holdings.setSortingEnabled(False)
        self.tbl_holdings.setRowCount(len(rows))
        sl_cnt = sum(1 for r in rows if r["status_code"] == "STOP_LOSS")
        tp_cnt = sum(1 for r in rows if r["status_code"] == "TAKE_PROFIT")
        t0_cnt = sum(1 for r in rows if r["status_code"] == "T0_LOCKED")
        self.lbl_hold_summary.setText(
            f"合计 {len(rows)} 只 | 🔴止损 {sl_cnt} | 🟡锁盈 {tp_cnt} | 🔒T+0 {t0_cnt} | 🟢持有 {len(rows)-sl_cnt-tp_cnt-t0_cnt}"
        )
        for i, r in enumerate(rows):
            sc = r["status_code"]
            st_col = _C_RED if sc == "STOP_LOSS" else (_C_YELLOW if sc == "TAKE_PROFIT" else (_C_CYAN if sc == "T0_LOCKED" else _C_GREEN))
            pnl = float(r.get("pnl_pct") or 0.0)
            p_col = _C_RED if pnl > 0 else (_C_GREEN if pnl < 0 else _C_GRAY)
            code_raw = str(r.get("code", "")).strip()
            code_key = code_raw.zfill(6) if code_raw.isdigit() else (code_raw or None)
            max_pnl = _clean_float(r.get("max_pnl_pct"))
            giveback = _clean_float(r.get("giveback_pct"))
            max_v = 0.0 if max_pnl is None else max_pnl
            gb_v = 0.0 if giveback is None else giveback
            peak_key = (max_v, -gb_v) if (max_pnl is not None or giveback is not None) else None
            st_txt = str(r.get("status_label", ""))
            st_key = (_HOLD_STATUS_RANK.get(sc, 9), st_txt)
            cost_v = float(r.get("cost_price") or 0.0)
            curr_v = float(r.get("current_price") or 0.0)
            src_lbl = str(r.get("source_label", ""))
            name_txt = str(r.get("name", ""))
            bdate_txt = str(r.get("buy_date", "") or "-")
            self.tbl_holdings.setItem(i, 0, _txt_item(src_lbl, _C_GRAY))
            self.tbl_holdings.setItem(i, 1, _txt_item(code_raw, _C_CYAN, sort_key=code_key))
            self.tbl_holdings.setItem(i, 2, _txt_item(name_txt, _C_WHITE))
            self.tbl_holdings.setItem(i, 3, _txt_item(bdate_txt, _C_GRAY))
            self.tbl_holdings.setItem(i, 4, _num_item(cost_v))
            self.tbl_holdings.setItem(i, 5, _num_item(curr_v))
            self.tbl_holdings.setItem(i, 6, _num_item(pnl, "{:+.2f}%", p_col))
            self.tbl_holdings.setItem(i, 7, _txt_item(f"+{max_v:.1f}% / -{gb_v:.1f}%", _C_GRAY, sort_key=peak_key))
            st_it = _txt_item(st_txt, st_col, sort_key=st_key)
            self.tbl_holdings.setItem(i, 8, st_it)
            inv = float(r.get("invalid_price") or 0.0)
            inv_txt = f" [失效<{inv:.2f}]" if inv > 0 else ""
            hint_txt = f"{r.get('action_hint','')}{inv_txt}"
            hint_it = _txt_item(hint_txt, _C_WHITE)
            self.tbl_holdings.setItem(i, 9, hint_it)
            row_tip = (
                f"{code_raw} {name_txt} | {src_lbl} · 买日:{bdate_txt}\n"
                f"成本:{cost_v:.2f} | 现价:{curr_v:.2f} | 浮盈:{pnl:+.2f}% | 最高/回吐:+{max_v:.1f}% / -{gb_v:.1f}%\n"
                f"结构状态：{st_txt}\n"
                f"动作指引：{hint_txt}"
            )
            _set_row_tooltip(self.tbl_holdings, i, row_tip)
        self._finish_table_render(self.tbl_holdings, "holdings", 1, saved)

    def _render_buyable(self, data: Dict[str, Any]) -> None:
        saved = self._capture_table_state(self.tbl_buyable, 0)
        self.tbl_buyable.setSortingEnabled(False)
        rows = data.get("rows") or []
        self.tbl_buyable.setRowCount(len(rows))
        allowed = int(data.get("allowed_count") or 0)
        blocked = int(data.get("blocked_count") or 0)
        if not rows:
            self.lbl_buy_banner.setText(str(data.get("empty_reason") or "暂无可买标的"))
        else:
            self.lbl_buy_banner.setText(f"放行可买 {allowed} 只 | 门禁拦截 {blocked} 只")
        for i, r in enumerate(rows):
            gs = r.get("gate_status", "")
            g_col = _C_GREEN if gs == "ALLOW" else (_C_YELLOW if gs == "WARN" else _C_RED)
            g_txt = "✅放行" if gs == "ALLOW" else ("⚠轻仓" if gs == "WARN" else "🚫拦截")
            dp = float(r.get("day_pct") or 0.0)
            pt = float(r.get("post_trigger_pct") or 0.0)
            code_raw = str(r.get("code", "")).strip()
            code_key = code_raw.zfill(6) if code_raw.isdigit() else (code_raw or None)
            b_status = str(r.get("buyable_status", ""))
            room = _clean_float(r.get("room_to_limit_pct"))
            room_v = 0.0 if room is None else room
            buy_key = (1 if b_status == "可买" else 0, room_v)
            gate_key = (_BUY_GATE_RANK.get(gs, -1), g_txt)
            trig_v = float(r.get("trigger_price") or 0.0)
            curr_v = float(r.get("current_price") or 0.0)
            vb_v = float(r.get("vwap_bias_pct") or 0.0)
            inv_v = float(r.get("invalid_price") or 0.0)
            name_txt = str(r.get("name", ""))
            style_txt = str(r.get("buy_style", ""))
            self.tbl_buyable.setItem(i, 0, _txt_item(code_raw, _C_CYAN, sort_key=code_key))
            self.tbl_buyable.setItem(i, 1, _txt_item(name_txt, _C_WHITE))
            self.tbl_buyable.setItem(i, 2, _txt_item(style_txt, _C_YELLOW))
            self.tbl_buyable.setItem(i, 3, _txt_item(f"{b_status} ({room_v:.1f}%)", _C_GREEN if b_status == "可买" else _C_RED, sort_key=buy_key))
            self.tbl_buyable.setItem(i, 4, _num_item(trig_v))
            self.tbl_buyable.setItem(i, 5, _num_item(curr_v))
            self.tbl_buyable.setItem(i, 6, _num_item(dp, "{:+.2f}%", _C_RED if dp > 0 else _C_GREEN))
            self.tbl_buyable.setItem(i, 7, _num_item(vb_v, "{:+.2f}%"))
            self.tbl_buyable.setItem(i, 8, _num_item(pt, "{:+.2f}%", _C_RED if pt > 0 else _C_GREEN))
            self.tbl_buyable.setItem(i, 9, _num_item(inv_v))
            self.tbl_buyable.setItem(i, 10, _txt_item(g_txt, g_col, sort_key=gate_key))
            rsn_txt = f"{r.get('gate_reason','')} | {r.get('reason','')}"
            rsn_it = _txt_item(rsn_txt, _C_GRAY)
            self.tbl_buyable.setItem(i, 11, rsn_it)
            inv_seg = f" | 失效位:{inv_v:.2f}" if inv_v > 0 else ""
            row_tip = (
                f"{code_raw} {name_txt} | {style_txt} · {g_txt}\n"
                f"触发:{trig_v:.2f} | 现价:{curr_v:.2f} ({dp:+.2f}%) | VWAP乖离:{vb_v:+.2f}% | 报后:{pt:+.2f}%\n"
                f"可买度：{b_status} (距涨停空间 {room_v:.1f}%){inv_seg}\n"
                f"判断依据：{rsn_txt}"
            )
            _set_row_tooltip(self.tbl_buyable, i, row_tip)
        self._finish_table_render(self.tbl_buyable, "buyable", 0, saved)

    def _render_routes(self, rows: List[Dict[str, Any]]) -> None:
        saved = self._capture_table_state(self.tbl_routes, 0)
        self.tbl_routes.setSortingEnabled(False)
        self.tbl_routes.setRowCount(len(rows))
        for i, r in enumerate(rows):
            gt = r.get("auto_gate", "")
            g_col = _C_GREEN if gt == "ALLOW" else (_C_RED if gt == "BLOCK_TRAP" else _C_YELLOW)
            g_txt = "✅放行" if gt == "ALLOW" else ("🚫诱多封禁" if gt == "BLOCK_TRAP" else "⚠降权")
            t1c = float(r.get("avg_t1_close") or 0.0)
            t3c = _clean_float(r.get("avg_t3_close"))
            gate_key = (_ROUTE_GATE_RANK.get(gt, -1), g_txt)
            rid = str(r.get("route_id", ""))
            lbl_cn = str(r.get("label_cn", ""))
            sample_cnt = int(round(float(r.get("sample_count") or 0)))
            gd_pct = float(r.get("gap_down_rate") or 0) * 100.0
            k3_pct = float(r.get("kill3_rate") or 0) * 100.0
            trap_pct = float(r.get("bull_trap_rate") or 0) * 100.0
            win_pct = float(r.get("win_rate") or 0) * 100.0
            t1o = float(r.get("avg_t1_open") or 0)
            t1h = float(r.get("avg_t1_high") or 0)
            self.tbl_routes.setItem(i, 0, _txt_item(rid, _C_GRAY))
            self.tbl_routes.setItem(i, 1, _txt_item(lbl_cn, _C_WHITE))
            self.tbl_routes.setItem(i, 2, _num_item(float(sample_cnt), "{:.0f}"))
            self.tbl_routes.setItem(i, 3, _num_item(gd_pct, "{:.1f}%"))
            self.tbl_routes.setItem(i, 4, _num_item(k3_pct, "{:.1f}%", _C_RED if k3_pct >= 30.0 else _C_WHITE))
            self.tbl_routes.setItem(i, 5, _num_item(trap_pct, "{:.1f}%"))
            self.tbl_routes.setItem(i, 6, _num_item(win_pct, "{:.1f}%"))
            self.tbl_routes.setItem(i, 7, _num_item(t1o, "{:+.2f}%"))
            self.tbl_routes.setItem(i, 8, _num_item(t1h, "{:+.2f}%"))
            self.tbl_routes.setItem(i, 9, _num_item(t1c, "{:+.2f}%", _C_RED if t1c > 0 else _C_GREEN))
            self.tbl_routes.setItem(i, 10, _num_item(t3c, "{:+.2f}%", _C_GRAY))
            self.tbl_routes.setItem(i, 11, _txt_item(g_txt, g_col, sort_key=gate_key))
            t3_txt = f"{t3c:+.2f}%" if t3c is not None else "-"
            row_tip = (
                f"{lbl_cn} ({rid}) | {g_txt}\n"
                f"样本:{sample_cnt} | 低开:{gd_pct:.1f}% | 杀跌<-3%:{k3_pct:.1f}% | 诱多:{trap_pct:.1f}% | 收红:{win_pct:.1f}%\n"
                f"T1开均:{t1o:+.2f}% | T1高均:{t1h:+.2f}% | T1收均:{t1c:+.2f}% | T3收均:{t3_txt}"
            )
            _set_row_tooltip(self.tbl_routes, i, row_tip)
        self._finish_table_render(self.tbl_routes, "routes", 0, saved)

    def _render_alerts(self, rows: List[Dict[str, Any]]) -> None:
        saved = self._capture_table_state(self.tbl_alerts, 2)
        self.tbl_alerts.setSortingEnabled(False)
        self.tbl_alerts.setRowCount(len(rows))
        for i, r in enumerate(rows):
            ds = str(r.get("delivery_status") or "")
            d_col = _C_GREEN if ds == "DELIVERED" else (_C_YELLOW if ds == "SILENT" else _C_GRAY)
            tier = str(r.get("priority_tier") or "P2_WATCH")
            t_col = _C_RED if tier == "P0_PROTECT" else (_C_GREEN if tier == "P1_ACTION" else _C_GRAY)
            pp = float(r.get("post_pct") or 0.0)
            time_str = str(r.get("time_str", "") or "")
            trade_date = str(r.get("trade_date", "") or "")
            ts_val = _clean_float(r.get("ts"))
            ts_v = ts_val if (ts_val is not None and ts_val > 0.0) else 0.0
            time_key = (ts_v, time_str) if (ts_v > 0.0 or time_str.strip() not in _MISSING_TEXTS) else None
            src_txt = str(r.get("source", ""))
            name_txt = str(r.get("name", ""))
            trig_v = float(r.get("trigger_price") or 0.0)
            live_v = float(r.get("live_price") or 0.0)
            t_it = _txt_item(time_str, _C_GRAY, sort_key=time_key)
            code_raw = str(r.get("code", "")).strip()
            code_key = code_raw.zfill(6) if code_raw.isdigit() else (code_raw or None)
            self.tbl_alerts.setItem(i, 0, t_it)
            self.tbl_alerts.setItem(i, 1, _txt_item(src_txt, _C_CYAN))
            self.tbl_alerts.setItem(i, 2, _txt_item(code_raw, _C_CYAN, sort_key=code_key))
            self.tbl_alerts.setItem(i, 3, _txt_item(name_txt, _C_WHITE))
            self.tbl_alerts.setItem(i, 4, _txt_item(tier, t_col))
            self.tbl_alerts.setItem(i, 5, _num_item(trig_v))
            self.tbl_alerts.setItem(i, 6, _num_item(live_v))
            self.tbl_alerts.setItem(i, 7, _num_item(pp, "{:+.2f}%", _C_RED if pp > 0 else (_C_GREEN if pp < 0 else _C_GRAY)))
            self.tbl_alerts.setItem(i, 8, _txt_item(ds, d_col))
            txt = str(r.get("voice_text") or r.get("reason") or "")
            txt_it = _txt_item(txt, _C_WHITE)
            self.tbl_alerts.setItem(i, 9, txt_it)
            dt_full = f"{trade_date} {time_str}".strip()
            row_tip = (
                f"{code_raw or '全市场'} {name_txt} | {src_txt} · {tier} · {ds}\n"
                f"时间:{dt_full} | 触发:{trig_v:.2f} | 现价:{live_v:.2f} | 报后:{pp:+.2f}%\n"
                f"说明：{txt}"
            )
            _set_row_tooltip(self.tbl_alerts, i, row_tip)
        self._finish_table_render(self.tbl_alerts, "alerts", 2, saved)

    def _get_convergence_hub(self):
        if self._convergence_hub is not None:
            return self._convergence_hub
        try:
            from ats.signal_convergence_hub import SignalConvergenceHub
            return SignalConvergenceHub.get_instance()
        except Exception:
            return None

    def _conv_param_spinboxes(self) -> tuple:
        return (
            self.spn_thr_green,
            self.spn_thr_yellow,
            self.spn_thr_red,
            self.spn_red_chase_pen,
            self.spn_st_pen,
            self.spn_daily_budget,
            self.spn_win60,
            self.spn_win600,
            self.spn_buy_cap,
            self.spn_buy_cd,
        )

    def _collect_conv_cfg_from_widgets(self) -> Dict[str, Any]:
        return {
            "threshold_green": float(self.spn_thr_green.value()),
            "threshold_yellow": float(self.spn_thr_yellow.value()),
            "threshold_red": float(self.spn_thr_red.value()),
            "red_chase_penalty": float(self.spn_red_chase_pen.value()),
            "st_non_holding_penalty": float(self.spn_st_pen.value()),
            "daily_soft_budget": int(self.spn_daily_budget.value()),
            "window_60s_max": int(self.spn_win60.value()),
            "window_600s_max": int(self.spn_win600.value()),
            "buy_daily_cap": int(self.spn_buy_cap.value()),
            "buy_progression_interval_sec": float(self.spn_buy_cd.value()),
            "auto_adapt_enabled": bool(self.chk_conv_auto_adapt.isChecked()),
        }

    def _sync_conv_cfg_widgets(self, cfg: Dict[str, Any], cfg_ver: int, *, force: bool = False) -> None:
        if not isinstance(cfg, dict) or not cfg:
            return
        if not force and (self._conv_cfg_dirty or (cfg_ver >= 0 and cfg_ver == self._conv_cfg_last_ver)):
            return
        self._conv_cfg_syncing = True
        try:
            self.spn_thr_green.setValue(float(cfg.get("threshold_green", 54.0)))
            self.spn_thr_yellow.setValue(float(cfg.get("threshold_yellow", 58.0)))
            self.spn_thr_red.setValue(float(cfg.get("threshold_red", 65.0)))
            self.spn_red_chase_pen.setValue(float(cfg.get("red_chase_penalty", 8.0)))
            self.spn_st_pen.setValue(float(cfg.get("st_non_holding_penalty", 15.0)))
            self.spn_daily_budget.setValue(int(cfg.get("daily_soft_budget", 300)))
            self.spn_win60.setValue(int(cfg.get("window_60s_max", 12)))
            self.spn_win600.setValue(int(cfg.get("window_600s_max", 60)))
            self.spn_buy_cap.setValue(int(cfg.get("buy_daily_cap", 3)))
            self.spn_buy_cd.setValue(int(round(float(cfg.get("buy_progression_interval_sec", 900.0)))))
            self.chk_conv_auto_adapt.setChecked(bool(cfg.get("auto_adapt_enabled", False)))
            self._conv_cfg_dirty = False
            if cfg_ver >= 0:
                self._conv_cfg_last_ver = cfg_ver
        finally:
            self._conv_cfg_syncing = False

    def _sync_conv_cfg_from_hub(self, *, force: bool = False) -> None:
        hub = self._get_convergence_hub()
        if hub is None:
            return
        try:
            cfg = hub.get_config()
            ver = int(getattr(hub, "_config_version", -1))
            self._sync_conv_cfg_widgets(cfg, ver, force=force)
        except Exception:
            pass

    def _on_conv_param_edited(self, *_args) -> None:
        if self._conv_cfg_syncing:
            return
        self._conv_cfg_dirty = True
        self.lbl_conv_cfg_status.setStyleSheet("color: #fbbf24; font-size: 8pt; padding-left: 4px;")
        self.lbl_conv_cfg_status.setText("* 未应用")
        cfg = self._collect_conv_cfg_from_widgets()
        thr_key = (
            cfg.get("threshold_green"),
            cfg.get("threshold_yellow"),
            cfg.get("threshold_red"),
            cfg.get("red_chase_penalty"),
            cfg.get("red_defensive_penalty"),
            cfg.get("st_non_holding_penalty"),
        )
        if thr_key == self._conv_last_thr_cfg:
            return
        self._conv_last_thr_cfg = thr_key
        if hasattr(self, "_conv_preview_timer"):
            self._conv_preview_timer.start(250)

    def _update_conv_preview_status(self) -> None:
        if not self._conv_cfg_dirty or self._closed:
            return
        hub = self._get_convergence_hub()
        preview_txt = ""
        if hub is not None and hasattr(hub, "preview_pool_impact"):
            try:
                pv = hub.preview_pool_impact(self._collect_conv_cfg_from_widgets())
                preview_txt = (
                    f" · 试算可过线 {pv.get('preview_pass_count', 0)}/{pv.get('pool_size', 0)}"
                    f"(+{pv.get('newly_unlocked', 0)})"
                )
            except Exception:
                preview_txt = ""
        self.lbl_conv_cfg_status.setStyleSheet("color: #fbbf24; font-size: 8pt; padding-left: 4px;")
        self.lbl_conv_cfg_status.setText(f"* 未应用{preview_txt}")

    def _refresh_convergence_fast(self) -> None:
        if self._closed or getattr(self, "is_hidden_state", False) or not self.isVisible():
            return
        if self._conv_tab_index >= 0 and self.bottom_tabs.currentIndex() != self._conv_tab_index:
            return
        try:
            from power_mode_bridge import adaptive_interval_ms as _pmb_ms, is_deep_low_power as _pmb_is_low
            desired_fast = int(_pmb_ms(2000, 10000, 60000))
            if hasattr(self, "_conv_fast_timer") and self._conv_fast_timer.interval() != desired_fast:
                self._conv_fast_timer.setInterval(desired_fast)
            if _pmb_is_low() and self._last_payload:
                return
        except Exception:
            pass
        hub = self._get_convergence_hub()
        if hub is None:
            return
        try:
            snap = hub.get_pool_snapshot(limit=120)
            self._is_rendering = True
            try:
                self._render_convergence(snap)
            finally:
                self._is_rendering = False
        except Exception:
            pass

    def _on_bottom_tab_changed(self, idx: int) -> None:
        if idx == self._conv_tab_index:
            self._refresh_convergence_fast()
            if self._auto_start_timer and not self._closed and not getattr(self, "is_hidden_state", False):
                if not self._conv_fast_timer.isActive():
                    self._conv_fast_timer.start()
        elif hasattr(self, "_conv_fast_timer") and self._conv_fast_timer.isActive():
            self._conv_fast_timer.stop()

    def _apply_conv_updates_and_refresh(self, updates: Dict[str, Any], status_msg: str) -> None:
        hub = self._get_convergence_hub()
        if hub is None:
            return
        try:
            new_cfg = hub.update_config(updates, persist=True)
            ver = int(getattr(hub, "_config_version", -1))
            self._conv_cfg_dirty = False
            self._sync_conv_cfg_widgets(new_cfg, ver, force=True)
            self.lbl_conv_cfg_status.setStyleSheet("color: #00e676; font-size: 8pt; padding-left: 4px;")
            self.lbl_conv_cfg_status.setText(status_msg)
            self._is_rendering = True
            try:
                self._render_convergence(hub.get_pool_snapshot(limit=120))
            finally:
                self._is_rendering = False
        except Exception as exc:
            self.lbl_conv_cfg_status.setStyleSheet("color: #ff5252; font-size: 8pt; padding-left: 4px;")
            self.lbl_conv_cfg_status.setText(f"保存失败: {exc}")

    def _on_conv_apply_config(self) -> None:
        self._apply_conv_updates_and_refresh(self._collect_conv_cfg_from_widgets(), "✅ 已生效并保存")

    def _on_conv_apply_preset(self, preset_name: str) -> None:
        try:
            from ats.signal_convergence_hub import CONVERGENCE_PRESETS
            preset = CONVERGENCE_PRESETS.get(preset_name)
            if preset:
                self._apply_conv_updates_and_refresh(dict(preset), f"✅ 已切换「{preset_name}」预设并保存")
        except Exception:
            pass

    def _on_conv_reset_config(self) -> None:
        hub = self._get_convergence_hub()
        if hub is None:
            return
        try:
            new_cfg = hub.reset_config(persist=True)
            ver = int(getattr(hub, "_config_version", -1))
            self._conv_cfg_dirty = False
            self._sync_conv_cfg_widgets(new_cfg, ver, force=True)
            self.lbl_conv_cfg_status.setStyleSheet("color: #7dd3fc; font-size: 8pt; padding-left: 4px;")
            self.lbl_conv_cfg_status.setText("↺ 已恢复默认并保存")
            self._is_rendering = True
            try:
                self._render_convergence(hub.get_pool_snapshot(limit=120))
            finally:
                self._is_rendering = False
        except Exception as exc:
            self.lbl_conv_cfg_status.setStyleSheet("color: #ff5252; font-size: 8pt; padding-left: 4px;")
            self.lbl_conv_cfg_status.setText(f"重置失败: {exc}")

    def _on_conv_nudge(self, delta: float) -> None:
        hub = self._get_convergence_hub()
        if hub is None:
            return
        try:
            new_cfg = hub.nudge_active_regime(delta, persist=True)
            ver = int(getattr(hub, "_config_version", -1))
            self._conv_cfg_dirty = False
            self._sync_conv_cfg_widgets(new_cfg, ver, force=True)
            arrow = "🔽 放宽" if delta < 0 else "🔼 收紧"
            self.lbl_conv_cfg_status.setStyleSheet("color: #00e676; font-size: 8pt; padding-left: 4px;")
            self.lbl_conv_cfg_status.setText(f"{arrow} {abs(delta):.0f} 分并已保存")
            self._is_rendering = True
            try:
                self._render_convergence(hub.get_pool_snapshot(limit=120))
            finally:
                self._is_rendering = False
        except Exception:
            pass

    def _on_conv_auto_adapt_toggled(self, checked: bool) -> None:
        if self._conv_cfg_syncing:
            return
        msg = "🤖 已开启自适应跟进并保存" if checked else "⏸ 已关闭自适应跟进"
        self._apply_conv_updates_and_refresh({"auto_adapt_enabled": bool(checked)}, msg)

    def _on_conv_accept_adapt(self) -> None:
        hub = self._get_convergence_hub()
        if hub is None:
            return
        try:
            res = hub.maybe_auto_adapt(force=True, persist=True)
            if res is None:
                self.lbl_conv_cfg_status.setStyleSheet("color: #94a3b8; font-size: 8pt; padding-left: 4px;")
                self.lbl_conv_cfg_status.setText("当前节拍健康，无需调整")
                return
            ver = int(getattr(hub, "_config_version", -1))
            self._conv_cfg_dirty = False
            self._sync_conv_cfg_widgets(res.get("config") or hub.get_config(), ver, force=True)
            self.lbl_conv_cfg_status.setStyleSheet("color: #00e676; font-size: 8pt; padding-left: 4px;")
            self.lbl_conv_cfg_status.setText(f"✨ 已采纳: {res.get('desc', '')[:42]}")
            self._is_rendering = True
            try:
                self._render_convergence(hub.get_pool_snapshot(limit=120))
            finally:
                self._is_rendering = False
        except Exception:
            pass

    def _render_convergence(self, data: Dict[str, Any]) -> None:
        self._conv_last_snapshot = data if isinstance(data, dict) else {}
        summary = self._conv_last_snapshot.get("summary") or {}
        rows = self._conv_last_snapshot.get("rows") or []
        cfg = self._conv_last_snapshot.get("config") or {}
        adaptive = self._conv_last_snapshot.get("adaptive") or {}
        recent_emits = self._conv_last_snapshot.get("recent_emits") or []

        sup_by_code = summary.get("suppressed_by_code") or {}
        try:
            from ats.signal_convergence_hub import SUPPRESSION_CODE_CN
        except Exception:
            SUPPRESSION_CODE_CN = {}
        sup_pairs = sorted(
            ((k, int(v)) for k, v in sup_by_code.items() if int(v or 0) > 0),
            key=lambda kv: -kv[1],
        )
        top_sup = " / ".join(f"{SUPPRESSION_CODE_CN.get(k, k)}:{v}" for k, v in sup_pairs[:3])
        full_sup = "\n".join(f"{SUPPRESSION_CODE_CN.get(k, k)} ({k}): {v}" for k, v in sup_pairs)

        first_e = int(summary.get("first_emits", 0))
        prog_e = int(summary.get("progression_emits", 0))
        risk_e = int(summary.get("risk_emits", 0))
        macro_e = int(summary.get("macro_ebb_emits", 0))
        non_p0 = int(summary.get("daily_non_p0_emits", first_e + prog_e))
        total_emits = int(summary.get("total_emits", non_p0 + risk_e + macro_e))
        sup_total = int(summary.get("suppressed_total", 0))
        soft_b = int(summary.get("daily_soft_budget", 300))
        res_e = int(summary.get("reserved_emits", 0))
        res_cap = int(summary.get("reserved_daily_cap", 100))
        w60 = int(summary.get("window_60s_count", 0))
        w60m = int(summary.get("window_60s_max", cfg.get("window_60s_max", 12)))
        w600 = int(summary.get("window_600s_count", 0))
        w600m = int(summary.get("window_600s_max", cfg.get("window_600s_max", 60)))
        reg_light = str(summary.get("regime_light") or adaptive.get("regime_light") or "").upper()
        reg_icon = "🔴" if reg_light == "RED_DEFENSE" else ("🟢" if reg_light == "GREEN_OFFENSE" else "🟡")
        act_thr = summary.get("active_threshold")
        thr_txt = f" | 生效门槛: {reg_icon}{float(act_thr):.1f}分" if act_thr is not None else ""
        sup_suffix = f" ({top_sup})" if top_sup else ""

        if hasattr(self, "lbl_conv_summary"):
            self.lbl_conv_summary.setText(
                f"今日播报 共{total_emits}条 (首报{first_e}·递进{prog_e}·风控{risk_e}·退潮{macro_e}) | "
                f"节拍 60s:{w60}/{w60m} · 10分:{w600}/{w600m} · 日预算:{non_p0}/{soft_b} · 保底:{res_e}/{res_cap}"
                f"{thr_txt} | 入池:{summary.get('pool_size', 0)} · 拦截:{sup_total}{sup_suffix}"
            )
            self.lbl_conv_summary.setToolTip("拦截明细统计\n" + (full_sup or "暂无拦截记录"))

        if self._conv_tab_index >= 0:
            tab_txt = f"🧠 信号收敛池 (播{total_emits}/拦{sup_total})"
            if tab_txt != self._conv_last_tab_text:
                self._conv_last_tab_text = tab_txt
                self.bottom_tabs.setTabText(self._conv_tab_index, tab_txt)

        if cfg:
            cfg_ver = int(summary.get("config_version", -1))
            self._sync_conv_cfg_widgets(cfg, cfg_ver, force=False)

        if hasattr(self, "lbl_conv_adapt") and adaptive:
            st_lbl = str(adaptive.get("label") or "🟢节拍健康")
            st_rsn = str(adaptive.get("reason") or "")
            last_desc = str(adaptive.get("last_adapt_desc") or "")
            ad_cnt = int(adaptive.get("adapt_count") or 0)
            extra = f" | 上次({ad_cnt}次): {last_desc}" if last_desc else ""
            self.lbl_conv_adapt.setText(f"{st_lbl} | {st_rsn}{extra}")
            self.lbl_conv_adapt.setToolTip(f"{st_lbl}\n{st_rsn}" + (f"\n说明：{last_desc}" if last_desc else ""))
            has_sug = bool(adaptive.get("suggested_updates"))
            self.btn_conv_accept_adapt.setEnabled(has_sug)
            ad_status = str(adaptive.get("status") or "BALANCED")
            if ad_status == "BUDGET_EXHAUSTED":
                ad_col = "#f87171"
            elif ad_status in ("BUDGET_THROTTLED", "TOO_NOISY"):
                ad_col = "#fbbf24"
            elif ad_status == "TOO_QUIET":
                ad_col = "#7dd3fc"
            else:
                ad_col = "#86efac"
            self.lbl_conv_adapt.setStyleSheet(f"color: {ad_col}; font-size: 8.5pt; padding: 1px 4px;")

        if hasattr(self, "tbl_conv_emits"):
            if recent_emits:
                e0 = recent_emits[0]
                self.lbl_conv_latest_emit.setText(
                    f"📢 最新播报: [{e0.get('time_str','')}] {e0.get('kind_label','')} "
                    f"{e0.get('name','')}({e0.get('code','')}) {float(e0.get('quality_score') or 0):.0f}分 · "
                    f"{str(e0.get('reason') or '')[:80]}"
                )
                self.lbl_conv_latest_emit.setToolTip(
                    f"最新放行播报 · {e0.get('name','')}({e0.get('code','')}) {float(e0.get('quality_score') or 0):.0f}分\n"
                    f"说明：{str(e0.get('reason') or '')}"
                )
            else:
                self.lbl_conv_latest_emit.setText("📢 最新播报: 暂无放行记录")
                self.lbl_conv_latest_emit.setToolTip("")

            emits_sig = tuple(
                (
                    e.get("time_str", ""),
                    e.get("kind_label", ""),
                    e.get("code", ""),
                    e.get("quality_score", 0.0),
                    e.get("reason", ""),
                )
                for e in recent_emits
            )
            if emits_sig != self._conv_emits_sig:
                self._conv_emits_sig = emits_sig
                e_saved = self._capture_table_state(self.tbl_conv_emits, 2)
                self.tbl_conv_emits.setSortingEnabled(False)
                self.tbl_conv_emits.setRowCount(len(recent_emits))
                for i, e in enumerate(recent_emits):
                    k_lbl = str(e.get("kind_label") or "")
                    k_col = (
                        _C_RED if k_lbl in ("风控", "退潮", "群退", "批退")
                        else (_C_GREEN if k_lbl in ("首报", "递进") else _C_YELLOW)
                    )
                    c_raw = str(e.get("code") or "").strip()
                    c_key = c_raw.zfill(6) if c_raw.isdigit() else (c_raw or None)
                    q_v = float(e.get("quality_score") or 0.0)
                    r_txt = str(e.get("reason") or "")
                    self.tbl_conv_emits.setItem(i, 0, _txt_item(str(e.get("time_str") or ""), _C_GRAY))
                    self.tbl_conv_emits.setItem(i, 1, _txt_item(k_lbl, k_col))
                    self.tbl_conv_emits.setItem(i, 2, _txt_item(c_raw, _C_CYAN, sort_key=c_key))
                    self.tbl_conv_emits.setItem(i, 3, _txt_item(str(e.get("name") or ""), _C_WHITE))
                    self.tbl_conv_emits.setItem(i, 4, _num_item(q_v, "{:.0f}", _C_GREEN if q_v >= 80 else _C_YELLOW))
                    ri = _txt_item(r_txt, _C_WHITE)
                    self.tbl_conv_emits.setItem(i, 5, ri)
                    emit_tip = (
                        f"[{e.get('time_str','')}] {k_lbl} · {e.get('name','')}({c_raw}) {q_v:.0f}分\n"
                        f"说明：{r_txt}"
                    )
                    _set_row_tooltip(self.tbl_conv_emits, i, emit_tip)
                self._restore_table_state(self.tbl_conv_emits, 2, e_saved)

        pool_sig = tuple(
            (
                r.get("code", ""),
                r.get("state", ""),
                r.get("quality_score", 0.0),
                r.get("day_pct", 0.0),
                r.get("vwap_bias_pct", 0.0),
                r.get("vol_ratio", 0.0),
                r.get("buy_broadcasts", 0),
                r.get("risk_broadcasts", 0),
                r.get("last_reason", ""),
                r.get("sources", ""),
            )
            for r in rows
        )
        if pool_sig != self._conv_pool_sig:
            self._conv_pool_sig = pool_sig
            saved = self._capture_table_state(self.tbl_convergence, 0)
            self.tbl_convergence.setSortingEnabled(False)
            self.tbl_convergence.setRowCount(len(rows))
            for i, r in enumerate(rows):
                code_raw = str(r.get("code") or "").strip()
                code_key = code_raw.zfill(6) if code_raw.isdigit() else (code_raw or None)
                st_key = str(r.get("state") or "")
                st_lbl = str(r.get("state_label") or st_key)
                st_col = (
                    _C_RED if st_key == "RISK_ACTIVE"
                    else (_C_GREEN if st_key in ("QUALIFIED", "PROGRESSED")
                          else (_C_YELLOW if st_key == "CANDIDATE" else _C_GRAY))
                )
                q_val = float(r.get("quality_score") or 0.0)
                q_col = _C_GREEN if q_val >= 80.0 else (_C_YELLOW if q_val >= 65.0 else _C_GRAY)
                dp = float(r.get("day_pct") or 0.0)
                vb = float(r.get("vwap_bias_pct") or 0.0)
                vr = float(r.get("vol_ratio") or 0.0)
                bc_txt = f"{int(r.get('buy_broadcasts') or 0)}/{int(r.get('risk_broadcasts') or 0)}"
                bc_key = (int(r.get("buy_broadcasts") or 0), int(r.get("risk_broadcasts") or 0))
                reason_txt = str(r.get("last_reason") or r.get("progression_tag") or "")
                self.tbl_convergence.setItem(i, 0, _txt_item(code_raw, _C_CYAN, sort_key=code_key))
                self.tbl_convergence.setItem(i, 1, _txt_item(r.get("name", ""), _C_WHITE))
                self.tbl_convergence.setItem(i, 2, _txt_item(st_lbl, st_col))
                self.tbl_convergence.setItem(i, 3, _num_item(q_val, "{:.1f}", q_col))
                self.tbl_convergence.setItem(i, 4, _txt_item(r.get("sources", ""), _C_CYAN))
                self.tbl_convergence.setItem(i, 5, _num_item(dp, "{:+.2f}%", _C_RED if dp > 0 else (_C_GREEN if dp < 0 else _C_GRAY)))
                self.tbl_convergence.setItem(i, 6, _num_item(vb, "{:+.2f}%", _C_WHITE if vb >= 0 else _C_GRAY))
                self.tbl_convergence.setItem(i, 7, _num_item(vr, "{:.2f}x", _C_YELLOW if vr >= 1.8 else _C_GRAY))
                self.tbl_convergence.setItem(i, 8, _txt_item(bc_txt, _C_WHITE, sort_key=bc_key))
                r_it = _txt_item(reason_txt, _C_WHITE)
                self.tbl_convergence.setItem(i, 9, r_it)
                conv_tip = (
                    f"{code_raw} {r.get('name', '')} | {st_lbl} · 质量分 {q_val:.1f}\n"
                    f"涨幅:{dp:+.2f}% | 均线偏离:{vb:+.2f}% | 量比:{vr:.2f}x | 播报:{bc_txt}\n"
                    f"共振源：{r.get('sources', '') or '-'}\n"
                    f"说明：{reason_txt}"
                )
                _set_row_tooltip(self.tbl_convergence, i, conv_tip)
            self._finish_table_render(self.tbl_convergence, "convergence", 0, saved)

    # ── 交互动作：TDX 剪贴板粘贴 / 文件导入 / 手动登记 ──
    def _on_paste_tdx_clipboard(self) -> None:
        text = QApplication.clipboard().text() or ""
        recs = parse_tdx_clipboard_text(text)
        if not recs:
            QMessageBox.information(self, "粘贴TDX持仓", "剪贴板中未识别到通达信持仓或成交/交割单表格文本。")
            return
        self._extra_tdx_records = recs
        for r in recs:
            upsert_manual_holding(
                r.code, r.name, r.cost_price, r.shares, r.buy_date,
                note="剪贴板只读导入", source_tag="TDX_EXPORT", path=self._manual_holdings_path,
            )
        QMessageBox.information(self, "导入成功", f"已从剪贴板只读识别并同步 {len(recs)} 只持仓。")
        self.refresh_async()

    def _on_import_tdx_file(self) -> None:
        fp, _ = QFileDialog.getOpenFileName(
            self, "选择通达信导出的持仓/成交/交割单文件", "", "Text/CSV (*.txt *.csv *.tsv);;All (*)"
        )
        if not fp:
            return
        recs = parse_tdx_export_file(fp)
        if not recs:
            QMessageBox.warning(self, "导入失败", "未能识别文件中的持仓或交割单表头。")
            return
        self._extra_tdx_records = recs
        for r in recs:
            upsert_manual_holding(
                r.code, r.name, r.cost_price, r.shares, r.buy_date,
                note=f"文件导入:{Path(fp).name}", source_tag="TDX_EXPORT", path=self._manual_holdings_path,
            )
        QMessageBox.information(self, "导入成功", f"已只读导入 {len(recs)} 只持仓。")
        self.refresh_async()

    def _on_add_manual_holding(self, code: str = "", name: str = "", cost_price: float = 0.0, buy_date: str = "") -> None:
        dlg = ManualHoldingDialog(self, code=code, name=name, cost_price=cost_price, buy_date=buy_date)
        if dlg.exec() == QDialog.DialogCode.Accepted:
            vals = dlg.get_values()
            if upsert_manual_holding(**vals, path=self._manual_holdings_path):
                self.refresh_async()

    def _build_holdings_context_menu(self, row: int) -> Optional[QMenu]:
        if row < 0 or row >= self.tbl_holdings.rowCount():
            return None
        code = (self.tbl_holdings.item(row, 1).text() if self.tbl_holdings.item(row, 1) else "").strip()
        name = (self.tbl_holdings.item(row, 2).text() if self.tbl_holdings.item(row, 2) else code).strip()
        norm_code = code.zfill(6) if code.isdigit() else code
        cost = float(self.tbl_holdings.item(row, 4).data(Qt.ItemDataRole.UserRole) or 0.0) if self.tbl_holdings.item(row, 4) else 0.0
        bdate = (self.tbl_holdings.item(row, 3).text() if self.tbl_holdings.item(row, 3) else "").strip()
        menu = QMenu(self)
        act_detail = menu.addAction(f"🔍 查看 {name}({norm_code}) 个股详情")
        act_detail.triggered.connect(lambda: self.open_detail_requested.emit(norm_code, name))
        act_sbc = menu.addAction(f"📈 打开 {name} SBC 分时盯盘")
        act_sbc.triggered.connect(lambda: self.open_sbc_requested.emit(norm_code, name))
        menu.addSeparator()
        act_edit = menu.addAction("✏️ 编辑/登记成本价")
        act_edit.triggered.connect(
            lambda: self._on_add_manual_holding(
                code=norm_code, name=name, cost_price=cost, buy_date=bdate if bdate != "-" else ""
            )
        )
        act_del = menu.addAction("🗑 移除手动登记记录")
        act_del.triggered.connect(lambda: (remove_manual_holding(norm_code, path=self._manual_holdings_path), self.refresh_async()))
        menu.addSeparator()
        act_copy = menu.addAction(f"📋 复制代码 ({norm_code} {name})")
        act_copy.triggered.connect(lambda: QApplication.clipboard().setText(f"{norm_code} {name}".strip()))
        return menu

    def _on_holdings_context_menu(self, pos) -> None:
        row = self.tbl_holdings.rowAt(pos.y())
        menu = self._build_holdings_context_menu(row)
        if menu is not None:
            menu.exec(self.tbl_holdings.viewport().mapToGlobal(pos))

    def _build_buyable_context_menu(self, row: int) -> Optional[QMenu]:
        if row < 0 or row >= self.tbl_buyable.rowCount():
            return None
        code = (self.tbl_buyable.item(row, 0).text() if self.tbl_buyable.item(row, 0) else "").strip()
        name = (self.tbl_buyable.item(row, 1).text() if self.tbl_buyable.item(row, 1) else code).strip()
        norm_code = code.zfill(6) if code.isdigit() else code
        px = float(self.tbl_buyable.item(row, 5).data(Qt.ItemDataRole.UserRole) or 0.0) if self.tbl_buyable.item(row, 5) else 0.0
        menu = QMenu(self)
        act_detail = menu.addAction(f"🔍 查看 {name}({norm_code}) 个股详情")
        act_detail.triggered.connect(lambda: self.open_detail_requested.emit(norm_code, name))
        act_sbc = menu.addAction(f"📈 打开 {name} SBC 分时")
        act_sbc.triggered.connect(lambda: self.open_sbc_requested.emit(norm_code, name))
        menu.addSeparator()
        act_reg = menu.addAction(f"➕ 登记 {name} 为我的持仓")
        act_reg.triggered.connect(lambda: self._on_add_manual_holding(code=norm_code, name=name, cost_price=px))
        menu.addSeparator()
        act_copy = menu.addAction(f"📋 复制代码 ({norm_code} {name})")
        act_copy.triggered.connect(lambda: QApplication.clipboard().setText(f"{norm_code} {name}".strip()))
        return menu

    def _on_buyable_context_menu(self, pos) -> None:
        row = self.tbl_buyable.rowAt(pos.y())
        menu = self._build_buyable_context_menu(row)
        if menu is not None:
            menu.exec(self.tbl_buyable.viewport().mapToGlobal(pos))

    def _build_alerts_context_menu(self, row: int) -> Optional[QMenu]:
        if row < 0 or row >= self.tbl_alerts.rowCount():
            return None
        code = (self.tbl_alerts.item(row, 2).text() if self.tbl_alerts.item(row, 2) else "").strip()
        name = (self.tbl_alerts.item(row, 3).text() if self.tbl_alerts.item(row, 3) else code).strip()
        msg_it = self.tbl_alerts.item(row, 9)
        msg_txt = (msg_it.text() or msg_it.toolTip() if msg_it else "").strip()
        menu = QMenu(self)
        if code and code.isdigit():
            norm_code = code.zfill(6)
            act_detail = menu.addAction(f"🔍 查看 {name}({norm_code}) 个股详情")
            act_detail.triggered.connect(lambda: self.open_detail_requested.emit(norm_code, name))
            act_sbc = menu.addAction(f"📈 打开 {name} SBC 分时")
            act_sbc.triggered.connect(lambda: self.open_sbc_requested.emit(norm_code, name))
            act_copy = menu.addAction(f"📋 复制代码 ({norm_code} {name})")
            act_copy.triggered.connect(lambda: QApplication.clipboard().setText(f"{norm_code} {name}".strip()))
        if msg_txt:
            if not menu.isEmpty():
                menu.addSeparator()
            act_copy_msg = menu.addAction("📋 复制播报文案")
            act_copy_msg.triggered.connect(lambda: QApplication.clipboard().setText(msg_txt))
        return menu if not menu.isEmpty() else None

    def _on_alerts_context_menu(self, pos) -> None:
        row = self.tbl_alerts.rowAt(pos.y())
        menu = self._build_alerts_context_menu(row)
        if menu is not None:
            menu.exec(self.tbl_alerts.viewport().mapToGlobal(pos))

    # ── 极窄列适配、表头持久化、排序记忆与窗口布局记忆 ──
    def _load_sort_states(self) -> None:
        try:
            from ats.ui.styles import load_config_node

            raw = load_config_node("table_sort_state", None, config_path=str(self._layout_path))
            if not isinstance(raw, dict):
                return
            tmap = self._table_map()
            for name, val in raw.items():
                tbl = tmap.get(name)
                if tbl is None or not isinstance(val, list) or len(val) != 2:
                    continue
                col, order_val = int(val[0]), int(val[1])
                if 0 <= col < tbl.columnCount() and order_val in (0, 1):
                    order = Qt.SortOrder.AscendingOrder if order_val == 0 else Qt.SortOrder.DescendingOrder
                    self._table_sort_state[name] = (col, order)
        except Exception:
            pass

    def _apply_sort_indicator(self, tbl: QTableWidget, name: str) -> None:
        hdr = tbl.horizontalHeader()
        sort_state = self._table_sort_state.get(name)
        hdr.blockSignals(True)
        try:
            if sort_state is not None and 0 <= sort_state[0] < tbl.columnCount():
                hdr.setSortIndicator(sort_state[0], sort_state[1])
            else:
                hdr.setSortIndicator(-1, Qt.SortOrder.AscendingOrder)
            hdr.setSortIndicatorShown(True)
        finally:
            hdr.blockSignals(False)

    def _on_table_sort_changed(self, name: str, col: int, order: Qt.SortOrder) -> None:
        if col >= 0:
            self._table_sort_state[name] = (int(col), order)
        else:
            self._table_sort_state[name] = None
        if hasattr(self, "_layout_save_timer"):
            self._layout_save_timer.start()

    def _reset_table_default_sort(self, tbl: QTableWidget, name: str) -> None:
        self._table_sort_state[name] = None
        self._apply_sort_indicator(tbl, name)
        if self._last_payload:
            self._is_rendering = True
            try:
                if name == "holdings":
                    self._render_holdings(self._last_payload.get("holdings") or [])
                elif name == "buyable":
                    self._render_buyable(self._last_payload.get("buyable") or {})
                elif name == "routes":
                    self._render_routes((self._last_payload.get("regime") or {}).get("route_stats") or [])
                elif name == "alerts":
                    self._render_alerts(self._last_payload.get("alerts") or [])
                elif name == "convergence":
                    self._render_convergence(self._last_payload.get("convergence") or {})
            finally:
                self._is_rendering = False
        if hasattr(self, "_layout_save_timer"):
            self._layout_save_timer.start()

    def _setup_table_persistence(self) -> None:
        from ats.ui.styles import load_config_node, setup_header_persistence

        self._load_sort_states()
        storage_path = str(self._layout_path)
        for name, tbl in self._table_map().items():
            spec = _TABLE_COL_SPECS[name]
            cfg_key = spec["config_key"]
            legacy_key = spec["legacy_key"]
            default_widths = list(spec["default"])
            has_new = (
                load_config_node(cfg_key, None, config_path=storage_path) is not None
                or load_config_node(f"{cfg_key}_layout_v1", None, config_path=storage_path) is not None
            )
            if has_new:
                self._table_user_customized[name] = True
            else:
                legacy_ws = load_config_node(legacy_key, None, config_path=storage_path)
                if legacy_ws is not None and not _is_legacy_placeholder_widths(legacy_ws, tbl.columnCount()):
                    default_widths = [int(w) for w in legacy_ws]
                    self._table_user_customized[name] = True
                else:
                    self._table_user_customized[name] = False

            self._table_auto_fitted[name] = False
            setup_header_persistence(
                tbl,
                config_key=cfg_key,
                default_widths=default_widths,
                max_widths=None,
                storage_path=storage_path,
                save_on_change=True,
            )

            # 恢复完成后，覆盖旧版 header.saveState() 中残留的默认排序指示器，并在未定制且有数据时执行一次极窄适配
            flt = getattr(tbl, "_show_event_filter", None)
            if flt is not None:
                prev_cb = getattr(flt, "restore_callback", None)

                def _restore_then_compact(_prev=prev_cb, _tbl=tbl, _name=name):
                    if callable(_prev):
                        _prev()
                    self._apply_sort_indicator(_tbl, _name)
                    if (
                        _tbl.rowCount() > 0
                        and not self._table_user_customized.get(_name, False)
                        and not self._table_auto_fitted.get(_name, False)
                    ):
                        self._auto_fit_table_compact(_tbl, _name, save=False)
                        self._table_auto_fitted[_name] = True

                flt.restore_callback = _restore_then_compact

            hdr = tbl.horizontalHeader()
            hdr.setSectionsClickable(True)
            self._apply_sort_indicator(tbl, name)
            tbl.setSortingEnabled(True)
            hdr.sortIndicatorChanged.connect(
                lambda col, order, _name=name: self._on_table_sort_changed(_name, col, order)
            )
            hdr.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
            hdr.customContextMenuRequested.connect(
                lambda pos, _tbl=tbl, _name=name: self._show_table_header_menu(_tbl, _name, pos)
            )

            def _on_resized(*_args, _tbl=tbl, _name=name):
                if (
                    getattr(_tbl, "_is_restoring_header", False)
                    or self._is_auto_fitting
                    or not getattr(_tbl, "_has_been_restored", False)
                ):
                    return
                self._table_user_customized[_name] = True

            hdr.sectionResized.connect(_on_resized)

    def _auto_fit_table_compact(self, tbl: QTableWidget, name: str, *, save: bool = False) -> None:
        spec = _TABLE_COL_SPECS.get(name)
        if not spec or tbl.columnCount() <= 0:
            return
        hdr = tbl.horizontalHeader()
        mins = spec["min"]
        maxs = spec["max"]
        defaults = spec["default"]
        self._is_auto_fitting = True
        hdr.blockSignals(True)
        try:
            if tbl.rowCount() > 0:
                tbl.resizeColumnsToContents()
            fm = hdr.fontMetrics()
            for col in range(tbl.columnCount()):
                h_it = tbl.horizontalHeaderItem(col)
                h_txt = h_it.text() if h_it else ""
                hdr_need = fm.horizontalAdvance(h_txt) + 12 if h_txt else 0
                raw_w = (tbl.columnWidth(col) - 6) if tbl.rowCount() > 0 else defaults[col]
                min_w = mins[col] if col < len(mins) else 48
                w = max(min_w, hdr_need, raw_w)
                if col in maxs:
                    w = min(w, maxs[col])
                tbl.setColumnWidth(col, int(w))
        finally:
            hdr.blockSignals(False)
            self._is_auto_fitting = False
        if save:
            self._table_user_customized[name] = True
            self._table_auto_fitted[name] = True
            fn = getattr(tbl, "save_header_state", None)
            if callable(fn):
                fn(sync=False)

    def _reset_table_default_widths(self, tbl: QTableWidget, name: str, *, save: bool = True) -> None:
        spec = _TABLE_COL_SPECS.get(name)
        if not spec:
            return
        defaults = spec["default"]
        hdr = tbl.horizontalHeader()
        self._is_auto_fitting = True
        hdr.blockSignals(True)
        try:
            for col, w in enumerate(defaults):
                if col < tbl.columnCount():
                    tbl.setColumnWidth(col, int(w))
        finally:
            hdr.blockSignals(False)
            self._is_auto_fitting = False
        if save:
            self._table_user_customized[name] = True
            self._table_auto_fitted[name] = True
            fn = getattr(tbl, "save_header_state", None)
            if callable(fn):
                fn(sync=False)

    def _on_compact_all_tables_clicked(self) -> None:
        for name, tbl in self._table_map().items():
            self._auto_fit_table_compact(tbl, name, save=True)

    def _show_table_header_menu(self, tbl: QTableWidget, name: str, pos) -> None:
        menu = QMenu(tbl)
        act_reset_sort = menu.addAction("↩️ 恢复默认排序")
        act_reset_sort.setEnabled(self._table_sort_state.get(name) is not None)
        menu.addSeparator()
        act_auto = menu.addAction("↔️ 自动极窄适配列宽")
        act_reset = menu.addAction("↩️ 恢复默认极窄列宽")
        chosen = menu.exec(tbl.horizontalHeader().mapToGlobal(pos))
        if chosen is act_reset_sort:
            self._reset_table_default_sort(tbl, name)
        elif chosen is act_auto:
            self._auto_fit_table_compact(tbl, name, save=True)
        elif chosen is act_reset:
            self._reset_table_default_widths(tbl, name, save=True)

    # ── 磁吸代理方法、置顶互斥与布局持久化 ──
    def _load_stays_on_top(self) -> bool:
        try:
            from ats.ui.styles import load_config_node
            return bool(load_config_node("stays_on_top", False, config_path=str(self._layout_path)))
        except Exception:
            return False

    @staticmethod
    def _docked_refresh_interval_ms() -> int:
        try:
            from power_mode_bridge import is_deep_low_power as _pmb_is_low
            if _pmb_is_low():
                return 180000
        except Exception:
            pass
        try:
            from JohnsonUtil import commonTips as cct
            sec = float(getattr(cct, "duration_sleep_time", getattr(getattr(cct, "CFG", None), "duration_sleep_time", 30)) or 30)
        except Exception:
            sec = 30.0
        return max(15000, int(round(max(15.0, sec) * 1000.0)))

    def _on_magnetic_status(self, message: str) -> None:
        if hasattr(self, "lbl_guidance") and message:
            self.lbl_guidance.setText(f"🧲 {message}")
            self._status_revert_timer.start()

    def _restore_guidance_text(self) -> None:
        if hasattr(self, "lbl_guidance"):
            self.lbl_guidance.setText(self._last_guidance_text)

    def _on_after_dock_show(self, was_hidden: bool) -> None:
        if hasattr(self, "_timer") and not self._closed:
            self._timer.setInterval(10000)
            if not self._timer.isActive():
                self._timer.start()
        if was_hidden and self._needs_full_render and self._last_payload:
            self._render_full_payload(self._last_payload)

    def _detect_and_snap(self) -> None:
        if hasattr(self, "_magnetic_dock") and self._magnetic_dock:
            self._magnetic_dock.detect_and_snap()

    def hide_to_edge(self) -> None:
        if hasattr(self, "_magnetic_dock") and self._magnetic_dock:
            self._magnetic_dock.hide_to_edge()

    def show_normal_position(self) -> None:
        if hasattr(self, "_magnetic_dock") and self._magnetic_dock:
            self._magnetic_dock.show_normal_position(from_group_toggle=False)

    def _check_hover(self) -> None:
        if hasattr(self, "_magnetic_dock") and self._magnetic_dock:
            self._magnetic_dock.check_hover()

    def _toggle_stay_on_top(self) -> None:
        if hasattr(self, "chk_on_top"):
            self.chk_on_top.setChecked(not self.chk_on_top.isChecked())
        else:
            self._on_stays_on_top_toggled(not self.stays_on_top)

    def _on_stays_on_top_toggled(self, checked: bool) -> None:
        enable = bool(checked)
        if hasattr(self, "chk_on_top") and self.chk_on_top.isChecked() != enable:
            self.chk_on_top.blockSignals(True)
            self.chk_on_top.setChecked(enable)
            self.chk_on_top.blockSignals(False)
        if enable:
            edge = self._magnetic_dock.get_anchor_edge()
            rect = QRect(self.normal_geometry or self.geometry())
            self._top_restore_dock = (edge, rect, bool(self.is_hidden_state)) if edge else None
            self.snap_timer.stop()
            self.hover_timer.stop()
            self._magnetic_dock.on_stays_on_top_changed(True)
            self.anchor_edge = None
            self.normal_geometry = None
            self.is_hidden_state = False
            set_window_opacity_safe(self, 1.0)
        self.stays_on_top = enable
        try:
            from ats.ui.styles import set_seamless_stay_on_top
            set_seamless_stay_on_top(self, enable)
        except Exception:
            pass
        if not enable and self._top_restore_dock:
            edge, rect, was_hidden = self._top_restore_dock
            self._top_restore_dock = None
            self._magnetic_dock.apply_arranged_geometry(edge, (rect.x(), rect.y(), rect.width(), rect.height()))
            if was_hidden:
                self._magnetic_dock.hide_to_edge()
        self._save_window_layout(sync=False)

    def is_open_for_restore(self) -> bool:
        return not self._closed and (self.isVisible() or bool(getattr(self, "is_hidden_state", False)))

    def _save_window_layout(self, sync: bool = False) -> None:
        try:
            from ats.ui.styles import flush_config_writer, save_config_nodes_async

            if self.anchor_edge and hasattr(self, "_magnetic_dock") and self._magnetic_dock:
                gx, gy, gw, gh = self._magnetic_dock.get_normal_rect()
            else:
                g = self.normal_geometry if (self.is_hidden_state and self.normal_geometry is not None) else self.geometry()
                gx, gy, gw, gh = int(g.x()), int(g.y()), int(g.width()), int(g.height())

            is_max = bool(self.isMaximized())
            updates: Dict[str, Any] = {
                "geometry": [int(gx), int(gy), max(520, int(gw)), max(340, int(gh))],
                "stays_on_top": bool(self.stays_on_top),
                "anchor_edge": None if (self.stays_on_top or is_max) else self.anchor_edge,
                "is_hidden_state": False if (self.stays_on_top or is_max) else bool(self.is_hidden_state),
                "is_maximized": is_max,
                "is_open": bool(self._is_open_state),
            }
            top_sizes = self.top_split.sizes()
            if top_sizes and sum(top_sizes) > 0:
                updates["top_splitter_sizes"] = [int(x) for x in top_sizes]
            v_sizes = self.v_split.sizes()
            if v_sizes and sum(v_sizes) > 0:
                updates["v_splitter_sizes"] = [int(x) for x in v_sizes]
            updates["table_sort_state"] = {
                name: [int(st[0]), int(st[1].value)]
                for name, st in self._table_sort_state.items()
                if st is not None
            }
            save_config_nodes_async(updates, config_path=str(self._layout_path))
            if sync:
                flush_config_writer(timeout_sec=1.0)
        except Exception:
            pass

    def _save_layout(self, sync: bool = False) -> None:
        for tbl in self._table_map().values():
            fn = getattr(tbl, "save_header_state", None)
            if callable(fn):
                try:
                    fn(sync=False)
                except Exception:
                    pass
        self._save_window_layout(sync=sync)

    def _restore_layout(self) -> None:
        try:
            from ats.ui.styles import load_config_node

            storage_path = str(self._layout_path)
            geo = load_config_node("geometry", None, config_path=storage_path)
            if isinstance(geo, list) and len(geo) == 4:
                gx, gy, gw, gh = int(geo[0]), int(geo[1]), max(520, int(geo[2])), max(340, int(geo[3]))
                target_rect = QRect(gx, gy, gw, gh)
                app = QApplication.instance()
                screens = list(app.screens()) if app is not None else []
                if screens and any(s.availableGeometry().intersects(target_rect) for s in screens):
                    self.setGeometry(target_rect)
                else:
                    self.resize(gw, gh)
            top_sizes = load_config_node("top_splitter_sizes", None, config_path=storage_path)
            if isinstance(top_sizes, list) and len(top_sizes) == 2 and all(int(x) > 50 for x in top_sizes):
                self.top_split.setSizes([int(x) for x in top_sizes])
            v_sizes = load_config_node("v_splitter_sizes", None, config_path=storage_path)
            if isinstance(v_sizes, list) and len(v_sizes) == 2 and all(int(x) > 50 for x in v_sizes):
                self.v_split.setSizes([int(x) for x in v_sizes])

            saved_top = bool(load_config_node("stays_on_top", self.stays_on_top, config_path=storage_path))
            if saved_top != self.stays_on_top:
                self._on_stays_on_top_toggled(saved_top)
            elif hasattr(self, "chk_on_top"):
                self.chk_on_top.blockSignals(True)
                self.chk_on_top.setChecked(self.stays_on_top)
                self.chk_on_top.blockSignals(False)

            saved_edge = load_config_node("anchor_edge", None, config_path=storage_path)
            saved_hidden = bool(load_config_node("is_hidden_state", False, config_path=storage_path))
            saved_max = bool(load_config_node("is_maximized", False, config_path=storage_path))
            if not self.stays_on_top and not saved_max and saved_edge in ("left", "right", "top", "bottom"):
                self.anchor_edge = saved_edge
                self.normal_geometry = QRect(self.geometry())
                if saved_hidden and hasattr(self, "_magnetic_dock") and self._magnetic_dock:
                    self._magnetic_dock.prepare_restored_dock(True)
        except Exception:
            pass

    def moveEvent(self, event) -> None:
        super().moveEvent(event)
        if not hasattr(self, "snap_timer"):
            return
        if (
            self.is_hidden_state
            or self.isMaximized()
            or self.isFullScreen()
            or self.stays_on_top
            or self._in_snap_action
        ):
            self.snap_timer.stop()
            return
        if self.isVisible():
            self._is_dragging = True
            self.snap_timer.start(350)
            self._layout_save_timer.start()

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        if (
            getattr(self, "anchor_edge", None)
            and not (self.is_hidden_state or self.isMaximized() or self.isFullScreen() or self._in_snap_action)
        ):
            self.normal_geometry = self.geometry()
        if hasattr(self, "_layout_save_timer") and self.isVisible():
            self._layout_save_timer.start()

    def changeEvent(self, event) -> None:
        try:
            if (
                event is not None
                and event.type() == QEvent.Type.WindowStateChange
                and (self.isMaximized() or self.isFullScreen())
            ):
                if hasattr(self, "snap_timer"):
                    self.snap_timer.stop()
                if hasattr(self, "hover_timer"):
                    self.hover_timer.stop()
                self._in_snap_action = False
                self._is_dragging = False
                self.anchor_edge = None
                self.normal_geometry = None
        except Exception:
            pass
        super().changeEvent(event)

    def keyPressEvent(self, event) -> None:
        fw = QApplication.focusWidget()
        if isinstance(fw, (QLineEdit, QSpinBox, QDoubleSpinBox)):
            super().keyPressEvent(event)
            return
        if event.key() == Qt.Key.Key_T and event.modifiers() == Qt.KeyboardModifier.NoModifier:
            self._toggle_stay_on_top()
            event.accept()
            return
        if hasattr(self, "_magnetic_dock") and self._magnetic_dock:
            if self._magnetic_dock.handle_key_press(event):
                return
        if event.key() == Qt.Key.Key_Escape:
            if self.anchor_edge and not self.is_hidden_state and not self.stays_on_top:
                self.hide_to_edge()
            event.accept()
            return
        super().keyPressEvent(event)

    def hideEvent(self, event) -> None:
        docked = bool(getattr(self, "is_hidden_state", False)) and not self._closed
        if hasattr(self, "_timer"):
            if docked:
                self._timer.setInterval(self._docked_refresh_interval_ms())
                if not self._timer.isActive():
                    self._timer.start()
            else:
                self._timer.stop()
        if hasattr(self, "_conv_fast_timer"):
            self._conv_fast_timer.stop()
        if hasattr(self, "snap_timer"):
            self.snap_timer.stop()
        if hasattr(self, "hover_timer"):
            self.hover_timer.stop()
        if hasattr(self, "_layout_save_timer"):
            self._layout_save_timer.stop()
        if hasattr(self, "_tooltip_filter") and self._tooltip_filter is not None:
            self._tooltip_filter.hide_card()
        self._save_layout(sync=False)
        super().hideEvent(event)

    def showEvent(self, event) -> None:
        was_closed = self._closed
        self._closed = False
        self._closing_with_ats = False
        self._is_open_state = True
        if was_closed and hasattr(self, "_magnetic_dock") and self._magnetic_dock:
            self._magnetic_dock.on_window_reopened()
        super().showEvent(event)
        docked = bool(getattr(self, "is_hidden_state", False))
        if hasattr(self, "_timer"):
            self._timer.setInterval(self._docked_refresh_interval_ms() if docked else 10000)
            if not self._timer.isActive():
                self._timer.start()
        if not docked:
            if self.anchor_edge and not self.stays_on_top and hasattr(self, "hover_timer") and not self.hover_timer.isActive():
                self.hover_timer.start()
            if self._needs_full_render and self._last_payload:
                self._render_full_payload(self._last_payload)
            if (
                self._auto_start_timer
                and hasattr(self, "_conv_fast_timer")
                and self._conv_tab_index >= 0
                and self.bottom_tabs.currentIndex() == self._conv_tab_index
                and not self._conv_fast_timer.isActive()
            ):
                self._conv_fast_timer.start()
        self._save_window_layout(sync=False)

    def closeEvent(self, event) -> None:
        closing_with_ats = bool(
            getattr(self, "_closing_with_ats", False)
            or getattr(self._py_parent, "_is_closing", False)
            or getattr(self._py_parent, "_is_exiting", False)
            or os.environ.get("ATS_IS_CLOSING") == "1"
        )
        self._is_open_state = bool(self.is_open_for_restore() and closing_with_ats)
        self._closed = True
        for tname in ("_timer", "_conv_fast_timer", "snap_timer", "hover_timer", "_layout_save_timer", "_status_revert_timer"):
            t = getattr(self, tname, None)
            if t is not None:
                t.stop()
        self._save_layout(sync=True)
        if hasattr(self, "_tooltip_filter") and self._tooltip_filter is not None:
            self._tooltip_filter.cleanup()
        if hasattr(self, "_magnetic_dock") and self._magnetic_dock:
            self._magnetic_dock.on_window_closed()
        super().closeEvent(event)
