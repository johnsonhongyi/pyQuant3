# -*- coding: utf-8 -*-
"""
ats/ui/intraday_strategy_dialog.py — ATS 分时阶梯交易策略 & 频准激光 8/18 上市动态时序评估一体化系统
特点：
1. 深度整合原有的分时阶梯交易策略（开盘定盘、时间轴阶段、规则达成、价格笼子挂单、买卖点信号路由与流水、SBC 实盘走势）与 7 节点时序动态打分评估体系；
2. Tab 1 为一体化实盘交易与动态评估工作台，数据由实时 df / TDX 秒级直连 / 手动估价自动摄入解析并动态驱动；
3. 支持【✍️ 估价推演 / 手动输入价格自动评分】模式，在行情未开盘、数据获取异常或需要推演时，用户输入开盘估价/现价/换手率即可全自动重新评估 7 节点打分与操作策略；
4. 彻底解决滚动条自动跳回顶部问题（采用滚动条位置保护与脏检查复用机制）；
5. Tab 2 为 8/18 开盘时间对齐全天分时模拟回测演练器（四大情景 A/B/C/D型）；
6. Tab 3 为频准激光 8/18 专属盯盘模板、综合加权汇总表与 7 条实盘法则；
7. 基于 QMainWindow 独立窗口运行，支持窗口置顶 (StayOnTop) 与 TDX 1 秒极速直连。
"""
from safe_copy import safe_deepcopy

import sys
import os
import re
import json
import shutil
import time
import math
import logging
import threading
import weakref
import hashlib
from copy import copy as shallow_copy
import pandas as pd
import numpy as np
from datetime import datetime
from typing import Dict, List, Any, Optional, Tuple

# 兼容开发模式单独运行子脚本（防重复挂载，打包运行下 if 为 False 不会污染 sys.path）
_CUR_DIR = os.path.dirname(os.path.abspath(__file__))
_PROJECT_ROOT = os.path.dirname(os.path.dirname(_CUR_DIR))
if _PROJECT_ROOT not in sys.path:
    sys.path.insert(0, _PROJECT_ROOT)

try:
    from sys_utils import setup_qt_clean_environment
    setup_qt_clean_environment()
except Exception:
    pass

from ats.ui.sbc_launcher import get_ats_closing_flag_path, get_inline_sbc_layout_path as _get_sbc_layout_cfg_path

from PyQt6.QtWidgets import (
    QApplication, QMainWindow, QDialog, QWidget, QVBoxLayout, QHBoxLayout, QLabel, QPushButton,
    QTableWidget, QTableWidgetItem, QHeaderView, QSplitter, QGroupBox,
    QTextEdit, QPlainTextEdit, QLineEdit, QComboBox, QMessageBox, QFrame, QGridLayout, QProgressBar,
    QScrollArea, QTabWidget, QDoubleSpinBox, QRadioButton, QButtonGroup,
    QCheckBox, QSlider, QToolBar, QToolButton, QMenu, QStackedWidget, QSizePolicy
)
from ats.ui.sbc_tdx_align import (
    TDX_ALIGN_LINE_KEYS,
    TDX_ALIGN_VWAP_WINDOWS,
    TDX_ALIGN_COLORS,
    TDX_ALIGN_LABELS,
    TDX_ALIGN_WIDTHS,
    normalize_tdx_align_config,
    extract_daily_pv_history,
    compute_tdx_align_intraday,
    compute_tdx_align_kline,
)
from PyQt6.QtCore import Qt, QObject, QTimer, pyqtSignal, QSettings, QParallelAnimationGroup, QPropertyAnimation, QEasingCurve, QRect, QRectF, QEvent, QPoint, QPointF
from PyQt6.QtGui import QColor, QFont, QBrush, QIcon, QPainter, QPen, QPainterPath, QCursor, QPolygon, QPolygonF, QPixmap

from sys_utils import resolve_stock_name, get_cached_stock_name
from ats.intraday_strategy_engine import IntradayStrategyEngine
from ats.tdx_realtime_fetcher import (
    SBC_TIMELINE_SOURCE,
    TDXRealtimeFetcher,
    TDXGlobalCachePool,
    is_fund_or_etf,
    normalize_tdx_target,
    slice_intraday_horizon,
)
from ats.ui.styles import apply_dark_theme, DARK_THEME_QSS, bind_top_shortcut, set_seamless_stay_on_top
from signal_types import SignalPoint, SignalType, SignalSource
from ats.ui.ats_window_manager import get_ordered_screens
from tk_gui_modules.window_opacity import set_window_opacity_safe


def _slice_cached_preview_frame(code: str, frame: pd.DataFrame, mode: str) -> Optional[Tuple[pd.DataFrame, float, float, float, float, float]]:
    """从常驻多日缓存安全切出指定分时周期的预览帧与最新交易日开/高/低/现/均价。"""
    if frame is None or frame.empty or "date" not in frame:
        return None
    dates = frame["date"].astype(str)
    if mode == "1m":
        today_str = datetime.now().strftime("%Y-%m-%d")
        visible = frame[dates == today_str].copy()
        if visible.empty and not TDXGlobalCachePool.has_continuous_session(today_str):
            latest_day = str(dates.iloc[-1])
            visible = frame[dates == latest_day].copy()
    else:
        days = {"3d": 3, "5d": 5, "10d": 10, "20d": 20}.get(mode, 10)
        visible = slice_intraday_horizon(frame, days, is_index=normalize_tdx_target(code)[0])
    if visible is None or visible.empty:
        return None
    latest_rows = visible[visible["date"].astype(str) == str(visible["date"].iloc[-1])]
    op = float(latest_rows["open"].iloc[0]) if "open" in latest_rows.columns else float(visible.iloc[0].get("open", 0.0))
    p = float(visible["close"].iloc[-1]) if "close" in visible.columns else op
    vw = float(visible.iloc[-1].get("vwap", p))
    hi = float(latest_rows["high"].max()) if "high" in latest_rows.columns else p
    lo = float(latest_rows["low"].min()) if "low" in latest_rows.columns else p
    return visible, op, p, vw, hi, lo


def _frame_content_revision(frame: pd.DataFrame):
    """跨副本稳定，且历史行、索引、列及类型修订都会失效。"""
    digest = hashlib.sha256()
    schema = []
    for column, series in frame.items():
        schema.append((column, str(series.dtype)))
        if series.dtype.kind in "biufcmM" and not isinstance(series.dtype, pd.api.extensions.ExtensionDtype):
            digest.update(series.to_numpy().tobytes())
        else:
            digest.update(repr(series.tolist()).encode("utf-8"))
    if frame.index.dtype.kind in "biufcmM":
        digest.update(frame.index.to_numpy().tobytes())
    else:
        digest.update(repr(frame.index.tolist()).encode("utf-8"))
    digest.update(repr(schema).encode("utf-8"))
    return digest.digest()


def _pixel_extreme_indices(values, pixel_columns):
    """仅简化显示路径；每个像素列保留按时间排序的高低点。"""
    values = np.asarray(values, dtype=float)
    if len(values) < 3 or len(values) <= 2 * (int(pixel_columns[-1]) + 1) or not np.isfinite(values).all():
        return np.arange(len(values))
    starts = np.flatnonzero(np.r_[True, pixel_columns[1:] != pixel_columns[:-1]])
    ends = np.r_[starts[1:], len(values)]
    indices = [0, len(values) - 1]
    for start, end in zip(starts, ends):
        group = values[start:end]
        indices.extend((start + int(np.argmin(group)), start + int(np.argmax(group))))
    return np.unique(indices)

try:
    from JohnsonUtil import commonTips as cct
except ImportError:
    cct = None


def _is_ats_sbc_close_enabled() -> bool:
    """【🚪 SBC Esc 键关闭开关】读取 cct.ats_sbc_close 配置 (默认 True 开启，按 Esc 关闭窗口；False 则维持防误触仅清除高亮)"""
    if cct is not None:
        if hasattr(cct, "CFG") and hasattr(cct.CFG, "ats_sbc_close"):
            return bool(cct.CFG.ats_sbc_close)
        return bool(getattr(cct, "ats_sbc_close", True))
    return True

try:
    from ats.proactive_exit_engine import ProactiveExitEngine, ExitAction
    from ats.consensus_arbiter import ConsensusArbiter, SharedPositionState, VoteResult
    from ats.vwap_trading_engine import VWAPTradingEngine, VWAPTickState, detect_vwap_displacement_reversal, normalize_intraday_bar_dates
    from ats.ui.vwap_rule_editor import VWAPRuleEditorDialog
except ImportError:
    try:
        from stock_standalone.ats.proactive_exit_engine import ProactiveExitEngine, ExitAction
        from stock_standalone.ats.consensus_arbiter import ConsensusArbiter, SharedPositionState, VoteResult
        from stock_standalone.ats.vwap_trading_engine import VWAPTradingEngine, VWAPTickState, detect_vwap_displacement_reversal, normalize_intraday_bar_dates
        from stock_standalone.ats.ui.vwap_rule_editor import VWAPRuleEditorDialog
    except ImportError:
        ProactiveExitEngine = None
        ConsensusArbiter = None
        VWAPTradingEngine = None
        VWAPRuleEditorDialog = None
        detect_vwap_displacement_reversal = None
        normalize_intraday_bar_dates = None

logger = logging.getLogger("IntradayStrategyDialog")


class SBCIndicatorCache:
    """进程内共享 SBC 通道指标；只保留各标的/周期最新的少量标量。"""
    _lock = threading.RLock()
    _cache: Dict[Tuple[str, str], Dict[str, float]] = {}
    _key_locks: Dict[Tuple[str, str], threading.Lock] = {}
    _misses: Dict[Tuple[str, str], float] = {}
    _cache_day = ""
    _fields = ("ch_up", "ch_mid", "ch_dn", "ch_supp", "rev")

    @classmethod
    def _normalize_key(cls, code: str, period: str) -> Tuple[str, str]:
        digits = "".join(filter(str.isdigit, str(code or "")))
        return digits[-6:].zfill(6), str(period or "day").strip().lower()

    @classmethod
    def _ensure_current_day(cls):
        today = datetime.now().strftime("%Y%m%d")
        if cls._cache_day != today:
            cls._cache.clear()
            cls._key_locks.clear()
            cls._misses.clear()
            cls._cache_day = today

    @classmethod
    def _clean_info(cls, info: Optional[Dict[str, Any]]) -> Optional[Dict[str, float]]:
        if not isinstance(info, dict):
            return None
        cleaned = {}
        for key in cls._fields:
            try:
                value = float(info.get(key, 0.0) or 0.0)
                cleaned[key] = value if math.isfinite(value) else 0.0
            except (TypeError, ValueError):
                cleaned[key] = 0.0
        return cleaned if any(value > 0 for value in cleaned.values()) else None

    @classmethod
    def get(cls, code: str, period: str = "day") -> Optional[Dict[str, float]]:
        key = cls._normalize_key(code, period)
        with cls._lock:
            cls._ensure_current_day()
            info = cls._cache.get(key)
            return dict(info) if info else None

    @classmethod
    def put(cls, code: str, period: str, info: Optional[Dict[str, Any]]) -> Optional[Dict[str, float]]:
        key = cls._normalize_key(code, period)
        cleaned = cls._clean_info(info)
        if cleaned is None:
            return None
        with cls._lock:
            cls._ensure_current_day()
            cls._cache[key] = cleaned
            cls._misses.pop(key, None)
        return dict(cleaned)

    @classmethod
    def get_or_load(cls, code: str, period: str, loader) -> Optional[Dict[str, float]]:
        key = cls._normalize_key(code, period)
        with cls._lock:
            cls._ensure_current_day()
            cached = cls._cache.get(key)
            if cached:
                return dict(cached)
            miss_until = cls._misses.get(key, 0.0)
            if miss_until > time.monotonic():
                return None
            key_lock = cls._key_locks.setdefault(key, threading.Lock())
        with key_lock:
            cached = cls.get(*key)
            if cached:
                return cached
            with cls._lock:
                cls._ensure_current_day()
                if cls._misses.get(key, 0.0) > time.monotonic():
                    return None
            try:
                result = cls.put(key[0], key[1], loader())
                if result:
                    return result
            except Exception:
                pass
            with cls._lock:
                cls._ensure_current_day()
                cls._misses[key] = time.monotonic() + 30.0
            return None

    @classmethod
    def from_frame(cls, frame: Optional[pd.DataFrame]) -> Optional[Dict[str, float]]:
        if frame is None or frame.empty:
            return None
        row = frame.iloc[-1]
        return cls._clean_info({
            "ch_up": row.get("ch_upper", 0.0),
            "ch_mid": row.get("ch_mid", 0.0),
            "ch_dn": row.get("ch_lower", 0.0),
            "ch_supp": row.get("ch_supp_price", 0.0),
            "rev": row.get("reversal_line", 0.0),
        })

    @classmethod
    def from_metrics(cls, metrics: Optional[Dict[str, Any]]) -> Optional[Dict[str, float]]:
        if not isinstance(metrics, dict):
            return None
        return cls._clean_info({
            "ch_up": metrics.get("ch_upper", metrics.get("ch_up", 0.0)),
            "ch_mid": metrics.get("ch_mid", 0.0),
            "ch_dn": metrics.get("ch_lower", metrics.get("ch_dn", 0.0)),
            "ch_supp": metrics.get("ch_supp_price", metrics.get("ch_supp", 0.0)),
            "rev": metrics.get("reversal_line", metrics.get("rev", 0.0)),
        })


def _format_cell_text(val) -> str:
    """安全格式化单元格文本"""
    if val is None:
        return ""
    if isinstance(val, (list, tuple, set)):
        return "；".join(str(x) for x in val)
    return str(val)


def is_alt_modifier_active(event=None) -> bool:
    """⚡ 判断操盘手当前是否激活/按下了 Alt 键
    (三层严密防护：
     1. Qt 事件自带 modifiers() (若存在)
     2. Qt 应用程序全局 keyboardModifiers()
     3. 🛡️ Windows 原生物理按键穿透 GetAsyncKeyState / GetKeyState，彻底根治 Windows 下鼠标滚轮/系统菜单模式下丢失 AltModifier 的物理缺陷)
    """
    # 1. 优先检查当前事件自带的修饰符
    if event is not None:
        try:
            mods = getattr(event, "modifiers", None)
            if callable(mods):
                mods = mods()
            if mods is not None and bool(mods & Qt.KeyboardModifier.AltModifier):
                return True
        except Exception:
            pass

    # 2. 检查 Qt 全局应用修饰符
    try:
        if bool(QApplication.keyboardModifiers() & Qt.KeyboardModifier.AltModifier):
            return True
    except Exception:
        pass

    # 3. 🛡️ Windows 原生物理穿透 (0x12: VK_MENU, 0xA4: VK_LMENU 左Alt, 0xA5: VK_RMENU 右Alt)
    if sys.platform == "win32":
        try:
            import ctypes
            u32 = ctypes.windll.user32
            for vk in (0x12, 0xA4, 0xA5):
                if bool(u32.GetAsyncKeyState(vk) & 0x8000) or bool(u32.GetKeyState(vk) & 0x8000):
                    return True
        except Exception:
            pass

    return False


def save_ui_layout_state(key: str, val: Any):
    """【💾 布局落盘】保存 UI 布局、窗口大小、QSplitter 与表格列宽到 config/intraday_ui_layout.json"""
    try:
        conf_dir = os.path.join(get_app_root(), "config")
        os.makedirs(conf_dir, exist_ok=True)
        conf_file = os.path.join(conf_dir, "intraday_ui_layout.json")
        data = {}
        if os.path.exists(conf_file):
            with open(conf_file, "r", encoding="utf-8") as f:
                data = json.load(f)
        data[key] = val
        with open(conf_file, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
    except Exception as e:
        logger.debug(f"保存 UI 布局落盘文件异常: {e}")

def load_ui_layout_state(key: str, default: Any = None) -> Any:
    """【💾 布局恢复】从 config/intraday_ui_layout.json 恢复 UI 布局状态"""
    try:
        conf_file = os.path.join(get_app_root(), "config", "intraday_ui_layout.json")
        if os.path.exists(conf_file):
            with open(conf_file, "r", encoding="utf-8") as f:
                data = json.load(f)
            return data.get(key, default)
    except Exception as e:
        logger.debug(f"读取 UI 布局落盘文件异常: {e}")
    return default

def bind_table_column_persistence(table: QTableWidget, key_name: str):
    """【📏 列宽落盘绑定】自动恢复并监听 QTableWidget 各列宽度改变，实现 100% 物理持久化"""
    saved_widths = load_ui_layout_state(key_name)
    if saved_widths and isinstance(saved_widths, list):
        for c, w in enumerate(saved_widths):
            if c < table.columnCount() and int(w) > 15:
                table.setColumnWidth(c, int(w))

    def _on_section_resized(logical_index, old_size, new_size):
        widths = [table.columnWidth(c) for c in range(table.columnCount())]
        save_ui_layout_state(key_name, widths)

    table.horizontalHeader().sectionResized.connect(_on_section_resized)

class DetailTextDialog(QDialog):
    """【🔍 详情悬浮弹窗】双击表格单元格查看完整应对备注、信号明细与指导建议"""
    def __init__(self, parent=None, title: str = "详细信息", content_text: str = ""):
        super().__init__(parent)
        self.setWindowTitle(f"🔍 【{title}】详细信息与实操应对")
        self.resize(640, 420)
        self.setStyleSheet("background-color: #12121c; color: #ffffff;")
        layout = QVBoxLayout(self)

        lbl = QLabel(f"📋 【{title}】")
        lbl.setStyleSheet("font-size: 11pt; font-weight: bold; color: #00ff88;")
        layout.addWidget(lbl)

        txt = QTextEdit()
        txt.setReadOnly(True)
        txt.setPlainText(content_text)
        txt.setStyleSheet("background-color: #08080d; color: #38bdf8; font-family: Consolas, Microsoft YaHei; font-size: 10pt; line-height: 1.6; padding: 10px; border: 1px solid #303042; border-radius: 4px;")
        layout.addWidget(txt, 1)

        btn_box = QHBoxLayout()
        btn_copy = QPushButton("📋 复制文本内容")
        btn_copy.setCursor(Qt.CursorShape.PointingHandCursor)
        btn_copy.setStyleSheet("background-color: #1e2638; color: #38bdf8; font-weight: bold; border: 1px solid #38bdf8; border-radius: 4px; padding: 6px 16px;")
        btn_copy.clicked.connect(lambda: QApplication.clipboard().setText(content_text))

        btn_close = QPushButton("关闭")
        btn_close.setCursor(Qt.CursorShape.PointingHandCursor)
        btn_close.setStyleSheet("background-color: #222230; color: #aaaaaa; border: 1px solid #444455; border-radius: 4px; padding: 6px 16px;")
        btn_close.clicked.connect(self.accept)

        btn_box.addWidget(btn_copy)
        btn_box.addStretch()
        btn_box.addWidget(btn_close)
        layout.addLayout(btn_box)

def handle_table_cell_double_click(table: QTableWidget, row: int, col: int, parent=None):
    """通用单元格双击悬浮窗处理函数"""
    item = table.item(row, col)
    if not item:
        return
    cell_text = item.text()
    tooltip_text = item.toolTip()
    full_text = tooltip_text if (tooltip_text and len(tooltip_text) > len(cell_text)) else cell_text
    if not full_text or full_text == "--":
        return

    header_item = table.horizontalHeaderItem(col)
    col_title = header_item.text().replace("\n", " ") if header_item else f"第 {col+1} 列"

    node_item = table.item(row, 1) or table.item(row, 0)
    node_name = node_item.text() if node_item else f"行 {row+1}"

    dlg = DetailTextDialog(parent=parent, title=f"{node_name} - {col_title}", content_text=full_text)
    dlg.exec()

def _format_tooltip_text(val) -> Optional[str]:
    """安全格式化 Tooltip 文本"""
    if val is None:
        return None
    if isinstance(val, (list, tuple, set)):
        return "\n".join(str(x) for x in val)
    return str(val)


class NumericTableWidgetItem(QTableWidgetItem):
    """支持精确数值比较与自定义排序权重的 QTableWidgetItem"""
    def __init__(self, text: str = "", sort_val: Optional[float] = None):
        super().__init__(str(text))
        self.sort_val = float(sort_val) if sort_val is not None else None

    def __lt__(self, other):
        if self.sort_val is not None and isinstance(other, NumericTableWidgetItem) and other.sort_val is not None:
            return self.sort_val < other.sort_val
        if self.sort_val is not None and other is not None:
            try:
                raw = str(other.text()).replace("%", "").replace("元", "").replace("分", "").replace("万", "").replace("亿", "").replace("+", "").strip()
                return self.sort_val < float(raw)
            except Exception:
                pass
        return super().__lt__(other)


def _safe_set_cell_item(
    table: QTableWidget,
    row: int,
    col: int,
    text: Any,
    fg_color=None,
    bg_color=None,
    align=None,
    font=None,
    tooltip=None,
    sort_val: Optional[float] = None
) -> QTableWidgetItem:
    """
    安全设置或更新 QTableWidget 单元格 Item。
    若 Item 已经存在，则只调用 setText / setForeground 等属性更新，
    绝不重复调用 setItem()，彻底避免 'cannot insert an item that is already owned' 警告。
    支持自动格式化 list / tuple 类型的 text 与 tooltip，并支持精确数值排序 sort_val。
    """
    str_text = _format_cell_text(text)
    str_tooltip = _format_tooltip_text(tooltip)

    item = table.item(row, col)
    need_create = item is None or (sort_val is not None and not isinstance(item, NumericTableWidgetItem))
    
    if need_create:
        if sort_val is not None:
            item = NumericTableWidgetItem(str_text, sort_val)
        else:
            item = QTableWidgetItem(str_text)
        if fg_color is not None:
            item.setForeground(fg_color if isinstance(fg_color, (QColor, QBrush)) else QColor(fg_color))
        if bg_color is not None:
            item.setBackground(bg_color if isinstance(bg_color, (QColor, QBrush)) else QColor(bg_color))
        if align is not None:
            item.setTextAlignment(align)
        if font is not None:
            item.setFont(font)
        if str_tooltip is not None:
            item.setToolTip(str_tooltip)
        table.setItem(row, col, item)
    else:
        item.setText(str_text)
        if sort_val is not None and isinstance(item, NumericTableWidgetItem):
            item.sort_val = float(sort_val)
        if fg_color is not None:
            item.setForeground(fg_color if isinstance(fg_color, (QColor, QBrush)) else QColor(fg_color))
        if bg_color is not None:
            item.setBackground(bg_color if isinstance(bg_color, (QColor, QBrush)) else QColor(bg_color))
        if align is not None:
            item.setTextAlignment(align)
        if font is not None:
            item.setFont(font)
        if str_tooltip is not None:
            item.setToolTip(str_tooltip)
    return item


# 别名兼容
_set_or_update_table_item = _safe_set_cell_item


def _chart_signal_snapshot(signal):
    """统一显示层信号格式，保留引擎对象与回测成交记录各自的语义。"""
    from signal_types import SignalPoint
    if isinstance(signal, SignalPoint):
        snapshot = vars(signal).copy()
        snapshot["action"] = signal.signal_type.value
        snapshot["bar_idx"] = signal.bar_index
        return snapshot
    return shallow_copy(signal)


# 🎨 SBC 走势窗口专业三组高对比主题色彩系统 (完美契合股票量化指标体系)
SBC_THEMES = {
    "pitch_dark": {
        "name": "暗夜极黑 (OLED)",
        "bg_color": QColor("#0A0B0E"),
        "dialog_bg": "#101018",
        "border_color": QColor("#1E2433"),
        "grid_color": QColor("#161B26"),
        "text_color": QColor("#94A3B8"),
        "axis_label_color": QColor("#CBD5E1"),
        "vol_sep_color": QColor("#1E293B"),
        # 缺口通道带对比度增强 (灰白微冷蓝)
        "gap_up_brush": QColor(145, 175, 215, 80),
        "gap_up_pen": QColor(175, 205, 245, 190),
        "gap_dn_brush": QColor(175, 160, 215, 80),
        "gap_dn_pen": QColor(205, 190, 245, 190),
        "gap_badge_bg": QColor(15, 23, 42, 235),
        "gap_badge_border": QColor("#38BDF8"),
        "gap_badge_text": QColor("#F8FAFC"),
    },
    "deep_navy": {
        "name": "深海邃蓝 (Navy)",
        "bg_color": QColor("#0E1626"),
        "dialog_bg": "#0B132B",
        "border_color": QColor("#243247"),
        "grid_color": QColor("#1A283D"),
        "text_color": QColor("#CBD5E1"),
        "axis_label_color": QColor("#E2E8F0"),
        "vol_sep_color": QColor("#243854"),
        # 缺口通道带通透冷蓝
        "gap_up_brush": QColor(125, 190, 245, 85),
        "gap_up_pen": QColor(155, 215, 255, 210),
        "gap_dn_brush": QColor(190, 170, 240, 85),
        "gap_dn_pen": QColor(216, 195, 255, 210),
        "gap_badge_bg": QColor(10, 25, 47, 240),
        "gap_badge_border": QColor("#60A5FA"),
        "gap_badge_text": QColor("#FFFFFF"),
    },
    "pro_charcoal": {
        "name": "雅致炭灰 (Slate)",
        "bg_color": QColor("#1A1D24"),
        "dialog_bg": "#16181F",
        "border_color": QColor("#2D323F"),
        "grid_color": QColor("#252934"),
        "text_color": QColor("#E2E8F0"),
        "axis_label_color": QColor("#F8FAFC"),
        "vol_sep_color": QColor("#2D323F"),
        # 缺口通道带高级中性灰
        "gap_up_brush": QColor(165, 185, 220, 95),
        "gap_up_pen": QColor(200, 220, 245, 220),
        "gap_dn_brush": QColor(185, 175, 210, 95),
        "gap_dn_pen": QColor(220, 210, 240, 220),
        "gap_badge_bg": QColor(22, 27, 34, 240),
        "gap_badge_border": QColor("#94A3B8"),
        "gap_badge_text": QColor("#FFFFFF"),
    },
}


class SBCGlobalFlashController(QObject):
    """
    【⚡ SBC 全局慢闪调度器 (集中控频 + 错峰限流 + 0并发卡顿)】
    1. 统一呼吸节奏：单次呼吸慢闪周期设定为 2.0 秒 (0.5Hz，从容优雅，长久看盘不疲劳)；
    2. 全局集中时钟：整个进程仅使用一个单一轻量微心跳 (120ms 一跳)，无需每个窗口各启一个定时器；
    3. 全局并发节流：严格限制同时处于动态慢闪的窗口最大数 (MAX_CONCURRENT_FLASH = 2)，焦点窗口绝对优先；
    4. 自动休眠回收：当所有窗口均退出慢闪后，全局定时器自动彻底停机，零空转 CPU 开销。
    """
    _instance: Optional["SBCGlobalFlashController"] = None

    FLASH_CYCLE_SECONDS: float = 2.0      # 🌟 间隔 2 秒：单个呼吸慢闪完整周期为 2.0 秒
    TOTAL_DURATION_SECONDS: float = 10.0  # 🌟 10 秒总时长 (正好慢闪 10/2 = 5 次)
    MAX_CONCURRENT_FLASH: int = 2         # 🌟 全局最多允许 2 个窗口同时慢闪，杜绝全屏窗口并发刷屏卡顿

    def __init__(self):
        super().__init__()
        self._active_flash_entries: Dict[Any, float] = {}  # {canvas: start_time}
        self._master_timer = QTimer(self)
        try:
            self._master_timer.setTimerType(Qt.TimerType.CoarseTimer)
        except Exception:
            pass
        self._master_timer.setInterval(120)  # 120ms (约 8fps)，对 2.0s 呼吸慢闪极其丝滑，且 CPU 开销微乎其微
        self._master_timer.timeout.connect(self._on_master_tick)

    @classmethod
    def get_instance(cls) -> "SBCGlobalFlashController":
        if cls._instance is None:
            cls._instance = SBCGlobalFlashController()
        return cls._instance

    def request_flash(self, canvas: Any, price: float):
        """请求将 canvas 加入高开/低开慢闪序列 (全局限流保护)"""
        if not canvas or price <= 0.001:
            return
        now_t = time.time()
        last_t = getattr(canvas, "_open_flash_start_time", 0.0)
        # 价格变动或已过冷却期 (30s)
        if abs(price - getattr(canvas, "_open_flash_price", 0.0)) > 0.001 or (now_t - last_t) > 30.0:
            canvas._open_flash_price = price
            canvas._open_flash_start_time = now_t

            # 检查是否在前台焦点窗口
            is_focus = False
            try:
                top_w = canvas.window()
                is_focus = bool(top_w and top_w.isActiveWindow())
            except Exception:
                pass

            # 如果活跃数已满，且当前不是焦点窗口，直接保持静态红线显示 (不加入动态 tick 队列，避免多窗口并发卡顿)
            if len(self._active_flash_entries) >= self.MAX_CONCURRENT_FLASH and not is_focus:
                try:
                    canvas.update()
                except Exception:
                    pass
                return

            # 若焦点窗口请求，且名额已满，将最早进入的非焦点窗口移出，让位给焦点窗口
            if is_focus and len(self._active_flash_entries) >= self.MAX_CONCURRENT_FLASH and canvas not in self._active_flash_entries:
                oldest_canvas = min(self._active_flash_entries.keys(), key=lambda c: self._active_flash_entries[c])
                self.unregister_canvas(oldest_canvas)

            try:
                from power_mode_bridge import is_deep_low_power as _pmb_is_low
                if _pmb_is_low():
                    return
            except Exception:
                pass
            self._active_flash_entries[canvas] = now_t
            if not self._master_timer.isActive():
                self._master_timer.start()
            try:
                canvas.update()
            except Exception:
                pass

    def unregister_canvas(self, canvas: Any):
        """移除 canvas 并触发一次稳态更新"""
        if canvas in self._active_flash_entries:
            del self._active_flash_entries[canvas]
            try:
                canvas.update()
            except Exception:
                pass
        if not self._active_flash_entries and self._master_timer.isActive():
            self._master_timer.stop()

    def _on_master_tick(self):
        """全局主心跳处理：只刷新名额内的活跃慢闪窗口"""
        if not self._active_flash_entries:
            if self._master_timer.isActive():
                self._master_timer.stop()
            return

        now_t = time.time()
        expired = []
        for canvas, start_t in list(self._active_flash_entries.items()):
            try:
                from PyQt6.sip import isdeleted
                if isdeleted(canvas) or not canvas.isVisible():
                    expired.append(canvas)
                    continue

                if (now_t - start_t) >= self.TOTAL_DURATION_SECONDS:
                    expired.append(canvas)
                else:
                    canvas.update()
            except Exception:
                expired.append(canvas)

        for c in expired:
            self.unregister_canvas(c)

    def is_canvas_flashing(self, canvas: Any) -> bool:
        """判断某个画布当前是否处于动态慢闪状态中"""
        return canvas in self._active_flash_entries

    def get_pulse_alpha_and_width(self, canvas: Any) -> Tuple[int, float]:
        """获取当前画布的动态正弦呼吸 Alpha 与线宽 (间隔 2.0 秒)"""
        start_t = self._active_flash_entries.get(canvas)
        now_t = time.time()
        if start_t is None or (now_t - start_t) >= self.TOTAL_DURATION_SECONDS:
            return 255, 1.2

        # 🌟 间隔 2.0 秒正弦呼吸脉冲 (0.5Hz，从容优雅，长久盯盘不累眼)
        elapsed = now_t - start_t
        cycle_phase = (elapsed % self.FLASH_CYCLE_SECONDS) / self.FLASH_CYCLE_SECONDS
        pulse_factor = 0.5 + 0.5 * math.sin(cycle_phase * 2 * math.pi)
        alpha = int(100 + 155 * pulse_factor)
        line_w = 1.2 + 0.8 * pulse_factor
        return alpha, line_w


class SBCRearrangeRisingFlashController(QObject):
    """
    【⚡ 重排上涨窗口轮转红色慢闪引擎 (极限性能模式 + 0资源空转)】
    严格遵循操盘手指示：
    1. 按 Q 重排时，自动筛选所有符合上涨条件的存活窗口 (现价 > 昨收 或 现价 > 今开)；
    2. 轮流轮转红色慢闪，每个窗口呼吸慢闪周期为 2.0 秒；
    3. 全局依次轮流闪烁，整套序列闪 3 轮，闪烁完毕后全局心跳彻底停机；
    4. 采用单定时器集中驱动 (100ms 一跳)，仅重绘激活窗口，杜绝全屏并发卡顿与资源浪费。
    """
    _instance: Optional["SBCRearrangeRisingFlashController"] = None

    CYCLE_DURATION: float = 2.0  # 单个窗口单次慢闪周期 2.0 秒
    MAX_ROUNDS: int = 3          # 轮转 3 次

    def __init__(self):
        super().__init__()
        self._rising_windows: List[Any] = []
        self._current_idx: int = 0
        self._round_count: int = 0
        self._current_start_time: float = 0.0
        self._active_window: Optional[Any] = None

        self._timer = QTimer(self)
        try:
            self._timer.setTimerType(Qt.TimerType.CoarseTimer)
        except Exception:
            pass
        self._timer.setInterval(100)  # 100ms 一跳 (10fps)，极其平滑且 CPU 开销几乎为 0
        self._timer.timeout.connect(self._on_tick)

    @classmethod
    def get_instance(cls) -> "SBCRearrangeRisingFlashController":
        if cls._instance is None:
            cls._instance = SBCRearrangeRisingFlashController()
        return cls._instance

    def trigger_rearrange_flash(self, active_dialogs: List[Any]):
        """在重排完成后触发上涨窗口轮转慢闪"""
        self.stop_flash()
        try:
            from power_mode_bridge import is_deep_low_power as _pmb_is_low
            if _pmb_is_low():
                return
        except Exception:
            pass
        if not active_dialogs:
            return

        rising = []
        for w in active_dialogs:
            try:
                from PyQt6.sip import isdeleted
                if isdeleted(w) or not w.isVisible():
                    continue
                cur_p = getattr(w, "_cur_p", 0.0)
                last_c = getattr(w, "_cur_last_close", 0.0)
                op = getattr(w, "_cur_op", 0.0)
                if cur_p <= 0.001 and hasattr(w, "canvas") and w.canvas:
                    last_c = getattr(w.canvas, "last_close", 0.0)
                    if hasattr(w.canvas, "df_intraday") and not w.canvas.df_intraday.empty:
                        cur_p = float(w.canvas.df_intraday.iloc[-1].get("close", 0.0))

                # 符合上涨规则 (红盘上涨，即现价 > 昨收，或者现价 > 开盘价)
                if (last_c > 0.001 and cur_p > last_c) or (op > 0.001 and cur_p > op):
                    rising.append(w)
            except Exception:
                pass

        if not rising:
            return

        self._rising_windows = rising
        self._current_idx = 0
        self._round_count = 0
        self._start_next_window()

    def _start_next_window(self):
        if self._round_count >= self.MAX_ROUNDS:
            self.stop_flash()
            return
        if self._current_idx >= len(self._rising_windows):
            self._current_idx = 0
            self._round_count += 1
            if self._round_count >= self.MAX_ROUNDS:
                self.stop_flash()
                return

        # 停用上一个
        if self._active_window:
            self._clear_window_flash(self._active_window)

        target_w = self._rising_windows[self._current_idx]
        try:
            from PyQt6.sip import isdeleted
            if isdeleted(target_w) or not target_w.isVisible():
                self._current_idx += 1
                self._start_next_window()
                return
        except Exception:
            self._current_idx += 1
            self._start_next_window()
            return

        self._active_window = target_w
        self._current_start_time = time.time()
        if hasattr(target_w, "canvas") and target_w.canvas:
            target_w.canvas._is_rearrange_flashing = True

        if not self._timer.isActive():
            self._timer.start()

    def _on_tick(self):
        if not self._active_window:
            self.stop_flash()
            return

        now_t = time.time()
        elapsed = now_t - self._current_start_time
        if elapsed >= self.CYCLE_DURATION:
            # 当前窗口周期结束，推进到下一个窗口
            self._clear_window_flash(self._active_window)
            self._current_idx += 1
            self._start_next_window()
            return

        # 🌟 2.0 秒单峰平滑呼吸正弦波 (0 -> 1 -> 0)
        phase = elapsed / self.CYCLE_DURATION
        pulse = math.sin(phase * math.pi)
        alpha = int(30 + 210 * pulse)

        if hasattr(self._active_window, "canvas") and self._active_window.canvas:
            c = self._active_window.canvas
            c._rearrange_flash_alpha = alpha
            c.update()

    def _clear_window_flash(self, w: Any):
        try:
            if hasattr(w, "canvas") and w.canvas:
                w.canvas._is_rearrange_flashing = False
                w.canvas._rearrange_flash_alpha = 0
                w.canvas.update()
        except Exception:
            pass

    def stop_flash(self):
        if self._timer.isActive():
            self._timer.stop()
        if self._active_window:
            self._clear_window_flash(self._active_window)
            self._active_window = None
        for w in self._rising_windows:
            self._clear_window_flash(w)
        self._rising_windows.clear()
        self._current_idx = 0
        self._round_count = 0


class SBCChartCanvas(QWidget):
    """
    SBC 多功能走势图画布控件 (支持 1日/2日/3日分时走势图 以及 5分/30分/60分/日K 线的 GG 通道图)
    - 🔍 支持鼠标滚轮以光标为中心自由缩放；
    - 🖐️ 支持按住鼠标左键左右拖拽平移历史 K 线/分时；
    - 🔄 支持鼠标右键一键重置回 100% 全景视图；
    - 🎯 通达信自动通道严格截止于最高价/最低价波段起点，杜绝左上角冗长斜线。
    """
    # 📐 极致高屏占比四周紧凑边距 (左侧预留 62px 容纳上下两行加大粗体价格与涨跌幅标尺，右侧 52px 容纳开盘/VWAP)
    MARGIN_LEFT = 62
    MARGIN_RIGHT = 58
    MARGIN_TOP = 22
    MARGIN_BOTTOM = 22
    OPEN_FLASH_DURATION: float = 10.0  # 🌟 开盘/撮合高开红线与低开绿线慢闪持续时长 (秒)，10 秒后自动停机稳态常亮
    _amplitude_data_ready = pyqtSignal(str, object)
    _tdx_pv_data_ready = pyqtSignal(str, object)

    def __init__(self, parent=None):
        super().__init__(parent)
        self.df_intraday = pd.DataFrame()
        self.period_mode = "1m" # 1m | 2d | 3d | 5m | 30m | 60m | day | week
        self.open_price = 0.0
        self.vwap = 0.0
        self.high_price = 0.0
        self.low_price = 0.0
        self.target_sell_min = 0.0
        self.target_sell_max = 0.0
        self.auction_price = 0.0
        self.market_phase = ""
        self.last_close: float = 0.0
        self._open_flash_price: float = 0.0
        self._open_flash_start_time: float = 0.0
        self.signals = []
        self.channel_info = {}  # ⚡ 存储对齐 K 线的通道关键阶梯 (上轨、中轨、下轨、支撑、反转)
        self.channel_info_code = ""
        self.channel_info_period = ""
        self.channel_overlay_enabled = True
        self.show_gap_channels: bool = True  # 🌟 通达信同款跳空缺口通道带 (灰白半透明通道，动态阶梯回补，补回多少减少多少)
        self.show_info_hud: bool = True      # 🏷️ 通道指标与活跃度标牌 HUD 开关 (支持快捷键 I 切换)
        from ats.ui.sbc_preferences import get_sbc_theme_mode, get_sbc_show_boll, get_sbc_tdx_align_config
        self.theme_mode: str = get_sbc_theme_mode()  # 🎨 3 组主题配色: pitch_dark / deep_navy / pro_charcoal
        self.show_boll: bool = get_sbc_show_boll()    # 📈 通达信标准 BOLL 布林带开关 (默认打开)
        _tdx_cfg = get_sbc_tdx_align_config()
        self.tdx_align_enabled: bool = _tdx_cfg["enabled"]
        self.tdx_align_lines: Dict[str, bool] = dict(_tdx_cfg["lines"])
        self.tdx_align_show_trend: bool = _tdx_cfg["show_trend"]
        self.tdx_daily_pv_history: Tuple[Tuple[str, float, float], ...] = ()
        self._tdx_pv_code: str = ""
        self._tdx_pv_fetching_codes = set()
        self._tdx_pv_retry_after = {}
        self._tdx_align_cache = None
        self._tdx_readout_toggle_rect = None
        self.amplitude_info = {}  # 📊 存储标的近 5 日振幅高低与活跃度指标 (均振、极值、每日明细)
        self._amplitude_fetching_codes = set()
        self._amplitude_retry_after = {}
        self._amplitude_data_ready.connect(self._on_amplitude_data_received, Qt.ConnectionType.QueuedConnection)
        self._tdx_pv_data_ready.connect(self._on_tdx_pv_data_received, Qt.ConnectionType.QueuedConnection)

        # 🔍 缩放与平移视口状态
        self._zoom_start_idx = 0
        self._zoom_end_idx = -1  # -1 表示显示到最新一根
        self._is_panning = False
        self._pan_start_x = 0
        self._pan_start_indices = (0, -1)
        self._is_right_anchored: bool = True  # 🌟 始终保持锚定最右侧最新数据
        self._visible_bar_count: Optional[int] = None  # 缩放时的可视 Bar 数量 (None 表示 100% 全景)
        self._last_period_mode = "1m"

        # 🔍 框选放大 (Rubberband Box Zoom) 状态
        self._box_zoom_origin = None
        self._box_zoom_current = None
        self._is_box_zooming = False

        # 🖐️ 鼠标右键平移/单击重置状态
        self._right_press_pos = None
        self._is_right_panning = False
        self._right_pan_start_indices = (0, -1)

        # ⏱️ 操盘手实操优化：右键长按 0.3 秒弹出菜单状态机 (防短按闪退与打断操作流程)
        self._long_press_timer = QTimer(self)
        self._long_press_timer.setSingleShot(True)
        self._long_press_timer.setInterval(300)  # 300ms (0.3秒)
        self._long_press_timer.timeout.connect(self._on_right_long_press_timeout)
        self._right_press_time = 0.0
        self._right_press_global_pos = None
        self._context_menu_shown = False

        # 🎯 鼠标指针悬停与实时价格坐标
        self._hover_pos = None
        self._coord_info = {}

        # 🎯 通达信同款十字查价光标与左右方向键移动
        self._crosshair_active: bool = False
        self._crosshair_idx: int = -1
        self._mouse_press_pt = None
        self._left_press_pos = None  # 👈 独立记录左键按下位置，杜绝被右键按下污染

        # 📊 成交量副图状态：'normal' (默认正常，主图74%+副图22%), 'collapsed' (手动折叠), 'expanded' (双击放大)
        self._vol_mode: str = "normal"

        # ⚡ 快捷键 R 自适应周期策略测算结果与标的代码
        self.code = ""
        self.strategy_eval_result = None
        self.auto_eval_enabled: bool = True

        # 🎯 点击收益与交易对高亮状态
        self.selected_trade_id: Optional[int] = None
        self._signal_hit_boxes: List[Dict[str, Any]] = []

        self.setMinimumSize(320, 180)
        cur_theme = SBC_THEMES.get(self.theme_mode, SBC_THEMES["pitch_dark"])
        self.setStyleSheet(f"background-color: {cur_theme['bg_color'].name()};")
        self.setMouseTracking(True)
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)

        # ⚡ [NEW] 集合竞价小关闭按钮 (浮动停靠在竞价面板左上角，支持 Alt+点击 全局联动关闭)
        try:
            from PyQt6.QtWidgets import QToolButton
            self.btn_close_auction = QToolButton(self)
            self.btn_close_auction.setText("✕")
            self.btn_close_auction.setFixedSize(15, 15)
            self.btn_close_auction.setCursor(Qt.CursorShape.PointingHandCursor)
            self.btn_close_auction.setToolTip("快捷键: C 键\n• 单击: 关闭集合竞价图\n• Alt+单击 / Alt+C: 联动关闭所有窗口竞价图")
            self.btn_close_auction.setStyleSheet("""
                QToolButton {
                    background-color: rgba(15, 23, 42, 220);
                    color: #94a3b8;
                    border: 1px solid #475569;
                    border-radius: 7px;
                    font-size: 8pt;
                    font-weight: bold;
                    padding: 0px;
                }
                QToolButton:hover {
                    background-color: #ef4444;
                    color: #ffffff;
                    border-color: #ffffff;
                }
            """)
            self.btn_close_auction.clicked.connect(self._on_auction_close_btn_clicked)
            self.btn_close_auction.hide()
        except Exception:
            self.btn_close_auction = None

    def cycle_theme(self):
        """🎨 循环切换 3 组专业高对比主题配色并持久化 (暗夜极黑 -> 深海邃蓝 -> 雅致炭灰)"""
        from ats.ui.sbc_preferences import set_sbc_theme_mode
        modes = ["pitch_dark", "deep_navy", "pro_charcoal"]
        cur_idx = modes.index(self.theme_mode) if self.theme_mode in modes else 0
        self.theme_mode = modes[(cur_idx + 1) % len(modes)]
        set_sbc_theme_mode(self.theme_mode)
        theme = SBC_THEMES.get(self.theme_mode, SBC_THEMES["pitch_dark"])
        self.setStyleSheet(f"background-color: {theme['bg_color'].name()};")
        parent_win = self.window()
        if parent_win and hasattr(parent_win, "_update_theme_btn_style"):
            parent_win._update_theme_btn_style()
        self.update()

    def set_theme(self, mode: str):
        """🎨 设置指定主题配色并持久化"""
        from ats.ui.sbc_preferences import set_sbc_theme_mode
        if mode not in SBC_THEMES:
            mode = "pitch_dark"
        self.theme_mode = mode
        set_sbc_theme_mode(self.theme_mode)
        theme = SBC_THEMES.get(self.theme_mode, SBC_THEMES["pitch_dark"])
        self.setStyleSheet(f"background-color: {theme['bg_color'].name()};")
        parent_win = self.window()
        if parent_win and hasattr(parent_win, "_update_theme_btn_style"):
            parent_win._update_theme_btn_style()
        self.update()

    def toggle_boll(self):
        """📈 开关 K 线通达信标准 BOLL 布林带 (20, 2) 并持久化"""
        from ats.ui.sbc_preferences import set_sbc_show_boll
        self.show_boll = not getattr(self, "show_boll", True)
        set_sbc_show_boll(self.show_boll)
        parent_win = self.window()
        if parent_win and hasattr(parent_win, "_update_boll_btn_style"):
            parent_win._update_boll_btn_style()
        self.update()

    def get_tdx_align_config(self) -> Dict[str, Any]:
        """获取当前画布的对齐 TDX 配置副本。"""
        return normalize_tdx_align_config({
            "enabled": getattr(self, "tdx_align_enabled", True),
            "lines": dict(getattr(self, "tdx_align_lines", {})),
            "show_trend": getattr(self, "tdx_align_show_trend", True),
        })

    def apply_tdx_align_config(self, cfg: Dict[str, Any], persist: bool = True) -> Dict[str, Any]:
        """应用对齐 TDX 配置并立即刷新静态图层缓存。"""
        norm = normalize_tdx_align_config(cfg)
        self.tdx_align_enabled = norm["enabled"]
        self.tdx_align_lines = dict(norm["lines"])
        self.tdx_align_show_trend = norm["show_trend"]
        if persist:
            from ats.ui.sbc_preferences import set_sbc_tdx_align_config
            set_sbc_tdx_align_config(norm)
        self._static_layer_token = None
        if self.tdx_align_enabled and getattr(self, "code", ""):
            self.ensure_tdx_daily_pv_history(self.code)
        parent_win = self.window()
        if parent_win and hasattr(parent_win, "_update_tdx_align_btn_style"):
            parent_win._update_tdx_align_btn_style()
        self.update()
        return norm

    def toggle_tdx_align(self):
        """切换对齐 TDX 总开关并持久化。"""
        cfg = self.get_tdx_align_config()
        cfg["enabled"] = not cfg["enabled"]
        self.apply_tdx_align_config(cfg, persist=True)

    def toggle_tdx_align_line(self, key: str):
        """逐条切换 H/3V/5V/10V/20V 显示开关并持久化。"""
        if key not in TDX_ALIGN_LINE_KEYS:
            return
        cfg = self.get_tdx_align_config()
        cfg["lines"][key] = not cfg["lines"].get(key, True)
        self.apply_tdx_align_config(cfg, persist=True)

    def toggle_tdx_align_trend(self):
        """切换趋势线（连续曲线 + 末端斜率延展）显示开关并持久化。"""
        cfg = self.get_tdx_align_config()
        cfg["show_trend"] = not cfg["show_trend"]
        self.apply_tdx_align_config(cfg, persist=True)

    def _on_tdx_pv_data_received(self, code: str, pv_hist: object):
        """后台线程拉取日线历史量额完成后，在 UI 线程安全挂载并刷新。"""
        c_clean = str(code or "").zfill(6)
        self._tdx_pv_fetching_codes.discard(c_clean)
        if pv_hist:
            self._tdx_pv_retry_after.pop(c_clean, None)
            if c_clean == str(getattr(self, "code", "")).zfill(6):
                self.tdx_daily_pv_history = tuple(pv_hist)
                self._tdx_pv_code = c_clean
                self._tdx_align_cache = None
                self._static_layer_token = None
                self.update()
        else:
            self._tdx_pv_retry_after[c_clean] = time.monotonic() + 30.0

    def ensure_tdx_daily_pv_history(self, code: str):
        """零主线程阻塞地准备历史日线 PV 基准（优先内存缓存，缺失时后台线程拉取）。"""
        c_clean = str(code or "").zfill(6)
        if not c_clean or c_clean == "000000":
            return
        if self._tdx_pv_code == c_clean and self.tdx_daily_pv_history:
            return
        try:
            from ats.tdx_realtime_fetcher import TDXRealtimeFetcher
            fetcher = TDXRealtimeFetcher._instance
            is_idx = normalize_tdx_target(c_clean)[0]
            if fetcher is not None:
                df_day = fetcher.get_cached_kline_bars(c_clean, category="day", min_count=20)
                if df_day is not None and not df_day.empty:
                    pv_hist = extract_daily_pv_history(df_day, is_index=is_idx)
                    if pv_hist:
                        self.tdx_daily_pv_history = pv_hist
                        self._tdx_pv_code = c_clean
                        self._tdx_align_cache = None
                        self._static_layer_token = None
                        return
            if os.environ.get("PYTEST_CURRENT_TEST"):
                return
            if c_clean in self._tdx_pv_fetching_codes or time.monotonic() < self._tdx_pv_retry_after.get(c_clean, 0.0):
                return
            self._tdx_pv_fetching_codes.add(c_clean)

            def _async_fetch_pv():
                pv_res = ()
                try:
                    bg_fetcher = fetcher or TDXRealtimeFetcher.get_instance()
                    d_df = bg_fetcher.fetch_kline_bars(c_clean, category="day", count=45)
                    pv_res = extract_daily_pv_history(d_df, is_index=is_idx)
                except Exception as exc:
                    logger.debug(f"[对齐TDX] 后台拉取 {c_clean} 日线基准异常: {exc}")
                finally:
                    try:
                        self._tdx_pv_data_ready.emit(c_clean, pv_res)
                    except RuntimeError:
                        pass

            threading.Thread(target=_async_fetch_pv, daemon=True).start()
        except Exception as exc:
            logger.debug(f"[对齐TDX] ensure_tdx_daily_pv_history 异常: {exc}")

    def _get_tdx_align_overlay(self):
        """按 (_data_revision, period_mode, code, tdx_daily_pv_history) 缓存计算对齐 TDX 叠加数据。"""
        if not getattr(self, "tdx_align_enabled", True):
            return None
        df = getattr(self, "df_intraday", None)
        if df is None or df.empty:
            return None
        p_mode = str(getattr(self, "period_mode", "1m")).lower().strip()
        c_clean = str(getattr(self, "code", "") or "").zfill(6)
        pv_hist = self.tdx_daily_pv_history if getattr(self, "_tdx_pv_code", "") == c_clean else ()
        cache_key = (getattr(self, "_data_revision", 0), p_mode, c_clean, pv_hist)
        cached = getattr(self, "_tdx_align_cache", None)
        if cached is not None and cached[0] == cache_key:
            return cached[1]
        is_idx = normalize_tdx_target(c_clean)[0] if c_clean and c_clean != "000000" else False
        if p_mode in ("5m", "15m", "30m", "60m", "day", "2d", "2k", "3k", "week", "month"):
            overlay = compute_tdx_align_kline(df, period_mode=p_mode, daily_pv_history=pv_hist, is_index=is_idx)
        else:
            overlay = compute_tdx_align_intraday(df, daily_pv_history=pv_hist, is_index=is_idx)
        self._tdx_align_cache = (cache_key, overlay)
        return overlay

    def _draw_tdx_align_readout(
        self,
        painter: QPainter,
        margin_left: int,
        margin_top: int,
        chart_h: int,
        overlay,
        p_dec: int = 2,
    ):
        """在主图左上角绘制多日VWAP/对齐TDX竖排数值面板（H / 3V / 5V / 10V / 20V），内置显式开/关按钮。"""
        self._tdx_readout_toggle_rect = None
        p_mode = str(getattr(self, "period_mode", "1m")).lower().strip()
        is_kline = p_mode in ("5m", "15m", "30m", "60m", "day", "2d", "2k", "3k", "week", "month")
        has_amp_hud = bool(getattr(self, "show_info_hud", True) and (getattr(self, "amplitude_info", None) or {}).get("days"))
        if is_kline:
            ch_h = getattr(self, "_channel_box_h", 0) if getattr(self, "show_info_hud", True) else 0
            if has_amp_hud:
                box_y = int(margin_top + 3 + ch_h + 4 + 48)
            elif ch_h > 0:
                box_y = int(margin_top + 3 + ch_h + 6)
            else:
                box_y = int(margin_top + 6)
        else:
            box_y = int(margin_top + (54 if has_amp_hud else 18))

        box_x = int(margin_left + 4)

        if not getattr(self, "tdx_align_enabled", True):
            if box_y + 18 > margin_top + chart_h - 4:
                return
            chip_txt = "VWAP 关 · 点开"
            painter.save()
            painter.setFont(QFont("Microsoft YaHei", 7, QFont.Weight.Bold))
            fm_c = painter.fontMetrics()
            chip_w = fm_c.horizontalAdvance(chip_txt) + 12
            chip_h = 17
            painter.setPen(QPen(QColor("#334155"), 1))
            painter.setBrush(QBrush(QColor(15, 23, 42, 185)))
            painter.drawRoundedRect(box_x, box_y, chip_w, chip_h, 3, 3)
            painter.setPen(QPen(QColor("#94A3B8")))
            painter.drawText(box_x + 6, box_y + 12, chip_txt)
            painter.restore()
            self._tdx_readout_toggle_rect = QRect(box_x, box_y, chip_w, chip_h)
            return

        if overlay is None:
            return
        lines_cfg = getattr(self, "tdx_align_lines", {}) or {}
        show_trend = bool(getattr(self, "tdx_align_show_trend", True))
        rows = []
        for key in TDX_ALIGN_LINE_KEYS:
            if not lines_cfg.get(key, True):
                continue
            val = float(overlay.latest_values.get(key, 0.0) or 0.0)
            if val <= 0.0 or not np.isfinite(val):
                continue
            arrow = f" {overlay.slopes.get(key, '')}" if (show_trend and key != "H" and overlay.slopes.get(key)) else ""
            rows.append((key, f"{key}:{val:.{p_dec}f}{arrow}", QColor(TDX_ALIGN_COLORS[key])))
        if not rows:
            return

        line_h = 14
        header_h = 14
        box_h = header_h + len(rows) * line_h + 4
        if box_y + box_h > margin_top + chart_h - 4:
            return

        font = QFont("Consolas", 8, QFont.Weight.Bold)
        painter.setFont(font)
        fm = painter.fontMetrics()
        max_w = max(fm.horizontalAdvance(txt) for _, txt, _ in rows)
        hdr_font = QFont("Microsoft YaHei", 7, QFont.Weight.Bold)
        painter.setFont(hdr_font)
        hdr_w = painter.fontMetrics().horizontalAdvance("多日VWAP") + 24
        box_w = max(max_w + 12, hdr_w)

        painter.save()
        painter.setPen(QPen(QColor("#253248"), 1))
        painter.setBrush(QBrush(QColor(10, 15, 26, 190)))
        painter.drawRoundedRect(box_x, box_y, box_w, box_h, 3, 3)

        # 顶栏标题与显式关闭按钮 [×]
        painter.setFont(hdr_font)
        painter.setPen(QPen(QColor("#94A3B8")))
        painter.drawText(box_x + 6, box_y + 11, "多日VWAP")
        close_size = 12
        close_x = box_x + box_w - close_size - 3
        close_y = box_y + 2
        painter.setPen(QPen(QColor("#475569"), 1))
        painter.setBrush(QBrush(QColor(30, 41, 59, 210)))
        painter.drawRoundedRect(close_x, close_y, close_size, close_size, 2, 2)
        painter.setPen(QPen(QColor("#CBD5E1")))
        painter.setFont(QFont("Consolas", 8, QFont.Weight.Bold))
        painter.drawText(QRect(close_x, close_y - 1, close_size, close_size), Qt.AlignmentFlag.AlignCenter, "×")
        self._tdx_readout_toggle_rect = QRect(close_x - 3, close_y - 2, close_size + 6, close_size + 6)

        # 细分隔线
        painter.setPen(QPen(QColor("#1E293B"), 1))
        painter.drawLine(box_x + 4, box_y + header_h, box_x + box_w - 4, box_y + header_h)

        painter.setFont(font)
        for idx_r, (_k, txt, col) in enumerate(rows):
            painter.setPen(QPen(col))
            painter.drawText(box_x + 6, box_y + header_h + 12 + idx_r * line_h, txt)
        painter.restore()

    def _draw_tdx_align_intraday(
        self,
        painter: QPainter,
        margin_left: int,
        margin_top: int,
        chart_w: int,
        active_chart_w: int,
        main_h: int,
        min_p: float,
        max_p: float,
        time_to_x,
        price_to_y,
        pixel_columns,
        start_i: int,
        end_i: int,
        overlay,
    ):
        """在分时/多日分时裁切区内绘制对齐 TDX 曲线、趋势延展线及 H 最高价线。"""
        if overlay is None:
            return
        lines_cfg = getattr(self, "tdx_align_lines", {}) or {}
        show_trend = bool(getattr(self, "tdx_align_show_trend", True))
        right_pad_px = max(0, chart_w - active_chart_w)

        painter.save()
        painter.setBrush(Qt.BrushStyle.NoBrush)
        try:
            if show_trend:
                # 1. 按 20V -> 10V -> 5V -> 3V 层次绘制连续滚动均价趋势曲线
                for key in ("20V", "10V", "5V", "3V"):
                    if not lines_cfg.get(key, True):
                        continue
                    full_arr = overlay.curves.get(key)
                    if full_arr is None or len(full_arr) == 0:
                        continue
                    vis_arr = np.asarray(full_arr[start_i:end_i + 1], dtype=float)
                    n_vis = len(vis_arr)
                    if n_vis < 2:
                        continue
                    col = QColor(TDX_ALIGN_COLORS[key])
                    width = float(TDX_ALIGN_WIDTHS.get(key, 1.5))
                    if len(pixel_columns) == n_vis and np.isfinite(vis_arr).all():
                        idxs = _pixel_extreme_indices(vis_arr, pixel_columns)
                    else:
                        idxs = np.arange(n_vis)
                    path = QPainterPath()
                    started = False
                    last_x = None
                    last_y = None
                    last_i = -1
                    for i in idxs:
                        v = float(vis_arr[i])
                        if not np.isfinite(v) or v <= 0.001:
                            started = False
                            continue
                        px_x = time_to_x(int(i))
                        px_y = price_to_y(v)
                        if not started:
                            path.moveTo(px_x, px_y)
                            started = True
                        else:
                            path.lineTo(px_x, px_y)
                        last_x, last_y, last_i = px_x, px_y, int(i)
                    if started:
                        painter.setPen(QPen(col, width, Qt.PenStyle.SolidLine))
                        painter.setBrush(Qt.BrushStyle.NoBrush)
                        painter.drawPath(path)

                        # 末端短虚线趋势斜率延展
                        slp = float(overlay.slope_per_bar.get(key, 0.0) or 0.0)
                        ext_px = min(max(0, right_pad_px - 4), 22)
                        if last_x is not None and last_y is not None and ext_px >= 6 and last_i >= 0 and np.isfinite(slp):
                            last_val = float(vis_arr[last_i])
                            bar_px = active_chart_w / max(1.0, float(n_vis - 1))
                            proj_bars = ext_px / max(0.5, bar_px)
                            raw_target = last_val + slp * proj_bars
                            max_delta = (max_p - min_p) * 0.12
                            clamped_target = max(last_val - max_delta, min(last_val + max_delta, raw_target))
                            end_y = max(margin_top + 2, min(margin_top + main_h - 2, price_to_y(clamped_target)))
                            ext_col = QColor(col.red(), col.green(), col.blue(), 190)
                            painter.setPen(QPen(ext_col, 1.2, Qt.PenStyle.DashLine))
                            painter.drawLine(int(last_x), int(last_y), int(min(margin_left + chart_w - 1, last_x + ext_px)), int(end_y))
            else:
                # 仅水平参考线模式
                for key in ("20V", "10V", "5V", "3V"):
                    if not lines_cfg.get(key, True):
                        continue
                    val = float(overlay.latest_values.get(key, 0.0) or 0.0)
                    if val <= 0.001 or not (min_p <= val <= max_p):
                        continue
                    col = QColor(TDX_ALIGN_COLORS[key])
                    yy = price_to_y(val)
                    painter.setPen(QPen(col, 1.2, Qt.PenStyle.DotLine))
                    painter.drawLine(int(margin_left), int(yy), int(margin_left + chart_w), int(yy))

            # H（当日最高价）参考线
            if lines_cfg.get("H", True):
                h_val = float(overlay.today_high or 0.0)
                if h_val > 0.001 and min_p <= h_val <= max_p:
                    hy = price_to_y(h_val)
                    h_col = QColor(TDX_ALIGN_COLORS["H"])
                    local_start = max(0, int(overlay.latest_day_start_idx) - int(start_i))
                    hx_start = int(time_to_x(local_start)) if local_start < max(1, end_i - start_i + 1) else int(margin_left)
                    if hx_start > margin_left:
                        guide_col = QColor(h_col.red(), h_col.green(), h_col.blue(), 75)
                        painter.setPen(QPen(guide_col, 1.0, Qt.PenStyle.DotLine))
                        painter.drawLine(int(margin_left), int(hy), hx_start, int(hy))
                    painter.setPen(QPen(h_col, float(TDX_ALIGN_WIDTHS["H"]), Qt.PenStyle.DashLine))
                    painter.drawLine(hx_start, int(hy), int(margin_left + chart_w), int(hy))
        finally:
            painter.restore()

    def _draw_tdx_align_kline(
        self,
        painter: QPainter,
        margin_left: int,
        margin_top: int,
        chart_w: int,
        main_h: int,
        min_p: float,
        max_p: float,
        k_to_x,
        k_to_y,
        start_i: int,
        end_i: int,
        overlay,
        right_axis_labels: list,
        k_dec: int = 2,
    ):
        """在 K 线裁切区外完成对齐 TDX 曲线/水平线及右侧标签挂载。"""
        if overlay is None:
            return
        lines_cfg = getattr(self, "tdx_align_lines", {}) or {}
        show_trend = bool(getattr(self, "tdx_align_show_trend", True))
        n_vis = max(0, end_i - start_i + 1)
        if n_vis <= 0:
            return

        painter.save()
        painter.setClipRect(int(margin_left), int(margin_top), int(chart_w), int(main_h))
        painter.setBrush(Qt.BrushStyle.NoBrush)
        if show_trend:
            for key in ("20V", "10V", "5V", "3V"):
                if not lines_cfg.get(key, True):
                    continue
                full_arr = overlay.curves.get(key)
                if full_arr is None or len(full_arr) == 0:
                    continue
                vis_arr = np.asarray(full_arr[start_i:end_i + 1], dtype=float)
                if len(vis_arr) < 2:
                    continue
                col = QColor(TDX_ALIGN_COLORS[key])
                path = QPainterPath()
                started = False
                for i, v in enumerate(vis_arr):
                    if not np.isfinite(v) or v <= 0.001:
                        started = False
                        continue
                    px_x = k_to_x(i)
                    px_y = k_to_y(float(v))
                    if not started:
                        path.moveTo(px_x, px_y)
                        started = True
                    else:
                        path.lineTo(px_x, px_y)
                if started:
                    painter.setPen(QPen(col, float(TDX_ALIGN_WIDTHS.get(key, 1.4)), Qt.PenStyle.SolidLine))
                    painter.drawPath(path)
        else:
            for key in ("20V", "10V", "5V", "3V"):
                if not lines_cfg.get(key, True):
                    continue
                val = float(overlay.latest_values.get(key, 0.0) or 0.0)
                if val <= 0.001 or not (min_p <= val <= max_p):
                    continue
                yy = k_to_y(val)
                painter.setPen(QPen(QColor(TDX_ALIGN_COLORS[key]), 1.2, Qt.PenStyle.DotLine))
                painter.drawLine(int(margin_left), int(yy), int(margin_left + chart_w), int(yy))

        if lines_cfg.get("H", True):
            h_val = float(overlay.today_high or 0.0)
            if h_val > 0.001 and min_p <= h_val <= max_p:
                hy = k_to_y(h_val)
                painter.setPen(QPen(QColor(TDX_ALIGN_COLORS["H"]), 1.1, Qt.PenStyle.DashLine))
                painter.drawLine(int(margin_left + chart_w * 0.35), int(hy), int(margin_left + chart_w), int(hy))
        painter.restore()

        for key in TDX_ALIGN_LINE_KEYS:
            if not lines_cfg.get(key, True):
                continue
            val = float(overlay.latest_values.get(key, 0.0) or 0.0)
            if val > 0.001 and min_p <= val <= max_p:
                right_axis_labels.append((
                    k_to_y(val),
                    f"{key}:{val:.{k_dec}f}",
                    QColor(TDX_ALIGN_COLORS[key]),
                    QFont("Consolas", 7, QFont.Weight.Bold),
                ))

    def _extract_intraday_bar_volumes(self, df_view: pd.DataFrame) -> np.ndarray:
        """
        【📊 分时图成交量副图 (VOL) 独立 Bar 增量提取与拆分算法】
        彻底告别单调递增全量累计斜坡，精准还原每分钟真实量能脉冲与放量/缩量形态 (对齐 5M K线成交量)：
        1. 优先读取底层原始当分钟量 'bar_vol' / 'bar_volume' / 'tick_vol'；
        2. 若仅存在累计量 'vol' / 'volume'，执行向量化智能差分拆分 (np.diff)，
           自动适配多日分时跨日连续累加与首根换日点，负值置 0；
        3. 统一规范化为“手” (1手=100股)，提供最专业纯正的看盘体验。
        """
        if df_view is None or df_view.empty:
            return np.array([], dtype=float)

        # 0. 优先复用前置预计算完成的常驻列 (_bar_vol_computed)
        if "_bar_vol_computed" in df_view.columns:
            arr_computed = df_view["_bar_vol_computed"].to_numpy(dtype=float)
            if len(arr_computed) > 0:
                return np.maximum(0.0, arr_computed)

        # 1. 优先使用明细独立 Bar 成交量 (bar_vol / bar_volume / tick_vol)
        for col in ("bar_vol", "bar_volume", "tick_vol", "minute_vol"):
            if col in df_view.columns:
                arr = df_view[col].fillna(0.0).astype(float).values
                if len(arr) > 0 and np.nanmax(arr) > 0:
                    median_val = np.nanmedian(arr[arr > 0]) if np.any(arr > 0) else 0.0
                    if median_val >= 100 or np.nanmax(arr) >= 5000:
                        return np.maximum(0.0, arr / 100.0)
                    return np.maximum(0.0, arr)

        # 2. 备用：对现有 'volume' / 'vol' 进行差分拆分 (支持按交易日分组差分)
        vol_col = None
        for col in ("volume", "vol"):
            if col in df_view.columns:
                vol_col = col
                break

        if vol_col is None:
            return np.array([], dtype=float)

        # 若存在 date 列，按交易日切片独立差分，彻底防止跨日大底数撑爆副图
        if "date" in df_view.columns:
            diff_list = []
            for _, grp in df_view.groupby("date", sort=False):
                g_vols = grp[vol_col].fillna(0.0).astype(float).values
                gn = len(g_vols)
                if gn == 0:
                    continue
                # 若已有较多下降点，说明原本就是独立增量
                if gn >= 5 and np.sum(np.diff(g_vols) < 0) > gn * 0.15:
                    diff_list.extend(np.maximum(0.0, g_vols).tolist())
                    continue
                g_diff = np.zeros(gn, dtype=float)
                g_diff[0] = max(0.0, g_vols[0])
                if gn > 1:
                    d = np.maximum(0.0, np.diff(g_vols))
                    g_diff[1:] = d
                    # 若首根量异常大于第2根 50 倍以上，说明首根包含了跨日累计底数，安全平滑修正
                    if g_diff[0] > max(1.0, g_diff[1]) * 50:
                        g_diff[0] = g_diff[1]
                diff_list.extend(g_diff.tolist())
            return np.array(diff_list, dtype=float)

        raw_vols = df_view[vol_col].fillna(0.0).astype(float).values
        n = len(raw_vols)
        if n == 0:
            return np.array([], dtype=float)
        if n >= 5 and np.sum(np.diff(raw_vols) < 0) > n * 0.15:
            return np.maximum(0.0, raw_vols)

        diff_vols = np.zeros(n, dtype=float)
        diff_vols[0] = max(0.0, raw_vols[0])
        if n > 1:
            diffs = np.maximum(0.0, np.diff(raw_vols))
            diff_vols[1:] = diffs
        return diff_vols

    def cycle_vol_mode(self, target_mode: Optional[str] = None) -> str:
        """🔄 循环切换或指定成交量副图模式：normal -> collapsed -> expanded -> normal"""
        if target_mode in ("normal", "collapsed", "expanded"):
            self._vol_mode = target_mode
        else:
            flow = {"normal": "collapsed", "collapsed": "expanded", "expanded": "normal"}
            self._vol_mode = flow.get(self._vol_mode, "normal")
        self.update()
        return self._vol_mode

    def reset_view(self):
        """🔄 重置视口至 100% 全景显示，并重新吸附到最右侧最新数据"""
        self._zoom_start_idx = 0
        self._zoom_end_idx = -1
        self._is_right_anchored = True
        self._visible_bar_count = None
        self._is_panning = False
        self._is_box_zooming = False
        self._box_zoom_origin = None
        self._box_zoom_current = None
        self.selected_trade_id = None
        self._crosshair_active = False
        self._crosshair_idx = -1
        self.setCursor(Qt.CursorShape.ArrowCursor)
        self.update()

    def _is_zoomed(self) -> bool:
        """检查当前是否处于局部放大状态"""
        if self.df_intraday is None or self.df_intraday.empty:
            return False
        total_n = len(self.df_intraday)
        if getattr(self, '_visible_bar_count', None) is not None:
            return self._visible_bar_count < total_n
        if not getattr(self, '_is_right_anchored', True):
            return True
        cur_start = max(0, self._zoom_start_idx)
        cur_end = min(total_n - 1, self._zoom_end_idx if self._zoom_end_idx >= 0 else total_n - 1)
        return (cur_start > 0 or cur_end < total_n - 1) and (cur_end - cur_start + 1 < total_n)

    def _get_visible_slice(self):
        """
        获取当前可视切片 DataFrame 以及切片起止索引
        🌟 核心原则：只要处于右侧锚定模式，最右端 end_i 永远强制等于 total_n - 1，
        新数据到达时视口自动顺延推进，最右侧最新行情与价格永远不丢失！
        """
        if self.df_intraday is None or self.df_intraday.empty:
            return pd.DataFrame(), 0, 0
        total_n = len(self.df_intraday)

        if getattr(self, '_is_right_anchored', True):
            vis_c = getattr(self, '_visible_bar_count', None)
            if vis_c is not None and vis_c < total_n:
                start_i = max(0, total_n - vis_c)
            else:
                start_i = 0
            end_i = total_n - 1
            self._zoom_start_idx = start_i
            self._zoom_end_idx = -1
            return self.df_intraday.iloc[start_i:end_i + 1], start_i, end_i

        # 历史查阅模式 (用户手动拖拽 Panning 查看历史)
        start_i = max(0, self._zoom_start_idx)
        end_i = min(total_n - 1, self._zoom_end_idx if self._zoom_end_idx >= 0 else total_n - 1)
        if start_i > end_i:
            start_i = 0
            end_i = total_n - 1
        return self.df_intraday.iloc[start_i:end_i + 1], start_i, end_i

    def _get_cached_times_all(self) -> Tuple[List[str], Dict[str, int]]:
        """【⚡ 预缓存时序索引】缓存 DataFrame Index 字符串列表与反查字典，消灭单帧数十次 astype(str) 转换"""
        if self.df_intraday is None or self.df_intraday.empty:
            return [], {}
        df_id = id(self.df_intraday)
        df_len = len(self.df_intraday)
        token = (df_id, df_len, id(self.df_intraday.index), getattr(self, "_data_revision", 0))
        if getattr(self, "_cached_times_token", None) == token:
            return self._cached_times_all, self._cached_time_to_idx
        t_all = [str(x) for x in self.df_intraday.index]
        t_map = {t: i for i, t in enumerate(t_all)}
        self._cached_times_token = token
        self._cached_times_all = t_all
        self._cached_time_to_idx = t_map
        return t_all, t_map

    def _get_cached_kline_extremes(self, highs: np.ndarray, lows: np.ndarray) -> Tuple[float, float]:
        """【⚡ 预缓存 K 线全局极值】缓存最高最低价，杜绝每帧自绘时全量提取 DataFrame 数组"""
        if self.df_intraday is None or self.df_intraday.empty:
            fh = float(np.max(highs)) if len(highs) > 0 else 0.0
            fl = float(np.min(lows)) if len(lows) > 0 else 0.0
            return fh, fl
        df_id = id(self.df_intraday)
        df_len = len(self.df_intraday)
        token = (df_id, df_len, getattr(self, "_data_revision", 0))
        if getattr(self, "_cached_kline_extremes_token", None) == token:
            return self._cached_kline_extremes_val
        all_highs = self.df_intraday['high'].astype(float).values if 'high' in self.df_intraday.columns else highs
        all_lows = self.df_intraday['low'].astype(float).values if 'low' in self.df_intraday.columns else lows
        fh = float(np.max(all_highs)) if len(all_highs) > 0 else 0.0
        fl = float(np.min(all_lows)) if len(all_lows) > 0 else 0.0
        self._cached_kline_extremes_token = token
        self._cached_kline_extremes_val = (fh, fl)
        return fh, fl

    def _map_signal_to_visible_index(
        self,
        sig: Dict[str, Any],
        df_view: pd.DataFrame,
        start_i: int,
        end_i: int
    ) -> Optional[int]:
        """
        【🎯 买卖信号在当前放大/平移视口切片内的精确局部索引映射算法】
        彻底根除放大查看时出现买卖信号错位、跨日扎堆重叠、幽灵垂直堆叠的 Bug：
        1. 严格视口边界检查 (Strict Viewport Boundary Clipping)：
           若信号发生在当前可视切片 [start_i, end_i] 之外，直接返回 None，绝不在屏幕上绘制！
        2. 原生 bar_idx 全局绝对索引精准匹配：
           若信号携带 'bar_idx'，直接与 [start_i, end_i] 进行边界裁决；
        3. 全量数据时序反查唯一 global_idx (已升级为 O(1) 字典预索引哈希命中)；
        4. 严禁使用模糊的 'times_5'（后5位HH:MM）跨日乱投射，杜绝历史多日买卖点错误投影到放大当日。
        """
        if self.df_intraday is None or self.df_intraday.empty or df_view.empty:
            return None

        total_n = len(self.df_intraday)

        # 1. 优先使用原生绝对全局索引 bar_idx
        b_idx = sig.get("bar_idx") if isinstance(sig, dict) else getattr(sig, "bar_idx", None)
        if b_idx is not None:
            try:
                g_idx = int(b_idx)
                if 0 <= g_idx < total_n:
                    if start_i <= g_idx <= end_i:
                        return g_idx - start_i
                    else:
                        return None  # 严格视口裁剪：在放大视野之外，不绘制
            except (ValueError, TypeError):
                pass

        # 2. 从全量时间序列中反查绝对唯一时间 (O(1) 预索引加速)
        sig_t = str(sig.get("timestamp", sig.get("time", "")) if isinstance(sig, dict) else getattr(sig, "timestamp", getattr(sig, "time", ""))).strip()
        sig_d = str(sig.get("date", "") if isinstance(sig, dict) else getattr(sig, "date", "")).strip()

        times_all, time_to_idx = self._get_cached_times_all()

        # 2.1 完整时间戳精确匹配 (O(1) 命中)
        if sig_t in time_to_idx:
            g_idx = time_to_idx[sig_t]
            if start_i <= g_idx <= end_i:
                return g_idx - start_i
            return None

        # 2.2 结合 date 和 time 进行多日时序精确反查
        if sig_d:
            sig_hm = sig_t.split()[-1][:5] if " " in sig_t else (sig_t[:5] if len(sig_t) >= 5 else sig_t)
            sig_d_short = sig_d[-5:] if len(sig_d) >= 5 else sig_d
            for i, t in enumerate(times_all):
                # 必须同时命中日期与分时时间
                if (sig_d in t or sig_d_short in t) and sig_hm in t:
                    if start_i <= i <= end_i:
                        return i - start_i
                    return None

        # 2.3 若在当前局部视图 df_view 索引中能直接找到完整 sig_t
        if sig_t in time_to_idx:
            g_idx = time_to_idx[sig_t]
            if start_i <= g_idx <= end_i:
                return g_idx - start_i

        # 2.4 如果经过严格时序匹配，该信号根本不属于当前可视范围，坚决不绘制
        return None

    def keyPressEvent(self, event):
        """
        ⚡ 键盘快捷键响应：
        - 按下 R / r 键：自适应当前视图周期运行策略测算并在图上标记买卖介入点
        - 按下 F / f 键：触发全系统与通达信外部行情联动
        - 按下 Left / Up / PageUp / Backtab：向前环形轮转切换周期
        - 按下 Right / Down / PageDown / Tab：向后环形轮转切换周期
        - 按下 1~9 键：直接精准切换对应周期 (1:1日分时 2:2日 3:3日 4:5分 5:30分 6:60分 7:日K 8:周K 9:月K)
        - 按下 0 键：重置缩放回 100% 全景
        - 按下 Esc 键：关闭 SBC 窗口
        """
        key = event.key()
        parent_win = self.window()
        if key == Qt.Key.Key_R:
            self.run_adaptive_strategy_eval()
            event.accept()
            return
        elif key == Qt.Key.Key_B and not (event.modifiers() & (Qt.KeyboardModifier.ControlModifier | Qt.KeyboardModifier.AltModifier)):
            from ats.ui.styles import is_editing_text
            if not is_editing_text(self):
                self.toggle_boll()
                event.accept()
                return
        elif key == Qt.Key.Key_T and not (event.modifiers() & (Qt.KeyboardModifier.ControlModifier | Qt.KeyboardModifier.AltModifier)):
            from ats.ui.styles import is_editing_text
            if not is_editing_text(self):
                self.cycle_theme()
                event.accept()
                return
        elif key == Qt.Key.Key_T and (event.modifiers() & Qt.KeyboardModifier.AltModifier):
            from ats.ui.styles import is_editing_text
            if not is_editing_text(self):
                if parent_win and hasattr(parent_win, '_toggle_stay_on_top'):
                    parent_win._toggle_stay_on_top()
                    event.accept()
                    return
                elif parent_win and hasattr(parent_win, 'chk_on_top'):
                    parent_win.chk_on_top.toggle()
                    event.accept()
                    return
        elif key == Qt.Key.Key_F and not (event.modifiers() & (Qt.KeyboardModifier.ControlModifier | Qt.KeyboardModifier.AltModifier)):
            from ats.ui.styles import is_editing_text
            if not is_editing_text(self):
                if parent_win and hasattr(parent_win, '_trigger_linkage'):
                    parent_win._trigger_linkage()
                event.accept()
                return
        elif key == Qt.Key.Key_Q:
            if parent_win and hasattr(parent_win, '_on_rearrange_windows_clicked'):
                parent_win._on_rearrange_windows_clicked()
            event.accept()
            return
        elif key == Qt.Key.Key_G and not (event.modifiers() & (Qt.KeyboardModifier.ControlModifier | Qt.KeyboardModifier.AltModifier)):
            from ats.ui.styles import is_editing_text
            if not is_editing_text(self):
                self.show_gap_channels = not getattr(self, 'show_gap_channels', True)
                self.update()
                event.accept()
                return
        elif key == Qt.Key.Key_I and not (event.modifiers() & (Qt.KeyboardModifier.ControlModifier | Qt.KeyboardModifier.AltModifier)):
            from ats.ui.styles import is_editing_text
            if not is_editing_text(self):
                if parent_win and hasattr(parent_win, '_on_toggle_hud_clicked'):
                    parent_win._on_toggle_hud_clicked()
                else:
                    self.show_info_hud = not getattr(self, 'show_info_hud', True)
                    self._static_layer_token = None
                    self.update()
                event.accept()
                return
        elif key == Qt.Key.Key_W and not (event.modifiers() & Qt.KeyboardModifier.ControlModifier):
            from ats.ui.styles import is_editing_text
            if not is_editing_text(self):
                if is_alt_modifier_active(event):
                    cfg = self.get_tdx_align_config()
                    cfg["enabled"] = not cfg["enabled"]
                    sync_all_open_sbc_tdx_align(cfg, trigger_dlg=parent_win if isinstance(parent_win, SBCIntradayChartDialog) else None)
                else:
                    self.toggle_tdx_align()
                event.accept()
                return
        elif key == Qt.Key.Key_Up:
            is_alt = is_alt_modifier_active(event)
            if is_alt:
                parent_win = self.window()
                sync_all_open_sbc_zoom(in_=True, trigger_dlg=parent_win if isinstance(parent_win, SBCIntradayChartDialog) else None)
            else:
                self.zoom_in()
            event.accept()
            return
        elif key == Qt.Key.Key_Down:
            is_alt = is_alt_modifier_active(event)
            if is_alt:
                parent_win = self.window()
                sync_all_open_sbc_zoom(in_=False, trigger_dlg=parent_win if isinstance(parent_win, SBCIntradayChartDialog) else None)
            else:
                self.zoom_out()
            event.accept()
            return
        elif key == Qt.Key.Key_Left:
            self.move_crosshair(-1)
            event.accept()
            return
        elif key == Qt.Key.Key_Right:
            self.move_crosshair(1)
            event.accept()
            return
        elif key in (Qt.Key.Key_PageUp, Qt.Key.Key_Backtab):
            if parent_win and hasattr(parent_win, 'rotate_period'):
                parent_win.rotate_period(-1)
            event.accept()
            return
        elif key in (Qt.Key.Key_PageDown, Qt.Key.Key_Tab):
            if parent_win and hasattr(parent_win, 'rotate_period'):
                parent_win.rotate_period(1)
            event.accept()
            return
        elif Qt.Key.Key_1 <= key <= Qt.Key.Key_9:
            idx = key - Qt.Key.Key_1
            if parent_win and hasattr(parent_win, 'switch_period_by_index'):
                parent_win.switch_period_by_index(idx)
            event.accept()
            return
        elif key in (Qt.Key.Key_BracketRight, Qt.Key.Key_Space):
            self.cycle_selected_trade(1)
            event.accept()
            return
        elif key == Qt.Key.Key_BracketLeft:
            self.cycle_selected_trade(-1)
            event.accept()
            return
        elif key == Qt.Key.Key_0:
            self.reset_view()
            event.accept()
            return
        elif key == Qt.Key.Key_C and (event.modifiers() & Qt.KeyboardModifier.ControlModifier):
            # 🛡️ SBC 走势图画布自动屏蔽 Ctrl+C 触发，绝不冒泡到外部或控制台
            event.accept()
            return
        elif key == Qt.Key.Key_Escape:
            # 🎯 优先退出十字查价线锁定状态 (对齐通达信手感，不误关窗口)
            if getattr(self, '_crosshair_active', False):
                self._crosshair_active = False
                self.update()
                event.accept()
                return
            # 🛡️ 操盘手明确指示：拦截 TK 鼠标双击右键点击派生触发的 Esc 信号，绝不误关闭 SBC 窗口！
            parent_win = self.window()
            now = time.time()
            lock_until = max(
                getattr(self, '_esc_mouse_lock_until', 0.0),
                getattr(parent_win, '_esc_mouse_lock_until', 0.0) if parent_win else 0.0
            )
            if (now < lock_until) or (QApplication.mouseButtons() != Qt.MouseButton.NoButton):
                logger.info("🛡️ [SBC拦截] 检测到由鼠标双击/右键点击派生触发的 Esc，已直接拦截消费，保持窗口开启！")
                event.accept()
                return

            # 💡 ats_sbc_close 开关控制：默认开启(True)，按 Esc 直接关闭窗口；关闭时维持原样(仅清除高亮与复位)
            if _is_ats_sbc_close_enabled():
                w = self.window()
                if w:
                    w.close()
                event.accept()
                return
            if hasattr(self, 'selected_trade_id') and self.selected_trade_id is not None:
                self.selected_trade_id = None
                self.update()
            event.accept()
            return
        super().keyPressEvent(event)

    def move_crosshair(self, step: int = 1):
        """⚡ 对齐通达信：左右方向键移动十字查价线查看当时情况数据，支持跨屏自动平移"""
        if self.df_intraday is None or self.df_intraday.empty:
            return
        df_view, cur_s, cur_e = self._get_visible_slice()
        vis_n = len(df_view)
        if vis_n <= 0:
            return
        total_n = len(self.df_intraday)

        if not getattr(self, '_crosshair_active', False) or self._crosshair_idx < 0:
            self._crosshair_active = True
            # 若之前鼠标有 hover 点且有效，则从该点起步；否则默认定位于当前可视区最后/最新一根
            if self._coord_info.get("ready") and self._hover_pos:
                hx = self._hover_pos.x()
                ml = self._coord_info["margin_left"]
                cw = self._coord_info["chart_w"]
                times = self._coord_info.get("times", [])
                b_step = self._coord_info.get("bar_step")
                if b_step and b_step > 0:
                    self._crosshair_idx = max(0, min(vis_n - 1, int((hx - ml) / float(b_step))))
                else:
                    cw_use = float(self._coord_info.get("active_chart_w", cw))
                    self._crosshair_idx = max(0, min(vis_n - 1, int(round(((hx - ml) / cw_use) * (vis_n - 1)))))
            else:
                self._crosshair_idx = max(0, vis_n - 1)
        else:
            new_idx = self._crosshair_idx + step
            if new_idx < 0:
                # 超出可视区左边界：如果前面有历史数据，自动平移可视窗口
                if cur_s > 0:
                    span = cur_e - cur_s
                    new_s = max(0, cur_s - 1)
                    new_e = new_s + span
                    self._zoom_start_idx = new_s
                    self._zoom_end_idx = new_e
                    self._crosshair_idx = 0
                else:
                    self._crosshair_idx = 0
            elif new_idx >= vis_n:
                # 超出可视区右边界：如果后面有最新数据，自动平移可视窗口
                if cur_e < total_n - 1:
                    span = cur_e - cur_s
                    new_e = min(total_n - 1, cur_e + 1)
                    new_s = max(0, new_e - span)
                    self._zoom_start_idx = new_s
                    self._zoom_end_idx = new_e
                    self._crosshair_idx = min(vis_n - 1, new_e - new_s)
                else:
                    self._crosshair_idx = vis_n - 1
            else:
                self._crosshair_idx = new_idx

        self.update()

    def cycle_selected_trade(self, step: int = 1):
        """【💰 轮巡切换回测交易对】按快捷键 (Space 或 [ / ]) 或点击按钮切换高亮交易并展示点击收益"""
        if not self.signals:
            return
        tids = sorted(list({int(s.get("trade_id")) for s in self.signals if s.get("trade_id") is not None}))
        if not tids:
            return
        if self.selected_trade_id is None or self.selected_trade_id not in tids:
            self.selected_trade_id = tids[0] if step >= 0 else tids[-1]
        else:
            cur_idx = tids.index(self.selected_trade_id)
            next_idx = cur_idx + step
            if next_idx >= len(tids) or next_idx < 0:
                # 💡 遍历完所有交易后再次点击，自动关闭收益卡片与高亮，避免遮挡看盘
                self.selected_trade_id = None
            else:
                self.selected_trade_id = tids[next_idx]
        self.update()

    def run_adaptive_strategy_eval(self):
        """
        【自适应周期策略测算引擎 (快捷键 R 核心处理入口)】
        自动识别当前画布的周期模式 (1m/2d/3d/5m/30m/60m/day/week/month) 并执行对应策略测算与图上标记
        """
        if self.df_intraday is not None and self.df_intraday.attrs.get("source") == SBC_TIMELINE_SOURCE:
            self.strategy_eval_result = None
            return
        c_clean = "".join(filter(str.isdigit, str(self.code))).zfill(6) if self.code else "688826"
        p_mode = str(self.period_mode).lower()

        # 1. 确保数据充足：若数据为空或过短，优先读取已存在的缓存；若需补拉则异步委托，严禁阻塞 UI 线程
        if self.df_intraday is None or len(self.df_intraday) < 15:
            try:
                from ats.tdx_realtime_fetcher import TDXRealtimeFetcher
                fetcher = TDXRealtimeFetcher._instance
                cat_req = p_mode if p_mode in ("5m", "15m", "30m", "60m", "day", "2k", "3k", "week", "month") else "60m"
                df_k = fetcher.get_cached_kline_bars(c_clean, category=cat_req) if hasattr(fetcher, "get_cached_kline_bars") else None
                if df_k is not None and not df_k.empty and len(df_k) >= 15:
                    self._set_chart_snapshot(df_k, self.signals)
                else:
                    parent_win = self.window()
                    if parent_win and hasattr(parent_win, "reload_chart"):
                        QTimer.singleShot(0, lambda: parent_win.reload_chart(force_sync=False))
            except Exception as e_tdx:
                logger.debug(f"[SBC自适应测算] TDX拉取异常: {e_tdx}")

        if self.df_intraday is None or len(self.df_intraday) < 8:
            self.strategy_eval_result = {
                "is_matched": False,
                "period": p_mode,
                "reason": f"当前周期 ({p_mode}) K线数据不足 8 根，无法测算"
            }
            self.update()
            return

        # 2. K 线多周期形态测算 (5m / 15m / 30m / 60m / day / 2d / week / month)
        if p_mode in ("5m", "15m", "30m", "60m", "day", "2d", "2k", "3k", "week", "month"):
            try:
                from ats.channel_bottom_reversal_strategy import ChannelBottomReversalStrategy
                strategy = ChannelBottomReversalStrategy()
                res = strategy.evaluate(self.df_intraday)
                res["period"] = p_mode
                res["code"] = c_clean
                self.strategy_eval_result = res
                self.update()

                # 💡 [临界点日志] 仅在命中信号或首次出现时打 INFO，无命中只打 DEBUG
                cur_sig = (
                    c_clean,
                    p_mode,
                    bool(res.get('is_matched', False)),
                    round(float(res.get('score', 0.0) or 0.0), 1),
                    round(float(res.get('entry_price', 0.0) or 0.0), 2),
                    str(res.get('reason', ''))
                )
                last_sig = getattr(self, '_last_eval_log_signature', None)
                if last_sig != cur_sig:
                    self._last_eval_log_signature = cur_sig
                    is_matched = bool(res.get('is_matched', False))
                    score_val = round(float(res.get('score', 0.0) or 0.0), 1)
                    if is_matched or score_val >= 80:
                        logger.info(f"🎯 [SBC测算命中·{p_mode}] {c_clean} score={score_val} | entry={res.get('entry_price')} | {res.get('reason', '')[:60]}")
                    else:
                        logger.debug(f"[SBC测算·{p_mode}] {c_clean} 未命中(score={score_val})")
                # 相同结果静默保持，无任何日志输出
            except Exception as e_eval:
                logger.error(f"[SBC策略测算] 异常: {e_eval}")
                self.strategy_eval_result = {
                    "is_matched": False,
                    "period": p_mode,
                    "reason": f"策略测算异常: {e_eval}"
                }
                self.update()
        else:
            # 3. 日内分时周期 (1m / 2d / 3d): 运行分时 7 节点与阶梯买卖测算
            try:
                from ats.intraday_strategy_engine import IntradayStrategyEngine
                engine = IntradayStrategyEngine.get_instance()
                curr_t = str(self.df_intraday.index[-1]) if len(self.df_intraday) > 0 else "15:00:00"
                curr_p = float(self.df_intraday['close'].iloc[-1]) if 'close' in self.df_intraday.columns else (
                    float(self.df_intraday['trade'].iloc[-1]) if 'trade' in self.df_intraday.columns else self.open_price
                )
                hi_p = float(self.df_intraday['high'].max()) if 'high' in self.df_intraday.columns else curr_p
                lo_p = float(self.df_intraday['low'].min()) if 'low' in self.df_intraday.columns else curr_p

                eval_res = engine.evaluate_seven_nodes(
                    code=c_clean,
                    current_time_str=curr_t,
                    open_price=self.open_price if self.open_price > 0 else curr_p,
                    price=curr_p,
                    high_price=hi_p,
                    low_price=lo_p,
                    vwap=self.vwap if self.vwap > 0 else curr_p
                )
                self.strategy_eval_result = {
                    "is_matched": True,
                    "period": p_mode,
                    "score": eval_res.get("total_score", 0),
                    "entry_price": curr_p,
                    "stop_loss": round(lo_p * 0.985, 2),
                    "target_price_1": round(self.target_sell_min if self.target_sell_min > 0 else curr_p * 1.05, 2),
                    "target_price_2": round(self.target_sell_max if self.target_sell_max > 0 else curr_p * 1.10, 2),
                    "pattern_name": eval_res.get("pattern_name", ""),
                    "reason": f"分时7节点评分: {eval_res.get('total_score', 0)}分 ({eval_res.get('pattern_name', '')}) | {eval_res.get('guidance_text', '')}"
                }
                self.update()

                cur_node_sig = (
                    c_clean,
                    p_mode,
                    round(float(eval_res.get("total_score", 0)), 1),
                    str(eval_res.get("pattern_name", ""))
                )
                last_node_sig = getattr(self, '_last_node_log_signature', None)
                if last_node_sig != cur_node_sig:
                    self._last_node_log_signature = cur_node_sig
                    ts = round(float(eval_res.get("total_score", 0)), 1)
                    pn = eval_res.get("pattern_name", "")
                    # 只在形态强势(>=7分)或形态首次变化时才打 INFO，低分只打 DEBUG
                    if ts >= 7.0:
                        logger.info(f"🎯 [SBC分时评分] {c_clean} {ts}分 | {pn}")
                    else:
                        logger.debug(f"[SBC分时测算] {c_clean} {ts}分 | {pn}")
                # 相同结果静默保持，无任何日志输出
            except Exception as e_node:
                logger.error(f"[SBC分时测算] 异常: {e_node}")
                self.strategy_eval_result = {
                    "is_matched": False,
                    "period": p_mode,
                    "reason": f"分时测算异常: {e_node}"
                }
                self.update()

    def zoom_in(self, factor: float = 0.80):
        """🔍 放大视图 (对齐通达信 Up 键 / 滚轮上滚)：减少可视 Bar 数量，视野拉近，固定右侧最新数据不动"""
        self._zoom_step(in_=True, factor=factor, anchor_rel_x=1.0)

    def zoom_out(self, factor: float = 1.25):
        """🔍 缩小视图 (对齐通达信 Down 键 / 滚轮下滚)：增加可视 Bar 数量，视野拉远，固定右侧最新数据不动"""
        self._zoom_step(in_=False, factor=factor, anchor_rel_x=1.0)

    def _zoom_step(self, in_: bool = True, factor: float = 0.80, anchor_rel_x: Optional[float] = None):
        """
        【🎯 通达信经典缩放核心引擎】
        1. 默认及右侧锚定模式：最右侧最新 Bar 牢牢固定不动 (anchor_rel_x = 1.0)，视野向左缩放；
           放大时减少可视数量 (最少 8 根)，缩小时增加可视数量 (最大全量 total_n)；
           右侧始终保持是最新的行情数据与现价！
        2. 历史查阅模式 (用户手动向左拖动了画布)：以指定 anchor_rel_x 或悬停点为锚点进行缩放；
           若向右缩小使 end_i 触及最新端点，自动重新吸附为右侧锚定模式！
        """
        if self.df_intraday is None or self.df_intraday.empty:
            return

        total_n = len(self.df_intraday)
        if total_n < 5:
            return

        # ── 1. 右侧最新锚定模式 (默认与经典看盘手感) ──
        if getattr(self, '_is_right_anchored', True):
            vis_c = getattr(self, '_visible_bar_count', None)
            cur_count = vis_c if (vis_c is not None and vis_c < total_n) else total_n

            if in_:
                # 放大：减少可视 Bar 数量，拉近细节，最少 8 根
                f = factor if factor < 1.0 else (1.0 / factor)
                new_count = max(8, int(cur_count * f))
                if new_count >= cur_count:
                    new_count = max(8, cur_count - 2)
                self._visible_bar_count = new_count
                self._zoom_start_idx = max(0, total_n - new_count)
                self._zoom_end_idx = -1
                self._is_right_anchored = True
            else:
                # 缩小：增加可视 Bar 数量，展开宏观，最大至全景 total_n
                f = factor if factor > 1.0 else (1.0 / factor if factor > 0 else 1.25)
                new_count = min(total_n, int(cur_count * f) + 2)
                if new_count >= total_n:
                    self._visible_bar_count = None  # 恢复 100% 全景
                    self._zoom_start_idx = 0
                    self._zoom_end_idx = -1
                else:
                    self._visible_bar_count = new_count
                    self._zoom_start_idx = max(0, total_n - new_count)
                    self._zoom_end_idx = -1
                self._is_right_anchored = True

            self.update()
            return

        # ── 2. 历史查阅模式 (用户手动拖拽画布查看历史走势) ──
        cur_start = max(0, self._zoom_start_idx)
        cur_end = min(total_n - 1, self._zoom_end_idx if self._zoom_end_idx >= 0 else total_n - 1)
        cur_count = cur_end - cur_start + 1

        margin_left = self.MARGIN_LEFT
        margin_right = self.MARGIN_RIGHT
        chart_w = max(10, self.width() - margin_left - margin_right)

        if anchor_rel_x is not None:
            rel_x = max(0.0, min(1.0, float(anchor_rel_x)))
        elif getattr(self, '_hover_pos', None) is not None:
            hx = self._hover_pos.x()
            if margin_left <= hx <= (margin_left + chart_w):
                rel_x = max(0.0, min(1.0, (hx - margin_left) / float(chart_w)))
            else:
                rel_x = 0.5
        else:
            rel_x = 0.5

        if in_:
            f = factor if factor < 1.0 else (1.0 / factor)
            new_count = max(8, int(cur_count * f))
            if new_count >= cur_count:
                new_count = max(8, cur_count - 2)
            diff = cur_count - new_count
            left_diff = int(round(diff * rel_x))
            right_diff = diff - left_diff
            new_start = cur_start + left_diff
            new_end = cur_end - right_diff
        else:
            f = factor if factor > 1.0 else (1.0 / factor if factor > 0 else 1.25)
            new_count = min(total_n, int(cur_count * f) + 2)
            diff = new_count - cur_count
            left_diff = int(round(diff * rel_x))
            right_diff = diff - left_diff
            new_start = max(0, cur_start - left_diff)
            new_end = min(total_n - 1, cur_end + right_diff)

        # 边界修正
        if new_start < 0:
            new_end = min(total_n - 1, new_end - new_start)
            new_start = 0
        if new_end >= total_n - 1:
            # 重新触碰或超过最新端点：自动恢复右侧最新吸附！
            self._is_right_anchored = True
            self._visible_bar_count = new_end - new_start + 1 if (new_start > 0 or new_end < total_n - 1) else None
            self._zoom_start_idx = new_start
            self._zoom_end_idx = -1
        else:
            self._zoom_start_idx = new_start
            self._zoom_end_idx = new_end

        self.update()

    def _on_amplitude_data_received(self, code: str, df_day):
        """只在主线程消费补拉结果，失败后冷却，过时标的只释放在途守卫。"""
        self._amplitude_fetching_codes.discard(code)
        if df_day is None or df_day.empty or len(df_day) < 2:
            self._amplitude_retry_after[code] = time.monotonic() + 10.0
            return
        self._amplitude_retry_after.pop(code, None)
        if code != str(self.code).zfill(6) or code != getattr(self, "_amplitude_requested_code", ""):
            return
        self._amplitude_day_result = (code, df_day)
        try:
            self._cached_amp_ts = 0.0
            self.update_amplitude_data(code)
            self.update()
        finally:
            self._amplitude_day_result = None

    def update_amplitude_data(self, code: str = ""):
        """
        【📊 标的近几日振幅与活跃度计算引擎 (极限复用·零系统压力)】
        1. 极致复用当前 SBC 走势图内存中已加载的 self.df_intraday 数据：
           - 若当前为日 K (day/2k/3k/week/month)，直接切片最后 6 根日 K 计算，0ms，0 网络请求；
           - 若当前为多日分时 (2d/3d/5d/10d)，直接按本地 date 分组提取极值计算，0ms，0 网络请求；
        2. 仅在单日分时 (1m) 或短周期分钟 K 线且本地无多日数据时，才从日 K 缓存提取；
        3. 标的级指纹缓存保护 (_cached_amp_code)：同一标的 60 秒内直接复用缓存，杜绝轮询与切周期重复请求；
        4. 彻底修复日期显示为 15:00 的问题，严格提取并格式化为 MM-DD。
        """
        c_clean = "".join(filter(str.isdigit, str(code or getattr(self, "code", "")))).zfill(6)
        if not c_clean or c_clean == "000000":
            return
        self._amplitude_requested_code = c_clean

        # ⚡ 标的级内存指纹缓存：同标的在 60 秒内直接复用已有结果，0 毫秒完成，零系统开销
        now_ts = time.time()
        cached_info = getattr(self, "_cached_amp_info", None)
        cached_code = getattr(self, "_cached_amp_code", None)
        cached_ts = getattr(self, "_cached_amp_ts", 0.0)

        if cached_code == c_clean and cached_info and (now_ts - cached_ts < 60.0):
            self.amplitude_info = cached_info
            return

        try:
            days_detail = []
            p_mode = str(self.period_mode).lower().strip()

            # ── 1. 极致复用：若当前画布就是日 K 或大周期 K 线，直接从本地 df_intraday 提取 ──
            if p_mode in ("day", "2k", "3k", "week", "month", "d") and self.df_intraday is not None and len(self.df_intraday) >= 2:
                df_src = self.df_intraday
                if 'high' in df_src.columns and 'low' in df_src.columns and 'close' in df_src.columns:
                    highs = df_src['high'].astype(float).values
                    lows = df_src['low'].astype(float).values
                    closes = df_src['close'].astype(float).values
                    dates = list(df_src.index.astype(str))

                    n_bars = len(df_src)
                    start_k = max(1, n_bars - 5)
                    for idx in range(start_k, n_bars):
                        prev_c = closes[idx - 1]
                        if prev_c <= 0:
                            prev_c = df_src['open'].iloc[idx] if 'open' in df_src.columns else closes[idx]
                        if prev_c > 0:
                            amp = max(0.0, (highs[idx] - lows[idx]) / prev_c * 100.0)
                            d_clean = str(dates[idx]).strip().split()[0]
                            d_short = d_clean[-5:] if len(d_clean) >= 5 else d_clean
                            days_detail.append((d_short, round(amp, 1)))

            # ── 2. 极致复用：若当前画布为多日分时 (2d/3d/5d/10d)，直接从本地分钟数据分组提取 ──
            history_df = getattr(self, "_amplitude_history_df", None) if p_mode == "1m" else None
            if not days_detail and p_mode in ("1m", "2d", "3d", "5d", "10d", "20d"):
                df_src = history_df if history_df is not None and not history_df.empty else self.df_intraday
                if df_src is None:
                    df_src = pd.DataFrame()
                col_d = "date" if "date" in df_src.columns else ("datetime" if "datetime" in df_src.columns else None)
                if col_d:
                    grp_series = df_src[col_d].astype(str).str.split().str[0].str[:10]
                else:
                    grp_series = df_src.index.astype(str).str.split().str[0].str[:10]

                daily_stats = []
                for d_key, grp in df_src.groupby(grp_series):
                    if 'high' in grp.columns and 'low' in grp.columns and 'close' in grp.columns:
                        h_v = float(grp['high'].max())
                        l_v = float(grp['low'].min())
                        c_v = float(grp['close'].iloc[-1])
                        daily_stats.append((d_key, h_v, l_v, c_v))
                if len(daily_stats) >= 2:
                    for i in range(1, len(daily_stats)):
                        prev_c = daily_stats[i-1][3]
                        if prev_c > 0:
                            amp = max(0.0, (daily_stats[i][1] - daily_stats[i][2]) / prev_c * 100.0)
                            d_clean = str(daily_stats[i][0]).strip().split()[0]
                            d_short = d_clean[-5:] if len(d_clean) >= 5 else d_clean
                            days_detail.append((d_short, round(amp, 1)))
                    days_detail = days_detail[-5:]

            # ── 3. 兜底方案：仅在 1m 或短周期分钟 K 线且本地无多日数据时，优先读取日 K 内存缓存，严禁阻塞 UI 线程 ──
            if not days_detail:
                from ats.tdx_realtime_fetcher import TDXRealtimeFetcher
                fetcher = TDXRealtimeFetcher._instance
                ready = getattr(self, "_amplitude_day_result", None)
                df_day = ready[1] if ready and ready[0] == c_clean else (fetcher.get_cached_kline_bars(c_clean, category="day", min_count=2) if fetcher else None)
                if df_day is None or df_day.empty or len(df_day) < 2:
                    if c_clean not in self._amplitude_fetching_codes and time.monotonic() >= self._amplitude_retry_after.get(c_clean, 0.0):
                        self._amplitude_fetching_codes.add(c_clean)
                        def _async_fetch_day():
                            d_df = None
                            try:
                                background_fetcher = fetcher or TDXRealtimeFetcher.get_instance()
                                d_df = background_fetcher.fetch_kline_bars(c_clean, category="day", count=8)
                            except Exception as exc:
                                logger.debug(f"振幅补拉 {c_clean} 异常: {exc}")
                            finally:
                                try:
                                    self._amplitude_data_ready.emit(c_clean, d_df)
                                except RuntimeError:  # 接收画布已被删除
                                    pass
                        try:
                            threading.Thread(target=_async_fetch_day, daemon=True).start()
                        except Exception as exc:
                            logger.debug(f"振幅线程启动失败: {exc}")
                            self._on_amplitude_data_received(c_clean, None)

                if df_day is not None and not df_day.empty and len(df_day) >= 2:
                    highs = df_day['high'].astype(float).values
                    lows = df_day['low'].astype(float).values
                    closes = df_day['close'].astype(float).values
                    dates = list(df_day.index.astype(str))

                    n_bars = len(df_day)
                    start_k = max(1, n_bars - 5)
                    for idx in range(start_k, n_bars):
                        prev_c = closes[idx - 1]
                        if prev_c <= 0:
                            prev_c = df_day['open'].iloc[idx] if 'open' in df_day.columns else closes[idx]
                        if prev_c > 0:
                            amp = max(0.0, (highs[idx] - lows[idx]) / prev_c * 100.0)
                            d_clean = str(dates[idx]).strip().split()[0]
                            d_short = d_clean[-5:] if len(d_clean) >= 5 else d_clean
                            days_detail.append((d_short, round(amp, 1)))

            if days_detail:
                amps = [a for _, a in days_detail]
                avg_amp = round(float(np.mean(amps)), 1)
                max_amp = round(float(np.max(amps)), 1)
                min_amp = round(float(np.min(amps)), 1)

                if avg_amp >= 7.0 or max_amp >= 10.0:
                    rating = "🔥极高活跃"
                    rating_color = "#FF4444"
                elif avg_amp >= 4.5:
                    rating = "⚡高度活跃"
                    rating_color = "#FFD700"
                elif avg_amp >= 2.5:
                    rating = "📈温和波动"
                    rating_color = "#38BDF8"
                else:
                    rating = "💤低位沉寂"
                    rating_color = "#94A3B8"

                res = {
                    "code": c_clean,
                    "avg_amp": avg_amp,
                    "max_amp": max_amp,
                    "min_amp": min_amp,
                    "rating": rating,
                    "rating_color": rating_color,
                    "days": days_detail,
                    "n_days": len(days_detail)
                }
                self.amplitude_info = res
                self._cached_amp_code = c_clean
                self._cached_amp_info = res
                self._cached_amp_ts = now_ts
            else:
                self.amplitude_info = {}
        except Exception as e:
            logger.debug(f"[振幅活跃度] 计算异常: {e}")
            self.amplitude_info = {}

    def _draw_amplitude_hud(self, painter: QPainter, margin_left: int, margin_top: int, chart_w: int, chart_h: int):
        """
        【📊 绘制走势图左侧近几日振幅活跃度 HUD 卡片 (彻底释放右侧最新走势与标尺)】
        严格排布在主图左侧内部，杜绝遮挡右侧最新 K 棒、突破点、现价浮标与 Y 轴标尺
        """
        if not getattr(self, "show_info_hud", True):
            return
        info = getattr(self, 'amplitude_info', None)
        if not info or not info.get("days"):
            return

        days = info.get("days", [])
        avg_amp = info.get("avg_amp", 0.0)
        max_amp = info.get("max_amp", 0.0)
        rating = info.get("rating", "📈温和波动")
        rating_col = QColor(info.get("rating_color", "#38BDF8"))
        n_d = info.get("n_days", len(days))

        # 紧凑双行排布，极致节省像素高度
        card_w = 210
        card_h = 44
        hud_x = int(margin_left + 4)  # 👈 严格显示在左侧，腾空右侧全部最新走势

        # 垂直位置：在 K 线通道模式下紧跟通道卡片下方；在分时模式下位于左上角
        if self.period_mode in ["5m", "15m", "30m", "60m", "day", "2d", "2k", "3k", "week", "month"]:
            ch_h = getattr(self, '_channel_box_h', 56)
            hud_y = int(margin_top + 3 + ch_h + 4)
        else:
            hud_y = int(margin_top + 4)

        painter.setPen(QPen(QColor("#253248"), 1.0))
        painter.setBrush(QBrush(QColor(10, 15, 26, 215)))
        painter.drawRoundedRect(hud_x, hud_y, card_w, card_h, 3, 3)

        # 1. 第一行：标题 + 均振/极值 + 评级胶囊
        painter.setFont(QFont("Microsoft YaHei", 8, QFont.Weight.Bold))
        painter.setPen(QPen(QColor("#E2E8F0")))
        painter.drawText(hud_x + 6, hud_y + 14, f"📊 活跃度(近{n_d}日)")

        # 均振与极值紧凑显示
        painter.setFont(QFont("Consolas", 8, QFont.Weight.Bold))
        avg_col = QColor("#FF4444") if avg_amp >= 6.0 else (QColor("#FFD700") if avg_amp >= 4.0 else QColor("#00FF88"))
        painter.setPen(QPen(avg_col))
        painter.drawText(hud_x + 92, hud_y + 14, f"均{avg_amp:.1f}%")

        painter.setPen(QPen(QColor("#475569")))
        painter.drawText(hud_x + 124, hud_y + 14, "/")

        max_col = QColor("#FF4444") if max_amp >= 8.0 else (QColor("#FFD700") if max_amp >= 5.0 else QColor("#38BDF8"))
        painter.setPen(QPen(max_col))
        painter.drawText(hud_x + 131, hud_y + 14, f"极{max_amp:.1f}%")

        # 评级小胶囊
        painter.setFont(QFont("Microsoft YaHei", 7, QFont.Weight.Bold))
        fm_r = painter.fontMetrics()
        rw = fm_r.horizontalAdvance(rating) + 6
        rx = hud_x + card_w - rw - 5
        painter.setPen(QPen(rating_col, 1.0))
        painter.setBrush(QBrush(QColor(rating_col.red(), rating_col.green(), rating_col.blue(), 35)))
        painter.drawRoundedRect(rx, hud_y + 3, rw, 13, 2, 2)
        painter.setPen(QPen(rating_col))
        painter.drawText(rx + 3, hud_y + 12, rating)

        # 2. 第二行：近 3~5 日明细 (倒序展示：最新日排最左侧，格式 MM-DD:X.X%)
        painter.setFont(QFont("Consolas", 7))
        cur_dx = hud_x + 6
        draw_days = list(reversed(days))[:4]
        for d_str, a_val in draw_days:
            col_a = QColor("#FF4444") if a_val >= 6.0 else (QColor("#FFD700") if a_val >= 4.0 else QColor("#94A3B8"))
            item_txt = f"{d_str}:{a_val:.1f}%  "
            painter.setPen(QPen(col_a))
            painter.drawText(cur_dx, hud_y + 34, item_txt)
            cur_dx += fm_r.horizontalAdvance(item_txt) + 2

    def wheelEvent(self, event):
        """⚡ 鼠标滚轮缩放走势图 (100% 对齐通达信手感)：向前滚放大，向后滚缩小，按住 Alt 同步同组窗口"""
        if self.df_intraday is None or self.df_intraday.empty:
            return

        delta = event.angleDelta().y()
        if delta == 0:
            delta = event.angleDelta().x()
        if delta == 0:
            delta = event.pixelDelta().y()
        if delta == 0:
            delta = event.pixelDelta().x()
        if delta == 0:
            return

        is_alt = is_alt_modifier_active(event)
        if is_alt:
            parent_win = self.window()
            sync_all_open_sbc_zoom(in_=(delta > 0), trigger_dlg=parent_win if isinstance(parent_win, SBCIntradayChartDialog) else None)
            event.accept()
            return

        if delta > 0:
            self.zoom_in()
        else:
            self.zoom_out()
        event.accept()

    def mousePressEvent(self, event):
        """鼠标按下：默认左键拖拽为平移视图，Shift+左键为框选放大，右键短按重置/退出查价，右键长按>0.3秒弹菜单"""
        mouse_pos = event.position() if hasattr(event, "position") else event.pos()

        if event.button() == Qt.MouseButton.RightButton:
            # 记录右键按下点与时间
            self._right_press_pos = mouse_pos
            self._right_press_time = time.time()
            self._right_press_global_pos = event.globalPosition().toPoint() if hasattr(event, "globalPosition") else event.globalPos()
            self._is_right_panning = False
            self._context_menu_shown = False

            # ⏱️ 启动 300ms (0.3秒) 长按检测定时器，只有长按超过0.3秒才弹出菜单
            if hasattr(self, '_long_press_timer'):
                self._long_press_timer.start(300)

            if self.df_intraday is not None and not self.df_intraday.empty:
                total_n = len(self.df_intraday)
                cur_start = max(0, self._zoom_start_idx)
                cur_end = min(total_n - 1, self._zoom_end_idx if self._zoom_end_idx >= 0 else total_n - 1)
                self._right_pan_start_indices = (cur_start, cur_end)
            event.accept()
            return

        elif event.button() in (Qt.MouseButton.LeftButton, Qt.MouseButton.MiddleButton):
            self._left_press_pos = mouse_pos
            self._mouse_press_pt = mouse_pos
            # 📐 优先检查是否点击了左上角多日VWAP面板的显式开/关按钮
            toggle_rect = getattr(self, "_tdx_readout_toggle_rect", None)
            if event.button() == Qt.MouseButton.LeftButton and toggle_rect is not None:
                m_pt = mouse_pos.toPoint() if hasattr(mouse_pos, 'toPoint') else QPoint(int(mouse_pos.x()), int(mouse_pos.y()))
                if toggle_rect.contains(m_pt):
                    parent_win = self.window()
                    if is_alt_modifier_active(event):
                        cfg = self.get_tdx_align_config()
                        cfg["enabled"] = not cfg["enabled"]
                        sync_all_open_sbc_tdx_align(cfg, trigger_dlg=parent_win if isinstance(parent_win, SBCIntradayChartDialog) else None)
                    else:
                        self.toggle_tdx_align()
                    event.accept()
                    return
            # 🎯 优先检查是否点击命中了买卖信号标签或关键成交点 (点击收益与持仓连线交互)
            if event.button() == Qt.MouseButton.LeftButton and getattr(self, '_signal_hit_boxes', None):
                m_pt = mouse_pos.toPoint() if hasattr(mouse_pos, 'toPoint') else QPoint(int(mouse_pos.x()), int(mouse_pos.y()))
                for hb in reversed(self._signal_hit_boxes):
                    rect = hb["rect"]
                    expanded_rect = rect.adjusted(-6, -6, 6, 6)
                    dist_sq = (hb["x"] - mouse_pos.x())**2 + (hb["y"] - mouse_pos.y())**2
                    if expanded_rect.contains(m_pt) or dist_sq <= 400:
                        hit_tid = hb.get("trade_id")
                        if hit_tid is not None:
                            if self.selected_trade_id == hit_tid:
                                # 💡 再次点击同一买卖信号标签，支持 toggle 关闭收益展示
                                self.selected_trade_id = None
                            else:
                                self.selected_trade_id = hit_tid
                            self.update()
                            event.accept()
                            return

            if self.df_intraday is not None and not self.df_intraday.empty:
                total_n = len(self.df_intraday)
                cur_start = max(0, self._zoom_start_idx)
                cur_end = min(total_n - 1, self._zoom_end_idx if self._zoom_end_idx >= 0 else total_n - 1)

                is_shift = bool(event.modifiers() & Qt.KeyboardModifier.ShiftModifier)

                if is_shift and event.button() == Qt.MouseButton.LeftButton:
                    # 🔍 Shift+左键：框选放大模式 (Rubberband Box Zoom)
                    self._box_zoom_origin = mouse_pos
                    self._box_zoom_current = mouse_pos
                    self._is_box_zooming = False
                    self._pan_start_x = mouse_pos.x()
                    self._pan_start_indices = (cur_start, cur_end)
                else:
                    # 🖐️ 默认鼠标左键/中键：平移视图查看边缘被遮挡信息 (Pan)
                    self._is_panning = True
                    self._pan_start_x = mouse_pos.x()
                    self._pan_start_indices = (cur_start, cur_end)
                    self.setCursor(Qt.CursorShape.ClosedHandCursor)

                event.accept()
                return

        super().mousePressEvent(event)

    def mouseMoveEvent(self, event):
        """鼠标移动：平滑平移视图或 Shift 框选选区绘制"""
        mouse_pos = event.position() if hasattr(event, "position") else event.pos()

        # 1. 🖐️ 默认左键/中键平移视图 (Pan)
        if self._is_panning and self.df_intraday is not None and not self.df_intraday.empty:
            total_n = len(self.df_intraday)
            dx = mouse_pos.x() - self._pan_start_x
            orig_start, orig_end = self._pan_start_indices
            if orig_start == 0 and orig_end == total_n - 1 and total_n > 50:
                # 若当前处于 100% 全景，拖拽时自动切入局部可平移视口
                orig_start = max(0, total_n - 80)
                orig_end = total_n - 1

            cur_count = orig_end - orig_start + 1
            margin_left = self.MARGIN_LEFT
            margin_right = self.MARGIN_RIGHT
            chart_w = max(10, self.width() - margin_left - margin_right)
            bar_px = max(1.0, chart_w / max(1, cur_count))
            shift_bars = int(round(dx / bar_px))

            new_start = max(0, min(total_n - 1, orig_start - shift_bars))
            new_end = max(0, min(total_n - 1, orig_end - shift_bars))
            if new_end >= total_n - 1:
                self._is_right_anchored = True
                self._zoom_start_idx = new_start
                self._zoom_end_idx = -1
                self._visible_bar_count = (new_end - new_start + 1) if new_start > 0 else None
            else:
                self._is_right_anchored = False
                self._visible_bar_count = None
                self._zoom_start_idx = new_start
                self._zoom_end_idx = new_end
            self.update()
            event.accept()
            return

        # 2. 🖐️ 右键按住拖拽平移
        if (event.buttons() & Qt.MouseButton.RightButton) and self._right_press_pos is not None:
            dx = mouse_pos.x() - self._right_press_pos.x()
            dy = mouse_pos.y() - self._right_press_pos.y()
            if abs(dx) > 3 or abs(dy) > 3 or self._is_right_panning:
                # 发生明显移动，取消长按弹出菜单
                if hasattr(self, '_long_press_timer') and self._long_press_timer.isActive():
                    self._long_press_timer.stop()
                self._is_right_panning = True
                self.setCursor(Qt.CursorShape.ClosedHandCursor)
                if self.df_intraday is not None and not self.df_intraday.empty:
                    total_n = len(self.df_intraday)
                    orig_start, orig_end = self._right_pan_start_indices
                    if orig_start == 0 and orig_end == total_n - 1 and total_n > 50:
                        orig_start = max(0, total_n - 80)
                        orig_end = total_n - 1

                    cur_count = orig_end - orig_start + 1
                    margin_left = self.MARGIN_LEFT
                    margin_right = self.MARGIN_RIGHT
                    chart_w = max(10, self.width() - margin_left - margin_right)
                    bar_px = max(1.0, chart_w / max(1, cur_count))
                    shift_bars = int(round(dx / bar_px))

                    new_start = max(0, min(total_n - 1, orig_start - shift_bars))
                    new_end = max(0, min(total_n - 1, orig_end - shift_bars))
                    if new_end >= total_n - 1:
                        self._is_right_anchored = True
                        self._zoom_start_idx = new_start
                        self._zoom_end_idx = -1
                        self._visible_bar_count = (new_end - new_start + 1) if new_start > 0 else None
                    else:
                        self._is_right_anchored = False
                        self._visible_bar_count = None
                        self._zoom_start_idx = new_start
                        self._zoom_end_idx = new_end
                    self.update()
                event.accept()
                return

        # 3. 🔍 Shift+左键拖拽框选放大 (Rubberband Box Zoom)
        if (event.buttons() & Qt.MouseButton.LeftButton) and self._box_zoom_origin is not None:
            dx = mouse_pos.x() - self._box_zoom_origin.x()
            dy = mouse_pos.y() - self._box_zoom_origin.y()
            if abs(dx) > 6 or abs(dy) > 6 or self._is_box_zooming:
                self._is_box_zooming = True
                self._box_zoom_current = mouse_pos
                self.setCursor(Qt.CursorShape.CrossCursor)
                self.update()
                event.accept()
                return

        # 🚀 极致性能优化：增加 30ms 严格时间窗悬停渲染节流与像素位移阈值，彻底阻断 1000Hz 鼠标滑动导致 CPU 飙高
        self._hover_pos = mouse_pos
        # 🎯 鼠标进入图表有效区域自动呈现十字星手势 (对齐 TDX)
        if hasattr(self, '_coord_info') and self._coord_info.get("ready"):
            _ci = self._coord_info
            _ml = _ci.get("margin_left", self.MARGIN_LEFT)
            _mt = _ci.get("margin_top", self.MARGIN_TOP)
            _cw = _ci.get("chart_w", self.width() - _ml - self.MARGIN_RIGHT)
            _mh = _ci.get("main_h", int((self.height() - _mt) * 0.74))
            _vh = _ci.get("vol_h", 0)
            if _ml <= mouse_pos.x() <= _ml + _cw and _mt <= mouse_pos.y() <= _mt + _mh + _vh:
                if not self._is_panning and not getattr(self, '_is_right_panning', False) and not getattr(self, '_is_box_zooming', False):
                    self.setCursor(Qt.CursorShape.CrossCursor)
            else:
                self.setCursor(Qt.CursorShape.ArrowCursor)

        now_t = time.time()
        last_hover_t = getattr(self, '_last_hover_update_t', 0.0)
        last_hover_pt = getattr(self, '_last_hover_pos', None)
        has_moved = (last_hover_pt is None or abs(mouse_pos.x() - last_hover_pt.x()) >= 2 or abs(mouse_pos.y() - last_hover_pt.y()) >= 2)
        if has_moved and (now_t - last_hover_t >= 0.030 or last_hover_pt is None):
            self._last_hover_update_t = now_t
            self._last_hover_pos = mouse_pos
            self.update()
        super().mouseMoveEvent(event)

    def leaveEvent(self, event):
        """鼠标离开画布：清除光标价格与十字线，自动关闭详情图"""
        self._hover_pos = None
        self._last_hover_pos = None
        self._crosshair_active = False
        self._crosshair_idx = -1
        self.setCursor(Qt.CursorShape.ArrowCursor)
        self.update()
        super().leaveEvent(event)

    def mouseReleaseEvent(self, event):
        """鼠标松开：结束平移、结算 Shift 框选放大、点击成交量角标或右键短按一键重置 (长按>0.3秒才弹菜单)"""
        mouse_pos = event.position() if hasattr(event, "position") else event.pos()

        if event.button() == Qt.MouseButton.RightButton:
            # 立即停止长按计时器
            if hasattr(self, '_long_press_timer') and self._long_press_timer.isActive():
                self._long_press_timer.stop()

            now = time.time()
            self._esc_mouse_lock_until = now + 0.8
            parent_win = self.window()
            if parent_win and hasattr(parent_win, '_esc_mouse_lock_until'):
                parent_win._esc_mouse_lock_until = now + 0.8

            # 🛡️ 操盘手实操优化：若未触发 0.3 秒长按菜单且未发生拖拽平移，则认定为纯右键单击短按
            if not getattr(self, '_context_menu_shown', False) and not self._is_right_panning:
                # 纯右键短按：若处于查价或缩放状态，执行重置与退出查价；绝不弹出菜单打断看盘流程，彻底杜绝闪退！
                if getattr(self, '_crosshair_active', False) or self._is_zoomed():
                    self._crosshair_active = False
                    self._crosshair_idx = -1
                    self.reset_view()

            self._is_right_panning = False
            self._right_press_pos = None
            self._context_menu_shown = False
            self.setCursor(Qt.CursorShape.ArrowCursor)
            event.accept()
            return

        elif event.button() == Qt.MouseButton.LeftButton:
            is_click = False
            ref_pos = getattr(self, '_left_press_pos', None) or self._mouse_press_pt
            if ref_pos is not None:
                dist_sq = (mouse_pos.x() - ref_pos.x())**2 + (mouse_pos.y() - ref_pos.y())**2
                if dist_sq <= 16 and not self._is_box_zooming:
                    is_click = True
            self._left_press_pos = None
            self._mouse_press_pt = None

            if self._is_box_zooming and self._box_zoom_origin and self._box_zoom_current and self.df_intraday is not None and not self.df_intraday.empty:
                # 结算框选放大区域
                margin_left = self.MARGIN_LEFT
                margin_right = self.MARGIN_RIGHT
                chart_w = max(10, self.width() - margin_left - margin_right)

                x1 = min(self._box_zoom_origin.x(), self._box_zoom_current.x())
                x2 = max(self._box_zoom_origin.x(), self._box_zoom_current.x())

                if (x2 - x1) >= 12:
                    df_view, cur_s, cur_e = self._get_visible_slice()
                    vis_n = len(df_view)
                    if vis_n > 0:
                        rel_x1 = max(0.0, min(1.0, (x1 - margin_left) / float(chart_w)))
                        rel_x2 = max(0.0, min(1.0, (x2 - margin_left) / float(chart_w)))

                        idx_from = cur_s + int(round(rel_x1 * (vis_n - 1)))
                        idx_to = cur_s + int(round(rel_x2 * (vis_n - 1)))
                        if idx_to - idx_from >= 3:
                            self._zoom_start_idx = max(0, min(len(self.df_intraday) - 1, idx_from))
                            self._zoom_end_idx = max(0, min(len(self.df_intraday) - 1, idx_to))

            elif is_click and getattr(self, '_coord_info', {}).get("ready"):
                # 检查是否单击了成交量折叠/展开角标
                c_info = self._coord_info
                ml = c_info["margin_left"]
                cw = c_info["chart_w"]
                vh = c_info.get("vol_h", 0)
                vt = c_info.get("vol_top", 0)
                mh = c_info.get("main_h", 0)
                mx = mouse_pos.x()
                my = mouse_pos.y()
                if vh > 15:
                    if (vt <= my <= vt + 18) and (ml + cw - 56 <= mx <= ml + cw):
                        self.cycle_vol_mode()
                        parent_win = self.window()
                        if parent_win and hasattr(parent_win, '_update_vol_btn_style'):
                            parent_win._update_vol_btn_style()
                        event.accept()
                        return
                else:
                    if (self.MARGIN_TOP + mh - 22 <= my <= self.MARGIN_TOP + mh) and (ml + cw - 65 <= mx <= ml + cw):
                        self.cycle_vol_mode("normal")
                        parent_win = self.window()
                        if parent_win and hasattr(parent_win, '_update_vol_btn_style'):
                            parent_win._update_vol_btn_style()
                        event.accept()
                        return

            self._is_box_zooming = False
            self._box_zoom_origin = None
            self._box_zoom_current = None
            self._is_panning = False
            self.setCursor(Qt.CursorShape.ArrowCursor)
            self.update()
            event.accept()
            return

        elif event.button() == Qt.MouseButton.MiddleButton:
            self._is_panning = False
            self.setCursor(Qt.CursorShape.ArrowCursor)
            event.accept()
            return

        super().mouseReleaseEvent(event)

    def mouseDoubleClickEvent(self, event):
        """⚡ 鼠标双击事件：
        1. 若双击成交量副图区域：在 'normal' (正常) 与 'expanded' (放大) 之间切换；
        2. 若双击主图区域：
           - 若当前处于放大模式 ('expanded')，双击主图快速还原为正常模式 ('normal')；
           - 否则：激活/退出十字查价线与 HUD 当时情况数据看板 (对齐操盘手双击查价诉求，杜绝悬停遮挡)！
        """
        if event.button() != Qt.MouseButton.LeftButton:
            # 🛡️ 严格拦截非左键双击（如右键双击/中键双击），直接消费，严禁向外部冒泡导致误操作或控制台冲突
            event.accept()
            return

        now = time.time()
        self._esc_mouse_lock_until = now + 0.8
        parent_win = self.window()
        if parent_win and hasattr(parent_win, '_esc_mouse_lock_until'):
            parent_win._esc_mouse_lock_until = now + 0.8

        mouse_pos = event.position() if hasattr(event, "position") else event.pos()
        c_info = getattr(self, '_coord_info', {})
        if not c_info.get("ready"):
            super().mouseDoubleClickEvent(event)
            return

        ml = c_info.get("margin_left", self.MARGIN_LEFT)
        mt = c_info.get("margin_top", self.MARGIN_TOP)
        cw = c_info.get("chart_w", self.width() - ml - self.MARGIN_RIGHT)
        main_h = c_info.get("main_h", int((self.height() - mt) * 0.74))
        vol_h = c_info.get("vol_h", 0)
        vol_top = c_info.get("vol_top", mt + main_h + 10)
        times = c_info.get("times", [])

        mx = mouse_pos.x()
        my = mouse_pos.y()

        # ① 若双击落在成交量副图区域：切换放大与还原
        if vol_h > 15 and vol_top <= my <= (vol_top + vol_h + 8) and ml <= mx <= (ml + cw):
            if self._vol_mode == "expanded":
                self._vol_mode = "normal"
            else:
                self._vol_mode = "expanded"
            self.update()
            event.accept()
            parent_win = self.window()
            if parent_win and hasattr(parent_win, '_update_vol_btn_style'):
                parent_win._update_vol_btn_style()
            return

        # ② 若双击落在主行情图区域
        if ml <= mx <= (ml + cw) and mt <= my <= (mt + main_h):
            # 若当前成交量副图已被放大，双击主图直接一键还原正常
            if self._vol_mode == "expanded":
                self._vol_mode = "normal"
                self.update()
                event.accept()
                parent_win = self.window()
                if parent_win and hasattr(parent_win, '_update_vol_btn_style'):
                    parent_win._update_vol_btn_style()
                return

            # 🎯 操盘手核心诉求：只有双击才显示十字查价线与 HUD 看板！再次双击则关闭！
            if self._crosshair_active:
                self._crosshair_active = False
                self._crosshair_idx = -1
            else:
                if len(times) > 0:
                    b_step = c_info.get("bar_step")
                    if b_step and b_step > 0:
                        hit_idx = max(0, min(len(times) - 1, int((mx - ml) / float(b_step))))
                    else:
                        cw_use = float(c_info.get("active_chart_w", cw))
                        hit_idx = max(0, min(len(times) - 1, int(round(((mx - ml) / cw_use) * (len(times) - 1)))))
                    self._crosshair_active = True
                    self._crosshair_idx = hit_idx
                    self.setFocus()
            self.update()
            event.accept()
            return

        super().mouseDoubleClickEvent(event)

    def contextMenuEvent(self, event):
        """🛡️ 拦截 Qt 原生右键自动冒泡菜单：绝不弹窗打断操作流程，严格由 0.3 秒长按状态机受控弹出，彻底杜绝闪退"""
        event.accept()

    def _on_right_long_press_timeout(self):
        """⏱️ 右键长按超过 0.3 秒受控触发功能菜单弹出"""
        if getattr(self, '_is_right_panning', False):
            return
        self._context_menu_shown = True
        g_pos = getattr(self, '_right_press_global_pos', None) or QCursor.pos()
        self._show_custom_context_menu(g_pos)

    def _show_custom_context_menu(self, pos=None):
        """⚡ 绑定专业右键功能菜单：长按超过 0.3 秒安全弹出，彻底避免 TK 回退触发 Esc 误关闭与闪退"""
        from PyQt6.QtWidgets import QMenu
        from PyQt6.QtGui import QAction

        now = time.time()
        self._esc_mouse_lock_until = now + 0.8
        parent_win = self.window()
        if parent_win and hasattr(parent_win, '_esc_mouse_lock_until'):
            parent_win._esc_mouse_lock_until = now + 0.8

        menu = QMenu(self)
        menu.setStyleSheet("""
            QMenu {
                background-color: #12131c;
                border: 1px solid #38bdf8;
                color: #e2e8f0;
                padding: 4px;
                font-family: "Microsoft YaHei", "Segoe UI", sans-serif;
                font-size: 8.5pt;
            }
            QMenu::item {
                padding: 5px 22px 5px 12px;
                border-radius: 3px;
            }
            QMenu::item:selected {
                background-color: #1e293b;
                color: #00ff88;
            }
            QMenu::separator {
                height: 1px;
                background-color: #242938;
                margin: 4px 6px;
            }
        """)

        cur_code = getattr(self, 'code', '') or ''
        cur_name = resolve_stock_name(cur_code) if cur_code else ''

        # 1. 📋 复制股票代码与名称
        if cur_code:
            act_copy = QAction(f"📋 复制代码与名称 ({cur_code} {cur_name})", self)
            def _copy_info():
                from PyQt6.QtWidgets import QApplication
                QApplication.clipboard().setText(f"{cur_code} {cur_name}")
            act_copy.triggered.connect(_copy_info)
            menu.addAction(act_copy)

        if parent_win and hasattr(parent_win, '_on_set_default_code'):
            from ats.ui.sbc_preferences import get_sbc_default_code
            act_default = QAction(f"设置默认股票代码（当前：{get_sbc_default_code()}）…", menu)
            act_default.triggered.connect(parent_win._on_set_default_code)
            menu.addAction(act_default)

        # 2. ❌ 退出查价十字线 (若激活)
        if getattr(self, '_crosshair_active', False):
            act_exit_cross = QAction("❌ 退出十字查价线 (Esc)", self)
            def _exit_cross():
                self._crosshair_active = False
                self._crosshair_idx = -1
                self.update()
            act_exit_cross.triggered.connect(_exit_cross)
            menu.addAction(act_exit_cross)

        # 3. 🔄 重置 100% 全景显示
        act_reset = QAction("🔄 还原 100% 全景视图 (0 键)", self)
        act_reset.triggered.connect(self.reset_view)
        menu.addAction(act_reset)

        menu.addSeparator()

        # 4. 📊 切换成交量副图 (正常 / 折叠 / 放大)
        vol_mode_text = {"normal": "正常(开)", "collapsed": "折叠(关)", "expanded": "放大"}.get(getattr(self, '_vol_mode', 'normal'), '正常')
        act_vol = QAction(f"📊 切换成交量副图 [当前: {vol_mode_text}] (V 键)", self)
        def _cycle_vol():
            modes = ["normal", "collapsed", "expanded"]
            cur_idx = modes.index(self._vol_mode) if self._vol_mode in modes else 0
            next_v = modes[(cur_idx + 1) % len(modes)]
            if is_alt_modifier_active():
                sync_all_open_sbc_vol_mode(next_v, trigger_dlg=parent_win if isinstance(parent_win, SBCIntradayChartDialog) else None)
            else:
                self.cycle_vol_mode()
                if parent_win and hasattr(parent_win, '_update_vol_btn_style'):
                    parent_win._update_vol_btn_style()
        act_vol.triggered.connect(_cycle_vol)
        menu.addAction(act_vol)

        if parent_win and hasattr(parent_win, '_on_shortcut_c_activated'):
            act_auction = QAction("显示/隐藏集合竞价图 (C 键)", self)
            act_auction.triggered.connect(parent_win._on_shortcut_c_activated)
            menu.addAction(act_auction)

        gap_enabled = getattr(self, 'show_gap_channels', True)
        act_gap = QAction(f"🔲 开关跳空缺口通道带 [当前: {'开' if gap_enabled else '关'}] (G 键)", self)
        def _toggle_gap():
            new_g = not getattr(self, 'show_gap_channels', True)
            if is_alt_modifier_active():
                sync_all_open_sbc_gap_channels(new_g, trigger_dlg=parent_win if isinstance(parent_win, SBCIntradayChartDialog) else None)
            else:
                self.show_gap_channels = new_g
                self.update()
        act_gap.triggered.connect(_toggle_gap)
        menu.addAction(act_gap)

        boll_enabled = getattr(self, 'show_boll', True)
        act_boll = QAction(f"📈 开关标准 BOLL 布林带 [当前: {'开' if boll_enabled else '关'}] (B 键)", self)
        def _toggle_boll():
            new_b = not getattr(self, 'show_boll', True)
            if is_alt_modifier_active():
                sync_all_open_sbc_boll(new_b, trigger_dlg=parent_win if isinstance(parent_win, SBCIntradayChartDialog) else None)
            else:
                self.toggle_boll()
        act_boll.triggered.connect(_toggle_boll)
        menu.addAction(act_boll)

        hud_enabled = getattr(self, 'show_info_hud', True)
        act_hud = QAction(f"🏷️ 开关图中通道与活跃度标牌 [当前: {'开' if hud_enabled else '关'}] (I 键)", self)
        def _toggle_hud():
            new_h = not getattr(self, 'show_info_hud', True)
            if is_alt_modifier_active():
                sync_all_open_sbc_info_hud(new_h, trigger_dlg=parent_win if isinstance(parent_win, SBCIntradayChartDialog) else None)
            else:
                if parent_win and hasattr(parent_win, 'set_show_info_hud'):
                    parent_win.set_show_info_hud(new_h, save=True)
                else:
                    self.show_info_hud = new_h
                    self.update()
        act_hud.triggered.connect(_toggle_hud)
        menu.addAction(act_hud)

        tdx_menu = menu.addMenu("📐 对齐TDX (H/3V/5V/10V/20V)")
        tdx_menu.setStyleSheet(menu.styleSheet())
        tdx_enabled = bool(getattr(self, "tdx_align_enabled", True))
        tdx_lines = dict(getattr(self, "tdx_align_lines", {}))
        tdx_trend = bool(getattr(self, "tdx_align_show_trend", True))

        act_tdx_master = QAction("启用对齐TDX (W 键)", tdx_menu)
        act_tdx_master.setCheckable(True)
        act_tdx_master.setChecked(tdx_enabled)
        def _toggle_tdx_master():
            cfg = self.get_tdx_align_config()
            cfg["enabled"] = not cfg["enabled"]
            if is_alt_modifier_active():
                sync_all_open_sbc_tdx_align(cfg, trigger_dlg=parent_win if isinstance(parent_win, SBCIntradayChartDialog) else None)
            else:
                self.apply_tdx_align_config(cfg, persist=True)
        act_tdx_master.triggered.connect(_toggle_tdx_master)
        tdx_menu.addAction(act_tdx_master)
        tdx_menu.addSeparator()

        _line_color_names = {"H": "红", "3V": "紫", "5V": "白", "10V": "黄", "20V": "绿"}
        for lk in TDX_ALIGN_LINE_KEYS:
            act_lk = QAction(f"{TDX_ALIGN_LABELS[lk]} · {_line_color_names.get(lk, '')}", tdx_menu)
            act_lk.setCheckable(True)
            act_lk.setChecked(bool(tdx_lines.get(lk, True)))
            def _toggle_lk(_checked=False, line_key=lk):
                cfg = self.get_tdx_align_config()
                cfg["lines"][line_key] = not cfg["lines"].get(line_key, True)
                if is_alt_modifier_active():
                    sync_all_open_sbc_tdx_align(cfg, trigger_dlg=parent_win if isinstance(parent_win, SBCIntradayChartDialog) else None)
                else:
                    self.apply_tdx_align_config(cfg, persist=True)
            act_lk.triggered.connect(_toggle_lk)
            tdx_menu.addAction(act_lk)

        tdx_menu.addSeparator()
        act_tdx_trend = QAction("趋势线 (曲线与斜率延展)", tdx_menu)
        act_tdx_trend.setCheckable(True)
        act_tdx_trend.setChecked(tdx_trend)
        def _toggle_tdx_trend():
            cfg = self.get_tdx_align_config()
            cfg["show_trend"] = not cfg["show_trend"]
            if is_alt_modifier_active():
                sync_all_open_sbc_tdx_align(cfg, trigger_dlg=parent_win if isinstance(parent_win, SBCIntradayChartDialog) else None)
            else:
                self.apply_tdx_align_config(cfg, persist=True)
        act_tdx_trend.triggered.connect(_toggle_tdx_trend)
        tdx_menu.addAction(act_tdx_trend)

        tdx_menu.addSeparator()
        act_tdx_all = QAction("全选所有线", tdx_menu)
        def _preset_all():
            cfg = self.get_tdx_align_config()
            cfg["enabled"] = True
            cfg["lines"] = {k: True for k in TDX_ALIGN_LINE_KEYS}
            if is_alt_modifier_active():
                sync_all_open_sbc_tdx_align(cfg, trigger_dlg=parent_win if isinstance(parent_win, SBCIntradayChartDialog) else None)
            else:
                self.apply_tdx_align_config(cfg, persist=True)
        act_tdx_all.triggered.connect(_preset_all)
        tdx_menu.addAction(act_tdx_all)

        act_tdx_short = QAction("仅留 H+3V+5V", tdx_menu)
        def _preset_short():
            cfg = self.get_tdx_align_config()
            cfg["enabled"] = True
            cfg["lines"] = {k: (k in ("H", "3V", "5V")) for k in TDX_ALIGN_LINE_KEYS}
            if is_alt_modifier_active():
                sync_all_open_sbc_tdx_align(cfg, trigger_dlg=parent_win if isinstance(parent_win, SBCIntradayChartDialog) else None)
            else:
                self.apply_tdx_align_config(cfg, persist=True)
        act_tdx_short.triggered.connect(_preset_short)
        tdx_menu.addAction(act_tdx_short)

        theme_display = {
            "pitch_dark": "暗夜极黑 (OLED)",
            "deep_navy": "深海邃蓝 (Navy)",
            "pro_charcoal": "雅致炭灰 (Slate)",
        }.get(getattr(self, 'theme_mode', 'pitch_dark'), '暗夜极黑')
        act_theme = QAction(f"🎨 切换主题配色 [当前: {theme_display}] (T 键)", self)
        def _do_cycle_theme():
            modes = ["pitch_dark", "deep_navy", "pro_charcoal"]
            cur_idx = modes.index(self.theme_mode) if self.theme_mode in modes else 0
            next_t = modes[(cur_idx + 1) % len(modes)]
            if is_alt_modifier_active():
                sync_all_open_sbc_theme(next_t, trigger_dlg=parent_win if isinstance(parent_win, SBCIntradayChartDialog) else None)
            else:
                self.cycle_theme()
        act_theme.triggered.connect(_do_cycle_theme)
        menu.addAction(act_theme)

        # 5. 🔗 物理联动外部行情软件 (通达信/同花顺)
        if parent_win and hasattr(parent_win, '_trigger_linkage'):
            act_link = QAction(f"🔗 物理联动外部通达信/同花顺 (F 键)", self)
            act_link.triggered.connect(parent_win._trigger_linkage)
            menu.addAction(act_link)

        # 6. 📋 开关实时阶段日志
        if parent_win and hasattr(parent_win, '_toggle_log_panel'):
            act_log = QAction("📋 开关底部实时阶段与风控日志 (S 键)", self)
            act_log.triggered.connect(parent_win._toggle_log_panel)
            menu.addAction(act_log)

        # 7. 🪟 多屏幕智能网格平铺所有 SBC 窗口
        if parent_win and hasattr(parent_win, '_on_rearrange_windows_clicked'):
            from ats.ui.ats_window_manager import ATSWindowManager
            cur_sc = ATSWindowManager.get_instance().get_current_screen_count()
            act_rearrange_all = QAction(f"🪟 跨 {cur_sc} 屏自动均衡网格平铺 (Q 键)", self)
            def _do_rearrange_all_sbc():
                rearrange_all_sbc_windows(parent_win=parent_win, balance_across_screens=True)
            act_rearrange_all.triggered.connect(_do_rearrange_all_sbc)
            menu.addAction(act_rearrange_all)

            if cur_sc > 1:
                act_rearrange_local = QAction("🪟 就地平铺各屏幕已有窗口", self)
                def _do_rearrange_local_sbc():
                    rearrange_all_sbc_windows(parent_win=parent_win, balance_across_screens=False)
                act_rearrange_local.triggered.connect(_do_rearrange_local_sbc)
                menu.addAction(act_rearrange_local)

        # 7.1 📸 盯盘窗口快照管理 (每组3个持久化槽位)
        try:
            import run_sbc
            from ats.ui.ats_window_manager import ATSWindowManager
            cur_sc = ATSWindowManager.get_instance().get_current_screen_count()
            sbc_slots = run_sbc.get_launcher_snapshots_info(screen_count=cur_sc)

            snap_menu = menu.addMenu(f"📸 盯盘快照管理 ({cur_sc} 屏组)")
            snap_menu.setStyleSheet(menu.styleSheet())

            save_sub = snap_menu.addMenu(f"📍 保存当前快照 ({cur_sc} 屏组)")
            save_sub.setStyleSheet(menu.styleSheet())
            for s in (1, 2, 3):
                s_info = sbc_slots.get(s, {})
                s_lbl = f"📌 槽位 {s}: {s_info.get('time', '')} ({s_info.get('window_count', 0)}只标的)" if s_info.get("exists") else f"⚪ 槽位 {s}: [空 / 保存]"
                act_save = save_sub.addAction(s_lbl)
                act_save.triggered.connect(lambda checked=False, slot=s, sc=cur_sc: run_sbc.save_launcher_holdings_snapshot(slot=slot, screen_count=sc))

            restore_sub = snap_menu.addMenu(f"📂 加载快照 ({cur_sc} 屏组)")
            restore_sub.setStyleSheet(menu.styleSheet())
            for s in (1, 2, 3):
                s_info = sbc_slots.get(s, {})
                if s_info.get("exists"):
                    act_load = restore_sub.addAction(f"🟢 槽位 {s}: {s_info.get('time', '')} ({s_info.get('window_count', 0)}只标的)")
                    from ats.ui.sbc_launcher import SBCProcessManager
                    act_load.triggered.connect(lambda checked=False, slot=s, sc=cur_sc: SBCProcessManager.get_instance().launch_holdings_watcher(snapshot_idx=slot, screen_count=sc))
                else:
                    act_empty = restore_sub.addAction(f"⚪ 槽位 {s}: [空 / 未保存]")
                    act_empty.setEnabled(False)
        except Exception:
            pass

        menu.addSeparator()

        # 8. 🔄 重新拉取并刷新行情
        if parent_win and hasattr(parent_win, 'reload_chart'):
            act_refresh = QAction(f"🔄 刷新当前行情与走势 (F5 键)", self)
            act_refresh.triggered.connect(parent_win.reload_chart)
            menu.addAction(act_refresh)

        # 9. 🧹 清除缓存重刷 (支持单窗与 Alt 统一队列清理)
        if parent_win and hasattr(parent_win, '_on_clear_cache_clicked'):
            act_clear = QAction("🧹 清除当前标的行情缓存", self)
            act_clear.triggered.connect(parent_win._on_clear_cache_clicked)
            menu.addAction(act_clear)

            act_clear_all = QAction("🧹 统一队列清理所有窗口缓存 (Alt+清缓)", self)
            act_clear_all.triggered.connect(lambda: sync_all_open_sbc_clear_cache(trigger_dlg=parent_win if isinstance(parent_win, SBCIntradayChartDialog) else None))
            menu.addAction(act_clear_all)

        if pos is None:
            pos = QCursor.pos()
        if os.environ.get("PYTEST_CURRENT_TEST"):
            return
        menu.exec(pos)

    def _set_chart_snapshot(self, frame: pd.DataFrame, signals):
        """画布持有独立快照；行情和信号变更统一经 setter 发布新版本。"""
        self.df_intraday = frame.copy() if frame is not None else pd.DataFrame()
        if not self.df_intraday.empty:
            volumes = self._extract_intraday_bar_volumes(self.df_intraday)
            if len(volumes) == len(self.df_intraday):
                self.df_intraday["_bar_vol_computed"] = volumes
            # 🌟 通达信标准 BOLL 布林带 (N=20, P=2): MID=MA(C,20), UB=MID+2*STD(C,20), LB=MID-2*STD(C,20)
            if "close" in self.df_intraday.columns and "boll_mid" not in self.df_intraday.columns:
                c_series = self.df_intraday["close"].astype(float)
                self.df_intraday["boll_mid"] = c_series.rolling(20, min_periods=1).mean()
                b_std = c_series.rolling(20, min_periods=1).std(ddof=0).fillna(0.0)
                self.df_intraday["boll_upper"] = self.df_intraday["boll_mid"] + 2.0 * b_std
                self.df_intraday["boll_lower"] = self.df_intraday["boll_mid"] - 2.0 * b_std
        self.signals = [_chart_signal_snapshot(sig) for sig in (signals or [])]
        self._data_revision = getattr(self, "_data_revision", 0) + 1
        self._cached_times_token = None
        self._cached_kline_extremes_token = None
        self._cached_intraday_layout_token = None
        self._cached_kline_layout_token = None
        self._static_layer_token = None

    def _on_open_flash_tick(self):
        """兼容保留接口：由全局调度器 SBCGlobalFlashController 集中统一驱动"""
        self.update()

    def trigger_open_flash(self, price: float):
        """触发撮合成交/开盘价 10 秒慢闪红线 (高开) / 绿线 (反向低开) - 经由全局集中限流调度"""
        SBCGlobalFlashController.get_instance().request_flash(self, price)

    def set_data(self, df_intraday: pd.DataFrame, open_p: float = 0.0, vwap_p: float = 0.0, high_p: float = 0.0, low_p: float = 0.0, sell_min: float = 0.0, sell_max: float = 0.0, signals: list = None, period_mode: str = "1m"):
        self._set_chart_snapshot(df_intraday, signals)
        self.open_price = open_p
        self.vwap = vwap_p
        self.high_price = high_p
        self.low_price = low_p
        self.target_sell_min = sell_min
        self.target_sell_max = sell_max
        if getattr(self, '_last_period_mode', None) != period_mode or getattr(self, '_last_code', None) != getattr(self, 'code', None):
            self._zoom_start_idx = 0
            self._zoom_end_idx = -1
            self._is_right_anchored = True
            self._visible_bar_count = None
            self._last_period_mode = period_mode
            self._last_code = getattr(self, 'code', None)
            self.strategy_eval_result = None  # 切换周期或标的时重置策略测算结果
            self._last_eval_log_signature = None
            self._last_node_log_signature = None
        self.period_mode = period_mode
        self.update()

    def set_kline_data(self, df_kline: pd.DataFrame, open_p: float = 0.0, vwap_p: float = 0.0, high_p: float = 0.0, low_p: float = 0.0, sell_min: float = 0.0, sell_max: float = 0.0, signals: list = None, period_mode: str = "5m"):
        self._set_chart_snapshot(df_kline, signals)
        self.open_price = open_p
        self.vwap = vwap_p
        self.high_price = high_p
        self.low_price = low_p
        self.target_sell_min = sell_min
        self.target_sell_max = sell_max
        # 复用当前周期已算好的指标，只向进程共享缓存写入最新标量。
        self.channel_info = SBCIndicatorCache.from_frame(df_kline) or {}
        self.channel_info_code = str(getattr(self, "code", ""))
        self.channel_info_period = str(period_mode or "").lower()
        SBCIndicatorCache.put(self.channel_info_code, self.channel_info_period, self.channel_info)

        if getattr(self, '_last_period_mode', None) != period_mode or getattr(self, '_last_code', None) != getattr(self, 'code', None):
            self._zoom_start_idx = 0
            self._zoom_end_idx = -1
            self._is_right_anchored = True
            self._visible_bar_count = None
            self._last_period_mode = period_mode
            self._last_code = getattr(self, 'code', None)
            self.strategy_eval_result = None  # 切换周期或标的时重置策略测算结果
            self._last_eval_log_signature = None
            self._last_node_log_signature = None
        self.period_mode = period_mode
        self.update()

    def paintEvent(self, event):
        painter = QPainter(self)
        try:
            self._signal_hit_boxes = []
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)

            w = self.width()
            h = self.height()

            theme = SBC_THEMES.get(getattr(self, "theme_mode", "pitch_dark"), SBC_THEMES["pitch_dark"])
            painter.fillRect(0, 0, w, h, theme["bg_color"])

            margin_left = self.MARGIN_LEFT
            margin_right = self.MARGIN_RIGHT
            margin_top = self.MARGIN_TOP
            margin_bottom = self.MARGIN_BOTTOM

            chart_w = w - margin_left - margin_right
            chart_h = h - margin_top - margin_bottom

            if chart_w <= 10 or chart_h <= 10:
                return

            painter.setPen(QPen(theme["border_color"], 1))
            painter.drawRect(margin_left, margin_top, chart_w, chart_h)

            if self.df_intraday is None or self.df_intraday.empty:
                self._draw_auction_overlay(painter, margin_left, margin_top, chart_w)
                painter.setPen(QPen(QColor("#888899"), 1))
                painter.setFont(QFont("Microsoft YaHei", 10))
                painter.drawText(self.rect(), Qt.AlignmentFlag.AlignCenter, f"⏳ 正在加载 [{self.period_mode}] 行情走势图...")
                return

            self._draw_chart_static_layer(painter, margin_left, margin_top, chart_w, chart_h)
            self._draw_auction_overlay(painter, margin_left, margin_top, chart_w)

            # 3. 🔍 顶层绘制鼠标左键框选放大矩形遮罩 (Rubberband Box Zoom)
            if getattr(self, '_is_box_zooming', False) and self._box_zoom_origin and self._box_zoom_current:
                x1 = min(self._box_zoom_origin.x(), self._box_zoom_current.x())
                x2 = max(self._box_zoom_origin.x(), self._box_zoom_current.x())
                y1 = min(self._box_zoom_origin.y(), self._box_zoom_current.y())
                y2 = max(self._box_zoom_origin.y(), self._box_zoom_current.y())

                rx = max(margin_left, x1)
                rw = max(1, min(margin_left + chart_w, x2) - rx)
                ry = max(margin_top, y1)
                rh = max(1, min(margin_top + chart_h, y2) - ry)

                # 估算框选涵盖的 K 棒数量
                df_view, start_i, end_i = self._get_visible_slice()
                vis_n = len(df_view)
                sel_n = max(1, int(round((rw / max(1.0, float(chart_w))) * vis_n))) if vis_n > 0 else 1

                box_rect = QRect(int(rx), int(ry), int(rw), int(rh))
                painter.setPen(QPen(QColor("#00E5FF"), 1.2, Qt.PenStyle.DashLine))
                painter.setBrush(QBrush(QColor(0, 229, 255, 35)))
                painter.drawRect(box_rect)

                # 框选角标提示
                lbl_tip = f"🔍 选定: {sel_n} 根 [松开放大]"
                painter.setFont(QFont("Microsoft YaHei", 8, QFont.Weight.Bold))
                painter.setPen(QPen(QColor("#FFFFFF")))
                painter.setBrush(QBrush(QColor("#00384d")))
                tag_y = max(4, int(ry - 18))
                painter.drawRoundedRect(int(rx), tag_y, 130, 16, 2, 2)
                painter.drawText(int(rx + 4), tag_y + 12, lbl_tip)

            # 4. 🎯 十字查价星与选择位置价格 (对齐 TDX：鼠标悬停无需点击实时显示选择位置价格与当时情况，同时兼容双击/按键锁定)
            c_info = self._coord_info if getattr(self, '_coord_info', {}).get("ready") else {}
            hover_pos = getattr(self, '_hover_pos', None)
            is_locked_cross = getattr(self, '_crosshair_active', False) and getattr(self, '_crosshair_idx', -1) >= 0

            # 判定鼠标当前是否悬停在主图或副图有效区域
            is_hovering_chart = False
            if hover_pos is not None and c_info and not getattr(self, '_is_panning', False) and not getattr(self, '_is_right_panning', False) and not getattr(self, '_is_box_zooming', False):
                ml = c_info["margin_left"]
                mt = c_info["margin_top"]
                cw = c_info["chart_w"]
                mh = c_info["main_h"]
                vh = c_info.get("vol_h", 0)
                mx = hover_pos.x()
                my = hover_pos.y()
                if (ml <= mx <= ml + cw + 4) and (mt <= my <= mt + mh + vh + 10):
                    is_hovering_chart = True

            show_crosshair = bool(c_info) and (is_hovering_chart or is_locked_cross)
            if show_crosshair:
                ml = c_info["margin_left"]
                mt = c_info["margin_top"]
                cw = c_info["chart_w"]
                mh = c_info["main_h"]
                min_p = c_info["min_p"]
                max_p = c_info["max_p"]
                times = c_info.get("times", [])
                total_times = len(times)
                b_step = c_info.get("bar_step")
                is_kline = c_info.get("is_kline", False)

                idx_hover = -1
                hx = -1.0
                hy = -1.0
                p_hover = 0.0

                if is_hovering_chart and hover_pos is not None:
                    # 鼠标悬停实时跟随模式 (无需点击，对齐通达信)
                    mx = hover_pos.x()
                    my = hover_pos.y()
                    if total_times > 0:
                        if is_kline and b_step and b_step > 0:
                            idx_hover = max(0, min(total_times - 1, int((mx - ml) / float(b_step))))
                            hx = ml + (idx_hover + 0.5) * b_step
                        else:
                            cw_use = float(c_info.get("active_chart_w", cw))
                            idx_hover = max(0, min(total_times - 1, int(round(((mx - ml) / max(1.0, cw_use)) * (total_times - 1)))))
                            hx = ml + (idx_hover / max(1, total_times - 1)) * cw_use

                    # 计算鼠标当前位置的选择价格 (对齐 TDX)
                    if mt <= my <= mt + mh:
                        hy = float(my)
                        p_hover = max_p - ((hy - mt) / max(1e-4, mh)) * (max_p - min_p)
                    else:
                        hy = float(my)
                        closes_arr = c_info.get("closes") if is_kline else c_info.get("prices")
                        if closes_arr is not None and 0 <= idx_hover < len(closes_arr):
                            p_hover = float(closes_arr[idx_hover])
                        else:
                            p_hover = (min_p + max_p) / 2.0
                elif is_locked_cross:
                    # 键盘漫游/双击锁定模式
                    idx_hover = max(0, min(total_times - 1, self._crosshair_idx)) if total_times > 0 else -1
                    if idx_hover >= 0:
                        if is_kline and b_step and b_step > 0:
                            hx = ml + (idx_hover + 0.5) * b_step
                        else:
                            cw_use = float(c_info.get("active_chart_w", cw))
                            hx = ml + (idx_hover / max(1, total_times - 1)) * cw_use
                        closes_arr = c_info.get("closes") if is_kline else c_info.get("prices")
                        if closes_arr is not None and 0 <= idx_hover < len(closes_arr):
                            p_hover = float(closes_arr[idx_hover])
                            p_ratio = (p_hover - min_p) / max(1e-4, max_p - min_p)
                            hy = mt + mh - p_ratio * mh
                        else:
                            p_hover = (min_p + max_p) / 2.0
                            hy = mt + mh / 2.0

                cross_bottom = self.height() - self.MARGIN_BOTTOM
                if idx_hover >= 0 and ml <= hx <= (ml + cw + 4):
                    # ① 十字虚线 (横虚线穿过选择位置，竖虚线对齐 Bar 贯穿主副图)
                    painter.setPen(QPen(QColor("#5c6b94"), 1, Qt.PenStyle.DashLine))
                    if mt <= hy <= cross_bottom:
                        painter.drawLine(int(ml), int(hy), int(ml + cw), int(hy))
                    painter.drawLine(int(hx), int(mt), int(hx), int(cross_bottom))

                    # ② 右侧 Y 轴选择位置价格高亮方框 (对齐 TDX 灰白底黑色粗体胶囊)
                    if mt <= hy <= mt + mh + 4:
                        tag_w = 54
                        tag_h = 17
                        tag_y = max(mt, min(mt + mh - tag_h, int(hy - tag_h / 2)))
                        painter.setPen(QPen(QColor("#00E5FF"), 1.2))
                        painter.setBrush(QBrush(QColor("#E2E8F0")))  # TDX 灰白明亮底色
                        painter.drawRoundedRect(int(ml + cw + 2), tag_y, tag_w, tag_h, 2, 2)

                        painter.setFont(QFont("Consolas", 8, QFont.Weight.Bold))
                        painter.setPen(QPen(QColor("#0F172A")))  # 醒目黑色粗体
                        painter.drawText(QRect(int(ml + cw + 2), tag_y, tag_w, tag_h), Qt.AlignmentFlag.AlignCenter, f"{p_hover:.2f}")

                    # ③ 底部 X 轴时间/日期对齐标签 (实时对齐)
                    if times and 0 <= idx_hover < len(times):
                        t_str = str(times[idx_hover])
                        if len(t_str) > 12:
                            t_str = t_str[-14:]  # 截取 MM-DD HH:MM 或 HH:MM:SS
                        t_w = max(54, len(t_str) * 7 + 8)
                        t_x = max(ml, min(ml + cw - t_w, int(hx - t_w / 2)))
                        painter.setPen(QPen(QColor("#8899bb"), 1))
                        painter.setBrush(QBrush(QColor("#181d2a")))
                        painter.drawRoundedRect(t_x, int(cross_bottom + 2), t_w, 16, 2, 2)
                        painter.setFont(QFont("Consolas", 7))
                        painter.setPen(QPen(QColor("#ccddee")))
                        painter.drawText(t_x + 4, int(cross_bottom + 14), t_str)

                    # ④ 🌟 通达信同款【当时情况详情数据 HUD 看板】(操盘手明确要求：没有双击点击K线不要显示详情图遮挡走势，双击锁定才显示，鼠标移开自动关闭)
                    if is_locked_cross:
                        hud_w = 268
                        hud_h = 96 if is_kline else 84
                        # 避让算法：光标在图表右半区，看板悬浮在左上角；光标在左半区，看板悬浮在右上角
                        if hx > (ml + cw * 0.52):
                            hud_x = int(ml + 8)
                        else:
                            hud_x = int(ml + cw - hud_w - 8)
                        hud_y = int(mt + 8)

                        painter.setPen(QPen(QColor("#38bdf8"), 1.2))
                        painter.setBrush(QBrush(QColor(11, 14, 23, 238)))
                        painter.drawRoundedRect(hud_x, hud_y, hud_w, hud_h, 4, 4)

                        cur_code = getattr(self, 'code', '') or ''
                        cur_name = resolve_stock_name(cur_code) if cur_code else ''
                        time_val = str(times[idx_hover]) if 0 <= idx_hover < len(times) else ''

                        # 行 1: 标的代码名称与周期时间
                        painter.setFont(QFont("Microsoft YaHei", 8, QFont.Weight.Bold))
                        painter.setPen(QPen(QColor("#FBBF24")))
                        painter.drawText(hud_x + 8, hud_y + 16, f"[{self.period_mode.upper()}] {cur_code} {cur_name}")
                        painter.setFont(QFont("Consolas", 7))
                        painter.setPen(QPen(QColor("#94A3B8")))
                        painter.drawText(hud_x + hud_w - len(time_val) * 7 - 8, hud_y + 16, time_val)

                        if is_kline:
                            # K 线模式数据行
                            o_val = float(c_info["opens"][idx_hover]) if 0 <= idx_hover < len(c_info.get("opens", [])) else p_hover
                            h_val = float(c_info["highs"][idx_hover]) if 0 <= idx_hover < len(c_info.get("highs", [])) else p_hover
                            l_val = float(c_info["lows"][idx_hover]) if 0 <= idx_hover < len(c_info.get("lows", [])) else p_hover
                            c_val = float(c_info["closes"][idx_hover]) if 0 <= idx_hover < len(c_info.get("closes", [])) else p_hover
                            prev_c = float(c_info["closes"][idx_hover - 1]) if (idx_hover > 0 and len(c_info.get("closes", [])) > idx_hover - 1) else o_val
                            d_chg = c_val - prev_c
                            p_chg = (d_chg / max(1e-4, prev_c)) * 100.0
                            amp = ((h_val - l_val) / max(1e-4, prev_c)) * 100.0
                            v_val = float(c_info["vols"][idx_hover]) if 0 <= idx_hover < len(c_info.get("vols", [])) else 0.0

                            pct_col = QColor("#FF4444") if d_chg > 0.001 else (QColor("#00FF88") if d_chg < -0.001 else QColor("#F1F5F9"))
                            v_str = f"{v_val / 10000.0:.2f}万手" if v_val >= 10000 else f"{int(v_val)}手"

                            painter.setFont(QFont("Consolas", 8))
                            # 行 2: 开盘与最高
                            painter.setPen(QPen(QColor("#CBD5E1")))
                            painter.drawText(hud_x + 8, hud_y + 35, f"开: {o_val:.2f}")
                            painter.drawText(hud_x + 138, hud_y + 35, f"高: {h_val:.2f}")

                            # 行 3: 最低与收盘
                            painter.drawText(hud_x + 8, hud_y + 53, f"低: {l_val:.2f}")
                            painter.setPen(QPen(pct_col))
                            painter.drawText(hud_x + 138, hud_y + 53, f"收: {c_val:.2f}")

                            # 行 4: 涨跌额/幅与振幅
                            sign = "+" if d_chg > 0 else ""
                            painter.drawText(hud_x + 8, hud_y + 71, f"涨跌: {sign}{d_chg:.2f} ({sign}{p_chg:.2f}%)")
                            painter.setPen(QPen(QColor("#CBD5E1")))
                            painter.drawText(hud_x + 185, hud_y + 71, f"振: {amp:.2f}%")

                            # 行 5: 成交量与通道轨线
                            ch_str = ""
                            ch_up_arr = c_info.get("ch_up", [])
                            ch_mid_arr = c_info.get("ch_mid", [])
                            ch_dn_arr = c_info.get("ch_dn", [])
                            if isinstance(ch_up_arr, (list, np.ndarray)) and 0 <= idx_hover < len(ch_up_arr):
                                c_u = float(ch_up_arr[idx_hover])
                                c_d = float(ch_dn_arr[idx_hover]) if idx_hover < len(ch_dn_arr) else 0.0
                                if c_u > 0 and c_d > 0:
                                    ch_str = f"上{c_u:.2f}/下{c_d:.2f}"
                            painter.drawText(hud_x + 8, hud_y + 89, f"量: {v_str}")
                            if ch_str:
                                painter.setPen(QPen(QColor("#38BDF8")))
                                painter.drawText(hud_x + 138, hud_y + 89, f"通道: {ch_str}")
                        else:
                            # 分时模式数据行
                            cur_p = float(c_info["prices"][idx_hover]) if 0 <= idx_hover < len(c_info.get("prices", [])) else p_hover
                            cur_vwap = float(c_info["vwaps"][idx_hover]) if 0 <= idx_hover < len(c_info.get("vwaps", [])) else 0.0
                            base_op = float(c_info.get("open_price", 0.0)) or (float(c_info["prices"][0]) if c_info.get("prices") else cur_p)
                            d_chg = cur_p - base_op
                            p_chg = (d_chg / max(1e-4, base_op)) * 100.0
                            disp = ((cur_p - cur_vwap) / max(1e-4, cur_vwap)) * 100.0 if cur_vwap > 0 else 0.0
                            v_val = float(c_info["vols"][idx_hover]) if 0 <= idx_hover < len(c_info.get("vols", [])) else 0.0
                            v_str = f"{v_val / 10000.0:.2f}万手" if v_val >= 10000 else f"{int(v_val)}手"

                            pct_col = QColor("#FF4444") if d_chg > 0.001 else (QColor("#00FF88") if d_chg < -0.001 else QColor("#F1F5F9"))
                            painter.setFont(QFont("Consolas", 8))
                            # 行 2: 分时价与 VWAP 均价
                            painter.setPen(QPen(pct_col))
                            painter.drawText(hud_x + 8, hud_y + 35, f"现价: {cur_p:.2f}")
                            painter.setPen(QPen(QColor("#FBBF24")))
                            painter.drawText(hud_x + 138, hud_y + 35, f"均价: {cur_vwap:.2f}")

                            # 行 3: 涨跌幅与偏离度
                            sign = "+" if d_chg > 0 else ""
                            painter.setPen(QPen(pct_col))
                            painter.drawText(hud_x + 8, hud_y + 54, f"涨跌: {sign}{d_chg:.2f} ({sign}{p_chg:.2f}%)")
                            disp_col = QColor("#FF4444") if disp > 0 else QColor("#00FF88")
                            painter.setPen(QPen(disp_col))
                            painter.drawText(hud_x + 160, hud_y + 54, f"偏离: {disp:+.2f}%")

                            # 行 4: 成交量
                            painter.setPen(QPen(QColor("#CBD5E1")))
                            painter.drawText(hud_x + 8, hud_y + 73, f"成交量: {v_str}")

                            # 行 5 (可选): 对齐 TDX 光标读数
                            tdx_curves_hud = c_info.get("tdx_curves") or {}
                            if tdx_curves_hud and getattr(self, "tdx_align_enabled", True):
                                lines_cfg_hud = getattr(self, "tdx_align_lines", {}) or {}
                                tdx_parts = []
                                for lk in ("3V", "5V", "10V", "20V"):
                                    if not lines_cfg_hud.get(lk, True):
                                        continue
                                    arr_lk = tdx_curves_hud.get(lk)
                                    if arr_lk is not None and 0 <= idx_hover < len(arr_lk):
                                        val_lk = float(arr_lk[idx_hover])
                                        if np.isfinite(val_lk) and val_lk > 0.001:
                                            tdx_parts.append(f"{lk}:{val_lk:.2f}")
                                if tdx_parts:
                                    painter.setFont(QFont("Consolas", 7, QFont.Weight.Bold))
                                    painter.setPen(QPen(QColor("#FACC15")))
                                    painter.drawText(hud_x + 8, hud_y + 82, " ".join(tdx_parts))

            # 5. 🔍 局部缩放状态提示 (默认彻底隐藏不遮挡任何内容，仅当鼠标移至右上角时展开悬浮气泡)
            if self._is_zoomed() and self._coord_info.get("ready"):
                ml = self._coord_info["margin_left"]
                mt = self._coord_info["margin_top"]
                cw = self._coord_info["chart_w"]
                c_hover = getattr(self, '_hover_pos', None)
                is_hover_top_right = (c_hover is not None and (ml + cw - 120 <= c_hover.x() <= ml + cw + 40) and (mt <= c_hover.y() <= mt + 28))

                if is_hover_top_right:
                    df_v, s_i, e_i = self._get_visible_slice()
                    zoom_tip = f"🔍 局部: {len(df_v)}/{len(self.df_intraday)} 根 [左键平移 | Shift框选 | 滚轮缩放 | 右键重置]"
                    painter.setFont(QFont("Microsoft YaHei", 8))
                    painter.setPen(QPen(QColor("#00E5FF"), 1))
                    painter.setBrush(QBrush(QColor(12, 18, 30, 240)))
                    tip_w = 340
                    tip_x = int(ml + cw - tip_w)
                    painter.drawRoundedRect(tip_x, int(mt + 4), tip_w, 20, 3, 3)
                    painter.setPen(QPen(QColor("#00E5FF")))
                    painter.drawText(tip_x + 8, int(mt + 18), zoom_tip)

            # 13. 🌟 按 Q 重排时的上涨窗口轮转红色慢闪边框 (2秒一次，闪3次，极限性能模式)
            if getattr(self, "_is_rearrange_flashing", False):
                alpha = getattr(self, "_rearrange_flash_alpha", 0)
                if alpha > 0:
                    painter.save()
                    pen = QPen(QColor(255, 23, 68, alpha), 3.0)
                    painter.setPen(pen)
                    painter.setBrush(Qt.BrushStyle.NoBrush)
                    painter.drawRoundedRect(2, 2, self.width() - 4, self.height() - 4, 3, 3)
                    painter.restore()
        finally:
            painter.end()

    def _resolve_host_dialog(self, method_name: str):
        """沿父级链解析具备指定联动方法的宿主对话框，兼容 QSplitter 等中间容器托管"""
        for attr in ("parent_dialog", "dialog"):
            candidate = getattr(self, attr, None)
            if candidate is not None and hasattr(candidate, method_name):
                return candidate
        curr = self.parent()
        while curr is not None:
            if hasattr(curr, method_name):
                return curr
            curr = curr.parent() if hasattr(curr, "parent") else None
        win = self.window() if hasattr(self, "window") else None
        if win is not None and hasattr(win, method_name):
            return win
        return None

    def _on_auction_close_btn_clicked(self):
        """响应点击集合竞价左侧的小关闭按钮 (支持 Alt+点击 联动关闭所有窗口竞价图)"""
        is_alt = is_alt_modifier_active()
        if is_alt:
            dlg = self._resolve_host_dialog("set_all_sbc_auction_visible")
            if dlg is not None:
                dlg.set_all_sbc_auction_visible(False)
                return
        self.show_auction_chart = False
        if getattr(self, 'btn_close_auction', None):
            self.btn_close_auction.hide()
        self.update()

    def _draw_auction_overlay(self, painter, left, top, width):
        if not getattr(self, "show_auction_chart", True):
            if getattr(self, 'btn_close_auction', None):
                self.btn_close_auction.hide()
            return
        samples = getattr(self, "auction_samples", [])
        if not samples:
            if getattr(self, 'btn_close_auction', None):
                self.btn_close_auction.hide()
            return
        latest = samples[-1]
        finalized = latest.get("kind") == "auction_open"
        color = QColor("#00e5ff" if finalized else "#ffbb55")
        panel_w = min(320, max(160, width - 20))
        x, y = int(left + width - panel_w - 8), int(top + 6)

        # ⚡ 动态对齐更新集合竞价关闭按钮位置 (停靠在面板左上角)
        if getattr(self, 'btn_close_auction', None):
            self.btn_close_auction.move(x + 5, y + 4)
            if not self.btn_close_auction.isVisible():
                self.btn_close_auction.show()
            self.btn_close_auction.raise_()

        painter.save()
        try:
            painter.fillRect(x, y, panel_w, 74, QColor(12, 18, 30, 235))
            painter.setPen(QPen(color, 1))
            painter.setFont(QFont("Microsoft YaHei", 9))
            title = "09:25 成交/开盘" if finalized else "虚拟撮合（未成交）"
            # 向右预留 22px，给左侧的小关闭按钮留出舒适空间
            painter.drawText(x + 24, y + 16, f"{title} {float(latest['price']):.2f}")
            values = [float(item["price"]) for item in samples]
            low, high = min(values), max(values)
            span = max(high - low, max(values[-1] * 0.001, 0.01))
            path = QPainterPath()
            for i, value in enumerate(values):
                minute = samples[i]["time_only"]
                offset = int(minute[:2]) * 60 + int(minute[3:]) - 555
                px = x + 6 + max(0, min(14, offset)) / 14.0 * (panel_w - 12)
                py = y + 50 - (value - low) / span * 26
                if i == 0:
                    path.moveTo(px, py)
                else:
                    path.lineTo(px, py)
                painter.drawEllipse(QPointF(px, py), 2, 2)
            painter.setBrush(Qt.BrushStyle.NoBrush)
            painter.drawPath(path)
            painter.drawText(x + 6, y + 68, "09:15 → 09:25 撮合轨迹，不作为分钟成交线")
        finally:
            painter.restore()

    def _draw_chart_static_layer(self, painter, margin_left, margin_top, chart_w, chart_h):
        """行情/布局变化才重建静态图层；十字线和框选仍逐次绘制。"""
        scalar_keys = ("code", "period_mode", "_data_revision", "_zoom_start_idx", "_zoom_end_idx",
                       "_is_right_anchored", "_visible_bar_count", "selected_trade_id", "_vol_mode",
                       "open_price", "vwap", "high_price", "low_price", "target_sell_min", "target_sell_max",
                       "channel_overlay_enabled", "auto_eval_enabled", "market_phase", "auction_price", "show_gap_channels", "theme_mode", "show_boll", "show_info_hud",
                       "tdx_align_enabled", "tdx_align_show_trend")
        object_keys = ("channel_info", "multi_vwap_snapshot", "strategy_eval_result", "amplitude_info", "auction_samples",
                       "tdx_align_lines", "tdx_daily_pv_history")
        ratio = self.devicePixelRatioF()
        token = (self.width(), self.height(), ratio, self.font().toString(),
                 tuple(getattr(self, key, None) for key in scalar_keys),
                 tuple(repr(getattr(self, key, None)) for key in object_keys))
        if getattr(self, "_static_layer_token", None) != token:
            layer = QPixmap(math.ceil(self.width() * ratio), math.ceil(self.height() * ratio))
            layer.setDevicePixelRatio(ratio)
            layer.fill(Qt.GlobalColor.transparent)
            layer_painter = QPainter(layer)
            try:
                layer_painter.setRenderHint(QPainter.RenderHint.Antialiasing)
                layer_painter.setFont(self.font())
                if self.period_mode in ("5m", "15m", "30m", "60m", "day", "2d", "2k", "3k", "week", "month"):
                    self._paint_kline(layer_painter, margin_left, margin_top, chart_w, chart_h)
                else:
                    self._paint_intraday(layer_painter, margin_left, margin_top, chart_w, chart_h)
                self._draw_amplitude_hud(layer_painter, margin_left, margin_top, chart_w, chart_h)
            finally:
                layer_painter.end()
            self._static_layer = layer
            self._static_hit_boxes = list(self._signal_hit_boxes)
            self._static_layer_token = token
        else:
            self._signal_hit_boxes = list(self._static_hit_boxes)
        painter.drawPixmap(0, 0, self._static_layer)

    def _paint_intraday(self, painter: QPainter, margin_left: int, margin_top: int, chart_w: int, chart_h: int):
        self._channel_box_h = 0
        df_view, start_i, end_i = self._get_visible_slice()
        if df_view.empty:
            return

        # 🛡️ 过滤无效时间戳与 NaN index 脏行
        if df_view.index.isna().any() or (df_view.index.astype(str) == "nan").any():
            valid_idx_mask = df_view.index.notna() & (df_view.index.astype(str) != "nan") & (df_view.index.astype(str).str.strip() != "")
            df_view = df_view[valid_idx_mask]
            if df_view.empty:
                return

        prices = df_view['close'].astype(float).values if 'close' in df_view.columns else []
        vwaps = df_view['vwap'].astype(float).values if 'vwap' in df_view.columns else []
        times = list(df_view.index.astype(str))

        if len(prices) == 0:
            return

        # 多日分时折线只连接 close，首分钟内的高开可能因此消失；单独保留今日首根 OHLC。
        opening_bar = None
        today_str = datetime.now().strftime("%Y-%m-%d")
        full_frame = getattr(self, "df_intraday", None)
        if full_frame is not None and not full_frame.empty:
            full_start_idx = None
            if "date" in full_frame.columns:
                full_dates = full_frame["date"].astype(str).str[:10].to_numpy()
                today_positions = np.flatnonzero(full_dates == today_str)
                if len(today_positions):
                    full_start_idx = int(today_positions[0])
            elif self.period_mode == "1m" and start_i == 0:
                full_start_idx = 0

            if full_start_idx is not None and start_i <= full_start_idx <= end_i:
                full_start_label = str(full_frame.index[full_start_idx])
                visible_positions = np.flatnonzero(df_view.index.astype(str).to_numpy() == full_start_label)
                if len(visible_positions):
                    row = df_view.iloc[int(visible_positions[0])]
                    try:
                        bar_open = float(row.get("open", 0.0))
                        bar_close = float(row.get("close", 0.0))
                        bar_high = float(row.get("high", max(bar_open, bar_close)))
                        bar_low = float(row.get("low", min(bar_open, bar_close)))
                        if all(np.isfinite(v) and v > 0.001 for v in (bar_open, bar_close)):
                            if not np.isfinite(bar_high) or bar_high <= 0.001:
                                bar_high = max(bar_open, bar_close)
                            if not np.isfinite(bar_low) or bar_low <= 0.001:
                                bar_low = min(bar_open, bar_close)
                            bar_high = max(bar_high, bar_open, bar_close)
                            bar_low = min(bar_low, bar_open, bar_close)
                            opening_bar = {
                                "idx": int(visible_positions[0]), "open": bar_open,
                                "close": bar_close, "high": bar_high, "low": bar_low,
                            }
                    except (TypeError, ValueError):
                        opening_bar = None

        p_dec = 3 if is_fund_or_etf(getattr(self, "code", "")) else 2
        min_valid_p = 0.001 if p_dec == 3 else 1.0
        op_ref = self.open_price if self.open_price > min_valid_p else (prices[0] if len(prices) > 0 else 10.0)

        cur_hm = datetime.now().strftime("%H:%M")
        is_auction_time = ("09:15" <= cur_hm < "09:30")
        m_phase = str(getattr(self, "market_phase", ""))
        auction_samples = getattr(self, "auction_samples", [])
        raw_auc_p = float(getattr(self, "auction_price", 0.0) or 0.0)
        if raw_auc_p <= 0.001 and auction_samples:
            try:
                raw_auc_p = float(auction_samples[-1].get("price", 0.0) or 0.0)
            except Exception:
                pass

        # 判定是否处于集合竞价阶段 (覆盖 09:15~09:30、auction_* 标记、或竞价样本有效)
        auction_active = m_phase.startswith("auction_") or (is_auction_time and (raw_auc_p > 0.001 or bool(auction_samples)))
        auction_finalized = (m_phase == "auction_open") or (cur_hm >= "09:25" and auction_active)

        if auction_active:
            # 竞价主图仍是历史成交线，不能用当天撮合/报价作为历史涨幅基准。
            history_open = float(df_view.iloc[0].get("open", prices[0]))
            op_ref = history_open if np.isfinite(history_open) and history_open > 0 else float(prices[0])

        multi_vwap = getattr(self, "multi_vwap_snapshot", None)
        # 🌟 真实价格候选收集：严格基于可视区间有效价格
        all_cands = []
        for p in prices:
            if p > 0.001 and np.isfinite(p):
                all_cands.append(float(p))
        for v in vwaps:
            if v > 0.001 and np.isfinite(v):
                all_cands.append(float(v))
        if opening_bar:
            for key in ("open", "high", "low", "close"):
                value = opening_bar[key]
                if op_ref <= 0.01 or op_ref * 0.5 <= value <= op_ref * 2.0:
                    all_cands.append(value)
        if op_ref > 0.001:
            all_cands.append(float(op_ref))

        # 🌟 集合竞价最新虚拟撮合价纳入 Y 轴候选 (如果竞价大幅高开/低开，自动舒展 Y 轴包容该虚拟水平线)
        if auction_active and raw_auc_p > 0.001 and np.isfinite(raw_auc_p):
            if op_ref > 0.01:
                if op_ref * 0.60 <= raw_auc_p <= op_ref * 1.50:
                    all_cands.append(float(raw_auc_p))
            else:
                all_cands.append(float(raw_auc_p))

        # 仅在非竞价且实盘交易时，才纳入日线/通道/目标等外部参考位，并严格增加合理性门禁
        tdx_overlay = self._get_tdx_align_overlay()
        tdx_lines_cfg = getattr(self, "tdx_align_lines", {}) or {}
        if not auction_active:
            if tdx_overlay is not None:
                for key in ("3V", "5V", "10V", "20V"):
                    if not tdx_lines_cfg.get(key, True):
                        continue
                    if getattr(self, "tdx_align_show_trend", True):
                        arr_c = tdx_overlay.curves.get(key)
                        if arr_c is not None and len(arr_c) > start_i:
                            seg = np.asarray(arr_c[start_i:end_i + 1], dtype=float)
                            valid_seg = seg[np.isfinite(seg) & (seg > 0.001)]
                            if valid_seg.size > 0:
                                for cand_v in (float(np.min(valid_seg)), float(np.max(valid_seg))):
                                    if op_ref <= 0.01 or (op_ref * 0.5 <= cand_v <= op_ref * 2.0):
                                        all_cands.append(cand_v)
                    else:
                        cand_v = float(tdx_overlay.latest_values.get(key, 0.0) or 0.0)
                        if cand_v > 0.001 and (op_ref <= 0.01 or (op_ref * 0.5 <= cand_v <= op_ref * 2.0)):
                            all_cands.append(cand_v)
            if multi_vwap is not None:
                for name in ("vwap_1d", "vwap_5d", "vwap_10d"):
                    value = getattr(multi_vwap, name, None)
                    if value is not None and value > 0.001 and (op_ref <= 0.01 or (op_ref * 0.5 <= value <= op_ref * 2.0)):
                        all_cands.append(float(value))
            if 0 < self.high_price and (op_ref <= 0.01 or (op_ref * 0.5 <= self.high_price <= op_ref * 2.0)):
                all_cands.append(float(self.high_price))
            if 0 < self.low_price and (op_ref <= 0.01 or (op_ref * 0.5 <= self.low_price <= op_ref * 2.0)):
                all_cands.append(float(self.low_price))
            if 0 < self.target_sell_min and (op_ref <= 0.01 or (op_ref * 0.5 <= self.target_sell_min <= op_ref * 2.0)):
                all_cands.append(float(self.target_sell_min))
            if self.signals:
                for sig in self.signals:
                    if self._map_signal_to_visible_index(sig, df_view, start_i, end_i) is not None:
                        sig_p = float(sig.get("price", 0.0) if isinstance(sig, dict) else getattr(sig, "price", 0.0))
                        if sig_p > 0.001 and (op_ref <= 0.01 or (op_ref * 0.5 <= sig_p <= op_ref * 2.0)):
                            all_cands.append(sig_p)

        if not all_cands:
            all_cands = [op_ref if op_ref > 0 else 10.0]

        # 🛡️ 稳健离群毛刺价格统计学防御 (防止错位脏数据撑爆 Y 轴坐标系)
        if len(all_cands) >= 5:
            med_cands = float(np.median(all_cands))
            if med_cands > 0.1:
                p_min_real = min(prices) if len(prices) > 0 else med_cands
                p_max_real = max(prices) if len(prices) > 0 else med_cands
                lower_bound = min(p_min_real * 0.95, med_cands * 0.60)
                upper_bound = max(p_max_real * 1.05, med_cands * 1.50)
                filtered_cands = [c for c in all_cands if lower_bound <= c <= upper_bound]
                if filtered_cands:
                    all_cands = filtered_cands

        raw_min = min(all_cands)
        raw_max = max(all_cands)
        raw_span = max(1e-4, raw_max - raw_min)

        # 💡 顶部预留 7% 安全缓冲区，底部预留 5% 缓冲区，走势线最高点与最低点永远温和舒展，绝不触顶被遮挡！
        min_p = max(0.01, raw_min - raw_span * 0.05)
        max_p = raw_max + raw_span * 0.07
        if max_p <= min_p:
            max_p = min_p + 1.0

        p_range = max_p - min_p

        vol_mode = getattr(self, '_vol_mode', 'normal')
        if vol_mode == "collapsed":
            main_h = chart_h
            vol_h = 0
            vol_top = margin_top + chart_h
        elif vol_mode == "expanded":
            main_h = int(chart_h * 0.40)
            gap = int(chart_h * 0.05)
            vol_top = margin_top + main_h + gap
            vol_h = chart_h - main_h - gap
        else:  # "normal" 默认正常
            main_h = int(chart_h * 0.74)
            gap = int(chart_h * 0.04)
            vol_top = margin_top + main_h + gap
            vol_h = chart_h - main_h - gap

        # 🌟 操盘手实操优化：分时走势图右侧预留空白 (对齐 K 线图 RIGHT_PAD)，避免走势线末端与右侧开盘/现价标签重叠
        RIGHT_PAD_RATIO = 0.05
        right_pad_px = max(26, min(48, int(chart_w * RIGHT_PAD_RATIO)))
        active_chart_w = max(10, chart_w - right_pad_px)
        vols_intraday = self._extract_intraday_bar_volumes(df_view)

        self._coord_info = {
            "ready": True,
            "is_kline": False,
            "min_p": min_p,
            "max_p": max_p,
            "margin_left": margin_left,
            "margin_top": margin_top,
            "chart_w": chart_w,
            "active_chart_w": active_chart_w,
            "main_h": main_h,
            "vol_h": vol_h,
            "vol_top": vol_top,
            "vol_mode": vol_mode,
            "times": times,
            "prices": prices,
            "vwaps": vwaps,
            "vols": vols_intraday,
            "open_price": op_ref,
            "n_items": len(prices),
            "tdx_curves": (
                {k: np.asarray(tdx_overlay.curves[k][start_i:end_i + 1], dtype=float) for k in tdx_overlay.curves}
                if tdx_overlay is not None else {}
            ),
            "tdx_today_high": float(tdx_overlay.today_high) if tdx_overlay is not None else 0.0,
        }

        def price_to_y(p_val: float) -> float:
            return margin_top + main_h - ((p_val - min_p) / p_range) * main_h

        total_n = max(240 if self.period_mode == "1m" and not self._is_zoomed() else len(prices), len(prices))
        pixel_columns = np.floor(np.arange(len(prices)) / max(1, total_n - 1)
                                 * active_chart_w * self.devicePixelRatioF()).astype(int)

        def time_to_x(idx_val: int) -> float:
            return margin_left + (idx_val / max(1, total_n - 1)) * active_chart_w

        # 绘制背景水平网格线 (自适应当前主题高对比度)
        theme = SBC_THEMES.get(getattr(self, "theme_mode", "pitch_dark"), SBC_THEMES["pitch_dark"])
        grid_pens = [
            (min_p + p_range * 0.75, theme["grid_color"], Qt.PenStyle.DotLine),
            (min_p + p_range * 0.50, theme["grid_color"], Qt.PenStyle.DashLine),
            (min_p + p_range * 0.25, theme["grid_color"], Qt.PenStyle.DotLine),
        ]
        for gp_val, gp_col, gp_style in grid_pens:
            gy = price_to_y(gp_val)
            painter.setPen(QPen(gp_col, 1, gp_style))
            painter.drawLine(margin_left, int(gy), margin_left + chart_w, int(gy))

        # 左侧只保留高低点、开盘与斐波那契标尺；通道关键位显示在最新走势旁。
        # 彻底解决分时图左侧无标尺问题，完全对齐 K 线显示在左侧，价格与涨跌幅上下两行加大粗体清晰排布，右侧开盘/VWAP保持不变
        left_axis_labels = []

        # 辅助函数：根据涨跌百分比返回醒目高饱和红绿配色
        def _get_pct_color(pct_val: float) -> QColor:
            if pct_val > 0.001:
                return QColor("#FF4444")  # 醒目亮红
            elif pct_val < -0.001:
                return QColor("#00FF88")  # 醒目翠绿
            else:
                return QColor("#A0AEC0")  # 高对比银白

        # 0. 🌟 可视区间真实【最高点】与【最低点】及精准涨跌幅 (严格限定在有效数据范围内，绝不被离群毛刺撑爆)
        valid_p = [p for p in prices if raw_min <= p <= raw_max] if len(prices) > 0 else [raw_min]
        hi_val = max(valid_p) if valid_p else raw_max
        lo_val = min(valid_p) if valid_p else raw_min
        if 'high' in df_view.columns:
            vh = [float(h) for h in df_view['high'] if np.isfinite(h) and raw_min <= float(h) <= raw_max]
            if vh:
                hi_val = max(hi_val, max(vh))
        if 'low' in df_view.columns:
            vl = [float(l) for l in df_view['low'] if np.isfinite(l) and raw_min <= float(l) <= raw_max]
            if vl:
                lo_val = min(lo_val, min(vl))

        if hi_val > 0 and min_p <= hi_val <= max_p:
            y_hi = price_to_y(hi_val)
            hi_pct = ((hi_val - op_ref) / op_ref * 100.0) if op_ref > 0 else 0.0
            painter.setPen(QPen(QColor("#FF4444"), 1, Qt.PenStyle.DashLine))
            painter.drawLine(int(margin_left), int(y_hi), int(margin_left + chart_w * 0.40), int(y_hi))
            left_axis_labels.append({
                "y": y_hi,
                "top_text": f"高:{hi_val:.{p_dec}f}",
                "btm_text": f"{hi_pct:+.1f}%",
                "top_col": QColor("#FF4444"),
                "btm_col": _get_pct_color(hi_pct),
                "top_font": QFont("Consolas", 8, QFont.Weight.Bold),
                "btm_font": QFont("Consolas", 8, QFont.Weight.Bold),
            })

        if lo_val > 0 and min_p <= lo_val <= max_p:
            y_lo = price_to_y(lo_val)
            lo_pct = ((lo_val - op_ref) / op_ref * 100.0) if op_ref > 0 else 0.0
            painter.setPen(QPen(QColor("#00FF88"), 1, Qt.PenStyle.DashLine))
            painter.drawLine(int(margin_left), int(y_lo), int(margin_left + chart_w * 0.40), int(y_lo))
            left_axis_labels.append({
                "y": y_lo,
                "top_text": f"低:{lo_val:.{p_dec}f}",
                "btm_text": f"{lo_pct:+.1f}%",
                "top_col": QColor("#00FF88"),
                "btm_col": _get_pct_color(lo_pct),
                "top_font": QFont("Consolas", 8, QFont.Weight.Bold),
                "btm_font": QFont("Consolas", 8, QFont.Weight.Bold),
            })

        # 1. 黄金分割阶梯线与精准涨跌幅 (对齐 K 线 80.9%, 61.8%, 50.0%, 38.2%, 19.1%，上下两行大字排布)
        full_high = max(all_cands)
        full_low = min(all_cands)
        fib_range = full_high - full_low
        if fib_range > 1e-4:
            fib_levels = [
                (full_low + fib_range * 0.809, "80.9%", QColor("#FF7700")),  # 高阻位
                (full_low + fib_range * 0.618, "61.8%", QColor("#FFD700")),  # 黄金阻力
                (full_low + fib_range * 0.500, "50.0%", QColor("#00E5FF")),  # 中枢位
                (full_low + fib_range * 0.382, "38.2%", QColor("#FFD700")),  # 黄金支撑
                (full_low + fib_range * 0.191, "19.1%", QColor("#00FF88")),  # 强撑位
            ]
            fib_start_x = int(margin_left)
            fib_end_x = int(margin_left + chart_w * 0.45)
            y_op_ref = price_to_y(op_ref) if op_ref > 0 else -999.0
            for f_val, f_lbl, f_col in fib_levels:
                # 🌟 智能避让：若与最高点、最低点或开盘价过于接近，则优先展示极值/开盘价，杜绝重叠粘连
                min_fib_sep = 0.004 if p_dec == 3 else 0.04
                if abs(f_val - hi_val) < min_fib_sep or abs(f_val - lo_val) < min_fib_sep or (op_ref > 0 and abs(f_val - op_ref) < min_fib_sep):
                    continue
                if min_p <= f_val <= max_p:
                    y_fib = price_to_y(f_val)
                    if op_ref > 0 and abs(y_fib - y_op_ref) < 18.0:
                        continue
                    painter.setPen(QPen(QColor(f_col.red(), f_col.green(), f_col.blue(), 75), 1, Qt.PenStyle.DotLine))
                    painter.drawLine(fib_start_x, int(y_fib), fib_end_x, int(y_fib))
                    pct_val = ((f_val - op_ref) / op_ref * 100.0) if op_ref > 0 else 0.0
                    left_axis_labels.append({
                        "y": y_fib,
                        "top_text": f"{f_val:.{p_dec}f}",
                        "btm_text": f"{pct_val:+.1f}%",
                        "top_col": f_col,
                        "btm_col": _get_pct_color(pct_val),
                        "top_font": QFont("Consolas", 8, QFont.Weight.Bold),
                        "btm_font": QFont("Consolas", 8, QFont.Weight.Bold),
                    })

        # 通道关键位从左侧刻度区移到当日最新走势旁，避免与高低点、斐波那契标尺混在一起。
        chan = (getattr(self, 'channel_info', {}) or {}) if getattr(self, 'channel_overlay_enabled', True) else {}
        ch_up_val = chan.get("ch_up", 0.0)
        ch_supp_val = chan.get("ch_supp", 0.0)
        ch_rev_val = chan.get("rev", 0.0)

        # 4. 开盘基准线对应 0.0% 涨跌幅基线 (左侧清晰标注，上下两行大字)
        if op_ref > 0 and min_p <= op_ref <= max_p:
            y_op_l = price_to_y(op_ref)
            left_axis_labels.append({
                "y": y_op_l,
                "top_text": f"{op_ref:.{p_dec}f}",
                "btm_text": "+0.0%",
                "top_col": QColor("#F1F5F9"),
                "btm_col": QColor("#94A3B8"),
                "top_font": QFont("Consolas", 8, QFont.Weight.Bold),
                "btm_font": QFont("Consolas", 8, QFont.Weight.Bold),
            })

        # 5. 🌟 统一渲染左侧 Y 轴标签（上下两行大字排布，带垂直防重叠智能微调）
        if left_axis_labels:
            left_axis_labels.sort(key=lambda item: item["y"])
            adjusted_labels = []
            min_y_gap = 21.0
            last_drawn_y = -999.0
            for item in left_axis_labels:
                raw_y = item["y"]
                target_y = max(raw_y, last_drawn_y + min_y_gap)
                target_y = max(margin_top + 10, min(margin_top + chart_h - 6, target_y))
                item["adj_y"] = target_y
                adjusted_labels.append(item)
                last_drawn_y = target_y

            for item in adjusted_labels:
                adj_y = item["adj_y"]
                top_text = item.get("top_text", "")
                btm_text = item.get("btm_text", "")
                top_col = item.get("top_col", QColor("#FFFFFF"))
                btm_col = item.get("btm_col", QColor("#AAAAAA"))
                top_font = item.get("top_font", QFont("Consolas", 8, QFont.Weight.Bold))
                btm_font = item.get("btm_font", QFont("Consolas", 8, QFont.Weight.Bold))

                # 刻度短横线
                painter.setPen(QPen(top_col, 1))
                painter.drawLine(margin_left - 3, int(adj_y), margin_left, int(adj_y))

                if btm_text:
                    # 上下两行显示：第一行大字粗体显示价格/名称，第二行大字粗体显示百分比
                    painter.setFont(top_font)
                    painter.setPen(QPen(top_col))
                    fm_top = painter.fontMetrics()
                    tw_top = fm_top.horizontalAdvance(top_text)
                    tx_top = max(2, int(margin_left - tw_top - 4))
                    painter.drawText(tx_top, int(adj_y - 2), top_text)

                    painter.setFont(btm_font)
                    painter.setPen(QPen(btm_col))
                    fm_btm = painter.fontMetrics()
                    tw_btm = fm_btm.horizontalAdvance(btm_text)
                    tx_btm = max(2, int(margin_left - tw_btm - 4))
                    painter.drawText(tx_btm, int(adj_y + 10), btm_text)
                else:
                    # 单行居中显示
                    painter.setFont(top_font)
                    painter.setPen(QPen(top_col))
                    fm = painter.fontMetrics()
                    tw = fm.horizontalAdvance(top_text)
                    tx = max(2, int(margin_left - tw - 4))
                    painter.drawText(tx, int(adj_y + 3), top_text)

        # 📅 多日分时 (2d / 3d / 5d / 10d) 各交易日垂直虚线分割线与日期角标标注
        current_day_start_idx = 0
        previous_day_start_idx = 0
        if self.period_mode in ["2d", "3d", "5d", "10d", "20d"] and len(times) > 1:
            dates_list = []
            if "date" in df_view.columns:
                dates_list = list(df_view["date"].astype(str))
            else:
                for t in times:
                    parts = str(t).split()
                    dates_list.append(parts[0] if len(parts) > 1 else str(t)[:10])

            prev_d = None
            last_date_label_x = float("-inf")
            for idx_t, d_cur in enumerate(dates_list):
                if idx_t == 0 or d_cur != prev_d:
                    previous_day_start_idx = current_day_start_idx
                    current_day_start_idx = idx_t
                if prev_d is not None and d_cur != prev_d:
                    dx = time_to_x(idx_t)
                    painter.setPen(QPen(QColor("#2d3748"), 1, Qt.PenStyle.DashLine))
                    painter.drawLine(int(dx), int(margin_top), int(dx), int(margin_top + chart_h))
                    
                    # 日期角标
                    d_short = d_cur[-5:] if len(d_cur) >= 5 else d_cur
                    painter.setFont(QFont("Consolas", 8, QFont.Weight.Bold))
                    painter.setPen(QPen(QColor("#8899bb")))
                    if dx + 4 >= last_date_label_x + 48:
                        painter.drawText(int(dx + 4), int(margin_top + 14), d_short)
                        last_date_label_x = dx + 4
                elif prev_d is None and d_cur:
                    d_short = d_cur[-5:] if len(d_cur) >= 5 else d_cur
                    painter.setFont(QFont("Consolas", 8, QFont.Weight.Bold))
                    painter.setPen(QPen(QColor("#8899bb")))
                    painter.drawText(int(margin_left + 4), int(margin_top + 14), d_short)
                    last_date_label_x = margin_left + 4
                prev_d = d_cur

        # 🛡️ 严格视口裁切保护：确保折线与均价线绝不出界穿透顶部工具栏
        painter.save()
        painter.setClipRect(int(margin_left), int(margin_top), int(chart_w), int(chart_h))

        # 🌟 绘制通达信同款跳空缺口通道带 (灰白半透明通道带，动态阶梯回补，置于折线/均线下方)
        if getattr(self, "show_gap_channels", True):
            self._draw_gap_channels_intraday(
                painter, margin_left, margin_top, chart_w, chart_h,
                min_p, max_p, time_to_x, price_to_y, df_view, prices, times, op_ref
            )

        # 绘制 VWAP 均价线 (金黄虚线)
        if len(vwaps) > 1:
            path_vwap = QPainterPath()
            path_vwap.moveTo(time_to_x(0), price_to_y(vwaps[0]))
            for i in _pixel_extreme_indices(vwaps, pixel_columns)[1:]:
                if vwaps[i] > 0.01:
                    path_vwap.lineTo(time_to_x(i), price_to_y(vwaps[i]))
            painter.setBrush(Qt.BrushStyle.NoBrush)
            painter.setPen(QPen(QColor("#ffd700"), 1.5, Qt.PenStyle.DashLine))
            painter.drawPath(path_vwap)

        # 绘制分时价格曲线 (亮青色)
        if len(prices) > 1:
            path_p = QPainterPath()
            path_p.moveTo(time_to_x(0), price_to_y(prices[0]))
            for i in _pixel_extreme_indices(prices, pixel_columns)[1:]:
                if prices[i] > 0.01:
                    path_p.lineTo(time_to_x(i), price_to_y(prices[i]))
            painter.setBrush(Qt.BrushStyle.NoBrush)
            painter.setPen(QPen(QColor("#00b4d8"), 1.8))
            painter.drawPath(path_p)

        # 📐 对齐 TDX 多日滚动均价曲线 (3V/5V/10V/20V) + 末端趋势延展 + H 最高价线
        if tdx_overlay is not None:
            self._draw_tdx_align_intraday(
                painter, margin_left, margin_top, chart_w, active_chart_w, main_h,
                min_p, max_p, time_to_x, price_to_y, pixel_columns, start_i, end_i, tdx_overlay
            )

        # 今日首根一分钟 OHLC 标记：开盘横杠、首分钟高低影线和开收方向。
        if opening_bar:
            x_open = time_to_x(opening_bar["idx"])
            y_open = price_to_y(opening_bar["open"])
            y_close = price_to_y(opening_bar["close"])
            y_high = price_to_y(opening_bar["high"])
            y_low = price_to_y(opening_bar["low"])
            body_color = QColor("#00FF88") if opening_bar["close"] < opening_bar["open"] else QColor("#FF4444")
            painter.setPen(QPen(QColor("#FBBF24"), 1.4))
            painter.drawLine(int(x_open), int(y_high), int(x_open), int(y_low))
            painter.setPen(QPen(body_color, 2.2))
            painter.drawLine(int(x_open), int(y_open), int(x_open), int(y_close))
            painter.drawLine(int(x_open - 4), int(y_open), int(x_open + 4), int(y_open))

            label = f"今开 {opening_bar['open']:.{p_dec}f}"
            label_w = painter.fontMetrics().horizontalAdvance(label) + 8
            label_x = min(margin_left + active_chart_w - label_w, max(margin_left + 2, int(x_open + 6)))
            label_y = max(margin_top + 2, min(margin_top + main_h - 17, int(y_open - 20)))
            painter.setPen(QPen(QColor("#FBBF24")))
            painter.setBrush(QBrush(QColor(15, 23, 42, 220)))
            painter.drawRoundedRect(label_x, label_y, label_w, 16, 3, 3)
            painter.drawText(label_x + 4, label_y + 12, label)

        painter.restore()

        right_axis_labels = []
        reserved_right_y = []

        # 🟢 最新现价水平虚线与右侧现价高亮胶囊 (集合竞价期间展示虚拟撮合价虚线与胶囊；盘中展示真实最新成交价)
        if auction_active and raw_auc_p > 0.001:
            # 🌟 集合竞价虚拟水平线与右侧竞价胶囊 (用户明确需求：及时在图上看到当前虚拟撮合价格)
            y_auc = price_to_y(raw_auc_p)
            pct_auc = ((raw_auc_p - op_ref) / op_ref * 100.0) if op_ref > 0 else 0.0
            col_auc = QColor("#00E5FF") if auction_finalized else QColor("#FFAA00")
            auc_title = "开" if auction_finalized else "撮"

            # 确定比对昨收基准价与高开/低开状态
            lc_ref = getattr(self, "last_close", 0.0)
            if lc_ref <= 0.001:
                lc_ref = op_ref
            gap_pct = ((raw_auc_p - lc_ref) / lc_ref * 100.0) if lc_ref > 0.001 else 0.0
            is_gap_up = gap_pct >= 0.05
            is_gap_down = gap_pct <= -0.05

            # 🌟 由全局慢闪调度器获取动态 Alpha 与线宽 (间隔 2.0 秒呼吸周期，全局限流节流防卡顿)
            alpha, line_w = SBCGlobalFlashController.get_instance().get_pulse_alpha_and_width(self)

            if is_gap_up:
                col_auc = QColor(255, 51, 68, alpha)       # 🔴 10秒慢闪高开红线
                col_bg = QColor(255, 51, 68, int(alpha * 0.85))
                auc_title = "高开" if auction_finalized else "高开撮"
                badge_text = f"🔥 高开 {gap_pct:+.2f}%"
            elif is_gap_down:
                col_auc = QColor(0, 230, 118, alpha)       # 🟢 10秒慢闪低开绿线
                col_bg = QColor(0, 180, 90, int(alpha * 0.85))
                auc_title = "低开" if auction_finalized else "低开撮"
                badge_text = f"💧 低开 {gap_pct:+.2f}%"
            else:
                col_auc = QColor(255, 170, 0, alpha)       # 🟡 平开金黄线
                col_bg = QColor(255, 170, 0, int(alpha * 0.85))
                auc_title = "平开" if auction_finalized else "平开撮"
                badge_text = f"⚡ 平开 {raw_auc_p:.2f}"

            # 跨图表集合竞价水平虚线 (支持 10 秒慢闪脉冲)
            painter.setPen(QPen(col_auc, line_w, Qt.PenStyle.DashLine))
            painter.drawLine(int(margin_left), int(y_auc), int(margin_left + chart_w), int(y_auc))

            # 图表内开盘徽标 (右侧内缘气泡，所见即所得清晰显示高开或反向低开)
            painter.setFont(QFont("Microsoft YaHei", 8, QFont.Weight.Bold))
            badge_w = painter.fontMetrics().horizontalAdvance(badge_text) + 12
            badge_h = 18
            badge_x = int(margin_left + chart_w - badge_w - 6)
            badge_y = max(margin_top + 2, min(margin_top + main_h - badge_h - 2, int(y_auc - badge_h - 3)))
            painter.setPen(QPen(col_auc, 1.2))
            painter.setBrush(QBrush(QColor(15, 23, 42, 225)))
            painter.drawRoundedRect(badge_x, badge_y, badge_w, badge_h, 3, 3)
            painter.setPen(QPen(col_auc))
            painter.drawText(badge_x + 6, badge_y + 13, badge_text)

            # 右侧竞价高亮标签框 (自适应宽度，确保高开/低开文字清晰完整展示)
            disp_text = f"{auc_title}:{raw_auc_p:.2f}"
            text_w = painter.fontMetrics().horizontalAdvance(disp_text)
            p_box_w = max(58, text_w + 8)
            p_box_h = 16
            p_box_y = max(margin_top, min(margin_top + chart_h - p_box_h, int(y_auc - p_box_h / 2)))
            reserved_right_y.append(p_box_y + p_box_h / 2)
            painter.setPen(QPen(col_auc, 1.2))
            painter.setBrush(QBrush(col_bg))
            painter.drawRoundedRect(int(margin_left + chart_w + 2), int(p_box_y), p_box_w, p_box_h, 2, 2)

            painter.setPen(QPen(QColor("#FFFFFF")))
            painter.drawText(int(margin_left + chart_w + 4), int(p_box_y + 12), disp_text)

        elif len(prices) > 0 and prices[-1] > 0.01:
            last_p = float(prices[-1])
            y_last = price_to_y(last_p)
            pct_last = ((last_p - op_ref) / op_ref * 100.0) if op_ref > 0 else 0.0
            col_last = QColor("#FF4444") if pct_last > 0 else (QColor("#00FF88") if pct_last < 0 else QColor("#A0AEC0"))

            # 跨图表水平现价虚线
            painter.setPen(QPen(col_last, 1, Qt.PenStyle.DashLine))
            painter.drawLine(int(margin_left), int(y_last), int(margin_left + chart_w), int(y_last))

            # 右侧现价高亮标签框
            p_box_w = 54
            p_box_h = 16
            p_box_y = max(margin_top, min(margin_top + chart_h - p_box_h, int(y_last - p_box_h / 2)))
            reserved_right_y.append(p_box_y + p_box_h / 2)
            painter.setPen(QPen(col_last, 1.2))
            painter.setBrush(QBrush(QColor(col_last.red(), col_last.green(), col_last.blue(), 75)))
            painter.drawRoundedRect(int(margin_left + chart_w + 2), int(p_box_y), p_box_w, p_box_h, 2, 2)

            painter.setPen(QPen(QColor("#FFFFFF")))
            painter.setFont(QFont("Consolas", 8, QFont.Weight.Bold))
            painter.drawText(int(margin_left + chart_w + 5), int(p_box_y + 12), f"{last_p:.{p_dec}f}")

        # 🔴 开盘基准线 (保持在右侧显示，支持高开红线/低开绿线与 10 秒慢闪)
        if op_ref > 0:
            y_op = price_to_y(op_ref)
            lc_ref = getattr(self, "last_close", 0.0)
            gap_pct = ((op_ref - lc_ref) / lc_ref * 100.0) if lc_ref > 0.001 else 0.0
            is_gap_up = gap_pct >= 0.05
            is_gap_down = gap_pct <= -0.05

            alpha, line_w = SBCGlobalFlashController.get_instance().get_pulse_alpha_and_width(self)

            if is_gap_up:
                col_op = QColor(255, 51, 68, alpha)
                op_lbl = f"高开:{op_ref:.{p_dec}f}"
            elif is_gap_down:
                col_op = QColor(0, 230, 118, alpha)
                op_lbl = f"低开:{op_ref:.{p_dec}f}"
            else:
                col_op = QColor(255, 170, 0, alpha)
                op_lbl = f"开:{op_ref:.{p_dec}f}"

            painter.setPen(QPen(col_op, line_w, Qt.PenStyle.DashLine))
            painter.drawLine(margin_left, int(y_op), margin_left + chart_w, int(y_op))
            right_axis_labels.append((y_op, op_lbl, col_op))

        # 🟢 目标止盈线 (保持在右侧显示)
        if self.target_sell_min > 0:
            y_target = price_to_y(self.target_sell_min)
            painter.setPen(QPen(QColor("#00ff88"), 1, Qt.PenStyle.DashDotLine))
            painter.drawLine(margin_left, int(y_target), margin_left + chart_w, int(y_target))
            right_axis_labels.append((y_target, f"目:{self.target_sell_min:.{p_dec}f}", QColor("#00ff88")))

        # 🟡 最新 VWAP 标签 (保持在右侧显示)
        if len(vwaps) > 0 and vwaps[-1] > min_valid_p:
            y_vwap = price_to_y(vwaps[-1])
            right_axis_labels.append((y_vwap, f"均:{vwaps[-1]:.{p_dec}f}", QColor("#ffd700")))

        if multi_vwap is not None:
            current_ref = {"1m": "1D", "5d": "5D", "10d": "10D"}.get(str(self.period_mode).lower())
            refs = (("1D", multi_vwap.vwap_1d, "#ffb000"),
                    ("5D", multi_vwap.vwap_5d if multi_vwap.complete_5d else None, "#ff4fd8"),
                    ("10D", multi_vwap.vwap_10d if multi_vwap.complete_10d else None, "#B7FF3C"))
            for label, value, color in refs:
                if label == current_ref or value is None or value <= 0:
                    continue
                if tdx_overlay is not None and label == "5D" and tdx_lines_cfg.get("5V", True):
                    continue
                if tdx_overlay is not None and label == "10D" and tdx_lines_cfg.get("10V", True):
                    continue
                if auction_active and not (min_p <= value <= max_p):
                    continue
                y_ref = price_to_y(float(value))
                painter.setPen(QPen(QColor(color), 1, Qt.PenStyle.DotLine))
                painter.drawLine(int(margin_left), int(y_ref), int(margin_left + chart_w), int(y_ref))
                right_axis_labels.append((y_ref, f"{label}:{value:.{p_dec}f}", QColor(color)))

        if tdx_overlay is not None:
            for key in TDX_ALIGN_LINE_KEYS:
                if not tdx_lines_cfg.get(key, True):
                    continue
                val = float(tdx_overlay.latest_values.get(key, 0.0) or 0.0)
                if val > 0.001 and min_p <= val <= max_p:
                    right_axis_labels.append((price_to_y(val), f"{key}:{val:.{p_dec}f}", QColor(TDX_ALIGN_COLORS[key])))

        # 右侧价格标签按目标价位就近排布，避让现价胶囊与彼此，水平线仍留在真实价格位置。
        placed_right_y = list(reserved_right_y)
        right_top = float(margin_top + 7)
        right_bottom = float(margin_top + chart_h - 5)
        min_right_gap = 15.0
        for wanted_y, label_text, label_color in sorted(right_axis_labels, key=lambda item: item[0]):
            wanted_y = max(right_top, min(right_bottom, float(wanted_y)))
            candidates = [wanted_y]
            for step in range(1, int(chart_h // min_right_gap) + 1):
                candidates.extend((wanted_y - step * min_right_gap, wanted_y + step * min_right_gap))
            label_y = next((candidate for candidate in candidates
                            if right_top <= candidate <= right_bottom
                            and all(abs(candidate - other_y) >= min_right_gap for other_y in placed_right_y)), wanted_y)
            placed_right_y.append(label_y)
            painter.setPen(QPen(label_color, 1))
            painter.setFont(QFont("Consolas", 8, QFont.Weight.Bold))
            painter.drawText(int(margin_left + chart_w + 3), int(label_y + 3), label_text)

        # 📐 左上角多日VWAP/TDX对齐竖排数值面板（H / 3V / 5V / 10V / 20V，含显式开/关按钮）
        self._draw_tdx_align_readout(painter, margin_left, margin_top, chart_h, tdx_overlay, p_dec=p_dec)

        # 通道关键位只覆盖当前交易日，并贴近最新数据点显示在图内；颜色、底板和线型均与 VWAP/现价区分。
        if chan and len(prices) > 0:
            latest_idx = min(len(prices) - 1, max(0, len(df_view) - 1))
            day_start_idx = min(current_day_start_idx, latest_idx)
            latest_x = time_to_x(latest_idx)
            plot_right = margin_left + active_chart_w
            marker_specs = (
                ("上轨", ch_up_val, QColor("#FFB454"), Qt.PenStyle.DashLine),
                ("反转", ch_rev_val, QColor("#F06AD7"), Qt.PenStyle.DashDotLine),
                ("支撑", ch_supp_val, QColor("#9DEBFF"), Qt.PenStyle.DashLine),
            )
            markers = []
            painter.save()
            painter.setClipRect(int(margin_left), int(margin_top), int(chart_w), int(main_h))
            for marker_name, marker_value, marker_color, marker_style in marker_specs:
                try:
                    marker_value = float(marker_value)
                except (TypeError, ValueError):
                    continue
                if marker_value <= 0 or not (min_p <= marker_value <= max_p):
                    continue
                marker_y = price_to_y(marker_value)
                is_support = marker_name == "支撑"
                line_start_idx = previous_day_start_idx if is_support and day_start_idx > 0 else day_start_idx
                label = f"{marker_name} {marker_value:.2f}"
                markers.append({"label": label, "color": marker_color, "raw_y": marker_y,
                                "is_support": is_support, "line_x": time_to_x(line_start_idx), "style": marker_style})

            if markers:
                marker_font = QFont("Microsoft YaHei", 8, QFont.Weight.Bold)
                painter.setFont(marker_font)
                fm = painter.fontMetrics()
                box_h = 19
                box_pad = 7
                for marker in markers:
                    marker["box_w"] = fm.horizontalAdvance(marker["label"]) + box_pad * 2

                top_center = margin_top + box_h / 2 + 2
                bottom_center = margin_top + main_h - box_h / 2 - 2
                gap = box_h + 3
                centers = []
                for marker in sorted(markers, key=lambda item: item["raw_y"]):
                    center = max(top_center, min(bottom_center, marker["raw_y"]))
                    if centers:
                        center = max(center, centers[-1] + gap)
                    centers.append(center)
                if centers and centers[-1] > bottom_center:
                    shift = centers[-1] - bottom_center
                    centers = [center - shift for center in centers]

                sorted_markers = sorted(markers, key=lambda item: item["raw_y"])
                for marker, center_y in zip(sorted_markers, centers):
                    box_w = marker["box_w"]
                    box_x = max(margin_left + 3, min(plot_right - box_w - 3,
                                                    marker["line_x"] - box_w - 6))
                    box_y = int(center_y - box_h / 2)
                    marker_color = marker["color"]
                    line_x = max(marker["line_x"], box_x + box_w + 6)
                    painter.setPen(QPen(marker_color, 2.0 if marker["is_support"] else 1.4, marker["style"]))
                    painter.drawLine(int(line_x), int(marker["raw_y"]), int(latest_x), int(marker["raw_y"]))

                    if abs(center_y - marker["raw_y"]) > 1:
                        painter.setPen(QPen(marker_color, 1.2, Qt.PenStyle.SolidLine))
                        painter.drawLine(int(line_x), int(marker["raw_y"]), int(box_x + box_w), int(center_y))

                    bg = QColor("#10354A" if marker["is_support"] else "#101522")
                    bg.setAlpha(238)
                    painter.setPen(QPen(marker_color, 1.8 if marker["is_support"] else 1.2))
                    painter.setBrush(QBrush(bg))
                    painter.drawRoundedRect(int(box_x), box_y, int(box_w), box_h, 4, 4)
                    painter.setFont(marker_font)
                    painter.setPen(QPen(QColor("#FFFFFF") if marker["is_support"] else marker_color))
                    painter.drawText(int(box_x + box_pad), int(box_y + 14), marker["label"])
            painter.restore()

        # 🌟 绘制分时图上的买卖信号点与悬浮 Tag (自适应简略显示 + 2D真实碰撞避让 + 布局缓存 + 半透明毛玻璃 + 高对比度设计)
        if self.signals:
            # 🚀 性能优化：引入 2D 防碰撞避让布局缓存。当视口、几何与选中状态未变时，0ms 极速复用上一帧布局
            layout_token = (
                getattr(self, "_data_revision", 0),
                id(self.signals),
                len(self.signals),
                start_i,
                end_i,
                int(chart_w),
                int(chart_h),
                int(active_chart_w),
                int(main_h),
                getattr(self, "selected_trade_id", None),
                round(min_p, 4),
                round(max_p, 4)
            )

            if getattr(self, "_cached_intraday_layout_token", None) == layout_token and hasattr(self, "_cached_intraday_layout_items"):
                layout_items = self._cached_intraday_layout_items
                self._signal_hit_boxes.extend(self._cached_intraday_hit_boxes)
            else:
                layout_items = []
                cached_hit_boxes = []
                placed_boxes = []

                for sig in self.signals:
                    sig_p = float(sig.get("price", 0.0) if isinstance(sig, dict) else getattr(sig, "price", 0.0))
                    if sig_p <= 0:
                        continue

                    action_type = str(sig.get("action", sig.get("type", "sell")) if isinstance(sig, dict) else getattr(sig, "action", getattr(sig, "type", "sell"))).lower()
                    is_buy = "buy" in action_type or "买" in action_type
                    trade_id_val = sig.get("trade_id") if isinstance(sig, dict) else getattr(sig, "trade_id", None)
                    is_selected_trade = (trade_id_val is not None and trade_id_val == self.selected_trade_id)

                    border_color = QColor("#FFD700") if is_selected_trade else (QColor("#00ff88") if is_buy else QColor("#ff4d4f"))
                    bg_color = QColor(48, 38, 10, 230) if is_selected_trade else (QColor(10, 32, 18, 190) if is_buy else QColor(36, 12, 16, 190))
                    fg_color = QColor("#ffffff")
                    dot_color = QColor("#FFD700") if is_selected_trade else (QColor("#00ff88") if is_buy else QColor("#ff4d4f"))

                    y_s = price_to_y(sig_p)

                    # 寻找在当前可视切片时间轴上的精确对应位置 idx_s (严格视口边界裁剪，杜绝放大时历史信号跨日乱投射)
                    idx_s = self._map_signal_to_visible_index(sig, df_view, start_i, end_i)
                    if idx_s is None or idx_s < 0:
                        continue

                    x_s = time_to_x(idx_s)
                    pnl_pct_v = sig.get("pnl_pct") if isinstance(sig, dict) else getattr(sig, "pnl_pct", None)

                    # 💡 【买卖点自适应简略显示】：未选中时采用紧凑格式，选中时展开完整详情，大幅减少像素宽度
                    if is_selected_trade:
                        if not is_buy and pnl_pct_v is not None:
                            lbl_text = f"🔴 卖:{sig_p:.2f} ({float(pnl_pct_v):+.1f}%)"
                        else:
                            lbl_text = f"🟢 买:{sig_p:.2f}"
                    else:
                        # 简略紧凑模式：买点显示 买:价格(保留1位)；卖点突出收益率(若有)或精简价格
                        if is_buy:
                            lbl_text = f"买:{sig_p:.1f}"
                        else:
                            if pnl_pct_v is not None:
                                lbl_text = f"卖:{float(pnl_pct_v):+.1f}%"
                            else:
                                lbl_text = f"卖:{sig_p:.1f}"

                    fm = painter.fontMetrics()
                    tw_k = fm.horizontalAdvance(lbl_text) + 8
                    th_k = fm.height() + 4

                    # 💡 【2D 包围盒真实防碰撞避让算法】：尝试上下错层与水平微调，避免多标签重叠遮挡
                    target_x_base = x_s - tw_k / 2
                    target_y_base = y_s + 8 if is_buy else y_s - th_k - 8

                    dy_layers = [0, 1, -1, 2, -2, 3, -3]
                    dx_offsets = [0, 10, -10, 20, -20]
                    found_rect = None
                    is_micro_mode = False

                    for dy_l in dy_layers:
                        for dx_o in dx_offsets:
                            cand_y = int(target_y_base + dy_l * (th_k + 4))
                            cand_x = int(target_x_base + dx_o)
                            cand_x = int(max(margin_left + 2, min(margin_left + chart_w - tw_k - 2, cand_x)))
                            cand_y = int(max(margin_top + 2, min(margin_top + chart_h - th_k - 2, cand_y)))
                            cand_rect = QRect(cand_x, cand_y, tw_k, th_k)

                            # 检查与已放置矩形是否碰撞 (预留 2px 呼吸间距)
                            padded = cand_rect.adjusted(-2, -2, 2, 2)
                            if not any(padded.intersects(box) for box in placed_boxes):
                                found_rect = cand_rect
                                break
                        if found_rect:
                            break

                    mb_w, mb_h = 16, 16
                    if not found_rect:
                        # 极端拥挤场景：降级为微型紧凑圆标 Micro-Badge (16x16px)
                        is_micro_mode = True
                        mb_x = int(max(margin_left + 2, min(margin_left + chart_w - mb_w - 2, x_s - mb_w / 2)))
                        mb_y = int(max(margin_top + 2, min(margin_top + chart_h - mb_h - 2, target_y_base)))
                        found_rect = QRect(mb_x, mb_y, mb_w, mb_h)

                    placed_boxes.append(found_rect)

                    hit_box = {
                        "rect": found_rect,
                        "trade_id": trade_id_val,
                        "sig": sig,
                        "x": x_s,
                        "y": y_s,
                        "is_buy": is_buy
                    }
                    cached_hit_boxes.append(hit_box)
                    self._signal_hit_boxes.append(hit_box)

                    layout_items.append({
                        "found_rect": found_rect,
                        "x_s": x_s,
                        "y_s": y_s,
                        "is_buy": is_buy,
                        "is_selected_trade": is_selected_trade,
                        "lbl_text": lbl_text,
                        "border_color": border_color,
                        "bg_color": bg_color,
                        "fg_color": fg_color,
                        "dot_color": dot_color,
                        "is_micro_mode": is_micro_mode,
                        "mb_w": mb_w,
                        "mb_h": mb_h,
                    })

                self._cached_intraday_layout_token = layout_token
                self._cached_intraday_layout_items = layout_items
                self._cached_intraday_hit_boxes = cached_hit_boxes

            # 批量绘制所有标签
            painter.setFont(QFont("Consolas", 8, QFont.Weight.Bold))
            for item in layout_items:
                found_rect = item["found_rect"]
                x_s = item["x_s"]
                y_s = item["y_s"]
                is_buy = item["is_buy"]
                is_selected_trade = item["is_selected_trade"]
                lbl_text = item["lbl_text"]
                border_color = item["border_color"]
                bg_color = item["bg_color"]
                fg_color = item["fg_color"]
                dot_color = item["dot_color"]
                is_micro_mode = item["is_micro_mode"]
                tag_x, tag_y = found_rect.x(), found_rect.y()
                tw_actual, th_actual = found_rect.width(), found_rect.height()

                # 1. 绘制垂直贯穿虚线与引线
                painter.setPen(QPen(QColor(border_color.red(), border_color.green(), border_color.blue(), 90), 1, Qt.PenStyle.DashLine))
                painter.drawLine(int(x_s), int(margin_top + chart_h), int(x_s), int(margin_top))

                # 2. 从标签中心向实际成交价连接精巧微引线
                painter.setPen(QPen(QColor(border_color.red(), border_color.green(), border_color.blue(), 170), 1, Qt.PenStyle.SolidLine))
                painter.drawLine(int(x_s), int(y_s), int(tag_x + tw_actual / 2), int(tag_y + th_actual if tag_y < y_s else tag_y))

                # 3. 实际成交价处的精巧圆点
                painter.setPen(QPen(QColor("#ffffff") if not is_selected_trade else QColor("#FFD700"), 1.2))
                painter.setBrush(QBrush(dot_color))
                painter.drawEllipse(int(x_s - 3), int(y_s - 3), 6, 6)

                # 4. 绘制标签实体 (微型徽章模式 vs 紧凑胶囊模式)
                if is_micro_mode:
                    painter.setPen(QPen(border_color, 1.5 if is_selected_trade else 1.0))
                    painter.setBrush(QBrush(bg_color))
                    painter.drawEllipse(tag_x, tag_y, item["mb_w"], item["mb_h"])
                    painter.setPen(QPen(fg_color))
                    painter.drawText(found_rect, Qt.AlignmentFlag.AlignCenter, "▲" if is_buy else "▼")
                else:
                    painter.setPen(QPen(border_color, 1.8 if is_selected_trade else 1.2))
                    painter.setBrush(QBrush(bg_color))
                    painter.drawRoundedRect(tag_x, tag_y, tw_actual, th_actual, 3, 3)
                    painter.setPen(QPen(fg_color))
                    painter.drawText(tag_x + 4, tag_y + th_actual - 4, lbl_text)

            # 绘制当前选中的回测交易收益光束与详情卡片
            if self.selected_trade_id is not None:
                self._draw_selected_trade_linkage(painter, margin_left, margin_top, chart_w, main_h)

        # 📊 绘制分时图下方成交量 (VOL) 副图 (真价值信号，支持折叠、放大、还原)
        if vol_h > 15:
            # 1. 顶部水平分割线
            painter.setPen(QPen(QColor("#25283b"), 1, Qt.PenStyle.SolidLine))
            painter.drawLine(int(margin_left), int(vol_top), int(margin_left + chart_w), int(vol_top))

            # 2. 提取并计算成交量柱子 (复用本帧已计算好的增量成交量 vols_intraday，杜绝重复计算)
            vols = vols_intraday
            if len(vols) > 0:
                max_vol = float(np.nanmax(vols)) if len(vols) > 0 else 1.0
                if max_vol <= 0:
                    max_vol = 1.0

                latest_vol = float(vols[-1]) if len(vols) > 0 else 0.0

                # 3. 副图左上角显示 VOL 读数与最高量 (单位: 手)
                painter.setFont(QFont("Consolas", 8))
                painter.setPen(QPen(QColor("#7e8c9f")))
                lbl_vol = f"VOL: {latest_vol:,.0f}手  最高量: {max_vol:,.0f}手"
                painter.drawText(int(margin_left + 6), int(vol_top + 13), lbl_vol)

                # 4. 绘制每根柱子
                total_n = max(240 if self.period_mode == "1m" and not self._is_zoomed() else len(prices), len(prices))
                bar_step = chart_w / max(1, total_n - 1)
                bar_w = max(1.0, min(10.0, bar_step * 0.75))
                count = min(len(prices), len(vols))
                if count > active_chart_w * self.devicePixelRatioF():
                    starts = np.flatnonzero(np.r_[True, pixel_columns[1:count] != pixel_columns[:count-1]])
                    ends = np.r_[starts[1:], count]
                    draw_vols = np.add.reduceat(vols[:count], starts)
                    draw_indices = ends - 1
                    draw_max = max(float(np.nanmax(draw_vols)), 1.0)
                else:
                    draw_vols, draw_indices, draw_max = vols[:count], np.arange(count), max_vol
                for vi, v_val in zip(draw_indices, draw_vols):
                    vx = time_to_x(vi)
                    if v_val <= 0:
                        continue
                    bar_h = max(1.0, (v_val / draw_max) * (vol_h - 18))
                    by = vol_top + vol_h - bar_h

                    # 涨红跌绿
                    if vi == 0:
                        is_up = prices[0] >= op_ref
                    else:
                        is_up = prices[vi] >= prices[vi - 1]

                    b_color = QColor("#FF4444") if is_up else QColor("#00FF88")
                    painter.fillRect(QRectF(vx - bar_w / 2, by, bar_w, bar_h), QBrush(b_color))

            # 5. 副图右上角操作角标提示：[━ 折叠] / [↙ 还原] / [↗ 放大]
            badge_w = 68
            badge_h = 16
            badge_x = int(margin_left + chart_w - badge_w - 4)
            badge_y = int(vol_top + 3)
            painter.setPen(QPen(QColor("#3d445f"), 1))
            painter.setBrush(QBrush(QColor("#181a28")))
            painter.drawRoundedRect(badge_x, badge_y, badge_w, badge_h, 2, 2)
            painter.setFont(QFont("Microsoft YaHei", 7))
            painter.setPen(QPen(QColor("#8899bb")))
            mode_text = "↙ 还原(双击)" if vol_mode == "expanded" else "↗ 放大(双击)"
            painter.drawText(badge_x + 3, badge_y + 11, mode_text)

        elif vol_mode == "collapsed":
            # 折叠状态：在主图右下角提供轻量唤出提示
            c_tag_w = 80
            c_tag_h = 16
            c_tag_x = int(margin_left + chart_w - c_tag_w - 6)
            c_tag_y = int(margin_top + chart_h - c_tag_h - 4)
            painter.setPen(QPen(QColor("#00E5FF"), 1))
            painter.setBrush(QBrush(QColor(16, 24, 38, 200)))
            painter.drawRoundedRect(c_tag_x, c_tag_y, c_tag_w, c_tag_h, 2, 2)
            painter.setFont(QFont("Microsoft YaHei", 7, QFont.Weight.Bold))
            painter.setPen(QPen(QColor("#00E5FF")))
            painter.drawText(c_tag_x + 4, c_tag_y + 11, "📊 展开量(V键)")

        # 🌟 快捷键 R 自适应策略测算浮动 HUD (精简高对比度轻量卡片，靠左下放置不遮挡右侧K线与价格轴)
        if getattr(self, 'strategy_eval_result', None):
            self._draw_compact_strategy_hud(painter, margin_left, margin_top, chart_w, main_h, self.strategy_eval_result)

    def _draw_compact_strategy_hud(
        self,
        painter: QPainter,
        margin_left: int,
        margin_top: int,
        chart_w: int,
        main_h: int,
        res_strat: dict
    ):
        """
        绘制极致通透、位置靠左下、重点信息醒目高对比度的策略测算轻量 HUD
        - 彻底省略冗长模式文本（第一行）；
        - 位置调低至左下角，彻底避开右侧最新K线、分时底部与价格刻度；
        - 背景 80 超轻通透毛玻璃，清晰看透背后所有指标；
        - 关键信息分段高对比度高亮 (得分:金黄, 介入:翡翠绿, 止损:珊瑚红, 目标:青蓝光)
        """
        if not res_strat:
            return

        is_matched = res_strat.get("is_matched", False)
        if not is_matched:
            fail_reason = str(res_strat.get("reason", "未触发反转突破信号"))
            hud_text = f"⚠️ 测算提示: {fail_reason}"
            font = QFont("Microsoft YaHei", 8, QFont.Weight.Normal)
            painter.setFont(font)
            fm = painter.fontMetrics()
            tw = fm.horizontalAdvance(hud_text) + 16
            th = fm.height() + 6
            x = int(margin_left + 8)
            y = int(margin_top + main_h - th - 3)
            painter.setPen(QPen(QColor("#475569"), 1.0))
            painter.setBrush(QBrush(QColor(15, 23, 42, 85)))
            painter.drawRoundedRect(x, y, tw, th, 3, 3)
            painter.setPen(QPen(QColor("#94A3B8")))
            painter.drawText(x + 8, y + th - 4, hud_text)
            return

        score_v = res_strat.get("score", 0)
        entry_p = float(res_strat.get("entry_price", 0.0))
        stop_p = float(res_strat.get("stop_loss", 0.0))
        tgt_p1 = float(res_strat.get("target_price_1", 0.0))

        # 构建高对比度分段信息: (文本, 颜色)
        segments = [
            ("🎯", QColor("#FFD700")),
            (f"得分:{score_v}分", QColor("#FFD700")),
            ("|", QColor("#4B5563")),
            (f"介入:{entry_p:.2f}", QColor("#00FF88")),
            ("|", QColor("#4B5563")),
            (f"止损:{stop_p:.2f}", QColor("#FF5555")),
            ("|", QColor("#4B5563")),
            (f"目标:{tgt_p1:.2f}", QColor("#00E5FF")),
        ]

        font = QFont("Microsoft YaHei", 8, QFont.Weight.Bold)
        painter.setFont(font)
        fm = painter.fontMetrics()

        # 计算总宽度
        total_w = sum(fm.horizontalAdvance(text) + 5 for text, _ in segments) + 10
        total_h = fm.height() + 6

        # 💡 位置调低：贴在主图左下侧 (margin_left + 8)，完全避开右侧走势与刻度
        hud_x = int(margin_left + 8)
        hud_y = int(margin_top + main_h - total_h - 3)

        # 超轻通透背景 (仅 85 透明度，通透看清后面所有均线走势)
        painter.setPen(QPen(QColor("#00FF88"), 1.0))
        painter.setBrush(QBrush(QColor(8, 16, 24, 85)))
        painter.drawRoundedRect(hud_x, hud_y, total_w, total_h, 3, 3)

        # 分段彩色高亮绘制
        curr_x = hud_x + 6
        draw_y = hud_y + total_h - 5
        for text, col in segments:
            painter.setPen(QPen(col))
            painter.drawText(curr_x, draw_y, text)
            curr_x += fm.horizontalAdvance(text) + 5

    def _draw_adaptive_hud_box(self, painter, margin_left, margin_top, chart_w, main_h, hud_text, is_matched=True):
        """兼容老接口调用，直接路由至紧凑高对比度 HUD"""
        res_strat = getattr(self, 'strategy_eval_result', None)
        if res_strat:
            self._draw_compact_strategy_hud(painter, margin_left, margin_top, chart_w, main_h, res_strat)

    def _draw_selected_trade_linkage(self, painter: QPainter, margin_left: int, margin_top: int, chart_w: int, main_h: int):
        """
        【🎯 点击收益联动图元】
        当用户点击任意买卖信号时：
        1. 绘制持有期高亮半透明垂直条带 (买入日期~卖出日期)；
        2. 绘制从买入点到卖出点的直观光束连线与指示箭头；
        3. 浮动渲染高对比度【点击收益卡片】HUD：
           显示交易序号、买入/卖出价格、持仓天数、收益率、净利润与出场原因。
        """
        if self.selected_trade_id is None or not getattr(self, '_signal_hit_boxes', None):
            return

        matched_boxes = [hb for hb in self._signal_hit_boxes if hb.get("trade_id") == self.selected_trade_id]
        if not matched_boxes:
            return

        buy_hb = next((hb for hb in matched_boxes if hb.get("is_buy")), None)
        sell_hb = next((hb for hb in matched_boxes if not hb.get("is_buy")), None)

        trade_sig = (buy_hb or sell_hb)["sig"]
        t_id = trade_sig.get("trade_id", 0)
        pnl_pct = float(trade_sig.get("pnl_pct", 0.0))
        pnl_val = float(trade_sig.get("pnl", 0.0))
        h_days = int(trade_sig.get("holding_days", 1))
        b_p = float(trade_sig.get("buy_price", (buy_hb["sig"]["price"] if buy_hb else 0.0)))
        s_p = float(trade_sig.get("sell_price", (sell_hb["sig"]["price"] if sell_hb else 0.0)))
        b_d = str(trade_sig.get("buy_date", (buy_hb["sig"].get("time", "") if buy_hb else "")))[:10]
        s_d = str(trade_sig.get("sell_date", (sell_hb["sig"].get("time", "") if sell_hb else "")))[:10]
        pat_name = str(trade_sig.get("pattern_name", "共振启动"))
        sell_rsn = str(trade_sig.get("sell_reason", "策略平仓"))

        is_profit = pnl_pct >= 0
        beam_color = QColor("#00FF88") if is_profit else QColor("#FF4D4F")
        fill_color = QColor(0, 255, 136, 28) if is_profit else QColor(255, 77, 79, 28)

        # 1. 持股周期半透明垂直条带 (若买卖均在可视区)
        if buy_hb and sell_hb:
            x_left = min(buy_hb["x"], sell_hb["x"])
            x_right = max(buy_hb["x"], sell_hb["x"])
            span_w = max(4.0, x_right - x_left)
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(QBrush(fill_color))
            painter.drawRect(int(x_left), int(margin_top), int(span_w), int(main_h))

            # 2. 买入到卖出的收益光束连线
            pen_beam = QPen(beam_color, 2.2, Qt.PenStyle.DashDotLine)
            painter.setPen(pen_beam)
            painter.drawLine(int(buy_hb["x"]), int(buy_hb["y"]), int(sell_hb["x"]), int(sell_hb["y"]))

            # 在连线中点绘制收益率胶囊小标签
            mid_x = (buy_hb["x"] + sell_hb["x"]) / 2
            mid_y = (buy_hb["y"] + sell_hb["y"]) / 2
            badge_text = f"盈亏:{pnl_pct:+.2f}% ({pnl_val:+,.0f}元)"
            painter.setFont(QFont("Consolas", 8, QFont.Weight.Bold))
            fm_b = painter.fontMetrics()
            bw = fm_b.horizontalAdvance(badge_text) + 12
            bh = fm_b.height() + 4
            bx = int(mid_x - bw / 2)
            by = int(max(margin_top + 4, min(margin_top + main_h - bh - 4, mid_y - bh / 2)))

            painter.setPen(QPen(beam_color, 1.2))
            painter.setBrush(QBrush(QColor(10, 16, 26, 230)))
            painter.drawRoundedRect(bx, by, bw, bh, 3, 3)
            painter.setPen(QPen(QColor("#FFFFFF") if not is_profit else QColor("#00FFAA")))
            painter.drawText(bx + 6, by + bh - 4, badge_text)

        # 3. 顶部/中部精致悬浮【点击收益卡片】HUD
        card_title = f"🎯 【交易 #{t_id + 1} 收益详情】 盈亏率: {pnl_pct:+.2f}%  |  净利润: {pnl_val:+,.0f}元  (持仓: {h_days}天)"
        card_detail = f"买入: {b_d} @ {b_p:.2f} ({pat_name}) ➔ 卖出: {s_d} @ {s_p:.2f} | 离场: {sell_rsn}"

        painter.setFont(QFont("Microsoft YaHei", 8, QFont.Weight.Bold))
        fm_c = painter.fontMetrics()
        w1 = fm_c.horizontalAdvance(card_title)
        w2 = fm_c.horizontalAdvance(card_detail)
        card_w = max(w1, w2) + 24
        card_h = 42

        card_x = int(margin_left + (chart_w - card_w) / 2)
        card_y = int(margin_top + 38)  # 避开顶部通道标题

        painter.setPen(QPen(beam_color, 1.5))
        painter.setBrush(QBrush(QColor(12, 18, 28, 240)))
        painter.drawRoundedRect(card_x, card_y, card_w, card_h, 4, 4)

        # 第一行标题
        painter.setPen(QPen(beam_color))
        painter.drawText(card_x + 10, card_y + 16, card_title)

        # 第二行明细
        painter.setFont(QFont("Consolas", 8, QFont.Weight.Normal))
        painter.setPen(QPen(QColor("#ccddee")))
        painter.drawText(card_x + 10, card_y + 34, card_detail)

    def _paint_kline(self, painter: QPainter, margin_left: int, margin_top: int, chart_w: int, chart_h: int):
        df_view, start_i, end_i = self._get_visible_slice()
        if df_view.empty:
            return

        closes = df_view['close'].astype(float).values if 'close' in df_view.columns else np.zeros(len(df_view))
        opens = df_view['open'].astype(float).values if 'open' in df_view.columns else closes
        highs = df_view['high'].astype(float).values if 'high' in df_view.columns else closes
        lows = df_view['low'].astype(float).values if 'low' in df_view.columns else closes
        vols = df_view['vol'].astype(float).values if 'vol' in df_view.columns else np.zeros(len(df_view))
        times = list(df_view.index.astype(str))

        ma5 = df_view['ma5'].astype(float).values if 'ma5' in df_view.columns else []
        ma20 = df_view['ma20'].astype(float).values if 'ma20' in df_view.columns else []
        b_mid = df_view['boll_mid'].astype(float).values if 'boll_mid' in df_view.columns else []
        b_up = df_view['boll_upper'].astype(float).values if 'boll_upper' in df_view.columns else []
        b_dn = df_view['boll_lower'].astype(float).values if 'boll_lower' in df_view.columns else []
        # 🌟 若切片中缺失 BOLL 则即时向量化补齐
        if (len(b_mid) < len(df_view) or len(b_up) < len(df_view) or len(b_dn) < len(df_view)) and len(closes) > 0:
            c_s = pd.Series(closes)
            m_s = c_s.rolling(20, min_periods=1).mean().values
            s_s = c_s.rolling(20, min_periods=1).std(ddof=0).fillna(0.0).values
            b_mid = m_s
            b_up = m_s + 2.0 * s_s
            b_dn = m_s - 2.0 * s_s

        # ⚡ 提取通达信自动通道 (calc_trend_channel) 系列指标
        ch_up = df_view['ch_upper'].astype(float).values if 'ch_upper' in df_view.columns else []
        ch_mid = df_view['ch_mid'].astype(float).values if 'ch_mid' in df_view.columns else []
        ch_dn = df_view['ch_lower'].astype(float).values if 'ch_lower' in df_view.columns else []
        ch_tc2 = int(df_view['ch_tc2'].iloc[-1]) if 'ch_tc2' in df_view.columns and len(df_view) > 0 else 1
        ch_bc2 = int(df_view['ch_bc2'].iloc[-1]) if 'ch_bc2' in df_view.columns and len(df_view) > 0 else 1
        ch_supp_p = float(df_view['ch_supp_price'].iloc[-1]) if 'ch_supp_price' in df_view.columns and len(df_view) > 0 and pd.notna(df_view['ch_supp_price'].iloc[-1]) else 0.0
        ch_supp_days = int(df_view['ch_supp_days'].iloc[-1]) if 'ch_supp_days' in df_view.columns and len(df_view) > 0 and pd.notna(df_view['ch_supp_days'].iloc[-1]) else 0
        ch_supp_slope = float(df_view['ch_supp_slope'].iloc[-1]) if 'ch_supp_slope' in df_view.columns and len(df_view) > 0 and pd.notna(df_view['ch_supp_slope'].iloc[-1]) else 0.0
        ch_supp_slope_deg = float(df_view['ch_supp_slope_deg'].iloc[-1]) if 'ch_supp_slope_deg' in df_view.columns and len(df_view) > 0 and pd.notna(df_view['ch_supp_slope_deg'].iloc[-1]) else 0.0
        ch_supp_pos = float(df_view['ch_supp_pos'].iloc[-1]) if 'ch_supp_pos' in df_view.columns and len(df_view) > 0 and pd.notna(df_view['ch_supp_pos'].iloc[-1]) else 0.0
        ch_slope_deg = float(df_view['ch_slope_deg'].iloc[-1]) if 'ch_slope_deg' in df_view.columns and len(df_view) > 0 and pd.notna(df_view['ch_slope_deg'].iloc[-1]) else 0.0
        ch_pos = float(df_view['ch_pos'].iloc[-1]) if 'ch_pos' in df_view.columns and len(df_view) > 0 and pd.notna(df_view['ch_pos'].iloc[-1]) else 50.0
        rev_line = df_view['reversal_line'].astype(float).values if 'reversal_line' in df_view.columns else []
        rev_last = float(rev_line[-1]) if len(rev_line) > 0 else 0.0

        # 拐点与启动信号
        sig_bot = df_view['sig_bottom'].values if 'sig_bottom' in df_view.columns else np.zeros(len(df_view))
        sig_top_arr = df_view['sig_top'].values if 'sig_top' in df_view.columns else np.zeros(len(df_view))
        sig_launch_arr = df_view['sig_launch'].values if 'sig_launch' in df_view.columns else np.zeros(len(df_view))
        sig_escape_arr = df_view['sig_escape'].values if 'sig_escape' in df_view.columns else np.zeros(len(df_view))

        n = len(df_view)
        if n == 0:
            return

        main_h = int(chart_h * 0.75)
        vol_h = int(chart_h * 0.20)
        vol_top = margin_top + main_h + int(chart_h * 0.05)

        # 🎯 通道严格截止于最高价/最低价波段起点 (遵照通达信规则，历史左侧不画，杜绝左上角冗长斜线与 Y 轴失真)
        total_n = len(self.df_intraday)
        chan_len = max(ch_tc2, ch_bc2)
        global_chan_start = max(0, total_n - chan_len)
        local_chan_start = max(0, global_chan_start - start_i)

        # 全图最高最低价与波段空间 (用于 Fibonacci 黄金分割阶梯稳定呈现，复用预缓存标量)
        full_high, full_low = self._get_cached_kline_extremes(highs, lows)
        fib_range = full_high - full_low

        # 🌟 严格截断界限：低于最低价 10%，高于最高价 10% (杜绝穿底穿顶及底部横线折线)
        min_cutoff = full_low * 0.90
        max_cutoff = full_high * 1.10

        # Y 轴自适应计算：仅将可视区 K 棒和有效波段区间内的通道价格纳入范围，绝不纳入穿底/穿顶虚值
        all_vals = list(highs) + list(lows)
        if len(b_up) > 0:
            all_vals += [x for x in b_up if min_cutoff <= x <= max_cutoff]
        if len(b_dn) > 0:
            all_vals += [x for x in b_dn if min_cutoff <= x <= max_cutoff]

        # 🌟 优化通道上下轨纳入范围：只要数值正向有效且在合理价格包络内 (0.4 * full_low ~ 2.5 * full_high)，均纳入 Y 轴缩放，
        # 杜绝大斜率下行通道起点的高位上轨被 1.10 硬截断剔除导致上轨出界缺失！
        chan_min_cut = max(0.01, full_low * 0.40)
        chan_max_cut = full_high * 2.50
        if len(ch_up) > local_chan_start and local_chan_start < n:
            all_vals += [x for x in ch_up[local_chan_start:] if chan_min_cut <= x <= chan_max_cut]
        if len(ch_dn) > local_chan_start and local_chan_start < n:
            all_vals += [x for x in ch_dn[local_chan_start:] if chan_min_cut <= x <= chan_max_cut]

        if ch_supp_p > 0 and (total_n - ch_supp_days <= end_i) and min_cutoff <= ch_supp_p <= max_cutoff:
            all_vals.append(ch_supp_p)
        if rev_last > 0 and min_cutoff <= rev_last <= max_cutoff:
            all_vals.append(rev_last)

        # 💡 将 SBC 买卖信号价格、开盘价、目标价纳入 Y 轴范围计算，确保买卖线完整显示不被截断
        if self.open_price > 0 and min_cutoff <= self.open_price <= max_cutoff:
            all_vals.append(self.open_price)
        if self.target_sell_min > 0 and min_cutoff <= self.target_sell_min <= max_cutoff:
            all_vals.append(self.target_sell_min)
        if self.signals:
            for sig in self.signals:
                if self._map_signal_to_visible_index(sig, df_view, start_i, end_i) is not None:
                    sig_p = float(sig.get("price", 0.0) if isinstance(sig, dict) else getattr(sig, "price", 0.0))
                    if min_cutoff <= sig_p <= max_cutoff:
                        all_vals.append(sig_p)

        all_vals = [x for x in all_vals if x > 0]
        if not all_vals:
            return

        min_p = min(all_vals) * 0.99
        max_p = max(all_vals) * 1.01
        if max_p <= min_p:
            max_p = min_p + 1.0
        p_range = max_p - min_p

        # 🌟 操盘手实操优化：右侧预留 2 个 K 线位置，彻底消除最新 K 棒贴死右边框及被右轴/买卖点遮挡
        RIGHT_PAD_BARS = 2
        total_slots = max(1, n + RIGHT_PAD_BARS)
        bar_step = chart_w / float(total_slots)
        bar_w = max(2.0, min(24.0, bar_step * 0.7))

        self._coord_info = {
            "ready": True,
            "is_kline": True,
            "min_p": min_p,
            "max_p": max_p,
            "margin_left": margin_left,
            "margin_top": margin_top,
            "chart_w": chart_w,
            "main_h": main_h,
            "times": times,
            "opens": opens,
            "highs": highs,
            "lows": lows,
            "closes": closes,
            "vols": vols,
            "n_items": n,
            "ch_up": ch_up,
            "ch_mid": ch_mid,
            "ch_dn": ch_dn,
            "bar_step": bar_step,
            "right_pad_bars": RIGHT_PAD_BARS,
        }
        tdx_kline_overlay = self._get_tdx_align_overlay()
        if tdx_kline_overlay is not None:
            self._coord_info["tdx_curves"] = {
                k: np.asarray(tdx_kline_overlay.curves[k][start_i:end_i + 1], dtype=float)
                for k in tdx_kline_overlay.curves
            }
            self._coord_info["tdx_today_high"] = float(tdx_kline_overlay.today_high)

        max_v = max(vols) if len(vols) > 0 and max(vols) > 0 else 1.0

        def k_to_y(p_val: float) -> float:
            return margin_top + main_h - ((p_val - min_p) / p_range) * main_h

        def k_to_x(idx_val: int) -> float:
            return margin_left + (idx_val + 0.5) * bar_step

        # 0.9 🌟 绘制通达信同款背景水平标尺网格线 (自适应当前主题)
        theme = SBC_THEMES.get(getattr(self, "theme_mode", "pitch_dark"), SBC_THEMES["pitch_dark"])
        grid_pens = [
            (min_p + p_range * 0.75, theme["grid_color"], Qt.PenStyle.DotLine),
            (min_p + p_range * 0.50, theme["grid_color"], Qt.PenStyle.DashLine),
            (min_p + p_range * 0.25, theme["grid_color"], Qt.PenStyle.DotLine),
        ]
        for gp_val, gp_col, gp_style in grid_pens:
            gy = k_to_y(gp_val)
            painter.setPen(QPen(gp_col, 1, gp_style))
            painter.drawLine(margin_left, int(gy), margin_left + chart_w, int(gy))

        # 1. 🌟 绘制 Fibonacci 黄金分割阶梯线 (基于加载的所有数据价格区间，通达信同款自上而下对齐)
        if fib_range > 1e-4:
            fib_levels = [
                (full_low + fib_range * 0.809, "80.9%", QColor("#FF7700")),  # 高阻位 (如 1231)
                (full_low + fib_range * 0.618, "61.8%", QColor("#FFD700")),  # 黄金阻力 (如 1122)
                (full_low + fib_range * 0.500, "50.0%", QColor("#00E5FF")),  # 中枢位 (如 1055)
                (full_low + fib_range * 0.382, "38.2%", QColor("#FFD700")),  # 黄金支撑 (如 988.5)
                (full_low + fib_range * 0.191, "19.1%", QColor("#00FF88")),  # 强撑位 (如 880.2)
            ]
            fib_start_x = int(margin_left + chart_w * 0.45)  # 短虚线，不遮挡左侧历史 K 线
            fib_end_x = int(margin_left + chart_w)
            for f_val, f_lbl, f_col in fib_levels:
                if min_p <= f_val <= max_p:
                    y_fib = k_to_y(f_val)
                    painter.setPen(QPen(f_col, 1, Qt.PenStyle.DotLine))
                    painter.drawLine(fib_start_x, int(y_fib), fib_end_x, int(y_fib))

        # 1.1 🌟 绘制通达信同款跳空缺口通道带 (灰白半透明通道带，动态阶梯回补，置于蜡烛图与均线下方)
        if getattr(self, "show_gap_channels", True):
            self._draw_gap_channels_kline(
                painter, margin_left, margin_top, chart_w, main_h,
                min_p, max_p, k_to_x, k_to_y, bar_w, n, start_i, end_i, total_n,
                highs, lows
            )

        # 2. 🌟 绘制通达信自动通道三轨 (从波段起点开始，三轨各自独立平滑延伸，Qt 视口自动裁切，绝不掐断整条通道)
        if len(ch_up) > 1 and len(ch_dn) > 1 and local_chan_start < n:
            path_ch_up = QPainterPath()
            path_ch_mid = QPainterPath()
            path_ch_dn = QPainterPath()

            # 2.1 上轨独立绘制 (去除 break，确保通道从起点到终点平滑完整绘制)
            started_up = False
            for i in range(local_chan_start, n):
                v = ch_up[i] if i < len(ch_up) else 0.0
                if v > 0:
                    if not started_up:
                        path_ch_up.moveTo(k_to_x(i), k_to_y(v))
                        started_up = True
                    else:
                        path_ch_up.lineTo(k_to_x(i), k_to_y(v))

            # 2.2 中轨独立绘制
            started_mid = False
            for i in range(local_chan_start, n):
                v = ch_mid[i] if i < len(ch_mid) else 0.0
                if v > 0:
                    if not started_mid:
                        path_ch_mid.moveTo(k_to_x(i), k_to_y(v))
                        started_mid = True
                    else:
                        path_ch_mid.lineTo(k_to_x(i), k_to_y(v))

            # 2.3 下轨独立绘制
            started_dn = False
            for i in range(local_chan_start, n):
                v = ch_dn[i] if i < len(ch_dn) else 0.0
                if v > 0:
                    if not started_dn:
                        path_ch_dn.moveTo(k_to_x(i), k_to_y(v))
                        started_dn = True
                    else:
                        path_ch_dn.lineTo(k_to_x(i), k_to_y(v))

            # 上下轨用通达信亮白色粗实线，中轨用白点划线
            painter.setBrush(Qt.BrushStyle.NoBrush)
            painter.setPen(QPen(QColor("#FFFFFF"), 1.5, Qt.PenStyle.SolidLine))
            painter.drawPath(path_ch_up)
            painter.drawPath(path_ch_dn)
            painter.setPen(QPen(QColor("#C0C0D0"), 1.0, Qt.PenStyle.DashLine))
            painter.drawPath(path_ch_mid)
        # 2.2 🌟 绘制通达信标准 BOLL 布林带 (20, 2) (独立于自动通道，默认开启，快捷键 B 开关)
        if getattr(self, "show_boll", True) and len(b_up) > 1 and len(b_dn) > 1:
            path_b_up = QPainterPath()
            path_b_mid = QPainterPath()
            path_b_dn = QPainterPath()

            started_b = False
            for i in range(n):
                if b_up[i] > 0.01 and b_dn[i] > 0.01:
                    if not started_b:
                        path_b_up.moveTo(k_to_x(i), k_to_y(b_up[i]))
                        path_b_dn.moveTo(k_to_x(i), k_to_y(b_dn[i]))
                        if len(b_mid) > i and b_mid[i] > 0.01:
                            path_b_mid.moveTo(k_to_x(i), k_to_y(b_mid[i]))
                        started_b = True
                    else:
                        path_b_up.lineTo(k_to_x(i), k_to_y(b_up[i]))
                        path_b_dn.lineTo(k_to_x(i), k_to_y(b_dn[i]))
                        if len(b_mid) > i and b_mid[i] > 0.01:
                            path_b_mid.lineTo(k_to_x(i), k_to_y(b_mid[i]))

            # 通达信经典三轨配色与线型：
            painter.setBrush(Qt.BrushStyle.NoBrush)
            # 上轨 (UB): 亮黄细虚线 (1.2px)
            painter.setPen(QPen(QColor("#F59E0B"), 1.2, Qt.PenStyle.DashLine))
            painter.drawPath(path_b_up)
            # 中轨 (MID / BOLL): 纯白细点线 (1.0px)
            painter.setPen(QPen(QColor("#E2E8F0"), 1.0, Qt.PenStyle.DotLine))
            painter.drawPath(path_b_mid)
            # 下轨 (LB): 洋红紫粉细虚线 (1.2px)
            painter.setPen(QPen(QColor("#EC4899"), 1.2, Qt.PenStyle.DashLine))
            painter.drawPath(path_b_dn)

        # 3. 🌟 绘制通达信翻转线 (reversal_line)
        if len(rev_line) > 1:
            path_rev = QPainterPath()
            path_rev.moveTo(k_to_x(0), k_to_y(rev_line[0]))
            for i in range(1, n):
                if rev_line[i] > 0:
                    path_rev.lineTo(k_to_x(i), k_to_y(rev_line[i]))
            painter.setBrush(Qt.BrushStyle.NoBrush)
            painter.setPen(QPen(QColor("#FFCC00"), 1.2, Qt.PenStyle.SolidLine))
            painter.drawPath(path_rev)

        # 4. 绘制 MA 均线 (MA5 金黄, MA20 紫红)
        if len(ma5) > 1:
            path_m5 = QPainterPath()
            path_m5.moveTo(k_to_x(0), k_to_y(ma5[0]))
            for i in range(1, n):
                if ma5[i] > 0: path_m5.lineTo(k_to_x(i), k_to_y(ma5[i]))
            painter.setBrush(Qt.BrushStyle.NoBrush)
            painter.setPen(QPen(QColor("#ffd700"), 1))
            painter.drawPath(path_m5)

        if len(ma20) > 1:
            path_m20 = QPainterPath()
            path_m20.moveTo(k_to_x(0), k_to_y(ma20[0]))
            for i in range(1, n):
                if ma20[i] > 0: path_m20.lineTo(k_to_x(i), k_to_y(ma20[i]))
            painter.setBrush(Qt.BrushStyle.NoBrush)
            painter.setPen(QPen(QColor("#ff00ff"), 1))
            painter.drawPath(path_m20)

        # 5. 🌟 绘制通达信上涨斜率支撑线 (KX DRAWLINE 斜向实体线)
        if ch_supp_p > 0:
            y_supp = k_to_y(ch_supp_p)

            supp_global_start = max(0, total_n - 1 - ch_supp_days)
            if supp_global_start <= end_i and 0 < ch_supp_days < total_n:
                supp_local_start = max(0, supp_global_start - start_i)
                p_start = ch_supp_p - ch_supp_slope * (total_n - 1 - (start_i + supp_local_start))
                x_s0 = k_to_x(supp_local_start)
                y_s0 = k_to_y(p_start)
                x_s1 = k_to_x(n - 1)
                y_s1 = y_supp
                painter.setPen(QPen(QColor("#FFD700"), 2.0, Qt.PenStyle.SolidLine))
                painter.drawLine(int(x_s0), int(y_s0), int(x_s1), int(y_s1))

        # 5.1 🌟 绘制通达信同款最近低点水平支撑虚线 (完全对齐 calc_trend_channel 向量化通道引擎输出)
        ch_lower_p = float(df_view['ch_anchor_low_price'].iloc[-1]) if 'ch_anchor_low_price' in df_view.columns and len(df_view) > 0 and pd.notna(df_view['ch_anchor_low_price'].iloc[-1]) else 0.0
        
        low_global_start = max(0, total_n - ch_bc2)
        if low_global_start <= end_i and ch_lower_p > 0:
            low_local_start = max(0, low_global_start - start_i)
            if 0 <= low_local_start < n:
                x_low_s0 = k_to_x(low_local_start)
                y_low_s0 = k_to_y(ch_lower_p)
                x_low_s1 = k_to_x(n - 1)

                # 黄色垂直引导虚线
                painter.setPen(QPen(QColor(255, 215, 0, 180), 1.2, Qt.PenStyle.DashLine))
                painter.drawLine(int(x_low_s0), int(margin_top + main_h), int(x_low_s0), int(margin_top))

                # 🌟 最近低点向右水平延伸支撑虚线 (青色虚线)
                painter.setPen(QPen(QColor(0, 255, 255, 200), 1.2, Qt.PenStyle.DashLine))
                painter.drawLine(int(x_low_s0), int(y_low_s0), int(x_low_s1), int(y_low_s0))

        # 提取神奇九转 (TD Sequential 9) 序列
        td_up_arr = df_view['td_sell_count'].values if 'td_sell_count' in df_view.columns else (
            df_view['td_up_label'].values if 'td_up_label' in df_view.columns else np.zeros(len(df_view))
        )
        td_dn_arr = df_view['td_buy_count'].values if 'td_buy_count' in df_view.columns else (
            df_view['td_dn_label'].values if 'td_dn_label' in df_view.columns else np.zeros(len(df_view))
        )
        if (len(td_up_arr) == 0 or np.all(td_up_arr == 0)) and len(closes) >= 5:
            td_up_arr = np.zeros(n, dtype=int)
            td_dn_arr = np.zeros(n, dtype=int)
            cur_u, cur_d = 0, 0
            for i_td in range(4, n):
                if closes[i_td] > closes[i_td - 4]:
                    cur_u = 1 if cur_u >= 9 else (cur_u + 1)
                    cur_d = 0
                    td_up_arr[i_td] = cur_u
                elif closes[i_td] < closes[i_td - 4]:
                    cur_d = 1 if cur_d >= 9 else (cur_d + 1)
                    cur_u = 0
                    td_dn_arr[i_td] = cur_d
                else:
                    cur_u, cur_d = 0, 0

        # 🌟 局部 10 根 K 棒窗口极值去重 (相邻 10 根 K 线内只在真正最高/最低极值点标注价格数字，彻底解决数字扎堆挤爆)
        show_top_price = np.zeros(n, dtype=bool)
        show_bot_price = np.zeros(n, dtype=bool)
        for i in range(n):
            if i < len(sig_top_arr) and sig_top_arr[i] == 1:
                w_s = max(0, i - 5)
                w_e = min(n, i + 6)
                cands = [highs[j] for j in range(w_s, w_e) if j < len(sig_top_arr) and sig_top_arr[j] == 1]
                if cands and highs[i] >= max(cands):
                    show_top_price[i] = True

            if i < len(sig_bot) and sig_bot[i] == 1:
                w_s = max(0, i - 5)
                w_e = min(n, i + 6)
                cands = [lows[j] for j in range(w_s, w_e) if j < len(sig_bot) and sig_bot[j] == 1]
                if cands and lows[i] <= min(cands):
                    show_bot_price[i] = True

        # 🌟 7.1 启动信号 (sig_launch) 与 逃顶信号 (sig_escape) 波段聚类精简 (去重合并，首尾统计，中间仅保留精致微图标)
        def _cluster_signals(sig_arr: np.ndarray, max_gap: int = 4) -> Dict[int, Dict[str, Any]]:
            sig_indices = [i for i in range(len(sig_arr)) if sig_arr[i] == 1]
            if not sig_indices:
                return {}
            clusters = []
            curr_cluster = [sig_indices[0]]
            for idx in sig_indices[1:]:
                if idx - curr_cluster[-1] <= max_gap:
                    curr_cluster.append(idx)
                else:
                    clusters.append(curr_cluster)
                    curr_cluster = [idx]
            if curr_cluster:
                clusters.append(curr_cluster)

            draw_plan = {}
            for cl in clusters:
                cnt = len(cl)
                if cnt == 1:
                    draw_plan[cl[0]] = {'role': 'single', 'count': 1, 'seq': 1}
                else:
                    for seq, idx in enumerate(cl, 1):
                        if seq == 1:
                            draw_plan[idx] = {'role': 'first', 'count': cnt, 'seq': 1}
                        elif seq == cnt:
                            draw_plan[idx] = {'role': 'last', 'count': cnt, 'seq': cnt}
                        else:
                            draw_plan[idx] = {'role': 'middle', 'count': cnt, 'seq': seq}
            return draw_plan

        launch_plan = _cluster_signals(sig_launch_arr, max_gap=4)
        escape_plan = _cluster_signals(sig_escape_arr, max_gap=4)

        # 6. 绘制 K 线蜡烛实体、影线、神奇九转与拐点信号
        for i in range(n):
            x_c = k_to_x(i)
            y_op = k_to_y(opens[i])
            y_cl = k_to_y(closes[i])
            y_hi = k_to_y(highs[i])
            y_lo = k_to_y(lows[i])

            is_up = closes[i] >= opens[i]
            color = QColor("#ff4444") if is_up else QColor("#00e5ff")

            painter.setPen(QPen(color, 1))
            painter.drawLine(int(x_c), int(y_hi), int(x_c), int(y_lo))

            y_top_c = min(y_op, y_cl)
            body_h = max(1.5, abs(y_cl - y_op))
            painter.setBrush(QBrush(color if is_up else QColor("#0c0d14")))
            painter.drawRect(int(x_c - bar_w / 2), int(y_top_c), int(bar_w), int(body_h))

            # 副图成交量柱
            vh = (vols[i] / max_v) * vol_h
            vy = vol_top + vol_h - vh
            painter.setBrush(QBrush(color))
            painter.drawRect(int(x_c - bar_w / 2), int(vy), int(bar_w), int(vh))

            # 🌟 6.1 绘制通达信神奇九转 (TD Sequential 9) 序列 (过滤 <4 碎片杂音，仅在成熟序列与变盘点显示)
            # 上涨九转 (卖出结构)：上方绘制粉色 4~8 与醒目红底 9 胶囊 (连续 9 转仅首个画胶囊)
            if i < len(td_up_arr) and td_up_arr[i] >= 4:
                num = int(td_up_arr[i])
                is_first_9 = (num == 9) and (i == 0 or td_up_arr[i-1] != 9)
                if is_first_9:
                    painter.setFont(QFont("Arial", 8, QFont.Weight.Bold))
                    painter.setPen(QPen(QColor("#FF0055"), 1))
                    painter.setBrush(QBrush(QColor("#450018")))
                    painter.drawRoundedRect(int(x_c - 8), int(y_hi - 22), 16, 14, 3, 3)
                    painter.setPen(QPen(QColor("#FFFFFF")))
                    painter.drawText(int(x_c - 4), int(y_hi - 11), "9")
                else:
                    painter.setFont(QFont("Arial", 7, QFont.Weight.Bold))
                    painter.setPen(QPen(QColor("#FF0055") if num == 9 else QColor("#FF77AA")))
                    painter.drawText(int(x_c - 3), int(y_hi - 9), str(num))

            # 下跌九转 (买入结构)：下方绘制薄荷绿 4~8 与醒目青绿底 9 胶囊 (连续 9 转仅首个画胶囊)
            if i < len(td_dn_arr) and td_dn_arr[i] >= 4:
                num = int(td_dn_arr[i])
                is_first_9 = (num == 9) and (i == 0 or td_dn_arr[i-1] != 9)
                if is_first_9:
                    painter.setFont(QFont("Arial", 8, QFont.Weight.Bold))
                    painter.setPen(QPen(QColor("#00E5FF"), 1))
                    painter.setBrush(QBrush(QColor("#003325")))
                    painter.drawRoundedRect(int(x_c - 8), int(y_lo + 8), 16, 14, 3, 3)
                    painter.setPen(QPen(QColor("#FFFFFF")))
                    painter.drawText(int(x_c - 4), int(y_lo + 19), "9")
                else:
                    painter.setFont(QFont("Arial", 7, QFont.Weight.Bold))
                    painter.setPen(QPen(QColor("#00E5FF") if num == 9 else QColor("#00FF88")))
                    painter.drawText(int(x_c - 3), int(y_lo + 17), str(num))

            # 🌟 7. 绘制通达信见底/见顶局部 10 根 K 棒极值价格 (移除密集杂乱的红点/青点，仅保留真正波段极值价格)
            if i < len(sig_bot) and sig_bot[i] == 1 and show_bot_price[i]:
                painter.setFont(QFont("Consolas", 7, QFont.Weight.Bold))
                painter.setPen(QPen(QColor("#00FFFF")))
                y_offset = (y_lo + 26) if (i < len(td_dn_arr) and td_dn_arr[i] >= 4) else (y_lo + 16)
                painter.drawText(int(x_c - 16), int(y_offset), f"{lows[i]:.2f}")

            if i < len(sig_top_arr) and sig_top_arr[i] == 1 and show_top_price[i]:
                painter.setFont(QFont("Consolas", 7, QFont.Weight.Bold))
                painter.setPen(QPen(QColor("#FF7777")))
                y_offset = (y_hi - 24) if (i < len(td_up_arr) and td_up_arr[i] >= 4) else (y_hi - 10)
                painter.drawText(int(x_c - 16), int(y_offset), f"{highs[i]:.2f}")

            # 🌟 7.2 启动信号 (sig_launch)：首尾统计，中间仅保留精致微图标
            if i in launch_plan:
                info = launch_plan[i]
                role = info['role']
                total_c = info['count']
                seq_c = info['seq']
                if role == 'single':
                    lbl_la = "🚀启动"
                    painter.setFont(QFont("Microsoft YaHei", 7, QFont.Weight.Bold))
                    painter.setPen(QPen(QColor("#FF007F"), 1))
                    painter.setBrush(QBrush(QColor("#2A0015")))
                    painter.drawRoundedRect(int(x_c - 18), int(y_lo + 14), 36, 14, 2, 2)
                    painter.setPen(QPen(QColor("#FF66AA")))
                    painter.drawText(int(x_c - 16), int(y_lo + 25), lbl_la)
                elif role == 'first':
                    lbl_la = f"🚀启动×{total_c}"
                    tw = 44 if total_c < 10 else 48
                    painter.setFont(QFont("Microsoft YaHei", 7, QFont.Weight.Bold))
                    painter.setPen(QPen(QColor("#FF007F"), 1))
                    painter.setBrush(QBrush(QColor("#35001C")))
                    painter.drawRoundedRect(int(x_c - tw / 2), int(y_lo + 14), tw, 14, 2, 2)
                    painter.setPen(QPen(QColor("#FF66AA")))
                    painter.drawText(int(x_c - tw / 2 + 2), int(y_lo + 25), lbl_la)
                elif role == 'last':
                    lbl_la = f"🚀{seq_c}/{total_c}"
                    tw = 32
                    painter.setFont(QFont("Consolas", 7, QFont.Weight.Bold))
                    painter.setPen(QPen(QColor("#FF007F"), 1))
                    painter.setBrush(QBrush(QColor("#2A0015")))
                    painter.drawRoundedRect(int(x_c - tw / 2), int(y_lo + 14), tw, 14, 2, 2)
                    painter.setPen(QPen(QColor("#FF88CC")))
                    painter.drawText(int(x_c - tw / 2 + 3), int(y_lo + 25), lbl_la)
                else:
                    # 中间节点：取消大方框文字，仅保留粉紫色精巧微箭头，零遮挡
                    painter.setPen(QPen(QColor("#FF007F"), 1))
                    painter.setBrush(QBrush(QColor("#FF3399")))
                    tri = QPolygon([
                        QPoint(int(x_c), int(y_lo + 12)),
                        QPoint(int(x_c - 3), int(y_lo + 17)),
                        QPoint(int(x_c + 3), int(y_lo + 17))
                    ])
                    painter.drawPolygon(tri)

            # 🌟 7.3 逃顶信号 (sig_escape)：首尾统计，中间仅保留精致微图标
            if i in escape_plan:
                info = escape_plan[i]
                role = info['role']
                total_c = info['count']
                seq_c = info['seq']
                if role == 'single':
                    lbl_es = "⚠️逃顶"
                    painter.setFont(QFont("Microsoft YaHei", 7, QFont.Weight.Bold))
                    painter.setPen(QPen(QColor("#FFAA00"), 1))
                    painter.setBrush(QBrush(QColor("#2A1E00")))
                    painter.drawRoundedRect(int(x_c - 18), int(y_hi - 24), 36, 14, 2, 2)
                    painter.setPen(QPen(QColor("#FFDD66")))
                    painter.drawText(int(x_c - 16), int(y_hi - 13), lbl_es)
                elif role == 'first':
                    lbl_es = f"⚠️逃顶×{total_c}"
                    tw = 44 if total_c < 10 else 48
                    painter.setFont(QFont("Microsoft YaHei", 7, QFont.Weight.Bold))
                    painter.setPen(QPen(QColor("#FFAA00"), 1))
                    painter.setBrush(QBrush(QColor("#352400")))
                    painter.drawRoundedRect(int(x_c - tw / 2), int(y_hi - 24), tw, 14, 2, 2)
                    painter.setPen(QPen(QColor("#FFDD66")))
                    painter.drawText(int(x_c - tw / 2 + 2), int(y_hi - 13), lbl_es)
                elif role == 'last':
                    lbl_es = f"⚠️{seq_c}/{total_c}"
                    tw = 32
                    painter.setFont(QFont("Consolas", 7, QFont.Weight.Bold))
                    painter.setPen(QPen(QColor("#FFAA00"), 1))
                    painter.setBrush(QBrush(QColor("#2A1E00")))
                    painter.drawRoundedRect(int(x_c - tw / 2), int(y_hi - 24), tw, 14, 2, 2)
                    painter.setPen(QPen(QColor("#FFE088")))
                    painter.drawText(int(x_c - tw / 2 + 3), int(y_hi - 13), lbl_es)
                else:
                    # 中间节点：取消大方框文字，仅保留金黄色精巧微倒三角，零遮挡
                    painter.setPen(QPen(QColor("#FFAA00"), 1))
                    painter.setBrush(QBrush(QColor("#FFCC00")))
                    tri = QPolygon([
                        QPoint(int(x_c), int(y_hi - 10)),
                        QPoint(int(x_c - 3), int(y_hi - 15)),
                        QPoint(int(x_c + 3), int(y_hi - 15))
                    ])
                    painter.drawPolygon(tri)

        # 8. 🌟 统一收集右侧 Y 轴基准线与标签 (黄金分割、支撑、反转、开盘、止盈目标)
        # 完全移到右侧边栏刻度区，彻底消除主图内部悬浮框遮挡蜡烛图和通道线的问题
        right_axis_labels = []

        # 8.1 黄金分割阶梯线
        if fib_range > 1e-4:
            fib_levels = [
                (full_low + fib_range * 0.809, "80.9%", QColor("#FF7700")),  # 高阻位
                (full_low + fib_range * 0.618, "61.8%", QColor("#FFD700")),  # 黄金阻力
                (full_low + fib_range * 0.500, "50.0%", QColor("#00E5FF")),  # 中枢位
                (full_low + fib_range * 0.382, "38.2%", QColor("#FFD700")),  # 黄金支撑
                (full_low + fib_range * 0.191, "19.1%", QColor("#00FF88")),  # 强撑位
            ]
            fib_start_x = int(margin_left + chart_w * 0.45)
            fib_end_x = int(margin_left + chart_w)
            for f_val, f_lbl, f_col in fib_levels:
                if min_p <= f_val <= max_p:
                    y_fib = k_to_y(f_val)
                    painter.setPen(QPen(f_col, 1, Qt.PenStyle.DotLine))
                    painter.drawLine(fib_start_x, int(y_fib), fib_end_x, int(y_fib))
                    right_axis_labels.append((y_fib, f"{f_val:.1f} {f_lbl}", f_col, QFont("Consolas", 7)))

        # 8.2 通达信通道三轨右侧 Y 轴标签 (上轨、中轨、下轨)
        ch_up_last = float(ch_up[-1]) if len(ch_up) > 0 else 0.0
        ch_mid_last = float(ch_mid[-1]) if len(ch_mid) > 0 else 0.0
        ch_dn_last = float(ch_dn[-1]) if len(ch_dn) > 0 else 0.0

        if ch_up_last > 0 and min_p <= ch_up_last <= max_p:
            right_axis_labels.append((k_to_y(ch_up_last), f"上:{ch_up_last:.2f}", QColor("#FFFFFF"), QFont("Microsoft YaHei", 7, QFont.Weight.Bold)))
        if ch_mid_last > 0 and min_p <= ch_mid_last <= max_p:
            right_axis_labels.append((k_to_y(ch_mid_last), f"中:{ch_mid_last:.2f}", QColor("#B0B0C0"), QFont("Microsoft YaHei", 7)))
        if ch_dn_last > 0 and min_p <= ch_dn_last <= max_p:
            right_axis_labels.append((k_to_y(ch_dn_last), f"下:{ch_dn_last:.2f}", QColor("#FFFFFF"), QFont("Microsoft YaHei", 7, QFont.Weight.Bold)))

        # 8.3 上涨支撑线 (ch_supp_p) 右侧标签与短水平虚线
        if ch_supp_p > 0 and min_p <= ch_supp_p <= max_p:
            y_supp_line = k_to_y(ch_supp_p)
            painter.setPen(QPen(QColor("#FF4444"), 1, Qt.PenStyle.DashLine))
            painter.drawLine(int(margin_left + chart_w * 0.50), int(y_supp_line), int(margin_left + chart_w), int(y_supp_line))
            right_axis_labels.append((y_supp_line, f"撑:{ch_supp_p:.2f}", QColor("#FF4444"), QFont("Microsoft YaHei", 7, QFont.Weight.Bold)))

        k_dec = 3 if is_fund_or_etf(getattr(self, "code", "")) else 2
        min_valid_kp = 0.001 if k_dec == 3 else 1.0
        # 8.3 翻转线 (rev_last) 右侧标签与短水平虚线
        if rev_last > 0 and min_p <= rev_last <= max_p:
            y_rev_line = k_to_y(rev_last)
            painter.setPen(QPen(QColor("#00FF88"), 1, Qt.PenStyle.DashLine))
            painter.drawLine(int(margin_left + chart_w * 0.50), int(y_rev_line), int(margin_left + chart_w), int(y_rev_line))
            right_axis_labels.append((y_rev_line, f"转:{rev_last:.{k_dec}f}", QColor("#00FF88"), QFont("Microsoft YaHei", 7, QFont.Weight.Bold)))

        # 8.4 开盘基准线 (self.open_price) 右侧标签
        if self.open_price > 0 and min_p <= self.open_price <= max_p:
            y_op_line = k_to_y(self.open_price)
            painter.setPen(QPen(QColor("#FF4444"), 1, Qt.PenStyle.DashLine))
            painter.drawLine(int(margin_left + chart_w * 0.35), int(y_op_line), int(margin_left + chart_w), int(y_op_line))
            right_axis_labels.append((y_op_line, f"开:{self.open_price:.{k_dec}f}", QColor("#FF4444"), QFont("Microsoft YaHei", 7, QFont.Weight.Bold)))

        # 8.5 止盈目标线 (self.target_sell_min) 右侧标签
        if self.target_sell_min > 0 and min_p <= self.target_sell_min <= max_p:
            y_tmin_line = k_to_y(self.target_sell_min)
            painter.setPen(QPen(QColor("#00FF88"), 1, Qt.PenStyle.DashDotLine))
            painter.drawLine(int(margin_left + chart_w * 0.35), int(y_tmin_line), int(margin_left + chart_w), int(y_tmin_line))
            right_axis_labels.append((y_tmin_line, f"目:{self.target_sell_min:.{k_dec}f}", QColor("#00FF88"), QFont("Microsoft YaHei", 7, QFont.Weight.Bold)))

        if tdx_kline_overlay is not None:
            self._draw_tdx_align_kline(
                painter, margin_left, margin_top, chart_w, main_h, min_p, max_p,
                k_to_x, k_to_y, start_i, end_i, tdx_kline_overlay, right_axis_labels, k_dec=k_dec
            )

        # 🌟 统一渲染右侧 Y 轴标签（带垂直防重叠智能微调）
        if right_axis_labels:
            right_axis_labels.sort(key=lambda item: item[0])
            adjusted_labels = []
            min_y_gap = 12.0
            last_drawn_y = -999.0
            for raw_y, text, col, font in right_axis_labels:
                target_y = max(raw_y, last_drawn_y + min_y_gap)
                target_y = max(margin_top + 8, min(margin_top + main_h - 2, target_y))
                adjusted_labels.append((target_y, text, col, font))
                last_drawn_y = target_y

            for adj_y, text, col, font in adjusted_labels:
                painter.setFont(font)
                painter.setPen(QPen(col))
                painter.drawText(int(margin_left + chart_w + 3), int(adj_y + 3), text)

        self._draw_tdx_align_readout(painter, margin_left, margin_top, chart_h, tdx_kline_overlay, p_dec=k_dec)

        # 9. 🌟 绘制 SBC 买卖信号 (自适应智能避让 K 线实体 + 布局缓存 + 半透明毛玻璃 + 高对比度清晰设计)
        if self.signals:
            # 🚀 性能优化：引入 2D 防碰撞避让布局缓存。当视口、几何与选中状态未变时，0ms 极速复用上一帧布局
            layout_token = (
                getattr(self, "_data_revision", 0),
                id(self.signals),
                len(self.signals),
                start_i,
                end_i,
                int(chart_w),
                int(main_h),
                getattr(self, "selected_trade_id", None),
                round(min_p, 4),
                round(max_p, 4)
            )

            if getattr(self, "_cached_kline_layout_token", None) == layout_token and hasattr(self, "_cached_kline_layout_items"):
                layout_items = self._cached_kline_layout_items
                self._signal_hit_boxes.extend(self._cached_kline_hit_boxes)
            else:
                times_k = [str(t).strip() for t in df_view.index]
                last_k_time = times_k[-1] if times_k else ""
                today_str = last_k_time[:10] if len(last_k_time) >= 10 and "-" in last_k_time[:10] else ""

                layout_items = []
                cached_hit_boxes = []
                placed_boxes = []

                for sig_idx, sig in enumerate(self.signals):
                    sig_p = float(sig.get("price", 0.0) if isinstance(sig, dict) else getattr(sig, "price", 0.0))
                    if sig_p <= 0:
                        continue

                    sig_t_raw = str(sig.get("timestamp", sig.get("time", "")) if isinstance(sig, dict) else getattr(sig, "timestamp", getattr(sig, "time", ""))).strip()
                    action_type = str(sig.get("action", sig.get("type", "sell")) if isinstance(sig, dict) else getattr(sig, "action", getattr(sig, "type", "sell"))).lower()
                    is_buy = "buy" in action_type or "买" in action_type
                    trade_id_val = sig.get("trade_id") if isinstance(sig, dict) else getattr(sig, "trade_id", None)
                    is_selected_trade = (trade_id_val is not None and trade_id_val == self.selected_trade_id)

                    border_color = QColor("#FFD700") if is_selected_trade else (QColor("#00ff88") if is_buy else QColor("#ff4d4f"))
                    bg_color = QColor(48, 38, 10, 230) if is_selected_trade else (QColor(10, 32, 18, 190) if is_buy else QColor(36, 12, 16, 190))
                    fg_color = QColor("#ffffff")
                    dot_color = QColor("#FFD700") if is_selected_trade else (QColor("#00ff88") if is_buy else QColor("#ff4d4f"))

                    y_s = k_to_y(sig_p)

                    sig_hm = sig_t_raw.split()[-1][:5] if " " in sig_t_raw else sig_t_raw[:5]
                    sig_d = sig_t_raw[:10] if len(sig_t_raw) >= 10 else sig_t_raw

                    idx_k = self._map_signal_to_visible_index(sig, df_view, start_i, end_i)
                    if idx_k is None:
                        if self.period_mode in ["day", "2d", "2k", "3k", "week", "month"]:
                            for ki, tk in enumerate(times_k):
                                if str(tk).startswith(sig_d):
                                    idx_k = ki
                                    break
                        else:
                            for ki, tk in enumerate(times_k):
                                if str(tk).startswith(sig_d) and sig_hm in str(tk):
                                    idx_k = ki
                                    break

                    if idx_k is None or idx_k < 0 or idx_k >= n:
                        continue

                    if 0 <= idx_k < n:
                        x_k = k_to_x(idx_k)
                        y_hi_k = k_to_y(highs[idx_k])
                        y_lo_k = k_to_y(lows[idx_k])

                        pnl_pct_v = sig.get("pnl_pct") if isinstance(sig, dict) else getattr(sig, "pnl_pct", None)

                        # 💡 【买卖点自适应简略显示】：未选中时采用紧凑格式，选中时展开完整详情，大幅减少像素宽度
                        if is_selected_trade:
                            if not is_buy and pnl_pct_v is not None:
                                lbl_text = f"🔴 卖:{sig_p:.2f} ({float(pnl_pct_v):+.1f}%)"
                            else:
                                lbl_text = f"🟢 买:{sig_p:.2f}"
                        else:
                            # 简略紧凑模式：买点显示 买:价格(保留1位)；卖点突出收益率(若有)或精简价格
                            if is_buy:
                                lbl_text = f"买:{sig_p:.1f}"
                            else:
                                if pnl_pct_v is not None:
                                    lbl_text = f"卖:{float(pnl_pct_v):+.1f}%"
                                else:
                                    lbl_text = f"卖:{sig_p:.1f}"

                        painter.setFont(QFont("Consolas", 8, QFont.Weight.Bold))
                        fm = painter.fontMetrics()
                        tw_k = fm.horizontalAdvance(lbl_text) + 8
                        th_k = fm.height() + 4

                        # 💡 【2D 包围盒真实防碰撞避让算法】：尝试避开K棒实体影线与上下错层
                        target_x_base = x_k - tw_k / 2
                        target_y_base = y_lo_k + 8 if is_buy else y_hi_k - th_k - 8

                        dy_layers = [0, 1, -1, 2, -2, 3, -3]
                        dx_offsets = [0, 10, -10, 20, -20]
                        found_rect = None
                        is_micro_mode = False

                        for dy_l in dy_layers:
                            for dx_o in dx_offsets:
                                cand_y = int(target_y_base + dy_l * (th_k + 4))
                                cand_x = int(target_x_base + dx_o)
                                cand_x = int(max(margin_left + 2, min(margin_left + chart_w - tw_k - 2, cand_x)))
                                cand_y = int(max(margin_top + 2, min(margin_top + main_h - th_k - 2, cand_y)))
                                cand_rect = QRect(cand_x, cand_y, tw_k, th_k)

                                # 检查与已放置矩形是否碰撞 (预留 2px 呼吸间距)
                                padded = cand_rect.adjusted(-2, -2, 2, 2)
                                if not any(padded.intersects(box) for box in placed_boxes):
                                    found_rect = cand_rect
                                    break
                            if found_rect:
                                break

                        mb_w, mb_h = 16, 16
                        if not found_rect:
                            # 极端拥挤场景：降级为微型紧凑圆标 Micro-Badge (16x16px)
                            is_micro_mode = True
                            mb_x = int(max(margin_left + 2, min(margin_left + chart_w - mb_w - 2, x_k - mb_w / 2)))
                            mb_y = int(max(margin_top + 2, min(margin_top + main_h - mb_h - 2, target_y_base)))
                            found_rect = QRect(mb_x, mb_y, mb_w, mb_h)

                        placed_boxes.append(found_rect)

                        # 注册点击区域
                        hit_box = {
                            "rect": found_rect,
                            "trade_id": trade_id_val,
                            "sig": sig,
                            "x": x_k,
                            "y": y_s,
                            "is_buy": is_buy
                        }
                        cached_hit_boxes.append(hit_box)
                        self._signal_hit_boxes.append(hit_box)

                        layout_items.append({
                            "found_rect": found_rect,
                            "x_k": x_k,
                            "y_s": y_s,
                            "is_buy": is_buy,
                            "is_selected_trade": is_selected_trade,
                            "lbl_text": lbl_text,
                            "border_color": border_color,
                            "bg_color": bg_color,
                            "fg_color": fg_color,
                            "dot_color": dot_color,
                            "is_micro_mode": is_micro_mode,
                            "mb_w": mb_w,
                            "mb_h": mb_h,
                        })

                self._cached_kline_layout_token = layout_token
                self._cached_kline_layout_items = layout_items
                self._cached_kline_hit_boxes = cached_hit_boxes

            # 批量绘制所有 K 线信号标签
            painter.setFont(QFont("Consolas", 8, QFont.Weight.Bold))
            for item in layout_items:
                found_rect = item["found_rect"]
                x_k = item["x_k"]
                y_s = item["y_s"]
                is_buy = item["is_buy"]
                is_selected_trade = item["is_selected_trade"]
                lbl_text = item["lbl_text"]
                border_color = item["border_color"]
                bg_color = item["bg_color"]
                fg_color = item["fg_color"]
                dot_color = item["dot_color"]
                is_micro_mode = item["is_micro_mode"]
                tag_kx, tag_ky = found_rect.x(), found_rect.y()
                tw_actual, th_actual = found_rect.width(), found_rect.height()

                # 1. 绘制垂直贯穿虚线
                painter.setPen(QPen(QColor(border_color.red(), border_color.green(), border_color.blue(), 90), 1, Qt.PenStyle.DotLine))
                painter.drawLine(int(x_k), int(margin_top + main_h), int(x_k), int(margin_top))

                # 2. 从标签框连接到实际成交价的精巧微引线
                painter.setPen(QPen(QColor(border_color.red(), border_color.green(), border_color.blue(), 170), 1, Qt.PenStyle.SolidLine))
                painter.drawLine(int(x_k), int(y_s), int(tag_kx + tw_actual / 2), int(tag_ky + th_actual if tag_ky < y_s else tag_ky))

                # 3. 实际成交价处的精巧圆点
                painter.setPen(QPen(QColor("#ffffff") if not is_selected_trade else QColor("#FFD700"), 1.2))
                painter.setBrush(QBrush(dot_color))
                painter.drawEllipse(int(x_k - 3), int(y_s - 3), 6, 6)

                # 4. 绘制标签实体 (微型徽章模式 vs 紧凑胶囊模式)
                if is_micro_mode:
                    painter.setPen(QPen(border_color, 1.5 if is_selected_trade else 1.0))
                    painter.setBrush(QBrush(bg_color))
                    painter.drawEllipse(tag_kx, tag_ky, item["mb_w"], item["mb_h"])
                    painter.setPen(QPen(fg_color))
                    painter.drawText(found_rect, Qt.AlignmentFlag.AlignCenter, "▲" if is_buy else "▼")
                else:
                    painter.setPen(QPen(border_color, 1.8 if is_selected_trade else 1.2))
                    painter.setBrush(bg_color)
                    painter.drawRoundedRect(tag_kx, tag_ky, tw_actual, th_actual, 3, 3)
                    painter.setPen(QPen(fg_color))
                    painter.drawText(tag_kx + 4, tag_ky + th_actual - 4, lbl_text)

            # 绘制当前选中的回测交易收益光束与详情卡片
            if self.selected_trade_id is not None:
                self._draw_selected_trade_linkage(painter, margin_left, margin_top, chart_w, main_h)

        # 11. 🌟 快捷键 R 自适应策略测算信号点与基准线绘制
        if getattr(self, 'auto_eval_enabled', True) and getattr(self, 'strategy_eval_result', None):
            res_strat = self.strategy_eval_result
            is_matched = res_strat.get("is_matched", False)
            strat_period = str(res_strat.get("period", self.period_mode)).upper()

            if is_matched:
                entry_p = float(res_strat.get("entry_price", 0.0))
                stop_p = float(res_strat.get("stop_loss", 0.0))
                tgt_p1 = float(res_strat.get("target_price_1", 0.0))
                score_v = res_strat.get("score", 0)

                # 突破 K 棒在可视切片中的 X 位置
                brk_idx_local = n - 1
                brk_raw = res_strat.get("breakout_bar_idx", -1)
                if brk_raw >= 0:
                    brk_idx_local = max(0, min(n - 1, brk_raw - start_i))

                x_brk = k_to_x(brk_idx_local)
                y_entry = k_to_y(entry_p) if (entry_p > 0 and min_p <= entry_p <= max_p) else k_to_y(closes[brk_idx_local])

                # 11.1 遍历绘制与通达信 100% 完全对齐的【明亮绿色垂直细虚线】与【| 逆势先锋】标记
                pioneer_list = res_strat.get("pioneer_sig_indices", [])
                if not pioneer_list and brk_raw >= 0:
                    pioneer_list = [brk_raw]

                for p_idx_raw in pioneer_list:
                    if p_idx_raw < 0:
                        continue
                    p_idx_local = p_idx_raw - start_i
                    if 0 <= p_idx_local < n:
                        x_p = k_to_x(p_idx_local)
                        # 🌟 通达信同款引导细虚线：避开 K 棒自身高低点与影线，绝不遮挡蜡烛实体形态
                        y_k_hi = k_to_y(highs[p_idx_local])
                        y_k_lo = k_to_y(lows[p_idx_local])
                        painter.setPen(QPen(QColor(0, 255, 102, 130), 1.0, Qt.PenStyle.DashLine))
                        if y_k_hi > margin_top + 2:
                            painter.drawLine(int(x_p), int(margin_top), int(x_p), int(y_k_hi - 2))
                        if y_k_lo < margin_top + main_h - 2:
                            painter.drawLine(int(x_p), int(y_k_lo + 2), int(x_p), int(margin_top + main_h))

                        # 通达信同款顶部【| 逆势先锋】绿色粗体文字 (避开左上角通道 HUD 卡片区域)
                        if x_p > margin_left + 450:
                            painter.setFont(QFont("Microsoft YaHei", 8, QFont.Weight.Bold))
                            painter.setPen(QPen(QColor("#00FF66")))
                            painter.drawText(int(x_p + 3), int(margin_top + 14), "| 逆势先锋")

                        # 通达信同款 K 棒底部【★逆势先锋】红绿指示
                        y_k_low = k_to_y(lows[p_idx_local])
                        painter.drawText(int(x_p - 24), int(min(margin_top + main_h - 4, y_k_low + 16)), "★逆势先锋")

                # 11.2 介入信号胶囊卡片 (锚定在核心突破 K 棒)
                entry_tag = f"🚀 介入点:{entry_p:.2f} ({score_v}分)"
                painter.setFont(QFont("Microsoft YaHei", 8, QFont.Weight.Bold))
                fm_e = painter.fontMetrics()
                tw_e = fm_e.horizontalAdvance(entry_tag) + 12
                th_e = fm_e.height() + 6
                tag_x_e = int(max(margin_left, min(margin_left + chart_w - tw_e, x_brk - tw_e / 2)))
                tag_y_e = int(max(margin_top, min(margin_top + main_h - th_e, y_entry - th_e - 6)))

                painter.setPen(QPen(QColor("#00FF66"), 1.2))
                painter.setBrush(QBrush(QColor("#063018")))
                painter.drawRoundedRect(tag_x_e, tag_y_e, tw_e, th_e, 3, 3)
                painter.setPen(QPen(QColor("#FFFFFF")))
                painter.drawText(tag_x_e + 6, tag_y_e + th_e - 5, entry_tag)

                # 11.3 止损位水平虚线与标签
                if stop_p > 0 and min_p <= stop_p <= max_p:
                    y_stop = k_to_y(stop_p)
                    painter.setPen(QPen(QColor("#EF4444"), 1.2, Qt.PenStyle.DashDotLine))
                    painter.drawLine(int(x_brk), int(y_stop), int(margin_left + chart_w), int(y_stop))
                    painter.setFont(QFont("Consolas", 8, QFont.Weight.Bold))
                    painter.setPen(QPen(QColor("#EF4444")))
                    painter.drawText(int(margin_left + chart_w - 95), int(y_stop - 3), f"🛡️止损:{stop_p:.2f}")

                # 11.4 目标位水平虚线与标签
                if tgt_p1 > 0 and min_p <= tgt_p1 <= max_p:
                    y_tgt1 = k_to_y(tgt_p1)
                    painter.setPen(QPen(QColor("#10B981"), 1.2, Qt.PenStyle.DashDotLine))
                    painter.drawLine(int(x_brk), int(y_tgt1), int(margin_left + chart_w), int(y_tgt1))
                    painter.setFont(QFont("Consolas", 8, QFont.Weight.Bold))
                    painter.setPen(QPen(QColor("#10B981")))
                    painter.drawText(int(margin_left + chart_w - 95), int(y_tgt1 - 3), f"💎目标1:{tgt_p1:.2f}")

                # 11.5 K线主图左下侧极简高对比度轻量 HUD (彻底省略冗长模式行，位置调低靠左避开K线与坐标)
                self._draw_compact_strategy_hud(painter, margin_left, margin_top, chart_w, main_h, res_strat)
            else:
                # 未命中时的浮动提示条 (位置调低靠左)
                self._draw_compact_strategy_hud(painter, margin_left, margin_top, chart_w, main_h, res_strat)

        # 🟢 最新现价水平虚线与右侧现价高亮胶囊 (对齐通达信与分时图同款核心浮标，实时动态展现最新成交价)
        if len(closes) > 0 and closes[-1] > 0.01:
            last_p = float(closes[-1])
            y_last = k_to_y(last_p)
            op_base = self.open_price if self.open_price > min_valid_kp else (opens[0] if len(opens) > 0 else last_p)
            pct_last = ((last_p - op_base) / op_base * 100.0) if op_base > 0 else 0.0
            col_last = QColor("#FF4444") if pct_last > 0 else (QColor("#00FF88") if pct_last < 0 else QColor("#A0AEC0"))

            # 跨图表水平现价虚线 (从最新 K 棒延伸至右边界)
            x_last_bar = k_to_x(n - 1)
            painter.setPen(QPen(col_last, 1, Qt.PenStyle.DashLine))
            painter.drawLine(int(x_last_bar), int(y_last), int(margin_left + chart_w), int(y_last))

            # 右侧现价高亮标签框
            p_box_w = 54
            p_box_h = 16
            p_box_y = max(margin_top, min(margin_top + main_h - p_box_h, int(y_last - p_box_h / 2)))
            painter.setPen(QPen(col_last, 1.2))
            painter.setBrush(QBrush(QColor(col_last.red(), col_last.green(), col_last.blue(), 75)))
            painter.drawRoundedRect(int(margin_left + chart_w + 2), int(p_box_y), p_box_w, p_box_h, 2, 2)

            painter.setPen(QPen(QColor("#FFFFFF")))
            painter.setFont(QFont("Consolas", 8, QFont.Weight.Bold))
            painter.drawText(int(margin_left + chart_w + 5), int(p_box_y + 12), f"{last_p:.{k_dec}f}")

        # 12. 🌟 顶层绘制通道标题与三轨大小高度 HUD 卡片 (置于最顶层，彻底杜绝任何被底层图元遮挡)
        if not getattr(self, "show_info_hud", True):
            self._channel_box_h = 0
            return
        p_disp = "2D" if str(self.period_mode).lower() in ("2d", "2k") else ("3D" if str(self.period_mode).lower() in ("3d", "3k") else self.period_mode.upper())
        info_header = f"📊 [{p_disp}] 通达信自动通道 (斜率:{ch_slope_deg:.1f}°)"
        if ch_up_last > 0 and ch_dn_last > 0:
            info_header += f" | 上轨:{ch_up_last:.2f} | 中轨:{ch_mid_last:.2f} | 下轨:{ch_dn_last:.2f}"
        if ch_supp_p > 0:
            info_header += f" | 支撑:{ch_supp_p:.2f}"
        if rev_last > 0:
            info_header += f" | 反转:{rev_last:.2f}"

        hud_box_h = 24
        if ch_up_last > 0 and ch_dn_last > 0:
            hud_box_h += 16
        if ch_supp_p > 0:
            hud_box_h += 16
        self._channel_box_h = hud_box_h
        hud_box_w = max(420, min(chart_w - 20, int(len(info_header) * 8.0 + 20)))
        painter.setPen(QPen(QColor("#253248"), 1))
        painter.setBrush(QBrush(QColor(10, 15, 26, 220)))
        painter.drawRoundedRect(margin_left + 4, margin_top + 3, hud_box_w, hud_box_h, 3, 3)

        painter.setPen(QPen(QColor("#ffd700"), 1))
        painter.setFont(QFont("Microsoft YaHei", 9, QFont.Weight.Bold))
        painter.drawText(margin_left + 8, margin_top + 17, info_header)

        curr_y_offset = margin_top + 33
        # 第二行：通道大小高度 (绝对高度元, 相对宽幅%, 上半高, 下半高, 通道所处位置%)
        if ch_up_last > 0 and ch_dn_last > 0:
            ch_h_val = max(0.0, ch_up_last - ch_dn_last)
            ch_h_pct = (ch_h_val / max(1e-4, ch_mid_last)) * 100.0
            up_h = max(0.0, ch_up_last - ch_mid_last)
            dn_h = max(0.0, ch_mid_last - ch_dn_last)
            pos_desc = "超买突破" if ch_pos >= 90 else ("中上轨主升" if ch_pos >= 50 else ("中下轨企稳" if ch_pos >= 20 else "超跌触底"))
            painter.setPen(QPen(QColor("#00FFCC"), 1))
            painter.setFont(QFont("Microsoft YaHei", 9, QFont.Weight.Bold))
            chan_dim_info = f"📐 通道高度: Δ{ch_h_val:.2f}元 (宽幅:{ch_h_pct:.1f}%) | 上半高:{up_h:.2f}元 | 下半高:{dn_h:.2f}元 | 通道位置:{ch_pos:.1f}% ({pos_desc})"
            painter.drawText(margin_left + 8, curr_y_offset, chan_dim_info)
            curr_y_offset += 16

        # 第三行：上涨支撑线物理特征 (与第一行格式保持高度统一、简洁清晰)
        if ch_supp_p > 0:
            painter.setPen(QPen(QColor("#00E5FF"), 1))
            painter.setFont(QFont("Microsoft YaHei", 9, QFont.Weight.Bold))
            supp_info = f"📈 上涨支撑 (斜率:{ch_supp_slope_deg:.1f}°) | 偏离:{ch_supp_pos:+.2f}% | 周期:{ch_supp_days}"
            painter.drawText(margin_left + 8, curr_y_offset, supp_info)

    @staticmethod
    def _calculate_gaps_engine(
        highs: np.ndarray,
        lows: np.ndarray,
        candidates: List[Tuple[int, float, float]],
        min_gap_abs: float = 0.005,
    ) -> List[Dict[str, Any]]:
        """
        通达信同款跳空缺口生命周期与阶梯回补引擎 (DRY 核心算法)
        
        Args:
            highs: 每步最高价数组 (长度 N)
            lows: 每步最低价数组 (长度 N)
            candidates: 缺口产生候选点列表 [(start_idx, prev_high, prev_low), ...]
            min_gap_abs: 最小有效跳空绝对值 (默认 0.005 元，过滤浮点数精度抖动)
            
        Returns:
            List[Dict[str, Any]]: 缺口列表，每个缺口包含 segments 分段及回补状态
        """
        n = len(highs)
        if n < 1 or not candidates:
            return []

        gaps = []
        for start_idx, prev_high, prev_low in candidates:
            if start_idx < 0 or start_idx >= n:
                continue

            if prev_high <= 0 or prev_low <= 0:
                continue

            curr_h = float(highs[start_idx])
            curr_l = float(lows[start_idx])
            if curr_h <= 0 or curr_l <= 0:
                continue

            # 1. 向上跳空缺口 (UP GAP): 当前最低价高于前一个周期的最高价
            if curr_l > prev_high + min_gap_abs:
                gap_low = float(prev_high)
                gap_high = float(curr_l)
                run_low = gap_low
                run_high = gap_high
                seg_start = start_idx
                segments = []
                is_closed = False
                close_idx = -1

                # 向后追踪后续各时间步的下杀侵蚀
                for j in range(start_idx + 1, n):
                    b_low = float(lows[j])
                    if b_low <= 0:
                        continue

                    if b_low < run_high:
                        if b_low <= run_low + 0.001:
                            # 缺口被完全打穿回补！
                            segments.append((seg_start, j, run_low, run_high))
                            is_closed = True
                            close_idx = j
                            break
                        else:
                            # 缺口被部分回补，通道截断收窄
                            if j > seg_start:
                                segments.append((seg_start, j, run_low, run_high))
                                run_high = b_low
                                seg_start = j
                            else:
                                run_high = min(run_high, b_low)

                if not is_closed and seg_start <= n - 1:
                    segments.append((seg_start, n - 1, run_low, run_high))

                if segments:
                    gaps.append({
                        "type": "UP",
                        "init_low": gap_low,
                        "init_high": gap_high,
                        "start_idx": start_idx,
                        "is_closed": is_closed,
                        "close_idx": close_idx,
                        "segments": segments,
                    })

            # 2. 向下跳空缺口 (DOWN GAP): 当前最高价低于前一个周期的最低价
            elif curr_h < prev_low - min_gap_abs:
                gap_low = float(curr_h)
                gap_high = float(prev_low)
                run_low = gap_low
                run_high = gap_high
                seg_start = start_idx
                segments = []
                is_closed = False
                close_idx = -1

                # 向后追踪后续各时间步的冲高侵蚀
                for j in range(start_idx + 1, n):
                    b_high = float(highs[j])
                    if b_high <= 0:
                        continue

                    if b_high > run_low:
                        if b_high >= run_high - 0.001:
                            # 缺口被完全反弹回补！
                            segments.append((seg_start, j, run_low, run_high))
                            is_closed = True
                            close_idx = j
                            break
                        else:
                            # 缺口被部分回补，通道截断收窄
                            if j > seg_start:
                                segments.append((seg_start, j, run_low, run_high))
                                run_low = b_high
                                seg_start = j
                            else:
                                run_low = max(run_low, b_high)

                if not is_closed and seg_start <= n - 1:
                    segments.append((seg_start, n - 1, run_low, run_high))

                if segments:
                    gaps.append({
                        "type": "DOWN",
                        "init_low": gap_low,
                        "init_high": gap_high,
                        "start_idx": start_idx,
                        "is_closed": is_closed,
                        "close_idx": close_idx,
                        "segments": segments,
                    })

        return gaps

    def _compute_kline_gaps(self, highs: np.ndarray, lows: np.ndarray) -> List[Dict[str, Any]]:
        """计算 K 线序列中的全部跳空缺口与回补生命周期 (通达信同款：仅保留未完全回补的有效缺口)"""
        n = len(highs)
        if n < 2:
            return []
        candidates = []
        for i in range(1, n):
            h_prev = float(highs[i - 1])
            l_prev = float(lows[i - 1])
            if h_prev > 0 and l_prev > 0:
                candidates.append((i, h_prev, l_prev))
        all_gaps = self._calculate_gaps_engine(highs, lows, candidates, min_gap_abs=0.005)
        return [g for g in all_gaps if not g.get("is_closed", False)]

    def _compute_intraday_gaps(
        self,
        df_view: pd.DataFrame,
        highs: np.ndarray,
        lows: np.ndarray,
        times: List[str],
        op_ref: float = 0.0,
    ) -> List[Dict[str, Any]]:
        """计算分时走势中的多日日间跳空缺口与单日首跳缺口 (通达信同款：仅保留未完全回补的有效缺口)"""
        n = len(highs)
        if n < 1:
            return []

        # 1. 提取各交易日切分
        dates_list = []
        if "date" in df_view.columns:
            dates_list = list(df_view["date"].astype(str))
        else:
            for t in times:
                parts = str(t).split()
                dates_list.append(parts[0] if len(parts) > 1 else str(t)[:10])

        day_ranges = []  # [(date_str, start_idx, end_idx), ...]
        if dates_list:
            cur_d = dates_list[0]
            cur_start = 0
            for idx, d in enumerate(dates_list):
                if d != cur_d:
                    day_ranges.append((cur_d, cur_start, idx - 1))
                    cur_d = d
                    cur_start = idx
            day_ranges.append((cur_d, cur_start, len(dates_list) - 1))

        candidates = []
        # 2. 多日日间跳空 (Day k 开盘最低/高与 Day k-1 全天极值对比)
        if len(day_ranges) > 1:
            for k in range(1, len(day_ranges)):
                prev_s, prev_e = day_ranges[k - 1][1], day_ranges[k - 1][2]
                curr_s = day_ranges[k][1]
                p_hi = float(np.max(highs[prev_s:prev_e + 1]))
                p_lo = float(np.min(lows[prev_s:prev_e + 1]))
                if p_hi > 0 and p_lo > 0:
                    candidates.append((curr_s, p_hi, p_lo))

        # 3. 严格仅在单日分时模式下 (len(day_ranges) <= 1)，才基于 op_ref (昨收) 检测早盘跳空
        elif len(day_ranges) <= 1 and op_ref > 0.01 and n > 0:
            first_h = float(highs[0])
            first_l = float(lows[0])
            if first_h > 0 and first_l > 0 and abs(first_l - op_ref) > 0.005 and abs(first_h - op_ref) > 0.005:
                candidates.append((0, op_ref, op_ref))

        all_gaps = self._calculate_gaps_engine(highs, lows, candidates, min_gap_abs=0.005)
        # 🌟 通达信同款：分时图仅展示尚未被完全回补的有效缺口 (已回补历史缺口不予显示)
        return [g for g in all_gaps if not g.get("is_closed", False)]

    def _draw_gap_channels_kline(
        self,
        painter: QPainter,
        margin_left: int,
        margin_top: int,
        chart_w: int,
        main_h: int,
        min_p: float,
        max_p: float,
        k_to_x: Any,
        k_to_y: Any,
        bar_w: float,
        n: int,
        start_i: int,
        end_i: int,
        total_n: int,
        highs: np.ndarray,
        lows: np.ndarray,
    ):
        """通达信同款 K 线跳空缺口通道带渲染 (灰白半透明、动态阶梯回补、价格区间标签)"""
        if self.df_intraday is not None and not self.df_intraday.empty and "high" in self.df_intraday.columns and "low" in self.df_intraday.columns:
            all_highs = self.df_intraday["high"].astype(float).values
            all_lows = self.df_intraday["low"].astype(float).values
        else:
            all_highs = highs
            all_lows = lows

        gaps = self._compute_kline_gaps(all_highs, all_lows)
        if not gaps:
            return

        painter.save()
        painter.setClipRect(int(margin_left), int(margin_top), int(chart_w), int(main_h))
        painter.setBrush(Qt.BrushStyle.NoBrush)

        theme = SBC_THEMES.get(getattr(self, "theme_mode", "pitch_dark"), SBC_THEMES["pitch_dark"])
        brush_up = QBrush(theme["gap_up_brush"])
        pen_up = QPen(theme["gap_up_pen"], 1.2, Qt.PenStyle.DashLine)

        brush_dn = QBrush(theme["gap_dn_brush"])
        pen_dn = QPen(theme["gap_dn_pen"], 1.2, Qt.PenStyle.DashLine)

        font_label = QFont("Consolas", 8, QFont.Weight.Normal)
        painter.setFont(font_label)
        fm = painter.fontMetrics()
        th = fm.height()

        for gap in gaps:
            is_up = (gap["type"] == "UP")
            brush_cur = brush_up if is_up else brush_dn
            pen_cur = pen_up if is_up else pen_dn
            is_closed = gap["is_closed"]

            for seg_idx, (g_start, g_end, s_low, s_high) in enumerate(gap["segments"]):
                if g_end < start_i or g_start > end_i:
                    continue
                if s_high < min_p or s_low > max_p:
                    continue

                if g_start <= start_i:
                    x1 = float(margin_left)
                else:
                    l_start = g_start - start_i
                    x1 = float(k_to_x(l_start) - bar_w / 2.0)

                is_last_open_seg = (not is_closed) and (seg_idx == len(gap["segments"]) - 1)
                if is_last_open_seg or g_end >= end_i:
                    x2 = float(margin_left + chart_w)
                else:
                    l_end = g_end - start_i
                    x2 = float(k_to_x(l_end) + bar_w / 2.0)

                if x2 <= x1 + 1.0:
                    continue

                y_top = float(k_to_y(s_high))
                y_bottom = float(k_to_y(s_low))
                band_h = abs(y_bottom - y_top)

                rect_band = QRectF(x1, y_top, x2 - x1, band_h)
                painter.fillRect(rect_band, brush_cur)

                painter.setPen(pen_cur)
                painter.drawLine(int(x1), int(y_top), int(x2), int(y_top))
                painter.drawLine(int(x1), int(y_bottom), int(x2), int(y_bottom))
                # 起点垂直闭合线
                painter.drawLine(int(x1), int(y_top), int(x1), int(y_bottom))

                text_str = f"缺口 {s_low:.2f}-{s_high:.2f}"
                tw = fm.horizontalAdvance(text_str)
                if (x2 - x1) >= tw + 10:
                    tx = max(float(margin_left + 4), float(x1 + 6))
                    if band_h >= 18.0:
                        ty = y_top + 4
                    else:
                        ty = max(float(margin_top + 4), y_top - th - 3)

                    bg_rect = QRectF(tx, ty, tw + 8, th + 2)
                    painter.setPen(QPen(theme["gap_badge_border"], 1))
                    painter.setBrush(QBrush(theme["gap_badge_bg"]))
                    painter.drawRoundedRect(bg_rect, 3, 3)
                    painter.setPen(QPen(theme["gap_badge_text"]))
                    painter.setFont(QFont("Consolas", 8, QFont.Weight.Bold))
                    painter.drawText(int(tx + 4), int(ty + th - 2), text_str)

        painter.restore()

    def _draw_gap_channels_intraday(
        self,
        painter: QPainter,
        margin_left: int,
        margin_top: int,
        chart_w: int,
        chart_h: int,
        min_p: float,
        max_p: float,
        time_to_x: Any,
        price_to_y: Any,
        df_view: pd.DataFrame,
        prices: np.ndarray,
        times: List[str],
        op_ref: float,
    ):
        """通达信同款分时图跳空缺口通道带渲染 (多日日间跳空、单日首跳、动态阶梯回补)"""
        if len(prices) < 1:
            return

        hi_arr = df_view["high"].astype(float).values if "high" in df_view.columns else prices
        lo_arr = df_view["low"].astype(float).values if "low" in df_view.columns else prices

        gaps = self._compute_intraday_gaps(df_view, hi_arr, lo_arr, times, op_ref=op_ref)
        if not gaps:
            return

        painter.save()
        painter.setClipRect(int(margin_left), int(margin_top), int(chart_w), int(chart_h))

        theme = SBC_THEMES.get(getattr(self, "theme_mode", "pitch_dark"), SBC_THEMES["pitch_dark"])
        brush_up = QBrush(theme["gap_up_brush"])
        pen_up = QPen(theme["gap_up_pen"], 1.2, Qt.PenStyle.DashLine)

        brush_dn = QBrush(theme["gap_dn_brush"])
        pen_dn = QPen(theme["gap_dn_pen"], 1.2, Qt.PenStyle.DashLine)

        font_label = QFont("Consolas", 8, QFont.Weight.Normal)
        painter.setFont(font_label)
        fm = painter.fontMetrics()
        th = fm.height()
        n_pts = len(prices)

        for gap in gaps:
            is_up = (gap["type"] == "UP")
            brush_cur = brush_up if is_up else brush_dn
            pen_cur = pen_up if is_up else pen_dn
            is_closed = gap["is_closed"]

            for seg_idx, (s_start, s_end, s_low, s_high) in enumerate(gap["segments"]):
                if s_high < min_p or s_low > max_p:
                    continue

                x1 = float(time_to_x(max(0, min(n_pts - 1, s_start))))

                is_last_open_seg = (not is_closed) and (seg_idx == len(gap["segments"]) - 1)
                if is_last_open_seg or s_end >= n_pts - 1:
                    x2 = float(margin_left + chart_w)
                else:
                    x2 = float(time_to_x(max(0, min(n_pts - 1, s_end))))

                if x2 <= x1 + 1.0:
                    continue

                y_top = float(price_to_y(s_high))
                y_bottom = float(price_to_y(s_low))
                band_h = abs(y_bottom - y_top)

                # 🌟 通达信同款质感通道带与起点闭合框
                rect_band = QRectF(x1, y_top, x2 - x1, band_h)
                painter.fillRect(rect_band, brush_cur)

                painter.setPen(pen_cur)
                painter.drawLine(int(x1), int(y_top), int(x2), int(y_top))
                painter.drawLine(int(x1), int(y_bottom), int(x2), int(y_bottom))
                # 起点垂直边界线
                painter.drawLine(int(x1), int(y_top), int(x1), int(y_bottom))

                # 🌟 极致美观缺口标签：悬浮胶囊徽章，避开指标重叠
                text_str = f"缺口 {s_low:.2f}-{s_high:.2f}"
                tw = fm.horizontalAdvance(text_str)
                if (x2 - x1) >= tw + 10:
                    tx = max(float(margin_left + 4), float(x1 + 6))
                    if band_h >= 18.0:
                        ty = y_top + 4
                    else:
                        ty = max(float(margin_top + 4), y_top - th - 3)

                    bg_rect = QRectF(tx, ty, tw + 8, th + 2)
                    painter.setPen(QPen(theme["gap_badge_border"], 1))
                    painter.setBrush(QBrush(theme["gap_badge_bg"]))
                    painter.drawRoundedRect(bg_rect, 3, 3)
                    painter.setPen(QPen(theme["gap_badge_text"]))
                    painter.setFont(QFont("Consolas", 8, QFont.Weight.Bold))
                    painter.drawText(int(tx + 4), int(ty + th - 2), text_str)

        painter.restore()


VALID_SBC_PERIODS = ["1m", "2d", "3d", "5d", "10d", "20d", "5m", "15m", "30m", "60m", "day", "2k", "3k", "week", "month"]


class SBCQuickCodeLineEdit(QLineEdit):
    """
    SBC 专用快捷代码输入框：
    - 支持手动输入 6 位代码并按 Enter 回车快速切换标的
    - 支持鼠标右键单击直接读取系统剪贴板，自动提取 6 位代码，填入并触发切换
    - 智能提取：兼容纯 6 位数字、前缀带 sh/sz/bj、以及混合中文字符串中的 6 位股票代码
    """
    code_submitted = pyqtSignal(str)

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setPlaceholderText("代码(回车/右键)")
        self.setToolTip("⚡ 快速切换标的代码：\n1. 输入代码按 Enter 键立即切换\n2. 鼠标右键点击直接自动粘贴剪贴板中的 6 位代码并切换\n3. 点击右侧下拉箭头查看并切换最近 10 个历史标的")
        is_in_combo = parent is not None and isinstance(parent, QComboBox)
        if not is_in_combo:
            self.setFixedWidth(105)
            self.setFixedHeight(22)
            self.setStyleSheet("""
                QLineEdit {
                    background-color: #141420;
                    color: #00ff88;
                    border: 1px solid #303042;
                    border-radius: 3px;
                    padding: 1px 5px;
                    font-size: 8.5pt;
                    font-weight: bold;
                    selection-background-color: #00ff88;
                    selection-color: #000000;
                }
                QLineEdit:hover {
                    border: 1px solid #38bdf8;
                }
                QLineEdit:focus {
                    border: 1px solid #00ff88;
                    background-color: #1a1a2e;
                }
            """)
        else:
            self.setStyleSheet("""
                QLineEdit {
                    background-color: transparent;
                    color: #00ff88;
                    border: none;
                    padding: 0px 2px;
                    font-size: 8.5pt;
                    font-weight: bold;
                    selection-background-color: #00ff88;
                    selection-color: #000000;
                }
            """)
        self.returnPressed.connect(self._on_return_pressed)

    def mousePressEvent(self, event):
        if event.button() == Qt.MouseButton.RightButton:
            # 鼠标右键点击：直接自动提取剪贴板 6 位代码并自动粘贴提交
            if self._handle_auto_paste_code():
                event.accept()
                return
        had_focus = self.hasFocus()
        super().mousePressEvent(event)
        if not had_focus:
            self.selectAll()

    def focusInEvent(self, event):
        super().focusInEvent(event)
        QTimer.singleShot(0, self.selectAll)

    def contextMenuEvent(self, event):
        # 兜底：若剪贴板无有效 6 位代码，右键弹出上下文菜单
        clip_code = self._extract_code_from_clipboard()
        menu = self.createStandardContextMenu()
        menu.addSeparator()
        if clip_code:
            paste_act = menu.addAction(f"📋 自动粘贴代码并切换 ({clip_code})")
            paste_act.triggered.connect(lambda: self._submit_code(clip_code))
        else:
            paste_act = menu.addAction("📋 剪贴板未检测到6位代码")
            paste_act.setEnabled(False)
        menu.exec(event.globalPos())

    @staticmethod
    def extract_code(text: Optional[str]) -> Optional[str]:
        """从任意文本中智能提取 6 位股票代码 (支持纯代码、sh/sz/bj前缀、中文字符混合、纯中文名称反查)"""
        if not text or not isinstance(text, str):
            return None
        t_clean = text.strip()
        if not t_clean:
            return None
        # 1. 优先正则匹配连续 6 位数字 (标准 A 股代码，例如 "688635 长进光子" -> "688635")
        matches = re.findall(r'\d{6}', t_clean)
        if matches:
            return matches[0]
        # 2. 备用：纯数字字符提取后若恰好为 6 位 (或少于6位自动补齐，例如 "733" -> "000733")
        digits = re.sub(r'\D', '', t_clean)
        if len(digits) == 6:
            return digits
        elif 0 < len(digits) < 6:
            return digits.zfill(6)
        # 3. 智能解析：纯中文名称反查 (例如 "长进光子" -> "688635", "北汽蓝谷" -> "600733")
        try:
            from sys_utils import resolve_stock_code
            resolved = resolve_stock_code(t_clean)
            if resolved and len(resolved) == 6 and resolved.isdigit():
                return resolved
        except Exception:
            pass
        return None

    def _extract_code_from_clipboard(self) -> Optional[str]:
        try:
            clipboard = QApplication.clipboard()
            text = (clipboard.text() or "").strip()
            return self.extract_code(text)
        except Exception:
            return None

    def _handle_auto_paste_code(self) -> bool:
        code = self._extract_code_from_clipboard()
        if code:
            self.setText(code)
            self.selectAll()
            self._submit_code(code)
            return True
        return False

    def _on_return_pressed(self):
        text = self.text().strip()
        code = self.extract_code(text)
        if code:
            self._submit_code(code)

    def _submit_code(self, code: str):
        c_clean = "".join(filter(str.isdigit, str(code))).zfill(6)
        if len(c_clean) == 6:
            self.code_submitted.emit(c_clean)


def _is_ats_shutting_down() -> bool:
    """检查当前是否处于 ATS 主系统退出/关闭流程中 (支持标记文件自愈、环境变量、QApp退出属性与主进程 PID 探针)"""
    try:
        from PyQt6.QtWidgets import QApplication
        app = QApplication.instance()
        if app and app.property("is_app_exiting"):
            return True
    except Exception:
        pass

    if os.environ.get("ATS_IS_CLOSING") == "1":
        return True

    try:
        from sys_utils import get_app_root
        flag_candidates = [get_ats_closing_flag_path(), os.path.join(get_app_root(), "config", ".ats_closing")]
        for c_file in flag_candidates:
            if c_file and os.path.exists(c_file):
                is_stale = False
                try:
                    mtime = os.path.getmtime(c_file)
                    # 超过 60 秒的标记文件视为历史异常崩溃残留
                    if time.time() - mtime > 60:
                        is_stale = True
                    else:
                        with open(c_file, "r", encoding="utf-8") as f_pid:
                            pid_txt = f_pid.read().strip()
                        if pid_txt and pid_txt.isdigit():
                            pid = int(pid_txt)
                            if sys.platform == "win32":
                                import ctypes
                                kernel32 = ctypes.windll.kernel32
                                SYNCHRONIZE = 0x00100000
                                h_proc = kernel32.OpenProcess(SYNCHRONIZE, False, pid)
                                if h_proc:
                                    kernel32.CloseHandle(h_proc)
                                else:
                                    is_stale = True
                            else:
                                try:
                                    os.kill(pid, 0)
                                except OSError:
                                    is_stale = True
                except Exception:
                    pass

                if is_stale:
                    try:
                        os.remove(c_file)
                    except Exception:
                        pass
                else:
                    return True
    except Exception:
        pass

    parent_pid = os.environ.get("ATS_MAIN_PID")
    if parent_pid:
        try:
            pid = int(parent_pid)
            if sys.platform == "win32":
                import ctypes
                kernel32 = ctypes.windll.kernel32
                SYNCHRONIZE = 0x00100000
                h_proc = kernel32.OpenProcess(SYNCHRONIZE, False, pid)
                if h_proc:
                    kernel32.CloseHandle(h_proc)
                else:
                    return True
            else:
                try:
                    os.kill(pid, 0)
                except OSError:
                    return True
        except Exception:
            pass

    return False


class SBCWindowMemoryManager:
    """
    【⚡ SBC 窗口全内存持久化注册中心】
    彻底淘汰在主线程频繁遍历 topLevelWidgets() 与 win32 EnumWindows 的慢速全局扫描，
    实现 0 毫秒内存索引与瞬间直达：
    1. 窗口创建/打开时立即注册到内存字典；
    2. 窗口关闭时立即从内存注销并自动更新内存元数据；
    3. 标的代码/周期/位置变更时立即秒级同步内存数据；
    4. 彻底脱离主流程同步磁盘写盘，所有落盘均由 350ms 防抖定时器异步完成；
    5. Alt+周期切换与 Q 键重排直接从内存字典毫秒级抓取存活窗口对象。
    """
    _instance: Optional["SBCWindowMemoryManager"] = None

    def __init__(self):
        self._dialogs: Dict[str, Any] = {}          # code -> SBCIntradayChartDialog
        self._metadata: Dict[str, dict] = {}        # code -> {"code": ..., "x": ..., "y": ..., "width": ..., "height": ..., "period_mode": ...}
        self._debounce_timer: Optional[QTimer] = None

    @classmethod
    def get_instance(cls) -> "SBCWindowMemoryManager":
        if cls._instance is None:
            cls._instance = SBCWindowMemoryManager()
        return cls._instance

    def clear(self):
        """清空内存注册中心"""
        self._dialogs.clear()
        self._metadata.clear()

    def register(self, code_or_dlg: Any, geo_dict: Optional[dict] = None, period_mode: Optional[str] = None):
        """注册窗口对象或代码元数据至内存注册中心"""
        if not code_or_dlg:
            return
        if isinstance(code_or_dlg, str):
            c_clean = "".join(filter(str.isdigit, str(code_or_dlg))).zfill(6)
            if not c_clean or c_clean == "000000":
                return
            entry = dict(geo_dict) if isinstance(geo_dict, dict) else {}
            entry["code"] = c_clean
            if "x" not in entry: entry["x"] = 100
            if "y" not in entry: entry["y"] = 100
            if "width" not in entry: entry["width"] = 680
            if "height" not in entry: entry["height"] = 420
            if period_mode:
                entry["period_mode"] = period_mode
            elif "period_mode" not in entry:
                entry["period_mode"] = "10d" if os.environ.get("SBC_IS_HOLDINGS_LAUNCHER") == "1" else "1m"
            self._metadata[c_clean] = entry
            return

        dlg = code_or_dlg
        code = getattr(dlg, "code", "")
        if not code:
            return
        c_clean = "".join(filter(str.isdigit, str(code))).zfill(6)
        if not c_clean or c_clean == "000000":
            return
        self._dialogs[c_clean] = dlg
        geo = (
            getattr(dlg, "_zoom2x_restore_geometry", None)
            or (getattr(dlg, "normal_geometry", None) if getattr(dlg, "is_hidden_state", False) else None)
            or getattr(dlg, "normal_geometry", None)
            or dlg.geometry()
        )
        period = period_mode or getattr(dlg, "_current_period_mode", "10d" if os.environ.get("SBC_IS_HOLDINGS_LAUNCHER") == "1" else "1m")
        entry = dict(geo_dict) if isinstance(geo_dict, dict) else {}
        entry["code"] = c_clean
        entry["x"] = entry.get("x", geo.x() if geo else 100)
        entry["y"] = entry.get("y", geo.y() if geo else 100)
        entry["width"] = entry.get("width", geo.width() if geo else 680)
        entry["height"] = entry.get("height", geo.height() if geo else 420)
        entry["period_mode"] = period
        self._metadata[c_clean] = entry

    def get_window(self, code: str) -> Optional[dict]:
        """获取指定代码的内存元数据"""
        c_clean = "".join(filter(str.isdigit, str(code))).zfill(6)
        return self._metadata.get(c_clean)

    def get_all_windows(self) -> List[dict]:
        """获取当前内存中记录的全部窗口元数据"""
        return list(self._metadata.values())

    def unregister(self, code_or_dlg: Any):
        code = code_or_dlg if isinstance(code_or_dlg, str) else getattr(code_or_dlg, "code", "")
        if not code:
            return
        c_clean = "".join(filter(str.isdigit, str(code))).zfill(6)
        self._dialogs.pop(c_clean, None)
        self._metadata.pop(c_clean, None)

    def update_code(self, old_code: str, new_code: str, dlg: Any):
        self.unregister(old_code)
        self.register(dlg)

    def update_period(self, code: str, period_mode: str):
        c_clean = "".join(filter(str.isdigit, str(code))).zfill(6)
        if c_clean in self._metadata:
            self._metadata[c_clean]["period_mode"] = period_mode

    def update_geometry(self, code: str, geo_dict: dict):
        c_clean = "".join(filter(str.isdigit, str(code))).zfill(6)
        if c_clean in self._metadata and isinstance(geo_dict, dict):
            self._metadata[c_clean].update(geo_dict)
        elif isinstance(geo_dict, dict):
            entry = dict(geo_dict)
            entry["code"] = c_clean
            self._metadata[c_clean] = entry

    def get_active_dialogs(self) -> List[Any]:
        """0 毫秒直接从内存注册中心提取存活有效的窗口列表"""
        try:
            from PyQt6.sip import isdeleted
        except ImportError:
            isdeleted = lambda x: False
        active = []
        dead_codes = []
        for c, dlg in list(self._dialogs.items()):
            try:
                if dlg is None or isdeleted(dlg) or getattr(dlg, "_is_closing", False):
                    dead_codes.append(c)
                elif dlg.isVisible() or getattr(dlg, "is_hidden_state", False):
                    active.append(dlg)
            except Exception:
                dead_codes.append(c)
        for dc in dead_codes:
            self._dialogs.pop(dc, None)
            self._metadata.pop(dc, None)
        return active

    def find_by_code(self, code: str) -> Optional[Any]:
        """0 毫秒从内存注册中心通过代码精准检索"""
        if not code:
            return None
        c_clean = "".join(filter(str.isdigit, str(code))).zfill(6)
        dlg = self._dialogs.get(c_clean)
        if dlg is not None:
            try:
                from PyQt6.sip import isdeleted
                if not isdeleted(dlg) and not getattr(dlg, "_is_closing", False):
                    return dlg
            except Exception:
                pass
            self._dialogs.pop(c_clean, None)
            self._metadata.pop(c_clean, None)
        return None

    def trigger_debounced_save(self, delay_ms: int = 350):
        """【💾 异步防抖物理落盘】主线程零阻塞，在空闲时批量原子写盘一次"""
        from PyQt6.QtCore import QTimer
        if self._debounce_timer is None:
            self._debounce_timer = QTimer()
            self._debounce_timer.setSingleShot(True)
            self._debounce_timer.timeout.connect(self._flush_metadata_to_disk)
        self._debounce_timer.start(delay_ms)

    def _flush_metadata_to_disk(self):
        """物理写盘实现"""
        try:
            cfg_path = _get_sbc_layout_cfg_path()
            active_list = []
            for c, meta in list(self._metadata.items()):
                active_list.append(dict(meta))
            if not active_list:
                # 💡 铁壁保护：若内存列表为空，严禁覆盖清零现有历史配置
                return
            data = {}
            if os.path.exists(cfg_path):
                try:
                    with open(cfg_path, "r", encoding="utf-8") as f:
                        data = json.load(f)
                except Exception:
                    data = {}

            # 💡 维护最近 3 组历史快照 recent_history_snapshots
            recent_snapshots = data.get("recent_history_snapshots", [])
            if not isinstance(recent_snapshots, list):
                recent_snapshots = []
            current_codes = sorted([item.get("code") for item in active_list if item.get("code")])
            should_add = True
            if recent_snapshots and isinstance(recent_snapshots[0], dict):
                last_codes = sorted(recent_snapshots[0].get("codes", []))
                if last_codes == current_codes:
                    should_add = False
            if should_add and current_codes:
                recent_snapshots.insert(0, {
                    "time": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                    "codes": current_codes,
                    "windows": active_list
                })
                recent_snapshots = recent_snapshots[:3]

            data["sbc_open_windows"] = active_list
            data["sbc_holdings_windows"] = active_list
            data["recent_history_snapshots"] = recent_snapshots
            if active_list:
                data["initialized"] = True
                last_meta = active_list[-1]
                data["sbc_window_size"] = {"width": last_meta.get("width", 680), "height": last_meta.get("height", 420)}
                data["sbc_window_geometry"] = {"x": last_meta.get("x", 100), "y": last_meta.get("y", 100), "width": last_meta.get("width", 680), "height": last_meta.get("height", 420)}
            
            tmp_path = cfg_path + f".tmp_mem_{os.getpid()}"
            with open(tmp_path, "w", encoding="utf-8") as f:
                json.dump(data, f, ensure_ascii=False, indent=2)
            try:
                if os.path.exists(cfg_path):
                    os.replace(tmp_path, cfg_path)
                else:
                    os.rename(tmp_path, cfg_path)
            except Exception:
                import shutil
                shutil.move(tmp_path, cfg_path)
        except Exception as e:
            logger.debug(f"[SBCMemoryManager] 异步刷盘提示: {e}")


class SBCGlobalDispatcher(QObject):
    """
    【⚡ SBC 全局集中行情调度中枢 (P0 彻底终结多窗口各自网络阻塞争抢)】
    1. 集中轮询：单一后台守护线程统一以全局间隔驱动，无活跃窗口时自动休眠；
    2. 安全批次：严格遵守 TDX 40 只安全批次限制批量拉取快照，复用标准化 VWAP/换手率；
    3. 顺序增量：对分时模式标的，有序逐一增量对账分钟 Bar，避免并发争用与锁争夺；
    4. 集中分发：通过 Qt 事件队列安全分发至主线程各已打开的 SBC 窗口。
    """
    _instance: Optional["SBCGlobalDispatcher"] = None
    batch_ready = pyqtSignal(object)

    def __init__(self):
        super().__init__()
        self._running = False
        self._thread: Optional[Any] = None
        self._lock = threading.Lock()
        self._stop_event = threading.Event()
        self._wake_event = threading.Event()
        self._subscription_revision = 0
        self._subscribers = {}
        self._subscriber_sources = {}
        self._cache_preview_running = False
        self.batch_ready.connect(self._deliver_batch, Qt.ConnectionType.QueuedConnection)

    @classmethod
    def get_instance(cls) -> "SBCGlobalDispatcher":
        if cls._instance is None:
            cls._instance = SBCGlobalDispatcher()
        return cls._instance

    def start(self):
        with self._lock:
            if self._running:
                return
            self._running = True
            self._stop_event = threading.Event()
            self._wake_event = threading.Event()
            self._thread = threading.Thread(target=self._run_loop, args=(self._stop_event, self._wake_event), daemon=True,
                                            name="SBCGlobalDispatcherThread")
            self._thread.start()

    def stop(self):
        with self._lock:
            self._running = False
            self._stop_event.set()
            self._wake_event.set()

    def wake_up(self):
        """Interrupt the current poll delay after a subscription changes."""
        self._wake_event.set()

    def _wait_or_wake(self, timeout, wake_event):
        wake_event.wait(timeout)
        with self._lock:
            wake_event.clear()

    def subscribe(self, dlg):
        # Called only on the UI thread. The worker sees plain code/mode/kline_source values.
        with self._lock:
            key = id(dlg)
            code = str(dlg.code)
            mode = str(dlg._current_period_mode)
            k_src = str(getattr(dlg, "kline_source", "tdd") or "tdd")
            old = self._subscribers.get(key)
            old_src = self._subscriber_sources.get(key, "tdd")
            if old is not None and old[0]() is dlg and old[1:] == (code, mode) and old_src == k_src:
                return
            self._subscribers[key] = (weakref.ref(dlg), code, mode)
            self._subscriber_sources[key] = k_src
            self._subscription_revision += 1
            self.wake_up()
            launch_preview = self._running and not self._cache_preview_running
            if launch_preview:
                self._cache_preview_running = True
        if launch_preview:
            threading.Thread(target=self._publish_subscription_cache, daemon=True,
                             name="SBCCachePreviewThread").start()

    def _publish_subscription_cache(self):
        """Serve newly opened windows even while the quote worker is blocked on network IO."""
        try:
            while not self._stop_event.is_set():
                with self._lock:
                    subscriptions = [(code, mode) for _, code, mode in self._subscribers.values()]
                    revision = self._subscription_revision
                codes = list(dict.fromkeys(code for code, _ in subscriptions))
                if codes:
                    pool = TDXGlobalCachePool.get_instance(startup_codes=codes)
                    pool._ensure_startup_codes_loaded(codes)
                    for code in codes:
                        self.batch_ready.emit({code: {"modes": {mode for c, mode in subscriptions if c == code},
                                                      "is_cache_preview": True}})
                with self._lock:
                    if revision == self._subscription_revision:
                        self._cache_preview_running = False
                        return
        except Exception as exc:
            logger.debug("SBC 缓存首帧投递失败: %s", exc)
            with self._lock:
                self._cache_preview_running = False

    def unsubscribe(self, dlg):
        with self._lock:
            key = id(dlg)
            self._subscriber_sources.pop(key, None)
            if self._subscribers.pop(key, None) is not None:
                self._subscription_revision += 1
                self.wake_up()

    def _deliver_batch(self, batch):
        with self._lock:
            items = [(key, ref, code, mode, self._subscriber_sources.get(key, "tdd"))
                     for key, (ref, code, mode) in self._subscribers.items()]
        for _, ref, code, mode, k_src in items:
            dlg = ref()
            if dlg is None or getattr(dlg, "_is_closing", False) or not dlg.isVisible():
                continue
            if dlg.code != code or dlg._current_period_mode != mode:
                continue
            if str(getattr(dlg, "kline_source", "tdd") or "tdd") != k_src:
                continue
            data = batch.get(code)
            if data is not None and mode in data.get("modes", ()):
                if data.get("is_cache_preview"):
                    frame = getattr(dlg.canvas, "df_intraday", None)
                    if (frame is None or frame.empty or getattr(dlg.canvas, "_last_code", None) != code
                            or getattr(dlg.canvas, "_last_period_mode", None) != mode):
                        dlg._render_skeleton_or_cached_frame()
                    continue
                dlg.reload_chart(is_timer_tick=True, preloaded=data)

    def _run_loop(self, stop_event, wake_event):
        last_served_revision = -1
        while not stop_event.is_set():
            try:
                with self._lock:
                    subscriptions = [
                        (code, mode, self._subscriber_sources.get(key, "tdd"))
                        for key, (_, code, mode) in self._subscribers.items()
                    ]
                    revision = self._subscription_revision
                if not subscriptions:
                    try:
                        from power_mode_bridge import adaptive_interval_sec as _pmb_sec
                        _empty_wait = float(_pmb_sec(1.0, 5.0, 180.0))
                    except Exception:
                        _empty_wait = 1.0
                    self._wait_or_wake(_empty_wait, wake_event)
                    continue

                is_trading = False
                interval_sec = 5.0
                try:
                    from JohnsonUtil import commonTips as cct
                    is_trading = bool(cct.get_work_time())
                    interval_sec = float(getattr(cct, 'ats_tdx_interval', 5.0) or 5.0)
                except Exception:
                    now = datetime.now()
                    is_trading = (now.weekday() < 5) and ((9, 15) <= (now.hour, now.minute) <= (11, 30) or (13, 0) <= (now.hour, now.minute) <= (15, 5))
                    interval_sec = 5.0

                # 盘后也必须完成首次加载；只有配置未变化时才休眠。
                if not is_trading and revision == last_served_revision:
                    try:
                        from power_mode_bridge import adaptive_interval_sec as _pmb_sec
                        _idle_wait = float(_pmb_sec(30.0, 30.0, 180.0))
                    except Exception:
                        _idle_wait = 30.0
                    self._wait_or_wake(_idle_wait, wake_event)
                    continue

                # 字典保留订阅顺序，让先打开的窗口先拿到首帧。
                codes = list(dict.fromkeys(code for code, _, _ in subscriptions if code))
                if not codes:
                    try:
                        from power_mode_bridge import adaptive_interval_sec as _pmb_sec
                        _nc_wait = float(_pmb_sec(1.0, 5.0, 180.0))
                    except Exception:
                        _nc_wait = 1.0
                    self._wait_or_wake(_nc_wait, wake_event)
                    continue


                # 1. 批量拉取快照 (40 只批次限制与标准化转换)
                perf_on = os.environ.get("SBC_PERF") == "1"
                batch_start = time.perf_counter() if perf_on else 0.0
                if TDXGlobalCachePool._instance is None:
                    TDXGlobalCachePool.get_instance(startup_codes=codes)
                fetcher = TDXRealtimeFetcher.get_instance()
                # Disk history is ready after fetcher initialization; show it before any network wait.
                if revision != last_served_revision:
                    pool = getattr(fetcher, "cache_pool", None)
                    if pool is not None:
                        pool._ensure_startup_codes_loaded(codes)
                    self.batch_ready.emit({code: {"modes": {mode for c, mode, _ in subscriptions if c == code},
                                                  "is_cache_preview": True} for code in codes})
                with self._lock:
                    active_codes = {code for _, code, _ in self._subscribers.values()}
                codes = [code for code in codes if code in active_codes]
                if not codes:
                    continue
                snapshots = fetcher.fetch_batch_stock_snapshots(codes)
                if perf_on:
                    print(f"[SBC PERF] snapshots {len(codes)} codes: {(time.perf_counter() - batch_start) * 1000:.0f} ms", flush=True)

                # Fetch each code once, then distribute immutable references on the UI thread.
                batch = {code: {"snapshot": snapshots.get(code, {})} for code in codes}
                modes_by_code = {code: {mode for c, mode, _ in subscriptions if c == code} for code in codes}
                kline_reqs_by_code = {
                    code: {(mode, k_src) for c, mode, k_src in subscriptions if c == code and mode not in {"1m", "3d", "5d", "10d", "20d"}}
                    for code in codes
                }
                for code in codes:
                    batch[code]["modes"] = modes_by_code[code]
                for code in codes:
                    if stop_event.is_set():
                        break
                    with self._lock:
                        cur_subs = [
                            (c, m, self._subscriber_sources.get(k, "tdd"))
                            for k, (_, c, m) in self._subscribers.items()
                            if c == code
                        ]
                        if not cur_subs:
                            continue
                        modes = {m for _, m, _ in cur_subs}
                        kline_reqs = {(m, ks) for _, m, ks in cur_subs if m not in {"1m", "3d", "5d", "10d", "20d"}}
                    batch[code]["modes"] = modes
                    code_start = time.perf_counter() if perf_on else 0.0
                    if modes.intersection({"1m", "3d", "5d", "10d", "20d"}):
                        try:
                            days = 20 if "20d" in modes else (10 if "1m" in modes or "10d" in modes else (5 if "5d" in modes else 3))
                            batch[code]["multi"] = fetcher.fetch_multi_horizon_vwap(
                                code, days=days, allow_timeline_fallback=True
                            )
                        except Exception:
                            batch[code]["multi"] = (pd.DataFrame(), None)
                        frame, _ = batch[code]["multi"]
                        if "1m" in modes and (frame is None or frame.empty):
                            try:
                                batch[code]["intraday"] = fetcher.fetch_intraday_bars(code)
                            except Exception:
                                batch[code]["intraday"] = pd.DataFrame()
                    for mode, k_src in kline_reqs:
                        try:
                            batch[code].setdefault("kline", {})[(mode, k_src)] = fetcher.fetch_kline_bars(
                                code, category=mode, count=150, source=k_src, snapshot=batch[code]["snapshot"]
                            )
                        except Exception:
                            batch[code].setdefault("kline", {})[(mode, k_src)] = pd.DataFrame()

                    # 每只股票取数完成即投递，首个窗口无需等待整个持仓列表。
                    self.batch_ready.emit({code: batch[code]})
                    if perf_on:
                        print(f"[SBC PERF] {code} {','.join(sorted(modes))}: {(time.perf_counter() - code_start) * 1000:.0f} ms", flush=True)

                last_served_revision = revision

                with self._lock:
                    subscriptions_changed = self._subscription_revision != revision
                    if subscriptions_changed:
                        wake_event.clear()
                if subscriptions_changed:
                    continue
                self._wait_or_wake(max(1.0, interval_sec), wake_event)

            except Exception:
                self._wait_or_wake(2.0, wake_event)


class SBCScrollableToolbar(QScrollArea):
    """【🖱️ 单行超紧凑水平滚动工具栏】小窗口下维持一行且禁止挤压变形，支持鼠标滚轮左右平滑滑动与最近选项自动居中"""
    def __init__(self, parent=None):
        super().__init__(parent)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.setWidgetResizable(True)
        self.setFixedHeight(28)
        self.setFrameShape(QFrame.Shape.NoFrame)
        self.setStyleSheet("QScrollArea { background: transparent; border: none; } QWidget#tb_container { background: transparent; }")

    def resizeEvent(self, event):
        super().resizeEvent(event)
        if event.oldSize().width() > event.size().width():
            self.horizontalScrollBar().setValue(0)

    def wheelEvent(self, event):
        delta = event.angleDelta().y() or event.angleDelta().x()
        if delta:
            h_bar = self.horizontalScrollBar()
            # 鼠标滚轮上下滚动无条件映射为横向平滑左右滚动 (手感顺滑灵敏)
            step = int(delta * 0.8)
            new_val = max(0, h_bar.value() - step)
            h_bar.setValue(new_val)
            event.accept()

            # 🌟 [操盘手强需求] Alt + 滚轮联动所有打开的 SBC 窗口菜单栏，保持一致显示
            if is_alt_modifier_active(event):
                cur_val = h_bar.value()
                try:
                    sync_all_open_sbc_toolbar_scroll(cur_val, trigger_scroll=self)
                except Exception:
                    pass
        else:
            super().wheelEvent(event)

    def ensure_button_visible(self, btn: QWidget):
        if not btn:
            return
        self.ensureWidgetVisible(btn, 30, 0)


class SBCIntradayChartDialog(QWidget):
    """
    SBC 实盘分时走势与关键阶梯基准图 彻底独立实时观察窗口 (100% 非模态、非置顶、自由层级覆盖与多屏拉伸)
    """
    _global_sbc_size: Optional[tuple] = None
    _global_sbc_geo: Optional[dict] = None
    _global_auto_eval: bool = True  # 💡 全局维护自动测算状态开关
    _global_alt_closing: bool = False  # 💡 全局批量关闭防重入保护
    _async_chart_data_ready = pyqtSignal(int, str, str, object)  # epoch, code, mode, payload

    def __init__(self, parent=None, code: str = "688826", engine: Optional[IntradayStrategyEngine] = None, initial_period_mode: Optional[str] = None, target_screen: Optional[Any] = None, auto_strategy_enabled: bool = True):
        # 💡 保存主工作台引用用于边缘磁吸对齐，但向 Qt 构造函数传递 None
        # 彻底切断 Windows 属主窗口层级约束，使其表现为 100% 独立的桌面顶级 Window，绝不上浮置顶或遮挡主窗口！
        self.main_workbench = parent.window() if parent else None
        super().__init__(None)

        # 💡 标记当前窗口是否由 ATS 打开 (非独立 --sbc-holdings 启动器模式)
        self._is_ats_mode = (self.main_workbench is not None) or (os.environ.get("SBC_IS_HOLDINGS_LAUNCHER") != "1")

        self.code = str(code).zfill(6)
        self.engine = engine if engine else IntradayStrategyEngine.get_instance()
        self._initial_period_mode = initial_period_mode
        self._target_screen = target_screen
        self.auto_eval_enabled: bool = SBCIntradayChartDialog._global_auto_eval

        # 🤖 挂载全自动分时多周期交易执行系统 (VWAP进攻端 + ProactiveExit 8层防守端守护 + ConsensusArbiter 双组共识)
        self.vwap_auto_strategy_enabled: bool = bool(auto_strategy_enabled)
        self.vwap_engine = VWAPTradingEngine() if VWAPTradingEngine else None
        rule_model = self.vwap_engine.rule_model if self.vwap_engine else None
        self.exit_engine = ProactiveExitEngine(rule_model=rule_model) if ProactiveExitEngine else None
        self.arbiter = self.vwap_engine.arbiter if self.vwap_engine else (ConsensusArbiter() if ConsensusArbiter else None)

        # ⚡ 阶段2 两阶段秒开异步加载控制与 Epoch 防旧数据覆写门禁
        self.async_load_enabled: bool = True
        self._load_epoch: int = 0
        self._load_inflight = False
        self._pending_load = None
        self._cache_refresh_pending = False
        self._cache_refresh_code = ""
        self._async_chart_data_ready.connect(self._on_async_chart_data_arrived)

        # 设置为彻底独立的顶层 Window (非模态，不置顶，不妨碍用户与其他窗口重叠与切换)
        self.setWindowFlags(
            Qt.WindowType.Window
            | Qt.WindowType.WindowMinMaxButtonsHint
            | Qt.WindowType.WindowCloseButtonHint
        )
        init_name = get_cached_stock_name(self.code)
        if not init_name or init_name.startswith("个股_") or init_name == self.code:
            init_name = resolve_stock_name(self.code, allow_heavy=False) or init_name
        self.setWindowTitle(f"📈 【{self.code} {init_name}】SBC 实盘分时走势与关键阶梯基准图")
        self.setMinimumSize(480, 320) # 💡 合理的最小窗口尺寸保护，确保顶栏按钮与图元不被挤爆
        self.setStyleSheet("""
            SBCIntradayChartDialog, QWidget {
                background-color: #101018;
                color: #ffffff;
            }
            /* 💡 彻底修复 SBC 周期切换与按钮悬浮提示 (QToolTip) 白底白字/配色不可读问题 */
            QToolTip {
                background-color: #14141f;
                color: #f1f5f9;
                border: 1px solid #38bdf8;
                border-radius: 4px;
                padding: 6px 10px;
                font-family: "Microsoft YaHei", "Segoe UI", sans-serif;
                font-size: 9pt;
                font-weight: normal;
            }
        """)
        # 同进程 SBC 不得修改应用 palette，否则会连带重绘整个 ATS。
        from ats.ui.styles import apply_dark_tooltip_palette
        apply_dark_tooltip_palette(self)
        self._unmaximized_size = (800, 560)  # 💡 维护未最大化前的真实标准尺寸，绝不被最大化污染

        layout = QVBoxLayout(self)
        layout.setContentsMargins(4, 4, 4, 4)
        layout.setSpacing(4)

        # 1. 顶部工具栏 (单行水平滚动容器 + 防挤压自适应 + 滚轮横向滑动切换)
        self.tb_scroll = SBCScrollableToolbar(self)
        self.tb_container = QWidget()
        self.tb_container.setObjectName("tb_container")
        self.tb_container.setStyleSheet("QWidget#tb_container { background: transparent; }")
        self.tb_container.wheelEvent = self.tb_scroll.wheelEvent
        tb_layout = QHBoxLayout(self.tb_container)
        tb_layout.setContentsMargins(1, 0, 1, 0)
        tb_layout.setSpacing(2)

        self.lbl_title = QLabel(f"📊 {self.code} {init_name}")
        self.lbl_title.setTextFormat(Qt.TextFormat.RichText)
        self.lbl_title.setStyleSheet("font-size: 9pt; font-weight: bold; padding-right: 4px;")
        self.lbl_title.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Preferred)
        self.lbl_title.wheelEvent = self.tb_scroll.wheelEvent

        # 周期切换按钮组: [1日] [2日] [3日] [5日] [10日] | [5分K] [30分K] [60分K] [日K] [周K] [月K]
        self._current_period_mode = "1m"
        self.kline_source: str = "tdd"   # "tdd" | "tdx" (日线数据源: 默认优先使用本地高精度 TDD 日线数据)
        self.show_info_hud: bool = True  # 🏷️ 通道指标与活跃度标牌 HUD 开关 (支持快捷键 I 切换)
        try:
            overlay_saved = QSettings("pyQuant3", "IntradayWorkbench").value("sbc_channel_overlay_enabled", True)
            self._channel_overlay_enabled = (
                overlay_saved.strip().lower() not in {"0", "false", "off", "no"}
                if isinstance(overlay_saved, str) else bool(overlay_saved)
            )
        except Exception:
            self._channel_overlay_enabled = True
        self.btn_group_period = QButtonGroup(self)
        self._period_buttons = {}
        periods = [
            ("1日", "1m"),
            ("3日", "3d"),
            ("5日", "5d"),
            ("10日", "10d"),
            ("20日", "20d"),
            ("5分K", "5m"),
            ("30分K", "30m"),
            ("60分K", "60m"),
            ("日K", "day"),
            ("2D", "2d"),
            ("周K", "week"),
            ("月K", "month")
        ]

        tb_layout.addWidget(self.lbl_title)

        for text, mode in periods:
            btn = QPushButton(text)
            btn.setCheckable(True)
            btn.setProperty("period_mode", mode)
            btn.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
            btn.setMinimumWidth(26)
            btn.setToolTip(f"切换至 {text} 周期 (按住 Ctrl/Alt 点击可一键同步所有已打开的 SBC 窗口)")
            if mode == "1m":
                btn.setChecked(True)
            btn.setStyleSheet("""
                QPushButton {
                    background-color: #141420; color: #8888aa; border: 1px solid #2a2a3c;
                    border-radius: 3px; padding: 2px 5px; font-size: 8pt; font-weight: bold;
                    text-align: left;
                }
                QPushButton:checked {
                    background-color: #1e3a2e; color: #00ff88; border: 1px solid #00ff88;
                }
                QPushButton:hover {
                    color: #ffffff; border: 1px solid #38bdf8;
                }
                QPushButton:focus {
                    border: 1px solid #00ff88; background-color: #162c22; outline: none;
                }
            """)
            btn.clicked.connect(self._on_period_btn_clicked)
            self.btn_group_period.addButton(btn)
            self._period_buttons[mode] = btn
            tb_layout.addWidget(btn)

        btn_rearrange = QPushButton("🪟 重排")
        btn_rearrange.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
        btn_rearrange.setStyleSheet("QPushButton { background-color: #1a2e22; color: #00ff88; font-weight: bold; border: 1px solid #00ff88; border-radius: 3px; padding: 2px 5px; font-size: 8.5pt; } QPushButton:hover { color: #ffffff; border: 1px solid #38bdf8; }")
        btn_rearrange.setToolTip("快捷键: Q 键\n• 自动将所有已打开的 SBC 分时走势窗口在当前屏幕网格平铺重排")
        btn_rearrange.clicked.connect(self._on_rearrange_windows_clicked)

        btn_refresh = QPushButton("🔄 刷新")
        btn_refresh.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
        btn_refresh.setStyleSheet("QPushButton { background-color: #1e2638; color: #38bdf8; font-weight: bold; border: 1px solid #38bdf8; border-radius: 3px; padding: 2px 5px; font-size: 8.5pt; } QPushButton:hover { color: #ffffff; border: 1px solid #00ff88; }")
        btn_refresh.setToolTip("快捷键: F5 键\n• 单击: 重新拉取并刷新当前标的最新走势\n• 按住 Alt 点击: 联动错峰刷新所有已打开的 SBC 窗口")
        btn_refresh.clicked.connect(self._on_refresh_btn_clicked)

        btn_clear_cache = QPushButton("🧹 清缓")
        btn_clear_cache.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
        btn_clear_cache.setStyleSheet("QPushButton { background-color: #3b1419; color: #ff6666; font-weight: bold; border: 1px solid #ff6666; border-radius: 3px; padding: 2px 4px; font-size: 8.5pt; } QPushButton:hover { color: #ffffff; border: 1px solid #ff4444; }")
        btn_clear_cache.setToolTip("快捷键: 强力清除缓存\n• 单击: 强力清除当前标的的内存与磁盘错误缓存并重新拉取\n• 按住 Alt 点击: 统一队列错峰清理所有已打开窗口缓存并重拉")
        btn_clear_cache.clicked.connect(self._on_clear_cache_clicked)

        self.btn_toggle_log = QPushButton("📋 日志 (关)")
        self.btn_toggle_log.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
        self.btn_toggle_log.setStyleSheet("QPushButton { background-color: #1e1e28; color: #888899; font-weight: normal; border: 1px solid #333344; border-radius: 3px; padding: 2px 5px; font-size: 8.5pt; } QPushButton:hover { color: #ffffff; border: 1px solid #38bdf8; }")
        self.btn_toggle_log.setToolTip("快捷键: S 键 (当前: 日志面板【已收起】)\n• 单击: 展开查看底部实时交易阶段与风控日志\n• 按住 Alt 点击: 联动展开/收起所有已打开窗口的日志面板")
        self.btn_toggle_log.clicked.connect(self._toggle_log_panel)

        self.btn_linkage = QPushButton("🔗 联动 (F)")
        self.btn_linkage.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
        self.btn_linkage.setStyleSheet("QPushButton { background-color: #2a1f10; color: #ffaa44; font-weight: bold; border: 1px solid #ffaa44; border-radius: 3px; padding: 2px 6px; font-size: 8.5pt; } QPushButton:hover { color: #ffffff; border: 1px solid #ffd700; }")
        self.btn_linkage.setToolTip("快捷键: F 键\n• 全系统与通达信/同花顺/可视化终端物理联动当前标的")
        self.btn_linkage.clicked.connect(self._trigger_linkage)

        self.btn_eval_r = QPushButton("⚡ 测算 (开)")
        self.btn_eval_r.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
        self.btn_eval_r.clicked.connect(lambda: self._on_eval_r_clicked(toggle=True))
        self._update_eval_btn_style()

        self.btn_cycle_trade = QPushButton("💰 点击收益")
        self.btn_cycle_trade.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
        self.btn_cycle_trade.setStyleSheet("QPushButton { background-color: #1a233a; color: #ffd700; font-weight: bold; border: 1px solid #ffd700; border-radius: 3px; padding: 2px 8px; font-size: 8.5pt; } QPushButton:hover { color: #ffffff; border: 1px solid #00ff88; }")
        self.btn_cycle_trade.setToolTip("快捷键: Space 或 [ / ] 键\n• 依次轮巡高亮回测买卖交易对并展示单笔点击收益详情")
        self.btn_cycle_trade.clicked.connect(lambda: self.canvas.cycle_selected_trade(1))

        # 📁 日线数据源切换按钮 (本地TDD vs 远端TDX)
        self.btn_kline_source = QPushButton("📁 本地TDD")
        self.btn_kline_source.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
        self.btn_kline_source.setToolTip("切换日线数据源 (快捷键: 单击切换, Alt+ 点击联动所有打开窗口)\n• 📁 本地TDD: 优先读取本地高精度日线\n• 🌐 远端TDX: 直接通过通达信行情主站获取日K")
        self.btn_kline_source.clicked.connect(self._on_kline_source_clicked)
        self._update_kline_source_btn_style()

        # 🏷️ 通道与活跃度标牌 HUD 开关按钮
        self.btn_toggle_hud = QPushButton("🏷️ 标牌:开")
        self.btn_toggle_hud.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
        self.btn_toggle_hud.setToolTip("快捷键: I 键 (通道卡片与活跃度HUD开关)\n• 单击: 开启/隐藏图中通道指标与活跃度卡片\n• 按住 Alt 点击: 联动所有打开窗口")
        self.btn_toggle_hud.clicked.connect(self._on_toggle_hud_clicked)
        self._update_toggle_hud_btn_style()

        # 📐 对齐 TDX 下拉开关按钮 (总开关 + 逐线 H/3V/5V/10V/20V + 趋势线开关)
        self.btn_tdx_align = QToolButton()
        self.btn_tdx_align.setPopupMode(QToolButton.ToolButtonPopupMode.MenuButtonPopup)
        self.btn_tdx_align.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
        self._tdx_align_menu = QMenu(self.btn_tdx_align)
        self._tdx_align_menu.setStyleSheet("""
            QMenu {
                background-color: #12131c;
                border: 1px solid #38bdf8;
                color: #e2e8f0;
                padding: 4px;
                font-family: "Microsoft YaHei", "Segoe UI", sans-serif;
                font-size: 8.5pt;
            }
            QMenu::item {
                padding: 5px 22px 5px 12px;
                border-radius: 3px;
            }
            QMenu::item:selected {
                background-color: #1e293b;
                color: #00ff88;
            }
            QMenu::separator {
                height: 1px;
                background-color: #242938;
                margin: 4px 6px;
            }
        """)
        self._tdx_align_menu.aboutToShow.connect(self._populate_tdx_align_menu)
        self.btn_tdx_align.setMenu(self._tdx_align_menu)
        self.btn_tdx_align.clicked.connect(self._on_tdx_align_clicked)
        self._update_tdx_align_btn_style()

        # 🤖 自动策略开关按钮 (VWAP进攻 + 8层防守主动守护)
        self.btn_auto_strategy = QPushButton("🤖 自动策略 (开)" if self.vwap_auto_strategy_enabled else "🤖 自动策略 (关)")
        self.btn_auto_strategy.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
        self.btn_auto_strategy.setCheckable(True)
        self.btn_auto_strategy.setChecked(self.vwap_auto_strategy_enabled)
        self.btn_auto_strategy.setStyleSheet("""
            QPushButton {
                background-color: #1a2e22; color: #00ff88; font-weight: bold; border: 1px solid #00ff88;
                border-radius: 3px; padding: 2px 7px; font-size: 8.5pt;
            }
            QPushButton:checked {
                background-color: #1a2e22; color: #00ff88; border: 1px solid #00ff88;
            }
            QPushButton:!checked {
                background-color: #1e1e28; color: #888899; border: 1px solid #3a3a4c;
            }
        """)
        self.btn_auto_strategy.setToolTip("快捷键: E 键切换当前窗口自动策略；按住 Alt 点击按钮联动所有窗口。\n基于 VWAP 突破进攻与 ProactiveExit 8层防守，标记买卖点与单笔收益。")
        self.btn_auto_strategy.clicked.connect(self._toggle_auto_strategy)

        # ⚙️ 策略调参按钮 (可视化配置 8层防守参数与双组投票门槛)
        self.btn_rule_editor = QPushButton("⚙️ 策略调参")
        self.btn_rule_editor.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
        self.btn_rule_editor.setStyleSheet("""
            QPushButton {
                background-color: #1e2638; color: #38bdf8; font-weight: bold; border: 1px solid #38bdf8;
                border-radius: 3px; padding: 2px 6px; font-size: 8.5pt;
            }
            QPushButton:hover {
                background-color: #2a3a55; color: #ffffff; border: 1px solid #00ff88;
            }
        """)
        self.btn_rule_editor.setToolTip("打开策略规则与 8 层防守阵列可视化配置面板，支持盘中实时热调参生效")
        self.btn_rule_editor.clicked.connect(self._open_rule_editor)

        tb_layout.addSpacing(4)
        tb_layout.addWidget(self.btn_kline_source)
        tb_layout.addWidget(self.btn_toggle_hud)
        tb_layout.addWidget(self.btn_tdx_align)
        tb_layout.addWidget(self.btn_auto_strategy)
        tb_layout.addWidget(self.btn_rule_editor)
        tb_layout.addWidget(self.btn_eval_r)
        self.btn_vol_toggle = QPushButton("📊 量:开")
        self.btn_vol_toggle.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
        self.btn_vol_toggle.setToolTip("快捷键: V 键 (分时成交量副图切换)\n• 单击: 正常开启 / 折叠隐藏 / 放大观察\n• 按住 Alt 点击: 联动切换所有已打开窗口的成交量副图")
        self.btn_vol_toggle.clicked.connect(self._on_vol_toggle_clicked)

        self.btn_channel_overlay = QPushButton()
        self.btn_channel_overlay.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
        self.btn_channel_overlay.setCheckable(True)
        self.btn_channel_overlay.setChecked(self._channel_overlay_enabled)
        self.btn_channel_overlay.clicked.connect(self._on_channel_overlay_toggled)
        self._update_channel_overlay_btn_style()

        # 🔍 窗口 2 倍放大/还原切换按钮 (快捷键: X)
        self._zoom2x_restore_geometry = None
        self.btn_zoom_2x = QPushButton("🔍 2x")
        self.btn_zoom_2x.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
        self.btn_zoom_2x.setToolTip("快捷键: X 键\n• 单击 / 按 X: 将当前 SBC 窗口放大 2 倍居中查看\n• 再次点击 / 再按 X: 还原至放大前的位置与大小")
        self.btn_zoom_2x.clicked.connect(self._toggle_window_zoom_2x)
        self._update_zoom_2x_btn_style()

        tb_layout.addWidget(self.btn_cycle_trade)
        tb_layout.addWidget(self.btn_zoom_2x)
        tb_layout.addWidget(self.btn_linkage)
        tb_layout.addWidget(btn_rearrange)
        tb_layout.addWidget(btn_refresh)
        tb_layout.addWidget(btn_clear_cache)
        # 📈 BOLL 布林带开关按钮
        self.btn_boll_toggle = QPushButton()
        self.btn_boll_toggle.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
        self.btn_boll_toggle.clicked.connect(self._on_boll_toggle_clicked)
        self._update_boll_btn_style()

        # 🎨 主题配色切换按钮
        self.btn_theme_toggle = QPushButton()
        self.btn_theme_toggle.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
        self.btn_theme_toggle.clicked.connect(self._on_theme_toggle_clicked)
        self._update_theme_btn_style()

        tb_layout.addWidget(self.btn_vol_toggle)
        tb_layout.addWidget(self.btn_channel_overlay)
        tb_layout.addWidget(self.btn_boll_toggle)
        tb_layout.addWidget(self.btn_theme_toggle)
        tb_layout.addWidget(self.btn_toggle_log)

        self.tb_scroll.setWidget(self.tb_container)
        layout.addWidget(self.tb_scroll)
        QTimer.singleShot(50, lambda: self.tb_scroll.horizontalScrollBar().setValue(0))

        # 1.5 ⚡ SBC 异动时刻窗口级注意力提醒横幅 (平时隐藏0占高，触发特异加速/B点企稳/过热出局时高亮闪烁提醒)
        self._last_attention_sig = None
        self._acked_attention_sig = None
        self._border_pulse_step = 0
        self._border_pulse_colors = ("#ffd700", "#ff1744")
        self._border_pulse_timer = QTimer(self)
        self._border_pulse_timer.setInterval(420)
        self._border_pulse_timer.timeout.connect(self._on_border_pulse_tick)

        self.sbc_attention_banner = QFrame(self)
        self.sbc_attention_banner.setFixedHeight(26)
        self.sbc_attention_banner.setVisible(False)
        banner_lay = QHBoxLayout(self.sbc_attention_banner)
        banner_lay.setContentsMargins(8, 2, 6, 2)
        banner_lay.setSpacing(6)

        self.lbl_sbc_attention = QLabel("")
        self.lbl_sbc_attention.setStyleSheet("font-size: 9pt; font-weight: bold; color: #ffd700; background: transparent; border: none;")
        banner_lay.addWidget(self.lbl_sbc_attention, 1)

        self.btn_ack_attention = QPushButton("✕ 关 (X)")
        self.btn_ack_attention.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_ack_attention.setFixedHeight(20)
        self.btn_ack_attention.setToolTip("快捷键: X 键 (单窗收起)\n• 单击: 收起当前窗口异动提示横幅\n• Alt+单击 / Alt+X: 联动收起所有窗口异动横幅")
        self.btn_ack_attention.setStyleSheet("""
            QPushButton {
                background-color: rgba(15, 23, 42, 190);
                color: #e2e8f0;
                border: 1px solid #64748b;
                border-radius: 3px;
                padding: 0px 6px;
                font-size: 8pt;
                font-weight: bold;
            }
            QPushButton:hover {
                background-color: #ef4444;
                color: #ffffff;
                border-color: #ffffff;
            }
        """)
        self.btn_ack_attention.clicked.connect(self._ack_sbc_attention_banner)
        banner_lay.addWidget(self.btn_ack_attention)
        # Key_X 统一由 keyPressEvent 分发：有告警横幅时优先确认横幅，否则切换 2 倍放大/还原
        layout.addWidget(self.sbc_attention_banner)

        # 2. 实盘走势图画布
        # 2. 中间主工作区：使用 QSplitter(Vertical) 挂载走势图与日志区，支持操盘手鼠标自由上下拉伸
        self.main_splitter = QSplitter(Qt.Orientation.Vertical)
        self.main_splitter.setStyleSheet("""
            QSplitter::handle:vertical {
                height: 4px;
                background-color: #232738;
                border-top: 1px solid #1a1c29;
                border-bottom: 1px solid #1a1c29;
            }
            QSplitter::handle:vertical:hover {
                background-color: #3b82f6;
            }
        """)

        # 2.1 SBC 走势图画布
        self.canvas = SBCChartCanvas(self)
        self.canvas.parent_dialog = self
        self.canvas.code = self.code
        self.canvas.channel_overlay_enabled = self._channel_overlay_enabled
        self.canvas.show_info_hud = self.show_info_hud
        self.custom_trades_df = None
        self.custom_signals = None
        self.custom_kline_df = None
        self._update_vol_btn_style()
        self.main_splitter.addWidget(self.canvas)

        # 2.2 底部实时阶段数据与风控日志容器 (平整无多余大框，杜绝标题挤压切半，支持自由拖动拉伸)
        self.log_container = QWidget()
        log_box_lay = QVBoxLayout(self.log_container)
        log_box_lay.setContentsMargins(0, 2, 0, 0)
        log_box_lay.setSpacing(0)

        self.txt_log = QTextEdit()
        self.txt_log.setReadOnly(True)
        self.txt_log.setStyleSheet("""
            QTextEdit {
                background-color: #090a10;
                color: #cbd5e1;
                border: 1px solid #1e2235;
                border-radius: 3px;
                font-family: 'Consolas', 'Cascadia Code', 'Segoe UI', 'Microsoft YaHei', sans-serif;
                font-size: 8.5pt;
                padding: 4px 6px;
            }
        """)
        log_box_lay.addWidget(self.txt_log)
        self.log_box = self.log_container  # 保持属性兼容与调用统一

        self.main_splitter.addWidget(self.log_container)
        self.log_container.setVisible(False)  # 💡 操盘手指示：默认不开启日志，保证看盘区域最大化
        self.main_splitter.setStretchFactor(0, 10)  # 画布优先拉伸
        self.main_splitter.setStretchFactor(1, 1)

        layout.addWidget(self.main_splitter, 1)
        self._update_log_btn_style()

        # 4. 底部提示与快速切码栏
        bottom_layout = QHBoxLayout()
        bottom_layout.setContentsMargins(2, 0, 2, 0)
        bottom_layout.setSpacing(6)

        self.lbl_info = QLabel("💡 提示: A/D 轮转周期, ←/→ 移动查价, 1~9 直选, V 切换量, X 关异动提示, S 开关日志, F 联动, Esc 退出光标/关闭。青蓝线现价, 黄虚线VWAP。")
        self.lbl_info.setStyleSheet("color: #888899; font-size: 8.5pt;")
        self.lbl_info.setWordWrap(False)
        self.lbl_info.setFixedHeight(22)
        self.lbl_info.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self.lbl_info.setAlignment(Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignLeft)
        self.lbl_info.setToolTip("💡 快捷键提示:\nA/D: 轮转切换看盘周期\n←/→: 微调查价光标\n1~9: 直选指定周期\nC: 显示/隐藏集合竞价图\nV: 切换成交量副图(折叠/放大)\nX: 一键关闭当前异动提示横幅\n双击: 快速查价或在副图双击缩放成交量\nS: 开关底部实时阶段与风控日志\nF: 跨窗口/跨系统联动\nEsc: 退出十字查价光标或关闭\n图例: 青蓝线为现价，黄虚线为 VWAP 均价")
        bottom_layout.addWidget(self.lbl_info, 1)

        # 快速切换代码下拉组合框 (支持手动输入/回车切换/右键自动粘贴/下拉历史回测标的)
        self.combo_switch_code = QComboBox(self)
        self.combo_switch_code.setEditable(True)
        self.combo_switch_code.setInsertPolicy(QComboBox.InsertPolicy.NoInsert)
        self.combo_switch_code.setMaxVisibleItems(10)
        self.combo_switch_code.setFixedWidth(160)
        self.combo_switch_code.setFixedHeight(22)
        self.combo_switch_code.setToolTip("⚡ 快速切换标的代码：\n1. 输入代码按 Enter 键立即切换\n2. 鼠标右键点击直接自动粘贴剪贴板中的 6 位代码并切换\n3. 点击右侧小箭头下拉选择最近访问/回测的 10 个标的 (含名称)")
        self.combo_switch_code.setStyleSheet("""
            QComboBox {
                background-color: #141420;
                color: #00ff88;
                border: 1px solid #303042;
                border-radius: 3px;
                padding: 0px 2px 0px 4px;
                font-size: 8.5pt;
                font-weight: bold;
            }
            QComboBox:hover {
                border: 1px solid #38bdf8;
            }
            QComboBox:focus {
                border: 1px solid #00ff88;
            }
            QComboBox::drop-down {
                subcontrol-origin: padding;
                subcontrol-position: top right;
                width: 16px;
                border-left: 1px solid #2a2a3c;
                background-color: #1a1a28;
                border-top-right-radius: 3px;
                border-bottom-right-radius: 3px;
            }
            QComboBox::drop-down:hover {
                background-color: #26263a;
            }
            QComboBox::down-arrow {
                border-left: 4px solid transparent;
                border-right: 4px solid transparent;
                border-top: 5px solid #00ff88;
                width: 0;
                height: 0;
            }
            QComboBox QAbstractItemView {
                background-color: #12121c;
                color: #00ff88;
                border: 1px solid #38bdf8;
                selection-background-color: #1e3a2e;
                selection-color: #ffffff;
                padding: 2px;
                font-size: 8.5pt;
                font-weight: bold;
                outline: none;
            }
        """)
        if self.combo_switch_code.view():
            self.combo_switch_code.view().setMinimumWidth(170)

        self.txt_switch_code = SBCQuickCodeLineEdit(self.combo_switch_code)
        self.combo_switch_code.setLineEdit(self.txt_switch_code)
        self.txt_switch_code.code_submitted.connect(self._on_switch_code_submitted)
        self.combo_switch_code.activated.connect(self._on_combo_code_activated)
        bottom_layout.addWidget(self.combo_switch_code)

        btn_switch_go = QPushButton("切换")
        btn_switch_go.setToolTip("点击切换当前标的代码 (亦可在输入框直接按 Enter 或右键自动粘贴；按住 Alt 键点击/回车可在新独立窗口打开回测并自动重排)")
        btn_switch_go.setStyleSheet("""
            QPushButton {
                background-color: #1e2638; color: #38bdf8; font-weight: bold; border: 1px solid #38bdf8;
                border-radius: 3px; padding: 2px 6px; font-size: 8.5pt;
            }
            QPushButton:hover {
                background-color: #2a3a55; color: #00ff88; border: 1px solid #00ff88;
            }
        """)
        btn_switch_go.clicked.connect(self._on_switch_btn_clicked)
        bottom_layout.addWidget(btn_switch_go)

        layout.addLayout(bottom_layout)

        # 挂载窗口级 F、S、A、D、V 快捷键，确保焦点在任意非文本输入控件时均能灵敏响应
        from PyQt6.QtGui import QShortcut, QKeySequence
        self._shortcut_e = QShortcut(QKeySequence("E"), self)
        self._shortcut_e.activated.connect(self._on_shortcut_e_activated)
        self._shortcut_f = QShortcut(QKeySequence("F"), self)
        self._shortcut_f.activated.connect(self._on_shortcut_f_activated)
        self._shortcut_s = QShortcut(QKeySequence("S"), self)
        self._shortcut_s.activated.connect(self._on_shortcut_s_activated)
        self._shortcut_a = QShortcut(QKeySequence("A"), self)
        self._shortcut_a.activated.connect(self._on_shortcut_a_activated)
        self._shortcut_d = QShortcut(QKeySequence("D"), self)
        self._shortcut_d.activated.connect(self._on_shortcut_d_activated)
        self._shortcut_v = QShortcut(QKeySequence("V"), self)
        self._shortcut_v.activated.connect(self._on_shortcut_v_activated)
        self._shortcut_c = QShortcut(QKeySequence("C"), self)
        self._shortcut_c.activated.connect(self._on_shortcut_c_activated)

        # 🔍 挂载窗口级 Up、Down 快捷键，实现全场景免点击走势图缩放 (对齐通达信手感)
        self._shortcut_up = QShortcut(QKeySequence(Qt.Key.Key_Up), self)
        self._shortcut_up.activated.connect(self._on_shortcut_up_activated)
        self._shortcut_down = QShortcut(QKeySequence(Qt.Key.Key_Down), self)
        self._shortcut_down.activated.connect(self._on_shortcut_down_activated)

        # 🎯 安装全局事件过滤器，穿透所有子控件捕获上下键进行走势图缩放与自动屏蔽 Ctrl+C
        self.installEventFilter(self)
        if hasattr(self, 'canvas') and self.canvas:
            self.canvas.installEventFilter(self)

        # 5. 30 分钟定时物理落盘与退出刷盘策略 (交易时段 30 分钟落盘一次，关闭窗口落盘；非交易时段只落盘一次)
        self._has_saved_post_market = False
        self._save_timer = QTimer(self)
        self._save_timer.setInterval(30 * 60 * 1000) # 30 分钟物理落盘一次
        self._save_timer.timeout.connect(self._do_save_sbc_geometry)
        self._save_timer.start()

        # 6. 统一由集中调度器驱动；定时器仅在调度器不可用时启用。
        self._dispatcher_enabled = False
        try:
            SBCGlobalDispatcher.get_instance().start()
            self._dispatcher_enabled = True
        except Exception:
            pass
        _tdx_intv_ms = int(float(getattr(cct, 'ats_tdx_interval', 5.0) or 5.0) * 1000) if cct else 5000
        self.poll_timer = QTimer(self)
        try:
            self.poll_timer.setTimerType(Qt.TimerType.CoarseTimer)
        except Exception:
            pass
        self.poll_timer.setInterval(max(15000, _tdx_intv_ms * 3))
        self.poll_timer.timeout.connect(self._on_poll_timer_tick)
        if not self._dispatcher_enabled:
            self.poll_timer.start()

        # 7. 磁吸贴边、自动隐藏与滑出动画系统 (与 ATS 加速龙头监视器完全统一)
        self.anchor_edge = None
        self.is_hidden_state = False
        self.normal_geometry = None
        self.hover_ticks = 0
        self.leave_ticks = 0
        self._in_snap_action = False
        self.anim_group = None
        self._is_dragging = False
        self._last_show_time = 0.0
        self._has_hovered_since_show = False
        self._is_auto_popping = False

        self.hover_timer = QTimer(self)
        self.hover_timer.setInterval(300)  # 100ms → 300ms 减少 66% hover CPU 开销
        self.hover_timer.timeout.connect(self._check_hover)
        self.hover_timer.start()

        self.snap_timer = QTimer(self)
        self.snap_timer.setSingleShot(True)
        self.snap_timer.setInterval(200)
        self.snap_timer.timeout.connect(self._detect_and_snap)

        from tk_gui_modules.magnetic_dock import bind_qt_magnetic_dock
        self._magnetic_dock = bind_qt_magnetic_dock(
            self,
            title="分时",
            accent_color="#22d3ee",
            margin=35,
            allow_bottom=True,
            min_width=380,
            min_height=260,
            only_fq_when_anchored=True,
            fallback_workbench_snap=self._snap_to_main_workbench,
        )

        # 7.1 🪟 窗口尺寸与位置自动防抖持久化定时器 (350ms 用户停止拉伸/拖拽后自动原子落盘)
        self._geo_save_timer = QTimer(self)
        self._geo_save_timer.setSingleShot(True)
        self._geo_save_timer.setInterval(350)
        self._geo_save_timer.timeout.connect(self._do_save_sbc_geometry)

        # 7.2 VWAP 策略引擎缓存与增量计算指纹 (P0 消除每轮全量 2400 根 Bar 逐 Tick 重新模拟)
        self._vwap_engine_cache = self.vwap_engine
        self._exit_engine_cache = self.exit_engine
        self._cached_strat_fp = None
        self._cached_vwap_signals = []
        self._cached_rev_fp = None
        self._cached_reversal_info = {}

        # 8. 窗口瞬间秒开直出 (0 阻塞)：首帧骨架/轻量预排版，真实数据获取委托给事件循环下一微秒异步拉取
        self._restore_sbc_geometry()
        self._render_skeleton_or_cached_frame()
        if not self._dispatcher_enabled:
            QTimer.singleShot(0, lambda: self.reload_chart() if not getattr(self, '_is_closing', False) else None)
        bind_top_shortcut(self, self._toggle_stay_on_top)

        # 9. 加载并持久化最近访问标的代码 (保留最新 10 个)
        try:
            _save_sbc_recent_code(self.code)
            self._refresh_recent_codes_combo()
        except Exception:
            pass

        # 10. 注册到全局 SBC 窗口内存持久化注册中心 (0 毫秒索引与瞬间直达)
        try:
            SBCWindowMemoryManager.get_instance().register(self)
        except Exception:
            pass

    def _render_skeleton_or_cached_frame(self):
        """【⚡ 阶段2 两阶段秒开】第一阶段：微秒级轻量骨架直出，主线程 0 阻塞呈现"""
        name = get_cached_stock_name(self.code)
        mode = getattr(self, '_current_period_mode', '1m')
        if hasattr(self, 'lbl_title') and self.lbl_title:
            self.lbl_title.setText(f"<span style='color: #38bdf8;'>📊 {self.code} {name}</span>")
            self.lbl_title.setToolTip(f"【{self.code} {name}】正在通过高速通道载入数据...")
        if hasattr(self, 'lbl_info') and self.lbl_info:
            self.lbl_info.setText("💡 正在通过独立高速通道载入数据...")
        pool = TDXGlobalCachePool._instance
        if pool is None or mode not in ("1m", "3d", "5d", "10d", "20d"):
            return
        try:
            days = {"1m": 10, "3d": 3, "5d": 5, "10d": 10, "20d": 20}[mode]
            frame = pool.peek_multi_day_df(self.code, days)
            if frame is None and days < 10:
                frame = pool.peek_multi_day_df(self.code, 10)
            if frame is None or frame.empty or "date" not in frame:
                return
            history_frame = frame
            sliced = _slice_cached_preview_frame(self.code, frame, mode)
            if sliced is None:
                return
            frame, op, p, vw, hi, lo = sliced
            self._apply_chart_payload({
                "code": self.code, "mode": mode, "is_preview": True, "df_target": frame,
                "is_cached_preview": True,
                "amplitude_history_df": history_frame if mode == "1m" else None,
                "op": op, "p": p, "vw": vw,
                "hi": hi, "lo": lo,
                "sigs": [], "data_fp": ("cached_preview", self.code, mode, _frame_content_revision(frame)),
            })
        except Exception as exc:
            logger.debug("SBC 缓存首帧不可用 %s: %s", self.code, exc)

    def _on_poll_timer_tick(self):
        """定时器心跳周期检查与刷新：窗口隐藏或非交易期自动抑制"""
        if not self.isVisible():
            if hasattr(self, 'poll_timer') and self.poll_timer and self.poll_timer.isActive():
                self.poll_timer.stop()
            return
        self.reload_chart(is_timer_tick=True)

    def _get_max_allowed_sbc_size(self) -> Tuple[int, int]:
        """获取 SBC 窗口最大允许尺寸规格 (严格限制不得超过屏幕可用宽高的 2/3，防止全屏霸屏遮挡 ATS)"""
        try:
            screen = self.screen() or QApplication.primaryScreen()
            if screen:
                ag = screen.availableGeometry()
                max_w = max(400, int(ag.width() * 2 / 3))
                max_h = max(250, int(ag.height() * 2 / 3))
                return max_w, max_h
        except Exception:
            pass
        return 1280, 720

    def _get_effective_normal_geometry(self) -> Optional[dict]:
        """获取有效的正常窗口尺寸与坐标 (最大化状态下严格提取恢复尺寸 _unmaximized_size，绝不记忆最大化全屏或截断尺寸)"""
        if self.isMinimized() or getattr(self, "_in_snap_action", False):
            return None

        if self.isMaximized() or self.isFullScreen():
            # 💡 最大化或全屏状态下，严格提取未最大化前的真实尺寸 _unmaximized_size
            uw, uh = 800, 560
            if hasattr(self, "_unmaximized_size") and isinstance(self._unmaximized_size, (tuple, list)):
                uw, uh = self._unmaximized_size
            elif SBCIntradayChartDialog._global_sbc_size:
                gw, gh = SBCIntradayChartDialog._global_sbc_size
                uw, uh = gw, gh
            
            # 位置提取 normalGeometry 或 100, 100
            nx, ny = 100, 100
            try:
                ng = self.normalGeometry()
                if ng and ng.isValid() and ng.width() > 0:
                    nx, ny = ng.x(), ng.y()
            except Exception:
                pass
            max_w, max_h = self._get_max_allowed_sbc_size()
            return {
                "x": nx,
                "y": ny,
                "width": max(320, min(uw, max_w)),
                "height": max(180, min(uh, max_h))
            }

        elif getattr(self, 'is_hidden_state', False) and getattr(self, 'normal_geometry', None):
            geo = self.normal_geometry
        else:
            geo = self.geometry()

        if not geo or geo.width() < 200 or geo.height() < 100:
            return None

        max_w, max_h = self._get_max_allowed_sbc_size()
        w = max(320, min(geo.width(), max_w))
        h = max(180, min(geo.height(), max_h))

        return {
            "x": geo.x(),
            "y": geo.y(),
            "width": w,
            "height": h
        }

    def _save_sbc_geometry(self):
        """【💾 内存缓存与防抖写盘】拖拽/缩放仅更新内存中的 Geometry 字典并触发防抖写盘"""
        # [CRITICAL] 最大化、全屏、最小化及 2x 临时放大状态下绝对严禁覆盖保存 normal geometry！
        if self.isMaximized() or self.isFullScreen() or self.isMinimized() or getattr(self, "_zoom2x_restore_geometry", None) is not None:
            return
        geo_dict = self._get_effective_normal_geometry()
        if not geo_dict:
            return

        self._memory_geo_dict = geo_dict
        max_w, max_h = self._get_max_allowed_sbc_size()
        if geo_dict["width"] <= max_w and geo_dict["height"] <= max_h:
            SBCIntradayChartDialog._global_sbc_size = (geo_dict["width"], geo_dict["height"])
            self._unmaximized_size = (geo_dict["width"], geo_dict["height"])
        SBCIntradayChartDialog._global_sbc_geo = dict(self._memory_geo_dict)

        # 0 毫秒同步更新内存注册中心元数据
        try:
            SBCWindowMemoryManager.get_instance().update_geometry(self.code, geo_dict)
        except Exception:
            pass

        # 💡 [集中持久化原则] 盘中拖拽/缩放/切周期仅维护内存状态，统一在窗口关闭与退出时集中落盘，消除频繁 I/O
        # if hasattr(self, '_geo_save_timer'):
        #     self._geo_save_timer.start(350)

    def set_period_mode(self, mode: str, reload: bool = True, save: bool = False):
        """【📈 设定并切换 SBC 图表看盘周期】
        
        Args:
            mode: 周期模式 ('1m' | '2d' | '3d' | '5m' | '15m' | '30m' | '60m' | 'day' | 'week' | 'month')
            reload: 是否立即刷新重载走势图 (默认 True)
            save: 是否触发防抖持久化 (默认 False，仅在内存更新，退出时集中落盘)
        """
        if not isinstance(mode, str):
            mode = "1m"
        mode_clean = mode.strip().lower()
        if mode_clean not in VALID_SBC_PERIODS:
            mode_clean = "1m"

        self._current_period_mode = mode_clean
        # 0 毫秒同步更新内存注册中心周期
        try:
            SBCWindowMemoryManager.get_instance().update_period(self.code, mode_clean)
        except Exception:
            pass
        if getattr(self, '_dispatcher_enabled', False) and self.isVisible():
            SBCGlobalDispatcher.get_instance().subscribe(self)

        # 同步更新顶部按钮组的 checked 高亮状态并使当前按钮获得焦点
        if hasattr(self, 'btn_group_period') and self.btn_group_period:
            for btn in self.btn_group_period.buttons():
                btn_mode = (btn.property("period_mode") or "").strip().lower()
                is_match = (btn_mode == mode_clean)
                btn.setChecked(is_match)

        if reload:
            self._last_rendered_fp = None
            if mode_clean in ("1m", "3d", "5d", "10d", "20d") and TDXGlobalCachePool._instance is not None:
                self._render_skeleton_or_cached_frame()
            self.reload_chart()
            self._save_sbc_geometry()

        if save:
            self._save_sbc_geometry()

    def _on_set_default_code(self):
        from PyQt6.QtWidgets import QInputDialog
        from ats.ui.sbc_preferences import get_sbc_default_code, set_sbc_default_code
        code, accepted = QInputDialog.getText(
            self, "设置默认股票代码", "默认股票代码（六位数字）：", text=get_sbc_default_code(),
        )
        if not accepted:
            return
        try:
            set_sbc_default_code(code)
        except (OSError, ValueError) as exc:
            QMessageBox.warning(self, "默认股票代码未保存", str(exc))
            return
        QMessageBox.information(
            self, "默认股票代码已保存",
            f"默认股票代码：{get_sbc_default_code()}\n下次无持仓或可恢复快照时使用此代码。",
        )

    def _do_save_sbc_geometry(self):
        """
        【💾 物理写盘】原子持久化窗口尺寸大小、屏显坐标与看盘周期到 JSON 与 QSettings (支持任意时段实时配置更新)
        """
        if _sbc_startup_layout is not None:
            return
        geo_dict = getattr(self, "_memory_geo_dict", None) or self._get_effective_normal_geometry()
        if not geo_dict or geo_dict.get("width", 0) < 200 or geo_dict.get("height", 0) < 100:
            return

        try:
            cur_period = getattr(self, "_current_period_mode", "1m")

            # 1. 写入 QSettings
            settings = QSettings("pyQuant3", "IntradayWorkbench")
            settings.setValue("sbc_window_geometry", geo_dict)
            settings.setValue("sbc_window_size", {"width": geo_dict["width"], "height": geo_dict["height"]})
            settings.setValue(f"sbc_period_{self.code}", cur_period)
            settings.setValue("sbc_period_latest", cur_period)
            settings.setValue("sbc_auto_eval_enabled", bool(getattr(self, "auto_eval_enabled", True)))

            # 2. 原子写入 JSON 配置文件
            cfg_path = _get_sbc_layout_cfg_path()
            data = {}
            if os.path.exists(cfg_path):
                try:
                    with open(cfg_path, "r", encoding="utf-8") as f:
                        data = json.load(f)
                except Exception:
                    data = {}

            data["sbc_window_geometry"] = geo_dict
            data["sbc_window_size"] = {"width": geo_dict["width"], "height": geo_dict["height"]}
            data["sbc_auto_eval_enabled"] = bool(getattr(self, "auto_eval_enabled", True))
            if "sbc_geometries" not in data:
                data["sbc_geometries"] = {}
            data["sbc_geometries"]["latest"] = geo_dict
            data["sbc_geometries"][self.code] = geo_dict

            if "sbc_period_modes" not in data:
                data["sbc_period_modes"] = {}
            data["sbc_period_modes"]["latest"] = cur_period
            data["sbc_period_modes"][self.code] = cur_period

            # 同步更新 sbc_open_windows 与 sbc_holdings_windows 中当前个股条目的尺寸、坐标与选择的周期
            for win_key in ("sbc_open_windows", "sbc_holdings_windows"):
                if win_key in data and isinstance(data[win_key], list):
                    for item in data[win_key]:
                        if item.get("code") == self.code:
                            item["width"] = geo_dict["width"]
                            item["height"] = geo_dict["height"]
                            item["x"] = geo_dict["x"]
                            item["y"] = geo_dict["y"]
                            item["period_mode"] = cur_period
                            break

            tmp_path = cfg_path + f".tmp_{os.getpid()}"
            with open(tmp_path, "w", encoding="utf-8") as f:
                json.dump(data, f, ensure_ascii=False, indent=2)
            try:
                if os.path.exists(cfg_path):
                    os.replace(tmp_path, cfg_path)
                else:
                    os.rename(tmp_path, cfg_path)
            except Exception:
                shutil.move(tmp_path, cfg_path)

        except Exception as e:
            logger.debug(f"保存 SBC 窗口布局与周期异常: {e}")

    def _restore_sbc_geometry(self):
        """【💾 物理恢复】从内存/JSON/QSettings 还原 SBC 全局统一窗口尺寸、坐标、看盘周期与自动测算状态 (含越界与2/3屏幕规格保护)"""
        try:
            target_w, target_h = 800, 560
            x, y = 100, 100
            has_exact_pos = False
            restored_period = None
            restored_auto_eval = None

            # 0. 优先从类内存变量读取最新尺寸与测算状态 (要求有效尺寸 >= 500x350)
            if SBCIntradayChartDialog._global_sbc_size:
                gw, gh = SBCIntradayChartDialog._global_sbc_size
                if gw >= 200 and gh >= 100:
                    target_w, target_h = gw, gh
            restored_auto_eval = SBCIntradayChartDialog._global_auto_eval

            # 1. 优先读取 JSON 配置文件
            cfg_path = _get_sbc_layout_cfg_path()
            if os.path.exists(cfg_path):
                try:
                    data = _read_sbc_layout_config(cfg_path)

                    if "sbc_auto_eval_enabled" in data:
                        restored_auto_eval = bool(data["sbc_auto_eval_enabled"])

                    # 🛡️ 核心保障：操盘手关闭最后一个SBC或手动调整保存的 sbc_window_size 拥有最高尺寸意志！
                    if "sbc_window_size" in data and isinstance(data["sbc_window_size"], dict):
                        sz = data["sbc_window_size"]
                        sw = int(sz.get("width", target_w))
                        sh = int(sz.get("height", target_h))
                        if sw >= 200 and sh >= 100:
                            target_w, target_h = sw, sh

                    open_item_geo = None
                    if "sbc_open_windows" in data and isinstance(data["sbc_open_windows"], list):
                        for item in data["sbc_open_windows"]:
                            if item.get("code") == self.code:
                                open_item_geo = item
                                break
                    if not open_item_geo and "sbc_holdings_windows" in data and isinstance(data["sbc_holdings_windows"], list):
                        for item in data["sbc_holdings_windows"]:
                            if item.get("code") == self.code:
                                open_item_geo = item
                                break

                    code_geo = data.get("sbc_geometries", {}).get(self.code)
                    latest_geo = data.get("sbc_window_geometry") or data.get("sbc_geometries", {}).get("latest")

                    geo_dict = open_item_geo or code_geo or latest_geo
                    if isinstance(geo_dict, dict):
                        # 仅当 open_item_geo 明确存在且尺寸大于等于 600x450 时才采用其尺寸；
                        # 绝不让 code_geo 历史平铺的微小尺寸 (如 320x292 或 522x436) 覆盖操盘手保存的标准尺寸！
                        if open_item_geo and "width" in open_item_geo and "height" in open_item_geo:
                            ow = int(open_item_geo.get("width", target_w))
                            oh = int(open_item_geo.get("height", target_h))
                            if ow >= 300 and oh >= 200:
                                target_w, target_h = ow, oh

                        if "x" in geo_dict and "y" in geo_dict:
                            x = int(geo_dict.get("x", x))
                            y = int(geo_dict.get("y", y))
                            has_exact_pos = True

                    # 周期读取：优先个股历史周期 -> sbc_open_windows 记录 -> latest 周期
                    if "sbc_period_modes" in data and isinstance(data["sbc_period_modes"], dict):
                        restored_period = data["sbc_period_modes"].get(self.code) or data["sbc_period_modes"].get("latest")
                    if not restored_period and "sbc_open_windows" in data and isinstance(data["sbc_open_windows"], list):
                        for item in data["sbc_open_windows"]:
                            if item.get("code") == self.code:
                                restored_period = item.get("period_mode") or item.get("period")
                                break
                except Exception:
                    pass

            # 2. 回退读取 QSettings
            if target_w == 800 and target_h == 560:
                try:
                    settings = QSettings("pyQuant3", "IntradayWorkbench")
                    if restored_auto_eval is None:
                        val_s = settings.value("sbc_auto_eval_enabled")
                        if val_s is not None:
                            restored_auto_eval = str(val_s).lower() in ("true", "1")
                    sz = settings.value("sbc_window_size")
                    if isinstance(sz, dict):
                        sw = int(sz.get("width", target_w))
                        sh = int(sz.get("height", target_h))
                        if sw >= 300 and sh >= 250:
                            target_w, target_h = sw, sh
                    geo = settings.value("sbc_window_geometry") or settings.value("sbc_geo_latest")
                    if isinstance(geo, dict) and not has_exact_pos:
                        x = int(geo.get("x", x))
                        y = int(geo.get("y", y))
                        has_exact_pos = True
                    if not restored_period:
                        restored_period = settings.value(f"sbc_period_{self.code}") or settings.value("sbc_period_latest")
                except Exception:
                    pass

            if restored_auto_eval is not None:
                self.auto_eval_enabled = bool(restored_auto_eval)
                SBCIntradayChartDialog._global_auto_eval = self.auto_eval_enabled
                self._update_eval_btn_style()

            # 3. 周期模式应用 (构造指定 > 历史恢复 > 默认 '1m')
            target_period = getattr(self, "_initial_period_mode", None) or restored_period or "1m"
            if target_period and str(target_period).lower() in VALID_SBC_PERIODS:
                self.set_period_mode(str(target_period).lower(), reload=False, save=False)

            # 4. 安全性防越界保护：保留持久化的物理尺寸与所在物理屏幕
            target_w = max(320, target_w)
            target_h = max(180, target_h)

            from gui_utils import clamp_window_to_screens
            rx, ry = clamp_window_to_screens(x, y, target_w, target_h)

            # 💡 【核心：目标物理屏幕亲和度保障】
            # 若显式指定了 target_screen (例如 Alt 切换开新窗)，确保新窗口诞生在指定物理屏幕的工作区内
            tgt_scr = getattr(self, "_target_screen", None)
            if tgt_scr is not None:
                try:
                    s_avail = tgt_scr.availableGeometry()
                    if not s_avail.contains(rx + target_w // 2, ry + target_h // 2):
                        rx = max(s_avail.left() + 20, min(s_avail.left() + 60, s_avail.right() - target_w))
                        ry = max(s_avail.top() + 20, min(s_avail.top() + 60, s_avail.bottom() - target_h))
                except Exception:
                    pass

            self.setGeometry(rx, ry, target_w, target_h)
            SBCIntradayChartDialog._global_sbc_size = (target_w, target_h)
        except Exception as e:
            logger.debug(f"还原 SBC 窗口布局坐标异常: {e}")
            self.resize(800, 560)

    def showEvent(self, event):
        """窗口显示事件：将键盘焦点赋予走势图画布，实现免点击全局缩放"""
        super().showEvent(event)
        try:
            if hasattr(self, 'canvas') and self.canvas:
                self.canvas.setFocus()
        except Exception:
            pass

    def rotate_period(self, step: int = 1):
        """环形顺时针/逆时针轮转切换 SBC 周期 (按住 Alt 同步同组所有窗口)"""
        period_list = ["1m", "3d", "5d", "10d", "20d", "5m", "30m", "60m", "day", "2d", "week", "month"]
        curr = getattr(self, "_current_period_mode", "1m").lower()
        if curr in ("2k",):
            curr = "2d"
        elif curr in ("3k",):
            curr = "3d"
        if curr not in period_list:
            curr = "1m"
        idx = period_list.index(curr)
        new_idx = (idx + step) % len(period_list)
        new_mode = period_list[new_idx]

        if is_alt_modifier_active():
            count = sync_all_open_sbc_period(new_mode, trigger_dlg=self)
            if hasattr(self, 'lbl_info') and self.lbl_info:
                self.lbl_info.setText(f"🌐 [同组同步周期] 已将全部 {count} 个已打开 SBC 窗口批量切换至 【{new_mode.upper()}】！")
            return

        self.set_period_mode(new_mode)
        if hasattr(self, 'canvas') and self.canvas:
            self.canvas.setFocus()
        if hasattr(self, 'lbl_info') and self.lbl_info:
            self.lbl_info.setText(f"📈 [周期轮转] 当前: <font color='#38bdf8'><b>【{new_mode.upper()}】</b></font> (A/D 轮转, ←/→ 查价, 1~9 直选, Alt 同步同组, S 日志, Esc 关闭)")
            self.lbl_info.setToolTip(f"📈 [周期轮转] 当前周期: 【{new_mode.upper()}】\n快捷键: A/D 轮转周期 (按住 Alt 同步同组), ←/→ 移动查价, 1~9 直选, S 开关日志, F 联动, Esc 退出光标/关闭")

    def switch_period_by_index(self, index: int):
        """通过数字键 1~9 直接切换到指定序号的周期 (按住 Alt 同步同组所有窗口)"""
        period_list = ["1m", "3d", "5d", "10d", "5m", "30m", "60m", "day", "2d", "week", "month"]
        if 0 <= index < len(period_list):
            new_mode = period_list[index]
            if is_alt_modifier_active():
                count = sync_all_open_sbc_period(new_mode, trigger_dlg=self)
                if hasattr(self, 'lbl_info') and self.lbl_info:
                    self.lbl_info.setText(f"🌐 [同组同步周期] 已将全部 {count} 个已打开 SBC 窗口批量切换至 【{new_mode.upper()}】！")
                return
            self.set_period_mode(new_mode)
            if hasattr(self, 'canvas') and self.canvas:
                self.canvas.setFocus()
            if hasattr(self, 'lbl_info') and self.lbl_info:
                self.lbl_info.setText(f"📈 [周期直选] 当前: <font color='#38bdf8'><b>【{new_mode.upper()}】</b></font> (A/D 轮转, ←/→ 查价, 1~9 直选, Alt 同步同组, S 日志, Esc 关闭)")
                self.lbl_info.setToolTip(f"📈 [周期直选] 当前周期: 【{new_mode.upper()}】\n快捷键: A/D 轮转周期 (按住 Alt 同步同组), ←/→ 移动查价, 1~9 直选, S 开关日志, F 联动, Esc 退出光标/关闭")

    def _toggle_stay_on_top(self):
        """切换 SBC 窗口置顶状态 (无缝 0 闪烁 0 重新刷新)"""
        self._is_stay_on_top = not getattr(self, '_is_stay_on_top', False)
        self.stays_on_top = self._is_stay_on_top
        if self.stays_on_top and hasattr(self, "_magnetic_dock") and self._magnetic_dock:
            self._magnetic_dock.on_stays_on_top_changed(True)
        set_seamless_stay_on_top(self, self._is_stay_on_top)
        if hasattr(self, 'lbl_info') and self.lbl_info:
            txt = "开启" if self._is_stay_on_top else "关闭"
            top_color = "#00ff88" if self._is_stay_on_top else "#888899"
            self.lbl_info.setText(f"📌 [窗口置顶: <font color='{top_color}'><b>{txt}</b></font>] 标的: <font color='#38bdf8'><b>【{self.code}】</b></font> (快捷键: T 置顶/取消)")
            self.lbl_info.setToolTip(f"📌 [窗口置顶: {txt}] 当前标的: 【{self.code}】\n快捷键: T 键可随时开启或关闭置顶")

    def _update_zoom_2x_btn_style(self):
        """刷新 2x 放大切换按钮样式"""
        btn = getattr(self, "btn_zoom_2x", None)
        if btn is None:
            return
        is_zoomed = getattr(self, "_zoom2x_restore_geometry", None) is not None
        if is_zoomed:
            btn.setText("🔍 1x还原")
            btn.setStyleSheet(
                "QPushButton { background-color: #1e3a2f; color: #00ff88; font-weight: bold; "
                "border: 1px solid #00ff88; border-radius: 3px; padding: 2px 7px; font-size: 8.5pt; } "
                "QPushButton:hover { color: #ffffff; border: 1px solid #38bdf8; }"
            )
        else:
            btn.setText("🔍 2x")
            btn.setStyleSheet(
                "QPushButton { background-color: #1e2638; color: #cbd5e1; font-weight: bold; "
                "border: 1px solid #3b82f6; border-radius: 3px; padding: 2px 7px; font-size: 8.5pt; } "
                "QPushButton:hover { color: #ffffff; border: 1px solid #00ff88; }"
            )

    def _toggle_window_zoom_2x(self):
        """🔍 [快捷键 X] 将当前 SBC 窗口放大两倍居中查看，再次点击或按 X 还原原有位置与大小"""
        restore_geo = getattr(self, "_zoom2x_restore_geometry", None)
        if restore_geo is not None:
            self._zoom2x_restore_geometry = None
            self._is_programmatic_move = True
            try:
                if self.isMaximized() or self.isFullScreen():
                    self.showNormal()
                self.setGeometry(restore_geo)
            finally:
                self._is_programmatic_move = False
            self._update_zoom_2x_btn_style()
            if hasattr(self, 'lbl_info') and self.lbl_info:
                self.lbl_info.setText(
                    f"🔍 [窗口还原] 已恢复 <font color='#38bdf8'><b>【{self.code}】</b></font> 原有大小 ({restore_geo.width()}×{restore_geo.height()}) (快捷键: X 再次放大)"
                )
            return

        if self.isMaximized() or self.isFullScreen():
            self.showNormal()

        cur_geo = QRect(self.geometry())
        self._zoom2x_restore_geometry = cur_geo

        screen = self.screen() or QApplication.screenAt(cur_geo.center()) or QApplication.primaryScreen()
        avail = screen.availableGeometry() if screen else QRect(0, 0, 1920, 1080)

        target_w = min(avail.width(), max(320, cur_geo.width() * 2))
        target_h = min(avail.height(), max(180, cur_geo.height() * 2))
        cx, cy = cur_geo.center().x(), cur_geo.center().y()
        target_x = max(avail.left(), min(cx - target_w // 2, avail.right() - target_w + 1))
        target_y = max(avail.top(), min(cy - target_h // 2, avail.bottom() - target_h + 1))

        self._is_programmatic_move = True
        try:
            self.setGeometry(QRect(target_x, target_y, target_w, target_h))
            self.raise_()
            self.activateWindow()
        finally:
            self._is_programmatic_move = False

        self._update_zoom_2x_btn_style()
        if hasattr(self, 'lbl_info') and self.lbl_info:
            self.lbl_info.setText(
                f"🔍 [2倍放大] <font color='#00ff88'><b>【{self.code}】</b></font> 已放大至 {target_w}×{target_h}，再次按 <font color='#ffd700'><b>X</b></font> 或点击还原"
            )

    def keyPressEvent(self, event):
        """⚡ 窗口级快捷键：支持 T 置顶切换、R 测算、F 联动、方向键/Tab 轮转、1~9 直选、0 重置、Esc 关闭"""
        key = event.key()
        modifiers = event.modifiers()
        if key == Qt.Key.Key_T and not (modifiers & (Qt.KeyboardModifier.ControlModifier | Qt.KeyboardModifier.AltModifier)):
            from ats.ui.styles import is_editing_text
            if not is_editing_text(self):
                self._toggle_stay_on_top()
                event.accept()
                return
        elif key == Qt.Key.Key_R:
            self._on_eval_r_clicked()
            event.accept()
            return
        elif key == Qt.Key.Key_F and not (modifiers & (Qt.KeyboardModifier.ControlModifier | Qt.KeyboardModifier.AltModifier)):
            from ats.ui.styles import is_editing_text
            if not is_editing_text(self):
                if getattr(self, "anchor_edge", None) and hasattr(self, "_magnetic_dock") and self._magnetic_dock:
                    if self._magnetic_dock.handle_key_press(event):
                        return
                self._trigger_linkage()
                event.accept()
                return
        elif key in (Qt.Key.Key_S, Qt.Key.Key_L) and not (modifiers & (Qt.KeyboardModifier.ControlModifier | Qt.KeyboardModifier.AltModifier)):
            from ats.ui.styles import is_editing_text
            if not is_editing_text(self):
                self._toggle_log_panel()
                event.accept()
                return
        elif key == Qt.Key.Key_A and not (modifiers & Qt.KeyboardModifier.ControlModifier):
            from ats.ui.styles import is_editing_text
            if not is_editing_text(self):
                self.rotate_period(-1)
                event.accept()
                return
        elif key == Qt.Key.Key_D and not (modifiers & Qt.KeyboardModifier.ControlModifier):
            from ats.ui.styles import is_editing_text
            if not is_editing_text(self):
                self.rotate_period(1)
                event.accept()
                return
        elif key == Qt.Key.Key_V and not (modifiers & (Qt.KeyboardModifier.ControlModifier | Qt.KeyboardModifier.AltModifier)):
            from ats.ui.styles import is_editing_text
            if not is_editing_text(self):
                self._on_vol_toggle_clicked()
                event.accept()
                return
        elif key == Qt.Key.Key_I and not (modifiers & (Qt.KeyboardModifier.ControlModifier | Qt.KeyboardModifier.AltModifier)):
            from ats.ui.styles import is_editing_text
            if not is_editing_text(self):
                self._on_toggle_hud_clicked()
                event.accept()
                return
        elif key == Qt.Key.Key_W and not (modifiers & Qt.KeyboardModifier.ControlModifier):
            from ats.ui.styles import is_editing_text
            if not is_editing_text(self):
                self._on_tdx_align_clicked(force_alt=is_alt_modifier_active(event))
                event.accept()
                return
        elif key == Qt.Key.Key_G and not (modifiers & (Qt.KeyboardModifier.ControlModifier | Qt.KeyboardModifier.AltModifier)):
            from ats.ui.styles import is_editing_text
            if not is_editing_text(self):
                if hasattr(self, 'canvas') and self.canvas:
                    self.canvas.show_gap_channels = not getattr(self.canvas, 'show_gap_channels', True)
                    self.canvas.update()
                event.accept()
                return
        elif key == Qt.Key.Key_Q:
            if getattr(self, "anchor_edge", None) and hasattr(self, "_magnetic_dock") and self._magnetic_dock:
                if self._magnetic_dock.handle_key_press(event):
                    return
            self._on_rearrange_windows_clicked()
            event.accept()
            return
        elif key == Qt.Key.Key_X:
            from ats.ui.styles import is_editing_text
            if not is_editing_text(self):
                if is_alt_modifier_active(event):
                    self._ack_all_sbc_attention_banners()
                    event.accept()
                    return
                elif hasattr(self, "sbc_attention_banner") and self.sbc_attention_banner.isVisible():
                    self._ack_sbc_attention_banner()
                    event.accept()
                    return
                else:
                    self._toggle_window_zoom_2x()
                    event.accept()
                    return
        elif key == Qt.Key.Key_Up:
            is_alt = is_alt_modifier_active(event)
            if is_alt:
                sync_all_open_sbc_zoom(in_=True, trigger_dlg=self)
            elif hasattr(self, 'canvas') and self.canvas:
                self.canvas.zoom_in()
            event.accept()
            return
        elif key == Qt.Key.Key_Down:
            is_alt = is_alt_modifier_active(event)
            if is_alt:
                sync_all_open_sbc_zoom(in_=False, trigger_dlg=self)
            elif hasattr(self, 'canvas') and self.canvas:
                self.canvas.zoom_out()
            event.accept()
            return
        elif key == Qt.Key.Key_Left:
            if hasattr(self, 'canvas') and self.canvas:
                self.canvas.move_crosshair(-1)
            event.accept()
            return
        elif key == Qt.Key.Key_Right:
            if hasattr(self, 'canvas') and self.canvas:
                self.canvas.move_crosshair(1)
            event.accept()
            return
        elif key in (Qt.Key.Key_PageUp, Qt.Key.Key_Backtab):
            self.rotate_period(-1)
            event.accept()
            return
        elif key in (Qt.Key.Key_PageDown, Qt.Key.Key_Tab):
            self.rotate_period(1)
            event.accept()
            return
        elif Qt.Key.Key_1 <= key <= Qt.Key.Key_9:
            idx = key - Qt.Key.Key_1
            self.switch_period_by_index(idx)
            event.accept()
            return
        elif key == Qt.Key.Key_0:
            if hasattr(self, 'canvas') and self.canvas:
                self.canvas.reset_view()
            event.accept()
            return
        elif key == Qt.Key.Key_C and (modifiers & Qt.KeyboardModifier.ControlModifier):
            from ats.ui.styles import is_editing_text
            if not is_editing_text(self):
                # 🛡️ 焦点在图表或普通控件时消费 Ctrl+C，绝不冒泡到外部控制台引发 SIGINT 中断误关！
                event.accept()
                return
        elif key == Qt.Key.Key_Escape and not (modifiers & Qt.KeyboardModifier.AltModifier):
            # 🎯 优先退出十字查价线锁定状态 (对齐通达信手感，不误关窗口)
            if hasattr(self, 'canvas') and self.canvas and getattr(self.canvas, '_crosshair_active', False):
                self.canvas._crosshair_active = False
                self.canvas.update()
                event.accept()
                return
            # 🛡️ 鼠标双击/右键点击防护锁定：若处于时间保护锁内或按键仍按下，坚决拦截误关
            now = time.time()
            lock_until = getattr(self, '_esc_mouse_lock_until', 0.0)
            if hasattr(self, 'canvas') and self.canvas:
                lock_until = max(lock_until, getattr(self.canvas, '_esc_mouse_lock_until', 0.0))
            if (now < lock_until) or (QApplication.mouseButtons() != Qt.MouseButton.NoButton):
                logger.info("🛡️ [SBC防误关] 检测到鼠标双击/右键派生 Esc 信号，已安全拦截并阻断关窗！")
                event.accept()
                return
            # 💡 ats_sbc_close 开关控制：默认开启(True)，按 Esc 直接关闭窗口；关闭时维持原样(仅清除画布高亮与复位)
            if _is_ats_sbc_close_enabled():
                self.close()
                event.accept()
                return
            if hasattr(self, 'canvas') and self.canvas:
                if hasattr(self.canvas, 'selected_trade_id') and self.canvas.selected_trade_id is not None:
                    self.canvas.selected_trade_id = None
                    self.canvas.update()
            event.accept()
            return
        # 💡 [NEW] 快捷键全部退出并持久化：Ctrl+Shift+Q 或 Alt+Escape
        if (key == Qt.Key.Key_Q and (modifiers & Qt.KeyboardModifier.ControlModifier) and (modifiers & Qt.KeyboardModifier.ShiftModifier)) or \
           (key == Qt.Key.Key_Escape and (modifiers & Qt.KeyboardModifier.AltModifier)):
            if self.is_ats_sbc_mode():
                logger.info("🛑 [SBC快捷键] ATS模式触发 Alt+全部关闭，批量关闭所有已打开的 SBC 走势窗口并持久化！")
                self._exit_and_save_all()
            else:
                self._exit_and_save_all()
            event.accept()
            return
        super().keyPressEvent(event)

    def is_ats_sbc_mode(self) -> bool:
        """
        【🛡️ ATS 看板模式判定】判断当前 SBC 窗口是否由 ATS 打开 (非独立 --sbc-holdings 启动器模式)
        - 只有当环境变量显式声明为 SBC_IS_HOLDINGS_LAUNCHER == "1" 且窗口无 ATS 属主时，才属于 --sbc-holdings 模式；
        - 所有通过 ATS 打开的 SBC 走势窗口，一律认定为 ATS 模式；
        - ATS 模式下操盘手按住 Alt 点击关闭或按 Alt+X 快捷键时，严格忽略全部退出功能，仅关闭当前窗口。
        """
        # 若带有父级 ATS 工作台，则 100% 属于 ATS 模式
        if getattr(self, 'main_workbench', None) is not None:
            return True
        # 若环境变量未声明为独立持仓启动器模式，则 100% 属于 ATS 模式
        if os.environ.get("SBC_IS_HOLDINGS_LAUNCHER") != "1":
            return True
        # 若实例显式标记了 _is_ats_mode 为 True
        if getattr(self, '_is_ats_mode', False):
            return True
        return False

    def _exit_and_save_all(self):
        """【🛑 全部退出并持久化】持久化保存所有已打开的盯盘窗口并安全退出"""
        if self.is_ats_sbc_mode():
            logger.info("🛑 [SBC退出] 当前处于 ATS 模式，批量关闭所有已打开的 SBC 窗口并持久化，保留 ATS 主程序。")
            close_all_open_sbc_dialogs(exclude=None)
            return
        try:
            from run_sbc import quit_and_save_all_sbc_windows
            quit_and_save_all_sbc_windows()
        except Exception as e:
            logger.warning(f"一键退出持久化异常: {e}")
            app = QApplication.instance()
            if app:
                app.quit()

    def _on_shortcut_e_activated(self):
        """E 切换当前窗口的自动策略，编辑文字时不触发。"""
        from ats.ui.styles import is_editing_text
        if not is_editing_text(self):
            self._toggle_auto_strategy()

    def _on_shortcut_f_activated(self):
        """窗口级 F 入口与贴边窗口使用同一整理逻辑。"""
        from ats.ui.styles import is_editing_text
        if not is_editing_text(self):
            dock = getattr(self, "_magnetic_dock", None)
            if dock is not None and dock.is_eligible_for_group():
                dock.manager.arrange_group_for_adapter(dock)
            else:
                self._trigger_linkage()

    def _on_shortcut_s_activated(self):
        """📋 窗口级 S 快捷键触发槽函数：在非文本编辑状态下切换日志面板展开/收起"""
        from ats.ui.styles import is_editing_text
        if not is_editing_text(self):
            self._toggle_log_panel()

    def _on_shortcut_l_activated(self):
        """📋 窗口级 L 快捷键兼容别名"""
        self._on_shortcut_s_activated()

    def _on_shortcut_a_activated(self):
        """📈 窗口级 A 快捷键触发槽函数：在非文本编辑状态下切换到上一个周期"""
        from ats.ui.styles import is_editing_text
        if not is_editing_text(self):
            self.rotate_period(-1)

    def _on_shortcut_d_activated(self):
        """📈 窗口级 D 快捷键触发槽函数：在非文本编辑状态下切换到下一个周期"""
        from ats.ui.styles import is_editing_text
        if not is_editing_text(self):
            self.rotate_period(1)

    def _on_shortcut_v_activated(self):
        """📊 窗口级 V 快捷键触发槽函数：在非文本编辑状态下切换分时图成交量模式"""
        from ats.ui.styles import is_editing_text
        if not is_editing_text(self):
            self._on_vol_toggle_clicked()

    def _on_shortcut_c_activated(self):
        """C只切换竞价叠图，使用已加载轨迹，不触发网络或磁盘操作 (支持 Alt+C 联动切换全部窗口)。"""
        from ats.ui.styles import is_editing_text
        if not is_editing_text(self) and getattr(self, "canvas", None) is not None:
            if is_alt_modifier_active():
                target_state = not getattr(self.canvas, "show_auction_chart", True)
                self.set_all_sbc_auction_visible(target_state)
            else:
                self.canvas.show_auction_chart = not getattr(self.canvas, "show_auction_chart", True)
                if getattr(self.canvas, 'btn_close_auction', None):
                    self.canvas.btn_close_auction.setVisible(self.canvas.show_auction_chart and bool(getattr(self.canvas, "auction_samples", [])))
                self.canvas.update()
                if self.canvas.show_auction_chart and not getattr(self.canvas, "auction_samples", []):
                    self.lbl_info.setText("暂无当日已采集的集合竞价轨迹；C键关闭竞价图")

    def _on_vol_toggle_clicked(self):
        """点击工具栏成交量按钮：在 正常(开) -> 折叠(关) -> 放大 之间循环切换 (按住 Alt 点击联动所有窗口)"""
        if hasattr(self, 'canvas') and self.canvas:
            is_alt = is_alt_modifier_active()
            modes = ["normal", "collapsed", "expanded"]
            cur_mode = getattr(self.canvas, "_vol_mode", "normal")
            cur_idx = modes.index(cur_mode) if cur_mode in modes else 0
            next_mode = modes[(cur_idx + 1) % len(modes)]
            if is_alt:
                sync_all_open_sbc_vol_mode(next_mode, trigger_dlg=self)
            else:
                self.canvas.cycle_vol_mode()
                self._update_vol_btn_style()

    def _on_channel_overlay_toggled(self, enabled: bool):
        """切换分时/多日分时上的日线支撑与通道叠加 (按住 Alt 点击联动所有窗口)。"""
        is_alt = is_alt_modifier_active()
        if is_alt:
            sync_all_open_sbc_channel_overlay(enabled, trigger_dlg=self)
        else:
            self._channel_overlay_enabled = bool(enabled)
            if hasattr(self, "canvas") and self.canvas:
                self.canvas.channel_overlay_enabled = self._channel_overlay_enabled
                self.canvas.update()
            try:
                QSettings("pyQuant3", "IntradayWorkbench").setValue(
                    "sbc_channel_overlay_enabled", self._channel_overlay_enabled
                )
            except Exception:
                pass
            self._update_channel_overlay_btn_style()
            if self._channel_overlay_enabled and getattr(self, "_current_period_mode", "1m") in ("1m", "3d", "5d", "10d", "20d"):
                self.reload_chart()
            self._save_sbc_geometry()

    def _on_boll_toggle_clicked(self):
        is_alt = is_alt_modifier_active()
        canvas = getattr(self, "canvas", None)
        new_state = not getattr(canvas, "show_boll", True) if canvas else True
        if is_alt:
            sync_all_open_sbc_boll(new_state, trigger_dlg=self)
        else:
            if canvas:
                canvas.toggle_boll()
            self._update_boll_btn_style()

    def _on_theme_toggle_clicked(self):
        is_alt = is_alt_modifier_active()
        modes = ["pitch_dark", "deep_navy", "pro_charcoal"]
        canvas = getattr(self, "canvas", None)
        cur_mode = getattr(canvas, "theme_mode", "pitch_dark") if canvas else "pitch_dark"
        cur_idx = modes.index(cur_mode) if cur_mode in modes else 0
        next_mode = modes[(cur_idx + 1) % len(modes)]
        if is_alt:
            sync_all_open_sbc_theme(next_mode, trigger_dlg=self)
        else:
            if canvas:
                canvas.set_theme(next_mode)
            self._update_theme_btn_style()

    def _update_boll_btn_style(self):
        button = getattr(self, "btn_boll_toggle", None)
        if button is None:
            return
        canvas = getattr(self, "canvas", None)
        from ats.ui.sbc_preferences import get_sbc_show_boll
        enabled = bool(getattr(canvas, "show_boll", get_sbc_show_boll())) if canvas else get_sbc_show_boll()
        button.setText("📈布林:开" if enabled else "📈布林:关")
        if enabled:
            button.setStyleSheet(
                "QPushButton { background-color: #1a2e22; color: #00ff88; font-weight: bold; "
                "border: 1px solid #00ff88; border-radius: 3px; padding: 2px 5px; font-size: 8.5pt; }"
                "QPushButton:hover { color: #ffffff; border: 1px solid #38bdf8; }"
            )
            button.setToolTip("快捷键: B 键 (当前: 【已开启】)\n• 单击: 开关当前窗口 BOLL\n• 按住 Alt 点击: 联动开关所有打开窗口的 BOLL\n• 包含 MID中轨、UB上轨、LB下轨\n• 状态已持久化保存")
        else:
            button.setStyleSheet(
                "QPushButton { background-color: #1e1e28; color: #888899; font-weight: normal; "
                "border: 1px solid #333344; border-radius: 3px; padding: 2px 5px; font-size: 8.5pt; }"
                "QPushButton:hover { color: #ffffff; border: 1px solid #38bdf8; }"
            )
            button.setToolTip("快捷键: B 键 (当前: 【已关闭】)\n• 点击可重新打开 K 线标准 BOLL 布林带\n• 状态已持久化保存")

    def _get_current_tdx_align_config(self) -> Dict[str, Any]:
        canvas = getattr(self, "canvas", None)
        if canvas is not None and hasattr(canvas, "get_tdx_align_config"):
            return canvas.get_tdx_align_config()
        from ats.ui.sbc_preferences import get_sbc_tdx_align_config
        return get_sbc_tdx_align_config()

    def _update_tdx_align_btn_style(self):
        button = getattr(self, "btn_tdx_align", None)
        if button is None:
            return
        cfg = self._get_current_tdx_align_config()
        enabled = bool(cfg["enabled"])
        active_lines = [k for k in TDX_ALIGN_LINE_KEYS if cfg["lines"].get(k, True)]
        trend_str = "开" if cfg["show_trend"] else "关"
        button.setText("📐VWAP:开" if enabled else "📐VWAP:关")
        if enabled:
            button.setStyleSheet(
                "QToolButton { background-color: #1a2e22; color: #00ff88; font-weight: bold; "
                "border: 1px solid #00ff88; border-radius: 3px; padding: 2px 14px 2px 5px; font-size: 8.5pt; }"
                "QToolButton:hover { color: #ffffff; border: 1px solid #38bdf8; }"
                "QToolButton::menu-button { border-left: 1px solid #00ff88; width: 12px; }"
            )
            lines_desc = " / ".join(active_lines) if active_lines else "无"
            button.setToolTip(
                f"快捷键: W 键 (多日VWAP / 对齐TDX: 【已开启】)\n"
                f"• 已显示 ({len(active_lines)}条): {lines_desc}\n"
                f"• 趋势线: {trend_str}\n"
                f"• 单击或点图内面板 [×]: 开关总显示 | 点右侧箭头: 勾选单条线与趋势线\n"
                f"• 按住 Alt 点击/操作: 同步所有已打开窗口"
            )
        else:
            button.setStyleSheet(
                "QToolButton { background-color: #1e1e28; color: #888899; font-weight: normal; "
                "border: 1px solid #333344; border-radius: 3px; padding: 2px 14px 2px 5px; font-size: 8.5pt; }"
                "QToolButton:hover { color: #ffffff; border: 1px solid #38bdf8; }"
                "QToolButton::menu-button { border-left: 1px solid #333344; width: 12px; }"
            )
            button.setToolTip(
                "快捷键: W 键 (多日VWAP / 对齐TDX: 【已关闭】)\n"
                "• 单击、按 W 或点图内 [VWAP 关 · 点开] 开启 H/3V/5V/10V/20V 对齐\n"
                "• 点右侧箭头: 勾选需要显示的线条与趋势线\n"
                "• 按住 Alt 点击/操作: 同步所有已打开窗口"
            )

    def _populate_tdx_align_menu(self):
        menu = getattr(self, "_tdx_align_menu", None)
        if menu is None:
            return
        menu.clear()
        cfg = self._get_current_tdx_align_config()

        act_master = menu.addAction("启用对齐TDX (W 键)")
        act_master.setCheckable(True)
        act_master.setChecked(bool(cfg["enabled"]))
        act_master.triggered.connect(lambda _checked=False: self._on_tdx_align_clicked())

        menu.addSeparator()
        _line_color_names = {"H": "红", "3V": "紫", "5V": "白", "10V": "黄", "20V": "绿"}
        for key in TDX_ALIGN_LINE_KEYS:
            act = menu.addAction(f"{TDX_ALIGN_LABELS[key]} · {_line_color_names.get(key, '')}")
            act.setCheckable(True)
            act.setChecked(bool(cfg["lines"].get(key, True)))
            act.triggered.connect(lambda checked=False, lk=key: self._on_tdx_align_line_toggled(lk, checked))

        menu.addSeparator()
        act_trend = menu.addAction("趋势线 (曲线与斜率延展)")
        act_trend.setCheckable(True)
        act_trend.setChecked(bool(cfg["show_trend"]))
        act_trend.triggered.connect(lambda checked=False: self._on_tdx_align_trend_toggled(checked))

        menu.addSeparator()
        act_all = menu.addAction("全选所有线")
        act_all.triggered.connect(lambda _checked=False: self._apply_tdx_align_preset({k: True for k in TDX_ALIGN_LINE_KEYS}))
        act_short = menu.addAction("仅留 H+3V+5V")
        act_short.triggered.connect(lambda _checked=False: self._apply_tdx_align_preset({k: (k in ("H", "3V", "5V")) for k in TDX_ALIGN_LINE_KEYS}))

    def _on_tdx_align_clicked(self, force_alt: bool = False):
        cfg = self._get_current_tdx_align_config()
        cfg["enabled"] = not cfg["enabled"]
        if force_alt or is_alt_modifier_active():
            sync_all_open_sbc_tdx_align(cfg, trigger_dlg=self)
        elif hasattr(self, "canvas") and self.canvas:
            self.canvas.apply_tdx_align_config(cfg, persist=True)
        self._update_tdx_align_btn_style()

    def _on_tdx_align_line_toggled(self, key: str, checked: Optional[bool] = None):
        if key not in TDX_ALIGN_LINE_KEYS:
            return
        cfg = self._get_current_tdx_align_config()
        cfg["lines"][key] = (not cfg["lines"].get(key, True)) if checked is None else bool(checked)
        if is_alt_modifier_active():
            sync_all_open_sbc_tdx_align(cfg, trigger_dlg=self)
        elif hasattr(self, "canvas") and self.canvas:
            self.canvas.apply_tdx_align_config(cfg, persist=True)
        self._update_tdx_align_btn_style()

    def _on_tdx_align_trend_toggled(self, checked: Optional[bool] = None):
        cfg = self._get_current_tdx_align_config()
        cfg["show_trend"] = (not cfg["show_trend"]) if checked is None else bool(checked)
        if is_alt_modifier_active():
            sync_all_open_sbc_tdx_align(cfg, trigger_dlg=self)
        elif hasattr(self, "canvas") and self.canvas:
            self.canvas.apply_tdx_align_config(cfg, persist=True)
        self._update_tdx_align_btn_style()

    def _apply_tdx_align_preset(self, lines: Dict[str, bool]):
        cfg = self._get_current_tdx_align_config()
        cfg["enabled"] = True
        cfg["lines"] = {k: bool(lines.get(k, False)) for k in TDX_ALIGN_LINE_KEYS}
        if is_alt_modifier_active():
            sync_all_open_sbc_tdx_align(cfg, trigger_dlg=self)
        elif hasattr(self, "canvas") and self.canvas:
            self.canvas.apply_tdx_align_config(cfg, persist=True)
        self._update_tdx_align_btn_style()

    def _update_theme_btn_style(self):
        button = getattr(self, "btn_theme_toggle", None)
        if button is None:
            return
        canvas = getattr(self, "canvas", None)
        from ats.ui.sbc_preferences import get_sbc_theme_mode
        mode = getattr(canvas, "theme_mode", get_sbc_theme_mode()) if canvas else get_sbc_theme_mode()
        theme_names = {"pitch_dark": "极黑", "deep_navy": "深蓝", "pro_charcoal": "炭灰"}
        name_short = theme_names.get(mode, "极黑")
        button.setText(f"🎨 {name_short}")
        theme_tips = {
            "pitch_dark": "暗夜极黑 (OLED高反差，深邃黑底，指标如霓虹)",
            "deep_navy": "深海邃蓝 (Bloomberg/TradingView经典深蓝，温润护眼)",
            "pro_charcoal": "雅致炭灰 (通达信高级中性灰，色彩真实无偏色)",
        }
        button.setStyleSheet(
            "QPushButton { background-color: #1a233a; color: #38bdf8; font-weight: bold; "
            "border: 1px solid #38bdf8; border-radius: 3px; padding: 2px 5px; font-size: 8.5pt; }"
            "QPushButton:hover { color: #ffffff; border: 1px solid #00ff88; }"
        )
        button.setToolTip(f"快捷键: T 键 / 右键菜单 (当前: {theme_tips.get(mode, '暗夜极黑')})\n• 单击: 循环切换当前窗口主题色\n• 按住 Alt 点击: 联动切换所有已打开窗口的主题色\n• 状态已持久化保存")

    def _update_channel_overlay_btn_style(self):
        button = getattr(self, "btn_channel_overlay", None)
        if button is None:
            return
        enabled = bool(getattr(self, "_channel_overlay_enabled", True))
        button.setText("📐线:开" if enabled else "📐线:关")
        if enabled:
            button.setStyleSheet(
                "QPushButton { background-color: #1a2e22; color: #00ff88; font-weight: bold; "
                "border: 1px solid #00ff88; border-radius: 3px; padding: 2px 5px; font-size: 8.5pt; }"
                "QPushButton:hover { color: #ffffff; border: 1px solid #38bdf8; }"
            )
            button.setToolTip("日线支撑线与通道线叠加\n• 单击: 开关当前窗口通道叠加\n• 按住 Alt 点击: 联动开关所有已打开窗口的通道叠加")
        else:
            button.setStyleSheet(
                "QPushButton { background-color: #1e1e28; color: #888899; font-weight: normal; "
                "border: 1px solid #333344; border-radius: 3px; padding: 2px 5px; font-size: 8.5pt; }"
                "QPushButton:hover { color: #ffffff; border: 1px solid #38bdf8; }"
            )
            button.setToolTip("分时/多日分时已关闭日线支撑线与通道线叠加")

    def _update_vol_btn_style(self):
        """根据当前 canvas._vol_mode 刷新按钮文字与样式"""
        if not hasattr(self, 'btn_vol_toggle') or not self.btn_vol_toggle:
            return
        mode = getattr(self.canvas, '_vol_mode', 'normal') if hasattr(self, 'canvas') else 'normal'
        if mode == "collapsed":
            self.btn_vol_toggle.setText("📊 量:折叠")
            self.btn_vol_toggle.setStyleSheet("""
                QPushButton {
                    background-color: #1e1e28; color: #888899; font-weight: normal;
                    border: 1px solid #333344; border-radius: 3px; padding: 2px 5px; font-size: 8.5pt;
                }
                QPushButton:hover { color: #ffffff; border: 1px solid #38bdf8; }
            """)
            self.btn_vol_toggle.setToolTip("快捷键: V 键 (当前: 成交量副图【已折叠】)\n• 点击按钮或按键盘 V 键展开成交量副图")
        elif mode == "expanded":
            self.btn_vol_toggle.setText("📊 量:放大")
            self.btn_vol_toggle.setStyleSheet("""
                QPushButton {
                    background-color: #2a2035; color: #d946ef; font-weight: bold;
                    border: 1px solid #d946ef; border-radius: 3px; padding: 2px 5px; font-size: 8.5pt;
                }
                QPushButton:hover { color: #ffffff; border: 1px solid #ec4899; }
            """)
            self.btn_vol_toggle.setToolTip("快捷键: V 键 (当前: 成交量副图【已放大】)\n• 点击按钮或按键盘 V 键/副图双击还原正常大小")
        else:  # normal
            self.btn_vol_toggle.setText("📊 量:开")
            self.btn_vol_toggle.setStyleSheet("""
                QPushButton {
                    background-color: #1a2e22; color: #00ff88; font-weight: bold;
                    border: 1px solid #00ff88; border-radius: 3px; padding: 2px 5px; font-size: 8.5pt;
                }
                QPushButton:hover { color: #ffffff; border: 1px solid #38bdf8; }
            """)
            self.btn_vol_toggle.setToolTip("快捷键: V 键 (当前: 成交量副图【正常开启】)\n• 点击按钮或按键盘 V 键可折叠副图，双击副图可快速放大")

    def _is_combobox_popup_active(self) -> bool:
        """检查是否有下拉框当前处于展开列表状态（展开时优先下拉框上下选择）"""
        try:
            if hasattr(self, 'combo_switch_code') and self.combo_switch_code:
                v = self.combo_switch_code.view()
                if v and v.isVisible():
                    return True
        except Exception:
            pass
        return False

    def _on_shortcut_up_activated(self):
        """🔍 窗口级 Up 快捷键：全局放大走势图（对齐通达信手感，防编辑误触）"""
        from ats.ui.styles import is_editing_text
        if not is_editing_text(self) and not self._is_combobox_popup_active():
            if hasattr(self, 'canvas') and self.canvas:
                self.canvas.zoom_in()

    def _on_shortcut_down_activated(self):
        """🔍 窗口级 Down 快捷键：全局缩小走势图（对齐通达信手感，防编辑误触）"""
        from ats.ui.styles import is_editing_text
        if not is_editing_text(self) and not self._is_combobox_popup_active():
            if hasattr(self, 'canvas') and self.canvas:
                self.canvas.zoom_out()

    def eventFilter(self, watched, event):
        """【🎯 全局按键与事件过滤】解决子控件捕获焦点问题，免点击走势图缩放与左右键查价，彻底屏蔽鼠标双击/右键派生的 Esc 误关"""
        e_type = event.type()
        if e_type == QEvent.Type.KeyPress:
            k = event.key()
            if k in (Qt.Key.Key_Up, Qt.Key.Key_Down):
                from ats.ui.styles import is_editing_text
                if not is_editing_text(self) and not self._is_combobox_popup_active():
                    is_alt = is_alt_modifier_active(event)
                    if k == Qt.Key.Key_Up:
                        if is_alt:
                            sync_all_open_sbc_zoom(in_=True, trigger_dlg=self)
                        elif hasattr(self, 'canvas') and self.canvas:
                            self.canvas.zoom_in()
                    else:
                        if is_alt:
                            sync_all_open_sbc_zoom(in_=False, trigger_dlg=self)
                        elif hasattr(self, 'canvas') and self.canvas:
                            self.canvas.zoom_out()
                    return True
            elif k in (Qt.Key.Key_Left, Qt.Key.Key_Right):
                from ats.ui.styles import is_editing_text
                if not is_editing_text(self) and not self._is_combobox_popup_active():
                    if hasattr(self, 'canvas') and self.canvas:
                        step = -1 if k == Qt.Key.Key_Left else 1
                        self.canvas.move_crosshair(step)
                        return True
            elif k == Qt.Key.Key_C and (event.modifiers() & Qt.KeyboardModifier.ControlModifier):
                from ats.ui.styles import is_editing_text
                if not is_editing_text(self) and not isinstance(watched, (QLineEdit, QTextEdit, QPlainTextEdit)):
                    # 🛡️ SBC 自动屏蔽 Ctrl+C 触发：彻底截断并消费，绝不向外部冒泡或传递给控制台
                    return True
            elif k == Qt.Key.Key_Escape:
                now = time.time()
                lock_until = getattr(self, '_esc_mouse_lock_until', 0.0)
                if hasattr(self, 'canvas') and self.canvas:
                    lock_until = max(lock_until, getattr(self.canvas, '_esc_mouse_lock_until', 0.0))
                if (now < lock_until) or (QApplication.mouseButtons() != Qt.MouseButton.NoButton):
                    # 🛡️ 鼠标双击/右键点击派生的 Esc 信号：彻底吞噬，严禁向子控件或窗口关闭逻辑冒泡
                    return True
        elif e_type == QEvent.Type.Wheel:
            from ats.ui.styles import is_editing_text
            if not is_editing_text(self) and not self._is_combobox_popup_active():
                delta = event.angleDelta().y()
                if delta == 0:
                    delta = event.angleDelta().x()
                if delta == 0:
                    delta = event.pixelDelta().y()
                if delta == 0:
                    delta = event.pixelDelta().x()
                is_alt = is_alt_modifier_active(event)
                if delta > 0:
                    if is_alt:
                        sync_all_open_sbc_zoom(in_=True, trigger_dlg=self)
                    elif hasattr(self, 'canvas') and self.canvas:
                        self.canvas.zoom_in()
                    return True
                elif delta < 0:
                    if is_alt:
                        sync_all_open_sbc_zoom(in_=False, trigger_dlg=self)
                    elif hasattr(self, 'canvas') and self.canvas:
                        self.canvas.zoom_out()
                    return True
        elif e_type in (QEvent.Type.MouseButtonPress, QEvent.Type.MouseButtonRelease, QEvent.Type.MouseButtonDblClick):
            btn = getattr(event, 'button', lambda: Qt.MouseButton.NoButton)()
            if btn in (Qt.MouseButton.RightButton, Qt.MouseButton.LeftButton) or e_type == QEvent.Type.MouseButtonDblClick:
                now = time.time()
                self._esc_mouse_lock_until = now + 0.8
                if hasattr(self, 'canvas') and self.canvas:
                    self.canvas._esc_mouse_lock_until = now + 0.8
            if e_type == QEvent.Type.MouseButtonDblClick and btn != Qt.MouseButton.LeftButton:
                # 🛡️ 非左键双击（右键双击/中键双击）直接消费
                return True
        return super().eventFilter(watched, event)

    def _trigger_linkage(self):
        """⚡ 按下 F 键或点击联动按钮：触发全系统与通达信/同花顺/可视化外部行情联动"""
        code = "".join(filter(str.isdigit, str(self.code))).zfill(6) if self.code else ""
        if not code:
            return
        name = getattr(self, "name", "") or resolve_stock_name(code)

        # 150ms 快速防抖，防止操盘手按键连击
        import time
        now = time.time()
        if (now - getattr(self, "_last_linkage_trigger_time", 0.0)) < 0.15:
            return
        self._last_linkage_trigger_time = now

        # 1. 优先调用 ATS 进程内主工作台的 link_stock (若存在)
        linked_via_main_win = False
        try:
            main_win = getattr(self, "main_workbench", None)
            if main_win and hasattr(main_win, "link_stock") and callable(getattr(main_win, "link_stock")):
                main_win.link_stock(code, name)
                linked_via_main_win = True
            else:
                from PyQt6.QtWidgets import QApplication
                for w in QApplication.topLevelWidgets():
                    if hasattr(w, "link_stock") and callable(getattr(w, "link_stock")):
                        w.link_stock(code, name)
                        linked_via_main_win = True
                        break
        except Exception as e_app:
            logger.debug(f"[SBC Linkage] 进程内 link_stock 异常: {e_app}")

        # 2. 独立子进程或无主工作台时，按 ATS 全局 TDX/THS/VIS 选项直连外部终端
        if not linked_via_main_win:
            try:
                from ats.ui.styles import dispatch_ats_external_linkage
                dispatch_ats_external_linkage(code, widget=self)
            except Exception as e_tdx:
                logger.debug(f"[SBC Linkage] 外部联动派发异常: {e_tdx}")

        # 4. 界面即时视觉反馈 (底部状态栏提示 + 按钮高亮动画)
        if hasattr(self, 'lbl_info') and self.lbl_info:
            self.lbl_info.setText(f"🔗 [F联动] 已同步通达信/可视化/全系统: 【{code} {name}】")

        if hasattr(self, 'btn_linkage') and self.btn_linkage:
            orig_ss = getattr(self, '_btn_linkage_default_ss', None)
            if not orig_ss:
                orig_ss = self.btn_linkage.styleSheet()
                self._btn_linkage_default_ss = orig_ss
            self.btn_linkage.setStyleSheet(
                "QPushButton { background-color: #7c2d12; color: #ffedd5; font-weight: bold; "
                "border: 1px solid #f97316; border-radius: 3px; padding: 2px 6px; font-size: 8.5pt; }"
            )
            QTimer.singleShot(250, lambda: self.btn_linkage.setStyleSheet(self._btn_linkage_default_ss) if hasattr(self, 'btn_linkage') and self.btn_linkage else None)

    def _update_eval_btn_style(self):
        """更新测算按钮样式与高亮状态反馈"""
        if not hasattr(self, 'btn_eval_r') or not self.btn_eval_r:
            return
        if getattr(self, 'auto_eval_enabled', True):
            self.btn_eval_r.setText("⚡ 测算 (开)")
            self.btn_eval_r.setStyleSheet(
                "QPushButton { background-color: #064e3b; color: #34d399; font-weight: bold; "
                "border: 1px solid #059669; border-radius: 3px; padding: 2px 6px; font-size: 8.5pt; }"
                "QPushButton:hover { background-color: #047857; color: #ffffff; border: 1px solid #34d399; }"
            )
            self.btn_eval_r.setToolTip("快捷键: R 键 (当前: 自动测算【已开启】)\n• 数据刷新、切换周期、切股时全自动持续测算\n• 点击按钮或按键盘 R 键可开启/关闭")
        else:
            self.btn_eval_r.setText("⚡ 测算 (关)")
            self.btn_eval_r.setStyleSheet(
                "QPushButton { background-color: #1e1e28; color: #888899; font-weight: normal; "
                "border: 1px solid #333344; border-radius: 3px; padding: 2px 6px; font-size: 8.5pt; }"
                "QPushButton:hover { background-color: #2a2a3c; color: #ffffff; border: 1px solid #38bdf8; }"
            )
            self.btn_eval_r.setToolTip("快捷键: R 键 (当前: 自动测算【已关闭】)\n• 点击按钮或按键盘 R 键开启全自动测算与标记")

    def _should_trigger_auto_eval(self, df_data: Optional[pd.DataFrame]) -> bool:
        """⚡ 检查自动策略评估是否需要触发（节流与 Bar 数量检查）：
        当窗口已完成过首次评估后，若当前分钟 Bar 数量未增加且距离上次自动评估不足 10.0 秒，则跳过重算。
        """
        if not getattr(self, 'auto_eval_enabled', True):
            return False
        now = time.monotonic()
        last_ts = getattr(self, '_last_auto_eval_ts', 0.0)
        last_bars = getattr(self, '_last_auto_eval_bar_count', -1)
        cur_bars = len(df_data) if (df_data is not None and hasattr(df_data, '__len__')) else 0

        # 首次评估直接放行
        if last_bars < 0 or last_ts == 0.0:
            self._last_auto_eval_ts = now
            self._last_auto_eval_bar_count = cur_bars
            return True

        # 若当前分钟 Bar 数量未增加且距离上次自动评估不足 10.0 秒，则跳过
        if cur_bars <= last_bars and (now - last_ts < 10.0):
            return False

        self._last_auto_eval_ts = now
        self._last_auto_eval_bar_count = cur_bars
        return True

    def _on_eval_r_clicked(self, toggle: bool = True):
        """⚡ 快捷键 R / 按钮切换自动测算状态并触发测算 (支持 Alt 联动所有窗口)"""
        if toggle and is_alt_modifier_active():
            new_val = not getattr(self, 'auto_eval_enabled', True)
            sync_all_open_sbc_eval_r(new_val, trigger_dlg=self)
            return
        if toggle:
            self.auto_eval_enabled = not getattr(self, 'auto_eval_enabled', True)
            SBCIntradayChartDialog._global_auto_eval = self.auto_eval_enabled
            self._last_auto_eval_ts = time.monotonic()
            self._update_eval_btn_style()
            self._save_sbc_geometry()

        if hasattr(self, 'canvas') and self.canvas:
            self.canvas.code = self.code
            self.canvas.auto_eval_enabled = bool(self.auto_eval_enabled)
            if self.auto_eval_enabled:
                # 🚀 防抖校验：若非手动切换 (toggle=False)，且当前周期与图表 bar 数量/最新价无变化，跳过高开销的自适应测算
                cur_data_fp = None
                p_cur = getattr(self, '_current_period_mode', '1m')
                df_d = getattr(self.canvas, 'df_intraday', None)
                if df_d is not None and isinstance(df_d, pd.DataFrame) and not df_d.empty:
                    cur_data_fp = (p_cur, len(df_d), str(df_d.index[-1]), float(df_d.iloc[-1].get("close", 0.0)))
                
                if not toggle and cur_data_fp and cur_data_fp == getattr(self, '_last_eval_r_fp', None):
                    return  # 数据未变，跳过重复测算

                self._last_eval_r_fp = cur_data_fp
                self.canvas.run_adaptive_strategy_eval()
                res = getattr(self.canvas, 'strategy_eval_result', None)
                if res and res.get("is_matched", False):
                    score_val = res.get('score', 0)
                    try:
                        score_num = float(score_val)
                    except Exception:
                        score_num = 0.0
                    score_color = "#ef4444" if score_num >= 80 else ("#f59e0b" if score_num >= 60 else "#94a3b8")
                    entry_p = float(res.get('entry_price', 0.0) or 0.0)
                    sl_p = float(res.get('stop_loss', 0.0) or 0.0)
                    tp_1 = float(res.get('target_price_1', 0.0) or 0.0)
                    p_str = res.get('period', '').upper()

                    self.lbl_info.setText(
                        f"🎉 <b>[{p_str}]</b> 测算: 得分=<font color='{score_color}'><b>{score_val}</b></font>分 | "
                        f"介入=<font color='#ef4444'><b>{entry_p:.2f}</b></font>元 | "
                        f"止损=<font color='#22c55e'><b>{sl_p:.2f}</b></font>元 | "
                        f"目标1=<font color='#f59e0b'><b>{tp_1:.2f}</b></font>元"
                    )
                    self.lbl_info.setToolTip(
                        f"🎉 [{p_str}] 自动测算详情:\n"
                        f"综合评分: {score_val} 分\n"
                        f"建议介入价: {entry_p:.2f} 元\n"
                        f"动态止损位: {sl_p:.2f} 元\n"
                        f"第一目标位: {tp_1:.2f} 元"
                    )
                elif res:
                    self.lbl_info.setText(f"⚠️ [{res.get('period', '').upper()}] 自动测算: {res.get('reason', '当前周期未触发反转突破')}")
                    self.lbl_info.setToolTip(f"⚠️ [{res.get('period', '').upper()}] 自动测算: {res.get('reason', '当前周期未触发反转突破')}")
            else:
                self.canvas.strategy_eval_result = None
                self.canvas.update()
                self.lbl_info.setText("💡 [测算已关闭] 已清除图上测算介入标记。按 R 键可重新开启自动测算。")
                self.lbl_info.setToolTip("💡 [测算已关闭] 已清除图上测算介入标记。按 R 键可重新开启自动测算。")

    def _update_log_btn_style(self):
        """更新日志按钮样式与高亮状态反馈"""
        if not hasattr(self, 'btn_toggle_log') or not self.btn_toggle_log:
            return
        is_visible = hasattr(self, 'log_box') and self.log_box and not self.log_box.isHidden()
        if is_visible:
            self.btn_toggle_log.setText("📋 日志 (开)")
            self.btn_toggle_log.setStyleSheet(
                "QPushButton { background-color: #064e3b; color: #34d399; font-weight: bold; "
                "border: 1px solid #059669; border-radius: 3px; padding: 2px 5px; font-size: 8.5pt; }"
                "QPushButton:hover { background-color: #047857; color: #ffffff; border: 1px solid #34d399; }"
            )
            self.btn_toggle_log.setToolTip("快捷键: S 键 (当前: 日志面板【已展开】)\n• 点击按钮或按键盘 S 键可关闭底部数据日志面板")
        else:
            self.btn_toggle_log.setText("📋 日志 (关)")
            self.btn_toggle_log.setStyleSheet(
                "QPushButton { background-color: #1e1e28; color: #888899; font-weight: normal; "
                "border: 1px solid #333344; border-radius: 3px; padding: 2px 5px; font-size: 8.5pt; }"
                "QPushButton:hover { background-color: #2a2a3c; color: #ffffff; border: 1px solid #38bdf8; }"
            )
            self.btn_toggle_log.setToolTip("快捷键: S 键 (当前: 日志面板【已收起】)\n• 点击按钮或按键盘 S 键可展开查看底部实时交易阶段与风控日志")

    def _update_kline_source_btn_style(self):
        """更新日线数据源按钮文字与样式"""
        if not hasattr(self, "btn_kline_source") or not self.btn_kline_source:
            return
        is_tdd = (getattr(self, "kline_source", "tdd") == "tdd")
        if is_tdd:
            self.btn_kline_source.setText("📁 本地TDD")
            self.btn_kline_source.setStyleSheet("""
                QPushButton {
                    background-color: #1a2e22; color: #00ff88; font-weight: bold; border: 1px solid #00ff88;
                    border-radius: 3px; padding: 2px 5px; font-size: 8.5pt;
                }
                QPushButton:hover { background-color: #244230; color: #ffffff; border: 1px solid #38bdf8; }
            """)
        else:
            self.btn_kline_source.setText("🌐 远端TDX")
            self.btn_kline_source.setStyleSheet("""
                QPushButton {
                    background-color: #1e2638; color: #38bdf8; font-weight: bold; border: 1px solid #38bdf8;
                    border-radius: 3px; padding: 2px 5px; font-size: 8.5pt;
                }
                QPushButton:hover { background-color: #2a3a55; color: #ffffff; border: 1px solid #00ff88; }
            """)

    def _update_toggle_hud_btn_style(self):
        """更新标牌 HUD 开关按钮文字与样式"""
        if not hasattr(self, "btn_toggle_hud") or not self.btn_toggle_hud:
            return
        is_on = bool(getattr(self, "show_info_hud", True))
        if is_on:
            self.btn_toggle_hud.setText("🏷️ 标牌:开")
            self.btn_toggle_hud.setStyleSheet("""
                QPushButton {
                    background-color: #2a2310; color: #ffd700; font-weight: bold; border: 1px solid #ffd700;
                    border-radius: 3px; padding: 2px 5px; font-size: 8.5pt;
                }
                QPushButton:hover { background-color: #3d3215; color: #ffffff; border: 1px solid #00ff88; }
            """)
        else:
            self.btn_toggle_hud.setText("🏷️ 标牌:关")
            self.btn_toggle_hud.setStyleSheet("""
                QPushButton {
                    background-color: #1e1e28; color: #888899; font-weight: normal; border: 1px solid #3a3a4c;
                    border-radius: 3px; padding: 2px 5px; font-size: 8.5pt;
                }
                QPushButton:hover { background-color: #282836; color: #ffffff; border: 1px solid #38bdf8; }
            """)

    def _on_kline_source_clicked(self):
        """点击切换日线数据源 (支持 Alt+ 批量联动所有打开窗口)"""
        is_alt = is_alt_modifier_active()
        cur_src = getattr(self, "kline_source", "tdd")
        next_src = "tdx" if cur_src == "tdd" else "tdd"
        if is_alt:
            sync_all_open_sbc_kline_source(next_src, trigger_dlg=self)
        else:
            self.set_kline_source(next_src, reload=True, save=True)

    def set_kline_source(self, source: str, reload: bool = True, save: bool = True):
        """设置当前窗口日线数据源 (tdd: 本地高精度日线, tdx: 远端接口)"""
        if source not in ("tdd", "tdx"):
            source = "tdd"
        self.kline_source = source
        self._update_kline_source_btn_style()
        if self.isVisible():
            SBCGlobalDispatcher.get_instance().subscribe(self)
        if reload:
            self.reload_chart()
        if save:
            self._save_sbc_geometry()

    def _on_toggle_hud_clicked(self):
        """点击切换标牌 HUD (通道指标卡片 + 活跃度卡片，支持 Alt+ 批量联动所有打开窗口)"""
        is_alt = is_alt_modifier_active()
        new_hud = not getattr(self, "show_info_hud", True)
        if is_alt:
            sync_all_open_sbc_info_hud(new_hud, trigger_dlg=self)
        else:
            self.set_show_info_hud(new_hud, save=True)

    def set_show_info_hud(self, enabled: bool, save: bool = True):
        """设置是否显示图中通道卡片与活跃度 HUD (立即使静态图层缓存失效并重绘)"""
        self.show_info_hud = bool(enabled)
        if hasattr(self, "canvas") and self.canvas:
            self.canvas.show_info_hud = self.show_info_hud
            self.canvas._static_layer_token = None
            self.canvas.update()
        self._update_toggle_hud_btn_style()
        if save:
            self._save_sbc_geometry()

    def _populate_initial_log_snapshot(self):
        """【📋 初始日志快照填充】当展开日志框且文本为空时，立即填充当前连接与状态快照，杜绝死黑空白"""
        if not hasattr(self, 'txt_log') or not self.txt_log:
            return
        code = getattr(self, "code", "000000")
        name = get_cached_stock_name(code)
        period = getattr(self, "_current_period_mode", "1m")
        src = getattr(self, "kline_source", "tdd")
        src_label = "📁 本地TDD" if src == "tdd" else "🌐 远端TDX"
        fetcher = TDXRealtimeFetcher.get_instance() if "TDXRealtimeFetcher" in globals() or hasattr(sys.modules.get("ats.tdx_realtime_fetcher"), "TDXRealtimeFetcher") else None
        conn_str = "已连接" if (fetcher and getattr(fetcher, "_is_connected", False)) else "未连接/重连中"
        host_info = f"{fetcher.current_host[0]} ({fetcher.current_host[1]}:{fetcher.current_host[2]})" if (fetcher and getattr(fetcher, "current_host", None)) else "通达信黄金主站群"
        now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")

        # 提取最新盘口/K线指标
        last_p = getattr(self.canvas, "open_price", 0.0) if hasattr(self, "canvas") else 0.0
        vw = getattr(self.canvas, "vwap", 0.0) if hasattr(self, "canvas") else 0.0
        df_target = getattr(self.canvas, "df_intraday", None) if hasattr(self, "canvas") else None
        if df_target is not None and isinstance(df_target, pd.DataFrame) and not df_target.empty:
            last_p = float(df_target.iloc[-1].get("close", last_p))
            vw = float(df_target.iloc[-1].get("vwap", last_p))

        lines = [
            f"[{now_str}] 标的: {code} {name} | 周期: {period.upper()} | 日线数据源: {src_label}",
            f"[{now_str}] 行情通信: {conn_str} | 主站: {host_info} | 现价: {last_p:.2f}元 (均价: {vw:.2f}元)",
            f"[{now_str}] 策略守护: {'开启' if getattr(self, 'vwap_auto_strategy_enabled', True) else '关闭'} | 测算: {'开启' if getattr(self, 'auto_eval_enabled', True) else '关闭'} | 标牌HUD: {'开启' if getattr(self, 'show_info_hud', True) else '关闭'}",
            f"[{now_str}] 状态检查完毕，正在持续接收实时分时与风控事件..."
        ]
        self.txt_log.setPlainText("\n".join(lines))

    def _toggle_log_panel(self):
        """📋 快捷键 S / 按钮切换底部实时阶段数据日志面板的展开与收起 (支持 Alt 联动所有窗口)"""
        if not hasattr(self, 'log_box') or not self.log_box:
            return
        if is_alt_modifier_active():
            new_vis = self.log_box.isHidden()
            sync_all_open_sbc_log_panel(new_vis, trigger_dlg=self)
            return
        new_vis = self.log_box.isHidden()
        self.log_box.setVisible(new_vis)
        self._update_log_btn_style()
        if new_vis:
            if hasattr(self, 'main_splitter') and self.main_splitter:
                tot_h = self.main_splitter.height()
                if tot_h > 240:
                    self.main_splitter.setSizes([tot_h - 130, 130])
            if hasattr(self, '_last_log_args') and self._last_log_args:
                try:
                    args, kwargs = self._last_log_args
                    self._update_unified_realtime_log(*args, **kwargs)
                except Exception:
                    pass
            if hasattr(self, 'txt_log') and self.txt_log and not self.txt_log.toPlainText().strip():
                self._populate_initial_log_snapshot()
            if hasattr(self, 'lbl_info') and self.lbl_info:
                self.lbl_info.setText("📋 [日志已展开] 已显示底部实时阶段数据与风控日志 (快捷键: S 键可随时收起)")
        else:
            if hasattr(self, 'lbl_info') and self.lbl_info:
                self.lbl_info.setText("📋 [日志已收起] 已隐藏底部日志以扩展分时图视界 (快捷键: S 键可随时重新展开)")

    def showEvent(self, event):
        """SBC 窗口打开展示事件：恢复后台定时器，默认将焦点赋予当前显示的周期按钮上"""
        super().showEvent(event)
        try:
            SBCWindowMemoryManager.get_instance().register(self)
        except Exception:
            pass
        if self._dispatcher_enabled:
            SBCGlobalDispatcher.get_instance().subscribe(self)
        elif hasattr(self, 'poll_timer') and self.poll_timer and not self.poll_timer.isActive():
            self.poll_timer.start()
        if hasattr(self, 'hover_timer') and self.hover_timer and not self.hover_timer.isActive():
            self.hover_timer.start()
        if hasattr(self, 'canvas') and self.canvas:
            self.canvas.code = self.code
            self.canvas.setFocus()

    def hideEvent(self, event):
        """窗口隐藏或贴边收起时，暂停后台高频轮询定时器，杜绝隐蔽消耗与日志刷屏"""
        if getattr(self, '_dispatcher_enabled', False):
            SBCGlobalDispatcher.get_instance().unsubscribe(self)
        if hasattr(self, 'poll_timer') and self.poll_timer:
            self.poll_timer.stop()
        if hasattr(self, 'hover_timer') and self.hover_timer:
            self.hover_timer.stop()
        super().hideEvent(event)

    def closeEvent(self, event):
        """关闭窗口时彻底停止所有后台轮询定时器，从全局管理字典注销，自动持久化坐标并维护打开列表"""
        from PyQt6.QtCore import Qt
        from PyQt6.QtWidgets import QApplication
        from PyQt6.QtGui import QCursor

        now = time.time()
        lock_until = getattr(self, '_esc_mouse_lock_until', 0.0)
        if not isinstance(lock_until, (int, float)):
            lock_until = 0.0
        if hasattr(self, 'canvas') and self.canvas:
            raw_c_lock = getattr(self.canvas, '_esc_mouse_lock_until', 0.0)
            if isinstance(raw_c_lock, (int, float)):
                lock_until = max(lock_until, float(raw_c_lock))
        app_inst = QApplication.instance()
        is_app_exiting = bool(app_inst and app_inst.property("is_app_exiting"))
        is_ats_closing = _is_ats_shutting_down()
        is_alt_pressed = is_alt_modifier_active()
        is_batch_closing = bool(getattr(SBCIntradayChartDialog, "_global_alt_closing", False))

        # 🛡️ 防误关判定加固：
        # 1. 退出流程、Alt 联动关闭、全局批量关闭中绝对放行，绝不阻断正常退出；
        # 2. 仅当鼠标光标明确落在走势图画布绘图区域内部(例如双击或右键派生的异常关闭)时才拦截；
        #    操盘手点击窗口标题栏右上角关闭按钮、系统菜单、任务栏关闭或代码调用 close() 绝对放行！
        if not is_app_exiting and not is_ats_closing and not is_alt_pressed and not is_batch_closing:
            if (now < lock_until) or (QApplication.mouseButtons() != Qt.MouseButton.NoButton):
                in_canvas = False
                if hasattr(self, 'canvas') and self.canvas and self.canvas.isVisible():
                    canvas_pos = self.canvas.mapFromGlobal(QCursor.pos())
                    in_canvas = self.canvas.rect().contains(canvas_pos)
                if in_canvas:
                    logger.info("🛡️ [SBC防误关] 检测到鼠标在走势图画布内操作派发的异常关闭信号，已拦截并忽略关闭事件！")
                    event.ignore()
                    return

        # 💡 [NEW] 操盘手快捷交互：按住 Alt 键点击右上角关闭 [X] 键，触发全部退出并持久化！
        if is_alt_pressed and not is_app_exiting and not is_batch_closing:
            SBCIntradayChartDialog._global_alt_closing = True
            try:
                if self.is_ats_sbc_mode():
                    logger.info("🛑 [SBC联动关闭] 检测到操盘手按住 Alt 点击关闭键 (ATS模式)，批量关闭所有其他 SBC 走势窗口并持久化！")
                    close_all_open_sbc_dialogs(exclude=self)
                else:
                    logger.info("🛑 [SBC退出] 检测到操盘手按住 Alt 点击关闭键，触发全部盯盘窗口一键退出并持久化！")
                    self._sbc_alt_close_in_progress = True
                    try:
                        from run_sbc import quit_and_save_all_sbc_windows
                        quit_and_save_all_sbc_windows()
                    except Exception as e:
                        logger.warning(f"Alt退出持久化异常: {e}")
                        if app_inst:
                            app_inst.quit()
                    is_app_exiting = True
            finally:
                SBCIntradayChartDialog._global_alt_closing = False

        if hasattr(self, 'poll_timer') and self.poll_timer:
            self.poll_timer.stop()
        if getattr(self, '_dispatcher_enabled', False):
            SBCGlobalDispatcher.get_instance().unsubscribe(self)
        if hasattr(self, '_save_timer') and self._save_timer:
            self._save_timer.stop()
        if hasattr(self, 'hover_timer') and self.hover_timer:
            self.hover_timer.stop()
        if hasattr(self, 'snap_timer') and self.snap_timer:
            self.snap_timer.stop()
        if hasattr(self, "_magnetic_dock") and self._magnetic_dock:
            self._magnetic_dock.on_window_closed()
        if hasattr(self, '_geo_save_timer') and self._geo_save_timer:
            self._geo_save_timer.stop()
        # 集中退出期间由全局 save_launcher_holdings_windows / save_all_open_sbc_windows 统一落盘，跳过高开销的单窗重复写盘
        if not is_app_exiting and not _is_ats_shutting_down():
            self._do_save_sbc_geometry()

        # 从全局打开字典注销当前实例，彻底断开强引用，避免后台幽灵存活
        c_clean = getattr(self, "code", "")
        main_win = getattr(self, "main_workbench", None) or (self.parent().window() if (self.parent() and hasattr(self.parent(), 'window')) else None)
        target_win = main_win or (self.parent() if hasattr(self, 'parent') else None)
        if target_win and hasattr(target_win, '_sbc_dialogs') and isinstance(target_win._sbc_dialogs, dict):
            target_win._sbc_dialogs.pop(c_clean, None)
        if hasattr(SBCIntradayChartDialog, '_global_sbc_dialogs') and isinstance(SBCIntradayChartDialog._global_sbc_dialogs, dict):
            SBCIntradayChartDialog._global_sbc_dialogs.pop(c_clean, None)

        # 0 毫秒从 SBC 全局内存持久化注册中心注销除名
        try:
            SBCWindowMemoryManager.get_instance().unregister(self)
        except Exception:
            pass

        is_app_exiting = False
        app_inst = QApplication.instance()
        if app_inst and app_inst.property("is_app_exiting"):
            is_app_exiting = True
        elif main_win:
            if not main_win.isVisible() or getattr(main_win, '_is_closing', False) or getattr(main_win, '_is_exiting', False):
                is_app_exiting = True
        else:
            # 独立运行 run_sbc.py 模式：若未显式标记全局退出，单个关闭 [X] 视为单独关闭
            is_app_exiting = False

        self._is_closing = True

        # 💡 【集中持久化核心原则】不要关闭窗口就频繁写盘持久化！
        # 1. 手动关闭单窗口：仅在内存注册中心 (SBCWindowMemoryManager) 注销除名，绝不执行磁盘 I/O，保持操盘极速顺畅；
        # 2. ATS 关闭：由 ATS 主程序与集中退出守护处理，窗口正常关闭不除名历史配置；
        # 3. 盯盘集中退出：操盘手触发一键退出时，统一集中原子落盘保存当前内存中存活的窗口。
        is_holdings_mode = (os.environ.get("SBC_IS_HOLDINGS_LAUNCHER") == "1")
        if not is_holdings_mode:
            # 常规 ATS SBC 内部原生窗口：只有用户手动单独关闭时（非随 ATS 统一退出）才更新 ATS 记录
            if not is_app_exiting and not _is_ats_shutting_down() and not is_batch_closing:
                try:
                    _remove_sbc_open_record(self.code)
                except Exception:
                    pass
        try:
            if hasattr(self, 'ladder_engine') and self.ladder_engine:
                self.ladder_engine.save_intraday_cache(force=False)
        except Exception:
            pass
        super().closeEvent(event)

    def resizeEvent(self, event):
        """调整大小事件自动防抖保存几何坐标"""
        super().resizeEvent(event)
        # [CRITICAL] 最大化、全屏、最小化、贴边隐藏或程序化移动期间，绝不记录为正常尺寸！
        if self.isMaximized() or self.isFullScreen() or self.isMinimized() or getattr(self, "is_hidden_state", False) or getattr(self, "_in_snap_action", False) or getattr(self, "_is_programmatic_move", False):
            return
        
        # 仅当处于普通浮动窗口且尺寸合理时，才记录为 _unmaximized_size 并防抖保存
        w, h = self.width(), self.height()
        if w >= 320 and h >= 180:
            max_w, max_h = self._get_max_allowed_sbc_size()
            if w <= max_w and h <= max_h:
                self._unmaximized_size = (w, h)
                if self.anchor_edge:
                    self.anchor_edge = None
                    self.normal_geometry = None
                self._save_sbc_geometry()

    def mousePressEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton:
            self._is_user_dragging = True
        super().mousePressEvent(event)

    def mouseReleaseEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton:
            self._is_user_dragging = False
        now = time.time()
        self._esc_mouse_lock_until = now + 0.8
        if hasattr(self, 'canvas') and self.canvas:
            self.canvas._esc_mouse_lock_until = now + 0.8
        super().mouseReleaseEvent(event)

    def moveEvent(self, event):
        """【🧲 移动防抖记录与磁吸触发】移动时记录内存坐标，仅在用户手动拖拽停止松手后触发磁吸吸附"""
        super().moveEvent(event)
        if self.isMaximized() or self.isFullScreen() or self.isMinimized() or getattr(self, "_is_programmatic_move", False) or getattr(self, "_in_snap_action", False):
            return
        self._save_sbc_geometry()
        if not self.is_hidden_state:
            if QApplication.mouseButtons() & Qt.MouseButton.LeftButton:
                self._is_user_dragging = True
            if getattr(self, "_is_user_dragging", False):
                self.anchor_edge = None
                self.snap_timer.start(200)

    def changeEvent(self, event):
        super().changeEvent(event)
        if event.type() == QEvent.Type.ActivationChange:
            if self.isActiveWindow() and self.is_hidden_state:
                self._is_auto_popping = True
                QTimer.singleShot(500, lambda: setattr(self, '_is_auto_popping', False))
                self.show_normal_position()

    # --- 🧲 ATS 标准磁吸、边缘自动隐藏与滑出动画系统 ---
    def start_slide_animation(self, target_rect, target_opacity, duration=250, is_snap_feedback=False):
        if hasattr(self, 'anim_group') and self.anim_group is not None:
            try:
                if self.anim_group.state() == QParallelAnimationGroup.State.Running:
                    self.anim_group.stop()
            except Exception:
                pass

        self.anim_group = QParallelAnimationGroup(self)
        self.geom_anim = QPropertyAnimation(self, b"geometry")
        self.geom_anim.setDuration(duration)
        self.geom_anim.setStartValue(self.geometry())
        self.geom_anim.setEndValue(target_rect)
        if is_snap_feedback:
            self.geom_anim.setEasingCurve(QEasingCurve.Type.OutQuad)
        else:
            self.geom_anim.setEasingCurve(QEasingCurve.Type.OutCubic)

        self.opacity_anim = QPropertyAnimation(self, b"windowOpacity")
        self.opacity_anim.setDuration(duration)
        self.opacity_anim.setStartValue(self.windowOpacity())
        self.opacity_anim.setEndValue(target_opacity)
        if is_snap_feedback:
            self.opacity_anim.setKeyValueAt(0.5, 0.4)
        self.opacity_anim.setEasingCurve(QEasingCurve.Type.OutCubic)

        self.anim_group.addAnimation(self.geom_anim)
        self.anim_group.addAnimation(self.opacity_anim)

        self._in_snap_action = True

        def on_finished():
            self._in_snap_action = False
            if self.is_hidden_state:
                set_window_opacity_safe(self, 0.35)
            else:
                set_window_opacity_safe(self, 1.0)
            self._save_sbc_geometry()

        self.anim_group.finished.connect(on_finished)
        self.anim_group.start()

    def _snap_to_main_workbench(self, _win, margin: int):
        """未贴屏幕边缘时，检测是否靠近 ATS 主工作台边缘吸附。"""
        win_geo = self.geometry()
        main_win = getattr(self, "main_workbench", None)
        if not main_win and self.parent() is not None:
            main_win = self.parent().window()
        if not main_win:
            for w in QApplication.topLevelWidgets():
                if w.isVisible() and w.__class__.__name__ == 'ATSMainWindow':
                    main_win = w
                    break
        if main_win and main_win.isVisible() and not main_win.isMaximized() and not main_win.isMinimized():
            m_fg = main_win.geometry()
            tx, ty = win_geo.left(), win_geo.top()
            snapped = False
            if abs(win_geo.left() - m_fg.right()) < margin:
                tx = m_fg.right()
                snapped = True
            elif abs(win_geo.right() - m_fg.left()) < margin:
                tx = m_fg.left() - win_geo.width()
                snapped = True
            if abs(win_geo.top() - m_fg.top()) < margin:
                ty = m_fg.top()
                snapped = True
            elif abs(win_geo.bottom() - m_fg.bottom()) < margin:
                ty = m_fg.bottom() - win_geo.height()
                snapped = True
            if snapped:
                return (tx, ty)
        return None

    def _detect_and_snap(self):
        """【🧲 智能磁吸对齐】仅在用户手动拖拽停止松开鼠标后，才触发磁吸对齐"""
        if hasattr(self, "_magnetic_dock") and self._magnetic_dock:
            self._magnetic_dock.detect_and_snap(check_user_drag_flag=True)

    def hide_to_edge(self):
        """贴边自动收缩隐藏为独立置顶自适应磁吸把手条"""
        if hasattr(self, "_magnetic_dock") and self._magnetic_dock:
            self._magnetic_dock.hide_to_edge()

    def show_normal_position(self):
        """鼠标悬停/点击把手条时自动展开至正常完整画幅"""
        if hasattr(self, "_magnetic_dock") and self._magnetic_dock:
            self._magnetic_dock.show_normal_position(from_group_toggle=False)

    def _check_hover(self):
        """展开态移出自动收缩隐藏巡检"""
        try:
            if hasattr(self, "_magnetic_dock") and self._magnetic_dock:
                self._magnetic_dock.check_hover()
        except (KeyboardInterrupt, SystemExit):
            try:
                from run_sbc import quit_and_save_all_sbc_windows
                quit_and_save_all_sbc_windows()
            except Exception:
                pass
            app_inst = QApplication.instance()
            if app_inst:
                app_inst.quit()
            return
        except Exception:
            return

    def _toggle_auto_strategy(self):
        """【🤖 自动交易策略开关】开启/关闭基于 VWAP 进攻 + 8层主动防守的全自动策略评估与信号标记 (按住 Alt 点击联动所有窗口)"""
        is_alt = is_alt_modifier_active()
        new_val = not getattr(self, "vwap_auto_strategy_enabled", True)
        if is_alt:
            sync_all_open_sbc_auto_strategy(new_val, trigger_dlg=self)
        else:
            self.vwap_auto_strategy_enabled = new_val
            if hasattr(self, "btn_auto_strategy"):
                self.btn_auto_strategy.setChecked(self.vwap_auto_strategy_enabled)
                self.btn_auto_strategy.setText("🤖 自动策略 (开)" if self.vwap_auto_strategy_enabled else "🤖 自动策略 (关)")
            self.reload_chart()
            self._save_sbc_geometry()

    def _open_rule_editor(self):
        """【⚙️ 打开策略调参面板】可视化编辑 8 层防守阵列与双组投票门槛，盘中热生效"""
        if VWAPRuleEditorDialog is None:
            QMessageBox.warning(self, "组件未加载", "未检测到 VWAPRuleEditorDialog 策略调参组件。")
            return
        dlg = VWAPRuleEditorDialog(self)
        dlg.rules_updated.connect(self.reload_chart)
        dlg.exec()

    def _eval_vwap_proactive_strategy(self, df_bars: pd.DataFrame, period_mode: str = "1m") -> List[Dict[str, Any]]:
        """
        【🤖 全自动分时交易策略评估引擎 (严格遵守 A 股 T+1 制度与单日防重叠开仓)】
        在分时走势图 (1日/2日/3日/5日/10日) 上逐 Tick 运行 VWAPTradingEngine 进攻端 与 ProactiveExitEngine 8层主动防守守护：
        1. 严格执行 A 股 T+1 交易规则：当日买入的头寸在买入日（T 日）绝对不可卖出平仓，必须次日（T+1 及之后）才解锁离场防守；
        2. 严格执行单日防重叠开仓约束：同一交易日内至多开仓 1 次，持仓未平绝不重叠开仓，彻底杜绝同一天反复频繁开平仓；
        3. 回测数据末尾保护：若回测结束时仍在买入当日，维持开仓持有中状态（Open Position），绝不伪造虚假同日卖点。
        """
        if df_bars is None or df_bars.empty or ProactiveExitEngine is None or VWAPTradingEngine is None:
            return []

        n_bars = len(df_bars)
        if n_bars < 5:
            return []

        last_row = df_bars.iloc[-1]
        last_close = float(last_row.get("close", 0.0))
        last_vol = float(last_row.get("vol", last_row.get("volume", 0.0)))
        last_idx = str(df_bars.index[-1])

        # 完整内容版本避免历史修订漏算，也允许缓存层的行情副本命中。
        frame_revision = _frame_content_revision(df_bars)
        rule_model = getattr(getattr(self, "_vwap_engine_cache", None), "rule_model", None)
        if rule_model is not None:
            rule_model.check_and_reload_if_modified()
        rule_revision = json.dumps(getattr(rule_model, "_raw_config", {}), sort_keys=True, default=str)
        strat_fp = (self.code, period_mode, n_bars, last_idx, last_close, last_vol,
                    last_row.get("high"), last_row.get("low"), last_row.get("vwap"),
                    last_row.get("bar_amt", last_row.get("amount")), frame_revision, rule_revision)
        # 输入按快照交付；不同帧即使尾部相同，也可能包含历史行情修订。
        if getattr(self, '_cached_strat_fp', None) == strat_fp and hasattr(self, '_cached_vwap_signals'):
            return self._cached_vwap_signals

        bar_dates = normalize_intraday_bar_dates(df_bars)
        # 💥 [NEW] 预先判定分时多日底抬高企稳与VWAP位移反转结构 (带指纹缓存)
        rev_fp = (self.code, frame_revision)
        if getattr(self, '_cached_rev_fp', None) == rev_fp and hasattr(self, '_cached_reversal_info'):
            reversal_info = self._cached_reversal_info
        else:
            reversal_info = {}
            if detect_vwap_displacement_reversal is not None:
                try:
                    reversal_info = detect_vwap_displacement_reversal(df_bars, bar_dates=bar_dates)
                except Exception:
                    reversal_info = {}
            self._cached_rev_fp = rev_fp
            self._cached_reversal_info = reversal_info

        is_reversal_struct = bool(reversal_info.get("is_reversal", False))
        higher_low_level = float(reversal_info.get("higher_low", 0.0))
        prev_low_level = float(reversal_info.get("prev_low", 0.0))
        prev_high_level = float(reversal_info.get("prev_high", 0.0))

        signals = []
        if rule_model is None:
            vwap_engine = VWAPTradingEngine()
            rule_model = vwap_engine.rule_model
        else:
            vwap_engine = VWAPTradingEngine(rule_model=rule_model)
        exit_engine = ProactiveExitEngine(rule_model=rule_model)

        trade_id_seq = 0
        in_pos = False
        entry_price = 0.0
        entry_time_str = ""
        entry_date = ""
        current_trade_id = 0
        prev_day_high = 0.0
        vwap_yesterday = 0.0
        opened_dates = set()  # 记录已开仓的交易日，单日限开仓 1 次，杜绝重叠堆叠
        unique_dates_seen = []

        n_bars = len(df_bars)
        if n_bars < 5:
            return []

        # 🚀 极致性能优化 (NumPy 向量化提取)：一次性解包为 C 连续 1D 数组，彻底消灭循环内 2400 次 df.iloc 切片
        closes_arr = df_bars["close"].to_numpy(dtype=float) if "close" in df_bars.columns else np.zeros(n_bars, dtype=float)
        vwaps_arr = df_bars["vwap"].to_numpy(dtype=float) if "vwap" in df_bars.columns else closes_arr
        opens_arr = df_bars["open"].to_numpy(dtype=float) if "open" in df_bars.columns else closes_arr
        highs_arr = df_bars["high"].to_numpy(dtype=float) if "high" in df_bars.columns else closes_arr
        lows_arr = df_bars["low"].to_numpy(dtype=float) if "low" in df_bars.columns else closes_arr
        if "vol" in df_bars.columns:
            vols_arr = df_bars["vol"].to_numpy(dtype=float)
        elif "volume" in df_bars.columns:
            vols_arr = df_bars["volume"].to_numpy(dtype=float)
        else:
            vols_arr = np.zeros(n_bars, dtype=float)

        time_keys = [str(x) for x in df_bars.index]
        vwap_engine._prepare_replay_features(self.code, opens_arr, highs_arr, lows_arr, closes_arr, vwaps_arr)
        for idx in range(n_bars):
            close_p = float(closes_arr[idx])
            if close_p <= 0.0:
                continue
            vwap_p = float(vwaps_arr[idx])
            open_p = float(opens_arr[idx])
            high_p = float(highs_arr[idx])
            low_p = float(lows_arr[idx])
            vol_p = float(vols_arr[idx])
            time_key = time_keys[idx]

            # ── 1. 交易日标识提取 (适配多日分时与单日分时) ──
            bar_date = bar_dates[idx]
            if not bar_date:
                bar_date = time_key.split()[0] if " " in time_key else "day_0"

            if not unique_dates_seen or unique_dates_seen[-1] != bar_date:
                unique_dates_seen.append(bar_date)
                # 跨入新交易日，重置昨日高点与昨日 VWAP
                if len(unique_dates_seen) > 1:
                    prev_day_high = max(prev_day_high, high_p)
                    vwap_yesterday = vwap_p

            vwap_engine.update_minute_bar(
                code=self.code,
                bar_time=idx * 60.0,
                open_=open_p,
                high=high_p,
                low=low_p,
                close=close_p,
                volume=vol_p,
                vwap=vwap_p
            )

            tick_state = vwap_engine.compute_tick_state(
                code=self.code,
                price=close_p,
                vwap_today=vwap_p,
                volume_ratio=1.2 if vol_p > 0 else 1.0
            )

            if not in_pos:
                # ── 2. 开仓检查 (单日限 1 次，避免密集反复重叠开仓) ──
                if bar_date not in opened_dates:
                    decision = vwap_engine.evaluate_buy_opportunity(
                        state=tick_state,
                        multi_period_score=75.0,
                        extra_ctx={
                            "is_reversal_structure": is_reversal_struct,
                            "higher_low": higher_low_level,
                            "prev_low": prev_low_level,
                            "prev_high": prev_high_level,
                        },
                        now=idx * 60.0
                    )
                    if decision.allow:
                        in_pos = True
                        entry_price = close_p
                        entry_time_str = time_key
                        entry_date = bar_date
                        current_trade_id = trade_id_seq
                        trade_id_seq += 1
                        opened_dates.add(bar_date)

                        exit_engine.register_position(
                            code=self.code,
                            entry_price=entry_price,
                            entry_time=idx * 60.0,
                            prev_day_high=prev_day_high,
                            vwap_yesterday=vwap_yesterday,
                            intraday_high_before=high_p
                        )

                        signals.append({
                            "trade_id": current_trade_id,
                            "action": "buy",
                            "type": "buy",
                            "price": close_p,
                            "time": time_key,
                            "timestamp": time_key,
                            "date": bar_date,
                            "bar_idx": idx,
                            "holding_status": "open",
                            "rule_name": decision.reason,
                            "note": f"买:{close_p:.2f}元 ({decision.reason})"
                        })
            else:
                # ── 3. 持仓平仓检查 (严格遵循 T+1 制度：当日买次日才能卖) ──
                is_same_day = (bar_date == entry_date)
                is_last_bar = (idx == n_bars - 1)

                if is_same_day:
                    # 💡 【T+1 强规则拦截】：买入当日筹码法定冻结，绝对不可平仓！继续持有至次日
                    # 内部仅更新持仓跟踪指标，不执行平仓卖出
                    if is_last_bar:
                        # 若直到最后一条数据仍处于买入当日，保持持有状态，绝不伪造同日卖出
                        for b_s in signals:
                            if b_s.get("trade_id") == current_trade_id and b_s.get("action") == "buy":
                                b_s["holding_status"] = "open_holding"
                                b_s["current_price"] = close_p
                                b_s["unrealized_pnl_pct"] = round((close_p - entry_price) / entry_price * 100.0, 2)
                                break
                else:
                    # 💡 【T+1 解锁】：已跨入次日或之后交易日，激活 8 层主动防守引擎离场评估
                    exit_act = exit_engine.evaluate_tick(
                        code=self.code,
                        price=close_p,
                        vwap_today=vwap_p,
                        volume=vol_p,
                        volume_ratio=1.1,
                        current_time=idx * 60.0,
                        extra_ctx={
                            "open": entry_price,
                            "high": high_p,
                            "is_reversal_structure": is_reversal_struct,
                            "higher_low": higher_low_level,
                            "prev_low": prev_low_level,
                            "prev_high": prev_high_level,
                            "ma5d": close_p * 1.005,
                            "ma5d_prev5": close_p * 1.01,
                            "channel_slope_60m": 6.0 if is_reversal_struct else -6.0
                        }
                    )

                    # 💥 反转主升持仓保护：若结构反转成立且未破次低点止损，最后K线保持持有中，绝不强平卖飞
                    if is_last_bar and is_reversal_struct and not exit_act:
                        for b_s in signals:
                            if b_s.get("trade_id") == current_trade_id and b_s.get("action") == "buy":
                                b_s["holding_status"] = "open_holding"
                                b_s["current_price"] = close_p
                                b_s["unrealized_pnl_pct"] = round((close_p - entry_price) / entry_price * 100.0, 2)
                                b_s["note"] += f" | 🚀 底抬高反转主升中 (浮盈 {b_s['unrealized_pnl_pct']:+.1f}%)"
                                break
                    elif exit_act or is_last_bar:
                        in_pos = False
                        pnl_pct = (close_p - entry_price) / entry_price * 100.0 if entry_price > 0 else 0.0
                        pnl_val = (close_p - entry_price) * 1000.0
                        act_name = exit_act.rule_name if exit_act else "分时回测结束平仓"
                        act_reason = exit_act.reason if exit_act else "回测周期截止次日收盘结算"
                        layer_num = exit_act.layer if exit_act else 8
                        prefix = f"L{layer_num}出局" if layer_num < 8 else "VWAP兜底"

                        # 计算跨越交易日数
                        holding_days = 1
                        try:
                            if entry_date in unique_dates_seen and bar_date in unique_dates_seen:
                                holding_days = max(1, unique_dates_seen.index(bar_date) - unique_dates_seen.index(entry_date))
                        except Exception:
                            holding_days = 1

                        for b_s in signals:
                            if b_s.get("trade_id") == current_trade_id and b_s.get("action") == "buy":
                                b_s["paired_price"] = close_p
                                b_s["paired_date"] = time_key
                                b_s["sell_price"] = close_p
                                b_s["buy_price"] = entry_price
                                b_s["pnl_pct"] = round(pnl_pct, 2)
                                b_s["holding_days"] = holding_days
                                b_s["holding_status"] = "closed"
                                break

                        signals.append({
                            "trade_id": current_trade_id,
                            "action": "sell",
                            "type": "sell",
                            "price": close_p,
                            "time": time_key,
                            "timestamp": time_key,
                            "date": bar_date,
                            "bar_idx": idx,
                            "buy_price": entry_price,
                            "sell_price": close_p,
                            "paired_price": entry_price,
                            "paired_date": entry_time_str,
                            "pnl_pct": round(pnl_pct, 2),
                            "pnl": round(pnl_val, 2),
                            "holding_days": holding_days,
                            "layer": layer_num,
                            "rule_name": act_name,
                            "sell_reason": act_reason,
                            "note": f"{prefix}: {close_p:.2f}元 ({pnl_pct:+.1f}%) | {act_name}"
                        })
                        exit_engine.unregister_position(self.code)

            if high_p > prev_day_high:
                prev_day_high = high_p
            vwap_yesterday = vwap_p

        # 缓存计算结果与指纹
        self._cached_strat_fp = strat_fp
        self._cached_strategy_frame = df_bars
        self._cached_vwap_signals = signals
        return signals

    def _on_period_btn_clicked(self):
        """【📈 切换周期】在 1日分时 / 2日分时 / 3日分时 与 5分/30分/60分/日K 通道图间自由切换 (支持 Ctrl/Alt+点击 一键批量同步所有窗口)"""
        sender = self.sender()
        if not sender:
            return
        mode = sender.property("period_mode") or "1m"

        modifiers = QApplication.keyboardModifiers()
        if bool(modifiers & (Qt.KeyboardModifier.ControlModifier | Qt.KeyboardModifier.AltModifier)):
            count = sync_all_open_sbc_period(mode, trigger_dlg=self)
            self.lbl_info.setText(f"🌐 [批量同步] 已将全部 {count} 个已打开 SBC 窗口的周期批量同步切换至 [{mode.upper()}]！")
            return

        self.set_period_mode(mode, reload=True, save=False)
        if hasattr(self, 'canvas') and self.canvas:
            self.canvas.setFocus()

    def _on_rearrange_windows_clicked(self):
        """【🪟 所在屏幕窗口重排】就地自动平铺重排当前屏幕上所有打开的 SBC 窗口 (多显示器支持，保持原尺寸不变，绝不强行移至主屏)"""
        rearrange_all_sbc_windows(parent_win=self)

    def _finish_cache_refresh(self, payload: Dict[str, Any], success: bool):
        """清缓存后的异步重拉完成后，按实际返回结果反馈 (彻底杜绝模态子窗口与死锁；单窗独立通知，批量只出唯一汇总)"""
        if not getattr(self, "_cache_refresh_pending", False):
            return
        self._cache_refresh_pending = False
        refresh_code = getattr(self, "_cache_refresh_code", self.code)
        self._cache_refresh_code = ""
        is_batch = getattr(self, "_is_batch_clearing", False)
        self._is_batch_clearing = False

        if getattr(self, "_is_closing", False):
            return

        stock_name = get_cached_stock_name(refresh_code)
        frame = payload.get("df_target") if isinstance(payload, dict) else None
        if not success or frame is None or frame.empty:
            reason = str(payload.get("fetch_error", "TDX 未返回有效分钟数据")) if isinstance(payload, dict) else "TDX 未返回有效分钟数据"
            self.lbl_info.setText(f"❌ 标的 [{refresh_code}] 缓存已清理，但行情重拉未完成: {reason}")
            if is_batch:
                SBCBatchClearCoordinator.get_instance().record_completed(
                    refresh_code, name=stock_name, success=False, reason=reason, frame_len=0
                )
            else:
                show_sbc_single_clear_notice(
                    code=refresh_code, name=stock_name, success=False, reason=reason, parent=self
                )
            return

        last_row = frame.iloc[-1]
        mode = str(payload.get("mode", getattr(self, "_current_period_mode", "1m")))
        default_date = datetime.now().strftime("%Y-%m-%d") if mode == "1m" else "日期未知"
        last_date = str(last_row.get("date", default_date))[:10]
        last_time = str(last_row.get("time_only", frame.index[-1]))
        last_close = float(last_row.get("close", 0.0) or 0.0)
        missing_today = bool(payload.get("cache_refresh_missing_today", False))
        if not missing_today and mode in ("1m", "3d", "5d", "10d", "20d") and TDXGlobalCachePool.has_continuous_session():
            missing_today = last_date != datetime.now().strftime("%Y-%m-%d")

        if missing_today:
            self.lbl_info.setText(f"⚠️ 标的 [{refresh_code}] 缓存已清理，但最新数据为 {last_date} {last_time} (缺少今日分时)")
        else:
            self.lbl_info.setText(f"✅ 标的 [{refresh_code}] 缓存已清理，已重载 {len(frame):,} 根分时 ({last_time} {last_close:.2f}元)")

        if is_batch:
            SBCBatchClearCoordinator.get_instance().record_completed(
                refresh_code, name=stock_name, success=True, missing_today=missing_today,
                frame_len=len(frame), last_date=last_date, last_time=last_time, last_close=last_close
            )
        else:
            show_sbc_single_clear_notice(
                code=refresh_code, name=stock_name, success=True, missing_today=missing_today,
                frame_len=len(frame), last_date=last_date, last_time=last_time, last_close=last_close,
                parent=self
            )

    def _on_clear_cache_clicked(self):
        """【🧹 清理缓存】清除当前标的在 TDX 与引擎内存中的错误/旧数据，并强力重置刷新 (支持 Alt 统一队列清理所有窗口)"""
        if is_alt_modifier_active():
            sync_all_open_sbc_clear_cache(trigger_dlg=self)
        else:
            self._execute_clear_cache_and_reload()

    def _execute_clear_cache_and_reload(self, is_batch: bool = False, batch_idx: int = 1, batch_total: int = 1):
        """【🧹 执行单窗口清缓存与重拉】更新成功后再平滑替换，彻底杜绝白屏与未响应"""
        self._is_batch_clearing = is_batch
        c_clean = str(self.code).zfill(6)
        fetcher = TDXRealtimeFetcher.get_instance()
        fetcher.clear_stock_cache(c_clean)
        if hasattr(self, 'engine') and self.engine:
            self.engine.clear_stock_cache(c_clean)

        self._cache_refresh_pending = True
        self._cache_refresh_code = c_clean
        self._last_rendered_fp = None

        # 🛡️ 操盘手核心约束：清理、更新成功后再更新！
        # 批量清理模式下 (is_batch=True) 绝对不清空原有画布，保留原有走势图显示，彻底消除白屏与(未响应)
        if not is_batch:
            mode = getattr(self, "_current_period_mode", "1m")
            self.canvas.set_data(pd.DataFrame(), period_mode=mode)
            self.canvas.auction_samples = []
            self.canvas.auction_price = 0.0
            self.canvas.market_phase = ""
            self.canvas.multi_vwap_snapshot = None
            self.canvas._amplitude_history_df = None
            self.canvas._zoom_start_idx = 0
            self.canvas._zoom_end_idx = -1
            self.canvas._is_right_anchored = True
            self.canvas._visible_bar_count = None

        batch_prefix = f"[异步队列更新 {batch_idx}/{batch_total}] " if is_batch and batch_total > 1 else ""
        self.lbl_title.setText(f"📊 {c_clean} {get_cached_stock_name(c_clean)} | {batch_prefix}正在重拉 TDX 分时…")
        self.lbl_info.setText("底层行情缓存已清理，正在后台拉取最新分时；" + ("成功后自动平滑更新图表。" if is_batch else "完成前不显示旧图。"))

        # 单窗清理可立即刷新工作台；批量模式下严禁高频调用，待队列全部完成后统一执行一次
        if not is_batch:
            main_win = getattr(self, "main_workbench", None)
            if main_win and hasattr(main_win, "_on_manual_refresh"):
                try:
                    main_win._on_manual_refresh()
                except Exception as e_refresh:
                    logger.debug(f"[SBC] 清缓存后主工作台联动刷新失败: {e_refresh}")

        self.reload_chart()

    def set_custom_backtest_trades(self, trades_df: pd.DataFrame, df_kline: Optional[pd.DataFrame] = None):
        """
        【📈 注入多周期通道量化回测交易记录】
        将回测买卖点与收益指标一键注入 SBC 走势图画布：
        - 自动生成买卖信号对与收益率标签；
        - 默认选中首笔交易并激活【点击收益】高亮光束与悬浮卡片；
        - 切换至日K线通道模式展示完整回测周期。
        """
        from ats.multi_period_channel_backtester import convert_backtest_trades_to_sbc_signals
        self.custom_trades_df = trades_df
        self.custom_kline_df = df_kline
        self.custom_signals = convert_backtest_trades_to_sbc_signals(trades_df)

        if self.custom_signals:
            # 💡 默认不选中任何交易对，绝不自动弹出悬浮卡片遮挡看盘；需用户手动点击标记或按快捷键才展示
            self.canvas.selected_trade_id = None

        self.set_period_mode("day", reload=True, save=False)
        t_cnt = len(trades_df) if trades_df is not None else 0
        win_cnt = len(trades_df[trades_df['pnl_pct'] > 0]) if trades_df is not None and not trades_df.empty else 0
        win_color = "#ef4444" if win_r >= 50.0 else "#22c55e"
        self.lbl_title.setText(f"📊 {self.code} {get_cached_stock_name(self.code)} | [多周期通道回测] 交易:{t_cnt}笔 胜率:{win_r:.1f}% (点击标记看收益)")
        self.lbl_info.setText(
            f"💡 <b>【通道回测收益】</b> 交易 <font color='#38bdf8'><b>{t_cnt}</b></font> 笔, "
            f"胜率 <font color='{win_color}'><b>{win_r:.1f}%</b></font> | "
            f"点击 🟢买 / 🔴卖 标签查看盈亏卡片 (快捷键: [ / ] / Space)"
        )
        self.lbl_info.setToolTip("💡 【点击收益交互提示】: 鼠标直接点击任意 🟢买 / 🔴卖 信号标签，即可高亮持仓区间并展开单笔盈亏卡片；按 [ 与 ] 键或 Space 键可快速轮巡切换各笔交易。")

        # 注入回测记录时同步持久化记录最近回测标的 (保留最新 10 个)
        try:
            _save_sbc_recent_code(self.code)
            self._refresh_recent_codes_combo()
        except Exception:
            pass

    def switch_code(self, new_code: str):
        """【⚡ 快速切换 SBC 图表标的代码】
        - 验证并规范化股票代码（提取纯数字并补齐 6 位）；
        - 同步更新当前标的、画布标的并清空旧标的历史数据；
        - 更新窗口标题、顶部信息并维护全局对话框注册表；
        - 立即重新拉取数据并重新渲染走势图。
        """
        if not new_code:
            return
        c_clean = "".join(filter(str.isdigit, str(new_code))).zfill(6)
        if not c_clean or c_clean == "000000":
            self.lbl_info.setText(f"⚠️ 无效的股票代码: {new_code}")
            return

        old_code = getattr(self, "code", "")
        self.code = c_clean

        # 更新画布属性并重置视口
        if hasattr(self, 'canvas') and self.canvas:
            self.canvas.code = c_clean
            self.canvas.channel_info = {}
            self.canvas.channel_info_code = ""
            self.canvas.channel_info_period = ""
            self.canvas.strategy_eval_result = None
            self.canvas.reset_view()

        # 清除旧标的的自定义回测数据，防止数据污染
        self.custom_trades_df = None
        self.custom_signals = None
        self.custom_kline_df = None

        # 更新窗口标题与标题栏
        st_name = get_cached_stock_name(c_clean)
        if not st_name or st_name.startswith("个股_") or st_name == c_clean:
            st_name = resolve_stock_name(c_clean, allow_heavy=False) or st_name
        self.setWindowTitle(f"📈 【{c_clean} {st_name}】SBC 实盘分时走势与关键阶梯基准图")
        self.lbl_title.setText(f"📊 {c_clean} {st_name}")

        # 维护全局 dialog 注册表
        try:
            target_win = getattr(self, "main_workbench", None)
            if target_win and hasattr(target_win, '_sbc_dialogs'):
                sbc_dict = target_win._sbc_dialogs
            else:
                if not hasattr(SBCIntradayChartDialog, '_global_sbc_dialogs'):
                    SBCIntradayChartDialog._global_sbc_dialogs = {}
                sbc_dict = SBCIntradayChartDialog._global_sbc_dialogs

            if old_code and old_code in sbc_dict and sbc_dict[old_code] is self:
                sbc_dict.pop(old_code, None)
            sbc_dict[c_clean] = self
        except Exception:
            pass

        # 0 毫秒更新 SBC 全局内存持久化注册中心 (瞬间直达)
        try:
            SBCWindowMemoryManager.get_instance().update_code(old_code, c_clean, self)
        except Exception:
            pass
        if getattr(self, '_dispatcher_enabled', False) and self.isVisible():
            SBCGlobalDispatcher.get_instance().subscribe(self)

        # 记录新窗口配置
        try:
            _record_sbc_open(c_clean, self.geometry(), period_mode=getattr(self, '_current_period_mode', '1m'))
        except Exception:
            pass

        # 同步输入框文字为直观的 "代码 股票名称" 并全选，方便下次直接输入/右键
        if hasattr(self, 'txt_switch_code') and self.txt_switch_code:
            display_label = self._format_code_with_name(c_clean)
            if self.txt_switch_code.text() != display_label:
                self.txt_switch_code.setText(display_label)
            self.txt_switch_code.selectAll()

        # 重新拉取数据刷新走势图
        self.reload_chart()

        # 持久化记录最近代码并刷新下拉框 (保留最新 10 个，显示名称)
        try:
            _save_sbc_recent_code(c_clean)
            self._refresh_recent_codes_combo()
        except Exception:
            pass

        # 更新底部反馈提示
        self.lbl_info.setText(f"✅ 已切换至标的: {c_clean} {st_name}")

    def _format_code_with_name(self, code: str) -> str:
        """【🏷️ 格式化标的文本】生成直观的 '代码 股票名称' 显示格式 (如 '688635 长进光子')"""
        if not code:
            return ""
        c_clean = "".join(filter(str.isdigit, str(code))).zfill(6)
        if not c_clean or c_clean == "000000":
            return str(code)
        st_name = get_cached_stock_name(c_clean)
        if st_name and st_name != c_clean and not st_name.startswith("个股_"):
            return f"{c_clean} {st_name}"
        return c_clean

    def _on_switch_btn_clicked(self):
        """响应点击【切换】按钮 (按住 Alt 键则在新窗口打开回测并自动重排)"""
        if hasattr(self, 'txt_switch_code') and self.txt_switch_code:
            self.txt_switch_code._on_return_pressed()

    def _on_switch_code_submitted(self, code: str):
        """响应输入框/右键提交代码：若按住 Alt 键，在新窗口打开回测并自动重排；否则就地切换"""
        modifiers = QApplication.keyboardModifiers()
        if bool(modifiers & Qt.KeyboardModifier.AltModifier):
            self._open_new_sbc_and_rearrange(code)
        else:
            self.switch_code(code)

    def _on_combo_code_activated(self, index: int):
        """【📜 下拉选择标的】响应从最近 10 个历史列表中点击选择标的并立即切换 (按住 Alt 则在新窗口打开并自动重排)"""
        if index < 0:
            return
        combo = getattr(self, 'combo_switch_code', None)
        if combo is None:
            return
        code = combo.itemData(index)
        if not code:
            text = combo.itemText(index)
            code = SBCQuickCodeLineEdit.extract_code(text)
        if code:
            modifiers = QApplication.keyboardModifiers()
            if bool(modifiers & Qt.KeyboardModifier.AltModifier):
                self._open_new_sbc_and_rearrange(code)
            else:
                self.switch_code(code)

    def _open_new_sbc_and_rearrange(self, code: str):
        """【🪟 Alt 开新窗回测并自动重排】按住 Alt 键切换标的时，根据当前 SBC 所在的物理屏幕开新独立窗口并自动平铺重排"""
        c_clean = "".join(filter(str.isdigit, str(code))).zfill(6)
        if not c_clean or c_clean == "000000":
            return
        # 1. 持久化记录最近代码并刷新下拉框
        try:
            _save_sbc_recent_code(c_clean)
            self._refresh_recent_codes_combo()
        except Exception:
            pass

        # 💡 精确获取当前窗口所在的物理显示器屏幕 (优先 screen()，其次屏幕相交检测，再次几何中心检测)
        cur_screen = None
        try:
            cur_screen = self.screen()
        except Exception:
            pass
        if not cur_screen:
            try:
                cur_screen = QApplication.screenAt(self.geometry().center())
            except Exception:
                pass
        if not cur_screen and hasattr(QApplication, "screens"):
            for s in QApplication.screens():
                if s.geometry().intersects(self.geometry()):
                    cur_screen = s
                    break
        if not cur_screen:
            cur_screen = QApplication.primaryScreen()

        # 💡 若该标的已在某个窗口中打开，不要重复创建，直接将其拉到当前屏幕置顶激活它并自动平铺
        existing = find_existing_sbc_window_by_code(c_clean)
        if existing:
            if cur_screen:
                try:
                    s_geo = cur_screen.availableGeometry()
                    if not s_geo.contains(existing.geometry().center()):
                        ew = max(320, min(existing.width(), s_geo.width() - 20))
                        eh = max(200, min(existing.height(), s_geo.height() - 20))
                        ex = max(s_geo.left() + 20, min(self.geometry().x() + 30, s_geo.right() - ew))
                        ey = max(s_geo.top() + 20, min(self.geometry().y() + 30, s_geo.bottom() - eh))
                        existing.setGeometry(ex, ey, ew, eh)
                except Exception:
                    pass
            activate_and_raise_sbc_window(existing)
            st_name = get_cached_stock_name(c_clean)
            self.lbl_info.setText(f"📌 标的 <font color='#38bdf8'><b>[{c_clean} {st_name}]</b></font> 已经处于打开状态，已就地置顶激活！")
            self.lbl_info.setToolTip(f"📌 标的 [{c_clean} {st_name}] 已经处于打开状态，已就地置顶激活并在当前屏幕自动重排！")
            QTimer.singleShot(80, lambda: rearrange_all_sbc_windows(parent_win=existing))
            return

        cur_period = getattr(self, '_current_period_mode', '1m')
        main_win = getattr(self, "main_workbench", None) or (self.parent().window() if (self.parent() and hasattr(self.parent(), 'window')) else None)
        new_dlg = open_sbc_chart_dialog(parent_win=main_win, code=c_clean, period_mode=cur_period, target_screen=cur_screen, auto_strategy_enabled=False)
        if new_dlg:
            if cur_screen:
                try:
                    s_geo = cur_screen.availableGeometry()
                    if not s_geo.contains(new_dlg.geometry().center()):
                        nw = max(320, min(new_dlg.width(), s_geo.width() - 20))
                        nh = max(200, min(new_dlg.height(), s_geo.height() - 20))
                        nx = max(s_geo.left() + 20, min(self.geometry().x() + 30, s_geo.right() - nw))
                        ny = max(s_geo.top() + 20, min(self.geometry().y() + 30, s_geo.bottom() - nh))
                        new_dlg.setGeometry(nx, ny, nw, nh)
                except Exception:
                    pass
            new_dlg.show()
            new_dlg.raise_()
            new_dlg.activateWindow()
            st_name = get_cached_stock_name(c_clean)
            self.lbl_info.setText(f"🚀 已在当前屏幕打开标的 <font color='#38bdf8'><b>[{c_clean} {st_name}]</b></font> 并自动重排！")
            self.lbl_info.setToolTip(f"🚀 已在当前屏幕以独立窗口打开标的 [{c_clean} {st_name}] 回测并自动平铺重排！")
            QTimer.singleShot(80, lambda: rearrange_all_sbc_windows(parent_win=new_dlg))

    def _refresh_recent_codes_combo(self):
        """【🔄 刷新最近标的下拉框】保留最新 10 个，显示 '代码 股票名称' 并高亮当前代码"""
        combo = getattr(self, 'combo_switch_code', None)
        if combo is None:
            return
        recent_codes = _load_sbc_recent_codes()
        if self.code and self.code not in recent_codes:
            recent_codes.insert(0, self.code)
            recent_codes = recent_codes[:10]

        combo.blockSignals(True)
        combo.clear()
        target_idx = -1
        display_label = self._format_code_with_name(self.code)
        for idx, c in enumerate(recent_codes):
            label = self._format_code_with_name(c)
            combo.addItem(label, c)
            if c == self.code:
                target_idx = idx

        if target_idx >= 0:
            combo.setCurrentIndex(target_idx)
        if hasattr(self, 'txt_switch_code') and self.txt_switch_code is not None:
            self.txt_switch_code.setText(display_label)
            self.txt_switch_code.selectAll()
        combo.blockSignals(False)

    @staticmethod
    def _fetch_channel_info_static(fetcher: TDXRealtimeFetcher, code: str) -> Optional[Dict[str, float]]:
        """先复用进程共享缓存，未命中时才从已有日线指标/K线补一次。"""
        def _load_daily_info():
            try:
                info = SBCIndicatorCache.from_metrics(fetcher.cache_pool.get_daily_metrics(code))
                if info and info.get("ch_supp") and info.get("rev"):
                    return info
            except Exception:
                info = None
            try:
                daily = SBCIndicatorCache.from_frame(
                    fetcher.fetch_kline_bars(code, category="day", count=150)
                )
                return daily or info
            except Exception:
                return info

        return SBCIndicatorCache.get_or_load(code, "day", _load_daily_info)

    def _do_fetch_chart_data(
        self,
        code: str,
        mode: str,
        custom_signals: Optional[List[Dict[str, Any]]] = None,
        custom_kline_df: Optional[pd.DataFrame] = None,
        custom_trades_df: Optional[pd.DataFrame] = None,
        vwap_auto_strategy_enabled: bool = True,
        channel_info: Optional[Dict[str, float]] = None,
        is_cancelled_func: Optional[Any] = None,
        preloaded: Optional[Dict[str, Any]] = None,
        on_preview: Optional[Any] = None,
        kline_source: Optional[str] = None,
    ) -> Dict[str, Any]:
        """【⚡ 阶段2 后台异步取数与策略运算核心】主线程0阻塞，网络IO与复杂回测运算在工作线程执行"""
        if is_cancelled_func and is_cancelled_func():
            return {"is_cancelled": True}

        fetcher = TDXRealtimeFetcher.get_instance()
        # Resident history is delivered before quote/finance requests can delay the first frame.
        if on_preview and preloaded is None and mode in ("1m", "3d", "5d", "10d", "20d"):
            pool = getattr(fetcher, "cache_pool", None)
            req_days = {"1m": 1, "3d": 3, "5d": 5, "10d": 10, "20d": 20}[mode]
            cached = pool.peek_multi_day_df(code, max(10, req_days)) if pool is not None else None
            if (cached is None or cached.empty) and pool is not None and req_days < 10:
                cached = pool.peek_multi_day_df(code, req_days)
            sliced = _slice_cached_preview_frame(code, cached, mode) if isinstance(cached, pd.DataFrame) else None
            if sliced is not None:
                visible, p_op, p_close, p_vw, p_hi, p_lo = sliced
                on_preview(dict(code=code, mode=mode, is_preview=True, is_cached_preview=True,
                    df_target=visible, amplitude_history_df=cached, sigs=[],
                    op=p_op, p=p_close, vw=p_vw, hi=p_hi, lo=p_lo,
                    data_fp=(code, mode, "resident", _frame_content_revision(visible))))
            if is_cancelled_func and is_cancelled_func():
                return {"is_cancelled": True}
        snap = preloaded.get("snapshot", {}) if preloaded is not None else fetcher.fetch_stock_snapshot(code)
        if is_cancelled_func and is_cancelled_func():
            return {"is_cancelled": True}

        op = float(snap.get("open_price", 0.0))
        p = float(snap.get("price", 0.0))
        vw = float(snap.get("vwap", p))
        hi = float(snap.get("high_price", p))
        lo = float(snap.get("low_price", p))
        amt = float(snap.get("amount", 0.0))
        to_rate = float(snap.get("turnover_rate", 0.0))

        state = self.engine._get_stock_state(code, op) if self.engine else {}
        # 首帧只带已有信号；评分及通道补全在行情交付之后执行。
        if custom_signals:
            sigs = custom_signals
        else:
            sigs = list(state.get("signals", []))

        min_valid_p = 0.001 if is_fund_or_etf(code) else 1.0
        t_min = op * 1.03 if op > min_valid_p else 0.0
        t_max = op * 1.05 if op > min_valid_p else 0.0

        # 分时/多日分时复用日线缓存；关闭叠加时不额外读取或提取通道指标。
        if mode in ("1m", "3d", "5d", "10d", "20d") and getattr(self, "_channel_overlay_enabled", True):
            channel_info = SBCIndicatorCache.get(code, "day")
        else:
            channel_info = None

        if is_cancelled_func and is_cancelled_func():
            return {"is_cancelled": True}

        multi_vwap_snapshot = None
        df_target = pd.DataFrame()
        auto_sigs = []

        if mode in ["3d", "5d", "10d", "20d"]:
            days = {"3d": 3, "5d": 5, "10d": 10, "20d": 20}[mode]
            df_multi, multi_vwap_snapshot = (preloaded["multi"] if preloaded is not None and "multi" in preloaded
                                             else fetcher.fetch_multi_horizon_vwap(code, days=days, allow_timeline_fallback=True))
            if not df_multi.empty and "date" in df_multi.columns and df_multi["date"].nunique() > days:
                available_dates = sorted(df_multi["date"].astype(str).unique())
                visible_dates = available_dates[-days:]
                df_multi = df_multi[df_multi["date"].astype(str).isin(visible_dates)].copy()
                if "bar_amt" in df_multi.columns and "bar_vol" in df_multi.columns:
                    amounts = pd.to_numeric(df_multi["bar_amt"], errors="coerce").fillna(0.0)
                    volumes = pd.to_numeric(df_multi["bar_vol"], errors="coerce").fillna(0.0)
                    if normalize_tdx_target(code)[0] and "close" in df_multi.columns:
                        amounts = pd.to_numeric(df_multi["close"], errors="coerce").fillna(0.0) * volumes
                    running_amount = []
                    running_volume = []
                    base_amount = base_volume = 0.0
                    for _, group in df_multi.groupby("date", sort=True):
                        running_amount.extend((base_amount + amounts.loc[group.index].cumsum()).tolist())
                        running_volume.extend((base_volume + volumes.loc[group.index].cumsum()).tolist())
                        base_amount += float(amounts.loc[group.index].sum())
                        base_volume += float(volumes.loc[group.index].sum())
                    df_multi["vwap"] = [a / v if v > 0 else 0.0 for a, v in zip(running_amount, running_volume)]
                    df_multi["cum_vol_shares"] = running_volume
                    df_multi["cum_amt"] = running_amount
                    df_multi["vol"] = [v / 100.0 for v in running_volume]
                    df_multi["volume"] = [v / 100.0 for v in running_volume]

            if not df_multi.empty:
                if op <= min_valid_p:
                    if "date" in df_multi.columns:
                        latest_rows = df_multi[df_multi["date"].astype(str) == str(df_multi["date"].iloc[-1])]
                        op = float(latest_rows.iloc[0].get("open", p)) if not latest_rows.empty else float(df_multi.iloc[0].get("open", p))
                    else:
                        op = float(df_multi.iloc[0].get("open", p))
                if p <= min_valid_p:
                    p = float(df_multi.iloc[-1].get("close", op))
                if vw <= min_valid_p:
                    vw = float(df_multi.iloc[-1].get("vwap", p))
                if hi <= min_valid_p:
                    hi = float(df_multi['high'].max()) if 'high' in df_multi.columns else p
                if lo <= min_valid_p:
                    lo = float(df_multi['low'].min()) if 'low' in df_multi.columns else p
            df_target = df_multi

        elif mode in ["5m", "15m", "30m", "60m", "day", "2d", "2k", "3k", "week", "month"]:
            k_src = kline_source if kline_source in ("tdd", "tdx") else getattr(self, "kline_source", "tdd")
            if custom_kline_df is not None and not custom_kline_df.empty:
                df_kline = custom_kline_df
            else:
                fetch_c = min(800, max(250, len(custom_signals) * 5)) if custom_signals else 150
                kline_frames = preloaded.get("kline", {}) if preloaded is not None else {}
                # 📁 优先读取本地高精度 TDD 日线数据源并计算通达信通道引擎与指标；失败自动优雅回退走 TDX API
                kline_key = (mode, k_src)
                if kline_key in kline_frames and not custom_signals:
                    df_kline = kline_frames[kline_key]
                elif mode in kline_frames and k_src == "tdd" and not custom_signals:
                    df_kline = kline_frames[mode]
                else:
                    df_kline = fetcher.fetch_kline_bars(code, category=mode, count=fetch_c, source=k_src, snapshot=snap)

            if not df_kline.empty:
                if op <= min_valid_p:
                    op = float(df_kline.iloc[0].get("open", p))
                if p <= min_valid_p:
                    p = float(df_kline.iloc[-1].get("close", op))
                if vw <= min_valid_p:
                    vw = float(df_kline.iloc[-1].get("close", p))
                if hi <= min_valid_p:
                    hi = float(df_kline['high'].max()) if 'high' in df_kline.columns else p
                if lo <= min_valid_p:
                    lo = float(df_kline['low'].min()) if 'low' in df_kline.columns else p
            df_target = df_kline

        else:
            # 默认为 1日分时 (1m)
            # 1. 优先获取多周期 VWAP 快照
            df_multi, multi_vwap_snapshot = (preloaded["multi"] if preloaded is not None and "multi" in preloaded
                                             else fetcher.fetch_multi_horizon_vwap(code, allow_timeline_fallback=True))

            # 2. 🚀 [阶段4 口径对齐与数据复用] 若 df_multi 中已经包含今日最新分时分钟 Bar，直接切出复用！
            df_intraday = None
            if df_multi is not None and not df_multi.empty and "date" in df_multi.columns:
                today_str = datetime.now().strftime("%Y-%m-%d")
                multi_dates = df_multi["date"].astype(str).unique()
                if today_str in multi_dates:
                    df_today = df_multi[df_multi["date"].astype(str) == today_str].copy()
                    if len(df_today) >= 2 or (
                        len(df_today) == 1 and df_multi.attrs.get("source") == SBC_TIMELINE_SOURCE
                    ):
                        if "time" in df_today.columns and df_today.index.name != "time":
                            df_today = df_today.set_index("time")
                        df_intraday = df_today

            if df_intraday is None or df_intraday.empty:
                df_intraday = (preloaded["intraday"] if preloaded is not None and "intraday" in preloaded
                               else fetcher.fetch_intraday_bars(code))

            if (df_intraday is None or df_intraday.empty) and state:
                snaps = state.get("time_snapshots", {})
                if snaps:
                    rows = []
                    for t_str, s_dict in sorted(snaps.items()):
                        rows.append({
                            "time": t_str,
                            "close": float(s_dict.get("price", op if op > 0 else 1.0)),
                            "open": op if op > 0 else float(s_dict.get("price", 1.0)),
                            "high": float(s_dict.get("high", op)),
                            "low": float(s_dict.get("low", op)),
                            "vwap": float(s_dict.get("vwap", op)),
                            "turnover_rate": float(s_dict.get("turnover_rate", 0.0)),
                            "amount": float(s_dict.get("amount", 0.0))
                        })
                    if rows:
                        df_intraday = pd.DataFrame(rows).set_index("time")

            if df_intraday is not None and not df_intraday.empty:
                if (op <= min_valid_p or p <= min_valid_p):
                    if op <= min_valid_p:
                        op = float(df_intraday.iloc[0].get("open", p))
                    if p <= min_valid_p:
                        p = float(df_intraday.iloc[-1].get("close", op))
                    if hi <= min_valid_p:
                        hi = float(df_intraday['high'].max()) if 'high' in df_intraday.columns else p
                    if lo <= min_valid_p:
                        lo = float(df_intraday['low'].min()) if 'low' in df_intraday.columns else p
                    if vw <= min_valid_p:
                        vw = float(df_intraday.iloc[-1].get("vwap", p))
                    if amt <= 0:
                        amt = float(df_intraday.iloc[-1].get("amount", 0.0))
                    if to_rate <= 0:
                        to_rate = float(df_intraday.iloc[-1].get("turnover_rate", 0.0))

            df_target = df_intraday

        # 🛡️ 全模式现价与关键价格终极兜底（彻底杜绝标题栏与副标题显示 现价 0.00）
        is_timeline = df_target is not None and df_target.attrs.get("source") == SBC_TIMELINE_SOURCE
        if df_target is not None and not df_target.empty:
            last_bar = df_target.iloc[-1]
            first_bar = df_target.iloc[0]
            if is_timeline:
                day_prices = df_target.loc[df_target["date"] == last_bar["date"], "close"]
                p = float(day_prices.iloc[-1])
                if not snap:
                    op, hi, lo = float(day_prices.iloc[0]), float(day_prices.max()), float(day_prices.min())
            if p <= 0.001:
                p = float(last_bar.get("close", last_bar.get("price", op)))
            if op <= 0.001:
                op = float(first_bar.get("open", p))
            if vw <= 0.001:
                vw = float(last_bar.get("vwap", p))
            if hi <= 0.001:
                hi = float(df_target["high"].max()) if "high" in df_target.columns else p
            if lo <= 0.001:
                lo = float(df_target["low"].min()) if "low" in df_target.columns else p

        # 计算状态指纹 (用于阶段 4 入口级脏检查)
        n_bars = len(df_target) if df_target is not None and not df_target.empty else 0
        last_idx = str(df_target.index[-1]) if n_bars > 0 else ""
        last_close = float(df_target.iloc[-1].get("close", p)) if n_bars > 0 else p
        last_vol = float(df_target.iloc[-1].get("vol", df_target.iloc[-1].get("volume", 0.0))) if n_bars > 0 else 0.0
        k_src_fp = kline_source if kline_source in ("tdd", "tdx") else getattr(self, "kline_source", "tdd")
        data_fp = (code, mode, k_src_fp, n_bars, last_idx, round(last_close, 3), round(last_vol, 1),
                   round(p, 3), round(vw, 3), round(hi, 3), round(lo, 3),
                   round(amt, 2), round(to_rate, 3), repr(sigs),
                   repr(channel_info), repr(multi_vwap_snapshot),
                   _frame_content_revision(df_target) if n_bars else None,
                   repr(snap.get("auction_samples", [])), snap.get("market_phase", ""))

        payload = {
            "is_cancelled": False,
            "code": code,
            "mode": mode,
            "op": op,
            "p": p,
            "vw": vw,
            "hi": hi,
            "lo": lo,
            "amt": amt,
            "to_rate": to_rate,
            "t_min": t_min,
            "t_max": t_max,
            "df_target": df_target,
            "amplitude_history_df": df_multi if mode == "1m" else None,
            "auction_samples": snap.get("auction_samples", []),
            "market_phase": snap.get("market_phase", ""),
            "auction_price": snap.get("auction_price", 0.0),
            "last_close": float(snap.get("last_close", 0.0) or 0.0),
            "sigs": sigs,
            "multi_vwap_snapshot": multi_vwap_snapshot,
            "channel_info": channel_info,
            "data_fp": data_fp,
        }

        if on_preview and n_bars:
            on_preview(dict(payload, is_preview=True))
        if is_cancelled_func and is_cancelled_func():
            return {"is_cancelled": True}
        if is_timeline:
            # 即使走分时回退通道，也尝试本地快速解析名称，避免 ETF/基金一直显示 个股_XXXXXX
            cur_name = get_cached_stock_name(code)
            if not cur_name or cur_name.startswith("个股_") or cur_name == code:
                resolve_stock_name(code, allow_heavy=False)
            return payload

        # 网络元数据和策略均不阻塞首帧；UI 评分随后只读取此缓存。
        from ats.new_stock_fetcher import NewStockFetcher
        NewStockFetcher.refresh_ipo_calendar_background()
        resolve_stock_name(code)
        tdx_daily_pv_history = ()
        if mode in ("1m", "3d", "5d", "10d", "20d"):
            try:
                df_day_cached = fetcher.get_cached_kline_bars(code, category="day", min_count=20)
                if (df_day_cached is None or df_day_cached.empty) and getattr(getattr(self, "canvas", None), "tdx_align_enabled", True):
                    k_src_pv = kline_source if kline_source in ("tdd", "tdx") else getattr(self, "kline_source", "tdd")
                    df_day_cached = fetcher.fetch_kline_bars(code, category="day", count=45, source=k_src_pv, snapshot=snap)
                if df_day_cached is not None and not df_day_cached.empty:
                    tdx_daily_pv_history = extract_daily_pv_history(df_day_cached, is_index=normalize_tdx_target(code)[0])
            except Exception as exc:
                logger.debug(f"[对齐TDX] 提取 {code} 日线 PV 基准异常: {exc}")
        if mode in ("1m", "3d", "5d", "10d", "20d") and getattr(self, "_channel_overlay_enabled", True) and not channel_info:
            channel_info = self._fetch_channel_info_static(fetcher, code)
            if self.engine is not None:
                self.engine.invalidate_listing_metadata(code)
        if is_cancelled_func and is_cancelled_func():
            return {"is_cancelled": True}
        if mode == "1m" and n_bars and self.engine is not None and op > min_valid_p and not custom_signals and not snap.get("price_is_indicative"):
            self.engine.hydrate_from_intraday_df(code, df_target, open_price=op)
            eval_res = self.engine.evaluate_seven_nodes(
                code=code, current_time_str=datetime.now().strftime("%H:%M:%S"),
                open_price=op, price=p, high_price=hi, low_price=lo,
                vwap=vw, turnover_rate=to_rate, amount=amt,
            )
            sigs = list(state.get("signals", [])) or eval_res.get("signals", [])
        if mode in ("1m", "3d", "5d", "10d", "20d"):
            if n_bars and vwap_auto_strategy_enabled and not custom_signals:
                auto_sigs = self._eval_vwap_proactive_strategy(df_target, period_mode=mode)
                if auto_sigs:
                    sigs = auto_sigs
        payload.update(sigs=sigs, channel_info=channel_info, tdx_daily_pv_history=tdx_daily_pv_history)
        payload["data_fp"] = data_fp[:12] + (repr(sigs), repr(channel_info)) + data_fp[14:] + ("complete",)
        return payload

    def _update_title_bar(self, op: float = 0.0, cur_p: float = 0.0, last_close: float = 0.0):
        """
        【📊 顶部标题栏精简呈现与红白绿着色引擎】
        严格遵循操盘手指示：
        1. 仅保留代码、名称、开盘价与现价/收盘价，彻底剔除冗长杂乱简写 (如 [DAYGG通道])；
        2. 开盘价着色: 高开显示红色，平开显示白色，低开显示绿色；
        3. 现价着色:
           - 现价大于昨收且大于开盘价 -> 显示大红色 (#ff1744, 加粗)
           - 现价低于昨收且低于开盘价 -> 显示深绿色 (#00b050, 加粗)
           - 其余上涨情况显示红色 (#ff4444)，下跌显示绿色 (#00e676)，平盘白色 (#ffffff)；
        4. 保证在小窗口下紧凑不换行，不挤压右侧周期按钮。
        """
        self._cur_op = float(op or 0.0)
        self._cur_p = float(cur_p or 0.0)
        self._cur_last_close = float(last_close or 0.0)

        if not hasattr(self, "lbl_title") or not self.lbl_title:
            return
        code_clean = str(self.code).zfill(6)
        st_name = get_cached_stock_name(code_clean)

        # 开盘价颜色规则 (高开红、平开白、低开绿)
        if last_close > 0.001 and op > 0.001:
            if op > last_close + 1e-4:
                op_color = "#ff4444"  # 红色
            elif abs(op - last_close) <= 1e-4:
                op_color = "#ffffff"  # 平开白色
            else:
                op_color = "#00e676"  # 低开绿色
        else:
            op_color = "#e2e8f0"

        # 现价/收盘价颜色规则 (大于昨收且大于开盘是大红，低于昨收且低于开盘是深绿)
        chg_pct = ((cur_p - last_close) / last_close * 100.0) if last_close > 0.001 else 0.0
        if last_close > 0.001 and op > 0.001 and cur_p > 0.001:
            if cur_p > last_close and cur_p > op:
                p_color = "#ff1744"   # 极强: 大红色
                p_weight = "bold"
            elif cur_p < last_close and cur_p < op:
                p_color = "#00b050"   # 极弱: 深绿色
                p_weight = "bold"
            elif cur_p > last_close:
                p_color = "#ff4444"   # 红色
                p_weight = "normal"
            elif cur_p < last_close:
                p_color = "#00e676"   # 绿色
                p_weight = "normal"
            else:
                p_color = "#ffffff"   # 平盘白色
                p_weight = "normal"
        elif cur_p > 0.001 and op > 0.001:
            p_color = "#ff4444" if cur_p >= op else "#00e676"
            p_weight = "normal"
        else:
            p_color = "#e2e8f0"
            p_weight = "normal"

        # 股票代码与证券名称颜色规则 (跟开盘价与现价逻辑完全一致: 上涨显示金色，大涨显示大红色，下跌显示绿色，深跌显示深绿)
        if last_close > 0.001 and cur_p > 0.001:
            if (cur_p > last_close and cur_p > op and chg_pct >= 2.0) or chg_pct >= 3.0:
                name_color = "#ff1744"   # 大涨: 大红色
                name_weight = "bold"
            elif cur_p > last_close:
                name_color = "#ffd700"   # 上涨: 金色
                name_weight = "bold"
            elif cur_p < last_close and cur_p < op:
                name_color = "#00b050"   # 深跌破位: 深绿色
                name_weight = "bold"
            elif cur_p < last_close:
                name_color = "#00e676"   # 下跌: 绿色
                name_weight = "normal"
            else:
                name_color = "#ffffff"   # 平盘: 白色
                name_weight = "normal"
        elif cur_p > 0.001 and op > 0.001:
            if cur_p > op:
                name_color = "#ffd700"
                name_weight = "bold"
            elif cur_p < op:
                name_color = "#00e676"
                name_weight = "normal"
            else:
                name_color = "#ffffff"
                name_weight = "normal"
        else:
            name_color = "#38bdf8"
            name_weight = "bold"

        p_dec = 3 if is_fund_or_etf(code_clean) else 2
        op_str = f"{op:.{p_dec}f}" if op > 0.001 else "--"
        p_str = f"{cur_p:.{p_dec}f}" if cur_p > 0.001 else "--"

        if st_name and not st_name.startswith("个股_") and st_name != code_clean:
            cur_wt = self.windowTitle()
            if f"个股_{code_clean}" in cur_wt or f"【{code_clean} {code_clean}】" in cur_wt:
                self.setWindowTitle(f"📈 【{code_clean} {st_name}】SBC 实盘分时走势与关键阶梯基准图")

        rich_text = (
            f"<span style='color: {name_color}; font-weight: {name_weight};'>📊 {code_clean} {st_name}</span> "
            f"<span style='color: {op_color}; font-weight: bold;'>开:{op_str}</span> "
            f"<span style='color: {p_color}; font-weight: {p_weight};'>现:{p_str}</span>"
        )
        self.lbl_title.setText(rich_text)

    def _apply_chart_payload(self, payload: Dict[str, Any], is_timer_tick: bool = False):
        """【🎨 阶段2 主线程安全渲染】根据已准备好的图表载荷渲染 UI，内置入口级脏检查阻断"""
        if not payload or payload.get("is_cancelled"):
            return
        code = payload.get("code", "")
        if code != self.code:
            return

        mode = payload.get("mode", "1m")
        is_preview = bool(payload.get("is_preview"))
        is_degraded = bool(payload.get("is_degraded"))
        cache_refresh_pending = (
            getattr(self, "_cache_refresh_pending", False)
            and getattr(self, "_cache_refresh_code", "") == self.code
        )
        if cache_refresh_pending and is_preview:
            return
        data_fp = payload.get("data_fp")

        # 🚀 [阶段4 入口级脏检查] 若为定时心跳刷新，且数据与盘面指纹完全一致，短路跳过后续全部重排与重绘！
        if is_timer_tick and getattr(self, '_last_rendered_fp', None) == data_fp:
            return
        self._last_rendered_fp = data_fp

        op = payload.get("op", 0.0)
        p = payload.get("p", 0.0)
        vw = payload.get("vw", p)
        hi = payload.get("hi", p)
        lo = payload.get("lo", p)
        amt = payload.get("amt", 0.0)
        to_rate = payload.get("to_rate", 0.0)
        t_min = payload.get("t_min", 0.0)
        t_max = payload.get("t_max", 0.0)
        df_target = payload.get("df_target")
        is_timeline = df_target is not None and df_target.attrs.get("source") == SBC_TIMELINE_SOURCE
        canvas = getattr(self, "canvas", None)
        if canvas is not None:
            canvas.market_phase = payload.get("market_phase", "")
            canvas.auction_price = float(payload.get("auction_price", 0.0) or 0.0)
            if canvas.auction_price <= 0.001 and payload.get("auction_samples"):
                try:
                    canvas.auction_price = float(payload.get("auction_samples")[-1].get("price", 0.0) or 0.0)
                except Exception:
                    pass
            canvas.last_close = float(payload.get("last_close", 0.0) or 0.0)
            target_flash_p = canvas.auction_price if canvas.auction_price > 0.001 else op
            if target_flash_p > 0.001:
                canvas.trigger_open_flash(target_flash_p)
        cache_refresh_missing_today = False
        if cache_refresh_pending and df_target is not None and not df_target.empty and mode in ("1m", "3d", "5d", "10d", "20d"):
            if "date" in df_target.columns:
                cache_refresh_missing_today = str(df_target.iloc[-1].get("date", ""))[:10] != datetime.now().strftime("%Y-%m-%d")
            elif mode != "1m":
                cache_refresh_missing_today = True
            if cache_refresh_missing_today and not TDXGlobalCachePool.has_continuous_session():
                cache_refresh_missing_today = False
        if cache_refresh_pending and (is_degraded or df_target is None or df_target.empty or cache_refresh_missing_today):
            if canvas is not None:
                canvas.set_data(pd.DataFrame(), period_mode=mode)
            if cache_refresh_missing_today:
                self.lbl_title.setText(f"📊 {self.code} | TDX 重拉结果缺少今日分时")
                self.lbl_info.setText("底层缓存已清理；TDX 返回的数据不含今天，旧图不会继续显示。")
                payload["cache_refresh_missing_today"] = True
                self._finish_cache_refresh(payload, success=True)
            else:
                self.lbl_title.setText(f"📊 {self.code} | TDX 重拉未取得有效分时")
                self.lbl_info.setText("底层缓存已清理；本次未取得新行情，旧图不会继续显示。")
                self._finish_cache_refresh(payload, success=False)
            return
        if (df_target is None or df_target.empty) and canvas is not None:
            previous = getattr(canvas, "df_intraday", None)
            if (previous is not None and not previous.empty
                    and getattr(canvas, "_last_code", None) == self.code
                    and getattr(canvas, "_last_period_mode", None) == mode):
                self.lbl_info.setText("暂未取得新的完整分时，保留已有历史，后台继续回补")
                return
        if (df_target is not None and not df_target.empty and canvas is not None
                and not cache_refresh_pending
                and mode in ("1m", "3d", "5d", "10d", "20d")
                and "date" in df_target.columns
                and TDXGlobalCachePool.has_continuous_session()):
            today_str = datetime.now().strftime("%Y-%m-%d")
            if today_str not in set(df_target["date"].astype(str)):
                previous = getattr(canvas, "df_intraday", None)
                if (previous is not None and not previous.empty
                        and getattr(canvas, "_last_code", None) == self.code
                        and getattr(canvas, "_last_period_mode", None) == mode
                        and "date" in previous.columns
                        and today_str in set(previous["date"].astype(str))):
                    self.lbl_info.setText("暂未取得今日最新分时，保留当前实盘行情等待重试")
                    return
        if hasattr(self, 'canvas') and self.canvas:
            self.canvas.auction_samples = payload.get("auction_samples", [])
            self.canvas._amplitude_history_df = payload.get("amplitude_history_df")
            tdx_pv_hist = payload.get("tdx_daily_pv_history")
            if tdx_pv_hist:
                self.canvas.tdx_daily_pv_history = tuple(tdx_pv_hist)
                self.canvas._tdx_pv_code = str(self.code).zfill(6)
                self.canvas._tdx_align_cache = None
            if is_timeline:
                self.canvas.strategy_eval_result = None
            elif df_target is not None and not df_target.empty:
                previous = getattr(self.canvas, "df_intraday", None)
                if previous is not None and previous.attrs.get("source") == SBC_TIMELINE_SOURCE:
                    self.lbl_info.setText("TDX 分钟 K 线已恢复")
                    self.lbl_info.setToolTip("")
        sigs = [_chart_signal_snapshot(sig) for sig in (payload.get("sigs") or [])]
        multi_vwap_snapshot = payload.get("multi_vwap_snapshot")
        channel_info = payload.get("channel_info")

        if channel_info and hasattr(self, 'canvas') and self.canvas:
            self.canvas.channel_info = SBCIndicatorCache.put(self.code, "day", channel_info) or channel_info
            self.canvas.channel_info_code = self.code
            self.canvas.channel_info_period = "day"

        if mode in ["3d", "5d", "10d", "20d"]:
            df_multi = df_target
            if df_multi is not None and not df_multi.empty:
                cl_last = float(df_multi.iloc[-1].get("close", p))
                s_trades = [s for s in sigs if s.get("action") == "sell"]
                if s_trades:
                    t_cnt = len(s_trades)
                    win_cnt = sum(1 for s in s_trades if s.get("pnl_pct", 0) > 0)
                    win_r = (win_cnt / t_cnt * 100.0) if t_cnt > 0 else 0.0
                    win_color = "#ef4444" if win_r >= 50.0 else "#22c55e"
                    self.lbl_info.setText(
                        f"💡 🤖 <b>[全自动策略]</b> VWAP进攻+8层防守: "
                        f"共触发 <font color='#38bdf8'><b>{t_cnt}</b></font> 笔交易, "
                        f"胜率 <font color='{win_color}'><b>{win_r:.1f}%</b></font> | "
                        f"8层离场守护已拦截假反弹 (点击标记看详情)"
                    )
                    self.lbl_info.setToolTip(
                        f"💡 🤖 [全自动策略生效] VWAP进攻 + ProactiveExit 8层防守:\n"
                        f"共触发 {t_cnt} 笔交易，回测胜率 {win_r:.1f}%\n"
                        f"8层离场守护已拦截假反弹与破位亏损！点击图上买卖标记可查看单笔收益详情与持仓光束。"
                    )

                self._sync_daily_channel_to_canvas()
                self.canvas.multi_vwap_snapshot = multi_vwap_snapshot
                self.canvas.set_data(df_multi, op, vw, hi, lo, t_min, t_max, sigs, period_mode=mode)
                self.canvas.update_amplitude_data(self.code)
                self._update_title_bar(op, cl_last, self.canvas.last_close if hasattr(self, 'canvas') and self.canvas else 0.0)
                vwap_linkage = f" | 多周期结构: {multi_vwap_snapshot.structure} | {multi_vwap_snapshot.date} VWAP={multi_vwap_snapshot.vwap_1d:.2f}" if multi_vwap_snapshot and multi_vwap_snapshot.vwap_1d else ""
                if multi_vwap_snapshot and multi_vwap_snapshot.vwap_5d and multi_vwap_snapshot.complete_5d:
                    vwap_linkage += f" | 5日VWAP={multi_vwap_snapshot.vwap_5d:.2f}"
                if multi_vwap_snapshot and multi_vwap_snapshot.vwap_10d and multi_vwap_snapshot.complete_10d:
                    vwap_linkage += f" | 10日VWAP={multi_vwap_snapshot.vwap_10d:.2f}"
                self.lbl_title.setToolTip(f"【{self.code} {get_cached_stock_name(self.code)}】[{mode.upper()}多日分时] 今开={op:.2f}元, 现价={cl_last:.2f}元, VWAP={vw:.2f}元, 最高={hi:.2f}元, 最低={lo:.2f}元 | 策略买卖信号数: {len(sigs)} 步{vwap_linkage}")
                if not (is_preview or is_degraded or is_timeline):
                    self._update_unified_realtime_log(df_multi, op, cl_last, vw, hi, lo, to_rate, amt, sigs, mode=mode)
                if not (is_preview or is_degraded or is_timeline) and not payload.get('market_phase', '').startswith('auction_') and self._should_trigger_auto_eval(df_multi):
                    self._on_eval_r_clicked(toggle=False)
            else:
                self.canvas.set_data(pd.DataFrame(), op, 0.0, hi, lo, t_min, t_max, [], period_mode=mode)
                self.lbl_title.setText(f"📊 {self.code} | [{mode.upper()}多日分时] 数据不完整，正在自动重拉")
                self.lbl_info.setText("分时缓存校验未通过，VWAP策略暂停，等待自动重拉")

        elif mode in ["5m", "15m", "30m", "60m", "day", "2d", "2k", "3k", "week", "month"]:
            df_kline = df_target
            if df_kline is not None and not df_kline.empty:
                cl_last = float(df_kline.iloc[-1].get("close", p))
                self.canvas.set_kline_data(df_kline, open_p=op, vwap_p=vw, high_p=hi, low_p=lo, sell_min=t_min, sell_max=t_max, signals=sigs, period_mode=mode)
                self.canvas.update_amplitude_data(self.code)
                if getattr(self, "custom_trades_df", None) is not None:
                    t_cnt = len(self.custom_trades_df)
                    win_cnt = len(self.custom_trades_df[self.custom_trades_df['pnl_pct'] > 0]) if not self.custom_trades_df.empty else 0
                    win_r = (win_cnt / t_cnt * 100.0) if t_cnt > 0 else 0.0
                    self.lbl_title.setText(f"📊 {self.code} {get_cached_stock_name(self.code)} | [多周期通道回测] 交易:{t_cnt}笔 胜率:{win_r:.1f}% (点击标记看收益)")
                    self.lbl_title.setToolTip(f"【{self.code} {get_cached_stock_name(self.code)}】多周期通道量化回测走势图 | 共 {t_cnt} 笔交易，胜率 {win_r:.1f}% | 点击任意买卖信号标记或按 Space/[/] 键查看单笔收益与持仓光束")
                else:
                    p_disp = "2D" if mode.lower() in ("2d", "2k") else ("3D" if mode.lower() in ("3d", "3k") else mode.upper())
                    prev_c = float(df_kline.iloc[-2].get("close", 0.0)) if df_kline is not None and len(df_kline) >= 2 else (self.canvas.last_close if hasattr(self, 'canvas') and self.canvas else 0.0)
                    self._update_title_bar(op, cl_last, prev_c)
                    self.lbl_title.setToolTip(f"【{self.code} {get_cached_stock_name(self.code)}】[{p_disp}K线通道] 今开={op:.2f}元, 现价={cl_last:.2f}元, VWAP={vw:.2f}元, 最高={hi:.2f}元, 最低={lo:.2f}元 | 买卖信号数: {len(sigs)} 步")
                if not (is_preview or is_degraded):
                    self._update_unified_realtime_log(df_kline, op, cl_last, vw, hi, lo, to_rate, amt, sigs, mode=mode)
                if not (is_preview or is_degraded) and not payload.get('market_phase', '').startswith('auction_') and self._should_trigger_auto_eval(df_kline):
                    self._on_eval_r_clicked(toggle=False)

        else:
            # 默认为 1日分时 (1m)
            df_intraday = df_target
            if df_intraday is None or df_intraday.empty:
                return

            s_trades = [s for s in sigs if s.get("action") == "sell"]
            if s_trades:
                t_cnt = len(s_trades)
                win_cnt = sum(1 for s in s_trades if s.get("pnl_pct", 0) > 0)
                win_r = (win_cnt / t_cnt * 100.0) if t_cnt > 0 else 0.0
                win_color = "#ef4444" if win_r >= 50.0 else "#22c55e"
                self.lbl_info.setText(
                    f"💡 🤖 <b>[全自动策略]</b> VWAP进攻+8层防守: "
                    f"今日共触发 <font color='#38bdf8'><b>{t_cnt}</b></font> 笔交易, "
                    f"胜率 <font color='{win_color}'><b>{win_r:.1f}%</b></font> | "
                    f"8层防守守护拦截破位 (点击标记看详情)"
                )
                self.lbl_info.setToolTip(
                    f"💡 🤖 [全自动策略生效] VWAP进攻 + ProactiveExit 8层防守:\n"
                    f"今日共触发 {t_cnt} 笔交易，胜率 {win_r:.1f}%\n"
                    f"8层离场守护已拦截假反弹与破位亏损！点击图上买卖标记可查看单笔收益详情与持仓光束。"
                )

            self._sync_daily_channel_to_canvas()
            self.canvas.multi_vwap_snapshot = multi_vwap_snapshot
            self.canvas.set_data(df_intraday, op, vw, hi, lo, t_min, t_max, sigs, period_mode="1m")
            self.canvas.update_amplitude_data(self.code)
            self._update_title_bar(op, p, self.canvas.last_close if hasattr(self, 'canvas') and self.canvas else 0.0)
            vwap_linkage = ""
            if multi_vwap_snapshot:
                vwap_linkage = f" | 多周期结构={multi_vwap_snapshot.structure}"
                if multi_vwap_snapshot.vwap_5d and multi_vwap_snapshot.complete_5d:
                    vwap_linkage += f" | 5日VWAP={multi_vwap_snapshot.vwap_5d:.2f}元"
                if multi_vwap_snapshot.vwap_10d and multi_vwap_snapshot.complete_10d:
                    vwap_linkage += f" | 10日VWAP={multi_vwap_snapshot.vwap_10d:.2f}元"
            self.lbl_title.setToolTip(f"【{self.code} {get_cached_stock_name(self.code)}】今开={op:.2f}元, 现价={p:.2f}元, VWAP={vw:.2f}元, 最高={hi:.2f}元, 最低={lo:.2f}元 | 买卖信号数: {len(sigs)} 步{vwap_linkage}")
            if not (is_preview or is_degraded or is_timeline):
                self._update_unified_realtime_log(df_intraday, op, p, vw, hi, lo, to_rate, amt, sigs, mode="1m")
            if not (is_preview or is_degraded or is_timeline) and not payload.get('market_phase', '').startswith('auction_') and self._should_trigger_auto_eval(df_intraday):
                self._on_eval_r_clicked(toggle=False)

        phase = payload.get("market_phase", "")
        if is_timeline:
            source_info = "TDX 分时走势 · 均价为估算，等待盘口与分钟 K 线恢复"
            if df_target.attrs.get("freshness") == "delayed":
                source_info += f" · 最新分时 {df_target['time_only'].iloc[-1]}"
            self.lbl_info.setText(source_info)
            self.lbl_info.setToolTip(source_info)
        elif phase.startswith("auction_"):
            label = "虚拟撮合价（未成交，不计入VWAP）" if phase == "auction_indicative" else "09:25竞价成交/开盘价"
            if phase == "auction_pending":
                label = "竞价已结束，等待主站确认成交价"
            auc_val = float(payload.get('auction_price', 0.0) or 0.0)
            lc_val = float(payload.get('last_close', 0.0) or 0.0)
            gap_str = ""
            if lc_val > 0.001 and auc_val > 0.001:
                g_pct = (auc_val - lc_val) / lc_val * 100.0
                tag = "🔥高开" if g_pct >= 0.05 else ("💧低开" if g_pct <= -0.05 else "平开")
                gap_str = f" ({tag} {g_pct:+.2f}%)"
            self.lbl_info.setText(f"{label}: {auc_val:.2f}{gap_str} | 历史分时保留")
        elif is_degraded:
            self.lbl_info.setText("行情已加载，策略或指标暂不可用，等待重试")
        elif is_preview:
            message = "显示最近行情，正在更新行情与策略…" if payload.get("is_cached_preview") else "行情已加载，正在更新策略与指标…"
            self.lbl_info.setText(message)

        # ⚡ 实时评估并触发 SBC 异动时刻窗口级注意力提醒 (横幅高亮 + 窗口外框脉冲闪烁 + 标题栏动态标识)
        if not is_timeline:
            try:
                self._evaluate_and_update_sbc_attention(
                    op=op, p=p, vw=vw, hi=hi, lo=lo, sigs=sigs,
                    multi_vwap_snapshot=multi_vwap_snapshot,
                    channel_info=getattr(self.canvas, "channel_info", None) if hasattr(self, "canvas") else None,
                )
            except Exception as e_att:
                logger.debug(f"[SBC] attention evaluate error: {e_att}")

        if cache_refresh_pending:
            self._finish_cache_refresh(payload, success=True)

    def _do_ack_single_attention_banner(self):
        """单窗口收起当前已确认的 SBC 异动提醒横幅并停止外框闪烁"""
        self._acked_attention_sig = getattr(self, "_last_attention_sig", None)
        if hasattr(self, "sbc_attention_banner") and self.sbc_attention_banner:
            self.sbc_attention_banner.setVisible(False)
        if hasattr(self, "_border_pulse_timer") and self._border_pulse_timer.isActive():
            self._border_pulse_timer.stop()
        if hasattr(self, "canvas") and self.canvas:
            self.canvas.setStyleSheet("")

    def _ack_sbc_attention_banner(self):
        """手动收起当前已确认的 SBC 异动提醒横幅 (支持 Alt+点击 批量联动收起全部窗口横幅)"""
        if is_alt_modifier_active():
            self._ack_all_sbc_attention_banners()
        else:
            self._do_ack_single_attention_banner()

    def _ack_all_sbc_attention_banners(self):
        """【⚡ 全局联动收起所有 SBC 窗口的异动提醒横幅】
        当操盘手按住 Alt 点击 '✕ 关 (X)' 按钮或按下 Alt+X 时调用：
        瞬间遍历所有存活的 SBC 窗口，批量隐藏异动横幅并停止呼吸闪烁。
        """
        count = 0
        mgr = SBCWindowMemoryManager.get_instance()
        active_dialogs = mgr.get_active_dialogs()
        seen_ptrs = set()
        for dlg in active_dialogs:
            try:
                if dlg and hasattr(dlg, '_do_ack_single_attention_banner'):
                    dlg._do_ack_single_attention_banner()
                    seen_ptrs.add(id(dlg))
                    count += 1
            except Exception:
                pass
        try:
            for w in QApplication.topLevelWidgets():
                if isinstance(w, SBCIntradayChartDialog) and id(w) not in seen_ptrs:
                    try:
                        if hasattr(w, '_do_ack_single_attention_banner'):
                            w._do_ack_single_attention_banner()
                            count += 1
                    except Exception:
                        pass
        except Exception:
            pass
        logger.info("⚡ [SBC全局联动] 已批量收起全部 %d 个已打开窗口的异动提醒横幅！", count)

    def set_all_sbc_auction_visible(self, visible: bool):
        """【⚡ 全局联动设置所有 SBC 窗口集合竞价图的可见性】
        当操盘手按住 Alt 点击竞价关闭按钮或按下 Alt+C 时调用。
        """
        count = 0
        mgr = SBCWindowMemoryManager.get_instance()
        active_dialogs = mgr.get_active_dialogs()
        seen_ptrs = set()
        for dlg in active_dialogs:
            try:
                if dlg and hasattr(dlg, 'canvas') and dlg.canvas:
                    dlg.canvas.show_auction_chart = bool(visible)
                    if getattr(dlg.canvas, 'btn_close_auction', None):
                        dlg.canvas.btn_close_auction.setVisible(bool(visible) and bool(getattr(dlg.canvas, "auction_samples", [])))
                    dlg.canvas.update()
                    seen_ptrs.add(id(dlg))
                    count += 1
            except Exception:
                pass
        try:
            for w in QApplication.topLevelWidgets():
                if isinstance(w, SBCIntradayChartDialog) and id(w) not in seen_ptrs:
                    try:
                        if hasattr(w, 'canvas') and w.canvas:
                            w.canvas.show_auction_chart = bool(visible)
                            if getattr(w.canvas, 'btn_close_auction', None):
                                w.canvas.btn_close_auction.setVisible(bool(visible) and bool(getattr(w.canvas, "auction_samples", [])))
                            w.canvas.update()
                            count += 1
                    except Exception:
                        pass
        except Exception:
            pass
        action_str = "显示" if visible else "关闭"
        logger.info("⚡ [SBC全局联动] 已批量%s全部 %d 个已打开窗口的集合竞价图！", action_str, count)

    def _on_border_pulse_tick(self):
        """窗口画布外框呼吸脉冲闪烁提醒，帮助操盘手在多窗口平铺时一眼锁定异动窗口"""
        if not hasattr(self, "canvas") or not self.canvas:
            self._border_pulse_timer.stop()
            return
        self._border_pulse_step += 1
        if self._border_pulse_step > 10:
            self._border_pulse_timer.stop()
            c_primary = self._border_pulse_colors[0]
            self.canvas.setStyleSheet(f"border: 1.5px solid {c_primary}; border-radius: 3px;")
            return
        c_now = self._border_pulse_colors[self._border_pulse_step % 2]
        w_px = 2 if (self._border_pulse_step % 2 == 0) else 1
        self.canvas.setStyleSheet(f"border: {w_px}px solid {c_now}; border-radius: 3px;")

    def _evaluate_and_update_sbc_attention(
        self,
        op: float,
        p: float,
        vw: float,
        hi: float,
        lo: float,
        sigs: list,
        multi_vwap_snapshot: Any = None,
        channel_info: Optional[Dict[str, Any]] = None,
    ):
        """
        【⚡ SBC 盯盘异动时刻窗口级注意力提醒引擎】
        结合 UltraShortAnomalyEngine、SBC 支撑/反转位、多日均价线与分时 B/S 信号，
        在窗口顶部弹出醒目横幅、触发画布边框脉冲呼吸闪烁及窗口标题栏状态提醒。
        """
        if not hasattr(self, "sbc_attention_banner") or self.sbc_attention_banner is None:
            return
        code_clean = str(self.code).zfill(6)
        st_name = get_cached_stock_name(code_clean)

        # 1. 查询超短特异赛马与 SBC 多日分时缓存引擎
        h_item = None
        sbc_meta = None
        try:
            from ats.ultra_short_anomaly_engine import UltraShortAnomalyEngine
            eng = UltraShortAnomalyEngine.get_instance()
            h_item = eng.get_stock_item(code_clean)
            today_str = datetime.now().strftime("%Y-%m-%d")
            sbc_meta = eng._inspect_sbc_intraday_cache(code_clean, today_str)
        except Exception:
            pass

        ch_info = channel_info or SBCIndicatorCache.get(code_clean, "day") or {}
        ch_supp = float(ch_info.get("ch_supp", 0.0) or 0.0)
        rev_line = float(ch_info.get("rev", 0.0) or 0.0)
        vwap_5d = float(getattr(multi_vwap_snapshot, "vwap_5d", 0.0) or 0.0) if multi_vwap_snapshot else 0.0

        last_sig = sigs[-1] if sigs else None
        last_sig_act = str(last_sig.get("action", "")).lower() if isinstance(last_sig, dict) else ""
        last_sig_price = float(last_sig.get("price", p) or p) if isinstance(last_sig, dict) else p
        last_sig_label = str(last_sig.get("label", "") or last_sig.get("reason", "")) if isinstance(last_sig, dict) else ""

        level = ""
        banner_html = ""
        sig_key = None

        if h_item is not None and h_item.horse_state in ("KEEP_STRONG_ACCEL", "HORSE_SURGE_EMERGE"):
            level = "SURGE"
            banner_html = (
                f"🚨 <b>{h_item.horse_label}</b> | "
                f"<font color='#ffd700'>{h_item.base_label}</font> | "
                f"{h_item.reason} (现价 <b>{p:.2f}</b> / 均线 {vw:.2f})"
            )
            sig_key = (code_clean, "SURGE", h_item.horse_state, h_item.base_pattern)
        elif sbc_meta and sbc_meta.get("hit") and op > 0 and p >= max(op * 0.995, vw):
            level = "SURGE"
            banner_html = (
                f"📈 <b>连杀小企稳·高开加速</b> | 今开 <b>{op:.2f}</b> 现价 <b>{p:.2f}</b> (站稳均线 {vw:.2f})"
            )
            sig_key = (code_clean, "SBC_KILL_ACCEL", round(op, 1))
        elif rev_line > 0 and p >= rev_line and op < rev_line * 1.015 and p >= vw > 0:
            level = "SURGE"
            v5_str = f" & 5日均线 {vwap_5d:.2f}" if (vwap_5d > 0 and p >= vwap_5d) else ""
            banner_html = (
                f"🚀 <b>突破反转线 <font color='#38bdf8'>{rev_line:.2f}</font> 加速</b> | "
                f"现价 <b>{p:.2f}</b> 站稳分时均线 {vw:.2f}{v5_str}"
            )
            sig_key = (code_clean, "REV_BREAK", round(rev_line, 2))
        elif last_sig_act == "buy":
            level = "BUY_STABILIZE"
            supp_note = f" (贴近支撑 {ch_supp:.2f})" if (ch_supp > 0 and abs(last_sig_price - ch_supp) / ch_supp <= 0.025) else ""
            banner_html = (
                f"🎯 <b>分时B点点火</b> @ <b>{last_sig_price:.2f}元</b>{supp_note} | 现价 <b>{p:.2f}</b>"
            )
            sig_key = (code_clean, "BUY_SIG", round(last_sig_price, 2), len(sigs))
        elif h_item is not None and h_item.base_pattern != "NONE" and h_item.horse_state == "STAGE_BASE_WATCH":
            level = "BUY_STABILIZE"
            banner_html = (
                f"🛡️ <b>{h_item.base_label}</b> | 关注突破颈线 <b>{h_item.neck_price:.2f}元</b> 加速"
            )
            sig_key = (code_clean, "BASE_WATCH", h_item.base_pattern)
        elif ch_supp > 0 and lo <= ch_supp * 1.012 and p >= max(ch_supp, vw) and vw > 0:
            level = "BUY_STABILIZE"
            banner_html = (
                f"🛡️ <b>回踩支撑 <font color='#00ff88'>{ch_supp:.2f}</font> 企稳</b> | "
                f"低点 <b>{lo:.2f}</b> 承接拉回均线，现价 <b>{p:.2f}</b>"
            )
            sig_key = (code_clean, "SUPP_REBOUND", round(ch_supp, 2))
        elif h_item is not None and h_item.horse_state == "OVERHEAT_CULL_EXIT":
            level = "EXIT_WARN"
            banner_html = (
                f"⚠️ <b>过热未加速·去弱出局</b> | {h_item.reason}，建议防守"
            )
            sig_key = (code_clean, "OVERHEAT_CULL")
        elif last_sig_act == "sell":
            level = "EXIT_WARN"
            banner_html = (
                f"⚠️ <b>分时S点离场防守</b> @ <b>{last_sig_price:.2f}元</b> | 现价 <b>{p:.2f}</b>"
            )
            sig_key = (code_clean, "SELL_SIG", round(last_sig_price, 2), len(sigs))

        if not level:
            self.sbc_attention_banner.setVisible(False)
            return

        if sig_key == getattr(self, "_acked_attention_sig", None):
            return

        self.lbl_sbc_attention.setText(banner_html)
        if level == "SURGE":
            self.sbc_attention_banner.setStyleSheet("""
                QFrame {
                    background: qlineargradient(x1:0, y1:0, x2:1, y2:0, stop:0 #4a153b, stop:0.5 #5c240e, stop:1 #2a1225);
                    border: 1.5px solid #ffd700;
                    border-radius: 4px;
                }
            """)
            self._border_pulse_colors = ("#ffd700", "#ff1744")
        elif level == "BUY_STABILIZE":
            self.sbc_attention_banner.setStyleSheet("""
                QFrame {
                    background: qlineargradient(x1:0, y1:0, x2:1, y2:0, stop:0 #0f3828, stop:0.5 #183b32, stop:1 #102420);
                    border: 1.5px solid #00ff88;
                    border-radius: 4px;
                }
            """)
            self._border_pulse_colors = ("#00ff88", "#ffd700")
        else:
            self.sbc_attention_banner.setStyleSheet("""
                QFrame {
                    background: qlineargradient(x1:0, y1:0, x2:1, y2:0, stop:0 #451212, stop:0.5 #521b12, stop:1 #2b1010);
                    border: 1.5px solid #ff5252;
                    border-radius: 4px;
                }
            """)
            self._border_pulse_colors = ("#ff5252", "#ff9100")

        self.sbc_attention_banner.setVisible(True)

        if sig_key != getattr(self, "_last_attention_sig", None):
            self._last_attention_sig = sig_key
            self._border_pulse_step = 0
            if not self._border_pulse_timer.isActive():
                self._border_pulse_timer.start()
            try:
                app = QApplication.instance()
                if app is not None and self.isVisible():
                    app.alert(self, 3500)
            except Exception:
                pass

    def _on_refresh_btn_clicked(self):
        """点击刷新按钮：单击刷新当前，按住 Alt 点击联动所有窗口错峰刷新"""
        if is_alt_modifier_active():
            sync_all_open_sbc_reload(trigger_dlg=self)
        else:
            self.reload_chart()

    def reload_chart(self, is_timer_tick: bool = False, force_sync: bool = False,
                     preloaded: Optional[Dict[str, Any]] = None):
        # 清缓存后的这一轮必须直接从 TDX 拉取，不能被共享分发器的旧预加载批次覆盖。
        if (getattr(self, "_cache_refresh_pending", False)
                and getattr(self, "_cache_refresh_code", "") == self.code
                and preloaded is not None):
            return

        # 保持输入框与当前标的代码+名称同步 (非编辑输入状态下)
        if hasattr(self, 'txt_switch_code') and self.txt_switch_code and not self.txt_switch_code.hasFocus():
            expected_display = self._format_code_with_name(self.code)
            if self.txt_switch_code.text() != expected_display:
                self.txt_switch_code.setText(expected_display)

        if is_timer_tick:
            # 1. 窗口关闭/隐藏保护：若窗口已经不可见，彻底跳过轮询与计算
            if not self.isVisible():
                if hasattr(self, 'poll_timer') and self.poll_timer and self.poll_timer.isActive():
                    self.poll_timer.stop()
                return

            # 2. 交易时段自适应判断：非交易时段降低轮询开销与日志刷屏
            is_trading = False
            try:
                from JohnsonUtil import commonTips as cct
                is_trading = bool(cct.get_work_time())
            except Exception:
                now = datetime.now()
                is_trading = (now.weekday() < 5) and ((9, 15) <= (now.hour, now.minute) <= (11, 30) or (13, 0) <= (now.hour, now.minute) <= (15, 5))

            if not is_trading:
                # 非交易期按电源模式退避（standby=60s / deep_low_power=180s）
                try:
                    from power_mode_bridge import adaptive_interval_ms as _pmb_ms
                    _off_ms = int(_pmb_ms(60000, 60000, 180000))
                except Exception:
                    _off_ms = 60000
                if hasattr(self, 'poll_timer') and self.poll_timer and self.poll_timer.interval() != _off_ms:
                    self.poll_timer.setInterval(_off_ms)
                # 非交易期跳过空心跳，周期切换返回的新批次仍须应用。
                if getattr(self, '_has_initial_loaded', False) and preloaded is None:
                    return
            else:
                # 实盘交易期恢复轮询 (对齐 cct.ats_tdx_interval 全局基准)
                _tdx_ms = int(float(getattr(cct, 'ats_tdx_interval', 5.0) or 5.0) * 1000) if cct else 5000
                if hasattr(self, 'poll_timer') and self.poll_timer and self.poll_timer.interval() != _tdx_ms:
                    self.poll_timer.setInterval(max(1000, _tdx_ms))

        self._has_initial_loaded = True

        mode = getattr(self, '_current_period_mode', '1m')
        if not force_sync and getattr(self, 'async_load_enabled', True) and self._load_inflight:
            inflight = getattr(self, "_inflight_request", None)
            same_target = (inflight is not None and inflight[0] == self.code and inflight[1] == mode)
            # 后台定时分发到达且目标标的与周期未变时，不打断正在完成的同目标拉取，
            # 等当前结果交付后再按 _pending_load 决定是否续刷。
            if not (is_timer_tick and same_target):
                self._load_epoch += 1
            self._pending_load = (is_timer_tick, preloaded)
            return
        self._load_epoch += 1
        cur_epoch = self._load_epoch
        cur_code = self.code
        cur_kline_source = getattr(self, "kline_source", "tdd")
        self._inflight_request = (cur_code, mode, is_timer_tick)

        # 同步模式分支 (兼容单测与离线强制执行)
        if force_sync or not getattr(self, 'async_load_enabled', True):
            payload = self._do_fetch_chart_data(
                code=cur_code,
                mode=mode,
                custom_signals=getattr(self, "custom_signals", None),
                custom_kline_df=getattr(self, "custom_kline_df", None),
                custom_trades_df=getattr(self, "custom_trades_df", None),
                vwap_auto_strategy_enabled=getattr(self, "vwap_auto_strategy_enabled", True),
                channel_info=getattr(self.canvas, "channel_info", None) if hasattr(self, 'canvas') else None,
                preloaded=preloaded,
                kline_source=cur_kline_source,
            )
            self._apply_chart_payload(payload, is_timer_tick=is_timer_tick)
            return

        # 异步工作线程分支 (阶段2 彻底剥离主线程网络阻塞)
        self._load_inflight = True
        custom_signals = getattr(self, "custom_signals", None)
        custom_kline_df = getattr(self, "custom_kline_df", None)
        custom_trades_df = getattr(self, "custom_trades_df", None)
        auto_strategy = getattr(self, "vwap_auto_strategy_enabled", True)
        channel_info = getattr(self.canvas, "channel_info", None) if hasattr(self, 'canvas') else None
        current_frame = getattr(self.canvas, "df_intraday", None)
        should_preview = (not is_timer_tick or current_frame is None or current_frame.empty
                          or getattr(self.canvas, "_last_code", None) != cur_code
                          or getattr(self.canvas, "_last_period_mode", None) != mode)
        preview_payload = None
        def publish_preview(payload):
            nonlocal preview_payload
            preview_payload = dict(payload)
            if not should_preview:
                return
            payload["is_timer_tick"] = is_timer_tick
            payload["data_fp"] += ("preview",)
            try:
                self._async_chart_data_ready.emit(cur_epoch, cur_code, mode, payload)
            except RuntimeError:
                pass
        def _bg_fetch_worker():
            fetch_start = time.perf_counter()
            payload = {"is_cancelled": True}
            try:
                payload = self._do_fetch_chart_data(
                    code=cur_code,
                    mode=mode,
                    custom_signals=custom_signals,
                    custom_kline_df=custom_kline_df,
                    custom_trades_df=custom_trades_df,
                    vwap_auto_strategy_enabled=auto_strategy,
                    channel_info=channel_info,
                    is_cancelled_func=lambda: cur_epoch != self._load_epoch,
                    preloaded=preloaded,
                    on_preview=publish_preview,
                    kline_source=cur_kline_source,
                )
            except Exception as e:
                logger.debug(f"[SBC] 异步取数提示: {e}")
                if preview_payload is not None:
                    payload = dict(preview_payload, is_preview=False, is_degraded=True)
                    payload["data_fp"] += ("degraded",)
                elif (getattr(self, "_cache_refresh_pending", False)
                      and getattr(self, "_cache_refresh_code", "") == cur_code):
                    payload = {
                        "is_cancelled": False, "code": cur_code, "mode": mode,
                        "df_target": pd.DataFrame(), "fetch_error": str(e),
                    }
            finally:
                if not isinstance(payload, dict):
                    payload = {"is_cancelled": True}
                payload["is_timer_tick"] = is_timer_tick
                if os.environ.get("SBC_PERF") == "1":
                    print(f"[SBC PERF] {cur_code} strategy/data: {(time.perf_counter() - fetch_start) * 1000:.0f} ms", flush=True)
                try:
                    self._async_chart_data_ready.emit(cur_epoch, cur_code, mode, payload)
                except RuntimeError:
                    pass

        threading.Thread(target=_bg_fetch_worker, daemon=True).start()

    def _on_async_chart_data_arrived(self, epoch: int, code: str, mode: str, payload: object):
        """【🛡️ 阶段2 Epoch Guard 门禁】槽函数接收异步工作线程传回数据，严格防串屏"""
        if isinstance(payload, dict) and payload.get("is_preview"):
            if (not getattr(self, "_is_closing", False)
                    and epoch == getattr(self, "_load_epoch", 0)
                    and code == self.code
                    and mode == getattr(self, "_current_period_mode", "1m")
                    and self._pending_load is None):
                self._apply_chart_payload(payload, is_timer_tick=payload.get("is_timer_tick", False))
            return
        self._load_inflight = False
        self._inflight_request = None
        pending = self._pending_load
        self._pending_load = None
        valid_for_current = (
            not getattr(self, "_is_closing", False)
            and isinstance(payload, dict)
            and not payload.get("is_cancelled")
            and epoch == getattr(self, '_load_epoch', 0)
            and code == self.code
            and mode == getattr(self, '_current_period_mode', '1m')
        )
        if valid_for_current:
            is_timer_tick = payload.get("is_timer_tick", False)
            render_start = time.perf_counter() if os.environ.get("SBC_PERF") == "1" else 0.0
            self._apply_chart_payload(payload, is_timer_tick=is_timer_tick)
            if render_start:
                print(f"[SBC PERF] {code} Qt render: {(time.perf_counter() - render_start) * 1000:.0f} ms", flush=True)
        if pending is not None and not getattr(self, "_is_closing", False):
            self.reload_chart(is_timer_tick=pending[0], preloaded=pending[1])

    def _sync_daily_channel_to_canvas(self):
        """【⚡ 通道对齐】为分时图同步对齐日线/K线通道支撑、反转与关键阶梯位"""
        if not hasattr(self, 'canvas') or not self.canvas:
            return
        if not getattr(self, "_channel_overlay_enabled", True):
            return
        try:
            code = str(self.code)
            if (getattr(self.canvas, "channel_info_code", "") == code
                    and getattr(self.canvas, "channel_info_period", "") == "day"
                    and getattr(self.canvas, "channel_info", None)):
                return
            # 网络补全已在 _do_fetch_chart_data 的工作线程执行；渲染线程只读缓存。
            info = SBCIndicatorCache.get(code, "day")
            self.canvas.channel_info = info or {}
            self.canvas.channel_info_code = code
            self.canvas.channel_info_period = "day"
        except Exception:
            pass

    def _update_unified_realtime_log(
        self,
        df_bars: pd.DataFrame,
        op: float,
        p: float,
        vw: float,
        hi: float,
        lo: float,
        to_rate: float,
        amt: float,
        sigs: list,
        mode: str = "1m"
    ):
        """
        【📋 SBC 实时阶段数据日志 (TDX行情 + 策略风控合一呈现引擎)】
        严格落实操盘手指令：
        1. 控制台高频/调试日志沉淀至 SBC 数据日志框中，打开窗口直接可见；
        2. 只显示当前实时阶段的日志，清爽、聚焦当下；
        3. 策略严控，杜绝重复买卖，严格落实 A 股 T+1 制度与单日防重叠开仓约束；
        4. TDX 行情通信与网络健康 + 实时策略研判 + 持仓风控合二为一显示。
        """
        try:
            self._last_log_args = ((df_bars, op, p, vw, hi, lo, to_rate, amt, sigs), {"mode": mode})
            if hasattr(self, 'log_box') and self.log_box and not self.log_box.isVisible():
                return
            now_str = datetime.now().strftime("%H:%M:%S")
            st_name = get_cached_stock_name(self.code)

            # 1. 行情与通信数据通道诊断
            server_info = "TDX行情服务器"
            fetcher = getattr(self, "fetcher", None)
            if fetcher and hasattr(fetcher, "best_server") and fetcher.best_server:
                srv = fetcher.best_server
                server_info = f"{srv.get('name', 'TDX')} ({srv.get('ip', '')}:{srv.get('port', 7709)})"
            elif fetcher and hasattr(fetcher, "server_name") and fetcher.server_name:
                server_info = fetcher.server_name

            k_src = getattr(self, "kline_source", "tdd")
            if k_src == "tdd" and mode.lower() in ("day", "2d", "2k", "3d", "3k"):
                conn_name = "📁 本地TDD权威日线数据源"
                conn_desc = "本地权威日线 (已计算通达信通道引擎与技术指标)"
            else:
                conn_name = "🌐 TDX行情网络通道"
                conn_desc = server_info

            k_count = len(df_bars) if df_bars is not None and not df_bars.empty else 0
            chg_pct = ((p - op) / op * 100.0) if op > 0 else 0.0

            # 2. 实时形态与反转识别
            reversal_info = {}
            if df_bars is not None and not df_bars.empty and detect_vwap_displacement_reversal is not None:
                try:
                    reversal_info = detect_vwap_displacement_reversal(df_bars)
                except Exception:
                    reversal_info = {}
            is_reversal = bool(reversal_info.get("is_reversal", False))
            higher_low = float(reversal_info.get("higher_low", lo))
            prev_low = float(reversal_info.get("prev_low", lo))
            prev_high = float(reversal_info.get("prev_high", hi))

            # 3. 严格 T+1 与持仓防重叠状态审查
            holding_status = "空仓观望"
            current_holding_sig = None
            buy_count = 0
            sell_count = 0
            for s in (sigs or []):
                act = s.get("action")
                if act == "buy":
                    buy_count += 1
                    if s.get("holding_status") in ["open", "open_holding"]:
                        current_holding_sig = s
                        holding_status = "持仓中"
                elif act == "sell":
                    sell_count += 1

            # 辅助函数：根据涨跌返回红绿 HTML 格式 (涨红跌绿，重点呈现)
            def _html_price_chg(curr_p: float, base_p: float) -> str:
                pct = ((curr_p - base_p) / base_p * 100.0) if base_p > 0 else 0.0
                if pct > 0.001:
                    return f'<span style="color:#ff4444; font-weight:bold;">{curr_p:.2f}元 (+{pct:.2f}%)</span>'
                elif pct < -0.001:
                    return f'<span style="color:#00ff88; font-weight:bold;">{curr_p:.2f}元 ({pct:.2f}%)</span>'
                else:
                    return f'<span style="color:#f1f5f9; font-weight:bold;">{curr_p:.2f}元 (+0.00%)</span>'

            def _html_pnl(pct_val: float) -> str:
                if pct_val > 0.001:
                    return f'<span style="color:#ff4444; font-weight:bold;">+{pct_val:.2f}%</span>'
                elif pct_val < -0.001:
                    return f'<span style="color:#00ff88; font-weight:bold;">{pct_val:.2f}%</span>'
                else:
                    return f'<span style="color:#f1f5f9; font-weight:bold;">+0.00%</span>'

            html_lines = []
            ts_html = f'<span style="color:#64748b;">[{now_str}]</span>'

            # 1. 数据摄入通道与健康度
            html_lines.append(
                f'{ts_html} <span style="color:#38bdf8; font-weight:bold;">🚀 【数据摄入通道】</span>'
                f'数据源: <span style="color:#22c55e; font-weight:bold;">{conn_name}</span> | '
                f'节点: <span style="color:#94a3b8;">{conn_desc}</span> | '
                f'标的: <span style="color:#ffffff; font-weight:bold;">{self.code} {st_name}</span> | '
                f'周期: <span style="color:#38bdf8; font-weight:bold;">{mode.upper()}</span> | '
                f'K线摄入: <span style="color:#f8fafc;">{k_count} 条</span>'
            )

            # 2. 实时量价基准 (价格涨红跌绿)
            amt_str = f"{amt/1e8:.2f}亿元" if amt >= 1e8 else (f"{amt/1e4:.1f}万元" if amt >= 1e4 else f"{amt:.0f}元")
            to_str = f"{to_rate:.2f}%" if to_rate > 0 else "0.00%"
            html_lines.append(
                f'{ts_html} <span style="color:#ffd700; font-weight:bold;">📈 【实时量价基准】</span>'
                f'今开: <span style="color:#f1f5f9; font-weight:bold;">{op:.2f}元</span> | '
                f'现价: {_html_price_chg(p, op)} | '
                f'VWAP均价: <span style="color:#ffd700; font-weight:bold;">{vw:.2f}元</span> | '
                f'极值: [<span style="color:#00ff88; font-weight:bold;">{lo:.2f}</span>, <span style="color:#ff4444; font-weight:bold;">{hi:.2f}</span>] | '
                f'换手: <span style="color:#f1f5f9;">{to_str}</span> | '
                f'成交额: <span style="color:#f1f5f9;">{amt_str}</span>'
            )

            # 3. 实时策略研判
            if is_reversal:
                disp_pct = reversal_info.get("vwap_displacement_pct", 0.0)
                html_lines.append(
                    f'{ts_html} <span style="color:#fb923c; font-weight:bold;">⚔️ 【实时策略研判】</span>'
                    f'反转结构: <span style="color:#f8fafc; font-weight:bold;">【底抬高企稳 + VWAP位移向上】</span>'
                    f'次低点 <span style="color:#00ff88; font-weight:bold;">{higher_low:.2f}元</span> > 前低 <span style="color:#94a3b8;">{prev_low:.2f}元</span> | '
                    f'VWAP上移 <span style="color:#ff4444; font-weight:bold;">+{disp_pct:.1f}%</span> | '
                    f'逼近前高 <span style="color:#ff4444; font-weight:bold;">{prev_high:.2f}元</span>'
                )
            else:
                html_lines.append(
                    f'{ts_html} <span style="color:#60a5fa; font-weight:bold;">🔍 【实时策略研判】</span>'
                    f'双组联审: 激进组捕捉动能突破 + 保守组审查形态清晰度与犹豫期 | 严守纪律开仓门槛'
                )

            # 4. 持仓与 T+1 风控
            if current_holding_sig is not None:
                e_p = float(current_holding_sig.get("price", p))
                e_t = str(current_holding_sig.get("time", ""))
                e_d = str(current_holding_sig.get("date", "今日"))
                unrealized_pnl = ((p - e_p) / e_p * 100.0) if e_p > 0 else 0.0
                def_stop = higher_low * 0.99 if higher_low > 0 else (e_p * 0.98)
                html_lines.append(
                    f'{ts_html} <span style="color:#c084fc; font-weight:bold;">🛡️ 【持仓与T+1风控】</span>'
                    f'状态: <span style="color:#fbbf24; font-weight:bold;">[已开仓持仓]</span> '
                    f'成本: <span style="color:#f1f5f9; font-weight:bold;">{e_p:.2f}元</span> ({e_t}) | '
                    f'浮动盈亏: {_html_pnl(unrealized_pnl)} | '
                    f'🔒 <span style="color:#94a3b8;">严格执行 A股 T+1 制度 (开仓日锁定禁卖)</span>'
                )
                html_lines.append(
                    f'{ts_html} <span style="color:#38bdf8; font-weight:bold;">🎯 【防重复买卖严控】</span>'
                    f'开仓日: <span style="color:#f8fafc;">{e_d}</span> (单日限开仓1次，严禁同日反复买卖) | '
                    f'次低点动态防守线: <span style="color:#00ff88; font-weight:bold;">{def_stop:.2f}元</span>'
                )
            else:
                html_lines.append(
                    f'{ts_html} <span style="color:#94a3b8; font-weight:bold;">🛡️ 【持仓与T+1风控】</span>'
                    f'状态: <span style="color:#94a3b8;">[空仓观望中]</span> | '
                    f'开仓防重叠: 严格执行单日单次开仓防重叠机制，杜绝高频日内反复开平仓'
                )
                html_lines.append(
                    f'{ts_html} <span style="color:#38bdf8; font-weight:bold;">🎯 【开仓准入严控】</span>'
                    f'当前无持仓 | 仅当双组共识通过或底抬高VWAP位移反转突破时批准试探仓 (10%~25%)'
                )

            # 5. 运行结论
            html_lines.append(
                f'{ts_html} <span style="color:#34d399; font-weight:bold;">✅ 【运行结论】</span>'
                f'TDX行情摄入与图元渲染正常 | 8层主动防守待命中 | 数据日志仅呈现当前实时阶段。'
            )

            html_body = '<div style="line-height:145%; color:#cbd5e1; font-family:Consolas, \'Microsoft YaHei\', sans-serif;">' + "<br/>".join(html_lines) + "</div>"
            if hasattr(self, "txt_log") and self.txt_log is not None:
                # 仅当富文本有实质内容变动时才重刷，保持滚动条平稳
                if getattr(self, "_last_unified_log_html", None) != html_body:
                    self._last_unified_log_html = html_body
                    sb = self.txt_log.verticalScrollBar()
                    pos = sb.value() if sb else 0
                    self.txt_log.setHtml(html_body)
                    if sb:
                        sb.setValue(pos)
        except Exception as err:
            logger.debug(f"_update_unified_realtime_log error: {err}")



def find_existing_sbc_window_by_code(code: str) -> Optional[SBCIntradayChartDialog]:
    """【🔍 查找指定标的已打开的 SBC 窗口】
    优先 0 毫秒从 SBCWindowMemoryManager 内存持久化中心 O(1) 检索，彻底淘汰 topLevelWidgets 全局扫描！
    """
    if not code:
        return None
    c_clean = "".join(filter(str.isdigit, str(code))).zfill(6)
    if not c_clean or c_clean == "000000":
        return None

    # 1. 优先 0 毫秒从内存注册中心高速检索 (O(1))
    mgr = SBCWindowMemoryManager.get_instance()
    dlg = mgr.find_by_code(c_clean)
    if dlg is not None:
        return dlg

    # 2. 从全局字典兜底排查
    global_dict = getattr(SBCIntradayChartDialog, '_global_sbc_dialogs', {})
    if c_clean in global_dict:
        dlg = global_dict[c_clean]
        try:
            from PyQt6.sip import isdeleted
            if dlg and not isdeleted(dlg) and not getattr(dlg, '_is_closing', False):
                mgr.register(dlg)
                return dlg
        except Exception:
            pass

    # 3. 极端兜底遍历顶级窗口并回写到内存注册中心
    try:
        from PyQt6.QtWidgets import QApplication
        from PyQt6.sip import isdeleted
        for w in QApplication.topLevelWidgets():
            if isinstance(w, SBCIntradayChartDialog):
                if not isdeleted(w) and not getattr(w, '_is_closing', False):
                    w_code = "".join(filter(str.isdigit, str(getattr(w, 'code', '')))).zfill(6)
                    mgr.register(w)
                    if w_code == c_clean:
                        return w
    except Exception:
        pass

    return None


def activate_and_raise_sbc_window(dlg: SBCIntradayChartDialog, period_mode: Optional[str] = None) -> SBCIntradayChartDialog:
    """【📌 激活并置顶 SBC 窗口】
    将已存在的 SBC 窗口展开、前置、获取焦点并强制置顶到 Windows 前台，绝不重复开窗。
    """
    if not dlg:
        return dlg

    try:
        # 先应用周期再显示，集中调度器仅订阅最终周期；同标的唤醒不重新取数。
        period_changed = False
        if period_mode and hasattr(dlg, "set_period_mode"):
            if getattr(dlg, "_current_period_mode", None) != period_mode:
                dlg.set_period_mode(period_mode, reload=False, save=True)
                period_changed = True

        # 若处于贴边收起隐藏状态，立即平滑滑出展开
        if getattr(dlg, "is_hidden_state", False) and hasattr(dlg, "show_normal_position"):
            dlg.show_normal_position()

        # 若窗口处于最小化，恢复正常大小
        if dlg.isMinimized():
            dlg.showNormal()

        dlg.show()
        dlg.raise_()
        dlg.activateWindow()

        if period_changed and not getattr(dlg, '_dispatcher_enabled', False):
            dlg.reload_chart()

        # Windows 原生前台唤醒强力置顶
        if sys.platform == "win32":
            try:
                import ctypes
                hwnd = int(dlg.winId())
                ctypes.windll.user32.ShowWindow(hwnd, 9)  # SW_RESTORE
                ctypes.windll.user32.SetForegroundWindow(hwnd)
            except Exception:
                pass

        # 临时在窗口信息栏给予反馈
        if hasattr(dlg, "lbl_info") and dlg.lbl_info:
            c = getattr(dlg, "code", "")
            st_name = resolve_stock_name(c)
            dlg.lbl_info.setText(f"📌 [标的已打开·已置顶] 【{c} {st_name}】 (快捷键: T 置顶/取消)")
    except Exception as e:
        logger.debug(f"激活置顶 SBC 窗口异常: {e}")

    return dlg


def get_all_active_sbc_dialogs() -> List[SBCIntradayChartDialog]:
    """【🌐 统一检索当前所有已打开且存活的 SBC 走势窗口列表】"""
    mgr = SBCWindowMemoryManager.get_instance()
    active_dialogs = mgr.get_active_dialogs()
    if not active_dialogs:
        try:
            from PyQt6.QtWidgets import QApplication
            from PyQt6.sip import isdeleted
            for w in QApplication.topLevelWidgets():
                if isinstance(w, SBCIntradayChartDialog) and not isdeleted(w) and not getattr(w, '_is_closing', False):
                    mgr.register(w)
                    if w not in active_dialogs:
                        active_dialogs.append(w)
        except Exception:
            pass
    return active_dialogs or []


def sync_all_open_sbc_theme(target_mode: str, trigger_dlg: Optional[SBCIntradayChartDialog] = None) -> int:
    """【🎨 全局同步所有已打开 SBC 窗口的主题配色 (内存瞬间生效 + 全局持久化)】
    当操盘手按住 Alt 点击主题切换按钮时调用：
    1. 0 毫秒从 get_all_active_sbc_dialogs() 读取所有存活窗口；
    2. 依次调用各窗口 canvas.set_theme(target_mode)，更新样式与静态缓存图层；
    3. 刷新各窗口顶部主题按钮显示文本；
    4. 全局持久化保存 set_sbc_theme_mode(target_mode)；
    5. 返回同步的窗口总数。
    """
    from ats.ui.sbc_preferences import set_sbc_theme_mode, VALID_THEMES
    if target_mode not in VALID_THEMES:
        target_mode = "pitch_dark"
    set_sbc_theme_mode(target_mode)
    active_dialogs = get_all_active_sbc_dialogs()
    for w in active_dialogs:
        try:
            if hasattr(w, "canvas") and w.canvas:
                w.canvas.theme_mode = target_mode
                theme = SBC_THEMES.get(target_mode, SBC_THEMES["pitch_dark"])
                w.canvas.setStyleSheet(f"background-color: {theme['bg_color'].name()};")
                w.canvas.update()
            if hasattr(w, "_update_theme_btn_style"):
                w._update_theme_btn_style()
        except Exception:
            pass
    _persist_all_sbc_settings()
    return len(active_dialogs)


def sync_all_open_sbc_boll(enabled: bool, trigger_dlg: Optional[SBCIntradayChartDialog] = None) -> int:
    """【📈 全局同步所有已打开 SBC 窗口的 BOLL 布林带开关 (内存瞬间生效 + 全局持久化)】
    当操盘手按住 Alt 点击 BOLL 按钮时调用：
    1. 全局持久化 set_sbc_show_boll(enabled)；
    2. 0 毫秒同步更新所有存活窗口 canvas.show_boll 并在当前/背景窗口立即 update() 重绘；
    3. 刷新各窗口顶部 BOLL 按钮高亮文本；
    4. 返回同步的窗口总数。
    """
    from ats.ui.sbc_preferences import set_sbc_show_boll
    set_sbc_show_boll(enabled)
    active_dialogs = get_all_active_sbc_dialogs()
    for w in active_dialogs:
        try:
            if hasattr(w, "canvas") and w.canvas:
                w.canvas.show_boll = bool(enabled)
                w.canvas.update()
            if hasattr(w, "_update_boll_btn_style"):
                w._update_boll_btn_style()
        except Exception:
            pass
    _persist_all_sbc_settings()
    return len(active_dialogs)


def sync_all_open_sbc_tdx_align(config: Dict[str, Any], trigger_dlg: Optional[SBCIntradayChartDialog] = None) -> int:
    """【📐 全局同步所有已打开 SBC 窗口的对齐 TDX 配置 (H/3V/5V/10V/20V 与趋势线)】"""
    from ats.ui.sbc_preferences import set_sbc_tdx_align_config
    norm_cfg = set_sbc_tdx_align_config(config)
    active_dialogs = get_all_active_sbc_dialogs()
    for w in active_dialogs:
        try:
            if hasattr(w, "canvas") and w.canvas and hasattr(w.canvas, "apply_tdx_align_config"):
                w.canvas.apply_tdx_align_config(norm_cfg, persist=False)
            if hasattr(w, "_update_tdx_align_btn_style"):
                w._update_tdx_align_btn_style()
        except Exception:
            pass
    _persist_all_sbc_settings()
    return len(active_dialogs)


def sync_all_open_sbc_gap_channels(enabled: bool, trigger_dlg: Optional[SBCIntradayChartDialog] = None) -> int:
    """【🔲 全局同步所有已打开 SBC 窗口的跳空缺口通道带开关】"""
    active_dialogs = get_all_active_sbc_dialogs()
    for w in active_dialogs:
        try:
            if hasattr(w, "canvas") and w.canvas:
                w.canvas.show_gap_channels = bool(enabled)
                w.canvas.update()
        except Exception:
            pass
    _persist_all_sbc_settings()
    return len(active_dialogs)


def sync_all_open_sbc_vol_mode(target_mode: str, trigger_dlg: Optional[SBCIntradayChartDialog] = None) -> int:
    """【📊 全局同步所有已打开 SBC 窗口的成交量副图状态 (正常 / 折叠 / 放大)】"""
    active_dialogs = get_all_active_sbc_dialogs()
    for w in active_dialogs:
        try:
            if hasattr(w, "canvas") and w.canvas:
                w.canvas._vol_mode = target_mode
                w.canvas.update()
            if hasattr(w, "_update_vol_btn_style"):
                w._update_vol_btn_style()
        except Exception:
            pass
    _persist_all_sbc_settings()
    return len(active_dialogs)


def sync_all_open_sbc_channel_overlay(enabled: bool, trigger_dlg: Optional[SBCIntradayChartDialog] = None) -> int:
    """【📐 全局同步所有已打开 SBC 窗口的日线通道与支撑线叠加开关】"""
    active_dialogs = get_all_active_sbc_dialogs()
    for w in active_dialogs:
        try:
            w._channel_overlay_enabled = bool(enabled)
            if hasattr(w, "canvas") and w.canvas:
                w.canvas.channel_overlay_enabled = bool(enabled)
                w.canvas.update()
            if hasattr(w, "_update_channel_overlay_btn_style"):
                w._update_channel_overlay_btn_style()
        except Exception:
            pass
    _persist_all_sbc_settings()
    return len(active_dialogs)


def _persist_all_sbc_settings():
    """【💾 统一触发所有 SBC 窗口的配置持久化 (自动策略/测算/数据源/HUD/坐标)】"""
    try:
        if os.environ.get("SBC_IS_HOLDINGS_LAUNCHER") == "1":
            try:
                from run_sbc import save_launcher_holdings_windows
                save_launcher_holdings_windows(force=True, create_snapshot=False)
            except Exception:
                save_all_open_sbc_windows()
        else:
            save_all_open_sbc_windows()
    except Exception as e:
        logger.debug(f"持久化 SBC 窗口状态异常: {e}")


def sync_all_open_sbc_auto_strategy(enabled: bool, trigger_dlg: Optional[SBCIntradayChartDialog] = None) -> int:
    """【🤖 全局同步所有已打开 SBC 窗口的自动策略开关】"""
    active_dialogs = get_all_active_sbc_dialogs()
    for w in active_dialogs:
        try:
            w.vwap_auto_strategy_enabled = bool(enabled)
            btn = getattr(w, "btn_auto_strategy", None)
            if btn:
                btn.setChecked(bool(enabled))
                btn.setText("🤖 自动策略 (开)" if enabled else "🤖 自动策略 (关)")
            if hasattr(w, "reload_chart"):
                w.reload_chart()
        except Exception:
            pass
    _persist_all_sbc_settings()
    return len(active_dialogs)


def sync_all_open_sbc_kline_source(source: str, trigger_dlg: Optional[SBCIntradayChartDialog] = None) -> int:
    """【📁 全局同步所有已打开 SBC 窗口的日线数据源 (本地TDD / 远端TDX)】"""
    if source not in ("tdd", "tdx"):
        source = "tdd"
    active_dialogs = get_all_active_sbc_dialogs()
    for w in active_dialogs:
        try:
            w.set_kline_source(source, reload=True, save=False)
        except Exception:
            pass
    _persist_all_sbc_settings()
    return len(active_dialogs)


def sync_all_open_sbc_info_hud(enabled: bool, trigger_dlg: Optional[SBCIntradayChartDialog] = None) -> int:
    """【🏷️ 全局同步所有已打开 SBC 窗口的标牌 HUD 开关 (通道卡片与活跃度HUD)】"""
    active_dialogs = get_all_active_sbc_dialogs()
    for w in active_dialogs:
        try:
            w.set_show_info_hud(bool(enabled), save=False)
        except Exception:
            pass
    _persist_all_sbc_settings()
    return len(active_dialogs)


def sync_all_open_sbc_toolbar_scroll(scroll_val: int, trigger_scroll: Optional[SBCScrollableToolbar] = None) -> int:
    """【🖱️ 全局联动同步所有已打开 SBC 窗口的菜单栏水平滚动位置 (Alt+滚轮)】
    当操盘手按住 Alt 在任意走势图菜单栏滚动滚轮时，所有存活窗口的顶部菜单栏瞬间整齐划一对齐一致。
    """
    active_dialogs = get_all_active_sbc_dialogs()
    for w in active_dialogs:
        try:
            tb = getattr(w, "tb_scroll", None)
            if tb and tb is not trigger_scroll:
                h_bar = tb.horizontalScrollBar()
                if h_bar:
                    if scroll_val <= 0:
                        h_bar.setValue(0)
                    else:
                        h_bar.setValue(scroll_val)
        except Exception:
            pass
    return len(active_dialogs)



# ----------------------------------------------------------------------
# 📢 SBC 缓存清理结果通知体系 (强力置顶、非模态防锁死、任意窗口点击即关)
# ----------------------------------------------------------------------
_CURRENT_NOTICE_DIALOG: Optional["SBCClearNoticeDialog"] = None


class _NoticeDismissFilter(QObject):
    """全局事件过滤器：用户在任意窗口点击鼠标或按 Esc，自动关闭当前提示窗口，恢复正常流程，绝不影响点击操作"""
    def __init__(self, dialog: "SBCClearNoticeDialog"):
        super().__init__()
        self._dialog = dialog

    def eventFilter(self, obj: QObject, event: QEvent) -> bool:
        if event.type() in (QEvent.Type.MouseButtonPress, QEvent.Type.MouseButtonDblClick):
            if self._dialog and self._dialog.isVisible():
                if not (isinstance(obj, QWidget) and (obj is self._dialog or self._dialog.isAncestorOf(obj))):
                    QTimer.singleShot(0, self._dialog.close)
        elif event.type() == QEvent.Type.KeyPress:
            key = getattr(event, "key", lambda: None)()
            if key in (Qt.Key.Key_Escape, Qt.Key.Key_Return, Qt.Key.Key_Enter, Qt.Key.Key_Space):
                if self._dialog and self._dialog.isVisible():
                    QTimer.singleShot(0, self._dialog.close)
        return False


class SBCClearNoticeDialog(QDialog):
    """【📢 SBC 统一操作提示窗口】
    两种模式：
    1. 单独操作：展示单个标的的重拉详情；
    2. 批量操作：只弹出一个全系统唯一的汇总提示窗口，汇总所有标的的执行状态；
    - 显式强制置顶 (Qt.WindowType.WindowStaysOnTopHint | Qt.WindowType.Tool)，绝不被任何 SBC 窗口遮挡；
    - 非模态 (setModal(False) + show())，绝不阻塞任何事件循环，完全不影响操作；
    - 任意窗口点击关闭：在任意 SBC 窗口或 ATS 终端点击鼠标、按 Esc/Enter，立即关闭恢复正常流程；
    - 8 秒自动倒计时淡出机制，彻底防死锁；
    - 全局单例保护，后弹出的自动关闭旧弹窗，绝不连环叠放。
    """
    def __init__(self, title: str, icon_str: str, content_html: str, parent: Optional[QWidget] = None, timeout_sec: int = 8):
        super().__init__(None)  # 独立顶层窗口，脱离子窗口从属，防止被父窗口裁剪或遮蔽
        self.setWindowFlags(
            Qt.WindowType.WindowStaysOnTopHint |
            Qt.WindowType.Tool |
            Qt.WindowType.FramelessWindowHint
        )
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self.setModal(False)

        self._countdown = timeout_sec
        self._filter = _NoticeDismissFilter(self)
        app = QApplication.instance()
        if app:
            app.installEventFilter(self._filter)

        main_layout = QVBoxLayout(self)
        main_layout.setContentsMargins(10, 10, 10, 10)

        container = QFrame(self)
        container.setObjectName("notice_container")
        container.setStyleSheet("""
            QFrame#notice_container {
                background-color: #161822;
                border: 2px solid #00E5FF;
                border-radius: 8px;
            }
            QLabel {
                color: #e2e2e5;
                font-family: "Microsoft YaHei", "Segoe UI", sans-serif;
            }
        """)
        c_layout = QVBoxLayout(container)
        c_layout.setContentsMargins(16, 14, 16, 14)
        c_layout.setSpacing(10)

        # 顶部标题栏
        top_layout = QHBoxLayout()
        lbl_icon = QLabel(icon_str)
        lbl_icon.setStyleSheet("font-size: 20px;")
        lbl_title = QLabel(title)
        lbl_title.setStyleSheet("font-size: 12pt; font-weight: bold; color: #00E5FF;")

        btn_close = QPushButton("×")
        btn_close.setFixedSize(24, 24)
        btn_close.setCursor(QCursor(Qt.CursorShape.PointingHandCursor))
        btn_close.setStyleSheet("""
            QPushButton {
                background-color: transparent;
                color: #888899;
                font-size: 16px;
                font-weight: bold;
                border: none;
                border-radius: 12px;
            }
            QPushButton:hover {
                background-color: #ff3344;
                color: #ffffff;
            }
        """)
        btn_close.clicked.connect(self.close)

        top_layout.addWidget(lbl_icon)
        top_layout.addWidget(lbl_title)
        top_layout.addStretch()
        top_layout.addWidget(btn_close)
        c_layout.addLayout(top_layout)

        # 内容区域
        lbl_content = QLabel()
        lbl_content.setTextFormat(Qt.TextFormat.RichText)
        lbl_content.setWordWrap(True)
        lbl_content.setText(content_html)
        lbl_content.setStyleSheet("font-size: 9.5pt; color: #cfd0d8; line-height: 1.4;")
        c_layout.addWidget(lbl_content)

        # 底部按钮栏
        bot_layout = QHBoxLayout()
        self.lbl_timer = QLabel(f"{self._countdown}s 后自动关闭")
        self.lbl_timer.setStyleSheet("color: #666677; font-size: 8.5pt;")

        self.btn_confirm = QPushButton("我知道了 (点击任意窗口或按Esc关闭)")
        self.btn_confirm.setCursor(QCursor(Qt.CursorShape.PointingHandCursor))
        self.btn_confirm.setStyleSheet("""
            QPushButton {
                background-color: #00E5FF;
                color: #111116;
                font-weight: bold;
                font-size: 9.5pt;
                padding: 6px 16px;
                border-radius: 4px;
                border: none;
            }
            QPushButton:hover {
                background-color: #33eeff;
            }
            QPushButton:pressed {
                background-color: #00b3cc;
            }
        """)
        self.btn_confirm.clicked.connect(self.close)

        bot_layout.addWidget(self.lbl_timer)
        bot_layout.addStretch()
        bot_layout.addWidget(self.btn_confirm)
        c_layout.addLayout(bot_layout)

        main_layout.addWidget(container)
        self.setFixedWidth(460)

        # 自动倒计时定时器
        self._timer = QTimer(self)
        self._timer.timeout.connect(self._on_tick)
        self._timer.start(1000)

    def _on_tick(self):
        self._countdown -= 1
        if self._countdown <= 0:
            self._timer.stop()
            self.close()
        else:
            self.lbl_timer.setText(f"{self._countdown}s 后自动关闭")

    def closeEvent(self, event):
        app = QApplication.instance()
        if app and hasattr(self, "_filter"):
            try:
                app.removeEventFilter(self._filter)
            except Exception:
                pass
        if hasattr(self, "_timer") and self._timer.isActive():
            self._timer.stop()
        super().closeEvent(event)


def _center_notice_dialog(dlg: QDialog, parent: Optional[QWidget] = None):
    screen = None
    if parent and parent.isVisible():
        screen = parent.screen()
    if screen is None:
        app = QApplication.instance()
        if app:
            screen = app.primaryScreen()
    if screen:
        geo = screen.availableGeometry()
        dlg.adjustSize()
        x = geo.center().x() - dlg.width() // 2
        y = geo.center().y() - dlg.height() // 2
        dlg.move(x, y)


def show_sbc_single_clear_notice(code: str, name: str, success: bool,
                                missing_today: bool = False, frame_len: int = 0,
                                last_date: str = "", last_time: str = "",
                                last_close: float = 0.0, reason: str = "",
                                parent: Optional[QWidget] = None):
    global _CURRENT_NOTICE_DIALOG
    if _CURRENT_NOTICE_DIALOG and _CURRENT_NOTICE_DIALOG.isVisible():
        try:
            _CURRENT_NOTICE_DIALOG.close()
        except Exception:
            pass

    c_str = str(code).zfill(6)
    if not success:
        title = "缓存已清理，行情重拉未完成"
        icon = "⚠️"
        content = (
            f"<span style='color:#ff5c5c; font-weight:bold;'>标的 [{c_str} {name}]</span> 底层行情缓存已清除，但本次没有取得有效分钟数据。<br>"
            f"<span style='color:#888;'>原因: {reason}</span><br>"
            "<span style='color:#ffd75e;'>旧图已清空，请稍后重试刷新。</span>"
        )
    elif missing_today:
        title = "缓存已清理，但缺少今日分时"
        icon = "⚠️"
        content = (
            f"<span style='color:#00E5FF; font-weight:bold;'>标的 [{c_str} {name}]</span> 已重新请求 TDX，但返回数据最新日期为 "
            f"<span style='color:#ffd75e;'>{last_date} {last_time}</span>，缺少今日分钟数据。<br>"
            "请检查 TDX 行情源或稍后重试；当前图表不会把旧缓存当作今日行情。"
        )
    else:
        title = "缓存清理并重拉完成"
        icon = "✅"
        content = (
            f"标的 <span style='color:#00E5FF; font-weight:bold;'>[{c_str} {name}]</span> 的 TDX 内存、RamDisk 与 SBC 状态缓存已清理。<br>"
            f"已重新载入 <span style='color:#00ff88; font-weight:bold;'>{frame_len:,}</span> 根分时，最新数据 <span style='color:#ffd75e;'>{last_date} {last_time}</span>，收盘价 <span style='color:#ff5c5c; font-weight:bold;'>{last_close:.2f} 元</span>。"
        )

    dlg = SBCClearNoticeDialog(title, icon, content, parent=parent, timeout_sec=8)
    _CURRENT_NOTICE_DIALOG = dlg
    _center_notice_dialog(dlg, parent)
    dlg.show()
    dlg.raise_()
    dlg.activateWindow()


def show_sbc_batch_clear_notice(total_count: int, completed_items: List[Dict[str, Any]], parent: Optional[QWidget] = None):
    global _CURRENT_NOTICE_DIALOG
    if _CURRENT_NOTICE_DIALOG and _CURRENT_NOTICE_DIALOG.isVisible():
        try:
            _CURRENT_NOTICE_DIALOG.close()
        except Exception:
            pass

    success_count = sum(1 for item in completed_items if item.get("success", False))
    title = "🧹 批量缓存清理并重拉完成"
    icon = "✅" if success_count == total_count else "⚠️"

    names_summary = []
    for it in completed_items[:8]:
        names_summary.append(f"{it.get('name', '')}({it.get('code', '')})")
    more_str = f" 等共 {len(completed_items)} 个标的" if len(completed_items) > 8 else ""
    summary_text = "、".join(names_summary) + more_str

    content = (
        f"已完成对全部 <span style='color:#00E5FF; font-weight:bold;'>{total_count}</span> 个 SBC 盯盘窗口的统一队列错峰清理与重拉！<br>"
        f"• 成功完成: <span style='color:#00ff88; font-weight:bold;'>{success_count}</span> / {total_count} 个窗口<br>"
        f"• 包含标的: <span style='color:#e2e2e5;'>{summary_text}</span><br>"
        "<span style='color:#888899;'>底层内存已释放，分时与指标已全部无感更新对齐。</span>"
    )

    dlg = SBCClearNoticeDialog(title, icon, content, parent=parent, timeout_sec=10)
    _CURRENT_NOTICE_DIALOG = dlg
    _center_notice_dialog(dlg, parent)
    dlg.show()
    dlg.raise_()
    dlg.activateWindow()


class SBCBatchClearCoordinator(QObject):
    """【🧹 SBC 全局统一队列异步清理调度器】
    真正的异步串行队列架构：
    1. 焦点窗口排在首位优先执行；
    2. 其余窗口依次排入先进先出队列 (FIFO Queue)；
    3. 严格串行执行：只有前一个窗口异步重载完成（并在主线程成功更新图表）后，才触发下一个窗口执行！
    4. 串行保障单路 TDX Socket 永远 0 冲突、0 阻塞，每只标的仅需 100~200ms，秒级完成；
    5. 单标的 3.5 秒超时兜底：若某个标的因网络异常超时，自动跳过并推进下一个，绝不卡死系统；
    6. 全部完成后统一在主工作台刷新一次，并弹出全屏唯一的批量完成通知窗口。
    """
    _instance = None

    @classmethod
    def get_instance(cls) -> "SBCBatchClearCoordinator":
        if cls._instance is None:
            cls._instance = cls()
        return cls._instance

    def __init__(self):
        super().__init__()
        self.is_batch_active = False
        self.total_count = 0
        self.completed_items = []
        self.trigger_dlg = None
        self._task_queue = []
        self._current_task = None
        self._item_timeout_timer = None

    def start_batch(self, active_dialogs: Optional[List["SBCIntradayChartDialog"]] = None,
                    trigger_dlg: Optional["SBCIntradayChartDialog"] = None,
                    total_count: Optional[int] = None):
        if self.is_batch_active:
            self._cancel_current_batch()

        self.is_batch_active = True
        self.completed_items = []
        self.trigger_dlg = trigger_dlg

        if active_dialogs:
            current_focus_win = trigger_dlg or next((w for w in active_dialogs if w.isActiveWindow()), active_dialogs[0])
            ordered_wins = [current_focus_win] + [w for w in active_dialogs if w is not current_focus_win]
            self.total_count = len(ordered_wins)
            self._task_queue = [(w, i + 1) for i, w in enumerate(ordered_wins)]

            logger.info(f"🧹 [SBC统一调度] 启动真正的异步串行队列清理，共 {self.total_count} 个窗口...")

            # 各窗口设置排队提示，保留原图绝不白屏
            for w, idx in self._task_queue:
                try:
                    if hasattr(w, "lbl_title") and hasattr(w, "code"):
                        c = str(w.code).zfill(6)
                        w.lbl_title.setText(f"📊 {c} {get_cached_stock_name(c)} | [队列排队中 {idx}/{self.total_count}]")
                except Exception:
                    pass

            self._process_next_queue_item()
        elif total_count:
            self.total_count = total_count
            self._task_queue = []

    def _process_next_queue_item(self):
        if not self.is_batch_active:
            return

        if self._item_timeout_timer and self._item_timeout_timer.isActive():
            self._item_timeout_timer.stop()

        if not self._task_queue:
            self._finish_batch_and_show_notice()
            return

        target_win, batch_idx = self._task_queue.pop(0)
        self._current_task = (target_win, batch_idx)

        try:
            from PyQt6.sip import isdeleted
            if not target_win or isdeleted(target_win):
                self.record_completed(
                    getattr(target_win, "code", "未知"),
                    name="已关闭", success=False, reason="窗口已销毁"
                )
                return
        except Exception:
            pass

        if self._item_timeout_timer is None:
            self._item_timeout_timer = QTimer(self)
            self._item_timeout_timer.setSingleShot(True)
            self._item_timeout_timer.timeout.connect(self._on_single_item_timeout)
        self._item_timeout_timer.start(3500)

        try:
            target_win._execute_clear_cache_and_reload(
                is_batch=True, batch_idx=batch_idx, batch_total=self.total_count
            )
        except Exception as exc:
            logger.warning(f"[SBC统一调度] 执行标的 {getattr(target_win, 'code', '')} 异常: {exc}")
            self.record_completed(
                getattr(target_win, "code", "未知"),
                name=get_cached_stock_name(getattr(target_win, "code", "")),
                success=False, reason=str(exc)
            )

    def _on_single_item_timeout(self):
        if not self.is_batch_active or not self._current_task:
            return
        target_win, batch_idx = self._current_task
        code = getattr(target_win, "code", "未知")
        name = get_cached_stock_name(code)
        logger.warning(f"[SBC统一调度] 标的 [{code} {name}] 重拉超时 (3.5s)，自动推进队列下一个标的")
        self.record_completed(code, name=name, success=False, reason="TDX取数超时")

    def record_completed(self, code: str, success: bool, **info):
        if not self.is_batch_active:
            return

        if self._item_timeout_timer and self._item_timeout_timer.isActive():
            self._item_timeout_timer.stop()

        self.completed_items.append({"code": code, "success": success, **info})
        if len(self.completed_items) >= self.total_count:
            self._finish_batch_and_show_notice()
        else:
            QTimer.singleShot(30, self._process_next_queue_item)

    def _finish_batch_and_show_notice(self):
        if not self.is_batch_active:
            return
        self.is_batch_active = False
        if self._item_timeout_timer:
            self._item_timeout_timer.stop()

        try:
            if self.trigger_dlg and hasattr(self.trigger_dlg, "main_workbench"):
                main_win = getattr(self.trigger_dlg, "main_workbench", None)
                if main_win and hasattr(main_win, "_on_manual_refresh"):
                    main_win._on_manual_refresh()
        except Exception as e_m:
            logger.debug(f"[SBC统一调度] 批量完成主工作台联动刷新异常: {e_m}")

        show_sbc_batch_clear_notice(
            total_count=self.total_count,
            completed_items=list(self.completed_items),
            parent=self.trigger_dlg
        )
        self.completed_items.clear()
        self._task_queue.clear()
        self._current_task = None

    def _cancel_current_batch(self):
        self.is_batch_active = False
        if self._item_timeout_timer:
            self._item_timeout_timer.stop()
        self._task_queue.clear()
        self.completed_items.clear()
        self._current_task = None


def sync_all_open_sbc_clear_cache(trigger_dlg: Optional[SBCIntradayChartDialog] = None) -> int:
    """【🧹 全局统一异步串行队列清理所有已打开 SBC 窗口的标的缓存并逐个重拉】
    当操盘手按住 Alt 点击【清缓】按钮时调用：
    1. 立即获取当前所有存活的 SBC 窗口列表；
    2. 焦点/触发窗口（trigger_dlg）排在队列首位，其余窗口依次排入严格串行的异步执行队列；
    3. 前一个窗口重拉与图表更新完毕后，才触发下一个，保证单路 TDX Socket 0 冲突、0 阻塞；
    4. 更新成功后再平滑替换图表，绝不提前清空画布，彻底消除白屏与 (未响应)；
    5. 全流程完成后，在屏幕中央仅弹出 1 个唯一的置顶汇总提示窗口。
    """
    active_dialogs = get_all_active_sbc_dialogs()
    if not active_dialogs:
        return 0

    count = len(active_dialogs)
    current_focus_win = trigger_dlg or next((w for w in active_dialogs if w.isActiveWindow()), active_dialogs[0])
    logger.info(f"🧹 [SBC统一调度] 操盘手触发 Alt+清缓，启动异步串行队列清理 (共 {count} 个窗口)...")

    try:
        from ats.ui.rearrange_policy import show_rearrange_toast
        show_rearrange_toast(
            f"🧹 已启动 Alt 统一异步队列清理 (共 {count} 个窗口串行调度，不卡死)",
            parent=current_focus_win,
            duration_ms=1800
        )
    except Exception:
        pass

    SBCBatchClearCoordinator.get_instance().start_batch(
        active_dialogs=active_dialogs, trigger_dlg=current_focus_win
    )
    return count

    return count


def sync_all_open_sbc_log_panel(expand: Optional[bool] = None, trigger_dlg: Optional[SBCIntradayChartDialog] = None) -> int:
    """【📋 全局联动所有已打开 SBC 窗口展开/收起日志面板】"""
    active_dialogs = get_all_active_sbc_dialogs()
    if not active_dialogs:
        return 0
    if expand is None:
        ref_win = trigger_dlg or active_dialogs[0]
        if hasattr(ref_win, "log_box") and ref_win.log_box:
            expand = ref_win.log_box.isHidden()
        else:
            expand = True
    for w in active_dialogs:
        try:
            if hasattr(w, "log_box") and w.log_box:
                w.log_box.setVisible(bool(expand))
                if hasattr(w, "_update_log_btn_style"):
                    w._update_log_btn_style()
                if hasattr(w, "lbl_info") and w.lbl_info:
                    if expand:
                        w.lbl_info.setText("📋 [日志已联动展开] 已显示底部实时阶段数据与风控日志 (快捷键: S 键 / Alt+点击可联动收起)")
                    else:
                        w.lbl_info.setText("📋 [日志已联动收起] 已隐藏底部日志以扩展分时图视界 (快捷键: S 键 / Alt+点击可联动展开)")
        except Exception:
            pass
    _persist_all_sbc_settings()
    return len(active_dialogs)


def sync_all_open_sbc_eval_r(enabled: Optional[bool] = None, trigger_dlg: Optional[SBCIntradayChartDialog] = None) -> int:
    """【⚡ 全局联动开启/关闭所有已打开 SBC 窗口的自动测算】"""
    active_dialogs = get_all_active_sbc_dialogs()
    if not active_dialogs:
        return 0
    if enabled is None:
        ref_win = trigger_dlg or active_dialogs[0]
        enabled = not getattr(ref_win, "auto_eval_enabled", True)
    SBCIntradayChartDialog._global_auto_eval = bool(enabled)
    for w in active_dialogs:
        try:
            w.auto_eval_enabled = bool(enabled)
            if hasattr(w, "_update_eval_btn_style"):
                w._update_eval_btn_style()
            if hasattr(w, "canvas") and w.canvas:
                w.canvas.auto_eval_enabled = bool(enabled)
                if enabled:
                    w.canvas.run_adaptive_strategy_eval()
        except Exception:
            pass
    _persist_all_sbc_settings()
    return len(active_dialogs)


def _prewarm_sbc_batch_snapshots(active_dialogs: List[SBCIntradayChartDialog]) -> None:
    """【⚡ 同组共用批量池预热】将同组 SBC 窗口代码去重后走统一 40 只批量接口回填共享快照池"""
    codes = list(dict.fromkeys(
        str(getattr(w, "code", "")).strip().zfill(6)
        for w in active_dialogs
        if getattr(w, "code", None)
    ))
    if len(codes) <= 1:
        return
    def _prewarm_bg():
        try:
            TDXRealtimeFetcher.get_instance().fetch_batch_stock_snapshots(codes)
        except Exception:
            pass
    threading.Thread(target=_prewarm_bg, daemon=True, name="SBC-BatchPrewarm").start()


def sync_all_open_sbc_reload(trigger_dlg: Optional[SBCIntradayChartDialog] = None) -> int:
    """【🔄 全局错峰重载所有已打开 SBC 窗口 (焦点窗口直达，其余错峰 35ms)】"""
    active_dialogs = get_all_active_sbc_dialogs()
    if not active_dialogs:
        return 0
    _prewarm_sbc_batch_snapshots(active_dialogs)
    current_focus_win = trigger_dlg or next((w for w in active_dialogs if w.isActiveWindow()), active_dialogs[0])
    try:
        current_focus_win.reload_chart()
    except Exception:
        pass
    delay = 35
    for w in active_dialogs:
        if w is current_focus_win:
            continue
        QTimer.singleShot(delay, lambda target_w=w: target_w.reload_chart() if hasattr(target_w, "reload_chart") else None)
        delay += 35
    return len(active_dialogs)


def sync_all_open_sbc_period(target_mode: str, trigger_dlg: Optional[SBCIntradayChartDialog] = None) -> int:
    """【⚡ 全局同步所有已打开 SBC 窗口的看盘周期 (内存持久化 + 错峰直达)】
    当操盘手按住 Alt 点击任意周期按钮时调用：
    1. 0 毫秒从 SBCWindowMemoryManager 内存持久化中心读取所有存活窗口；
    2. 0 毫秒立即同步更新所有窗口的内存周期元数据与顶部按钮高亮选中状态；
    3. 操作当前窗口原地立即刷新 (操盘手眼前瞬间直达！)；
    4. 其余背景窗口采用 QTimer 错峰分帧加载 (每隔 35ms 刷新一个)，消除主线程多窗口并发拉取卡死；
    5. 磁盘落盘脱离主路径，交由 350ms 防抖定时器异步完成。
    """
    if not isinstance(target_mode, str):
        target_mode = "1m"
    mode_clean = target_mode.strip().lower()
    if mode_clean not in VALID_SBC_PERIODS:
        mode_clean = "1m"

    active_dialogs = get_all_active_sbc_dialogs()
    mgr = SBCWindowMemoryManager.get_instance()

    count = len(active_dialogs)
    if count == 0:
        return 0
    _prewarm_sbc_batch_snapshots(active_dialogs)

    # 1. 0 毫秒立即同步内存元数据、顶部 UI 按钮状态与全局调度器订阅关系
    for w in active_dialogs:
        try:
            if hasattr(w, "set_period_mode"):
                w.set_period_mode(mode_clean, reload=False, save=False)
            else:
                w._current_period_mode = mode_clean
                mgr.update_period(getattr(w, "code", ""), mode_clean)
                if getattr(w, '_dispatcher_enabled', False):
                    SBCGlobalDispatcher.get_instance().subscribe(w)
            if hasattr(w, "btn_group_period") and w.btn_group_period:
                for btn in w.btn_group_period.buttons():
                    btn_mode = (btn.property("period_mode") or "").strip().lower()
                    is_match = (btn_mode == mode_clean)
                    btn.setChecked(is_match)
        except Exception:
            pass

    # 2. 当前窗口瞬间重载走势图 (眼前直达)
    current_focus_win = trigger_dlg or next((w for w in active_dialogs if w.isActiveWindow()), active_dialogs[0])
    try:
        current_focus_win.reload_chart()
    except Exception:
        pass

    # 3. 其余非焦点窗口采用 35ms 错峰分帧加载，绝不阻塞主线程
    delay = 35
    for w in active_dialogs:
        if w is current_focus_win:
            continue
        QTimer.singleShot(delay, lambda target_w=w: target_w.reload_chart() if hasattr(target_w, "reload_chart") else None)
        delay += 35

    # 4. 异步防抖物理写盘，主线程零 I/O 阻塞
    mgr.trigger_debounced_save(delay_ms=350)

    return count

def sync_all_open_sbc_zoom(in_: bool, factor: float = 0.80, trigger_dlg: Optional[SBCIntradayChartDialog] = None) -> int:
    """【🌐 全局同步所有同组已打开 SBC 窗口的缩放视图 (对齐通达信手感·保持最右侧最新)】
    当操盘手按住 Alt 键缩放 (Alt+Up / Alt+Down / Alt+鼠标滚轮) 时调用：
    1. 0 毫秒从 SBCWindowMemoryManager 检索当前所有已打开的活跃同组 SBC 窗口；
    2. 若触发窗口存在，由触发窗口先执行精准缩放，获取最终设定的 _visible_bar_count 与全景状态；
    3. 将该缩放条数与右侧锚定状态 100% 同步赋予其他所有同组 SBC 窗口；
    4. 各窗口立即触发 update() 重绘 (0 毫秒纯内存图元刷新，0 网络请求，0 阻塞)；
    5. 返回同步的窗口总数。
    """
    mgr = SBCWindowMemoryManager.get_instance()
    active_dialogs = mgr.get_active_dialogs()
    if not active_dialogs:
        try:
            from PyQt6.QtWidgets import QApplication
            from PyQt6.sip import isdeleted
            for w in QApplication.topLevelWidgets():
                if isinstance(w, SBCIntradayChartDialog) and not isdeleted(w) and not getattr(w, '_is_closing', False):
                    mgr.register(w)
                    if w not in active_dialogs:
                        active_dialogs.append(w)
        except Exception:
            pass

    if not active_dialogs:
        return 0

    # 1. 确定基准窗口并执行缩放
    current_focus_win = trigger_dlg or next((w for w in active_dialogs if w.isActiveWindow()), active_dialogs[0])
    target_vis_count = None
    if hasattr(current_focus_win, 'canvas') and current_focus_win.canvas:
        if in_:
            current_focus_win.canvas.zoom_in(factor=factor)
        else:
            current_focus_win.canvas.zoom_out(factor=factor)
        target_vis_count = current_focus_win.canvas._visible_bar_count

    # 2. 同步给同组其他所有 SBC 窗口
    count = 0
    for w in active_dialogs:
        if not hasattr(w, 'canvas') or not w.canvas:
            continue
        try:
            cv = w.canvas
            if w is not current_focus_win:
                if target_vis_count is None:
                    # 恢复全景
                    cv.reset_view()
                else:
                    cv._is_right_anchored = True
                    cv._visible_bar_count = target_vis_count
                    total_n = len(cv.df_intraday) if cv.df_intraday is not None else 0
                    cv._zoom_start_idx = max(0, total_n - target_vis_count) if total_n > 0 else 0
                    cv._zoom_end_idx = -1
                    cv.update()
            count += 1
        except Exception as e_sync:
            logger.debug(f"[SBC同步缩放] 同步单窗异常: {e_sync}")

    # 3. 实时交互反馈
    if hasattr(current_focus_win, 'lbl_info') and current_focus_win.lbl_info:
        act_desc = "放大" if in_ else "缩小"
        vis_desc = f"{target_vis_count} 根 Bar" if target_vis_count is not None else "100% 全景"
        current_focus_win.lbl_info.setText(
            f"🌐 [同组同步{act_desc}] 已同步全部 <font color='#38bdf8'><b>{count}</b></font> 个同组窗口至 <font color='#ffd700'><b>【{vis_desc}】</b></font> (右侧最新始终保持)！"
        )
        current_focus_win.lbl_info.setToolTip(
            f"""🌐 [同组同步{act_desc}]
当前已将同组全部 {count} 个已打开 SBC 独立盯盘窗口同步{act_desc}至: {vis_desc}
右侧最新行情数据与价格始终锚定保持。"""
        )

    return count



def close_all_open_sbc_dialogs(exclude: Optional[SBCIntradayChartDialog] = None) -> int:
    """
    【🛑 批量安全关闭所有已打开的同进程 SBC 走势窗口并持久化】
    用于在 ATS 模式下按住 Alt 点击关闭或快捷键 Alt+Esc 时，一键批量清空桌面所有走势图，
    但保持 ATS 主程序安全运行；亦供 ATSMainWindow 退出时统一调用。
    """
    try:
        save_all_open_sbc_windows()
    except Exception as e:
        logger.warning(f"批量关闭 SBC 窗口前保存配置异常: {e}")

    count = 0
    active_sbcs = get_all_active_sbc_dialogs()
    SBCIntradayChartDialog._global_alt_closing = True
    try:
        for w in active_sbcs:
            if exclude is not None and w is exclude:
                continue
            try:
                w.close()
                count += 1
            except Exception as e_close:
                logger.warning(f"关闭 SBC 窗口 {getattr(w, 'code', '未知')} 异常: {e_close}")
    finally:
        SBCIntradayChartDialog._global_alt_closing = False
    return count


def _get_screen_for_geometry(x: int, y: int, w: int, h: int):
    """【🖥 多屏幕精准定位】根据窗口几何坐标匹配所在的物理屏幕，优先中心点与几何相交匹配，绝不盲目回退主屏"""
    from PyQt6.QtWidgets import QApplication
    from PyQt6.QtCore import QPoint, QRect
    screens = QApplication.screens()
    if not screens:
        return QApplication.primaryScreen()
    cx = x + max(1, w) // 2
    cy = y + max(1, h) // 2
    try:
        scr = QApplication.screenAt(QPoint(cx, cy))
        if scr:
            return scr
    except Exception:
        pass
    # 相交检测
    target_rect = QRect(x, y, max(1, w), max(1, h))
    for s in screens:
        try:
            if s.geometry().intersects(target_rect):
                return s
        except Exception:
            pass
    # 最近距离匹配
    best_scr = QApplication.primaryScreen() or screens[0]
    min_dist = float('inf')
    for s in screens:
        try:
            sc = s.geometry().center()
            dist = (cx - sc.x()) ** 2 + (cy - sc.y()) ** 2
            if dist < min_dist:
                min_dist = dist
                best_scr = s
        except Exception:
            pass
    return best_scr


def open_sbc_chart_dialog(parent_win: Optional[QWidget] = None, code: str = "688826", period_mode: Optional[str] = None, record_open: bool = True, target_screen: Optional[Any] = None, *args, **kwargs) -> Optional[SBCIntradayChartDialog]:
    """
    【📈 全局通用 SBC 独立分时走势图调起入口】支持在 ATS 任意表格/面板右键菜单中一键唤醒调起分时图
    - 💡 核心防重：若该标的已打开过，严禁重复创建新窗口，而是将其置顶并激活到最前台；
    - 若尚未打开，则创建新独立窗口并展示。
    - :param record_open: 是否触发写入磁盘记录 (启动恢复批量创建时设为 False，杜绝过程写盘覆盖历史持久化配置)
    - :param target_screen: 指定调起的物理显示器屏幕 (QScreen)，确保多屏幕看盘时不盲目跳回主屏幕
    """
    if target_screen is None and "target_screen" in kwargs:
        target_screen = kwargs.pop("target_screen")

    # 兼容各种调用形式 (code, parent=self / parent_win, code)
    if "parent" in kwargs and parent_win is None:
        parent_win = kwargs.get("parent")
    if not isinstance(code, str) and isinstance(parent_win, str):
        temp = code
        code = parent_win
        parent_win = temp if isinstance(temp, QWidget) else None

    if not code:
        return None
    c_clean = "".join(filter(str.isdigit, str(code))).zfill(6)
    if not c_clean or c_clean == "000000":
        return None

    # 💡 【核心：防重复打开】优先在当前所有存活顶层窗口中查找该标的，若已存在直接置顶激活返回
    existing_dlg = find_existing_sbc_window_by_code(c_clean)
    if existing_dlg is not None:
        if target_screen is not None:
            try:
                s_avail = target_screen.availableGeometry()
                dlg_g = existing_dlg.geometry()
                if not s_avail.contains(dlg_g.center()):
                    dw = max(320, min(dlg_g.width(), s_avail.width() - 20))
                    dh = max(200, min(dlg_g.height(), s_avail.height() - 20))
                    dx = max(s_avail.left() + 20, min(s_avail.left() + 60, s_avail.right() - dw))
                    dy = max(s_avail.top() + 20, min(s_avail.top() + 60, s_avail.bottom() - dh))
                    existing_dlg.setGeometry(dx, dy, dw, dh)
            except Exception:
                pass
        activate_and_raise_sbc_window(existing_dlg, period_mode=period_mode)
        trades_df = kwargs.get("trades_df", None)
        df_kline = kwargs.get("df_kline", None)
        if trades_df is not None:
            existing_dlg.set_custom_backtest_trades(trades_df, df_kline=df_kline)
        if record_open:
            _record_sbc_open(c_clean, existing_dlg.geometry(), period_mode=getattr(existing_dlg, '_current_period_mode', '1m'))
        return existing_dlg

    main_win = parent_win.window() if (parent_win and hasattr(parent_win, 'window')) else None
    target_win = main_win or parent_win

    if target_win:
        if not hasattr(target_win, '_sbc_dialogs'):
            target_win._sbc_dialogs = {}
        sbc_dict = target_win._sbc_dialogs
    else:
        if not hasattr(SBCIntradayChartDialog, '_global_sbc_dialogs'):
            SBCIntradayChartDialog._global_sbc_dialogs = {}
        sbc_dict = SBCIntradayChartDialog._global_sbc_dialogs

    dlg = sbc_dict.get(c_clean)
    engine = IntradayStrategyEngine.get_instance()

    from PyQt6.sip import isdeleted
    if dlg is None or isdeleted(dlg) or getattr(dlg, '_is_closing', False):
        dlg = SBCIntradayChartDialog(parent=target_win, code=c_clean, engine=engine, initial_period_mode=period_mode, target_screen=target_screen, auto_strategy_enabled=kwargs.get("auto_strategy_enabled", True))
        sbc_dict[c_clean] = dlg
    else:
        # 已有实例但此前未在 topLevelWidgets 中命中，置顶激活它
        if target_screen is not None:
            try:
                s_avail = target_screen.availableGeometry()
                dlg_g = dlg.geometry()
                if not s_avail.contains(dlg_g.center()):
                    dw = max(320, min(dlg_g.width(), s_avail.width() - 20))
                    dh = max(200, min(dlg_g.height(), s_avail.height() - 20))
                    dx = max(s_avail.left() + 20, min(s_avail.left() + 60, s_avail.right() - dw))
                    dy = max(s_avail.top() + 20, min(s_avail.top() + 60, s_avail.bottom() - dh))
                    dlg.setGeometry(dx, dy, dw, dh)
            except Exception:
                pass
        activate_and_raise_sbc_window(dlg, period_mode=period_mode)
        trades_df = kwargs.get("trades_df", None)
        df_kline = kwargs.get("df_kline", None)
        if trades_df is not None:
            dlg.set_custom_backtest_trades(trades_df, df_kline=df_kline)
        return dlg

    trades_df = kwargs.get("trades_df", None)
    df_kline = kwargs.get("df_kline", None)
    if trades_df is not None:
        dlg.set_custom_backtest_trades(trades_df, df_kline=df_kline)

    if target_screen is not None:
        try:
            s_avail = target_screen.availableGeometry()
            dlg_g = dlg.geometry()
            if not s_avail.contains(dlg_g.center()):
                dw = max(320, min(dlg_g.width(), s_avail.width() - 20))
                dh = max(200, min(dlg_g.height(), s_avail.height() - 20))
                dx = max(s_avail.left() + 20, min(s_avail.left() + 60, s_avail.right() - dw))
                dy = max(s_avail.top() + 20, min(s_avail.top() + 60, s_avail.bottom() - dh))
                dlg.setGeometry(dx, dy, dw, dh)
        except Exception:
            pass

    dlg.show()
    dlg.raise_()
    dlg.activateWindow()
    if record_open:
        _record_sbc_open(c_clean, dlg.geometry(), period_mode=getattr(dlg, '_current_period_mode', '1m'))
    return dlg


_sbc_startup_layout = None
_sbc_startup_recent = None


def _read_sbc_layout_config(path):
    if _sbc_startup_layout is not None and os.path.normcase(os.path.abspath(path)) == _sbc_startup_layout[0]:
        return _sbc_startup_layout[1]
    with open(path, "r", encoding="utf-8") as handle:
        return json.load(handle)


def _begin_sbc_startup_batch(path, data):
    global _sbc_startup_layout, _sbc_startup_recent
    _sbc_startup_layout = (os.path.normcase(os.path.abspath(path)), data)
    _sbc_startup_recent = _load_sbc_recent_codes()


def _end_sbc_startup_batch():
    global _sbc_startup_layout, _sbc_startup_recent
    recent = _sbc_startup_recent
    _sbc_startup_layout = _sbc_startup_recent = None
    if recent is not None:
        _persist_sbc_recent_codes(recent)


def _load_sbc_recent_codes() -> List[str]:
    """【💾 读取最近访问/回测标的】保留最近 10 个有效 6 位标的代码 (双保险: JSON + QSettings)"""
    if _sbc_startup_recent is not None:
        return list(_sbc_startup_recent)
    # 1. 优先从 config/intraday_ui_layout.json 读取
    try:
        cfg_path = _get_sbc_layout_cfg_path()
        if os.path.exists(cfg_path):
            data = _read_sbc_layout_config(cfg_path)
            codes = data.get("sbc_recent_codes", [])
            if isinstance(codes, list):
                valid = []
                for c in codes:
                    c_str = str(c.get("code") if isinstance(c, dict) else c).strip()
                    c_clean = "".join(filter(str.isdigit, c_str)).zfill(6)
                    if len(c_clean) == 6 and c_clean != "000000" and c_clean not in valid:
                        valid.append(c_clean)
                if valid:
                    return valid[:10]
    except Exception:
        pass

    # 2. 兜底从 QSettings 读取
    try:
        settings = QSettings("pyQuant3", "SBCIntradayChartDialog")
        saved = settings.value("recent_codes", [])
        if isinstance(saved, list):
            valid = []
            for c in saved:
                c_clean = "".join(filter(str.isdigit, str(c))).zfill(6)
                if len(c_clean) == 6 and c_clean != "000000" and c_clean not in valid:
                    valid.append(c_clean)
            if valid:
                return valid[:10]
    except Exception:
        pass
    return []


def _save_sbc_recent_code(code: str):
    """【💾 原子持久化最近访问标的】LRU 队列保留最新 10 个，新代码置顶"""
    global _sbc_startup_recent
    if not code:
        return
    c_clean = "".join(filter(str.isdigit, str(code))).zfill(6)
    if len(c_clean) != 6 or c_clean == "000000":
        return
    try:
        recent = _load_sbc_recent_codes()
        if c_clean in recent:
            recent.remove(c_clean)
        recent.insert(0, c_clean)
        recent = recent[:10]
        if _sbc_startup_layout is not None:
            _sbc_startup_recent = recent
            return
        _persist_sbc_recent_codes(recent)
    except Exception as e:
        logger.debug(f"保存 SBC 最近代码异常: {e}")


def _persist_sbc_recent_codes(recent):
    try:
        cfg_path = _get_sbc_layout_cfg_path()
        data = {}
        if os.path.exists(cfg_path):
            try:
                with open(cfg_path, "r", encoding="utf-8") as f:
                    data = json.load(f)
            except Exception:
                data = {}
        data["sbc_recent_codes"] = recent

        tmp_path = cfg_path + f".tmp_rec_{os.getpid()}"
        with open(tmp_path, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
        try:
            if os.path.exists(cfg_path):
                os.replace(tmp_path, cfg_path)
            else:
                os.rename(tmp_path, cfg_path)
        except Exception:
            import shutil
            shutil.move(tmp_path, cfg_path)

        # 同步写入 QSettings 双保险
        try:
            settings = QSettings("pyQuant3", "SBCIntradayChartDialog")
            settings.setValue("recent_codes", recent)
        except Exception:
            pass
    except Exception as e:
        logger.debug(f"保存 SBC 最近代码异常: {e}")


def _record_sbc_open(code: str, geo=None, period_mode: Optional[str] = None):
    """记录新打开的 SBC 窗口 (0毫秒直达内存持久化注册中心，退出时统一持久化，杜绝盘中频繁写盘)"""
    try:
        c_clean = str(code).zfill(6)
        # 💡 0毫秒直达内存持久化注册中心，杜绝每个窗口打开时频繁写盘互相覆盖
        try:
            geo_dict = None
            if geo:
                geo_dict = {"x": geo.x(), "y": geo.y(), "width": geo.width(), "height": geo.height()}
            SBCWindowMemoryManager.get_instance().register(c_clean, geo_dict=geo_dict, period_mode=period_mode)
        except Exception:
            pass
    except Exception as e:
        logger.debug(f"记录打开 SBC 窗口内存异常: {e}")


def _remove_sbc_open_record(code: str):
    """从已打开 SBC 窗口列表中移除指定个股 (内存除名并原子更新磁盘配置，确保下次启动绝不自动打开)"""
    try:
        c_clean = str(code).zfill(6)
        # 1. 内存持久化注册中心注销除名
        try:
            SBCWindowMemoryManager.get_instance().unregister(c_clean)
        except Exception:
            pass

        # 2. 同步原子从磁盘配置中彻底移除该股票 (确保下次启动绝不会再自动打开它)
        cfg_path = _get_sbc_layout_cfg_path()
        if not os.path.exists(cfg_path):
            return
        with open(cfg_path, "r", encoding="utf-8") as f:
            data = json.load(f)
        modified = False
        for key in ("sbc_open_windows", "sbc_holdings_windows"):
            if key in data and isinstance(data[key], list):
                new_list = [item for item in data[key] if isinstance(item, dict) and item.get("code") != c_clean]
                if len(new_list) != len(data[key]):
                    data[key] = new_list
                    modified = True
        if modified:
            tmp_path = cfg_path + f".tmp_{os.getpid()}_{time.time()}"
            with open(tmp_path, "w", encoding="utf-8") as f:
                json.dump(data, f, ensure_ascii=False, indent=2)
            try:
                if os.path.exists(cfg_path):
                    os.replace(tmp_path, cfg_path)
                else:
                    os.rename(tmp_path, cfg_path)
            except Exception:
                import shutil
                shutil.move(tmp_path, cfg_path)
    except Exception as e:
        logger.debug(f"移除 SBC 窗口记录异常: {e}")


def save_all_open_sbc_windows():
    """【💾 全局保存所有已打开的 SBC 窗口与坐标、周期】ATS 退出或定时刷盘时调用
    全面支持：
    1. 当前 ATS 进程内的 SBCIntradayChartDialog 窗口；
    2. 由 ATS 调起的独立 SBC 子进程窗口 (通过 SBCProcessManager 与 Win32 窗口位置检测)；
    3. 杜绝在子进程运行态下将 sbc_open_windows 误清空为 []！
    """
    try:
        from PyQt6.QtWidgets import QApplication
        from PyQt6.sip import isdeleted
        active_list = []
        last_valid_geo = None
        period_map = {}
        latest_period = None

        # 1. 扫描当前主进程内的 SBC 窗口 (同进程或单测模式)
        for w in QApplication.topLevelWidgets():
            if isinstance(w, SBCIntradayChartDialog) and not isdeleted(w) and w.isVisible():
                if getattr(w, '_is_closing', False):
                    continue
                geo = (
                    getattr(w, '_zoom2x_restore_geometry', None)
                    or (w.normal_geometry if (getattr(w, 'is_hidden_state', False) and getattr(w, 'normal_geometry', None)) else None)
                    or w.geometry()
                )
                c = getattr(w, 'code', None)
                cur_period = getattr(w, '_current_period_mode', '1m')
                if c:
                    c_clean = str(c).zfill(6)
                    is_auto_strat = bool(getattr(w, 'btn_auto_strategy', None).isChecked() if hasattr(w, 'btn_auto_strategy') else True)
                    is_log_vis = bool(getattr(w, 'log_box', None).isVisible() if hasattr(w, 'log_box') else False)
                    is_eval_r = bool(getattr(w, 'auto_eval_enabled', True))
                    eval_btn = getattr(w, 'btn_eval_r', None)
                    if eval_btn and ("关" in eval_btn.text()):
                        is_eval_r = False

                    kline_src = str(getattr(w, "kline_source", "tdd"))
                    show_hud = bool(getattr(w, "show_info_hud", True))

                    active_list.append({
                        "code": c_clean,
                        "x": geo.x(),
                        "y": geo.y(),
                        "width": geo.width(),
                        "height": geo.height(),
                        "anchor_edge": getattr(w, "anchor_edge", None),
                        "is_hidden_state": bool(getattr(w, "is_hidden_state", False)),
                        "period_mode": cur_period,
                        "auto_strategy": is_auto_strat,
                        "log_visible": is_log_vis,
                        "eval_r": is_eval_r,
                        "kline_source": kline_src,
                        "show_info_hud": show_hud,
                    })
                    period_map[c_clean] = cur_period
                    latest_period = cur_period
                    if geo.width() >= 200 and geo.height() >= 100:
                        last_valid_geo = geo

        # 2. 扫描由 SBCProcessManager 纳管的活跃独立子进程窗口 (实盘独立进程模式)
        try:
            from ats.ui.sbc_launcher import SBCProcessManager
            mgr = SBCProcessManager.get_instance()
            mgr.cleanup_dead_processes()
            running_codes = mgr.get_running_codes()

            if running_codes:
                cfg_path_read = _get_sbc_layout_cfg_path()
                old_data_read = {}
                if os.path.exists(cfg_path_read):
                    try:
                        with open(cfg_path_read, "r", encoding="utf-8") as f_r:
                            old_data_read = json.load(f_r)
                    except Exception:
                        pass
                old_open_items = {item.get("code"): item for item in old_data_read.get("sbc_open_windows", []) if isinstance(item, dict) and item.get("code")}

                subproc_geos = {}
                if sys.platform == "win32":
                    try:
                        import win32gui, win32process
                        pids = {p.pid for p in mgr._procs.values() if p and p.poll() is None}
                        def _enum_subproc_cb(hwnd, _):
                            try:
                                if win32gui.IsWindowVisible(hwnd):
                                    _, w_pid = win32process.GetWindowThreadProcessId(hwnd)
                                    if w_pid in pids:
                                        t = win32gui.GetWindowText(hwnd)
                                        for c in running_codes:
                                            if c in t:
                                                l, top, r, b = win32gui.GetWindowRect(hwnd)
                                                w = max(320, r - l)
                                                h = max(180, b - top)
                                                subproc_geos[c] = {"x": l, "y": top, "width": w, "height": h}
                                                break
                            except Exception:
                                pass
                            return True
                        win32gui.EnumWindows(_enum_subproc_cb, None)
                    except Exception:
                        pass

                existing_c = {item["code"] for item in active_list}
                valid_running_codes = [str(c).zfill(6) for c in running_codes if str(c).isdigit() and len(str(c)) == 6]
                for c in valid_running_codes:
                    if c not in existing_c:
                        old_item = old_open_items.get(c, {})
                        s_geo = subproc_geos.get(c)
                        gx = s_geo["x"] if s_geo else old_item.get("x", 100)
                        gy = s_geo["y"] if s_geo else old_item.get("y", 100)
                        gw = s_geo["width"] if s_geo else old_item.get("width", 680)
                        gh = s_geo["height"] if s_geo else old_item.get("height", 420)
                        gp = old_item.get("period_mode") or old_data_read.get("sbc_period_modes", {}).get(c) or "10d"

                        active_list.append({
                            "code": c,
                            "x": gx,
                            "y": gy,
                            "width": gw,
                            "height": gh,
                            "anchor_edge": old_item.get("anchor_edge"),
                            "is_hidden_state": bool(old_item.get("is_hidden_state", False)),
                            "period_mode": gp,
                            "auto_strategy": old_item.get("auto_strategy", True),
                            "log_visible": old_item.get("log_visible", False),
                            "eval_r": old_item.get("eval_r", True)
                        })
                        period_map[c] = gp
                        latest_period = gp
        except Exception as e_proc_mgr:
            logger.debug(f"SBCProcessManager 扫描活跃子进程异常: {e_proc_mgr}")

        cfg_path = _get_sbc_layout_cfg_path()
        data = {}
        if os.path.exists(cfg_path):
            try:
                with open(cfg_path, "r", encoding="utf-8") as f:
                    data = json.load(f)
            except Exception:
                data = {}

        # 💡 按屏幕物理空间显示顺序排序（先自上而下，同一行自左向右，除非换行）
        def _sort_items_spatial(items):
            if len(items) <= 1:
                return items
            s_items = sorted(items, key=lambda it: (it.get("y", 0), it.get("x", 0)))
            rows = []
            for it in s_items:
                cy = it.get("y", 0) + it.get("height", 420) / 2.0
                placed = False
                for r in rows:
                    avg_cy = sum(x.get("y", 0) + x.get("height", 420) / 2.0 for x in r) / len(r)
                    avg_h = sum(x.get("height", 420) for x in r) / len(r)
                    if abs(cy - avg_cy) < max(100, avg_h * 0.45):
                        r.append(it)
                        placed = True
                        break
                if not placed:
                    rows.append([it])
            res = []
            for r in rows:
                r.sort(key=lambda it: it.get("x", 0))
                res.extend(r)
            return res

        active_list = _sort_items_spatial(active_list)
        # 🛡️ 防冲刷守卫：若当前探测窗口列表为空，仅在内存注册中心尚有存活标的且未被显式全关时兜底
        mem_active = set()
        try:
            mem_active = set(SBCWindowMemoryManager.get_instance().get_active_codes())
        except Exception:
            pass
        if not active_list and data.get("sbc_open_windows") and mem_active:
            valid_existing = [it for it in data["sbc_open_windows"] if isinstance(it, dict) and str(it.get("code", "")).isdigit() and it.get("code") in mem_active]
            if valid_existing:
                active_list = valid_existing
        data["sbc_open_windows"] = [it for it in active_list if str(it.get("code", "")).isdigit() and len(str(it.get("code", ""))) == 6]
        data["initialized"] = True
        if "sbc_period_modes" not in data:
            data["sbc_period_modes"] = {}
        data["sbc_period_modes"].update(period_map)
        if latest_period:
            data["sbc_period_modes"]["latest"] = latest_period

        if last_valid_geo:
            # 仅当 last_valid_geo 达到正常单窗基准 (>= 500x350) 时才更新全局 sbc_window_size，杜绝平铺微小尺寸污染
            if last_valid_geo.width() >= 300 and last_valid_geo.height() >= 200:
                data["sbc_window_size"] = {"width": last_valid_geo.width(), "height": last_valid_geo.height()}
            data["sbc_window_geometry"] = {
                "x": last_valid_geo.x(),
                "y": last_valid_geo.y(),
                "width": last_valid_geo.width(),
                "height": last_valid_geo.height()
            }
            if "sbc_geometries" not in data:
                data["sbc_geometries"] = {}
            data["sbc_geometries"]["latest"] = data["sbc_window_geometry"]
        tmp_path = cfg_path + f".tmp_{os.getpid()}"
        with open(tmp_path, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
        try:
            if os.path.exists(cfg_path):
                os.replace(tmp_path, cfg_path)
            else:
                os.rename(tmp_path, cfg_path)
        except Exception:
            import shutil
            shutil.move(tmp_path, cfg_path)
    except Exception as e:
        logger.debug(f"保存所有已打开 SBC 窗口列表异常: {e}")


def _restore_single_sbc_window_item(parent_win, item: dict, data: dict):
    """单窗恢复核心原子逻辑，支持同步/错峰异步调用，彻底杜绝瞬间多图卡死主线程。"""
    try:
        from gui_utils import clamp_window_to_screens
        code = item.get("code")
        if not code:
            return None
        x = item.get("x", 100)
        y = item.get("y", 100)
        w = item.get("width", 680)
        h = item.get("height", 420)
        saved_period = item.get("period_mode") or item.get("period") or (
            data.get("sbc_period_modes", {}).get(str(code).zfill(6))
        ) or "1m"

        rx, ry = clamp_window_to_screens(x, y, w, h)
        dlg = open_sbc_chart_dialog(parent_win, code, period_mode=saved_period, record_open=False)
        if not dlg:
            return None
        dlg._is_programmatic_move = True
        dlg._is_user_dragging = False
        try:
            dlg.setGeometry(rx, ry, w, h)
            dlg.snap_timer.stop()
            saved_edge = item.get("anchor_edge")
            saved_hidden = item.get("is_hidden_state", False)
            if saved_edge:
                dlg.anchor_edge = saved_edge
                dlg.normal_geometry = QRect(rx, ry, w, h)
                if saved_hidden:
                    dlg.hide_to_edge()
                else:
                    set_window_opacity_safe(dlg, 1.0)
            else:
                dlg.anchor_edge = None
                dlg.normal_geometry = None
                dlg.is_hidden_state = False
                set_window_opacity_safe(dlg, 1.0)

            if hasattr(dlg, 'set_period_mode'):
                dlg.set_period_mode(saved_period, reload=True, save=False)

            if "auto_strategy" in item:
                target_auto = bool(item.get("auto_strategy"))
                if hasattr(dlg, 'btn_auto_strategy') and dlg.btn_auto_strategy.isChecked() != target_auto:
                    dlg.btn_auto_strategy.setChecked(target_auto)
                    if hasattr(dlg, '_toggle_auto_strategy'):
                        dlg._toggle_auto_strategy()

            if "log_visible" in item:
                target_log = bool(item.get("log_visible"))
                if hasattr(dlg, 'log_box'):
                    dlg.log_box.setVisible(target_log)

            if "eval_r" in item:
                target_eval = bool(item.get("eval_r"))
                eval_btn = getattr(dlg, 'btn_eval_r', None)
                if eval_btn and (("开" in eval_btn.text()) != target_eval):
                    if hasattr(dlg, '_on_eval_r_clicked'):
                        dlg._on_eval_r_clicked(toggle=True)

            if "kline_source" in item:
                target_src = str(item.get("kline_source", "tdd"))
                if hasattr(dlg, 'set_kline_source'):
                    dlg.set_kline_source(target_src, reload=False, save=False)

            if "show_info_hud" in item:
                target_hud = bool(item.get("show_info_hud", True))
                if hasattr(dlg, 'set_show_info_hud'):
                    dlg.set_show_info_hud(target_hud, save=False)

            return dlg
        finally:
            dlg._is_programmatic_move = False
    except Exception as exc:
        logger.warning(f"恢复单个 SBC 窗口 ({item.get('code')}) 异常: {exc}")
        return None


def restore_all_open_sbc_windows(parent_win=None, as_subprocess: bool = False, *, layout=None) -> List:
    """【🚀 启动时自动恢复所有持久化的 SBC 窗口】
    采用两阶段错峰异步展开 (Staggered Progressive Restore)，首批立即呈现，后续错峰异步展开，
    彻底消除多图瞬间并发初始化导致 Qt 消息循环卡死 2~4 秒的致命抖动！
    """
    restored_dialogs = []
    try:
        if layout is None:
            cfg_path = _get_sbc_layout_cfg_path()
            if not os.path.exists(cfg_path):
                return restored_dialogs
            with open(cfg_path, "r", encoding="utf-8") as f:
                layout = json.load(f)
        data = layout
        sbc_list = data.get("sbc_open_windows", [])
        if not sbc_list:
            return restored_dialogs

        # 🚀 错峰异步恢复：首批 1 个立即创建并返回，后续每隔 100ms 异步加载 1 个，平滑释放 UI 线程
        immediate_count = min(1, len(sbc_list))
        for item in sbc_list[:immediate_count]:
            dlg = _restore_single_sbc_window_item(parent_win, item, data)
            if dlg:
                restored_dialogs.append(dlg)

        deferred_items = sbc_list[immediate_count:]
        if deferred_items:
            from PyQt6.QtCore import QTimer
            for idx, item in enumerate(deferred_items):
                delay_ms = (idx + 1) * 20
                QTimer.singleShot(delay_ms, lambda it=item: _restore_single_sbc_window_item(parent_win, it, data))
    except Exception as e:
        logger.warning(f"自动恢复 SBC 窗口列表异常: {e}")
    return restored_dialogs


class _SBCWindowProxy:
    """SBC 窗口统一适配代理：透明封装当前进程 QWidget 与跨进程独立子进程的 Win32 HWND"""
    def __init__(self, dlg=None, hwnd=None, title=""):
        self.dlg = dlg
        self.hwnd = hwnd if hwnd else (int(dlg.winId()) if dlg and hasattr(dlg, 'winId') else 0)
        self.title = title or (dlg.windowTitle() if dlg and hasattr(dlg, 'windowTitle') else "")

    def is_maximized_or_minimized(self) -> bool:
        if self.dlg:
            return self.dlg.isMaximized() or self.dlg.isMinimized() or self.dlg.isFullScreen()
        if self.hwnd:
            try:
                import win32gui
                return bool(win32gui.IsIconic(self.hwnd) or win32gui.IsZoomed(self.hwnd))
            except Exception:
                pass
        return False

    def show_normal(self):
        if self.dlg:
            self.dlg.showNormal()
        elif self.hwnd:
            try:
                import win32gui, win32con
                win32gui.ShowWindow(self.hwnd, win32con.SW_RESTORE)
            except Exception:
                pass

    def get_geometry(self) -> QRect:
        if self.dlg:
            return self.dlg.geometry()
        if self.hwnd:
            try:
                import win32gui
                rect = win32gui.GetWindowRect(self.hwnd)
                return QRect(rect[0], rect[1], max(10, rect[2] - rect[0]), max(10, rect[3] - rect[1]))
            except Exception:
                pass
        return QRect(100, 100, 800, 500)

    def get_spatial_geometry(self) -> QRect:
        """获取用于屏幕归属与空间排序的基准几何：若处于 X 2倍临时放大态，保持放大前的原有网格位置。"""
        if self.dlg:
            restore_geo = getattr(self.dlg, "_zoom2x_restore_geometry", None)
            if isinstance(restore_geo, QRect) and restore_geo.isValid():
                return QRect(restore_geo)
            if getattr(self.dlg, "is_hidden_state", False):
                norm_geo = getattr(self.dlg, "normal_geometry", None)
                if isinstance(norm_geo, QRect) and norm_geo.isValid():
                    return QRect(norm_geo)
        return self.get_geometry()

    def get_preferred_size(self, screen_geo: QRect) -> Tuple[int, int]:
        if self.dlg:
            unmax = getattr(self.dlg, "_unmaximized_size", None)
            if unmax and isinstance(unmax, (tuple, list)) and len(unmax) == 2:
                w, h = int(unmax[0]), int(unmax[1])
            else:
                w, h = self.dlg.width(), self.dlg.height()
        elif self.hwnd:
            geo = self.get_geometry()
            w, h = geo.width(), geo.height()
        else:
            w, h = 800, 500
        w = max(320, min(w, screen_geo.width()))
        h = max(200, min(h, screen_geo.height()))
        return w, h

    def apply_geometry(self, pos_x: int, pos_y: int, w: int, h: int, activate: bool = False):
        if self.dlg:
            self.dlg._is_programmatic_move = True
            try:
                self.dlg.resize(w, h)
                self.dlg._unmaximized_size = (w, h)
                if hasattr(self.dlg, "snap_timer"):
                    self.dlg.snap_timer.stop()
                self.dlg.anchor_edge = None
                self.dlg.normal_geometry = None
                self.dlg.is_hidden_state = False
                self.dlg._is_dragging = False
                self.dlg._is_user_dragging = False
                if getattr(self.dlg, "_zoom2x_restore_geometry", None) is not None:
                    self.dlg._zoom2x_restore_geometry = None
                    if hasattr(self.dlg, "_update_zoom_2x_btn_style"):
                        self.dlg._update_zoom_2x_btn_style()
                set_window_opacity_safe(self.dlg, 1.0)
                self.dlg.move(pos_x, pos_y)
                # 🚀 性能优化：重排平铺时由外层统一落盘，严禁在循环内对每个窗口重复写盘与频繁激活
                if activate:
                    self.dlg.raise_()
                    self.dlg.activateWindow()
            finally:
                self.dlg._is_programmatic_move = False
        elif self.hwnd:
            try:
                import win32gui, win32con
                win32gui.ShowWindow(self.hwnd, win32con.SW_RESTORE)
                flags = win32con.SWP_NOZORDER | win32con.SWP_SHOWWINDOW
                if not activate:
                    flags |= win32con.SWP_NOACTIVATE
                win32gui.SetWindowPos(self.hwnd, 0, pos_x, pos_y, w, h, flags)
                if activate:
                    win32gui.SetForegroundWindow(self.hwnd)
            except Exception:
                pass


def rearrange_all_sbc_windows(parent_win=None, balance_across_screens: bool = False):
    """
    【🪟 全局 SBC 独立窗口基于各自物理屏幕网格平铺重排 (全面支持多显示器与跨屏幕均衡)】
    自动检测系统全部物理显示器 (1 屏、2 屏、3 屏等)：
    - 多屏幕自动均衡感知：若检测到 3 屏但窗口只集中在 1~2 屏，或显式触发跨屏平铺，全自动跨所有物理屏幕均匀分配平铺；
    - 尺寸与状态保持：根据每个屏幕的 availableGeometry 自适应计算最优网格与窗口尺寸；
    - 自动持久化：重排完成后即时同步保存全部最新窗口坐标。
    """
    from PyQt6.QtWidgets import QApplication, QMessageBox
    from PyQt6.sip import isdeleted
    def _safe_isdeleted(obj):
        try:
            return isdeleted(obj)
        except Exception:
            return False

    # 1. 优先从内存注册中心 (SBCWindowMemoryManager) 0ms 精准获取当前进程内纳管的全部活跃窗口
    mem_mgr = SBCWindowMemoryManager.get_instance()
    active_dialogs = mem_mgr.get_active_dialogs()

    # 2. 从 parent_win 与全局 topLevelWidgets 补充兜底收集当前进程内的可见窗口
    if parent_win and hasattr(parent_win, '_sbc_dialogs') and isinstance(parent_win._sbc_dialogs, dict):
        for d in parent_win._sbc_dialogs.values():
            if d is not None and not _safe_isdeleted(d) and d.isVisible() and d not in active_dialogs:
                active_dialogs.append(d)

    for w in QApplication.topLevelWidgets():
        if isinstance(w, SBCIntradayChartDialog) and not _safe_isdeleted(w) and w.isVisible() and w not in active_dialogs:
            active_dialogs.append(w)

    # 3. 构造本进程分组代理列表
    active_proxies: List[_SBCWindowProxy] = [_SBCWindowProxy(dlg=d) for d in active_dialogs]

    # 💡 【核心分组隔离与 0ms 纯内存调度】：
    # ATS 内打开的 SBC 窗口与盯盘独立进程打开的窗口属于两个独立分组，互不干扰、各自重排！
    if not active_proxies and sys.platform == "win32":
        try:
            import win32gui
            import win32process
            current_pid = os.getpid()
            is_in_launcher = (os.environ.get("SBC_IS_HOLDINGS_LAUNCHER") == "1")

            def _enum_cb(hwnd, _):
                if win32gui.IsWindowVisible(hwnd):
                    title = win32gui.GetWindowText(hwnd)
                    if "SBC 实盘分时走势" in title or "关键阶梯基准图" in title:
                        try:
                            _, w_pid = win32process.GetWindowThreadProcessId(hwnd)
                        except Exception:
                            w_pid = 0
                        if is_in_launcher and w_pid == current_pid:
                            active_proxies.append(_SBCWindowProxy(hwnd=hwnd, title=title))
                        elif not is_in_launcher and w_pid == current_pid:
                            active_proxies.append(_SBCWindowProxy(hwnd=hwnd, title=title))
                return True
            win32gui.EnumWindows(_enum_cb, None)
        except Exception as win_err:
            logger.debug(f"[SBC重排] Win32 兜底枚举提示: {win_err}")

    if not active_proxies:
        if parent_win and not os.environ.get("PYTEST_CURRENT_TEST"):
            QMessageBox.information(parent_win, "🪟 窗口重排", "当前暂无打开的 SBC 分时走势独立窗口。")
        return

    # 3.1 前置检查：若有任何窗口处于最大化或最小化状态，先强制还原为正常窗口大小
    for pxy in active_proxies:
        if pxy.is_maximized_or_minimized():
            pxy.show_normal()

    # 4. 获取物理屏幕列表并按规范拓扑排序 (主屏排首位，副屏从左到右、从上到下)
    ordered_screens = get_ordered_screens()
    if not ordered_screens:
        ordered_screens = QApplication.screens() or []
    primary_screen = QApplication.primaryScreen() or (ordered_screens[0] if ordered_screens else None)

    def _resolve_spatial_geo(pxy: _SBCWindowProxy) -> QRect:
        if hasattr(pxy, "get_spatial_geometry"):
            g = pxy.get_spatial_geometry()
            if isinstance(g, QRect) and g.isValid():
                return g
        return pxy.get_geometry()

    def _sort_proxies_by_spatial_display_order(proxies: List[_SBCWindowProxy]):
        """按物理屏幕上的原有显示顺序稳定排序 (从上到下、同一行从左到右)，2x 放大态按放大前原位参与排序。"""
        if len(proxies) <= 1:
            return list(proxies), 1, 1
        meta = []
        for p in proxies:
            g = _resolve_spatial_geo(p)
            meta.append({
                "pxy": p,
                "x": g.x(),
                "y": g.y(),
                "w": g.width(),
                "h": g.height(),
                "cx": g.x() + g.width() / 2.0,
                "cy": g.y() + g.height() / 2.0,
            })
        # 先按 Y 升序初步排列
        meta.sort(key=lambda m: (m["y"], m["x"]))
        # 行聚类：垂直中心差在半行高度以内的归入同一行
        rows_clustered: List[List[dict]] = []
        for m in meta:
            placed = False
            for row in rows_clustered:
                avg_cy = sum(item["cy"] for item in row) / float(len(row))
                avg_h = sum(item["h"] for item in row) / float(len(row))
                if abs(m["cy"] - avg_cy) < max(100, avg_h * 0.45):
                    row.append(m)
                    placed = True
                    break
            if not placed:
                rows_clustered.append([m])
        # 同一行内严格按 X 升序（从左到右）排列
        sorted_pxys = []
        for row in rows_clustered:
            row.sort(key=lambda item: item["x"])
            for item in row:
                sorted_pxys.append(item["pxy"])
        orig_row_count = len(rows_clustered)
        orig_max_col = max(len(r) for r in rows_clustered) if rows_clustered else 1
        return sorted_pxys, orig_row_count, orig_max_col

    # 4.1 初步按窗口当前位置分组 (2x 临时放大窗口按放大前原位归属屏幕，防止跨屏漂移)
    screen_map: Dict[Any, List[_SBCWindowProxy]] = {}
    for pxy in active_proxies:
        dlg_screen = None
        pxy_geo = _resolve_spatial_geo(pxy)
        if ordered_screens:
            try:
                dlg_screen = QApplication.screenAt(pxy_geo.center())
            except Exception:
                dlg_screen = None
            if not dlg_screen:
                for s in ordered_screens:
                    try:
                        if s.geometry().intersects(pxy_geo):
                            dlg_screen = s
                            break
                    except Exception:
                        pass
        if not dlg_screen:
            dlg_screen = primary_screen

        if dlg_screen not in screen_map:
            screen_map[dlg_screen] = []
        screen_map[dlg_screen].append(pxy)

    # 🌟 4.2 【彻底解决 3 个屏幕只集中在 2 个屏幕的自动均衡策略】
    # 若系统存在多个物理显示器 (例如 3 屏)，并且满足以下任一情况：
    # a) 用户显式要求跨屏均衡 (balance_across_screens=True)；
    # b) 窗口总数 >= 物理屏幕数，但当前占用的屏幕数 < 物理屏幕数 (例如 3 屏环境下窗口只落在 1 或 2 个屏幕上，屏幕 3 空置)；
    # c) 绝大部分窗口挤在同一屏幕上。
    # 立即触发全自动多屏幕均衡分配，让所有物理屏幕全部得到合理充实！
    num_screens = len(ordered_screens)
    total_proxies = len(active_proxies)
    should_balance = (
        balance_across_screens or
        (num_screens > 1 and total_proxies >= num_screens and len(screen_map) < num_screens) or
        (num_screens > 1 and total_proxies >= 4 and len(screen_map) == 1)
    )

    if should_balance and num_screens > 1 and total_proxies > 0:
        logger.info(f"[SBC重排] 触发跨 {num_screens} 屏自动均衡分配 (总窗口数: {total_proxies})...")
        spatially_ordered_all: List[_SBCWindowProxy] = []
        for scr in ordered_screens:
            if scr in screen_map:
                s_pxys, _, _ = _sort_proxies_by_spatial_display_order(screen_map[scr])
                spatially_ordered_all.extend(s_pxys)
        for scr, p_list in screen_map.items():
            if scr not in ordered_screens:
                s_pxys, _, _ = _sort_proxies_by_spatial_display_order(p_list)
                spatially_ordered_all.extend(s_pxys)
        if len(spatially_ordered_all) != len(active_proxies):
            spatially_ordered_all = list(active_proxies)
        base_count = total_proxies // num_screens
        remainder = total_proxies % num_screens
        balanced_screen_map: Dict[Any, List[_SBCWindowProxy]] = {}
        curr_p_idx = 0
        for s_idx, scr in enumerate(ordered_screens):
            take_n = base_count + (1 if s_idx < remainder else 0)
            if take_n > 0 and curr_p_idx < total_proxies:
                balanced_screen_map[scr] = spatially_ordered_all[curr_p_idx:curr_p_idx + take_n]
                curr_p_idx += take_n
        if balanced_screen_map:
            screen_map = balanced_screen_map

    # 5. 对每个屏幕分别独立执行网格平铺
    for target_screen, pxys_on_screen in screen_map.items():
        if not target_screen or not pxys_on_screen:
            continue
        sg = target_screen.availableGeometry()
        count = len(pxys_on_screen)

        for pxy in pxys_on_screen:
            if pxy.is_maximized_or_minimized():
                pxy.show_normal()

        ordered_pxys, orig_rows, orig_cols = _sort_proxies_by_spatial_display_order(pxys_on_screen)

        # 💡 【核心自适应网格设计】：根据当前所在物理屏幕的真实工作区尺寸自适应计算网格与窗口尺寸
        # 彻底解决笔记本内屏（1080P/125%~150%缩放）在多屏幕环境下重排时窗口溢出右侧可视区域的严重 Bug
        pad_left = 10
        pad_top = 10
        pad_right = 10
        pad_bottom = 10
        margin_x = 8
        margin_y = 8

        avail_w = max(380, sg.width() - pad_left - pad_right)
        avail_h = max(260, sg.height() - pad_top - pad_bottom)

        min_window_w = 420
        min_window_h = 280

        # 初步根据窗口总数确定基准列数
        if count <= 2:
            cols = count
        elif count == 3:
            cols = 3 if (orig_rows == 1 and avail_w >= 3 * min_window_w + 2 * margin_x) else 2
        elif count == 4:
            cols = 2  # 💡 4个窗口标准 2x2 田字格
        elif count in (5, 6):
            cols = 3  # 💡 6个窗口基准 3x2
        elif count in (7, 8):
            cols = 4  # 💡 8个窗口基准 4x2
        else:
            cols = max(orig_cols, math.ceil(math.sqrt(count)))

        # 🛡️ 屏幕自适应列数约束：若当前屏幕宽度不足以容纳当前列数 (每列低于 min_window_w)，智能自动降列收敛
        while cols > 1 and int((avail_w - (cols - 1) * margin_x) / cols) < min_window_w:
            cols -= 1

        cols = max(1, cols)
        rows = math.ceil(count / cols)

        # 严格按屏幕当前可用宽度与高度等分计算，严禁使用超出屏幕的写死大尺寸下限
        calc_w = int((avail_w - (cols - 1) * margin_x) / cols)
        target_w = max(320, min(calc_w, avail_w))

        calc_h = int((avail_h - (rows - 1) * margin_y) / rows)
        if rows == 1:
            target_h = min(calc_h, int(target_w * 0.62), int(avail_h * 0.65))
        else:
            target_h = calc_h
        target_h = max(260, min(target_h, avail_h))

        logger.debug(f"[SBC重排] 保持原有显示顺序统一平铺 {count} 个窗口: {target_w}x{target_h} ({cols}列 x {rows}行) on screen {sg.width()}x{sg.height()}")

        for idx_d, pxy in enumerate(ordered_pxys):
            r = idx_d // cols
            c = idx_d % cols

            pos_x = sg.left() + pad_left + c * (target_w + margin_x)
            pos_y = sg.top() + pad_top + r * (target_h + margin_y)

            # 🛡️ 严格屏幕物理可视边界钳位硬门禁 (绝对保证任意窗口 100% 完整落在当前物理屏幕工作区内)
            if pos_x + target_w > sg.right() - pad_right:
                pos_x = max(sg.left() + pad_left, sg.right() - pad_right - target_w)
            if pos_y + target_h > sg.bottom() - pad_bottom:
                pos_y = max(sg.top() + pad_top, sg.bottom() - pad_bottom - target_h)

            # 🚀 极致性能优化：平铺过程全部静默排布 (activate=False)，彻底消除 Windows DWM 频闪与排队拥塞
            pxy.apply_geometry(pos_x, pos_y, target_w, target_h, activate=False)

        # 仅在单窗口重排时才更新全局标准尺寸，多窗口网格平铺不污染单窗标准尺寸
        if len(ordered_pxys) <= 1 and target_w >= 300 and target_h >= 200:
            SBCIntradayChartDialog._global_sbc_size = (target_w, target_h)

    # 6. 🌟 【全部平铺窗口自动触发置顶查看】
    # 遍历所有平铺代理窗口，统一执行前置置顶唤醒 (Raise & TopMost View)，让操盘手清晰一览全部标的
    for pxy in active_proxies:
        try:
            if pxy.dlg is not None:
                pxy.dlg.raise_()
            elif pxy.hwnd:
                import win32gui, win32con
                win32gui.SetWindowPos(
                    pxy.hwnd,
                    win32con.HWND_TOP,
                    0, 0, 0, 0,
                    win32con.SWP_NOMOVE | win32con.SWP_NOSIZE | win32con.SWP_NOACTIVATE | win32con.SWP_SHOWWINDOW
                )
        except Exception:
            pass

    # 最后激活本组 SBC 窗口，避免 ATS 主窗口重新遮住已平铺的窗口。
    try:
        top_pxy = next(
            (pxy for pxy in active_proxies if pxy.dlg is parent_win),
            active_proxies[-1],
        )
        if top_pxy.dlg is not None:
            top_pxy.dlg.raise_()
            top_pxy.dlg.activateWindow()
        elif top_pxy.hwnd:
            import win32gui
            win32gui.SetForegroundWindow(top_pxy.hwnd)
    except Exception:
        pass

    # 7. 持久化最新窗口坐标 (按运行模式精准分流落盘，彻底消除 Launcher 误写 ATS 配置)
    try:
        if is_in_launcher:
            try:
                from run_sbc import save_launcher_holdings_windows
                # 🛡️ 重排仅更新窗口空间坐标，严禁在重排时生成新历史快照！
                save_launcher_holdings_windows(force=True, create_snapshot=False)
            except Exception as err_l:
                logger.debug(f"持仓重排持久化异常: {err_l}")
                save_all_open_sbc_windows()
        else:
            save_all_open_sbc_windows()
    except Exception as e:
        logger.debug(f"重排后持久化坐标异常: {e}")

    logger.info(f"🪟 [SBC窗口重排] 跨进程共 {len(active_proxies)} 个窗口已在 {len(screen_map)} 个屏幕平铺完成")

    # 8. 🌟 按 Q 重排时上涨窗口轮转红色慢闪 (2秒一次，闪3次，极限性能模式，0资源开销)
    try:
        dialogs_to_flash = [pxy.dlg for pxy in active_proxies if pxy.dlg is not None]
        if dialogs_to_flash:
            SBCRearrangeRisingFlashController.get_instance().trigger_rearrange_flash(dialogs_to_flash)
    except Exception as e_fl:
        logger.debug(f"触发重排上涨慢闪异常: {e_fl}")




class IntradayStrategyEditDialog(QDialog):
    """自定制分时策略 JSON 编辑器（支持单策略精准聚焦、一键新建/复制/删除策略与全量 JSON 多模式管理）"""
    def __init__(self, parent=None, initial_strategy_id: Optional[str] = None, current_code: Optional[str] = None):
        super().__init__(parent)
        self.setWindowTitle("⚙️ 自定制分时交易策略编辑器")
        self.resize(920, 660)
        self.engine = IntradayStrategyEngine.get_instance()
        self.initial_strategy_id = initial_strategy_id
        self.current_code = current_code
        self._full_config_data = {}
        self._current_selected_mode = ""  # 记录当前选中的策略 ID 或 "__ALL__"
        apply_dark_theme(self)
        self._load_full_config()
        self._init_ui()

    def _load_full_config(self):
        if os.path.exists(self.engine.config_path):
            try:
                with open(self.engine.config_path, "r", encoding="utf-8") as f:
                    self._full_config_data = json.load(f)
            except Exception as e:
                logger.error(f"加载策略配置文件失败: {e}")
                self._full_config_data = {"version": "2.0", "strategies": self.engine.strategies}
        else:
            self._full_config_data = {"version": "2.0", "strategies": self.engine.strategies}

    def _init_ui(self):
        layout = QVBoxLayout(self)
        layout.setContentsMargins(12, 12, 12, 12)
        layout.setSpacing(8)

        # 顶部策略选择与管理栏
        top_bar = QHBoxLayout()
        lbl_target = QLabel("🎯 策略选择:")
        lbl_target.setStyleSheet("color: #38bdf8; font-weight: bold; font-size: 10pt;")
        top_bar.addWidget(lbl_target)

        self.combo_strat = QComboBox()
        self.combo_strat.setStyleSheet("QComboBox { background-color: #1e1e2d; color: #ffaa44; border: 1px solid #ffaa44; border-radius: 4px; padding: 4px 8px; font-weight: bold; min-width: 320px; font-size: 9.5pt; }")
        top_bar.addWidget(self.combo_strat)

        btn_new_strat = QPushButton("➕ 新建策略")
        btn_new_strat.setStyleSheet("background-color: #1e3a24; color: #00ff88; font-weight: bold; border: 1px solid #00ff88; border-radius: 4px; padding: 4px 10px; font-size: 9pt;")
        btn_new_strat.setToolTip("基于标准阶梯模板创建一个全新独立策略")
        btn_new_strat.clicked.connect(self._on_create_new_strategy)
        top_bar.addWidget(btn_new_strat)

        btn_clone_strat = QPushButton("📑 复制策略")
        btn_clone_strat.setStyleSheet("background-color: #242436; color: #aad4ff; font-weight: bold; border: 1px solid #38bdf8; border-radius: 4px; padding: 4px 10px; font-size: 9pt;")
        btn_clone_strat.setToolTip("以当前选中的策略为蓝本快速克隆一套新策略")
        btn_clone_strat.clicked.connect(self._on_clone_current_strategy)
        top_bar.addWidget(btn_clone_strat)

        btn_del_strat = QPushButton("🗑️ 删除策略")
        btn_del_strat.setStyleSheet("background-color: #3a1e1e; color: #ff6666; font-weight: bold; border: 1px solid #ff4444; border-radius: 4px; padding: 4px 10px; font-size: 9pt;")
        btn_del_strat.setToolTip("从列表中移除当前选中的策略配置")
        btn_del_strat.clicked.connect(self._on_delete_strategy)
        top_bar.addWidget(btn_del_strat)

        top_bar.addStretch()

        self.lbl_tips = QLabel("💡 提示：在下方可实时编辑策略规则，保存后即时生效落盘。")
        self.lbl_tips.setStyleSheet("color: #00ff88; font-size: 9pt;")
        top_bar.addWidget(self.lbl_tips)

        layout.addLayout(top_bar)

        # JSON 编辑框
        self.txt_json = QTextEdit()
        self.txt_json.setStyleSheet("background-color: #121218; color: #00ff88; font-family: Consolas, 'Courier New', Monospace; font-size: 10pt; line-height: 1.3;")
        layout.addWidget(self.txt_json, 1)

        # 底部按钮栏
        btn_layout = QHBoxLayout()
        btn_format = QPushButton("🔄 格式化校验")
        btn_format.setStyleSheet("background-color: #242436; color: #38bdf8; font-weight: bold; border: 1px solid #38bdf8; border-radius: 4px; padding: 6px 14px;")
        btn_format.clicked.connect(self._on_format)

        btn_save = QPushButton("💾 保存并应用")
        btn_save.setStyleSheet("background-color: #007acc; color: white; font-weight: bold; border-radius: 4px; padding: 6px 18px;")
        btn_save.clicked.connect(self._on_save)

        btn_close = QPushButton("取消/关闭")
        btn_close.setStyleSheet("background-color: #333344; color: white; border-radius: 4px; padding: 6px 14px;")
        btn_close.clicked.connect(self.reject)

        btn_layout.addWidget(btn_format)
        btn_layout.addStretch()
        btn_layout.addWidget(btn_save)
        btn_layout.addWidget(btn_close)
        layout.addLayout(btn_layout)

        # 确定初始选中的策略
        target_id = self.initial_strategy_id
        if not target_id and self.current_code:
            auto_st = self.engine.auto_select_strategy(0.0, code=self.current_code)
            if auto_st:
                target_id = auto_st.get("id")

        self.combo_strat.currentIndexChanged.connect(self._on_combo_strat_changed)
        self._refresh_combo_strat(select_id=target_id)

    def _refresh_combo_strat(self, select_id: Optional[str] = None):
        self.combo_strat.blockSignals(True)
        self.combo_strat.clear()

        strats = self._full_config_data.get("strategies", [])
        for st in strats:
            st_id = st.get("id", "")
            st_name = st.get("name", st_id)
            t_codes = st.get("target_codes", [])
            t_str = f" [标的: {', '.join(t_codes)}]" if t_codes else ""
            self.combo_strat.addItem(f"📋 {st_name}{t_str}", st_id)

        self.combo_strat.addItem("🌐 全部策略配置 (全量 JSON 文件)", "__ALL__")

        target_idx = 0
        if select_id:
            for i in range(self.combo_strat.count()):
                if self.combo_strat.itemData(i) == select_id:
                    target_idx = i
                    break

        self.combo_strat.setCurrentIndex(target_idx)
        self.combo_strat.blockSignals(False)
        self._switch_to_mode(self.combo_strat.itemData(target_idx))

    def _switch_to_mode(self, mode: str):
        self._current_selected_mode = mode
        if mode == "__ALL__":
            self.setWindowTitle("⚙️ 自定制分时交易策略编辑器 - 【全量 JSON 配置】")
            content_str = json.dumps(self._full_config_data, ensure_ascii=False, indent=2)
            self.txt_json.setPlainText(content_str)
        else:
            strats = self._full_config_data.get("strategies", [])
            target_st = next((s for s in strats if s.get("id") == mode), None)
            if target_st:
                st_name = target_st.get("name", mode)
                self.setWindowTitle(f"⚙️ 自定制分时交易策略编辑器 - 【{st_name}】")
                content_str = json.dumps(target_st, ensure_ascii=False, indent=2)
                self.txt_json.setPlainText(content_str)
            else:
                self.txt_json.setPlainText("{\n}")

    def _on_combo_strat_changed(self, index: int):
        mode = self.combo_strat.itemData(index)
        self._switch_to_mode(mode)

    def _on_create_new_strategy(self):
        """【➕ 新建策略】一键根据标准阶梯模板生成全新独立策略并进入编辑"""
        strats = self._full_config_data.setdefault("strategies", [])
        new_idx = len(strats) + 1
        ts_suffix = str(int(time.time()))[-4:]
        new_id = f"strategy_custom_{ts_suffix}"
        target_code_str = self.current_code if self.current_code else "688888"
        new_name = f"新股自定义阶梯策略 {new_idx}（{target_code_str}）"

        new_strat = {
            "id": new_id,
            "name": new_name,
            "target_codes": [target_code_str] if target_code_str else [],
            "description": "基于时间轴分批减仓与价格笼子挂单的自定制分时阶梯策略",
            "applicable_rules": {
                "open_price_ranges": [
                    {"name": "标准档", "min": 0.0, "max": 99999.0, "action_mode": "standard"}
                ]
            },
            "phases": [
                {
                    "phase_id": "call_auction",
                    "name": "9:15~9:25 集合竞价定盘",
                    "start_time": "09:15",
                    "end_time": "09:25",
                    "description": "记录开盘价 Open，判定价格所属档位，锁定执行策略",
                    "rules": []
                },
                {
                    "phase_id": "opening_surge",
                    "name": "9:30~10:00 开盘冲高卖出",
                    "start_time": "09:30",
                    "end_time": "10:00",
                    "description": "开盘后冲高分批卖出第一批仓位",
                    "rules": [
                        {
                            "rule_id": f"rule_s{new_idx}_surge_10",
                            "name": "规则1: 开盘冲高涨10%卖50%",
                            "condition_mode": "standard",
                            "trigger_expr": "price >= open_price * 1.10",
                            "sell_ratio": 0.5,
                            "order_type": "limit_price_cage",
                            "price_offset_ratio": 1.02,
                            "description": "较开盘涨10%以上，按当前买一价*1.02限价单卖出50%"
                        },
                        {
                            "rule_id": f"rule_s{new_idx}_timeout",
                            "name": "规则1兜底: 10:00整超时卖30%",
                            "condition_mode": "all",
                            "trigger_expr": "current_time >= '10:00'",
                            "sell_ratio": 0.3,
                            "order_type": "market_price",
                            "description": "若10:00前未触发冲高条件，10:00整按市价卖出30%"
                        }
                    ]
                },
                {
                    "phase_id": "circuit_breaker",
                    "name": "9:30~15:00 临停复牌卖出",
                    "start_time": "09:30",
                    "end_time": "15:00",
                    "description": "触发较开盘价+30%临停复牌后卖出",
                    "rules": [
                        {
                            "rule_id": f"rule_s{new_idx}_halt_30",
                            "name": "规则2: 较开盘+30%临停复牌卖30%",
                            "condition_mode": "all",
                            "trigger_expr": "max_price >= open_price * 1.30",
                            "sell_ratio": 0.3,
                            "order_type": "limit",
                            "limit_price_expr": "open_price * 1.28",
                            "description": "复牌后3分钟内再卖30%，复牌前挂 Open*1.28 限价单"
                        }
                    ]
                },
                {
                    "phase_id": "closing_clearance",
                    "name": "14:50~14:57 尾盘清仓",
                    "start_time": "14:50",
                    "end_time": "14:57",
                    "description": "尾盘清仓剩余全部仓位",
                    "rules": [
                        {
                            "rule_id": f"rule_s{new_idx}_clear_all",
                            "name": "规则3: 尾盘市价清仓剩余",
                            "condition_mode": "all",
                            "trigger_expr": "current_time >= '14:50'",
                            "sell_ratio": 1.0,
                            "order_type": "market_price",
                            "description": "14:50~14:57 按买一价市价卖出剩余全部"
                        }
                    ]
                }
            ]
        }

        strats.append(new_strat)
        self._refresh_combo_strat(select_id=new_id)
        QMessageBox.information(self, "新建策略成功", f"✅ 已成功生成新策略【{new_name}】模板！\n可在下方直接调整参数与规则，修改后点击“保存并应用”即可生效。")

    def _on_clone_current_strategy(self):
        """【📑 复制策略】以当前选中的策略为基础克隆一份并直接切换至编辑"""
        if self._current_selected_mode == "__ALL__":
            QMessageBox.warning(self, "提示", "请在上方下拉列表中先选择一个具体策略，再进行复制克隆。")
            return

        strats = self._full_config_data.setdefault("strategies", [])
        target_st = next((s for s in strats if s.get("id") == self._current_selected_mode), None)
        if not target_st:
            QMessageBox.warning(self, "错误", "未找到要克隆的目标策略。")
            return

        cloned_strat = safe_deepcopy(target_st)
        ts_suffix = str(int(time.time()))[-4:]
        cloned_strat["id"] = f"{target_st.get('id', 'strat')}_copy_{ts_suffix}"
        cloned_strat["name"] = f"{target_st.get('name', '策略')} (副本)"
        
        strats.append(cloned_strat)
        self._refresh_combo_strat(select_id=cloned_strat["id"])
        QMessageBox.information(self, "克隆成功", f"✅ 已成功克隆策略【{cloned_strat['name']}】！\n可在下方直接修改配置。")

    def _on_delete_strategy(self):
        """【🗑️ 删除策略】从列表中安全移除当前选中的策略"""
        if self._current_selected_mode == "__ALL__":
            QMessageBox.warning(self, "提示", "全量配置文件不可直接删除！")
            return

        strats = self._full_config_data.get("strategies", [])
        if len(strats) <= 1:
            QMessageBox.warning(self, "提示", "当前只剩 1 套策略，不可继续删除，至少需要保留 1 套有效策略。")
            return

        target_st = next((s for s in strats if s.get("id") == self._current_selected_mode), None)
        if not target_st:
            return

        st_name = target_st.get("name", self._current_selected_mode)
        reply = QMessageBox.question(
            self, "确认删除",
            f"确定要删除策略【{st_name}】吗？\n删除后点击“保存并应用”将永久生效。",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No
        )
        if reply == QMessageBox.StandardButton.Yes:
            self._full_config_data["strategies"] = [s for s in strats if s.get("id") != self._current_selected_mode]
            next_select = self._full_config_data["strategies"][0].get("id") if self._full_config_data["strategies"] else "__ALL__"
            self._refresh_combo_strat(select_id=next_select)
            QMessageBox.information(self, "已移除", f"策略【{st_name}】已从临时列表中移除，点击“保存并应用”即可写入磁盘。")

    def _on_format(self):
        try:
            cur_text = self.txt_json.toPlainText()
            data = json.loads(cur_text)
            formatted = json.dumps(data, ensure_ascii=False, indent=2)
            self.txt_json.setPlainText(formatted)
            QMessageBox.information(self, "格式正确", "✅ JSON 语法校验通过并已自动格式化排版！")
        except Exception as e:
            QMessageBox.critical(self, "JSON 语法错误", f"❌ JSON 解析失败，请检查语法:\n{e}")

    def _on_save(self):
        content = self.txt_json.toPlainText()
        try:
            parsed = json.loads(content)
        except Exception as e:
            QMessageBox.critical(self, "JSON 语法错误", f"❌ 解析 JSON 格式失败，请修正后再保存:\n{e}")
            return

        try:
            if self._current_selected_mode == "__ALL__":
                if not isinstance(parsed, dict) or "strategies" not in parsed:
                    QMessageBox.warning(self, "格式错误", "❌ 全量配置必须为包含 'strategies' 列表的 JSON 对象！")
                    return
                self._full_config_data = parsed
            else:
                if not isinstance(parsed, dict):
                    QMessageBox.warning(self, "格式错误", "❌ 单策略配置必须为 JSON 对象 (dict)！")
                    return
                st_id = parsed.get("id") or self._current_selected_mode
                parsed["id"] = st_id
                strats = self._full_config_data.setdefault("strategies", [])
                replaced = False
                for idx, s in enumerate(strats):
                    if s.get("id") == st_id or s.get("id") == self._current_selected_mode:
                        strats[idx] = parsed
                        replaced = True
                        break
                if not replaced:
                    strats.append(parsed)

            if self.engine.save_config(self._full_config_data):
                self.engine.load_config()
                QMessageBox.information(self, "成功", "✅ 策略配置更新成功并已物理落盘！")
                self.accept()
            else:
                QMessageBox.warning(self, "错误", "❌ 策略配置保存失败，请检查文件写入权限。")
        except Exception as e:
            QMessageBox.critical(self, "保存异常", f"❌ 保存策略配置失败:\n{e}")


class IntegratedTradingStrategyPanel(QWidget):
    """
    【核心】分时阶梯交易策略 & 7 节点动态评估一体化工作台 (Tab 1)
    整合开盘定盘、策略阶段推进、规则达成状态、价格笼子挂单、买卖点信号流水与 SBC 实盘走势
    """
    manual_score_signal = pyqtSignal()

    def __init__(self, parent=None):
        super().__init__(parent)
        self.engine = IntradayStrategyEngine.get_instance()
        self.tdx_fetcher = TDXRealtimeFetcher.get_instance()
        self.code = "688826"
        self._is_updating = False
        self._init_ui()

    def _init_ui(self):
        main_layout = QVBoxLayout(self)
        main_layout.setContentsMargins(6, 6, 6, 6)
        main_layout.setSpacing(6)

        # 1. 顶部：开盘定盘速查与实时评级诊断卡
        status_card = QGroupBox("📌 开盘定盘速查 & 7 节点动态时序评级诊断")
        status_card.setStyleSheet("QGroupBox { border: 1px solid #303042; border-radius: 6px; margin-top: 4px; font-weight: bold; color: #38bdf8; background-color: #14141d; }")
        status_layout = QGridLayout(status_card)
        status_layout.setContentsMargins(10, 10, 10, 8)
        status_layout.setSpacing(6)

        self.lbl_open_info = QLabel("开盘基准: -- 元 | 所属档位: --")
        self.lbl_open_info.setStyleSheet("font-size: 10pt; font-weight: bold; color: #ffd700;")

        self.lbl_strat_name = QLabel("当前策略: --")
        self.lbl_strat_name.setStyleSheet("font-size: 10pt; font-weight: bold; color: #38bdf8;")

        self.lbl_score_badge = QLabel("🏆 综合评级: -- 分 (形态: --) | 资金强度: --")
        self.lbl_score_badge.setStyleSheet("font-size: 10.5pt; font-weight: bold; color: #00ff88;")

        self.lbl_position_status = QLabel("📦 持仓状态: 剩余 100% | 买卖步数: 0 步")
        self.lbl_position_status.setStyleSheet("font-size: 10pt; font-weight: bold; color: #ffaa44;")

        status_layout.addWidget(self.lbl_open_info, 0, 0)
        status_layout.addWidget(self.lbl_strat_name, 0, 1)
        status_layout.addWidget(self.lbl_score_badge, 1, 0)
        status_layout.addWidget(self.lbl_position_status, 1, 1)

        main_layout.addWidget(status_card)

        # 2. 💡 盘中阶段自动解析与实操指引
        self.action_card = QGroupBox()
        self.action_card.setStyleSheet("""
            QGroupBox {
                border: 2px solid #00ff88;
                border-radius: 6px;
                margin-top: 4px;
                font-weight: bold;
                color: #00ff88;
                background-color: #101918;
            }
        """)
        action_layout = QVBoxLayout(self.action_card)
        action_layout.setContentsMargins(8, 6, 8, 8)
        action_layout.setSpacing(4)

        action_header_lay = QHBoxLayout()
        lbl_action_head = QLabel("💡 盘中阶段自动解析与实操指引 (当前情况如何操作)")
        lbl_action_head.setStyleSheet("color: #00ff88; font-weight: bold; font-size: 9.5pt;")
        btn_open_sbc_win_top = QPushButton("📈 SBC 独立分时走势图")
        btn_open_sbc_win_top.setStyleSheet("background-color: #1e2638; color: #00ff88; font-weight: bold; border: 1.5px solid #00ff88; border-radius: 4px; padding: 2px 10px; font-size: 9pt;")
        btn_open_sbc_win_top.clicked.connect(self._on_open_sbc_chart_dialog)
        action_header_lay.addWidget(lbl_action_head)
        action_header_lay.addStretch()
        action_header_lay.addWidget(btn_open_sbc_win_top)
        action_layout.addLayout(action_header_lay)

        self.lbl_diagnosis = QLabel("⏳ 正在自动解析当前盘中阶段与行情特征...")
        self.lbl_diagnosis.setStyleSheet("color: #ffffff; font-size: 9.5pt; font-weight: bold;")
        self.lbl_diagnosis.setWordWrap(True)

        self.lbl_action = QLabel("【实操操作指引】--")
        self.lbl_action.setStyleSheet("color: #ffd700; font-size: 10pt; font-weight: bold; background: #1a221f; padding: 4px 8px; border-radius: 4px;")
        self.lbl_action.setWordWrap(True)

        action_layout.addWidget(self.lbl_diagnosis)
        action_layout.addWidget(self.lbl_action)
        main_layout.addWidget(self.action_card)

        # 3. 主分割器：左侧策略阶段与规则达成，右侧 SBC 实盘分时走势与指令流水
        self.main_splitter = QSplitter(Qt.Orientation.Horizontal)

        # ===== 左侧容器：时间轴策略阶段 + 规则达成表 + 7节点动态速查 =====
        left_container = QWidget()
        left_layout = QVBoxLayout(left_container)
        left_layout.setContentsMargins(0, 0, 0, 0)
        left_layout.setSpacing(6)

        # 阶段指示 ScrollArea
        phase_box = QGroupBox("⏳ 盘中时间轴策略阶段 (结合 7 节点动态指示)")
        phase_box.setStyleSheet("QGroupBox { border: 1px solid #303042; border-radius: 6px; font-weight: bold; color: #aad4ff; background-color: #14141d; }")
        phase_box_layout = QVBoxLayout(phase_box)
        phase_box_layout.setContentsMargins(4, 8, 4, 4)

        self.phase_scroll = QScrollArea(self)
        self.phase_scroll.setWidgetResizable(True)
        self.phase_scroll.setFrameShape(QFrame.Shape.NoFrame)
        self.phase_scroll.setStyleSheet("QScrollArea { background: transparent; border: none; }")
        self.scroll_content = QWidget(self.phase_scroll)
        self.scroll_layout = QVBoxLayout(self.scroll_content)
        self.scroll_layout.setContentsMargins(2, 2, 2, 2)
        self.scroll_layout.setSpacing(4)
        self.phase_scroll.setWidget(self.scroll_content)
        phase_box_layout.addWidget(self.phase_scroll)
        phase_box.setMinimumHeight(140)
        left_layout.addWidget(phase_box, 1)

        # 规则达成表格
        rule_box = QGroupBox("🔍 策略规则条件达成与挂单监控")
        rule_box.setStyleSheet("QGroupBox { border: 1px solid #303042; border-radius: 6px; font-weight: bold; color: #00ff88; background-color: #14141d; }")
        rule_box_layout = QVBoxLayout(rule_box)
        rule_box_layout.setContentsMargins(4, 8, 4, 4)

        self.table_rules = QTableWidget()
        self.table_rules.setColumnCount(5)
        self.table_rules.setHorizontalHeaderLabels(["规则名称", "目标触发条件", "卖出比例", "建议挂单价", "触发状态"])
        self.table_rules.setAlternatingRowColors(True)
        self.table_rules.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        self.table_rules.setStyleSheet("QTableWidget { background-color: #101017; gridline-color: #252535; color: #d0d0e0; font-size: 8.5pt; } QHeaderView::section { background-color: #1a1a26; color: #00ff88; font-weight: bold; padding: 3px; }")

        h_r = self.table_rules.horizontalHeader()
        h_r.setSectionResizeMode(0, QHeaderView.ResizeMode.Interactive)
        h_r.setSectionResizeMode(1, QHeaderView.ResizeMode.Stretch)
        h_r.setSectionResizeMode(2, QHeaderView.ResizeMode.ResizeToContents)
        h_r.setSectionResizeMode(3, QHeaderView.ResizeMode.Interactive)
        h_r.setSectionResizeMode(4, QHeaderView.ResizeMode.ResizeToContents)
        self.table_rules.setColumnWidth(0, 130)
        self.table_rules.setColumnWidth(3, 85)
        bind_table_column_persistence(self.table_rules, "tab1_table_rules_col_widths")
        self.table_rules.cellDoubleClicked.connect(lambda r, c: handle_table_cell_double_click(self.table_rules, r, c, self))

        rule_box_layout.addWidget(self.table_rules)
        rule_box.setMinimumHeight(130)
        left_layout.addWidget(rule_box, 1)

        # 7 节点动态评估速查表 (输入价格校准自动评分)
        node_box = QGroupBox("🎯 7 节点时序评估 (根据当时价格/换手自动评分，数据异常可手动输入价格校准)")
        node_box.setStyleSheet("QGroupBox { border: 1px solid #303042; border-radius: 6px; font-weight: bold; color: #ffd700; background-color: #14141d; }")
        node_box_layout = QVBoxLayout(node_box)
        node_box_layout.setContentsMargins(4, 8, 4, 4)

        node_header_lay = QHBoxLayout()
        lbl_node_hint = QLabel("💡 评分由系统根据价格全自动评估；若行情出错可在【校准价格/换手】列输入真实价格。")
        lbl_node_hint.setStyleSheet("color: #00ff88; font-size: 8pt;")
        btn_reset_node_params = QPushButton("🔄 重置校准")
        btn_reset_node_params.setStyleSheet("background-color: #222232; color: #38bdf8; font-weight: bold; border: 1px solid #38bdf8; border-radius: 3px; padding: 1px 6px; font-size: 8pt;")
        btn_reset_node_params.clicked.connect(self._on_reset_node_custom_params)
        node_header_lay.addWidget(lbl_node_hint)
        node_header_lay.addStretch()
        node_header_lay.addWidget(btn_reset_node_params)
        node_box_layout.addLayout(node_header_lay)

        self.table_quick_nodes = QTableWidget()
        self.table_quick_nodes.setColumnCount(7)
        self.table_quick_nodes.setHorizontalHeaderLabels(["节点", "时间", "校准价格/换手", "特征观察解析", "信号判定", "自动评分", "权重"])
        self.table_quick_nodes.setAlternatingRowColors(True)
        self.table_quick_nodes.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        self.table_quick_nodes.setStyleSheet("QTableWidget { background-color: #101017; gridline-color: #252535; color: #d0d0e0; font-size: 8.5pt; } QHeaderView::section { background-color: #1a1a26; color: #ffd700; font-weight: bold; padding: 3px; }")

        h_q = self.table_quick_nodes.horizontalHeader()
        h_q.setSectionResizeMode(0, QHeaderView.ResizeMode.ResizeToContents)
        h_q.setSectionResizeMode(1, QHeaderView.ResizeMode.ResizeToContents)
        h_q.setSectionResizeMode(2, QHeaderView.ResizeMode.Interactive)
        h_q.setSectionResizeMode(3, QHeaderView.ResizeMode.Stretch)
        h_q.setSectionResizeMode(4, QHeaderView.ResizeMode.ResizeToContents)
        h_q.setSectionResizeMode(5, QHeaderView.ResizeMode.ResizeToContents)
        h_q.setSectionResizeMode(6, QHeaderView.ResizeMode.ResizeToContents)
        self.table_quick_nodes.setColumnWidth(2, 95)

        bind_table_column_persistence(self.table_quick_nodes, "tab1_table_quick_nodes_col_widths")
        self.table_quick_nodes.cellDoubleClicked.connect(lambda r, c: handle_table_cell_double_click(self.table_quick_nodes, r, c, self))

        node_box_layout.addWidget(self.table_quick_nodes)
        node_box.setMinimumHeight(150)
        left_layout.addWidget(node_box, 1)

        self.main_splitter.addWidget(left_container)

        # ===== 右侧容器：SBC 实盘走势 + 买卖点触发明细 + 执行流水日志 =====
        right_container = QWidget()
        right_layout = QVBoxLayout(right_container)
        right_layout.setContentsMargins(0, 0, 0, 0)
        right_layout.setSpacing(6)

        # SBC 分时走势卡片
        sbc_box = QGroupBox("📊 SBC 实盘分时走势与关键阶梯基准线")
        sbc_box.setStyleSheet("QGroupBox { border: 1px solid #303042; border-radius: 6px; font-weight: bold; color: #00ff88; background-color: #14141d; }")
        sbc_box_layout = QVBoxLayout(sbc_box)
        sbc_box_layout.setContentsMargins(6, 8, 6, 6)

        self.txt_sbc_info = QTextEdit()
        self.txt_sbc_info.setReadOnly(True)
        self.txt_sbc_info.setStyleSheet("background-color: #0e0e14; color: #38bdf8; font-family: Consolas, Monospace; font-size: 9.5pt;")
        sbc_box_layout.addWidget(self.txt_sbc_info)
        sbc_box.setMinimumHeight(180)
        right_layout.addWidget(sbc_box, 1)

        # 买卖点明细表
        sig_box = QGroupBox("⚡ 策略执行买卖点明细 (实盘/模拟/推演触发)")
        sig_box.setStyleSheet("QGroupBox { border: 1px solid #303042; border-radius: 6px; font-weight: bold; color: #ffaa44; background-color: #14141d; }")
        sig_box_layout = QVBoxLayout(sig_box)
        sig_box_layout.setContentsMargins(4, 8, 4, 4)

        self.table_signals = QTableWidget()
        self.table_signals.setColumnCount(5)
        self.table_signals.setHorizontalHeaderLabels(["时间", "买卖动作", "执行价", "卖出比例", "触发规则/理由"])
        self.table_signals.setAlternatingRowColors(True)
        self.table_signals.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        self.table_signals.setStyleSheet("QTableWidget { background-color: #101017; gridline-color: #252535; color: #d0d0e0; font-size: 8.5pt; } QHeaderView::section { background-color: #1a1a26; color: #ffaa44; font-weight: bold; padding: 3px; }")

        h_s = self.table_signals.horizontalHeader()
        h_s.setSectionResizeMode(0, QHeaderView.ResizeMode.ResizeToContents)
        h_s.setSectionResizeMode(1, QHeaderView.ResizeMode.ResizeToContents)
        h_s.setSectionResizeMode(2, QHeaderView.ResizeMode.ResizeToContents)
        h_s.setSectionResizeMode(3, QHeaderView.ResizeMode.ResizeToContents)
        h_s.setSectionResizeMode(4, QHeaderView.ResizeMode.Stretch)

        bind_table_column_persistence(self.table_signals, "tab1_table_signals_col_widths")
        self.table_signals.cellDoubleClicked.connect(lambda r, c: handle_table_cell_double_click(self.table_signals, r, c, self))
        sig_box_layout.addWidget(self.table_signals)
        sig_box.setMinimumHeight(130)
        right_layout.addWidget(sig_box, 1)

        # 路由日志
        log_box = QGroupBox("📋 策略路由与实盘指令流水日志")
        log_box.setStyleSheet("QGroupBox { border: 1px solid #303042; border-radius: 6px; font-weight: bold; color: #38bdf8; background-color: #14141d; }")
        log_box_layout = QVBoxLayout(log_box)
        log_box_layout.setContentsMargins(4, 8, 4, 4)

        self.txt_log = QTextEdit()
        self.txt_log.setReadOnly(True)
        self.txt_log.setStyleSheet("background-color: #0e0e14; color: #00ff88; font-family: Consolas, Monospace; font-size: 9pt;")
        log_box_layout.addWidget(self.txt_log)
        log_box.setMinimumHeight(110)
        right_layout.addWidget(log_box, 1)

        self.main_splitter.addWidget(right_container)

        # 4. 从 QSettings 物理持久化恢复 Splitter 左右分割位置
        settings = QSettings("pyQuant3", "IntradayWorkbench")
        splitter_state = settings.value("main_splitter_state")
        if splitter_state:
            self.main_splitter.restoreState(splitter_state)
        else:
            self.main_splitter.setSizes([600, 620])

        self.main_splitter.splitterMoved.connect(self._save_splitter_state)
        main_layout.addWidget(self.main_splitter, 1)

        self.phase_items = []
        self._last_strategy_id = None

    def _save_splitter_state(self):
        """【💾 物理持久化】实时保存 Splitter 分割布局位置到 QSettings"""
        settings = QSettings("pyQuant3", "IntradayWorkbench")
        settings.setValue("main_splitter_state", self.main_splitter.saveState())

    def _on_reset_node_custom_params(self):
        self.engine.reset_node_custom_params(self.code)
        self.manual_score_signal.emit()

    def _rebuild_phase_items(self, strategy: Dict[str, Any]):
        st_id = strategy.get("id") if isinstance(strategy, dict) else None
        if getattr(self, "_last_strategy_id", None) == st_id and self.phase_items:
            return
        self._last_strategy_id = st_id

        # 记录滚动位置
        sb = self.phase_scroll.verticalScrollBar()
        old_val = sb.value()

        while self.scroll_layout.count():
            item = self.scroll_layout.takeAt(0)
            if item:
                w = item.widget()
                if w:
                    w.deleteLater()

        self.phase_items = []
        phases = strategy.get("phases", []) if isinstance(strategy, dict) else []

        if not phases:
            phase_defs = [
                ("09:15~09:25", "1️⃣ 集合竞价定盘段", "记录开盘价 Open，判定所属档位并锁定策略 (权重15%)"),
                ("09:30~10:00", "2️⃣ 开盘冲高卖出段", "冲高≥10%按价格笼子卖50%，10:00前未触发兜底卖30% (权重35%)"),
                ("10:00~15:00", "3️⃣ 临停复牌/持股观察段", "+30%临停复牌前挂1.28x卖30% / 回撤10%移动止盈 (权重25%)"),
                ("14:50~14:57", "4️⃣ 尾盘决策/清仓段", "收盘/最高>=90%且>=8分留10%底仓过夜，否则全部清仓 (权重25%)")
            ]
        else:
            num_emojis = ["1️⃣", "2️⃣", "3️⃣", "4️⃣", "5️⃣", "6️⃣", "7️⃣", "8️⃣"]
            phase_defs = []
            for idx, p in enumerate(phases):
                s_t = str(p.get("start_time", "") or "")
                e_t = str(p.get("end_time", "") or "")
                t_range = str(p.get("time_range", "") or "")
                if not t_range:
                    t_range = f"{s_t}~{e_t}" if (s_t and e_t) else f"阶段 {p.get('phase_id', idx+1)}"
                p_name = str(p.get("name", f"阶段 {idx+1}"))
                emoji = num_emojis[idx] if idx < len(num_emojis) else f"{idx+1}️⃣"
                if not any(char in p_name for char in ["1️⃣", "2️⃣", "3️⃣", "4️⃣", "5️⃣", "6️⃣", "7️⃣", "8️⃣"]):
                    p_name = f"{emoji} {p_name}"
                p_desc = str(p.get("description") or p.get("action_guidance") or "")
                phase_defs.append((str(t_range), str(p_name), str(p_desc)))

        for idx, (time_range, phase_title, phase_desc) in enumerate(phase_defs):
            p_box = QFrame(self.scroll_content)
            p_box.setObjectName("PhaseItemFrame")
            p_box.setMinimumHeight(44)
            p_box.setStyleSheet("QFrame#PhaseItemFrame { background-color: #14141c; border: 1px solid #22222d; border-radius: 4px; } QLabel { border: none; background: transparent; }")
            p_layout = QVBoxLayout(p_box)
            p_layout.setContentsMargins(6, 4, 6, 4)
            p_layout.setSpacing(2)

            h_lay = QHBoxLayout()
            h_lay.setContentsMargins(0, 0, 0, 0)

            lbl_time = QLabel(str(time_range))
            lbl_time.setStyleSheet("font-weight: bold; color: #ffaa44; font-size: 8.5pt;")
            lbl_title = QLabel(str(phase_title))
            lbl_title.setStyleSheet("font-weight: bold; color: #ffffff; font-size: 8.5pt;")
            lbl_status = QLabel("⏳ 待生效")
            lbl_status.setStyleSheet("font-weight: bold; color: #555566; font-size: 8pt;")

            h_lay.addWidget(lbl_time)
            h_lay.addWidget(lbl_title)
            h_lay.addStretch()
            h_lay.addWidget(lbl_status)

            lbl_sub = QLabel(str(phase_desc))
            lbl_sub.setStyleSheet("color: #8e8e9e; font-size: 8pt;")

            p_layout.addLayout(h_lay)
            p_layout.addWidget(lbl_sub)
            self.scroll_layout.addWidget(p_box)

            self.phase_items.append({
                "frame": p_box,
                "lbl_time": lbl_time,
                "lbl_title": lbl_title,
                "lbl_status": lbl_status,
                "lbl_desc": lbl_sub
            })

        sb.setValue(old_val)

    def update_data(
        self,
        code: str,
        open_price: float,
        price: float,
        high_price: float,
        low_price: float,
        vwap: float,
        turnover_rate: float,
        amount: float,
        bid1_price: float,
        current_time_str: str,
        strategy: Dict[str, Any],
        is_unlisted: bool = False,
        last_close: Optional[float] = None
    ):
        """全面刷新一体化工作台数据（带滚动条位置锁定保护）"""
        self.code = code
        c_clean = str(code).zfill(6)

        strat_id = strategy.get("id", "") if strategy else ""
        strat_type = strategy.get("strategy_type", "") if strategy else ""
        target_newstock_codes = self.engine.get_all_target_codes()
        has_stock_spec = bool(strategy and ("stock_spec" in strategy or strategy.get("schema_version") == "v1.0-unified"))
        is_daily_strategy = (
            strat_type in ("daily_surge", "general", "daily")
            or "daily" in strat_id
            or "surge" in strat_id
            or (not has_stock_spec and c_clean not in target_newstock_codes)
        )

        # 1. 评估 7 节点动态打分与形态
        eval_res = self.engine.evaluate_seven_nodes(
            code=c_clean,
            current_time_str=current_time_str,
            open_price=open_price,
            price=price,
            high_price=high_price,
            low_price=low_price,
            vwap=vwap,
            turnover_rate=turnover_rate,
            amount=amount,
            strategy_id=strat_id,
            last_close=last_close
        )

        tot_score = eval_res.get("total_weighted_score", 0.0)
        pattern = eval_res.get("pattern", "--")
        intensity_val = eval_res.get("intensity_ratio", 0.0)
        state = self.engine._get_stock_state(c_clean, open_price)
        rem_ratio = float(state.get("remaining_ratio", state.get("remaining_position_ratio", 1.0)))
        signals = state.get("signals", [])
        logs = state.get("execution_logs", [])

        # 🛡️ 待上市新股持仓与信号绝对纯净保护
        if is_unlisted:
            signals = []
            logs = []
            rem_ratio = 1.0
            state["signals"] = []
            state["triggered_rules"] = set()
            state["remaining_ratio"] = 1.0
            state["remaining_position_ratio"] = 1.0
            state["execution_logs"] = []
        elif signals:
            tot_sold = sum(
                float(getattr(s, "sell_ratio", 0.0) or (s.debug_info.get("sell_ratio", 0.0) if hasattr(s, "debug_info") and isinstance(s.debug_info, dict) else 0.0))
                for s in signals
            )
            if tot_sold > 0:
                rem_ratio = max(0.0, min(rem_ratio, 1.0 - tot_sold))
                state["remaining_ratio"] = rem_ratio
                state["remaining_position_ratio"] = rem_ratio

        # 2. 顶部状态卡
        tier_name, _, _ = self.engine.get_open_price_tier(open_price, code=c_clean)
        
        if is_unlisted:
            issue_p = float(strategy.get("stock_spec", {}).get("issue_price", open_price) or open_price)
            self.lbl_open_info.setText(f"💡 【待上市新股】发行基准: {issue_p:.2f}元 (尚未挂牌) | 估价档位: {tier_name} | 估价现价: {price:.2f}元")
            self.lbl_strat_name.setText(f"当前策略: {strategy.get('name', '专属上市阶梯策略')}")
            self.lbl_score_badge.setText(
                f"🏆 综合评级: <font color='#00ff88'>{tot_score:.2f}分</font> (形态: <font color='#ffd700'>【待上市估价】</font>) | 发行价: {issue_p:.2f}元"
            )
            self.lbl_position_status.setText(
                f"📦 标的状态: <font color='#38bdf8'><b>待上市挂牌</b></font> | 估价推演就绪"
            )
            self.lbl_diagnosis.setText(f"⏱️ [{current_time_str}] 【待上市新股】尚未正式挂牌上市交易，已为您自动载入发行基准价 ({issue_p:.2f}元)。")
            self.lbl_action.setText("【待上市估价推演】当前标的处于待上市阶段，系统已配置发行价与阶梯估价模型。您可开启顶部【💡 开启手动估价】自由推演 7 节点买卖点。")
        else:
            if is_daily_strategy:
                open_gain_str = f" (今开幅: {((open_price-last_close)/last_close*100):+.2f}%)" if (last_close and last_close > 0 and open_price > 0) else ""
                self.lbl_open_info.setText(f"开盘基准: {open_price:.2f}元{open_gain_str} | 现价: {price:.2f}元 | VWAP: {vwap:.2f}元")
            else:
                self.lbl_open_info.setText(f"开盘基准: {open_price:.2f}元 | 所属档位: {tier_name} | 现价: {price:.2f}元 | VWAP: {vwap:.2f}元")

            self.lbl_strat_name.setText(f"当前策略: {strategy.get('name', '默认策略')}")
            self.lbl_score_badge.setText(
                f"🏆 综合评级: <font color='#00ff88'>{tot_score:.2f}分</font> (形态: <font color='#ffd700'>【{pattern}】</font>) | 资金强度: {intensity_val:.2f}x"
            )
            pos_color_top = "#00ff88" if rem_ratio > 0.3 else ("#ffd700" if rem_ratio > 0.001 else "#ff5555")
            pos_suffix_top = " (已清仓)" if rem_ratio <= 0.001 else ""
            self.lbl_position_status.setText(
                f"📦 持仓状态: 剩余 <font color='{pos_color_top}'><b>{rem_ratio*100:.0f}%</b>{pos_suffix_top}</font> | 已触发: {len(signals)} 步买卖"
            )
            self.lbl_diagnosis.setText(f"⏱️ [{current_time_str}] {eval_res.get('current_status_diagnosis', '')}")
            self.lbl_action.setText(eval_res.get("action_execution_text", ""))

        # 4. 时间轴策略阶段高亮（带滚动条位置锁定）
        sb_phase = self.phase_scroll.verticalScrollBar()
        old_phase_pos = sb_phase.value()
        self._rebuild_phase_items(strategy)

        clean_t = current_time_str[-8:] if len(current_time_str) >= 8 else current_time_str
        if len(clean_t) > 5 and ":" in clean_t:
            clean_t = clean_t[:5]

        curr_phase, curr_phase_idx = self.engine.get_current_phase(clean_t, strategy)
        for idx, item in enumerate(self.phase_items):
            if idx == curr_phase_idx:
                item["frame"].setStyleSheet("QFrame#PhaseItemFrame { background-color: #1e2638; border: 2px solid #38bdf8; border-radius: 4px; } QLabel { border: none; background: transparent; }")
                item["lbl_status"].setText("🔥 执行中")
                item["lbl_status"].setStyleSheet("font-weight: bold; color: #00ff88; font-size: 8pt;")
            elif idx < curr_phase_idx:
                item["frame"].setStyleSheet("QFrame#PhaseItemFrame { background-color: #161822; border: 1px solid #2a2a3a; border-radius: 4px; } QLabel { border: none; background: transparent; }")
                item["lbl_status"].setText("✅ 已完成")
                item["lbl_status"].setStyleSheet("font-weight: bold; color: #8e8e93; font-size: 8pt;")
            else:
                item["frame"].setStyleSheet("QFrame#PhaseItemFrame { background-color: #12121a; border: 1px solid #20202c; border-radius: 4px; } QLabel { border: none; background: transparent; }")
                item["lbl_status"].setText("⏳ 待生效")
                item["lbl_status"].setStyleSheet("font-weight: bold; color: #555566; font-size: 8pt;")

        sb_phase.setValue(old_phase_pos)

        # 5. 规则达成表格（带滚动条锁定）
        sb_rules = self.table_rules.verticalScrollBar()
        old_rule_pos = sb_rules.value()

        if curr_phase:
            rules = curr_phase.get("rules", [])
            triggered_rules = state.get("triggered_rules", set())
            if self.table_rules.rowCount() != len(rules):
                self.table_rules.setRowCount(len(rules))

            for row, r in enumerate(rules):
                r_id = r.get("rule_id", "")
                r_name = r.get("name", r_id)
                r_ratio = f"{r.get('sell_ratio', 0.0)*100:.0f}%"

                if open_price > 0:
                    if r_id in ["rule_a1_surge", "rule_pz_surge_10"]:
                        target_str = f"≥ {open_price*1.10:.2f}元 (+10%)"
                        sugg_p = f"{round((bid1_price if bid1_price>0 else price)*1.02, 2):.2f}元"
                    elif r_id in ["rule_a2_halt_30", "rule_pz_halt_30"]:
                        target_str = f"最高 ≥ {open_price*1.30:.2f}元 (+30%)"
                        sugg_p = f"{round(open_price*1.28, 2):.2f}元"
                    elif is_daily_strategy and ("surge" in r_id or "profit" in r_id):
                        target_str = r.get("trigger_expr", f"冲高 ≥ {open_price*1.03:.2f}元")
                        sugg_p = f"{price:.2f}元(市价)"
                    else:
                        target_str = r.get("trigger_expr", "--")
                        sugg_p = f"{price:.2f}元(市价)"
                else:
                    target_str = r.get("trigger_expr", "--")
                    sugg_p = "--"

                status_str = "✅ 已触发卖出" if r_id in triggered_rules else "⏳ 监控中"
                status_color = "#00ff88" if r_id in triggered_rules else "#ffaa44"

                _set_or_update_table_item(self.table_rules, row, 0, r_name)
                _set_or_update_table_item(self.table_rules, row, 1, target_str)
                _set_or_update_table_item(self.table_rules, row, 2, r_ratio, align=Qt.AlignmentFlag.AlignCenter)
                _set_or_update_table_item(self.table_rules, row, 3, sugg_p, fg_color="#ffd700")
                _set_or_update_table_item(self.table_rules, row, 4, status_str, fg_color=status_color)

        sb_rules.setValue(old_rule_pos)

        # 6. 7 节点动态打分速查表（带滚动条锁定 & 价格校准自动评分）
        sb_quick = self.table_quick_nodes.verticalScrollBar()
        old_quick_pos = sb_quick.value()

        node_results = eval_res.get("node_results", [])
        if self.table_quick_nodes.rowCount() != len(node_results):
            self.table_quick_nodes.setRowCount(len(node_results))

        self._is_updating = True
        for row, nr in enumerate(node_results):
            judg_color = "#00ff88" if nr["judgment"] == "强" else ("#38bdf8" if nr["judgment"] == "中" else "#ff5555")
            _set_or_update_table_item(self.table_quick_nodes, row, 0, nr["name"])
            _set_or_update_table_item(self.table_quick_nodes, row, 1, nr["time_str"])

            # 列 2: 价格/换手校准输入框 (QDoubleSpinBox)
            unit_str = nr.get("input_unit", "元")
            input_v = float(nr.get("input_val", 0.0))
            spin = self.table_quick_nodes.cellWidget(row, 2)
            if not isinstance(spin, QDoubleSpinBox):
                spin = QDoubleSpinBox()
                spin.setRange(0.0, 5000.0)
                spin.setSingleStep(1.0 if unit_str == "%" else 5.0)
                spin.setSuffix(f" {unit_str}")
                spin.setStyleSheet("background-color: #1a1a26; color: #ffd700; font-weight: bold; border: 1px solid #38bdf8; border-radius: 3px;")
                spin.valueChanged.connect(self._make_param_spin_handler(row, nr["node_id"]))
                self.table_quick_nodes.setCellWidget(row, 2, spin)

            spin.blockSignals(True)
            spin.setSuffix(f" {unit_str}")
            spin.setValue(input_v)
            spin.blockSignals(False)

            # 列 3: 特征解析观察值
            _set_or_update_table_item(self.table_quick_nodes, row, 3, nr["observed_val"], tooltip=nr["observed_val"])

            # 列 4: 信号判定
            _set_or_update_table_item(self.table_quick_nodes, row, 4, nr["judgment"], fg_color=judg_color, align=Qt.AlignmentFlag.AlignCenter)

            # 列 5: 自动评分展示 (不可手动乱改，由价格严谨推导)
            score_fg = "#00ff88" if nr["final_score"] >= 8.0 else ("#38bdf8" if nr["final_score"] >= 6.0 else "#ff5555")
            _set_or_update_table_item(self.table_quick_nodes, row, 5, f"{nr['final_score']:.1f}分", fg_color=score_fg, font=QFont("Arial", 9, QFont.Weight.Bold), align=Qt.AlignmentFlag.AlignCenter)

            # 列 6: 权重
            _set_or_update_table_item(self.table_quick_nodes, row, 6, nr["weight_pct"], align=Qt.AlignmentFlag.AlignCenter)

        sb_quick.setValue(old_quick_pos)
        self._is_updating = False

        # 7. SBC 实盘走势与基准线 (100% 策略与标的自适应)
        strat_name = strategy.get("name", "分时阶梯策略") if strategy else "分时阶梯策略"
        spec = self.engine.get_stock_ladder_spec(code)
        issue_p = float(spec.get("issue_price", 0.0) or 0.0)
        if issue_p <= 0:
            try:
                from ats.new_stock_fetcher import NewStockFetcher
                ipo_dict = getattr(NewStockFetcher.get_instance(), '_cached_ipo_dict', {}) or {}
                if code in ipo_dict:
                    issue_p = float(ipo_dict[code].get("issue_price", 0.0) or 0.0)
            except Exception:
                pass
        float_mv_yi = float(spec.get("float_mv_yi", 14.24))

        # 获取昨日真实 OHLC (昨开、昨高、昨低、昨收)
        y_ohlc = self.tdx_fetcher.get_cached_yesterday_ohlc(code) if hasattr(self, 'tdx_fetcher') and self.tdx_fetcher else {}
        y_open = y_ohlc.get("open", 0.0)
        y_high = y_ohlc.get("high", 0.0)
        y_low = y_ohlc.get("low", 0.0)
        y_close = y_ohlc.get("close", last_close if (last_close and last_close > 0) else 0.0)
        if y_close <= 0 and last_close and last_close > 0:
            y_close = last_close

        # 今日真实最高最低校准 (优先使用传入快照与今日分时校验后的极值，杜绝昨日极值残留)
        cur_snap_h = high_price if (high_price and high_price > 0) else price
        cur_snap_l = low_price if (low_price and low_price > 0) else price
        max_p = state.get("max_price", cur_snap_h)
        min_p = state.get("min_price", cur_snap_l)
        if cur_snap_h > 0 and (max_p <= 0 or max_p > cur_snap_h * 1.15 or max_p < cur_snap_h * 0.85):
            max_p = cur_snap_h
        if cur_snap_l > 0 and (min_p <= 0 or min_p < cur_snap_l * 0.85 or min_p > cur_snap_l * 1.15):
            min_p = cur_snap_l

        red = "#ff5555"
        gold = "#ffd700"
        cyan = "#38bdf8"
        green = "#00ff88"

        # 🛡️ 识别新股首日保护模式 (100% 由策略引擎权威判定，绝不因盘前缺少昨日数据而误判)
        is_first_listing_day = bool(self.engine.is_stock_first_listing_day(code))

        if is_unlisted:
            # 💡 【待上市新股展示模式】：尚未上市挂牌，以发行价与阶梯推演为主
            op_line_str = f"【开盘基准】: 发行基准价: <font color='{gold}'><b>{issue_p:.2f} 元</b></font> <font color='{cyan}'>(尚未上市挂牌·估价模式)</font><br/>"
            hl_line_str = f"【挂牌状态】: <font color='#ffd700'><b>待上市阶段</b></font> (发行价: <font color='{gold}'><b>{issue_p:.2f}元</b></font> | 估价推演就绪)<br/>"
        elif is_first_listing_day:
            # 🛡️ 【新股首日保护模式】：无昨日数据，以真实发行价 issue_p 与今日开盘价 open_price 为锚
            base_ref_p = issue_p if issue_p > 0 else (open_price if open_price > 0 else price)

            # 1. 今开 vs 发行价 (高开溢价为红，破发为绿)
            col_open = red if (open_price >= base_ref_p) else green
            op_gain_pct = ((open_price - base_ref_p) / base_ref_p * 100.0) if base_ref_p > 0 else 0.0
            col_op_pct = red if op_gain_pct >= 0 else green

            # 2. 最高价 vs 今日开盘价 (突破开盘价冲高为红，未超开盘为绿)
            col_high = red if (max_p > open_price and open_price > 0) else green

            # 3. 最低价 vs 今日开盘价 (日内从未跌破开盘价为红/极强，跌破开盘价为绿/防守)
            col_low = red if (min_p >= open_price and open_price > 0) else green

            # 4. 现价 vs 今日开盘价 (在开盘价上方为红，在开盘价下方为绿)
            col_price = red if (price >= open_price and open_price > 0) else green

            op_line_str = f"【开盘基准】: 今开: <font color='{col_open}'><b>{open_price:.2f} 元</b></font> <font color='{col_op_pct}'>({op_gain_pct:+.2f}%)</font> (发行价基准: <font color='{gold}'><b>{issue_p:.2f}元</b></font> | 首日挂牌无昨开)<br/>"
            hl_line_str = f"【实时成交】: <font color='{col_price}'><b>{price:.2f} 元</b></font>(最高: <font color='{col_high}'><b>{max_p:.2f}元</b></font> / 最低: <font color='{col_low}'><b>{min_p:.2f}元</b></font> | 首日对标开盘价)<br/>"
        else:
            # 📈 【常规多日对比模式】：已有昨日真实 OHLC
            lc_val = y_close if y_close > 0 else (last_close if (last_close and last_close > 0) else open_price)

            # 1. 开盘价：若 >= 昨开 (或昨收) 显示红，低于昨开显示绿
            if y_open > 0:
                col_open = red if (open_price >= y_open) else green
            else:
                col_open = red if (open_price >= lc_val) else green

            # 2. 最高价：若 >= 昨高 显示红 (突破昨高/强势新高)，低于昨高显示绿
            if y_high > 0:
                col_high = red if (max_p >= y_high) else green
            else:
                col_high = red if (max_p >= open_price) else green

            # 3. 最低价：若 >= 昨低 显示红 (低点抬升/未破昨低/强势防守)，低于昨低显示绿 (破位创新低)
            if y_low > 0:
                col_low = red if (min_p >= y_low) else green
            else:
                col_low = red if (min_p >= open_price) else green

            # 4. 现价：若 >= 昨收 显示红，低于昨收显示绿
            col_price = red if (price >= lc_val) else green

            # 格式化昨日关键位对比片段
            y_open_str = f" | 昨开: <font color='{gold}'><b>{y_open:.2f}元</b></font>" if y_open > 0 else ""

            lc_str = f"<font color='{gold}'><b>{lc_val:.2f} 元</b></font>" if lc_val > 0 else f"<font color='{gold}'><b>{open_price:.2f} 元</b></font>"
            op_pct_val = ((open_price - lc_val) / lc_val * 100.0) if lc_val > 0 else 0.0
            col_op_pct = red if op_pct_val >= 0 else green
            op_line_str = f"【开盘基准】: 今开: <font color='{col_open}'><b>{open_price:.2f} 元</b></font> <font color='{col_op_pct}'>({op_pct_val:+.2f}%)</font> (昨收基准: {lc_str}{y_open_str})<br/>"
            
            if y_high > 0 and y_low > 0:
                hl_line_str = (
                    f"【实时成交】: <font color='{col_price}'><b>{price:.2f} 元</b></font>"
                    f"(最高: <font color='{col_high}'><b>{max_p:.2f}元</b></font> |昨高:<font color='{gold}'><b>{y_high:.2f}元</b></font> /"
                    f"最低: <font color='{col_low}'><b>{min_p:.2f}元</b></font> |昨低: <font color='{gold}'><b>{y_low:.2f}元</b></font>)<br/>"
                )
            else:
                hl_line_str = f"【实时成交】: <font color='{col_price}'><b>{price:.2f} 元</b></font>(最高: <font color='{col_high}'><b>{max_p:.2f}元</b></font> / 最低: <font color='{col_low}'><b>{min_p:.2f}元</b></font>)<br/>"

        col_pos_sbc = green if rem_ratio > 0.3 else (gold if rem_ratio > 0.001 else "#ff5555")
        pos_suffix_sbc = " (已分批止盈/清仓完毕)" if rem_ratio <= 0.001 else ""
        if is_daily_strategy:
            sbc_html = (
                f"<div style='font-family: Consolas, Microsoft YaHei; font-size: 9.5pt; line-height: 1.5; color: #e0e0e0;'>"
                f"=== 📊 <font color='{cyan}'><b>【{code} {resolve_stock_name(code)}】{strat_name}</b></font> ===<br/>"
                f"{op_line_str}"
                f"{hl_line_str}"
                f"【均价线 VWAP】: <font color='{gold}'><b>{vwap:.2f} 元</b></font> | 换手率: <font color='{cyan}'><b>{turnover_rate:.2f}%</b></font> | 成交额: <font color='{gold}'><b>{amount/1e8:.2f} 亿元</b></font> (流通市值:{float_mv_yi:.1f}亿)<br/>"
                f"【冲高卖出目标 (+3%~+5%)】: <font color='{red}'><b>{open_price*1.03:.2f} ~ {open_price*1.05:.2f} 元</b></font> (冲高分批止盈 30%)<br/>"
                f"【破分时均线止损/减仓】: <font color='{red}'><b>{vwap:.2f} 元</b></font> (跌破分时均价线 VWAP 触发减仓)<br/>"
                f"【移动止盈清仓 (-3%~-5%)】: <font color='{red}'><b>{max_p*0.96:.2f} 元</b></font> (日内高点回撤触发)<br/>"
                f"【当前持仓管理】: 剩余持仓比例 <font color='{col_pos_sbc}'><b>{rem_ratio*100:.0f}%</b>{pos_suffix_sbc}</font><br/>"
                f"</div>"
            )
        else:
            sbc_html = (
                f"<div style='font-family: Consolas, Microsoft YaHei; font-size: 9.5pt; line-height: 1.5; color: #e0e0e0;'>"
                f"=== 📊 <font color='{cyan}'><b>【{code} {resolve_stock_name(code)}】{strat_name}</b></font> ===<br/>"
                f"{op_line_str}"
                f"{hl_line_str}"
                f"【均价线 VWAP】: <font color='{gold}'><b>{vwap:.2f} 元</b></font> | 换手率: <font color='{cyan}'><b>{turnover_rate:.1f}%</b></font> | 成交额: <font color='{gold}'><b>{amount/1e8:.2f} 亿元</b></font> (流通市值:{float_mv_yi:.1f}亿)<br/>"
                f"【冲高卖出目标 (+10%)】: <font color='{red}'><b>{open_price*1.10:.2f} 元</b></font> (价格笼子限价卖出 50%)<br/>"
                f"【临停触发目标 (+30%)】: <font color='{red}'><b>{open_price*1.30:.2f} 元</b></font> (复牌前挂单 1.28x=<font color='{red}'><b>{open_price*1.28:.2f}</b></font> 卖出 30%)<br/>"
                f"【移动止盈清仓 (-10%)】: <font color='{red}'><b>{max_p*0.90:.2f} 元</b></font> (高点回撤 10% 触发)<br/>"
                f"【当前持仓管理】: 剩余持仓比例 <font color='{col_pos_sbc}'><b>{rem_ratio*100:.0f}%</b>{pos_suffix_sbc}</font><br/>"
                f"</div>"
            )

        if self.txt_sbc_info.toHtml() != sbc_html:
            sb_sbc = self.txt_sbc_info.verticalScrollBar()
            saved_sbc_pos = sb_sbc.value()
            self.txt_sbc_info.setHtml(sbc_html)
            sb_sbc.setValue(saved_sbc_pos)

        # 8. 买卖点明细表（带滚动条锁定）
        sb_sig = self.table_signals.verticalScrollBar()
        old_sig_pos = sb_sig.value()

        if self.table_signals.rowCount() != len(signals):
            self.table_signals.setRowCount(len(signals))

        for r, s in enumerate(signals):
            pct_str = f"{getattr(s, 'sell_ratio', 0.5)*100:.0f}%"
            sugg_p = getattr(s, 'suggested_price', s.price)
            _set_or_update_table_item(self.table_signals, r, 0, s.timestamp)
            _set_or_update_table_item(self.table_signals, r, 1, "🔴 卖出", fg_color="#ff5555", font=QFont("Arial", 9, QFont.Weight.Bold))
            _set_or_update_table_item(self.table_signals, r, 2, f"{s.price:.2f}元 (挂单:{sugg_p:.2f})", fg_color="#ffd700")
            _set_or_update_table_item(self.table_signals, r, 3, pct_str, align=Qt.AlignmentFlag.AlignCenter)
            _set_or_update_table_item(self.table_signals, r, 4, s.reason, tooltip=s.reason)

        sb_sig.setValue(old_sig_pos)

        # 9. 路由日志 (带文本脏检查与滚动条锁定)
        new_log_text = "\n".join(logs) if logs else ""
        if self.txt_log.toPlainText() != new_log_text:
            sb_log = self.txt_log.verticalScrollBar()
            saved_log_pos = sb_log.value()
            self.txt_log.setPlainText(new_log_text)
            sb_log.setValue(saved_log_pos)

    def _on_open_sbc_chart_dialog(self):
        """【📈 打开/激活 SBC 独立分时走势图窗口】支持多标的多窗口并行对比观察，非模态、非置顶"""
        code = getattr(self, 'code', getattr(self, '_current_stock_code', '688826'))
        open_sbc_chart_dialog(self, code)

    def _make_param_spin_handler(self, row: int, node_id: str):
        def _handler(val: float):
            if not self._is_updating:
                self.engine.set_node_custom_param(self.code, node_id, val)
                # 反向同步到顶部的估价微调控件 (DoubleSpinBox)
                parent = self.parent()
                while parent:
                    if hasattr(parent, 'spin_eval_open') and hasattr(parent, 'spin_eval_price'):
                        if node_id == "node_1_auction":
                            parent.spin_eval_open.blockSignals(True)
                            parent.spin_eval_open.setValue(val)
                            parent.spin_eval_open.blockSignals(False)
                            # 同步更新 open_price
                            state = self.engine._get_stock_state(self.code, val)
                            state["open_price"] = val
                        elif node_id == "node_2_first_wave":
                            parent.spin_eval_price.blockSignals(True)
                            parent.spin_eval_price.setValue(val)
                            parent.spin_eval_price.blockSignals(False)
                        elif node_id == "node_3_turnover":
                            parent.spin_eval_turnover.blockSignals(True)
                            parent.spin_eval_turnover.setValue(val)
                            parent.spin_eval_turnover.blockSignals(False)
                        break
                    parent = parent.parent()
                self.manual_score_signal.emit()
        return _handler

    def _on_reset_node_custom_params(self):
        """【🔄 重置校准】清空节点自定义参数与人工评分，重新极速拉取 TDX 分时 K 线精准恢复早盘真实节点"""
        self.engine.reset_node_custom_params(self.code)
        # manual_score_signal 已连接工作台的异步分时补全入口。
        parent = self.parent()
        while parent:
            if hasattr(parent, '_sync_eval_spins_for_current_stock'):
                parent._sync_eval_spins_for_current_stock()
                break
            parent = parent.parent()
        self.manual_score_signal.emit()


def fetch_stock_realtime_data_headless(
    code_str: str,
    engine: Any = None,
    tdx_fetcher: Any = None,
    data_source: str = "TDX_REALTIME",
    manual_params: Optional[Dict[str, float]] = None,
    parent_window: Optional[Any] = None,
    latest_df: Optional[pd.DataFrame] = None
) -> Tuple[float, float, float, float, float, float, float, float, str, bool, float]:
    """
    【🛡️ 线程绝对安全：无 GUI 纯数据获取方法 (SRP/Thread-Safe)】
    绝对不调用任何 QWidget 的 getter/setter (如 isChecked, setValue, blockSignals, setText)！
    仅依赖纯 Python 对象计算与网络接口调用，可安全在后台工作线程执行。
    parent_window 保留签名兼容，后台不访问该 QObject。
    """
    c_clean = str(code_str).zfill(6)
    resolved_name = resolve_stock_name(c_clean)
    spec = engine.get_stock_ladder_spec(c_clean) if engine else {}
    float_mv_yi = float(spec.get("float_mv_yi", 15.0))

    # 0. 检测待上市新股
    is_unlisted = engine.is_stock_unlisted(c_clean) if engine else False
    issue_p = float(spec.get("issue_price", 0.0) or 0.0)
    if issue_p <= 0:
        try:
            from ats.new_stock_fetcher import NewStockFetcher
            ipo_dict = getattr(NewStockFetcher.get_instance(), '_cached_ipo_dict', {})
            if c_clean in ipo_dict:
                issue_p = float(ipo_dict[c_clean].get("issue_price", 0.0) or 0.0)
        except Exception:
            pass

    # 1. 手动估价模式 (由主线程预先提取好的 manual_params 字典驱动)
    if manual_params and data_source == "MANUAL_EVAL":
        op = float(manual_params.get("open", 0.0))
        tp = float(manual_params.get("price", 0.0))
        to_rate = float(manual_params.get("turnover", 0.0))
        hp = max(op, tp, op * 1.13)
        lp = min(op, tp)
        vw = (op + tp) / 2.0
        amt = float(to_rate / 100.0 * float_mv_yi * 1e8)
        b1 = tp
        lc = op
        return op, tp, hp, lp, vw, to_rate, amt, b1, resolved_name, is_unlisted, lc

    # 2. 待上市新股
    if is_unlisted:
        op_base = issue_p if issue_p > 0 else 0.0
        return op_base, op_base, op_base, op_base, op_base, 0.0, 0.0, op_base, resolved_name, True, op_base

    # 3. TDX 直连与 IPC 使用同一快照数据结构。
    snapshot = None
    if data_source == "TDX_REALTIME" and tdx_fetcher:
        try:
            tdx_snap = tdx_fetcher.fetch_stock_snapshot(c_clean)
            if tdx_snap and math.isfinite(float(tdx_snap.get("price", 0.0))) and float(tdx_snap.get("price", 0.0)) > 0:
                snapshot = tdx_snap
        except Exception as e:
            logger.debug(f"TDX 获取 {c_clean} 异常: {e}")

    # 4. ATS IPC 或本地行情快照
    if snapshot is None and latest_df is not None and not latest_df.empty:
        try:
            snapshot_engine = engine if engine is not None else IntradayStrategyEngine.get_instance()
            snapshot = snapshot_engine.extract_market_snapshot_from_df(latest_df, c_clean)
        except Exception as exc:
            logger.debug(f"IPC 获取 {c_clean} 异常: {exc}")

    if snapshot:
        try:
            tp = float(snapshot.get("price", 0.0))
            op = float(snapshot.get("open_price", tp))
            if math.isfinite(tp) and tp > 0 and math.isfinite(op) and op > 0:
                def value(key, default):
                    val = float(snapshot.get(key, default) or default)
                    return val if math.isfinite(val) else default

                return (op, tp, value("high_price", tp), value("low_price", tp),
                        value("vwap", tp), value("turnover_rate", 0.0), value("amount", 0.0),
                        value("bid1_price", tp), resolved_name, False, value("last_close", op))
        except (TypeError, ValueError):
            pass
    # 无有效行情时保持公开元组格式，以零值表示缺数，调用方不得进行实盘评分。
    return 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, resolved_name, False, 0.0


class PinzhunLadderStandaloneWindow(QMainWindow):
    """
    频准激光 8/18 专属上市盯盘与分时阶梯交易策略独立主窗口
    具备完全独立的窗口生命周期、窗口置顶、最大化最小化、多屏支持、TDX 极速秒级直连与估价自动评分能力
    """
    # 异步取数完成信号 (data_tuple, df_intraday, req_code, req_strat_id, req_version)
    _tick_data_ready = pyqtSignal(object, object, str, str, int)

    def __init__(self, code: Optional[str] = None, name: Optional[str] = None, parent=None):
        super().__init__(parent)
        self.engine = IntradayStrategyEngine.get_instance()
        self.tdx_fetcher = TDXRealtimeFetcher.get_instance()
        self.selected_strategy_id: Optional[str] = None
        self.selected_data_source: str = "TDX_REALTIME"  # TDX_REALTIME | ATS_IPC | MANUAL_EVAL
        self._is_stay_on_top = False
        self.tdx_log_dialog = None
        self._request_version = 0
        self._active_request_version = None
        self._pending_refresh = None
        self._is_tick_fetching = False
        self._is_closing = False
        self._tick_data_ready.connect(self._on_tick_data_received, Qt.ConnectionType.QueuedConnection)

        if isinstance(code, bool) or not code:
            json_codes = self.engine.get_all_target_codes()
            if json_codes:
                code = json_codes[0]
            elif parent and hasattr(parent, 'current_selected_code') and parent.current_selected_code:
                code = parent.current_selected_code
            elif parent and hasattr(parent, 'selected_code') and parent.selected_code:
                code = parent.selected_code
            else:
                code = "688826"

        self.code = "".join(filter(str.isdigit, str(code))).zfill(6) if code else "688826"
        if not self.code or self.code == "000000":
            self.code = "688826"
        self._known_codes = [self.code]

        if isinstance(name, bool) or not name or name == "未知" or name == self.code:
            if parent and hasattr(parent, 'get_stock_name'):
                self.name = parent.get_stock_name(self.code)
            else:
                self.name = resolve_stock_name(self.code)
        else:
            self.name = name

        # 独立窗口属性设置 (允许独立任务栏、独立最小化/最大化/关闭)
        self.setWindowFlags(Qt.WindowType.Window)
        self.setWindowTitle(f"⚡ 【{self.code} {self.name}】分时阶梯交易与时序评估系统")
        self.setMinimumSize(1020, 720)

        # 物理恢复窗口几何大小与位置 (QSettings + config/intraday_ui_layout.json 双保险落盘)
        settings = QSettings("pyQuant3", "IntradayWorkbench")
        geo = settings.value("main_window_geometry")
        layout_state = load_ui_layout_state("main_window_layout")

        restored = False
        if geo:
            try:
                restored = self.restoreGeometry(geo)
            except Exception:
                restored = False

        if not restored and layout_state and isinstance(layout_state, dict):
            w = layout_state.get("width", 1340)
            h = layout_state.get("height", 920)
            x = layout_state.get("x")
            y = layout_state.get("y")
            is_max = layout_state.get("is_maximized", False)
            self.resize(w, h)
            if x is not None and y is not None:
                self.move(x, y)
            if is_max:
                self.showMaximized()
            restored = True

        if not restored:
            self.resize(1340, 920)

        # 🎨 全局应用 ATS 统一暗黑主题样式表模板 (QSS)
        apply_dark_theme(self)

        # 缓存最新接收到的 DataFrame
        self._latest_df: Optional[pd.DataFrame] = None

        self._init_ui()
        self._load_mock_or_live_data()

    def _init_ui(self):
        central_widget = QWidget(self)
        self.setCentralWidget(central_widget)
        layout = QVBoxLayout(central_widget)
        layout.setContentsMargins(8, 8, 8, 8)
        layout.setSpacing(6)

        # 1. 顶部 Header 控制栏 第一行：以策略为主导驱动标的与价格联动
        hdr_layout = QHBoxLayout()
        self.title_lbl = QLabel(f"📈 【{self.code} {self.name}】分时阶梯交易与时序评估工作台")
        self.title_lbl.setStyleSheet("font-size: 11pt; font-weight: bold; color: #38bdf8;")

        lbl_strat = QLabel("📋 策略:")
        lbl_strat.setStyleSheet("font-weight: bold; color: #ffaa44;")

        self.combo_strategy = QComboBox()
        self.combo_strategy.setStyleSheet("QComboBox { background-color: #1e1e2d; color: #ffaa44; border: 1px solid #ffaa44; border-radius: 4px; padding: 2px 6px; font-weight: bold; min-width: 220px; }")
        self._populate_strategy_combo()
        self.combo_strategy.currentIndexChanged.connect(self._on_combo_strategy_changed)

        lbl_select = QLabel("🎯 标的:")
        lbl_select.setStyleSheet("font-weight: bold; color: #00ff88;")

        self.combo_code = QComboBox()
        self.combo_code.setStyleSheet("QComboBox { background-color: #1e1e2d; color: #00ff88; border: 1px solid #00ff88; border-radius: 4px; padding: 2px 6px; font-weight: bold; min-width: 140px; }")
        self._populate_code_combo()
        self.combo_code.currentIndexChanged.connect(self._on_combo_code_changed)

        lbl_src = QLabel("📡 数据源:")
        lbl_src.setStyleSheet("font-weight: bold; color: #aad4ff;")

        self.combo_source = QComboBox()
        self.combo_source.addItem("⚡ 【TDX 极速秒级直连 1s】", "TDX_REALTIME")
        self.combo_source.addItem("🔄 【ATS 后台 IPC 同步】", "ATS_IPC")
        self.combo_source.addItem("✍️ 【手动估价/推演模式】", "MANUAL_EVAL")
        self.combo_source.setStyleSheet("QComboBox { background-color: #1e1e2d; color: #00ff88; border: 1px solid #00ff88; border-radius: 4px; padding: 2px 6px; font-weight: bold; min-width: 175px; }")
        self.combo_source.currentIndexChanged.connect(self._on_source_changed)

        # TDX 连接状态徽标
        raw_host = getattr(self.tdx_fetcher, 'current_host', None)
        if isinstance(raw_host, (tuple, list)) and len(raw_host) >= 3:
            tdx_host_str = f"{raw_host[1]}:{raw_host[2]}"
        else:
            tdx_host_str = "默认"
        raw_lat = getattr(self.tdx_fetcher, 'latency_ms', 0.0)
        lat_val = float(raw_lat) if isinstance(raw_lat, (int, float)) else 0.0
        self.lbl_tdx_status = QLabel(f"🟢 TDX: {tdx_host_str} ({lat_val:.0f}ms)")
        self.lbl_tdx_status.setStyleSheet("color: #00ff88; font-size: 8.5pt; font-weight: bold; background-color: #14241d; padding: 3px 6px; border-radius: 3px; border: 1px solid #00ff88;")

        btn_refresh = QPushButton("⚡ 刷新")
        btn_refresh.setStyleSheet("background-color: #0e3a5f; color: #38bdf8; font-weight: bold; border: 1px solid #38bdf8; border-radius: 4px; padding: 3px 8px;")
        btn_refresh.clicked.connect(self._on_manual_refresh)

        btn_clear_cache = QPushButton("🧹 清理缓存")
        btn_clear_cache.setStyleSheet("background-color: #3b1419; color: #ff6666; font-weight: bold; border: 1px solid #ff6666; border-radius: 4px; padding: 3px 8px;")
        btn_clear_cache.setToolTip("强力清除当前标的的内存与磁盘错误缓存，重新拉取最新 TDX 分时数据")
        btn_clear_cache.clicked.connect(self._on_clear_stock_cache)

        self.btn_topmost = QPushButton("📌 置顶: 关")
        self.btn_topmost.setStyleSheet("background-color: #242436; color: #d0d0e0; font-weight: bold; border: 1px solid #555566; border-radius: 4px; padding: 3px 8px;")
        self.btn_topmost.clicked.connect(self._toggle_stay_on_top)

        btn_rearrange = QPushButton("🪟 窗口重排")
        btn_rearrange.setStyleSheet("background-color: #1a2e22; color: #00ff88; font-weight: bold; border: 1px solid #00ff88; border-radius: 4px; padding: 3px 8px;")
        btn_rearrange.setToolTip("自动将所有已打开的 SBC 分时走势窗口网格平铺重排对齐")
        btn_rearrange.clicked.connect(self.rearrange_all_sbc_windows)

        btn_auto_eval = QPushButton("⚡ 全量检测")
        btn_auto_eval.setStyleSheet("background-color: #1e3a5f; color: #38bdf8; font-weight: bold; border: 1px solid #38bdf8; border-radius: 4px; padding: 3px 8px;")
        btn_auto_eval.clicked.connect(self._on_eval_all_codes)

        btn_edit = QPushButton("⚙️ 策略编辑")
        btn_edit.setStyleSheet("background-color: #242436; color: #aad4ff; font-weight: bold; border: 1px solid #38bdf8; border-radius: 4px; padding: 3px 8px;")
        btn_edit.clicked.connect(self._on_open_editor)

        btn_close = QPushButton("关闭")
        btn_close.setStyleSheet("background-color: #2b2b36; color: #d1d5db; border-radius: 4px; padding: 3px 8px;")
        btn_close.clicked.connect(self.close)

        hdr_layout.addWidget(self.title_lbl)
        hdr_layout.addStretch()
        hdr_layout.addWidget(lbl_strat)
        hdr_layout.addWidget(self.combo_strategy)
        hdr_layout.addWidget(lbl_select)
        hdr_layout.addWidget(self.combo_code)
        hdr_layout.addWidget(lbl_src)
        hdr_layout.addWidget(self.combo_source)
        hdr_layout.addWidget(self.lbl_tdx_status)
        hdr_layout.addWidget(btn_refresh)
        hdr_layout.addWidget(btn_clear_cache)
        hdr_layout.addWidget(btn_rearrange)
        hdr_layout.addWidget(self.btn_topmost)
        hdr_layout.addWidget(btn_auto_eval)
        hdr_layout.addWidget(btn_edit)
        hdr_layout.addWidget(btn_close)
        layout.addLayout(hdr_layout)

        # 2. 顶部第二行：【💡 估价自动评估 & 手动输入快速推演栏 (带默认关闭开关)】
        eval_bar_layout = QHBoxLayout()
        eval_bar_layout.setContentsMargins(0, 0, 0, 0)
        eval_bar_layout.setSpacing(8)

        self.chk_manual_eval = QCheckBox("💡 开启手动估价/异常推演 (默认关闭)")
        self.chk_manual_eval.setChecked(False) # 默认关闭，绝对优先保证实盘自动获取不受干扰
        self.chk_manual_eval.setStyleSheet("QCheckBox { color: #ffd700; font-weight: bold; font-size: 8.5pt; } QCheckBox::indicator:unchecked { border: 1px solid #777799; background: #1a1a24; } QCheckBox::indicator:checked { border: 1px solid #00ff88; background: #00ff88; }")
        self.chk_manual_eval.toggled.connect(self._on_toggle_manual_eval)

        lbl_open_p = QLabel("开盘估价:")
        lbl_open_p.setStyleSheet("color: #aad4ff; font-size: 8.5pt;")
        self.spin_eval_open = QDoubleSpinBox()
        self.spin_eval_open.setRange(1.0, 5000.0)
        self.spin_eval_open.setValue(10.0)
        self.spin_eval_open.setSingleStep(5.0)
        self.spin_eval_open.setSuffix(" 元")
        self.spin_eval_open.setStyleSheet("background-color: #1a1a24; color: #ffd700; font-weight: bold; border: 1px solid #ffd700; border-radius: 3px; padding: 2px;")
        self.spin_eval_open.setEnabled(False) # 默认禁用
        self.spin_eval_open.valueChanged.connect(self._on_eval_param_changed)

        lbl_curr_p = QLabel("当前现价/估价:")
        lbl_curr_p.setStyleSheet("color: #aad4ff; font-size: 8.5pt;")
        self.spin_eval_price = QDoubleSpinBox()
        self.spin_eval_price.setRange(1.0, 5000.0)
        self.spin_eval_price.setValue(11.0)
        self.spin_eval_price.setSingleStep(5.0)
        self.spin_eval_price.setSuffix(" 元")
        self.spin_eval_price.setStyleSheet("background-color: #1a1a24; color: #00ff88; font-weight: bold; border: 1px solid #00ff88; border-radius: 3px; padding: 2px;")
        self.spin_eval_price.setEnabled(False) # 默认禁用
        self.spin_eval_price.valueChanged.connect(self._on_eval_param_changed)

        lbl_to_p = QLabel("换手率估算:")
        lbl_to_p.setStyleSheet("color: #aad4ff; font-size: 8.5pt;")
        self.spin_eval_turnover = QDoubleSpinBox()
        self.spin_eval_turnover.setRange(0.0, 100.0)
        self.spin_eval_turnover.setValue(62.5)
        self.spin_eval_turnover.setSingleStep(1.0)
        self.spin_eval_turnover.setSuffix(" %")
        self.spin_eval_turnover.setStyleSheet("background-color: #1a1a24; color: #38bdf8; font-weight: bold; border: 1px solid #38bdf8; border-radius: 3px; padding: 2px;")
        self.spin_eval_turnover.valueChanged.connect(self._on_eval_param_changed)

        self.btn_auto_calc = QPushButton("⚡ 根据估价全自动评分 & 策略推演")
        self.btn_auto_calc.setStyleSheet("background-color: #1e3a24; color: #00ff88; font-weight: bold; border: 1px solid #00ff88; border-radius: 4px; padding: 3px 12px;")
        self.btn_auto_calc.setEnabled(False) # 默认禁用
        self.btn_auto_calc.clicked.connect(self._on_apply_custom_eval)

        # 📜 TDX 数据获取日志与异常诊断按钮 (与龙头榜样式完全一致)
        self.btn_tdx_log = QPushButton("📜 TDX日志")
        self.btn_tdx_log.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_tdx_log.setToolTip("查看通达信 (pytdx) 行情拉取实时日志、非交易休市状态与网络诊断")
        self.btn_tdx_log.setStyleSheet("""
            QPushButton { 
                background-color: #1a2233; 
                color: #aad4ff; 
                border: 1px solid #334466; 
                border-radius: 3px; 
                padding: 3px 10px; 
                font-size: 8.5pt; 
                font-weight: bold; 
            }
            QPushButton:hover { 
                background-color: #2b3855; 
                color: #00ffcc; 
                border: 1px solid #00ffcc; 
            }
        """)
        self.btn_tdx_log.clicked.connect(self._open_tdx_log_dialog)

        eval_bar_layout.addWidget(self.chk_manual_eval)
        eval_bar_layout.addWidget(lbl_open_p)
        eval_bar_layout.addWidget(self.spin_eval_open)
        eval_bar_layout.addWidget(lbl_curr_p)
        eval_bar_layout.addWidget(self.spin_eval_price)
        eval_bar_layout.addWidget(lbl_to_p)
        eval_bar_layout.addWidget(self.spin_eval_turnover)
        eval_bar_layout.addWidget(self.btn_auto_calc)
        eval_bar_layout.addStretch()
        eval_bar_layout.addWidget(self.btn_tdx_log)

        layout.addLayout(eval_bar_layout)

        # 3. 中央 3 大 Tab 选项卡
        self.tab_widget = QTabWidget(self)
        self.tab_widget.setStyleSheet("""
            QTabWidget::pane {
                border: 1px solid #2a2a3a;
                background-color: #101017;
            }
            QTabBar::tab {
                background-color: #161622;
                color: #a0a0c0;
                font-weight: bold;
                padding: 7px 16px;
                border-top-left-radius: 4px;
                border-top-right-radius: 4px;
                margin-right: 2px;
            }
            QTabBar::tab:selected {
                background-color: #1e2638;
                color: #00ff88;
                border-bottom: 2px solid #00ff88;
            }
        """)

        # Tab 1: 【核心主工作台】分时阶梯交易策略 & 7节点动态时序评估工作台
        self.integrated_panel = IntegratedTradingStrategyPanel(self)
        self.integrated_panel.manual_score_signal.connect(self._load_mock_or_live_data)
        self.tab_widget.addTab(self.integrated_panel, "⚡ 分时阶梯交易策略 & 7节点动态评估一体化工作台")

        # Tab 2: 开盘全天分时模拟回测与情景演练器
        self.sim_panel = IntradaySimulationWidget(self)
        self.sim_panel.tick_emitted_signal.connect(self._on_simulation_tick_emitted)
        self.tab_widget.addTab(self.sim_panel, "🎮 上市全天分时模拟回测与情景演练 (A/B/C/D型)")

        # Tab 3: 专属盯盘模板 & 综合评分明细汇总
        self.pinzhun_monitor_panel = PinzhunLaserMonitorWidget(self)
        self.pinzhun_monitor_panel.score_changed_signal.connect(self._load_mock_or_live_data)
        self.tab_widget.addTab(self.pinzhun_monitor_panel, f"📋 【{self.name}】专属盯盘模板 & 综合评分汇总")

        layout.addWidget(self.tab_widget, 1)

        # 4. 定时刷新 Timer (秒级自动推进，基准 3.0s，支持自适应退避调节)
        self.timer = QTimer(self)
        try:
            self.timer.setTimerType(Qt.TimerType.CoarseTimer)
        except Exception:
            pass
        self.timer.setInterval(3000)
        self.timer.timeout.connect(self._on_tick_update)
        self.timer.start()

        # 初始化时按当前标的同步估价控件与 Tab2/Tab3 视图
        self._sync_eval_spins_for_current_stock()
        self.sim_panel.set_stock_code(self.code)
        self.pinzhun_monitor_panel.set_stock_code(self.code)

        # 5. 快捷键 T 置顶支持
        bind_top_shortcut(self, self._toggle_stay_on_top)

    def _toggle_stay_on_top(self):
        """切换窗口置顶状态 (快捷键: T, 无缝 0 闪烁)"""
        self._is_stay_on_top = not getattr(self, '_is_stay_on_top', False)
        set_seamless_stay_on_top(self, self._is_stay_on_top)
        if self._is_stay_on_top:
            self.btn_topmost.setText("📌 置顶 (T): 开")
            self.btn_topmost.setStyleSheet("background-color: #1e3a24; color: #00ff88; font-weight: bold; border: 1px solid #00ff88; border-radius: 4px; padding: 3px 8px;")
        else:
            self.btn_topmost.setText("📌 置顶 (T): 关")
            self.btn_topmost.setStyleSheet("background-color: #242436; color: #d0d0e0; font-weight: bold; border: 1px solid #555566; border-radius: 4px; padding: 3px 8px;")

    def _on_toggle_manual_eval(self, checked: bool):
        """【开关】手动估价/异常推演开关切换：默认关闭，防止干扰实盘"""
        # 更新输入框与推演按钮启用状态
        self.spin_eval_open.setEnabled(checked)
        self.spin_eval_price.setEnabled(checked)
        self.spin_eval_turnover.setEnabled(checked)
        self.btn_auto_calc.setEnabled(checked)

        target_source = "MANUAL_EVAL" if checked else "TDX_REALTIME"
        if self.selected_data_source != target_source:
            self.combo_source.blockSignals(True)
            idx = self.combo_source.findData(target_source)
            if idx >= 0:
                self.combo_source.setCurrentIndex(idx)
            self.selected_data_source = target_source
            self.combo_source.blockSignals(False)

        if not checked:
            # 关闭手动估价时，重置节点覆盖参数，完全恢复实盘自动拉取
            self.engine.reset_node_custom_params(self.code)
            self.lbl_tdx_status.show()
            self._update_tdx_status_badge()
        else:
            self.lbl_tdx_status.setText("✍️ 估价模式")
            self.lbl_tdx_status.show()
            self._on_eval_param_changed()
            return

        self._load_mock_or_live_data()

    def _on_source_changed(self, index: int):
        self.selected_data_source = self.combo_source.itemData(index)
        is_manual = (self.selected_data_source == "MANUAL_EVAL")
        if hasattr(self, 'chk_manual_eval'):
            self.chk_manual_eval.blockSignals(True)
            self.chk_manual_eval.setChecked(is_manual)
            self.spin_eval_open.setEnabled(is_manual)
            self.spin_eval_price.setEnabled(is_manual)
            self.spin_eval_turnover.setEnabled(is_manual)
            self.btn_auto_calc.setEnabled(is_manual)
            self.chk_manual_eval.blockSignals(False)

        if self.selected_data_source == "TDX_REALTIME":
            self.lbl_tdx_status.show()
            self._update_tdx_status_badge()
        elif self.selected_data_source == "MANUAL_EVAL":
            self.lbl_tdx_status.setText("✍️ 估价模式")
            self.lbl_tdx_status.show()
        else:
            self.lbl_tdx_status.hide()
        self._load_mock_or_live_data()

    def _on_clear_stock_cache(self):
        """【🧹 彻底清理单股缓存】强力清除内存与磁盘错误缓存并立即重置对齐"""
        c_clean = str(self.code).zfill(6)
        self.tdx_fetcher.clear_stock_cache(c_clean)
        self.engine.clear_stock_cache(c_clean)

        if hasattr(self, '_sbc_dialogs'):
            for d in self._sbc_dialogs.values():
                if d and d.isVisible():
                    d.reload_chart()
        elif hasattr(self, '_sbc_dialog') and self._sbc_dialog is not None:
            self._sbc_dialog.reload_chart()

        self._on_manual_refresh()
        QMessageBox.information(self, "🧹 缓存已强力重置", f"标的 [{c_clean} {self.name}] 的内存与磁盘行情缓存已成功强力清除！\n已自动拉取最新 TDX 分时数据并重置评级！")

    def rearrange_all_sbc_windows(self):
        """【🪟 窗口重排】自动平铺重排所有打开的 SBC 窗口 (保持各自窗口原尺寸不变，只顺畅排列 x, y 坐标)"""
        rearrange_all_sbc_windows(parent_win=self)

    def _on_eval_param_changed(self):
        """当用户修改开盘估价、现价估价或换手率时自动同步 7 节点校准参数并触发评分"""
        if not getattr(self, 'chk_manual_eval', None) or not self.chk_manual_eval.isChecked():
            return
        if hasattr(self, 'spin_eval_open'):
            op = self.spin_eval_open.value()
            tp = self.spin_eval_price.value()
            to_rate = self.spin_eval_turnover.value()
            self.open_price = op
            # 实时同步到引擎中 7 节点对应的节点校准槽位
            self.engine.set_node_custom_param(self.code, "node_1_auction", op)
            self.engine.set_node_custom_param(self.code, "node_2_first_wave", tp)
            self.engine.set_node_custom_param(self.code, "node_3_turnover", to_rate)
            # 同步更新股票状态
            state = self.engine._get_stock_state(self.code, op)
            state["open_price"] = op
            if tp > state.get("max_price", 0.0):
                state["max_price"] = tp
        self._load_mock_or_live_data()

    def _on_apply_custom_eval(self):
        """手动点击估价评估按钮：一键开启估价模式并全自动打分"""
        if hasattr(self, 'chk_manual_eval'):
            self.chk_manual_eval.setChecked(True)
        idx = self.combo_source.findData("MANUAL_EVAL")
        if idx >= 0:
            self.combo_source.setCurrentIndex(idx)
        self.selected_data_source = "MANUAL_EVAL"
        self._on_eval_param_changed()

    def _save_window_layout(self):
        """【💾 物理落盘】保存主窗口尺寸、坐标与最大化状态到 QSettings 及 JSON 配置文件"""
        try:
            settings = QSettings("pyQuant3", "IntradayWorkbench")
            settings.setValue("main_window_geometry", self.saveGeometry())

            geo = self.geometry()
            save_ui_layout_state("main_window_layout", {
                "width": geo.width(),
                "height": geo.height(),
                "x": geo.x(),
                "y": geo.y(),
                "is_maximized": self.isMaximized()
            })
        except Exception:
            pass

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._save_window_layout()

    def moveEvent(self, event):
        super().moveEvent(event)
        self._save_window_layout()

    def closeEvent(self, event):
        """关闭窗口时持久化保存主窗口大小与位置，并安全持久化策略状态变动"""
        self._save_window_layout()
        try:
            if hasattr(self, 'engine') and self.engine:
                self.engine.save_intraday_cache(force=False)
        except Exception:
            pass
        super().closeEvent(event)

    def _on_live_timer_tick(self):
        """3.0s 定时刷新回调：在 TDX 直连模式且未开启手动估价勾选时，自动驱动界面极速跳动与评估"""
        if getattr(self, "selected_data_source", "") == "TDX_REALTIME":
            if not hasattr(self, "chk_manual_eval") or not self.chk_manual_eval.isChecked():
                self._load_mock_or_live_data()

    def _on_manual_refresh(self):
        """用户手动点击【⚡ 刷新】按钮：重置 TDX 静默状态并立即拉取"""
        if self.tdx_fetcher:
            self.tdx_fetcher.reset_code_dormancy(self.code)
        self._load_mock_or_live_data()

    def _open_tdx_log_dialog(self):
        """打开/激活通达信高频数据获取诊断日志独立窗口"""
        from PyQt6.sip import isdeleted
        from ats.ui.hot_sector_leaderboard import TDXFetchLogDialog
        if self.tdx_log_dialog is not None and not isdeleted(self.tdx_log_dialog):
            self.tdx_log_dialog.show()
            self.tdx_log_dialog.raise_()
            self.tdx_log_dialog.activateWindow()
            return

        self.tdx_log_dialog = TDXFetchLogDialog(parent=self)
        self.tdx_log_dialog.show()
        self.tdx_log_dialog.raise_()
        self.tdx_log_dialog.activateWindow()

    def _update_tdx_status_badge(self):
        if self.tdx_fetcher and self.tdx_fetcher.current_host:
            h = self.tdx_fetcher.current_host
            is_dormant = self.code in getattr(self.tdx_fetcher, '_unlisted_or_dormant_codes', set())
            if is_dormant:
                self.lbl_tdx_status.setText(f"🟡 TDX: 暂无成交 (30s静默)")
            else:
                self.lbl_tdx_status.setText(f"🟢 TDX: {h[1]}:{h[2]} ({self.tdx_fetcher.latency_ms:.0f}ms)")
        else:
            self.lbl_tdx_status.setText("🔴 TDX: 未连接")

    def on_realtime_df_update(self, df: Optional[pd.DataFrame]):
        """接收来自 ATS 主窗口或独立 IPC 数据流的实时行情推送"""
        if df is not None and isinstance(df, pd.DataFrame) and not df.empty:
            self._latest_df = df
            self._latest_intraday_code = None
            if self.selected_data_source == "ATS_IPC":
                self._load_mock_or_live_data()

    def _populate_strategy_combo(self):
        self.combo_strategy.blockSignals(True)
        self.combo_strategy.clear()

        from ats.intraday_strategy_engine import is_valid_stock_code
        for st in self.engine.strategies:
            st_id = st.get("id", "")
            st_name = st.get("name", st_id)
            target_codes = st.get("target_codes", [])
            # 过滤垃圾无效占位策略
            if any(p in st_id for p in ("000000", "000123")) or any(p in st_name for p in ("000000", "000123", "标的_000000", "标的_000123")):
                continue
            if target_codes and not any(is_valid_stock_code(str(c)) for c in target_codes):
                continue
            self.combo_strategy.addItem(f"📋 {st_name}", st_id)

        target_id = self.selected_strategy_id
        if not target_id and self.engine.strategies:
            # 优先匹配当前标的归属的策略，若无则默认第一套
            auto_st = self.engine.auto_select_strategy(0.0, code=self.code)
            target_id = auto_st.get("id") if auto_st else self.engine.strategies[0].get("id")
            self.selected_strategy_id = target_id

        for idx in range(self.combo_strategy.count()):
            if self.combo_strategy.itemData(idx) == target_id:
                self.combo_strategy.setCurrentIndex(idx)
                break
        self.combo_strategy.blockSignals(False)

    def switch_to_code(self, code: str, name: Optional[str] = None):
        """外部（如主窗口）动态切换当前监控标的"""
        from ats.intraday_strategy_engine import is_valid_stock_code
        c_clean = "".join(filter(str.isdigit, str(code))).zfill(6) if code else ""
        if not c_clean or not is_valid_stock_code(c_clean):
            return
        self.code = c_clean
        if not hasattr(self, '_known_codes'):
            self._known_codes = []
        if self.code not in self._known_codes:
            self._known_codes.append(self.code)

        # 切换标的时重置该标的的 TDX 静默保护状态
        if self.tdx_fetcher:
            self.tdx_fetcher.reset_code_dormancy(self.code)

        if isinstance(name, bool) or not name or name == "未知" or name == c_clean:
            parent = self.parent()
            if parent and hasattr(parent, 'get_stock_name'):
                self.name = parent.get_stock_name(self.code)
            else:
                self.name = resolve_stock_name(self.code)
        else:
            self.name = name

        self.setWindowTitle(f"⚡ 【{self.code} {self.name}】分时阶梯交易与时序评估系统")
        if hasattr(self, 'title_lbl'):
            self.title_lbl.setText(f"📈 【{self.code} {self.name}】分时阶梯交易与时序评估工作台")

        # 自动匹配新标的对应的策略并更新策略下拉框
        auto_st = self.engine.auto_select_strategy(0.0, code=self.code)
        if auto_st:
            self.selected_strategy_id = auto_st.get("id")
            self._populate_strategy_combo()

        # 刷新并同步标的下拉框
        self._populate_code_combo()
        self._sync_eval_spins_for_current_stock()
        if hasattr(self, 'tab_widget') and self.tab_widget.count() > 2:
            self.tab_widget.setTabText(2, f"📋 【{self.name}】专属盯盘模板 & 综合评分汇总")
        self._load_mock_or_live_data()

    def _populate_code_combo(self):
        self.combo_code.blockSignals(True)
        self.combo_code.clear()

        from ats.intraday_strategy_engine import is_valid_stock_code
        strat_codes = []
        if self.code and is_valid_stock_code(self.code) and self.code not in strat_codes:
            strat_codes.append(self.code)
        for kc in getattr(self, '_known_codes', []):
            if kc and is_valid_stock_code(kc) and kc not in strat_codes:
                strat_codes.append(kc)

        # 获取当前选定策略所绑定的目标标的代码
        curr_strat = self.engine.get_strategy_by_id(self.selected_strategy_id) if self.selected_strategy_id else None
        if curr_strat and curr_strat.get("target_codes"):
            for tc in curr_strat.get("target_codes", []):
                c_clean = "".join(filter(str.isdigit, str(tc))).zfill(6)
                if c_clean and is_valid_stock_code(c_clean) and c_clean not in strat_codes:
                    strat_codes.append(c_clean)

        for c in self.engine.get_all_target_codes():
            if c and is_valid_stock_code(c) and c not in strat_codes:
                strat_codes.append(c)

        if not strat_codes:
            strat_codes = ["688826"]

        for c in strat_codes:
            c_name = resolve_stock_name(c)
            parent = self.parent()
            if parent and hasattr(parent, 'get_stock_name'):
                p_name = parent.get_stock_name(c)
                if p_name and p_name != "未知" and p_name != c:
                    c_name = p_name
            self.combo_code.addItem(f"{c} {c_name}", c)

        for idx in range(self.combo_code.count()):
            if self.combo_code.itemData(idx) == self.code:
                self.combo_code.setCurrentIndex(idx)
                break
        self.combo_code.blockSignals(False)

    def _sync_eval_spins_for_current_stock(self):
        """根据当前标的的策略规格（stock_spec / price_ladder）自动重置顶部预估价格与换手率，并清空旧节点的校准缓存"""
        if not hasattr(self, 'spin_eval_open') or not hasattr(self, 'spin_eval_price'):
            return

        spec = self.engine.get_stock_ladder_spec(self.code)
        is_first_day = self.engine.is_stock_first_listing_day(self.code)
        issue_p = float(spec.get("issue_price", 0.0) or 0.0)
        price_ladder = spec.get("price_ladder", [])

        if is_first_day and issue_p > 0:
            # 默认开盘估价取 +200% 强势基准（如果有价格阶梯则取第2档价格，否则 issue_p * 3.0）
            suggested_open = round(issue_p * 3.0, 2)
            if len(price_ladder) >= 2 and "price" in price_ladder[1]:
                suggested_open = float(price_ladder[1]["price"])
            elif len(price_ladder) >= 1 and "price" in price_ladder[0]:
                suggested_open = float(price_ladder[0]["price"])

            # 默认现价估价取开盘价 * 1.10（较开盘冲高 10%）
            suggested_price = round(suggested_open * 1.10, 2)
            suggested_turnover = 62.5
        else:
            # 常规非首日股票：基准价为昨收价/现价，开盘取基准*1.02，现价取基准*1.05
            ref_base = issue_p if issue_p > 0 else 10.0
            suggested_open = round(ref_base * 1.02, 2)
            suggested_price = round(ref_base * 1.05, 2)
            suggested_turnover = 5.0

        # 仅当手动估价勾选开启时才写入 custom_params；在实盘 TDX 直连模式下绝对不注入污染数据！
        if hasattr(self, 'chk_manual_eval') and self.chk_manual_eval.isChecked():
            self.engine.set_node_custom_param(self.code, "node_1_auction", suggested_open)
            self.engine.set_node_custom_param(self.code, "node_2_first_wave", suggested_price)
            self.engine.set_node_custom_param(self.code, "node_3_turnover", suggested_turnover)
        else:
            # 清理历史可能残留的手动覆盖参数
            state = self.engine._get_stock_state(self.code, 0.0)
            custom_p = state.get("node_custom_params", {})
            custom_p.pop("node_1_auction", None)
            custom_p.pop("node_2_first_wave", None)
            custom_p.pop("node_3_turnover", None)

        self.spin_eval_open.blockSignals(True)
        self.spin_eval_price.blockSignals(True)
        self.spin_eval_turnover.blockSignals(True)
        self.spin_eval_open.setValue(suggested_open)
        self.spin_eval_price.setValue(suggested_price)
        self.spin_eval_turnover.setValue(suggested_turnover)
        self.spin_eval_open.blockSignals(False)
        self.spin_eval_price.blockSignals(False)
        self.spin_eval_turnover.blockSignals(False)

    def _on_combo_strategy_changed(self, index: int):
        selected_strat_id = self.combo_strategy.itemData(index)
        self.selected_strategy_id = selected_strat_id
        strategy = self.engine.get_strategy_by_id(selected_strat_id)
        if strategy:
            t_codes = [str(c).zfill(6) for c in strategy.get("target_codes", []) if str(c).strip() not in ("", "000000", "0")]
            # 只有当策略具有专属 target_codes 且当前 code 不在该专属列表中时，才切换为专属代码
            if t_codes and self.code not in t_codes:
                self.code = t_codes[0]
                if not hasattr(self, '_known_codes'):
                    self._known_codes = []
                if self.code not in self._known_codes:
                    self._known_codes.append(self.code)
                self.name = resolve_stock_name(self.code)

            # 刷新并同步标的下拉框
            self._populate_code_combo()

            # 动态重置估价输入框为当前标的基准价格，并联动刷新 Tab2 / Tab3
            self._sync_eval_spins_for_current_stock()
            if hasattr(self, 'sim_panel'):
                self.sim_panel.set_stock_code(self.code)
            if hasattr(self, 'pinzhun_monitor_panel'):
                self.pinzhun_monitor_panel.set_stock_code(self.code)

            if hasattr(self, 'tab_widget') and self.tab_widget.count() > 2:
                self.tab_widget.setTabText(2, f"📋 【{self.name}】专属盯盘模板 & 综合评分汇总")

        self._load_mock_or_live_data()

    def _on_combo_code_changed(self, index: int):
        selected_code = self.combo_code.itemData(index)
        if selected_code and selected_code != self.code:
            self.code = str(selected_code).zfill(6)
            if not hasattr(self, '_known_codes'):
                self._known_codes = []
            if self.code not in self._known_codes:
                self._known_codes.append(self.code)

            # 切换标的时重置该标的的 TDX 静默保护状态
            if self.tdx_fetcher:
                self.tdx_fetcher.reset_code_dormancy(self.code)

            parent = self.parent()
            if parent and hasattr(parent, 'get_stock_name'):
                self.name = parent.get_stock_name(self.code)
            else:
                self.name = resolve_stock_name(self.code)

            if hasattr(self, 'title_lbl'):
                self.title_lbl.setText(f"📈 【{self.code} {self.name}】分时阶梯交易与时序评估工作台")
            self.setWindowTitle(f"⚡ 【{self.code} {self.name}】分时阶梯交易与时序评估系统")

            # 自动联动切换到该标的对应的策略
            auto_st = self.engine.auto_select_strategy(0.0, code=self.code)
            if auto_st:
                self.selected_strategy_id = auto_st.get("id")
                self.combo_strategy.blockSignals(True)
                for idx in range(self.combo_strategy.count()):
                    if self.combo_strategy.itemData(idx) == self.selected_strategy_id:
                        self.combo_strategy.setCurrentIndex(idx)
                        break
                self.combo_strategy.blockSignals(False)

            # 动态重置估价输入框为当前标的基准价格，并联动刷新 Tab2 / Tab3
            self._sync_eval_spins_for_current_stock()
            if hasattr(self, 'sim_panel'):
                self.sim_panel.set_stock_code(self.code)
            if hasattr(self, 'pinzhun_monitor_panel'):
                self.pinzhun_monitor_panel.set_stock_code(self.code)

            if hasattr(self, 'tab_widget') and self.tab_widget.count() > 2:
                self.tab_widget.setTabText(2, f"📋 【{self.name}】专属盯盘模板 & 综合评分汇总")

            self._load_mock_or_live_data()

    def _on_simulation_tick_emitted(self, tick_data: Dict[str, Any]):
        """处理模拟回放发出的 Tick 数据，联动刷新 Tab 1 和 Tab 3"""
        p = float(tick_data.get("trade", tick_data.get("close", 0.0)))
        open_p = float(tick_data.get("open", p))
        h_p = float(tick_data.get("high", p))
        l_p = float(tick_data.get("low", p))
        vwap_p = float(tick_data.get("vwap", p))
        to_rate = float(tick_data.get("turnover", 0.0))
        amt = float(tick_data.get("amount", 0.0))
        b1_p = float(tick_data.get("buy", p))
        t_str = tick_data.get("time", "09:30")

        self.open_price = open_p
        strategy = self.engine.auto_select_strategy(open_p, code=self.code)

        # 评估阶梯交易信号
        tick_row = {"trade": p, "close": p}
        self.engine.evaluate_tick(
            code=self.code,
            tick_row=tick_row,
            open_price=open_p,
            current_time_str=t_str,
            bid1_price=b1_p
        )

        # 刷新 Tab 1
        self.integrated_panel.update_data(
            code=self.code,
            open_price=open_p,
            price=p,
            high_price=h_p,
            low_price=l_p,
            vwap=vwap_p,
            turnover_rate=to_rate,
            amount=amt,
            bid1_price=b1_p,
            current_time_str=t_str,
            strategy=strategy,
            is_unlisted=False
        )

        # 刷新 Tab 3
        self.pinzhun_monitor_panel.update_monitor_data(
            code=self.code,
            open_price=open_p,
            price=p,
            high_price=h_p,
            low_price=l_p,
            vwap=vwap_p,
            turnover_rate=to_rate,
            amount=amt,
            current_time_str=t_str
        )

    def _on_eval_all_codes(self):
        """打开或刷新【⚡ 全量 Code 分时阶梯策略自动检测评估】持久化滚动对话框"""
        if not hasattr(self, '_all_codes_eval_dialog') or self._all_codes_eval_dialog is None:
            self._all_codes_eval_dialog = AllCodesStrategyEvalDialog(self)
        self._all_codes_eval_dialog.show()
        self._all_codes_eval_dialog.raise_()
        self._all_codes_eval_dialog.activateWindow()
        self._all_codes_eval_dialog.run_evaluation()

    def keyPressEvent(self, event):
        """⚡ 窗口级快捷键：按下 T 键切换置顶，按下 R 键触发自适应策略测算"""
        key = event.key()
        modifiers = event.modifiers()
        if key == Qt.Key.Key_T and not (modifiers & (Qt.KeyboardModifier.ControlModifier | Qt.KeyboardModifier.AltModifier)):
            from ats.ui.styles import is_editing_text
            if not is_editing_text(self):
                self._toggle_stay_on_top()
                event.accept()
                return
        elif key == Qt.Key.Key_R:
            # 优先调用 Tab1 中的 SBC 画布测算
            if hasattr(self, 'tab1_sbc_canvas') and self.tab1_sbc_canvas:
                self.tab1_sbc_canvas.code = self.code
                self.tab1_sbc_canvas.run_adaptive_strategy_eval()
                event.accept()
                return
        super().keyPressEvent(event)

    def _get_stock_realtime_data_for_code(self, code_str: str) -> Tuple[float, float, float, float, float, float, float, float, str, bool, float]:
        """全自动从 TDX 秒级直连、手动估价输入、self._latest_df 或行情快照解析全量字段 (线程安全兼容包装)"""
        c_clean = str(code_str).zfill(6)
        from PyQt6.QtCore import QThread
        is_main_thread = (QThread.currentThread() == QApplication.instance().thread())

        manual_params = None
        if is_main_thread and hasattr(self, "chk_manual_eval") and self.chk_manual_eval.isChecked() and getattr(self, "selected_data_source", "") == "MANUAL_EVAL":
            manual_params = {
                "open": self.spin_eval_open.value(),
                "price": self.spin_eval_price.value(),
                "turnover": self.spin_eval_turnover.value()
            }

        res = fetch_stock_realtime_data_headless(
            c_clean,
            engine=self.engine,
            tdx_fetcher=self.tdx_fetcher,
            data_source=getattr(self, "selected_data_source", "TDX_REALTIME"),
            manual_params=manual_params,
            latest_df=self._latest_df if getattr(self, "_latest_intraday_code", None) in (None, c_clean) else None
        )

        # 仅在主线程且为当前查看代码时，安全同步界面估价控件
        if is_main_thread and c_clean == getattr(self, "code", "") and res[0] > 0 and res[1] > 0:
            open_p, trade_p, _, _, _, to_r, _, _, _, is_unlisted, _ = res
            self._apply_realtime_data_to_spins(open_p, trade_p, to_r, is_unlisted)

        return res

    def _get_stock_realtime_data(self):
        return self._get_stock_realtime_data_for_code(self.code)

    def _apply_realtime_data_to_spins(self, open_price: float, trade_price: float, to_rate: float, is_unlisted: bool):
        """【主线程专属】安全同步估价 SpinBox 与状态 Badge"""
        is_manual = hasattr(self, "chk_manual_eval") and self.chk_manual_eval.isChecked()
        if is_unlisted:
            if hasattr(self, 'lbl_tdx_status'):
                self.lbl_tdx_status.setText("💡 待上市新股 (估价模型)")
                self.lbl_tdx_status.show()
            if hasattr(self, 'spin_eval_open') and not is_manual:
                self.spin_eval_open.blockSignals(True)
                self.spin_eval_price.blockSignals(True)
                self.spin_eval_turnover.blockSignals(True)
                self.spin_eval_open.setValue(open_price)
                self.spin_eval_price.setValue(round(open_price * 1.10, 2))
                self.spin_eval_turnover.setValue(60.0)
                self.spin_eval_open.blockSignals(False)
                self.spin_eval_price.blockSignals(False)
                self.spin_eval_turnover.blockSignals(False)
        else:
            if getattr(self, "selected_data_source", "TDX_REALTIME") == "TDX_REALTIME":
                self._update_tdx_status_badge()
                if hasattr(self, 'spin_eval_open') and not is_manual:
                    self.spin_eval_open.blockSignals(True)
                    self.spin_eval_price.blockSignals(True)
                    self.spin_eval_turnover.blockSignals(True)
                    self.spin_eval_open.setValue(open_price)
                    self.spin_eval_price.setValue(trade_price)
                    self.spin_eval_turnover.setValue(to_rate)
                    self.spin_eval_open.blockSignals(False)
                    self.spin_eval_price.blockSignals(False)
                    self.spin_eval_turnover.blockSignals(False)

    def _on_open_editor(self):
        dlg = IntradayStrategyEditDialog(parent=self, initial_strategy_id=self.selected_strategy_id, current_code=self.code)
        if dlg.exec() == QDialog.DialogCode.Accepted:
            self.engine.load_config()
            self._populate_strategy_combo()
            self._populate_code_combo()
            self._load_mock_or_live_data()

    def request_refresh_data(self, hydrate_intraday: bool = False):
        """
        【⚡ 统一异步非阻塞取数通道 (P0 彻底终结 UI 卡顿与网络假死)】
        首开、换代码、换数据源、IPC 刷新与 3 秒定时轮询统一汇聚于此。
        主线程前置捕获入参，后台守护线程只做纯数据 I/O，通过 pyqtSignal 回到主线程装载。
        """
        if getattr(self, "_is_closing", False):
            return

        self._request_version = getattr(self, "_request_version", 0) + 1
        req_version = self._request_version
        if getattr(self, "_is_tick_fetching", False):
            # 仅保留最新刷新需求；分时补全需求在合并时不能丢失。
            self._pending_refresh = bool(hydrate_intraday or getattr(self, "_pending_refresh", False)
                                         or getattr(self, "_active_hydrate_intraday", False))
            return
        self._is_tick_fetching = True
        self._active_request_version = req_version
        self._active_hydrate_intraday = hydrate_intraday
        cur_code = self.code
        cur_strat_id = self.selected_strategy_id
        cur_source = getattr(self, "selected_data_source", "TDX_REALTIME")

        # 主线程安全提取手动参数与环境引用
        manual_params = None
        if hasattr(self, "chk_manual_eval") and self.chk_manual_eval.isChecked() and cur_source == "MANUAL_EVAL":
            manual_params = {
                "open": self.spin_eval_open.value(),
                "price": self.spin_eval_price.value(),
                "turnover": self.spin_eval_turnover.value()
            }
        engine = self.engine
        tdx_fetcher = self.tdx_fetcher
        latest_df = self._latest_df if getattr(self, "_latest_intraday_code", None) in (None, cur_code) else None

        def _bg_worker():
            data_tuple = None
            df_intraday = None
            try:
                data_tuple = fetch_stock_realtime_data_headless(
                    cur_code,
                    engine=engine,
                    tdx_fetcher=tdx_fetcher,
                    data_source=cur_source,
                    manual_params=manual_params,
                    latest_df=latest_df
                )
                if cur_source == "TDX_REALTIME" and hydrate_intraday and tdx_fetcher:
                    try:
                        df_intraday = tdx_fetcher.fetch_intraday_bars(cur_code)
                    except Exception as e_hyd:
                        logger.debug(f"异步加载 TDX 分时反演流异常: {e_hyd}")
                if cur_source == "TDX_REALTIME" and tdx_fetcher and data_tuple and data_tuple[1] > 0 and not data_tuple[9]:
                    try:
                        tdx_fetcher.get_yesterday_ohlc(cur_code)
                    except Exception as exc:
                        logger.debug(f"异步预取昨日 OHLC 异常: {exc}")
            except Exception as e:
                logger.debug(f"[PinzhunWorkbench] 异步取数异常: {e}")
            finally:
                # 无论成功或失败，通过信号槽安全投递回主线程
                try:
                    self._tick_data_ready.emit(data_tuple, df_intraday, cur_code, cur_strat_id or "", req_version)
                except Exception:
                    pass

        try:
            threading.Thread(target=_bg_worker, daemon=True, name=f"PinzhunFetchWorker_{cur_code}").start()
        except Exception as exc:
            logger.debug(f"[PinzhunWorkbench] 取数线程启动失败: {exc}")
            self._on_tick_data_received(None, None, cur_code, cur_strat_id or "", req_version)

    def _on_tick_data_received(self, data_tuple, df_intraday, req_code, req_strat_id, req_version):
        """主线程安全接收并装载异步取数结果"""
        try:
            # 守卫：丢弃过时版本、窗口已关闭或标的已切换的结果
            if getattr(self, "_is_closing", False):
                return
            if req_version != getattr(self, "_request_version", 0):
                return
            if req_code != getattr(self, "code", ""):
                return
            if data_tuple is None:
                return

            open_price, trade_price, high_price, low_price, vwap_price, to_rate, amt_val, bid1_price, real_name, is_unlisted, last_close = data_tuple
            if not (math.isfinite(open_price) and open_price > 0 and math.isfinite(trade_price) and trade_price > 0):
                if hasattr(self, "lbl_tdx_status"):
                    self.lbl_tdx_status.setText("⚠️ 暂无有效行情，等待刷新")
                return
            self.name = real_name
            self.open_price = open_price

            # 装载分时反演流
            if df_intraday is not None and not df_intraday.empty:
                self._latest_df = df_intraday
                self._latest_intraday_code = req_code
                try:
                    self.engine.hydrate_from_intraday_df(self.code, df_intraday, open_price=self.open_price)
                except Exception as e_hyd:
                    logger.debug(f"hydrate_from_intraday_df 异常: {e_hyd}")

            now_str = datetime.now().strftime("%H:%M:%S")
            strategy = None
            if req_strat_id:
                strategy = self.engine.get_strategy_by_id(req_strat_id)
            if not strategy:
                strategy = self.engine.auto_select_strategy(self.open_price, code=self.code)

            tick_row = {"trade": trade_price, "close": trade_price}
            self.engine.evaluate_tick(
                code=self.code,
                tick_row=tick_row,
                open_price=self.open_price,
                current_time_str=now_str,
                bid1_price=bid1_price if bid1_price > 0 else trade_price
            )

            # 刷新 Tab 1
            self.integrated_panel.update_data(
                code=self.code,
                open_price=self.open_price,
                price=trade_price,
                high_price=high_price,
                low_price=low_price,
                vwap=vwap_price,
                turnover_rate=to_rate,
                amount=amt_val,
                bid1_price=bid1_price,
                current_time_str=now_str,
                strategy=strategy,
                is_unlisted=is_unlisted,
                last_close=last_close
            )

            # 刷新 Tab 3
            self.pinzhun_monitor_panel.update_monitor_data(
                code=self.code,
                open_price=self.open_price,
                price=trade_price,
                high_price=high_price,
                low_price=low_price,
                vwap=vwap_price,
                turnover_rate=to_rate,
                amount=amt_val,
                current_time_str=now_str,
                last_close=last_close
            )

            # 主线程安全更新估价框与状态 Badge
            self._apply_realtime_data_to_spins(open_price, trade_price, to_rate, is_unlisted)

        except Exception as exc:
            logger.debug(f"[PinzhunWorkbench] 装载行情异常: {exc}")
        finally:
            # 只有该在途任务的完成回调可以释放守卫，过期回包不能影响新任务。
            if req_version == getattr(self, "_active_request_version", None):
                self._active_request_version = None
                self._is_tick_fetching = False
                pending = self._pending_refresh
                self._pending_refresh = None
                if pending is not None and not getattr(self, "_is_closing", False):
                    self.request_refresh_data(hydrate_intraday=pending)

    def _load_mock_or_live_data(self):
        """【统一异步通道】加载或刷新数据：全量收敛为非阻塞异步，UI 绝对 0 冻结"""
        self.request_refresh_data(hydrate_intraday=True)

    def _on_tick_update(self):
        # 若正在进行模拟回放，则不被真实时钟覆盖
        if hasattr(self, 'sim_panel') and self.sim_panel.replay_timer.isActive():
            return
        if getattr(self, "_is_tick_fetching", False):
            return

        # 保留手动估价；其他模式休市时停止 TDX/IPC 自动轮询，避免旧行情反复评分
        manual_mode = (
            getattr(self, "selected_data_source", "") == "MANUAL_EVAL"
            and hasattr(self, "chk_manual_eval")
            and self.chk_manual_eval.isChecked()
        )
        if not manual_mode:
            try:
                from ats.tdx_realtime_fetcher import is_trading_time
                is_trading, _ = is_trading_time()
            except Exception:
                is_trading = False
            if not is_trading:
                try:
                    from power_mode_bridge import adaptive_interval_ms as _pmb_ms
                    _off_ms = int(_pmb_ms(3000, 60000, 180000))
                except Exception:
                    _off_ms = 60000
                if hasattr(self, "timer") and self.timer.interval() != _off_ms:
                    self.timer.setInterval(_off_ms)
                return
            if hasattr(self, "timer") and self.timer.interval() != 3000:
                self.timer.setInterval(3000)
        elif hasattr(self, "timer") and self.timer.interval() != 3000:
            self.timer.setInterval(3000)

        self.request_refresh_data(hydrate_intraday=False)

    def showEvent(self, event):
        super().showEvent(event)
        if getattr(self, "_is_closing", False):
            self._is_closing = False
            if hasattr(self, "timer"):
                self.timer.start()
            self.request_refresh_data(hydrate_intraday=True)

    def closeEvent(self, event):
        """隐藏持久工作台，作废旧请求；再次显示时恢复定时器与数据刷新。"""
        self._is_closing = True
        self._request_version += 1
        self._pending_refresh = None
        try:
            if hasattr(self, 'timer') and self.timer.isActive():
                self.timer.stop()
            if hasattr(self, 'sim_panel') and hasattr(self.sim_panel, 'replay_timer') and self.sim_panel.replay_timer.isActive():
                self.sim_panel.replay_timer.stop()
            # 🛡️ 绝不随意 disconnect 全局共享单例 fetcher，避免阻塞连接锁或影响其他看盘窗口
            if hasattr(self, 'engine') and self.engine:
                self.engine.save_intraday_cache(force=False)
        except Exception as e:
            logger.debug(f"closeEvent cleanup: {e}")
        event.accept()


# 向后兼容别名
IntradayStrategyDialog = PinzhunLadderStandaloneWindow


class AllCodesStrategyEvalDialog(QDialog):
    """
    全量 Code 分时阶梯策略自动检测评估报告窗口
    1. 采用科技暗夜风格，支持全屏与任意拉伸，并持久化保存窗口几何尺寸 (QSettings + config/intraday_ui_layout.json)
    2. 支持 【全内容表格模式】 与 【流式卡片模式】 双视图无缝切换
    3. 全内容表格包含 14 列：序号、代码、名称、⭐综合评分、形态分类、所属策略、现价、涨跌幅、开盘价、VWAP、换手率、成交额、实操指引与触发卖点、操作
    4. 评分列及行情列全部采用数值比较器 (NumericTableWidgetItem)，支持用户直接点击表头按分数/涨跌幅自由升降序排序
    5. 顶栏提供快速排序选择下拉框（综合评分高到低、涨跌幅、换手率、成交额等），卡片流与表格全自动响应排序
    6. 实时关键词过滤（代码/名称/策略/形态/动作）
    7. 支持双击行或点击【🎯 查看此标的】直接穿透切换主工作台当前标的
    """
    _eval_finished = pyqtSignal(list, str, str)  # (cards_data, res_summary, now_time_str)

    TABLE_HEADERS = [
        "#", "代码", "名称", "⭐ 综合评分", "形态分类", "所属策略",
        "现价(元)", "涨跌幅", "开盘基准", "VWAP", "换手率", "成交额",
        "实操指引 & 触发信号", "操作"
    ]

    def __init__(self, parent_workbench: 'PinzhunLadderStandaloneWindow'):
        super().__init__(parent_workbench)
        self.workbench = parent_workbench
        self.engine = parent_workbench.engine
        self.cards_data = []  # 存储所有评估结果数据字典
        self.card_widgets = []  # 存储渲染的卡片控件 (item_data, widget)
        self.full_report_text = ""
        self.current_sort_key = "score_desc"  # 默认按综合评分降序
        self.current_view_mode = "table"  # 默认全内容表格视图
        self._is_evaluating = False
        self._eval_finished.connect(self._on_eval_finished, Qt.ConnectionType.QueuedConnection)
        
        # 联动与防抖状态
        self._pending_linkage_row = -1
        self._last_linked_code = None
        self._last_linked_time = 0
        self._linkage_timer = QTimer(self)
        self._linkage_timer.setSingleShot(True)
        self._linkage_timer.setInterval(60)  # 60ms 平滑防抖 (防键盘快速连按风暴)
        self._linkage_timer.timeout.connect(self._fire_linkage_debounced)
        self.selected_card_index = -1

        self.setWindowTitle("⚡ 全量 Code 分时阶梯策略自动检测评估报告")
        self.setWindowFlags(
            Qt.WindowType.Window |
            Qt.WindowType.WindowMinMaxButtonsHint |
            Qt.WindowType.WindowCloseButtonHint
        )
        self.setSizeGripEnabled(True)
        self.setStyleSheet("""
            QDialog {
                background-color: #0b0f19;
                color: #e2e8f0;
                font-family: 'Segoe UI', 'Microsoft YaHei', sans-serif;
            }
            QToolTip {
                background-color: #14141f;
                color: #f1f5f9;
                border: 1px solid #38bdf8;
                border-radius: 4px;
                padding: 6px 10px;
                font-family: "Microsoft YaHei", "Segoe UI", sans-serif;
                font-size: 9pt;
                font-weight: normal;
            }
            QScrollArea {
                border: 1px solid #1e293b;
                background-color: #0b0f19;
                border-radius: 8px;
            }
            QScrollBar:vertical {
                border: none;
                background: #0f172a;
                width: 10px;
                border-radius: 5px;
            }
            QScrollBar::handle:vertical {
                background: #334155;
                min-height: 25px;
                border-radius: 5px;
            }
            QScrollBar::handle:vertical:hover {
                background: #0284c7;
            }
            QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical {
                height: 0px;
            }
            QLineEdit {
                background-color: #1e293b;
                border: 1px solid #334155;
                border-radius: 6px;
                padding: 6px 12px;
                color: #f8fafc;
                font-size: 12px;
            }
            QLineEdit:focus {
                border: 1px solid #38bdf8;
                background-color: #0f172a;
            }
            QComboBox {
                background-color: #1e293b;
                border: 1px solid #334155;
                border-radius: 6px;
                padding: 4px 10px;
                color: #38bdf8;
                font-size: 12px;
                font-weight: bold;
            }
            QComboBox:hover {
                border: 1px solid #38bdf8;
            }
            QComboBox QAbstractItemView {
                background-color: #0f172a;
                border: 1px solid #334155;
                selection-background-color: #0284c7;
                color: #f8fafc;
                font-size: 12px;
            }
            QPushButton {
                background-color: #1e293b;
                border: 1px solid #334155;
                border-radius: 6px;
                padding: 6px 12px;
                color: #e2e8f0;
                font-size: 12px;
                font-weight: bold;
            }
            QPushButton:hover {
                background-color: #334155;
                border: 1px solid #38bdf8;
                color: #38bdf8;
            }
            QPushButton:pressed {
                background-color: #0f172a;
            }
            QPushButton#PrimaryBtn {
                background: qlineargradient(x1:0, y1:0, x2:1, y2:0, stop:0 #0284c7, stop:1 #0369a1);
                border: 1px solid #38bdf8;
                color: #ffffff;
            }
            QPushButton#PrimaryBtn:hover {
                background: qlineargradient(x1:0, y1:0, x2:1, y2:0, stop:0 #0ea5e9, stop:1 #0284c7);
            }
            QPushButton#ActiveViewBtn {
                background-color: #0369a1;
                border: 1px solid #38bdf8;
                color: #ffffff;
            }
            QFrame#StockCard {
                background-color: #0f172a;
                border: 1px solid #1e293b;
                border-radius: 8px;
            }
            QFrame#StockCard:hover {
                border: 1px solid #38bdf8;
                background-color: #131d33;
            }
            QTableWidget {
                background-color: #0f172a;
                gridline-color: #1e293b;
                color: #e2e8f0;
                font-size: 12px;
                border: 1px solid #1e293b;
                border-radius: 6px;
                selection-background-color: #1e3a8a;
                selection-color: #ffffff;
            }
            QHeaderView::section {
                background-color: #1e293b;
                color: #38bdf8;
                font-weight: bold;
                font-size: 12px;
                padding: 6px 4px;
                border: 1px solid #0f172a;
            }
            QHeaderView::section:hover {
                background-color: #334155;
                color: #ffd700;
            }
        """)

        self._init_ui()
        self._restore_geometry()
        bind_top_shortcut(self, self._toggle_stay_on_top)

    def _init_ui(self):
        main_layout = QVBoxLayout(self)
        main_layout.setContentsMargins(12, 12, 12, 12)
        main_layout.setSpacing(10)

        # 1. 顶栏 Toolbar
        top_bar = QFrame()
        top_bar.setStyleSheet("background-color: #0f172a; border: 1px solid #1e293b; border-radius: 8px;")
        top_layout = QHBoxLayout(top_bar)
        top_layout.setContentsMargins(10, 8, 10, 8)
        top_layout.setSpacing(8)

        self.lbl_title = QLabel("⚡ 全量策略评估")
        self.lbl_title.setStyleSheet("font-size: 14px; font-weight: bold; color: #38bdf8;")
        top_layout.addWidget(self.lbl_title)

        self.lbl_meta = QLabel("📊 加载中...")
        self.lbl_meta.setStyleSheet("font-size: 12px; color: #94a3b8;")
        top_layout.addWidget(self.lbl_meta)

        top_layout.addSpacing(6)

        # 视图切换按钮组
        lbl_v = QLabel("视图:")
        lbl_v.setStyleSheet("font-size: 12px; color: #94a3b8;")
        top_layout.addWidget(lbl_v)

        self.btn_view_table = QPushButton("📊 全内容表格")
        self.btn_view_table.setObjectName("ActiveViewBtn")
        self.btn_view_table.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_view_table.clicked.connect(lambda: self._switch_view_mode("table"))
        top_layout.addWidget(self.btn_view_table)

        self.btn_view_cards = QPushButton("🗂️ 流式卡片")
        self.btn_view_cards.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_view_cards.clicked.connect(lambda: self._switch_view_mode("cards"))
        top_layout.addWidget(self.btn_view_cards)

        top_layout.addSpacing(6)

        # 排序选择下拉框
        lbl_s = QLabel("排序:")
        lbl_s.setStyleSheet("font-size: 12px; color: #94a3b8;")
        top_layout.addWidget(lbl_s)

        self.combo_sort = QComboBox()
        self.combo_sort.addItem("⭐ 综合评分 ⬇️ (高到低)", "score_desc")
        self.combo_sort.addItem("⭐ 综合评分 ⬆️ (低到高)", "score_asc")
        self.combo_sort.addItem("📈 涨跌幅 ⬇️ (从强到弱)", "pct_desc")
        self.combo_sort.addItem("📉 涨跌幅 ⬆️ (从弱到强)", "pct_asc")
        self.combo_sort.addItem("🔄 换手率 ⬇️ (从大到小)", "turnover_desc")
        self.combo_sort.addItem("💰 成交额 ⬇️ (从大到小)", "amount_desc")
        self.combo_sort.addItem("🔢 标的代码 ⬆️ (默认)", "code_asc")
        self.combo_sort.currentIndexChanged.connect(self._on_sort_combo_changed)
        top_layout.addWidget(self.combo_sort)

        top_layout.addStretch()

        # 搜索过滤输入框
        self.search_edit = QLineEdit()
        self.search_edit.setPlaceholderText("🔍 快速过滤 (代码 / 名称 / 策略 / 形态 / 建议)...")
        self.search_edit.setFixedWidth(220)
        self.search_edit.textChanged.connect(self._on_search_text_changed)
        top_layout.addWidget(self.search_edit)

        # 重新评估按钮
        self.btn_refresh = QPushButton("🔄 重新评估")
        self.btn_refresh.setObjectName("PrimaryBtn")
        self.btn_refresh.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_refresh.clicked.connect(self.run_evaluation)
        top_layout.addWidget(self.btn_refresh)

        # 复制报告按钮
        self.btn_copy = QPushButton("📋 复制报告")
        self.btn_copy.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_copy.clicked.connect(self._copy_full_report)
        top_layout.addWidget(self.btn_copy)

        # 关闭按钮
        self.btn_close = QPushButton("关闭")
        self.btn_close.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_close.clicked.connect(self.close)
        top_layout.addWidget(self.btn_close)

        main_layout.addWidget(top_bar)

        # 2. 中间多视图堆栈容器 (QStackedWidget)
        self.stacked_widget = QStackedWidget()

        # Page 0: 全内容专业表格视图 (直接点击各列表头即可数值排序)
        self.table_all = QTableWidget()
        self.table_all.setColumnCount(len(self.TABLE_HEADERS))
        self.table_all.setHorizontalHeaderLabels(self.TABLE_HEADERS)
        self.table_all.setAlternatingRowColors(True)
        self.table_all.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        self.table_all.setSelectionBehavior(QTableWidget.SelectionBehavior.SelectRows)
        self.table_all.setSelectionMode(QTableWidget.SelectionMode.SingleSelection)
        self.table_all.setShowGrid(True)
        self.table_all.setSortingEnabled(True)

        h_header = self.table_all.horizontalHeader()
        h_header.setSectionResizeMode(0, QHeaderView.ResizeMode.ResizeToContents)
        h_header.setSectionResizeMode(1, QHeaderView.ResizeMode.ResizeToContents)
        h_header.setSectionResizeMode(2, QHeaderView.ResizeMode.ResizeToContents)
        h_header.setSectionResizeMode(3, QHeaderView.ResizeMode.Interactive)  # ⭐ 综合评分
        h_header.setSectionResizeMode(4, QHeaderView.ResizeMode.Interactive)
        h_header.setSectionResizeMode(5, QHeaderView.ResizeMode.Interactive)
        h_header.setSectionResizeMode(6, QHeaderView.ResizeMode.Interactive)
        h_header.setSectionResizeMode(7, QHeaderView.ResizeMode.Interactive)
        h_header.setSectionResizeMode(8, QHeaderView.ResizeMode.Interactive)
        h_header.setSectionResizeMode(9, QHeaderView.ResizeMode.Interactive)
        h_header.setSectionResizeMode(10, QHeaderView.ResizeMode.Interactive)
        h_header.setSectionResizeMode(11, QHeaderView.ResizeMode.Interactive)
        h_header.setSectionResizeMode(12, QHeaderView.ResizeMode.Stretch)     # 实操指引
        h_header.setSectionResizeMode(13, QHeaderView.ResizeMode.ResizeToContents)

        self.table_all.setColumnWidth(3, 110)  # ⭐ 综合评分
        self.table_all.setColumnWidth(4, 115)  # 形态分类
        self.table_all.setColumnWidth(5, 140)  # 所属策略
        self.table_all.setColumnWidth(6, 85)   # 现价
        self.table_all.setColumnWidth(7, 95)   # 涨跌幅
        self.table_all.setColumnWidth(8, 85)   # 开盘
        self.table_all.setColumnWidth(9, 85)   # VWAP
        self.table_all.setColumnWidth(10, 85)  # 换手率
        self.table_all.setColumnWidth(11, 95)  # 成交额

        bind_table_column_persistence(self.table_all, "all_codes_eval_table_cols")
        self.table_all.cellDoubleClicked.connect(self._on_table_cell_double_clicked)
        # 绑定点击与键盘上下键联动 TDX
        self.table_all.currentCellChanged.connect(self._on_table_current_cell_changed)
        self.table_all.itemClicked.connect(self._on_table_item_clicked)
        self.stacked_widget.addWidget(self.table_all)

        # Page 1: 流式卡片视图
        self.scroll_area = QScrollArea()
        self.scroll_area.setWidgetResizable(True)
        self.scroll_area.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.scroll_area.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)

        self.cards_container = QWidget()
        self.cards_container.setStyleSheet("background-color: transparent;")
        self.cards_layout = QVBoxLayout(self.cards_container)
        self.cards_layout.setContentsMargins(6, 6, 6, 6)
        self.cards_layout.setSpacing(10)

        self.scroll_area.setWidget(self.cards_container)
        self.stacked_widget.addWidget(self.scroll_area)

        main_layout.addWidget(self.stacked_widget, 1)

        # 3. 底部状态栏
        bottom_bar = QHBoxLayout()
        self.lbl_status = QLabel("💡 提示：支持鼠标点击或键盘 ↑ / ↓ 键实时联动通达信 (TDX)；点击【⭐ 综合评分】表头可一键排序！")
        self.lbl_status.setStyleSheet("font-size: 11px; color: #64748b;")
        bottom_bar.addWidget(self.lbl_status)
        bottom_bar.addStretch()

        self.lbl_card_count = QLabel("显示 0 / 0 只标的")
        self.lbl_card_count.setStyleSheet("font-size: 11px; color: #94a3b8; font-weight: bold;")
        bottom_bar.addWidget(self.lbl_card_count)

        main_layout.addLayout(bottom_bar)

    def _switch_view_mode(self, mode: str):
        """切换表格视图与卡片视图"""
        self.current_view_mode = mode
        if mode == "table":
            self.stacked_widget.setCurrentIndex(0)
            self.btn_view_table.setObjectName("ActiveViewBtn")
            self.btn_view_cards.setObjectName("")
            self.lbl_status.setText("💡 提示：表格各列支持直接点击表头按分数/涨幅精确数值排序；点击或按 ↑ / ↓ 键即时联动 TDX！")
        else:
            self.stacked_widget.setCurrentIndex(1)
            self.btn_view_table.setObjectName("")
            self.btn_view_cards.setObjectName("ActiveViewBtn")
            self.lbl_status.setText("💡 提示：流式卡片模式下点击卡片或按 ↑ / ↓ 键实时联动 TDX；点击【综合得分】快速切换排序！")

        self.btn_view_table.setStyle(self.btn_view_table.style())
        self.btn_view_cards.setStyle(self.btn_view_cards.style())
        self._apply_search_filter()

    def _on_sort_combo_changed(self, index: int):
        """响应排序下拉框切换"""
        sort_key = self.combo_sort.currentData()
        if sort_key:
            self.current_sort_key = sort_key
            self._apply_sort_and_render()

    def _restore_geometry(self):
        """恢复窗口尺寸与位置，并带屏幕边界安全保护"""
        try:
            settings = QSettings("pyQuant3", "AllCodesStrategyEvalDialog")
            saved_geom = settings.value("geometry")
            if saved_geom:
                self.restoreGeometry(saved_geom)
            else:
                self.resize(1000, 680)
                if self.workbench:
                    geo = self.workbench.geometry()
                    self.move(geo.center() - self.rect().center())
            
            saved_mode = settings.value("view_mode", "table")
            if saved_mode in ["table", "cards"]:
                self._switch_view_mode(saved_mode)
        except Exception as e:
            logger.debug(f"恢复 AllCodesStrategyEvalDialog 几何尺寸异常: {e}")
            self.resize(1000, 680)

    def _save_geometry(self):
        """持久化保存窗口尺寸与位置"""
        try:
            settings = QSettings("pyQuant3", "AllCodesStrategyEvalDialog")
            settings.setValue("geometry", self.saveGeometry())
            settings.setValue("view_mode", self.current_view_mode)
            save_ui_layout_state("all_codes_eval_dialog_size", f"{self.width()}x{self.height()}")
        except Exception as e:
            logger.debug(f"保存 AllCodesStrategyEvalDialog 几何尺寸异常: {e}")

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._save_geometry()

    def closeEvent(self, event):
        self._save_geometry()
        super().closeEvent(event)

    def run_evaluation(self):
        """执行全量标的实时策略评估并构建双视图数据 (后台工作线程安全异步化，UI 零冻结)"""
        if getattr(self, "_is_evaluating", False):
            return
        target_codes = self.engine.get_all_target_codes()
        # 过滤非法代码占位
        valid_codes = [c for c in target_codes if c and c not in ["000000", "000123"]]
        if not valid_codes:
            self.lbl_meta.setText("未配置有效的 target_codes 目标代码")
            return

        self._is_evaluating = True
        now_time_str = datetime.now().strftime("%H:%M:%S")
        self.lbl_meta.setText(f"⏳ 正在后台评估 {len(valid_codes)} 只标的... ({now_time_str})")

        engine = self.engine
        tdx_fetcher = getattr(self.workbench, "tdx_fetcher", None) if self.workbench else None
        source = getattr(self.workbench, "selected_data_source", "TDX_REALTIME")
        data_source = "ATS_IPC" if source == "ATS_IPC" else "TDX_REALTIME"
        latest_df = getattr(self.workbench, "_latest_df", None)
        if latest_df is None or latest_df.empty:
            parent = getattr(self.workbench, "parent_window", None)
            latest_df = getattr(parent, "current_df", None)
        latest_df = latest_df.copy(deep=True) if isinstance(latest_df, pd.DataFrame) else None

        def _bg_eval():
            collected_cards = []
            res_summary = f"=== ⚡ 全量 Code 分时阶梯策略自动检测评估报告 ({now_time_str}) ===\n\n"

            try:
                for c in valid_codes:
                    try:
                        st = engine.auto_select_strategy(0.0, code=c)
                        c_name = resolve_stock_name(c)

                        # 🛡️ 纯数据获取，绝对不碰任何 QWidget 控件 (彻底根除跨线程控件读写与工作台估价框被篡改)
                        data_tuple = fetch_stock_realtime_data_headless(
                            c,
                            engine=engine,
                            tdx_fetcher=tdx_fetcher,
                            data_source=data_source,
                            latest_df=latest_df,
                        )
                        open_p, trade_p, high_p, low_p, vwap_p, to_rate, amt_val, bid1_p, _, is_unlisted, last_close = data_tuple
                        if not (math.isfinite(open_p) and open_p > 0 and math.isfinite(trade_p) and trade_p > 0):
                            raise ValueError("暂无有效行情，跳过策略评分")

                        if not is_unlisted:
                            history_fetcher = tdx_fetcher or TDXRealtimeFetcher.get_instance()
                            try:
                                history_fetcher.fetch_kline_bars(c, category="day", count=10)
                                engine.invalidate_listing_metadata(c)
                            except Exception as exc:
                                logger.debug("上市元数据预取失败 %s: %s", c, exc)
                            history = history_fetcher.fetch_intraday_bars(c)
                            if history is None or history.empty:
                                raise ValueError("缺少历史分时，暂不锁定历史节点或生成策略信号")
                            if not engine.hydrate_from_intraday_df(c, history, open_price=open_p):
                                raise ValueError("历史分时无效，跳过策略评分")
                        tick_row = {"trade": trade_p, "close": trade_p}
                        sigs = engine.evaluate_tick(
                            code=c, tick_row=tick_row, open_price=open_p, current_time_str=now_time_str, bid1_price=bid1_p
                        )
                        eval_res = engine.evaluate_seven_nodes(
                            code=c, current_time_str=now_time_str, open_price=open_p, price=trade_p, high_price=high_p,
                            low_price=low_p, vwap=vwap_p, turnover_rate=to_rate, amount=amt_val
                        )

                        score_val = float(eval_res.get('total_weighted_score', 0.0))
                        # 涨跌幅计算（基于开盘或昨收）
                        ref_base = last_close if (last_close and last_close > 0) else open_p
                        pct_val = ((trade_p - ref_base) / ref_base * 100.0) if ref_base > 0 else 0.0

                        item_info = {
                            "code": c,
                            "name": c_name,
                            "strategy_name": st.get('name', '通用分时阶梯策略'),
                            "open_p": open_p,
                            "trade_p": trade_p,
                            "high_p": high_p,
                            "low_p": low_p,
                            "vwap_p": vwap_p,
                            "turnover_rate": to_rate,
                            "amt_val": amt_val,
                            "last_close": last_close,
                            "pct": pct_val,
                            "score": score_val,
                            "pattern": eval_res.get('pattern', '--'),
                            "action_text": eval_res.get('action_execution_text', ''),
                            "signals": sigs,
                            "is_unlisted": is_unlisted,
                            "is_error": False,
                            "error_msg": ""
                        }

                        # 拼接文本报告
                        if is_unlisted:
                            res_summary += f"📌 【{c} {c_name}】 -> 策略: {item_info['strategy_name']} [💡 待上市新股]\n"
                            res_summary += f"   发行价: {open_p:.2f}元 | 状态: 待上市挂牌 | 形态: 【待上市估价】 (模型得分: {score_val:.2f}分)\n"
                            res_summary += f"   实操指引: {item_info['action_text']}\n"
                            res_summary += "--------------------------------------------------\n"
                        else:
                            res_summary += f"📌 【{c} {c_name}】 -> 策略: {item_info['strategy_name']}\n"
                            res_summary += f"   开盘: {open_p:.2f}元 | 现价: {trade_p:.2f}元 ({pct_val:+.2f}%) | 综合得分: {score_val:.2f}分 ({item_info['pattern']})\n"
                            res_summary += f"   实操指引: {item_info['action_text']}\n"
                            for sig in sigs:
                                res_summary += f"   🔴 {sig.reason} (建议价: {getattr(sig, 'suggested_price', sig.price):.2f})\n"
                            res_summary += "--------------------------------------------------\n"

                    except Exception as e:
                        item_info = {
                            "code": c,
                            "name": resolve_stock_name(c),
                            "strategy_name": "未知",
                            "open_p": 0.0,
                            "trade_p": 0.0,
                            "high_p": 0.0,
                            "low_p": 0.0,
                            "vwap_p": 0.0,
                            "turnover_rate": 0.0,
                            "amt_val": 0.0,
                            "last_close": 0.0,
                            "pct": 0.0,
                            "score": 0.0,
                            "pattern": "异常",
                            "action_text": f"评估异常: {e}",
                            "signals": [],
                            "is_unlisted": False,
                            "is_error": True,
                            "error_msg": str(e)
                        }
                        res_summary += f"⚠️ 【{c}】 评估异常: {e}\n--------------------------------------------------\n"

                    collected_cards.append(item_info)
            finally:
                # 无论成功或捕获异常，通过 pyqtSignal 发射到主线程槽函数，确保释放 busy 状态
                try:
                    self._eval_finished.emit(collected_cards, res_summary, now_time_str)
                except Exception:
                    pass

        try:
            threading.Thread(target=_bg_eval, daemon=True, name="AllCodesEvalWorker").start()
        except Exception as exc:
            logger.debug(f"全量评估线程启动失败: {exc}")
            self._on_eval_finished([], f"评估启动失败: {exc}", now_time_str)

    def _on_eval_finished(self, collected_cards: list, res_summary: str, now_time_str: str):
        """【主线程专属槽函数】安全装载评估结果，释放 busy 状态并渲染双视图"""
        try:
            self._is_evaluating = False
            self.cards_data = collected_cards
            self.full_report_text = res_summary
            self.lbl_meta.setText(f"📊 共 {len(collected_cards)} 只标的 | 评估时间: {now_time_str}")
            self._apply_sort_and_render()
        finally:
            self._is_evaluating = False

    def _apply_sort_and_render(self):
        """根据当前选中的排序规则对数据排序并同步渲染表格与卡片"""
        if not self.cards_data:
            return

        # 排序逻辑
        key_mode = self.current_sort_key
        if key_mode == "score_desc":
            self.cards_data.sort(key=lambda x: (x.get('is_error', False), -float(x.get('score', 0.0))))
        elif key_mode == "score_asc":
            self.cards_data.sort(key=lambda x: (x.get('is_error', False), float(x.get('score', 0.0))))
        elif key_mode == "pct_desc":
            self.cards_data.sort(key=lambda x: (x.get('is_error', False), -float(x.get('pct', 0.0))))
        elif key_mode == "pct_asc":
            self.cards_data.sort(key=lambda x: (x.get('is_error', False), float(x.get('pct', 0.0))))
        elif key_mode == "turnover_desc":
            self.cards_data.sort(key=lambda x: (x.get('is_error', False), -float(x.get('turnover_rate', 0.0))))
        elif key_mode == "amount_desc":
            self.cards_data.sort(key=lambda x: (x.get('is_error', False), -float(x.get('amt_val', 0.0))))
        elif key_mode == "code_asc":
            self.cards_data.sort(key=lambda x: str(x.get('code', '')))

        self._render_table()
        self._render_cards()
        self._apply_search_filter()

    def _render_table(self):
        """渲染全内容表格视图"""
        self.table_all.setSortingEnabled(False)
        self.table_all.setRowCount(len(self.cards_data))

        red_color = QColor("#ef4444")
        green_color = QColor("#10b981")
        gray_color = QColor("#94a3b8")
        gold_color = QColor("#ffd700")
        cyan_color = QColor("#38bdf8")

        for row, data in enumerate(self.cards_data):
            c = data['code']
            c_name = data['name']
            score = data['score']
            pct = data['pct']
            is_un = bool(data.get('is_unlisted'))

            # 0. 序号
            _safe_set_cell_item(self.table_all, row, 0, str(row + 1), fg_color=gray_color, align=Qt.AlignmentFlag.AlignCenter, sort_val=row + 1)

            # 1. 代码
            _safe_set_cell_item(self.table_all, row, 1, c, fg_color=cyan_color, align=Qt.AlignmentFlag.AlignCenter, font=QFont("Consolas", 9, QFont.Weight.Bold))

            # 2. 名称 (待上市新股展示专属徽章)
            name_display = f"{c_name} 💡待上市" if is_un else c_name
            name_fg = "#ffd700" if is_un else "#f8fafc"
            _safe_set_cell_item(self.table_all, row, 2, name_display, fg_color=name_fg, align=Qt.AlignmentFlag.AlignCenter, font=QFont("Microsoft YaHei", 9, QFont.Weight.Bold))

            # 3. ⭐ 综合评分 (分级色彩胶囊独立列)
            if is_un:
                score_bg = QColor("#082f49")  # 深蓝科技色
                score_fg = QColor("#38bdf8")
                score_str = f"💡 {score:.2f}分"
                score_tip = f"【待上市新股估价模型】发行基准价: {data['open_p']:.2f}元\n尚未正式挂牌上市交易，已就绪估价推演"
            else:
                score_fg = "#ffffff"
                if score >= 8.0:
                    score_bg = QColor("#064e3b")  # 绿色
                    score_fg = QColor("#34d399")
                elif score >= 6.5:
                    score_bg = QColor("#78350f")  # 橙色
                    score_fg = QColor("#fbbf24")
                else:
                    score_bg = QColor("#7f1d1d")  # 红色
                    score_fg = QColor("#f87171")
                score_str = f"⭐ {score:.2f}分" if not data.get("is_error") else "⚠️ 异常"
                score_tip = f"综合加权评分: {score:.2f}分\n点击此列表头可直接按分数由高到低/由低到高排序"

            _safe_set_cell_item(
                self.table_all, row, 3, score_str,
                fg_color=score_fg, bg_color=score_bg,
                align=Qt.AlignmentFlag.AlignCenter,
                font=QFont("Consolas", 10, QFont.Weight.Bold),
                sort_val=score,
                tooltip=score_tip
            )

            # 4. 形态分类
            pattern_display = "💡 待上市估价" if is_un else data['pattern']
            pattern_fg = cyan_color if is_un else gold_color
            _safe_set_cell_item(self.table_all, row, 4, pattern_display, fg_color=pattern_fg, align=Qt.AlignmentFlag.AlignCenter)

            # 5. 所属策略
            _safe_set_cell_item(self.table_all, row, 5, data['strategy_name'], fg_color="#38bdf8", align=Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter, tooltip=data['strategy_name'])

            # 6. 现价
            p_fg = red_color if pct > 0 else (green_color if pct < 0 else gray_color)
            _safe_set_cell_item(self.table_all, row, 6, f"{data['trade_p']:.2f}", fg_color=p_fg, align=Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter, sort_val=data['trade_p'])

            # 7. 涨跌幅
            pct_str = f"{pct:+.2f}%" if not data.get("is_error") else "--"
            _safe_set_cell_item(self.table_all, row, 7, pct_str, fg_color=p_fg, align=Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter, font=QFont("Consolas", 9, QFont.Weight.Bold), sort_val=pct)

            # 8. 开盘价
            _safe_set_cell_item(self.table_all, row, 8, f"{data['open_p']:.2f}", fg_color="#e2e8f0", align=Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter, sort_val=data['open_p'])

            # 9. VWAP
            _safe_set_cell_item(self.table_all, row, 9, f"{data['vwap_p']:.2f}", fg_color="#fbbf24", align=Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter, sort_val=data['vwap_p'])

            # 10. 换手率
            to_str = f"{data['turnover_rate']:.2f}%" if not data.get("is_error") else "--"
            _safe_set_cell_item(self.table_all, row, 10, to_str, fg_color=cyan_color, align=Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter, sort_val=data['turnover_rate'])

            # 11. 成交额
            amt_val = data['amt_val']
            amt_str = f"{amt_val / 1e8:.2f}亿" if amt_val >= 1e8 else f"{amt_val / 1e4:.0f}万"
            _safe_set_cell_item(self.table_all, row, 11, amt_str, fg_color="#f8fafc", align=Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter, sort_val=amt_val)

            # 12. 实操指引与触发卖点
            if is_un:
                full_guide = f"💡 【待上市估价推演】尚未挂牌交易，已载入发行基准价 ({data['open_p']:.2f}元)，估价模型推演就绪"
            else:
                full_guide = data['action_text']
                if data['signals']:
                    sig_texts = [f"🔴 {s.reason}(建议价:{getattr(s, 'suggested_price', s.price):.2f})" for s in data['signals']]
                    full_guide += " | 触发信号: " + "；".join(sig_texts)
            _safe_set_cell_item(self.table_all, row, 12, full_guide, fg_color="#e2e8f0", align=Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter, tooltip=full_guide)

            # 13. 操作按钮 (🎯 查看此标的)
            btn_cell = QPushButton("🎯 查看")
            btn_cell.setCursor(Qt.CursorShape.PointingHandCursor)
            btn_cell.setStyleSheet("""
                QPushButton {
                    background-color: #0369a1;
                    border: 1px solid #38bdf8;
                    color: #ffffff;
                    font-size: 11px;
                    padding: 2px 6px;
                    border-radius: 4px;
                }
                QPushButton:hover {
                    background-color: #0284c7;
                }
            """)
            target_c = c
            target_n = c_name
            btn_cell.clicked.connect(lambda _, tc=target_c, tn=target_n: self._broadcast_link_stock(tc, tn))
            self.table_all.setCellWidget(row, 13, btn_cell)

        self.table_all.setSortingEnabled(True)

    def _render_cards(self):
        """渲染流式卡片视图"""
        # 清空旧卡片
        while self.cards_layout.count() > 0:
            item = self.cards_layout.takeAt(0)
            if item.widget():
                item.widget().deleteLater()

        self.card_widgets.clear()
        for idx, data in enumerate(self.cards_data):
            card_widget = self._create_card_widget(data)
            self.card_widgets.append((data, card_widget))
            self.cards_layout.addWidget(card_widget)

        self.cards_layout.addStretch()

    def _create_card_widget(self, data: dict) -> QFrame:
        """根据标的评估结果创建单只股票的专属卡片"""
        card = QFrame()
        card.setObjectName("StockCard")
        card.setCursor(Qt.CursorShape.PointingHandCursor)
        c_layout = QVBoxLayout(card)
        c_layout.setContentsMargins(12, 10, 12, 10)
        c_layout.setSpacing(6)

        target_c = data['code']
        target_n = data['name']

        # 点击整张卡片任意区域自动联动 TDX
        def _on_card_clicked(event):
            self._broadcast_link_stock(target_c, target_n)
        card.mousePressEvent = _on_card_clicked

        # 1. 顶行：代码 + 名称 + 策略名称 + 状态 + 【🎯 查看此标的】
        top_row = QHBoxLayout()
        lbl_code_name = QLabel(f"📌 【{data['code']} {data['name']}】")
        lbl_code_name.setStyleSheet("font-size: 14px; font-weight: bold; color: #f8fafc;")
        top_row.addWidget(lbl_code_name)

        lbl_strat = QLabel(f"策略: {data['strategy_name']}")
        lbl_strat.setStyleSheet("font-size: 12px; color: #38bdf8; background: #082f49; border-radius: 4px; padding: 2px 6px;")
        top_row.addWidget(lbl_strat)

        if data.get("is_unlisted"):
            lbl_un = QLabel("💡 待上市")
            lbl_un.setStyleSheet("font-size: 11px; color: #ffd700; background: #422006; border: 1px solid #ca8a04; border-radius: 4px; padding: 1px 5px;")
            top_row.addWidget(lbl_un)

        top_row.addStretch()

        btn_view = QPushButton("🎯 查看此标的")
        btn_view.setCursor(Qt.CursorShape.PointingHandCursor)
        btn_view.setStyleSheet("""
            QPushButton {
                background-color: #0369a1;
                border: 1px solid #38bdf8;
                color: #ffffff;
                font-size: 11px;
                padding: 3px 10px;
                border-radius: 4px;
            }
            QPushButton:hover {
                background-color: #0284c7;
            }
        """)
        btn_view.clicked.connect(lambda _, tc=target_c, tn=target_n: self._broadcast_link_stock(tc, tn))
        top_row.addWidget(btn_view)

        c_layout.addLayout(top_row)

        if data.get("is_error"):
            err_lbl = QLabel(f"⚠️ 评估异常: {data.get('error_msg')}")
            err_lbl.setStyleSheet("color: #ef4444; font-size: 12px;")
            c_layout.addWidget(err_lbl)
            return card

        # 2. 行情数据行
        amt_str = f"{data['amt_val'] / 1e8:.2f}亿" if data['amt_val'] >= 1e8 else f"{data['amt_val'] / 1e4:.0f}万"
        pct = data['pct']
        pct_color = "#ef4444" if pct > 0 else ("#10b981" if pct < 0 else "#94a3b8")
        pct_prefix = "+" if pct > 0 else ""

        stats_row = QHBoxLayout()
        stats_row.setSpacing(14)

        stats_text = (
            f"<span style='color:#94a3b8;'>开盘:</span> <b style='color:#f8fafc;'>{data['open_p']:.2f}元</b> &nbsp;|&nbsp; "
            f"<span style='color:#94a3b8;'>现价:</span> <b style='color:{pct_color};'>{data['trade_p']:.2f}元 ({pct_prefix}{pct:.2f}%)</b> &nbsp;|&nbsp; "
            f"<span style='color:#94a3b8;'>VWAP:</span> <b style='color:#fbbf24;'>{data['vwap_p']:.2f}元</b> &nbsp;|&nbsp; "
            f"<span style='color:#94a3b8;'>换手率:</span> <b style='color:#38bdf8;'>{data['turnover_rate']:.2f}%</b> &nbsp;|&nbsp; "
            f"<span style='color:#94a3b8;'>成交额:</span> <b style='color:#f8fafc;'>{amt_str}</b>"
        )
        lbl_stats = QLabel(stats_text)
        lbl_stats.setStyleSheet("font-size: 12px;")
        stats_row.addWidget(lbl_stats)
        stats_row.addStretch()

        # 评分与形态胶囊 (点击可快速切换评分升/降序)
        score = data['score']
        is_un = bool(data.get("is_unlisted"))
        if is_un:
            score_bg = "#082f49"
            score_border = "#38bdf8"
            score_title = f"🌟 估价模型: {score:.2f}分  (待上市估价)"
        else:
            score_bg = "#064e3b" if score >= 8.0 else ("#78350f" if score >= 6.5 else "#7f1d1d")
            score_border = "#10b981" if score >= 8.0 else ("#f59e0b" if score >= 6.5 else "#ef4444")
            score_title = f"🌟 综合得分: {score:.2f}分  ({data['pattern']})"
        
        btn_score = QPushButton(score_title)
        btn_score.setCursor(Qt.CursorShape.PointingHandCursor)
        btn_score.setToolTip("💡 点击快速按综合评分由高到低/由低到高重排")
        btn_score.setStyleSheet(f"""
            QPushButton {{
                background-color: {score_bg};
                border: 1px solid {score_border};
                border-radius: 4px;
                color: #f8fafc;
                font-size: 11px;
                font-weight: bold;
                padding: 3px 8px;
            }}
            QPushButton:hover {{
                border: 1px solid #ffffff;
                background-color: #0284c7;
            }}
        """)
        btn_score.clicked.connect(self._toggle_score_sort)
        stats_row.addWidget(btn_score)

        c_layout.addLayout(stats_row)

        # 3. 实操指引
        act_text = f"【待上市估价推演】尚未正式挂牌上市交易，已自动载入发行基准价 ({data['open_p']:.2f}元)。可在分时工作台中开启【💡 开启手动估价】自由推演 7 节点买卖点。" if is_un else data['action_text']
        if act_text:
            act_box = QFrame()
            act_box.setStyleSheet("background-color: #1e293b; border-radius: 4px; padding: 4px;")
            act_layout = QHBoxLayout(act_box)
            act_layout.setContentsMargins(8, 4, 8, 4)
            lbl_act = QLabel(f"💡 <b>实操指引:</b> {act_text}")
            lbl_act.setWordWrap(True)
            lbl_act.setStyleSheet("color: #e2e8f0; font-size: 12px;")
            act_layout.addWidget(lbl_act)
            c_layout.addWidget(act_box)

        # 4. 触发信号列表 (待上市新股绝对不展示实盘卖出信号)
        if not is_un and data['signals']:
            sig_box = QFrame()
            sig_box.setStyleSheet("background-color: #18181b; border: 1px dashed #ef4444; border-radius: 4px; padding: 4px;")
            sig_layout = QVBoxLayout(sig_box)
            sig_layout.setContentsMargins(8, 4, 8, 4)
            sig_layout.setSpacing(2)
            for sig in data['signals']:
                s_price = getattr(sig, 'suggested_price', sig.price)
                lbl_sig = QLabel(f"🔴 <b>{sig.reason}</b> (触发建议价: <span style='color:#ef4444;'>{s_price:.2f}元</span>)")
                lbl_sig.setStyleSheet("color: #f87171; font-size: 11px;")
                sig_layout.addWidget(lbl_sig)
            c_layout.addWidget(sig_box)

        return card

    def _toggle_score_sort(self):
        """点击评分徽章快速在评分降序与升序之间切换"""
        if self.current_sort_key == "score_desc":
            new_key = "score_asc"
        else:
            new_key = "score_desc"
        
        # 联动下拉框
        idx = self.combo_sort.findData(new_key)
        if idx >= 0:
            self.combo_sort.setCurrentIndex(idx)
        else:
            self.current_sort_key = new_key
            self._apply_sort_and_render()

    def _on_table_cell_double_clicked(self, row: int, col: int):
        """双击表格行直接切入主工作台"""
        code_item = self.table_all.item(row, 1)
        name_item = self.table_all.item(row, 2)
        if code_item:
            target_code = code_item.text().strip()
            target_name = name_item.text().strip() if name_item else resolve_stock_name(target_code)
            if target_code:
                self._broadcast_link_stock(target_code, target_name)
        
        # 若双击指引列，同时弹出完整文本悬浮窗
        if col == 12:
            handle_table_cell_double_click(self.table_all, row, col, self)

    def _on_table_current_cell_changed(self, currentRow: int, currentColumn: int, previousRow: int, previousColumn: int):
        """键盘上下键导航与鼠标行选择统一防抖联动入口"""
        if currentRow < 0 or currentRow >= self.table_all.rowCount():
            return
        if currentRow == self._pending_linkage_row:
            return
        self._pending_linkage_row = currentRow
        self._linkage_timer.start()

    def _on_table_item_clicked(self, item):
        """鼠标单击单元格立即触发 TDX 联动"""
        if not item or item.row() < 0:
            return
        self._pending_linkage_row = item.row()
        self._fire_linkage_debounced()

    def _fire_linkage_debounced(self):
        """防抖定时器到期后执行真实 TDX 与工作台联动"""
        row = self._pending_linkage_row
        if row < 0 or row >= self.table_all.rowCount():
            return
        code_item = self.table_all.item(row, 1)
        name_item = self.table_all.item(row, 2)
        if code_item:
            c = code_item.text().strip()
            n = name_item.text().strip() if name_item else resolve_stock_name(c)
            if c and c != "N/A":
                self._broadcast_link_stock(c, n)

    def _broadcast_link_stock(self, code: str, name: str = None):
        """
        ⚡ [ATS 现成联动标准实现] 毫秒级直连通达信 (TDX)、同花顺与 ATS 主窗口
        1. 过滤与提取 6 位标准股票代码
        2. 调用 ATSMainWindow.link_stock 向全局可视化服务器与终端广播
        3. 调用 linkage_service.get_link_manager().push() 物理直连通达信
        4. 联动独立工作台切代码
        5. 底部状态栏反馈
        """
        if not code:
            return
        code_clean = str(code).strip()
        c_digits = "".join(x for x in code_clean if x.isdigit()).zfill(6) if any(x.isdigit() for x in code_clean) else code_clean
        st_name = str(name) if name and name != "未知" else resolve_stock_name(c_digits)

        now = time.time()
        if self._last_linked_code == c_digits and (now - self._last_linked_time) < 0.15:
            return
        self._last_linked_code = c_digits
        self._last_linked_time = now

        # 1. 优先通过 ATS 全局主窗口广播 (覆盖 TCP 26668 可视化与外部终端)
        try:
            from ats.ui.main_window import ATSMainWindow
            app = QApplication.instance()
            if hasattr(app, 'main_window') and isinstance(app.main_window, ATSMainWindow):
                app.main_window.link_stock(c_digits, st_name)
        except Exception as e_app:
            logger.debug(f"[ATS Linkage] main_window.link_stock 异常: {e_app}")

        # 2. 遍历全局顶级窗口联动具有 link_stock 的工作台
        try:
            for w in QApplication.topLevelWidgets():
                if w is not self and hasattr(w, "link_stock") and callable(getattr(w, "link_stock")):
                    try:
                        w.link_stock(c_digits, st_name)
                    except Exception:
                        pass
        except Exception:
            pass

        # 3. 物理直连通达信 (TDX) / 同花顺 (LinkManager)
        try:
            from linkage_service import get_link_manager
            get_link_manager().push(c_digits, flags={'tdx': True, 'ths': True, 'dfcf': False}, auto=False)
        except Exception as e_tdx:
            logger.debug(f"[TDX Linkage] 物理推送异常: {e_tdx}")

        # 4. 同步切换当前独立分时工作台标的与走势图
        if self.workbench and hasattr(self.workbench, 'combo_code'):
            for idx in range(self.workbench.combo_code.count()):
                if self.workbench.combo_code.itemData(idx) == c_digits:
                    if self.workbench.combo_code.currentIndex() != idx:
                        self.workbench.combo_code.setCurrentIndex(idx)
                    break

        # 5. 底部状态栏反馈
        self.lbl_status.setText(f"🔗 【TDX 联动成功】已同步切换通达信行情与分时工作台: 【{c_digits} {st_name}】")

    def _switch_to_code(self, target_code: str):
        """兼容接口：切换并联动标的"""
        self._broadcast_link_stock(target_code, resolve_stock_name(target_code))

    def _toggle_stay_on_top(self):
        """切换窗口置顶状态 (快捷键: T, 无缝 0 闪烁)"""
        self._is_stay_on_top = not getattr(self, '_is_stay_on_top', False)
        set_seamless_stay_on_top(self, self._is_stay_on_top)
        if hasattr(self, 'lbl_status') and self.lbl_status:
            txt = "开启" if self._is_stay_on_top else "关闭"
            self.lbl_status.setText(f"📌 [窗口置顶: {txt}] (快捷键: T 开启/关闭置顶)")

    def keyPressEvent(self, event):
        """键盘事件处理：支持快捷键 T 切换置顶，卡片视图下的键盘上下键切换联动"""
        key = event.key()
        modifiers = event.modifiers()
        if key == Qt.Key.Key_T and not (modifiers & (Qt.KeyboardModifier.ControlModifier | Qt.KeyboardModifier.AltModifier)):
            from ats.ui.styles import is_editing_text
            if not is_editing_text(self):
                self._toggle_stay_on_top()
                event.accept()
                return
        if self.current_view_mode == "cards" and self.card_widgets:
            if event.key() in (Qt.Key.Key_Up, Qt.Key.Key_Left):
                self._navigate_cards(-1)
                event.accept()
                return
            elif event.key() in (Qt.Key.Key_Down, Qt.Key.Key_Right):
                self._navigate_cards(1)
                event.accept()
                return
        super().keyPressEvent(event)

    def _navigate_cards(self, delta: int):
        """在卡片流中按上下键移动选中项并触发联动"""
        visible_cards = [(idx, data, w) for idx, (data, w) in enumerate(self.card_widgets) if w.isVisible()]
        if not visible_cards:
            return
        if self.selected_card_index < 0:
            new_idx = 0
        else:
            cur_pos = 0
            for i, (idx, _, _) in enumerate(visible_cards):
                if idx == self.selected_card_index:
                    cur_pos = i
                    break
            new_pos = max(0, min(len(visible_cards) - 1, cur_pos + delta))
            new_idx = visible_cards[new_pos][0]

        self.selected_card_index = new_idx
        # 高亮与联动
        for idx, (data, w) in enumerate(self.card_widgets):
            if idx == new_idx:
                w.setStyleSheet("QFrame#StockCard { background-color: #1e3a8a; border: 2px solid #38bdf8; border-radius: 8px; }")
                self.scroll_area.ensureWidgetVisible(w)
                self._broadcast_link_stock(data['code'], data['name'])
            else:
                w.setStyleSheet("")

    def _on_search_text_changed(self, text: str):
        """实时关键词搜索过滤"""
        self._apply_search_filter()

    def _apply_search_filter(self):
        """应用搜索过滤到当前激活的视图"""
        kw = self.search_edit.text().strip().lower()
        visible_cnt = 0

        if self.current_view_mode == "table":
            # 表格过滤
            for row in range(self.table_all.rowCount()):
                if not kw:
                    self.table_all.setRowHidden(row, False)
                    visible_cnt += 1
                else:
                    row_text = ""
                    for c in [1, 2, 4, 5, 12]:  # 搜索代码、名称、形态、策略、指引
                        it = self.table_all.item(row, c)
                        if it:
                            row_text += it.text().lower() + " "
                    match = kw in row_text
                    self.table_all.setRowHidden(row, not match)
                    if match:
                        visible_cnt += 1
        else:
            # 卡片过滤
            for item_data, widget in self.card_widgets:
                if not kw:
                    widget.setVisible(True)
                    visible_cnt += 1
                else:
                    match = (
                        kw in str(item_data.get('code', '')).lower() or
                        kw in str(item_data.get('name', '')).lower() or
                        kw in str(item_data.get('strategy_name', '')).lower() or
                        kw in str(item_data.get('pattern', '')).lower() or
                        kw in str(item_data.get('action_text', '')).lower() or
                        kw in str(f"{item_data.get('score', 0.0):.2f}")
                    )
                    widget.setVisible(match)
                    if match:
                        visible_cnt += 1

        self._update_card_count(visible_cnt)

    def _update_card_count(self, visible_cnt: int = None):
        total = len(self.cards_data)
        shown = visible_cnt if visible_cnt is not None else total
        mode_str = "全内容表格" if self.current_view_mode == "table" else "流式卡片"
        self.lbl_card_count.setText(f"显示 {shown} / {total} 只标的 | 视图: {mode_str}")

    def _copy_full_report(self):
        """一键复制全量纯文本报告到系统剪贴板"""
        if not self.full_report_text:
            return
        clipboard = QApplication.clipboard()
        if clipboard:
            clipboard.setText(self.full_report_text)
            self.lbl_status.setText("📋 全量评估报告已成功复制到剪贴板！")


# 补充 PinzhunLaserMonitorWidget 类的定义供 Tab 3 使用（带滚动条位置保持保护）
class PinzhunLaserMonitorWidget(QWidget):
    """
    新股上市专属盯盘与动态评分实操看板组件 (Tab 3)
    全自动由实时推送的 df / TDX 秒级行情获取换手率、成交量、成交额、最高最低价并自动填表打分
    100% 动态自适应不同标的（688826、688835、688836等）的发行价、阶梯价位与流通盘
    """
    score_changed_signal = pyqtSignal()

    def __init__(self, parent=None):
        super().__init__(parent)
        self.engine = IntradayStrategyEngine.get_instance()
        p_code = getattr(parent, 'code', None) if parent else None
        self.code = str(p_code).zfill(6) if p_code else (self.engine.get_default_target_code() or "000001")
        self._current_spec_code = None
        self._is_updating = False
        self._init_ui()

    def _init_ui(self):
        main_layout = QVBoxLayout(self)
        main_layout.setContentsMargins(6, 6, 6, 6)
        main_layout.setSpacing(6)

        self.scroll_area = QScrollArea(self)
        self.scroll_area.setWidgetResizable(True)
        self.scroll_area.setFrameShape(QFrame.Shape.NoFrame)
        self.scroll_area.setStyleSheet("QScrollArea { background: transparent; border: none; }")

        content_widget = QWidget()
        content_layout = QVBoxLayout(content_widget)
        content_layout.setContentsMargins(4, 4, 4, 4)
        content_layout.setSpacing(8)

        # 1. 🔑 关键阈值速查与量能档位面板（动态容器）
        self.card_spec = QGroupBox("🔑 关键阈值速查与量能档位面板")
        self.card_spec.setStyleSheet("QGroupBox { border: 1px solid #303042; border-radius: 6px; margin-top: 6px; font-weight: bold; color: #38bdf8; background-color: #14141d; }")
        self.spec_layout = QGridLayout(self.card_spec)
        self.spec_layout.setContentsMargins(10, 14, 10, 8)
        self.spec_layout.setSpacing(8)

        self._refresh_spec_card(self.code)
        content_layout.addWidget(self.card_spec)

        # 2. 🎯 七节点实盘观察表
        node_group = QGroupBox("🎯 七节点实盘观察表（通过行情/估价自动解析换手率、成交量与价格，自动填表打分）")
        node_group.setStyleSheet("QGroupBox { border: 1px solid #303042; border-radius: 6px; margin-top: 6px; font-weight: bold; color: #ffd700; background-color: #14141d; }")
        node_layout = QVBoxLayout(node_group)
        node_layout.setContentsMargins(6, 14, 6, 6)

        top_bar = QHBoxLayout()
        lbl_hint = QLabel("⚡ 全自动模式：数据根据行情/估价自动计算；您也可在【节点评分】列手动微调分值。")
        lbl_hint.setStyleSheet("color: #00ff88; font-size: 8.5pt; font-weight: bold;")
        
        btn_reset_scores = QPushButton("🔄 重置为自动打分")
        btn_reset_scores.setStyleSheet("background-color: #242436; color: #38bdf8; font-weight: bold; border: 1px solid #38bdf8; border-radius: 3px; padding: 2px 8px;")
        btn_reset_scores.clicked.connect(self._on_reset_scores)

        top_bar.addWidget(lbl_hint)
        top_bar.addStretch()
        top_bar.addWidget(btn_reset_scores)
        node_layout.addLayout(top_bar)

        self.table_nodes = QTableWidget()
        self.table_nodes.setColumnCount(9)
        self.table_nodes.setHorizontalHeaderLabels([
            "#", "时间节点", "观察项目", "强势信号（打✓）", "风险信号（打✓）",
            "实际观察值\n(实时df/估价自动获取)", "信号判定\n强/中/弱", "节点评分\n(0-10分)", "备注/应对"
        ])
        self.table_nodes.setAlternatingRowColors(True)
        self.table_nodes.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        self.table_nodes.setStyleSheet("QTableWidget { background-color: #101017; gridline-color: #252535; color: #d0d0e0; font-size: 9pt; } QHeaderView::section { background-color: #1a1a26; color: #ffd700; font-weight: bold; padding: 4px; border: 1px solid #2a2a38; }")
        
        h_header = self.table_nodes.horizontalHeader()
        h_header.setSectionResizeMode(0, QHeaderView.ResizeMode.ResizeToContents)
        h_header.setSectionResizeMode(1, QHeaderView.ResizeMode.Interactive)
        h_header.setSectionResizeMode(2, QHeaderView.ResizeMode.Interactive)
        h_header.setSectionResizeMode(3, QHeaderView.ResizeMode.Stretch)
        h_header.setSectionResizeMode(4, QHeaderView.ResizeMode.Stretch)
        h_header.setSectionResizeMode(5, QHeaderView.ResizeMode.Interactive)
        h_header.setSectionResizeMode(6, QHeaderView.ResizeMode.ResizeToContents)
        h_header.setSectionResizeMode(7, QHeaderView.ResizeMode.Interactive)
        h_header.setSectionResizeMode(8, QHeaderView.ResizeMode.Stretch)

        self.table_nodes.setColumnWidth(1, 95)
        self.table_nodes.setColumnWidth(2, 95)
        self.table_nodes.setColumnWidth(5, 150)
        self.table_nodes.setColumnWidth(7, 85)
        self.table_nodes.setMinimumHeight(240)

        # 绑定列宽落盘与单元格双击悬浮弹窗查看完整备注
        bind_table_column_persistence(self.table_nodes, "tab3_table_nodes_col_widths")
        self.table_nodes.cellDoubleClicked.connect(lambda r, c: handle_table_cell_double_click(self.table_nodes, r, c, self))

        node_layout.addWidget(self.table_nodes)
        content_layout.addWidget(node_group)

        # 3. 📋 综合评分汇总与形态判定
        summary_group = QGroupBox("📋 综合评分汇总（自动计算加权得分、形态分类与 T+1 操作建议）")
        summary_group.setStyleSheet("QGroupBox { border: 1px solid #303042; border-radius: 6px; margin-top: 6px; font-weight: bold; color: #38bdf8; background-color: #14141d; }")
        summary_layout = QVBoxLayout(summary_group)
        summary_layout.setContentsMargins(6, 14, 6, 6)

        self.table_summary = QTableWidget()
        self.table_summary.setColumnCount(9)
        self.table_summary.setHorizontalHeaderLabels([
            "评分项", "时间", "节点分(0-10)", "权重", "加权得分",
            "首日涨幅", "换手率", "收盘/最高价", "形态分类"
        ])
        self.table_summary.setAlternatingRowColors(True)
        self.table_summary.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        self.table_summary.setStyleSheet("QTableWidget { background-color: #101017; gridline-color: #252535; color: #d0d0e0; font-size: 9pt; } QHeaderView::section { background-color: #1e2638; color: #38bdf8; font-weight: bold; padding: 4px; border: 1px solid #2a2a38; }")
        
        sum_header = self.table_summary.horizontalHeader()
        sum_header.setSectionResizeMode(QHeaderView.ResizeMode.Stretch)
        self.table_summary.setMinimumHeight(280)

        summary_layout.addWidget(self.table_summary)
        content_layout.addWidget(summary_group)

        # 4. 📝 实盘盯盘使用说明
        guide_group = QGroupBox("📝 实盘盯盘使用说明与应对规则（7条核心法则）")
        guide_group.setStyleSheet("QGroupBox { border: 1px solid #303042; border-radius: 6px; margin-top: 4px; font-weight: bold; color: #a0a0d0; background-color: #14141d; }")
        guide_layout = QVBoxLayout(guide_group)
        guide_layout.setContentsMargins(8, 12, 8, 8)

        self.lbl_guide = QLabel()
        self.lbl_guide.setTextFormat(Qt.TextFormat.RichText)
        self.lbl_guide.setStyleSheet("color: #b0b0c8; font-size: 8.5pt; line-height: 140%;")
        self.lbl_guide.setWordWrap(True)
        self._refresh_guide_text(self.code)
        guide_layout.addWidget(self.lbl_guide)
        content_layout.addWidget(guide_group)

        self.scroll_area.setWidget(content_widget)
        main_layout.addWidget(self.scroll_area)

    def _refresh_spec_card(self, code: str):
        """根据当前标的重新渲染顶部阈值卡片（支持5档/6档价格阶梯与不同流通盘）"""
        c_clean = str(code).zfill(6)
        spec = self.engine.get_stock_ladder_spec(c_clean)
        is_first_day = self.engine.is_stock_first_listing_day(c_clean)
        issue_p = float(spec.get("issue_price", 0.0) or 0.0)
        if issue_p <= 0:
            try:
                from ats.new_stock_fetcher import NewStockFetcher
                ipo_dict = getattr(NewStockFetcher.get_instance(), '_cached_ipo_dict', {}) or {}
                if c_clean in ipo_dict:
                    issue_p = float(ipo_dict[c_clean].get("issue_price", 0.0) or 0.0)
            except Exception:
                pass
        float_shares_wan = float(spec.get("float_shares_wan", 1000.0))
        float_mv = float(spec.get("float_mv_yi", 15.0))
        lottery = spec.get("lottery_rate", "--")
        name = spec.get("name", resolve_stock_name(c_clean))

        price_tag_name = "发行价" if (is_first_day or "上市" in str(spec.get("note", ""))) else "基准价"
        self.card_spec.setTitle(
            f"🔑 【{name}】关键阈值速查（{price_tag_name} {issue_p:.2f} 元 | 流通股≈{float_shares_wan:.2f}万股 | 流通市值≈{float_mv:.2f}亿 | 中签率 {lottery}）"
        )

        # 清空已有子控件
        while self.spec_layout.count():
            item = self.spec_layout.takeAt(0)
            if item.widget():
                item.widget().deleteLater()

        price_ladder = spec.get("price_ladder", [])
        colors = ["#00ff88", "#ffd700", "#ffaa44", "#ff5555", "#ff00ff", "#00ffff"]
        cols = max(len(price_ladder), 5)

        for i, ld in enumerate(price_ladder):
            p_val = float(ld.get("price", 0.0))
            p_name = ld.get("name", "")
            p_mean = ld.get("meaning", "")
            lbl = QLabel(f"<b>{p_name}</b>: {p_val:.2f}元 ({p_mean})")
            c_idx = i % len(colors)
            lbl.setStyleSheet(f"color: {colors[c_idx]}; font-size: 9pt; {'font-weight: bold;' if i==1 else ''}")
            self.spec_layout.addWidget(lbl, 0, i)

        lbl_t1 = QLabel("<b>换手档位</b>: 弱(<40%) | 标准(50-70%健康) | 高(70-90%充分) | 极高(>90%过热)")
        lbl_t1.setStyleSheet("color: #a0a0c0; font-size: 9pt;")
        
        self.lbl_intensity = QLabel(f"<b>资金强度</b>: 成交额/流通市值({float_mv:.2f}亿) > 2.5x 为极强 [当前: --]")
        self.lbl_intensity.setStyleSheet("color: #38bdf8; font-weight: bold; font-size: 9pt;")

        span_left = max(1, cols - 2)
        self.spec_layout.addWidget(lbl_t1, 1, 0, 1, span_left)
        self.spec_layout.addWidget(self.lbl_intensity, 1, span_left, 1, cols - span_left)
        self._current_spec_code = c_clean

    def _refresh_guide_text(self, code: str):
        c_clean = str(code).zfill(6)
        spec = self.engine.get_stock_ladder_spec(c_clean)
        float_mv = float(spec.get("float_mv_yi", 15.0))
        guide_txt = (
            f"1. <b>节点观察</b>: 每个时间节点到达时，系统自动抓取价格/涨幅/换手/量能/VWAP；<br>"
            f"2. <b>信号判定</b>: 自动判定 \"强\" / \"中\" / \"弱\" 并高亮呈现；<br>"
            f"3. <b>节点评分</b>: 强=8-10分，中=5-7分，弱=0-4分；<br>"
            f"4. <b>加权得分</b>: 自动计算 (加权得分 = 节点分 × 权重)；<br>"
            f"5. <b>形态判定</b>: <b>综合得分≥8.0</b> → A型超强趋势(★关注次日竞价接力)；<b>6.5-8.0</b> → B型(★观察回踩承接)；<b>5.0-6.5</b> → C型(★冲高兑现)；<b><5.0</b> → D/E型(★弱势回避)；<br>"
            f"6. <b>重点监控</b>: <b>成交额/流通市值({float_mv:.2f}亿) > 2.5x 为极强</b>；<b>收盘/最高 > 90% 为超强锁仓</b>；<br>"
            f"7. <b>同板块联动</b>: 同步观察关联板块龙头走势，确认资金协同性与做多共识。"
        )
        self.lbl_guide.setText(guide_txt)

    def set_stock_code(self, code: str):
        """切换当前盯盘标的，即时刷新阈值卡片与指南文案"""
        c_clean = str(code).zfill(6) if code else self.code
        changed = (c_clean != getattr(self, "_current_spec_code", None))
        self.code = c_clean
        if changed:
            self._refresh_spec_card(c_clean)
            self._refresh_guide_text(c_clean)
            if hasattr(self, "table_nodes"):
                self.table_nodes.setRowCount(0)
            if hasattr(self, "table_summary"):
                self.table_summary.setRowCount(0)

    def _on_reset_scores(self):
        state = self.engine._get_stock_state(self.code, 0.0)
        state["manual_scores"].clear()
        self.score_changed_signal.emit()

    def update_monitor_data(
        self,
        code: str,
        open_price: float,
        price: float,
        high_price: float,
        low_price: float,
        vwap: float,
        turnover_rate: float,
        amount: float,
        current_time_str: str,
        last_close: Optional[float] = None
    ):
        """全面刷新盯盘看板数据（带全局滚动条锁定保护）"""
        self.code = code
        c_clean = str(code).zfill(6)
        if getattr(self, "_current_spec_code", None) != c_clean:
            self._refresh_spec_card(c_clean)
            self._refresh_guide_text(c_clean)

        # 保护外层 ScrollArea 滚动条位置
        outer_sb = self.scroll_area.verticalScrollBar()
        saved_outer_pos = outer_sb.value()

        res = self.engine.evaluate_seven_nodes(
            code=code,
            current_time_str=current_time_str,
            open_price=open_price,
            price=price,
            high_price=high_price,
            low_price=low_price,
            vwap=vwap,
            turnover_rate=turnover_rate,
            amount=amount,
            last_close=last_close
        )

        spec = self.engine.get_stock_ladder_spec(code)
        float_mv = float(spec.get("float_mv_yi", 15.0))
        intensity_val = res.get("intensity_ratio", 0.0)
        int_str = f"{intensity_val:.2f}x"
        int_color = "#00ff88" if intensity_val >= 2.5 else "#38bdf8"
        if hasattr(self, 'lbl_intensity'):
            self.lbl_intensity.setText(
                f"<b>资金强度</b>: 成交额/流通市值({float_mv:.2f}亿) > 2.5x 为极强 [当前: <font color='{int_color}'>{int_str}</font>]"
            )

        node_results = res.get("node_results", [])
        if self.table_nodes.rowCount() != len(node_results):
            self.table_nodes.setRowCount(len(node_results))

        self._is_updating = True

        for row, nr in enumerate(node_results):
            n_id = nr["node_id"]
            _set_or_update_table_item(self.table_nodes, row, 0, nr["node_num"], align=Qt.AlignmentFlag.AlignCenter)

            fg_t = QColor("#00ff88") if nr["is_active"] else (QColor("#888899") if nr["is_completed"] else None)
            bg_t = QColor("#1a2e24") if nr["is_active"] else None
            _set_or_update_table_item(self.table_nodes, row, 1, f"{nr['name']}\n({nr['time_str']})", fg_color=fg_t, bg_color=bg_t, align=Qt.AlignmentFlag.AlignCenter)

            _set_or_update_table_item(self.table_nodes, row, 2, nr["focus"], tooltip=nr["focus"])
            _set_or_update_table_item(self.table_nodes, row, 3, nr["strong_signals"], fg_color="#00ff88", tooltip=nr["strong_signals"])
            _set_or_update_table_item(self.table_nodes, row, 4, nr["risk_signals"], fg_color="#ff5555", tooltip=nr["risk_signals"])
            _set_or_update_table_item(self.table_nodes, row, 5, nr["observed_val"], fg_color="#ffd700", tooltip=nr["observed_val"])

            judg = nr["judgment"]
            fg_j = QColor("#00ff88") if judg == "强" else (QColor("#38bdf8") if judg == "中" else QColor("#ff4444"))
            bg_j = QColor("#163322") if judg == "强" else (QColor("#162838") if judg == "中" else QColor("#331616"))
            _set_or_update_table_item(self.table_nodes, row, 6, judg, fg_color=fg_j, bg_color=bg_j, align=Qt.AlignmentFlag.AlignCenter)

            spin = self.table_nodes.cellWidget(row, 7)
            if not isinstance(spin, QDoubleSpinBox):
                spin = QDoubleSpinBox()
                spin.setRange(0.0, 10.0)
                spin.setSingleStep(0.5)
                spin.setStyleSheet("background-color: #1e1e2d; color: #ffd700; font-weight: bold; border: 1px solid #38bdf8;")
                spin.valueChanged.connect(self._make_spin_handler(row, n_id))
                self.table_nodes.setCellWidget(row, 7, spin)

            spin.blockSignals(True)
            spin.setValue(float(nr["final_score"]))
            spin.blockSignals(False)

            remark_text = f"{nr['remarks']} | {nr['action_guide']}"
            _set_or_update_table_item(self.table_nodes, row, 8, remark_text, tooltip=remark_text)

        if self.table_summary.rowCount() != 10:
            self.table_summary.setRowCount(10)

        tot_score = res.get("total_weighted_score", 0.0)
        pattern = res.get("pattern", "--")
        t1_advice = res.get("t1_advice", "--")
        pat_color = res.get("pattern_color", "#00ff88")

        for row, nr in enumerate(node_results):
            _set_or_update_table_item(self.table_summary, row, 0, f"{nr['name']}({nr['time_str']})")
            _set_or_update_table_item(self.table_summary, row, 1, nr["time_str"], align=Qt.AlignmentFlag.AlignCenter)
            _set_or_update_table_item(self.table_summary, row, 2, f"{nr['final_score']:.1f}", align=Qt.AlignmentFlag.AlignCenter)
            _set_or_update_table_item(self.table_summary, row, 3, nr["weight_pct"], fg_color="#38bdf8", align=Qt.AlignmentFlag.AlignCenter)
            _set_or_update_table_item(self.table_summary, row, 4, f"{nr['weighted_score']:.2f}", align=Qt.AlignmentFlag.AlignCenter)

            if row == 0:
                _set_or_update_table_item(self.table_summary, row, 5, f"{res.get('gain_from_issue', 0.0):+.1f}%", fg_color="#00ff88")
                _set_or_update_table_item(self.table_summary, row, 6, f"{res.get('turnover_rate', 0.0):.1f}%")
                _set_or_update_table_item(self.table_summary, row, 7, f"{res.get('close_high_ratio', 1.0)*100:.1f}%")
                _set_or_update_table_item(self.table_summary, row, 8, pattern, fg_color=pat_color, font=QFont("Arial", 9, QFont.Weight.Bold))
            else:
                for c in range(5, 9):
                    _set_or_update_table_item(self.table_summary, row, c, "")

        r_sum = 7
        score_fg = "#ff0055" if tot_score < 5 else ("#00ff88" if tot_score >= 8 else "#ffd700")
        _set_or_update_table_item(self.table_summary, r_sum, 0, "综合得分", fg_color="#38bdf8", font=QFont("Arial", 9, QFont.Weight.Bold))
        _set_or_update_table_item(self.table_summary, r_sum, 1, "合计", align=Qt.AlignmentFlag.AlignCenter)
        _set_or_update_table_item(self.table_summary, r_sum, 2, "")
        _set_or_update_table_item(self.table_summary, r_sum, 3, "100%", fg_color="#38bdf8", align=Qt.AlignmentFlag.AlignCenter)
        _set_or_update_table_item(self.table_summary, r_sum, 4, f"{tot_score:.2f}", fg_color=score_fg, bg_color="#2d2218", font=QFont("Arial", 10, QFont.Weight.Bold), align=Qt.AlignmentFlag.AlignCenter)
        for c in range(5, 9):
            _set_or_update_table_item(self.table_summary, r_sum, c, "")

        r_pat = 8
        _set_or_update_table_item(self.table_summary, r_pat, 0, "形态判定", font=QFont("Arial", 9, QFont.Weight.Bold))
        for c in range(1, 8):
            _set_or_update_table_item(self.table_summary, r_pat, c, "")
        _set_or_update_table_item(self.table_summary, r_pat, 8, f"【{pattern}】", fg_color=pat_color, bg_color="#22182d", font=QFont("Arial", 10, QFont.Weight.Bold))

        r_t1 = 9
        _set_or_update_table_item(self.table_summary, r_t1, 0, "T+1建议", font=QFont("Arial", 9, QFont.Weight.Bold))
        for c in range(1, 8):
            _set_or_update_table_item(self.table_summary, r_t1, c, "")
        _set_or_update_table_item(self.table_summary, r_t1, 8, t1_advice, fg_color=pat_color, font=QFont("Arial", 9, QFont.Weight.Bold))

        self._is_updating = False

        # 恢复外层滚动条位置
        outer_sb.setValue(saved_outer_pos)

    def _make_spin_handler(self, row: int, node_id: str):
        def _handler(val: float):
            if not self._is_updating:
                self.engine.set_manual_node_score(self.code, node_id, val)
                self.score_changed_signal.emit()
        return _handler


class IntradaySimulationWidget(QWidget):
    """
    全天分时模拟回测与情景演练面板 (Tab 2)
    支持 A/B/C/D 4大情景、一键秒级全天回测与分时动态逐帧回放（100% 自适应当前个股价格与板块涨跌幅）
    """
    tick_emitted_signal = pyqtSignal(dict)

    def __init__(self, parent=None):
        super().__init__(parent)
        self.engine = IntradayStrategyEngine.get_instance()
        self.sim_df: Optional[pd.DataFrame] = None
        self.current_frame_idx = 0
        self.replay_timer = QTimer(self)
        self.replay_timer.timeout.connect(self._on_replay_step)
        self._init_ui()

    def _init_ui(self):
        layout = QVBoxLayout(self)
        layout.setContentsMargins(8, 8, 8, 8)
        layout.setSpacing(8)

        # 1. 顶部情景选择与操作控制栏
        self.ctrl_group = QGroupBox("🎮 全天分时模拟情景演练与回测控制")
        self.ctrl_group.setStyleSheet("QGroupBox { border: 1px solid #38bdf8; border-radius: 6px; margin-top: 6px; font-weight: bold; color: #38bdf8; background-color: #14141d; }")
        ctrl_layout = QHBoxLayout(self.ctrl_group)
        ctrl_layout.setContentsMargins(10, 14, 10, 10)
        ctrl_layout.setSpacing(10)

        lbl_sc = QLabel("🎯 演练情景:")
        lbl_sc.setStyleSheet("color: #ffd700; font-weight: bold;")
        self.combo_scenario = QComboBox()
        self.combo_scenario.setStyleSheet("background-color: #1e1e2d; color: #00ff88; font-weight: bold; min-width: 340px; padding: 4px;")
        self._refresh_scenario_combo(self._get_current_code())

        btn_run_full = QPushButton("⚡ 一键全天秒级回测")
        btn_run_full.setStyleSheet("background-color: #007acc; color: white; font-weight: bold; padding: 5px 14px; border-radius: 4px;")
        btn_run_full.clicked.connect(self._on_run_full_backtest)

        self.btn_play = QPushButton("▶️ 分时动态逐帧回放")
        self.btn_play.setStyleSheet("background-color: #1e3a24; color: #00ff88; font-weight: bold; border: 1px solid #00ff88; padding: 5px 14px; border-radius: 4px;")
        self.btn_play.clicked.connect(self._on_toggle_play)

        btn_reset = QPushButton("⏮️ 重置")
        btn_reset.setStyleSheet("background-color: #333344; color: white; padding: 5px 12px; border-radius: 4px;")
        btn_reset.clicked.connect(self._on_reset_replay)

        lbl_spd = QLabel("速度:")
        self.combo_speed = QComboBox()
        self.combo_speed.addItems(["5x 快速", "10x 极速", "1x 真实", "20x 飞速"])
        self.combo_speed.setStyleSheet("background-color: #1e1e2d; color: #e0e0e0;")

        ctrl_layout.addWidget(lbl_sc)
        ctrl_layout.addWidget(self.combo_scenario)
        ctrl_layout.addWidget(btn_run_full)
        ctrl_layout.addWidget(self.btn_play)
        ctrl_layout.addWidget(btn_reset)
        ctrl_layout.addWidget(lbl_spd)
        ctrl_layout.addWidget(self.combo_speed)
        ctrl_layout.addStretch()

        layout.addWidget(self.ctrl_group)

        # 2. 进度条与当前回放状态
        prog_box = QHBoxLayout()
        self.lbl_replay_status = QLabel("⏱️ 回放进度: 0 / 253 分钟 (待开始)")
        self.lbl_replay_status.setStyleSheet("color: #38bdf8; font-weight: bold; font-size: 9.5pt;")
        self.slider_progress = QSlider(Qt.Orientation.Horizontal)
        self.slider_progress.setRange(0, 252)
        self.slider_progress.setValue(0)
        self.slider_progress.sliderMoved.connect(self._on_slider_moved)
        self.slider_progress.setStyleSheet("""
            QSlider::groove:horizontal { height: 6px; background: #252535; border-radius: 3px; }
            QSlider::sub-page:horizontal { background: #00ff88; border-radius: 3px; }
            QSlider::handle:horizontal { background: #ffd700; width: 14px; margin-top: -4px; margin-bottom: -4px; border-radius: 7px; }
        """)

        prog_box.addWidget(self.lbl_replay_status)
        prog_box.addWidget(self.slider_progress, 1)
        layout.addLayout(prog_box)

        # 3. 回测结果总览卡片与阶梯指令流水 Splitter
        splitter = QSplitter(Qt.Orientation.Horizontal)

        # 左侧：回测报告与评分演进
        left_widget = QWidget()
        left_layout = QVBoxLayout(left_widget)
        left_layout.setContentsMargins(0, 0, 0, 0)

        self.txt_backtest_report = QTextEdit()
        self.txt_backtest_report.setReadOnly(True)
        self.txt_backtest_report.setStyleSheet("background-color: #0e0e14; color: #38bdf8; font-family: Consolas, Monospace; font-size: 9.5pt;")
        left_layout.addWidget(QLabel("📊 模拟回测总览与评分诊断报告:"))
        left_layout.addWidget(self.txt_backtest_report)
        splitter.addWidget(left_widget)

        # 右侧：买卖点阶梯信号流水
        right_widget = QWidget()
        right_layout = QVBoxLayout(right_widget)
        right_layout.setContentsMargins(0, 0, 0, 0)

        self.table_sim_signals = QTableWidget()
        self.table_sim_signals.setColumnCount(5)
        self.table_sim_signals.setHorizontalHeaderLabels(["时间", "买卖动作", "执行价", "卖出比例", "触发规则/理由"])
        self.table_sim_signals.setAlternatingRowColors(True)
        self.table_sim_signals.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        self.table_sim_signals.setStyleSheet("QTableWidget { background-color: #101017; gridline-color: #252535; color: #d0d0e0; font-size: 9pt; } QHeaderView::section { background-color: #1a1a26; color: #00ff88; font-weight: bold; padding: 4px; }")
        
        h_h = self.table_sim_signals.horizontalHeader()
        h_h.setSectionResizeMode(0, QHeaderView.ResizeMode.ResizeToContents)
        h_h.setSectionResizeMode(1, QHeaderView.ResizeMode.ResizeToContents)
        h_h.setSectionResizeMode(2, QHeaderView.ResizeMode.ResizeToContents)
        h_h.setSectionResizeMode(3, QHeaderView.ResizeMode.ResizeToContents)
        h_h.setSectionResizeMode(4, QHeaderView.ResizeMode.Stretch)

        right_layout.addWidget(QLabel("⚡ 阶梯交易买卖点触发明细与实盘挂单流水:"))
        right_layout.addWidget(self.table_sim_signals)
        splitter.addWidget(right_widget)

        splitter.setSizes([500, 650])
        layout.addWidget(splitter, 1)

    def _refresh_scenario_combo(self, code: str):
        """根据当前个股发行价/昨收基准价及涨跌幅，动态刷新 4 大情景下拉框文案"""
        if not hasattr(self, "combo_scenario"):
            return
        cur_key = self.combo_scenario.currentData() or "A_SUPER_TREND"
        specs = self.engine.get_scenario_specs(code)
        self.combo_scenario.blockSignals(True)
        self.combo_scenario.clear()
        sel_idx = 0
        for idx, item in enumerate(specs):
            self.combo_scenario.addItem(item["label"], item["key"])
            if item["key"] == cur_key:
                sel_idx = idx
        self.combo_scenario.setCurrentIndex(sel_idx)
        self.combo_scenario.blockSignals(False)

    def set_stock_code(self, code: str):
        """切换个股时刷新标题、动态情景文案并清理旧股回测缓存"""
        c_clean = str(code).zfill(6) if code else self._get_current_code()
        spec = self.engine.get_stock_ladder_spec(c_clean)
        stock_name = spec.get("name") or resolve_stock_name(c_clean) or c_clean
        if hasattr(self, "ctrl_group"):
            self.ctrl_group.setTitle(f"🎮 【{c_clean} {stock_name}】全天分时模拟情景演练与回测控制")
        self._refresh_scenario_combo(c_clean)
        self.sim_df = None
        self._last_code = c_clean
        self.replay_timer.stop()
        self.current_frame_idx = 0
        if hasattr(self, "slider_progress"):
            self.slider_progress.setValue(0)
        if hasattr(self, "btn_play"):
            self.btn_play.setText("▶️ 分时动态逐帧回放")
        if hasattr(self, "lbl_replay_status"):
            self.lbl_replay_status.setText("⏱️ 回放进度: 0 / 253 分钟 (待开始)")
        if hasattr(self, "table_sim_signals"):
            self.table_sim_signals.setRowCount(0)
        if hasattr(self, "txt_backtest_report"):
            self.txt_backtest_report.clear()

    def _get_current_code(self) -> str:
        parent = self.parent()
        while parent:
            if hasattr(parent, 'code') and getattr(parent, 'code'):
                return str(getattr(parent, 'code')).zfill(6)
            parent = parent.parent()
        return self.engine.get_default_target_code() or "000001"

    def _ensure_scenario_df(self):
        sc_type = self.combo_scenario.currentData()
        cur_code = self._get_current_code()
        last_code = getattr(self, "_last_code", None)
        if self.sim_df is None or getattr(self, "_last_sc_type", None) != sc_type or last_code != cur_code:
            self.sim_df = self.engine.generate_scenario_intraday_df(sc_type, code=cur_code)
            self._last_sc_type = sc_type
            self._last_code = cur_code
            self.slider_progress.setMaximum(len(self.sim_df) - 1)
        return self.sim_df

    def _on_run_full_backtest(self):
        """一键全天秒级回测"""
        cur_code = self._get_current_code()
        spec = self.engine.get_stock_ladder_spec(cur_code)
        issue_p = float(spec.get("issue_price", 0.0) or 0.0)
        if issue_p <= 0:
            try:
                from ats.new_stock_fetcher import NewStockFetcher
                ipo_dict = getattr(NewStockFetcher.get_instance(), '_cached_ipo_dict', {}) or {}
                if cur_code in ipo_dict:
                    issue_p = float(ipo_dict[cur_code].get("issue_price", 0.0) or 0.0)
            except Exception:
                pass
        float_mv = float(spec.get("float_mv_yi", 15.0))
        stock_name = spec.get("name", resolve_stock_name(cur_code))

        df = self._ensure_scenario_df()
        res = self.engine.run_full_day_backtest(cur_code, df)

        final_eval = res.get("final_evaluation", {})
        sigs = res.get("signals", [])
        logs = res.get("execution_logs", [])
        rem_ratio = res.get("remaining_ratio", 0.0)

        report = (
            f"=== ⚡ 【{cur_code} {stock_name}】全天分时模拟回测报告 ===\n"
            f"【情景选择】: {self.combo_scenario.currentText()}\n"
            f"【开盘基准】: {res.get('open_price', 0):.2f} 元 | 发行价: {issue_p:.2f} 元\n"
            f"【收盘价格】: {final_eval.get('price', 0):.2f} 元 (较开盘 {final_eval.get('gain_from_open', 0):+.1f}% | 较发行价 {final_eval.get('gain_from_issue', 0):+.1f}%)\n"
            f"【全天最高】: {final_eval.get('high_price', 0):.2f} 元 | 最低: {final_eval.get('low_price', 0):.2f} 元 | VWAP均价: {final_eval.get('vwap', 0):.2f} 元\n"
            f"【全天换手】: {final_eval.get('turnover_rate', 0):.1f}% | 成交金额: {final_eval.get('amount_yi', 0):.2f} 亿元\n"
            f"【资金强度】: {final_eval.get('intensity_ratio', 0):.2f}x (流通市值{float_mv:.2f}亿) | 锁仓比例: {final_eval.get('close_high_ratio', 1)*100:.1f}%\n"
            f"--------------------------------------------------\n"
            f"【🏆 15:00 最终综合评分】: {final_eval.get('total_weighted_score', 0):.2f} 分 (满分10分)\n"
            f"【🎯 最终形态分类】: 【{final_eval.get('pattern', '--')}】\n"
            f"【💡 次日 T+1 操作建议】: {final_eval.get('t1_advice', '--')}\n"
            f"【📦 持仓管理状态】: 剩余持仓比例 {rem_ratio*100:.0f}%\n"
            f"--------------------------------------------------\n"
            f"【📋 实操执行诊断】:\n{final_eval.get('action_execution_text', '')}\n"
        )
        self.txt_backtest_report.setText(report)

        # 填充买卖点表格
        self.table_sim_signals.setRowCount(len(sigs))
        for r, s in enumerate(sigs):
            pct_str = f"{getattr(s, 'sell_ratio', 0.5)*100:.0f}%"
            sugg_p = getattr(s, 'suggested_price', s.price)
            it_t = QTableWidgetItem(s.timestamp)
            it_act = QTableWidgetItem("🔴 卖出")
            it_act.setForeground(QColor("#ff5555"))
            it_act.setFont(QFont("Arial", 9, QFont.Weight.Bold))
            it_p = QTableWidgetItem(f"{s.price:.2f}元 (挂单:{sugg_p:.2f})")
            it_p.setForeground(QColor("#ffd700"))
            it_rt = QTableWidgetItem(pct_str)
            it_rt.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
            it_rs = QTableWidgetItem(s.reason)
            it_rs.setToolTip(s.reason)

            self.table_sim_signals.setItem(r, 0, it_t)
            self.table_sim_signals.setItem(r, 1, it_act)
            self.table_sim_signals.setItem(r, 2, it_p)
            self.table_sim_signals.setItem(r, 3, it_rt)
            self.table_sim_signals.setItem(r, 4, it_rs)

        self.table_sim_signals.resizeRowsToContents()
        self.current_frame_idx = len(df) - 1
        self.slider_progress.setValue(self.current_frame_idx)
        total_bars = len(df)
        self.lbl_replay_status.setText(f"⏱️ 回测完成: {total_bars} / {total_bars} 分钟 (15:00 收盘)")

    def _on_toggle_play(self):
        if self.replay_timer.isActive():
            self.replay_timer.stop()
            self.btn_play.setText("▶️ 继续回放")
            self.btn_play.setStyleSheet("background-color: #1e3a24; color: #00ff88; font-weight: bold; padding: 5px 14px;")
        else:
            self._ensure_scenario_df()
            spd_text = self.combo_speed.currentText()
            interval = 50 if "20x" in spd_text else (100 if "10x" in spd_text else (200 if "5x" in spd_text else 800))
            self.replay_timer.setInterval(interval)
            self.replay_timer.start()
            self.btn_play.setText("⏸️ 暂停回放")
            self.btn_play.setStyleSheet("background-color: #3a2e1e; color: #ffd700; font-weight: bold; padding: 5px 14px;")

    def _on_reset_replay(self):
        self.replay_timer.stop()
        self.current_frame_idx = 0
        self.slider_progress.setValue(0)
        self.btn_play.setText("▶️ 分时动态逐帧回放")
        total_bars = len(self.sim_df) if self.sim_df is not None else 253
        self.lbl_replay_status.setText(f"⏱️ 回放进度: 0 / {total_bars} 分钟 (已重置)")
        self.engine.reset_state(self._get_current_code())
        self.table_sim_signals.setRowCount(0)
        self.txt_backtest_report.clear()

    def _on_slider_moved(self, val):
        self.current_frame_idx = val
        self._render_frame(val)

    def _on_replay_step(self):
        df = self._ensure_scenario_df()
        if self.current_frame_idx >= len(df):
            self.replay_timer.stop()
            self.btn_play.setText("▶️ 重新回放")
            self.lbl_replay_status.setText("⏱️ 全天回放完毕 (15:00)")
            return

        self._render_frame(self.current_frame_idx)
        self.current_frame_idx += 1
        self.slider_progress.setValue(self.current_frame_idx)

    def _render_frame(self, frame_idx: int):
        df = self._ensure_scenario_df()
        if frame_idx >= len(df):
            return
        row = df.iloc[frame_idx]
        t_str = row["time"]
        self.lbl_replay_status.setText(f"⏱️ 回放时间: {t_str} ({frame_idx+1}/{len(df)} 分钟) | 价格: {row['close']:.2f}元")
        self.tick_emitted_signal.emit(row.to_dict())


if __name__ == "__main__":
    import signal
    signal.signal(signal.SIGINT, signal.SIG_DFL)
    from PyQt6.QtWidgets import QApplication
    app = QApplication(sys.argv)
    app.setQuitOnLastWindowClosed(True)
    apply_dark_theme(app)

    # 启用定时器周期唤醒 Python 解释器处理 Ctrl+C 信号
    sig_timer = QTimer()
    try:
        sig_timer.setTimerType(Qt.TimerType.CoarseTimer)
    except Exception:
        pass
    def _sig_tick():
        try:
            from power_mode_bridge import adaptive_interval_ms as _pmb_ms
            _want_ms = int(_pmb_ms(300, 1000, 3000))
            if sig_timer.interval() != _want_ms:
                sig_timer.setInterval(_want_ms)
        except Exception:
            pass
    sig_timer.timeout.connect(_sig_tick)
    sig_timer.start(300)

    engine = IntradayStrategyEngine.get_instance()
    default_code = engine.get_default_target_code() or "688826"
    win = PinzhunLadderStandaloneWindow(code=default_code)
    win.show()
    sys.exit(app.exec())
