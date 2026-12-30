# -*- coding: utf-8 -*-
"""
ats/ui/follow_strategy_manager_dialog.py
----------------------------------------
极限性能实盘跟单多日 VWAP 策略检测与信号处理 UI 管理器。

设计要点：
- 独立非模态顶层窗口（super().__init__(None)），支持边缘磁吸 + 置顶快捷键 T + 隐藏/关闭停表零消耗；
- 数据链路彻底绕开全市场 IPC 大宽表延迟：
  后台线程加载 tdd.get_tdx_Exp_day_to_df (两段式) + RAMDisk minute_kline_cache.pkl / sina_MultiIndex_data.h5
  + TDXConnectionPoolFactory 1~5s 批量 Quotes 直连迭代；
- FollowPositionsTableModel(QAbstractTableModel) 差量发射 dataChanged，杜绝全表重建与滚动跳动；
- 内嵌原生 QPainter 双副图 MiniMultiDayVWAPWidget（主图多日分时+VW/3V/5V/20V+支撑阻力+黄圈；副图量能+OBV30/MAOBV30）；
- 绝不自动向券商下单，所有成交均为人工一键确认核销并写入跟单纪律审计日志。
"""

from __future__ import annotations

import datetime
import json
import logging
import os
import sys
import tempfile
import threading
import time
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

from PyQt6.QtCore import (
    QAbstractTableModel,
    QEvent,
    QModelIndex,
    QPointF,
    QRect,
    QRectF,
    Qt,
    QTimer,
    pyqtSignal,
)
from PyQt6.QtGui import QBrush, QColor, QFont, QPainter, QPen, QPolygonF
from PyQt6.QtWidgets import (
    QAbstractItemView,
    QApplication,
    QCheckBox,
    QComboBox,
    QDialog,
    QDoubleSpinBox,
    QFileDialog,
    QFormLayout,
    QHBoxLayout,
    QHeaderView,
    QInputDialog,
    QLabel,
    QLineEdit,
    QMenu,
    QMessageBox,
    QPushButton,
    QSpinBox,
    QSplitter,
    QTableView,
    QTableWidget,
    QTableWidgetItem,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)

from ats.execution_follow.contracts import (
    ACT_BUY_TRIGGER,
    ACT_EXIT_ALL,
    ACT_REDUCE_33,
    ACT_REDUCE_50,
    PHASE_EXIT_URGENT,
    PHASE_EXIT_URGENT_RESIDUAL,
    PHASE_REDUCED_1,
    PHASE_T0_LOCKED,
    URG_P0,
    URG_P1,
    FollowPositionState,
    MultiDayVWAPFeatures,
    StrategySignal,
    norm_code6,
    resolve_cn_stock_name,
)
from ats.execution_follow.feature_engine import IncrementalVWAPFeatureEngine
from ats.execution_follow.position_manager import (
    DisciplineEscalator,
    FollowPositionManager,
)
from ats.execution_follow.ramdisk_tdx_feed import RamdiskTdxDataFeed
from ats.execution_follow.replay_evaluator import (
    run_pendulum_escape_watchlist_replay,
    run_replay_scorecard,
)
from ats.execution_follow.strategy_base import StrategyRegistry, get_strategy_registry
from tk_gui_modules.window_opacity import set_window_opacity_safe

logger = logging.getLogger("ats.follow_strategy_ui")

_COLS = [
    "策略", "代码", "名称", "总仓/可卖", "成本/现价", "浮盈%",
    "日线定位", "VW/3V/5V/20V", "量·换手·OBV", "仓位阶段",
    "机械指令/建议股数", "防守红线", "拖延代价",
]

_PHASE_LABEL = {
    "WATCHING": "观察池",
    "T0_LOCKED": "🔒T+0锁定",
    "HOLDING": "持有中",
    "REDUCED_1": "已减仓1次",
    "EXIT_URGENT": "🔴急需清仓",
    "EXIT_URGENT_RESIDUAL": "🔴尾仓未清!",
    "CLOSED": "已清仓",
}

_ZONE_LABEL = {
    "LOW_REVERSAL": "🟢低位拐点",
    "MID_TREND": "中继趋势",
    "HIGH_EXHAUSTION": "🟠高位力竭",
    "BEAR_PRESSURE": "🔴空头压制",
    "UNKNOWN": "-",
}


_CHART_MODES: Tuple[str, ...] = ("1d", "3d", "5d", "10d", "20d", "day")
_CHART_MODE_LABELS: Dict[str, str] = {
    "1d": "当日", "3d": "3日", "5d": "5日", "10d": "10日", "20d": "20日", "day": "日线",
}


def _is_pytest() -> bool:
    return bool(os.environ.get("PYTEST_CURRENT_TEST") or "pytest" in sys.modules)


def _layout_config_path() -> Path:
    if _is_pytest():
        return Path(tempfile.gettempdir()) / "ats_test_follow_strategy_layout.json"
    try:
        from sys_utils import get_app_root, get_conf_path
        return Path(get_conf_path("follow_strategy_ui_layout.json", get_app_root()))
    except Exception:
        return Path(tempfile.gettempdir()) / "follow_strategy_ui_layout.json"


def _format_follow_dock_window_title(total_cnt: int, p0: int, p1: int, buy: int) -> str:
    """按 magnetic_dock._handle_caption 规范格式化跟单策略标题，驱动磁吸把手实时显示统计摘要。"""
    return f"⚡ 实盘跟单策略 | 🔴清{int(p0)} 🟡减{int(p1)} 🟢买{int(buy)} (共 {int(total_cnt)} 只)"


def should_auto_open_follow_strategy(layout_path: Optional[str | Path] = None) -> bool:
    """读取跟单策略窗口持久化开关：仅当上次退出 ATS 时仍保持打开/磁吸态才自动随 ATS 启动。"""
    path = Path(layout_path) if layout_path else _layout_config_path()
    try:
        if not path.is_file():
            return False
        data = json.loads(path.read_text(encoding="utf-8"))
        return bool(data.get("is_open", False)) if isinstance(data, dict) else False
    except Exception:
        return False


# ── 1. 差量表格模型（绝不全表 reset 跳滚动条）──────────────────────────────────
class FollowPositionsTableModel(QAbstractTableModel):
    """基于行级指纹比对的极速差量表格模型。"""

    def __init__(self, parent=None):
        super().__init__(parent)
        self._rows: List[Dict[str, Any]] = []
        self._codes: List[str] = []

    def rowCount(self, parent: QModelIndex = QModelIndex()) -> int:  # noqa: N802
        return 0 if parent.isValid() else len(self._rows)

    def columnCount(self, parent: QModelIndex = QModelIndex()) -> int:  # noqa: N802
        return 0 if parent.isValid() else len(_COLS)

    def headerData(self, section: int, orientation: Qt.Orientation, role: int = Qt.ItemDataRole.DisplayRole):  # noqa: N802
        if role == Qt.ItemDataRole.DisplayRole and orientation == Qt.Orientation.Horizontal:
            if 0 <= section < len(_COLS):
                return _COLS[section]
        return None

    def update_rows(self, new_rows: List[Dict[str, Any]]) -> None:
        new_codes = [str(r.get("code", "")) for r in new_rows]
        if new_codes != self._codes:
            self.beginResetModel()
            self._rows = list(new_rows)
            self._codes = new_codes
            self.endResetModel()
            return
        for row_idx, (old_r, new_r) in enumerate(zip(self._rows, new_rows)):
            if old_r != new_r:
                self._rows[row_idx] = new_r
                self.dataChanged.emit(
                    self.index(row_idx, 0),
                    self.index(row_idx, len(_COLS) - 1),
                )

    def get_row(self, row: int) -> Optional[Dict[str, Any]]:
        if 0 <= row < len(self._rows):
            return self._rows[row]
        return None

    def find_row_by_code(self, code: str) -> int:
        c6 = norm_code6(code)
        try:
            return self._codes.index(c6)
        except ValueError:
            return -1

    def data(self, index: QModelIndex, role: int = Qt.ItemDataRole.DisplayRole):
        if not index.isValid():
            return None
        r = self._rows[index.row()]
        c = index.column()

        if role == Qt.ItemDataRole.DisplayRole:
            keys = (
                "strategy_name", "code", "name", "shares_text", "price_text", "pnl_text",
                "daily_text", "vwap_text", "vol_obv_text", "phase_text",
                "action_text", "inval_text", "delay_text",
            )
            return r.get(keys[c], "")

        if role == Qt.ItemDataRole.TextAlignmentRole:
            if c in (1, 3, 4, 5, 11, 12):
                return int(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
            return int(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)

        if role == Qt.ItemDataRole.ForegroundRole:
            urg = r.get("urgency", "")
            phase = r.get("phase", "")
            pnl = float(r.get("pnl_pct", 0.0) or 0.0)
            if c == 5:
                return QColor("#ff5252" if pnl > 0 else ("#00e676" if pnl < 0 else "#cbd5e1"))
            if c in (9, 10, 12):
                if phase == PHASE_EXIT_URGENT_RESIDUAL or urg == URG_P0:
                    return QColor("#ff5252")
                if urg == URG_P1:
                    return QColor("#ffd54f")
                if r.get("action") == ACT_BUY_TRIGGER:
                    return QColor("#00e676")
            if c == 8 and r.get("obv_below_maobv"):
                return QColor("#fbbf24")
            return QColor("#e2e8f0")

        if role == Qt.ItemDataRole.BackgroundRole:
            phase = r.get("phase", "")
            if phase == PHASE_EXIT_URGENT_RESIDUAL:
                return QColor("#3f1515")
            if phase == PHASE_EXIT_URGENT:
                return QColor("#2f1616")
            return None

        if role == Qt.ItemDataRole.ToolTipRole:
            return str(r.get("reason_cn", "") or "")
        return None


# ── 2. 原生极速 QPainter 多日分时 VWAP + 量能/OBV(30) 双副图 ───────────────────
class MiniMultiDayVWAPWidget(QWidget):
    """
    极速原生 QPainter 双副图（< 8ms 重绘，零对象泄漏）：
    - 主图：每日振幅黄框 + 多空底色带 + 滚动 VW/3V/5V/20V 曲线 + 买卖点防重叠胶囊/破位箭头 + 防重叠右轴
    - 副图：红绿成交量柱 + OBV(30)/MAOBV(30) 红绿强弱填充
    - 交互（类通达信）：鼠标滚轮以光标为中心放大/缩小、左键拖拽平移、右键/0键复原全视口、双击放大(X)、悬停十字准线
    """

    double_clicked = pyqtSignal()

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setMinimumHeight(230)
        self.setMouseTracking(True)
        self.setFocusPolicy(Qt.FocusPolicy.WheelFocus)
        self._payload: Dict[str, Any] = {}
        self._cost_price: float = 0.0
        self._inval_price: float = 0.0
        self._hover_idx: int = -1       # 相对于全局序列的索引
        self._hover_pos: Optional[QPointF] = None
        self._crosshair_locked: bool = False
        self._crosshair_idx: int = -1
        self._press_pos: Optional[QPointF] = None
        self._press_dragged: bool = False
        self._last_hover_ts: float = 0.0
        self._last_hover_pt: Optional[QPointF] = None
        self._view_start: int = 0
        self._view_end: int = 0         # 开区间 [view_start, view_end)
        self._is_panning: bool = False
        self._pan_start_x: float = 0.0
        self._pan_orig_start: int = 0
        self._pan_orig_end: int = 0
        self._last_code: str = ""
        self._last_period_key: str = ""
        self._period_label: str = ""
        self._last_zoom_banner: str = ""
        self._summary_banner: str = ""
        self._geom_cache: Tuple[float, float, int, int, int] = (10.0, 100.0, 0, 0, 0)  # (left, plot_w, vs, ve, total_n)
        self._plot_metrics: Dict[str, float] = {}

    def set_summary_banner(self, text: str) -> None:
        self._summary_banner = str(text or "")
        self.update()

    def set_payload(
        self,
        payload: Dict[str, Any],
        *,
        cost_price: float = 0.0,
        inval_price: float = 0.0,
        period_key: str = "",
    ) -> None:
        new_pl = payload or {}
        new_code = str(new_pl.get("code", "") or "")
        new_period = str(period_key or new_pl.get("chart_mode") or f"d{new_pl.get('days_count', 0)}")
        prices = new_pl.get("prices") or []
        n = len(prices)
        old_n = len(self._payload.get("prices") or [])
        was_full = (old_n > 0 and self._view_start <= 0 and self._view_end >= old_n)
        self._payload = new_pl
        self._cost_price = float(cost_price or 0.0)
        self._inval_price = float(inval_price or 0.0)
        days_cnt = int(new_pl.get("days_count", 0) or 0)
        self._period_label = _CHART_MODE_LABELS.get(new_period, f"{days_cnt}日" if days_cnt > 0 else "")

        if (
            new_code != self._last_code
            or new_period != self._last_period_key
            or old_n == 0
            or self._view_end <= self._view_start
            or was_full
        ):
            self._last_code = new_code
            self._last_period_key = new_period
            self._view_start = 0
            self._view_end = n
            self._hover_idx = -1
            self._crosshair_locked = False
            self._crosshair_idx = -1
        else:
            # 同股同周期实时刷新且用户主动放大时：保持当前缩放倍数，若贴近右端自动跟随新 bar
            vis = max(1, min(n, self._view_end - self._view_start))
            was_at_right = (self._view_end >= old_n - 2)
            if was_at_right or self._view_end > n:
                self._view_end = n
                self._view_start = max(0, n - vis)
            else:
                self._view_start = max(0, min(self._view_start, n - vis))
                self._view_end = min(n, self._view_start + vis)
        if self._hover_idx >= n:
            self._hover_idx = -1
        if self._crosshair_idx >= n:
            self._crosshair_idx = -1
            self._crosshair_locked = False
        self.update()

    def move_crosshair(self, step: int = 1) -> None:
        """对齐 SBC：左右方向键逐根移动十字查价线，缩放态越界自动平移视口。"""
        n = len(self._payload.get("prices") or [])
        if n <= 0:
            return
        vs = max(0, min(self._view_start, n - 1))
        ve = max(vs + 1, min(self._view_end or n, n))
        vis = ve - vs
        if not self._crosshair_locked or self._crosshair_idx < 0:
            self._crosshair_locked = True
            if vs <= self._hover_idx < ve:
                self._crosshair_idx = self._hover_idx
            else:
                self._crosshair_idx = ve - 1
        else:
            new_idx = max(0, min(n - 1, self._crosshair_idx + int(step)))
            self._crosshair_idx = new_idx
            if vis < n:
                if new_idx < vs:
                    self._view_start = new_idx
                    self._view_end = new_idx + vis
                elif new_idx >= ve:
                    self._view_end = new_idx + 1
                    self._view_start = max(0, self._view_end - vis)
        self._hover_idx = self._crosshair_idx
        self.update()

    def clear_crosshair_lock(self) -> None:
        self._crosshair_locked = False
        self._crosshair_idx = -1
        self.update()

    def reset_zoom(self) -> None:
        n = len(self._payload.get("prices") or [])
        self._view_start = 0
        self._view_end = n
        self._crosshair_locked = False
        self._crosshair_idx = -1
        self.update()

    def zoom_by(self, delta_y: int, anchor_ratio: float = 0.5) -> None:
        """通达信式按锚点缩放：delta_y > 0 放大（减少可视 bar 数），delta_y < 0 缩小（增加可视 bar 数）。"""
        n = len(self._payload.get("prices") or [])
        min_vis = 15 if self._payload.get("chart_mode") == "day" else 24
        if n <= min_vis:
            self._view_start = 0
            self._view_end = n
            self.update()
            return
        vs = max(0, min(self._view_start, n - 2))
        ve = max(vs + 2, min(self._view_end or n, n))
        cur_vis = ve - vs
        factor = 0.78 if delta_y > 0 else 1.28
        new_vis = int(round(cur_vis * factor))
        new_vis = max(min_vis, min(n, new_vis))
        if new_vis == cur_vis:
            return
        ratio = max(0.0, min(1.0, float(anchor_ratio)))
        anchor_idx = vs + cur_vis * ratio
        new_start = int(round(anchor_idx - new_vis * ratio))
        new_start = max(0, min(n - new_vis, new_start))
        self._view_start = new_start
        self._view_end = new_start + new_vis
        self.update()

    def wheelEvent(self, event) -> None:  # noqa: N802
        dy = event.angleDelta().y()
        if dy == 0:
            dy = event.pixelDelta().y()
        if dy != 0:
            left_pad, plot_w, _vs, _ve, _n = self._geom_cache
            x = event.position().x()
            ratio = (x - left_pad) / plot_w if plot_w > 10 else 0.5
            self.zoom_by(dy, anchor_ratio=ratio)
            event.accept()
            return
        super().wheelEvent(event)

    def mousePressEvent(self, event) -> None:  # noqa: N802
        if event.button() == Qt.MouseButton.RightButton:
            if self._crosshair_locked:
                self._crosshair_locked = False
                self._crosshair_idx = -1
            self.reset_zoom()
            event.accept()
            return
        if event.button() == Qt.MouseButton.LeftButton:
            pos = event.position()
            self._press_pos = QPointF(pos.x(), pos.y())
            self._press_dragged = False
            left_pad, plot_w, vs, ve, n = self._geom_cache
            if n > 0 and (ve - vs) < n and left_pad <= pos.x() <= left_pad + plot_w:
                self._is_panning = True
                self._pan_start_x = pos.x()
                self._pan_orig_start = vs
                self._pan_orig_end = ve
                self.setCursor(Qt.CursorShape.ClosedHandCursor)
                event.accept()
                return
            event.accept()
            return
        super().mousePressEvent(event)

    def mouseReleaseEvent(self, event) -> None:  # noqa: N802
        if event.button() == Qt.MouseButton.LeftButton:
            was_panning = self._is_panning
            self._is_panning = False
            pos = event.position()
            dragged = self._press_dragged
            if self._press_pos is not None:
                dx = pos.x() - self._press_pos.x()
                dy = pos.y() - self._press_pos.y()
                if (dx * dx + dy * dy) > 16.0:
                    dragged = True
            self._press_pos = None
            self._press_dragged = False
            if not dragged:
                left_pad, plot_w, vs, ve, n = self._geom_cache
                if n > 0 and plot_w > 10 and left_pad <= pos.x() <= left_pad + plot_w:
                    vis = max(1, ve - vs)
                    rel_idx = int(round((pos.x() - left_pad) / plot_w * max(0, vis - 1)))
                    hit_idx = max(vs, min(ve - 1, vs + rel_idx))
                    if self._crosshair_locked and self._crosshair_idx == hit_idx:
                        self._crosshair_locked = False
                        self._crosshair_idx = -1
                    else:
                        self._crosshair_locked = True
                        self._crosshair_idx = hit_idx
                        self._hover_idx = hit_idx
                        self._hover_pos = QPointF(pos.x(), pos.y())
                    self.setFocus()
                    self.update()
            if was_panning:
                self._update_cursor_for_pos(pos)
            event.accept()
            return
        super().mouseReleaseEvent(event)

    def _update_cursor_for_pos(self, pos: QPointF) -> None:
        m = self._plot_metrics
        if not m:
            self.setCursor(Qt.CursorShape.ArrowCursor)
            return
        in_x = m["left_pad"] <= pos.x() <= m["left_pad"] + m["plot_w"]
        in_y = m["top_pad"] <= pos.y() <= m["bot_top"] + m["bot_h"]
        if in_x and in_y:
            self.setCursor(Qt.CursorShape.CrossCursor)
        else:
            self.setCursor(Qt.CursorShape.ArrowCursor)

    def mouseDoubleClickEvent(self, event) -> None:  # noqa: N802
        if event.button() == Qt.MouseButton.LeftButton:
            self.double_clicked.emit()
            event.accept()
            return
        super().mouseDoubleClickEvent(event)

    def mouseMoveEvent(self, event) -> None:  # noqa: N802
        left_pad, plot_w, vs, ve, n = self._geom_cache
        vis = ve - vs
        pos = event.position()
        if self._press_pos is not None:
            dxp = pos.x() - self._press_pos.x()
            dyp = pos.y() - self._press_pos.y()
            if (dxp * dxp + dyp * dyp) > 16.0:
                self._press_dragged = True
        if self._is_panning and n > 0 and plot_w > 10:
            dx = pos.x() - self._pan_start_x
            shift_bars = int(round(-dx / plot_w * vis))
            new_s = max(0, min(n - vis, self._pan_orig_start + shift_bars))
            if new_s != self._view_start:
                self._view_start = new_s
                self._view_end = new_s + vis
                self.update()
            event.accept()
            return
        self._update_cursor_for_pos(pos)
        now_t = time.monotonic()
        moved_enough = (
            self._last_hover_pt is None
            or abs(pos.x() - self._last_hover_pt.x()) >= 2.0
            or abs(pos.y() - self._last_hover_pt.y()) >= 2.0
        )
        if not moved_enough or (self._last_hover_pt is not None and (now_t - self._last_hover_ts) < 0.030):
            return
        self._last_hover_ts = now_t
        self._last_hover_pt = QPointF(pos.x(), pos.y())
        self._hover_pos = QPointF(pos.x(), pos.y())
        if vis >= 2 and plot_w > 10:
            x = pos.x()
            if left_pad <= x <= left_pad + plot_w:
                idx = vs + int(round((x - left_pad) / plot_w * (vis - 1)))
                self._hover_idx = max(vs, min(ve - 1, idx))
                self.update()
            elif not self._crosshair_locked and self._hover_idx != -1:
                self._hover_idx = -1
                self.update()
        super().mouseMoveEvent(event)

    def leaveEvent(self, event) -> None:  # noqa: N802
        self._hover_pos = None
        self._last_hover_pt = None
        if not self._crosshair_locked:
            self._hover_idx = -1
        self.setCursor(Qt.CursorShape.ArrowCursor)
        self.update()
        super().leaveEvent(event)

    def _draw_crosshair_overlay(
        self,
        p: QPainter,
        left_pad: float,
        right_pad: float,
        plot_w: float,
        top_pad: float,
        top_h: float,
        split_y: float,
        bot_top: float,
        bot_h: float,
        hx: float,
        hy: float,
        axis_dt: str,
        cursor_px: float,
        o_min: float,
        o_max: float,
        *,
        title: str,
        time_val: str,
        rows: List[Tuple[str, str, str, str]],
    ) -> None:
        # 1. SBC 同款十字虚线
        p.setPen(QPen(QColor("#5c6b94"), 1.0, Qt.PenStyle.DashLine))
        p.drawLine(QPointF(hx, top_pad), QPointF(hx, bot_top + bot_h))
        if top_pad <= hy <= bot_top + bot_h:
            p.drawLine(QPointF(left_pad, hy), QPointF(left_pad + plot_w, hy))

        # 2. 右侧 Y 轴高亮价格/OBV 胶囊（对齐 SBC / TDX）
        if top_pad <= hy <= split_y - 2:
            tag_h = 17.0
            tag_y = max(top_pad, min(split_y - tag_h, hy - tag_h * 0.5))
            tag_rect = QRectF(left_pad + plot_w + 2.0, tag_y, max(58.0, right_pad - 6.0), tag_h)
            p.setPen(QPen(QColor("#00E5FF"), 1.2))
            p.setBrush(QBrush(QColor("#E2E8F0")))
            p.drawRoundedRect(tag_rect, 2.0, 2.0)
            p.setFont(QFont("Consolas", 8, QFont.Weight.Bold))
            p.setPen(QColor("#0F172A"))
            p.drawText(tag_rect, Qt.AlignmentFlag.AlignCenter, f"{cursor_px:.2f}")
        elif bot_top <= hy <= bot_top + bot_h and o_max > o_min:
            obv_val = o_max - ((hy - bot_top) / max(1.0, bot_h)) * (o_max - o_min)
            tag_h = 16.0
            tag_y = max(bot_top, min(bot_top + bot_h - tag_h, hy - tag_h * 0.5))
            tag_rect = QRectF(left_pad + plot_w + 2.0, tag_y, max(58.0, right_pad - 6.0), tag_h)
            p.setPen(QPen(QColor("#38bdf8"), 1.0))
            p.setBrush(QBrush(QColor("#0f2942")))
            p.drawRoundedRect(tag_rect, 2.0, 2.0)
            p.setFont(QFont("Consolas", 7, QFont.Weight.Bold))
            p.setPen(QColor("#bae6fd"))
            p.drawText(tag_rect, Qt.AlignmentFlag.AlignCenter, f"OBV {obv_val:,.0f}")

        # 3. X 轴时间/日期对齐胶囊
        if axis_dt:
            p.setFont(QFont("Consolas", 7, QFont.Weight.Bold))
            tw = max(58.0, p.fontMetrics().horizontalAdvance(axis_dt) + 12.0)
            tx = max(left_pad, min(left_pad + plot_w - tw, hx - tw * 0.5))
            dt_rect = QRectF(tx, split_y + 1.0, tw, 15.0)
            p.setPen(QPen(QColor("#8899bb"), 1.0))
            p.setBrush(QBrush(QColor("#181d2a")))
            p.drawRoundedRect(dt_rect, 2.0, 2.0)
            p.setPen(QColor("#ccddee"))
            p.drawText(dt_rect, Qt.AlignmentFlag.AlignCenter, axis_dt)

        # 4. 自动避让光标的 SBC 同款浮动详情 HUD 卡片
        if plot_w >= 320 and top_h >= 120 and rows:
            hud_w = 276.0
            hud_h = 24.0 + len(rows) * 16.0
            hud_x = (left_pad + 8.0) if hx > (left_pad + plot_w * 0.52) else (left_pad + plot_w - hud_w - 8.0)
            hud_y = top_pad + 18.0
            hud_rect = QRectF(hud_x, hud_y, hud_w, hud_h)
            p.setPen(QPen(QColor("#38bdf8"), 1.2))
            p.setBrush(QBrush(QColor(11, 14, 23, 228)))
            p.drawRoundedRect(hud_rect, 4.0, 4.0)
            p.setFont(QFont("Microsoft YaHei", 8, QFont.Weight.Bold))
            p.setPen(QColor("#FBBF24"))
            p.drawText(QRectF(hud_x + 8.0, hud_y + 3.0, hud_w - 16.0, 16.0), Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter, title)
            p.setFont(QFont("Consolas", 7))
            p.setPen(QColor("#94A3B8"))
            p.drawText(QRectF(hud_x + 8.0, hud_y + 3.0, hud_w - 16.0, 16.0), Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter, time_val)
            p.setFont(QFont("Consolas", 8))
            for idx_r, (l_txt, l_col, r_txt, r_col) in enumerate(rows):
                ry = hud_y + 22.0 + idx_r * 16.0
                p.setPen(QColor(l_col))
                p.drawText(QRectF(hud_x + 8.0, ry, 132.0, 15.0), Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter, l_txt)
                p.setPen(QColor(r_col))
                p.drawText(QRectF(hud_x + 140.0, ry, 128.0, 15.0), Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter, r_txt)

    @staticmethod
    def _draw_capsule(
        p: QPainter, x: float, y: float, text: str, bg: QColor, fg: QColor,
        border: Optional[QColor] = None,
        placed_rects: Optional[List[QRectF]] = None,
        top_limit: float = 24.0,
        bot_limit: float = 200.0,
        prefer_down: bool = False,
    ) -> None:
        fm = p.fontMetrics()
        tw = fm.horizontalAdvance(text) + 10
        th = fm.height() + 4
        cx = x
        cy = max(top_limit + th / 2.0, min(bot_limit - th / 2.0, y))
        rect = QRectF(cx - tw / 2.0, cy - th / 2.0, tw, th)
        if placed_rects is not None:
            step = th + 3.0
            for _ in range(5):
                hit = any(rect.adjusted(-2, -1, 2, 1).intersects(r) for r in placed_rects)
                if not hit:
                    break
                cy = cy + step if prefer_down else cy - step
                if cy < top_limit + th / 2.0 or cy > bot_limit - th / 2.0:
                    cy = y + (step if not prefer_down else -step)
                cy = max(top_limit + th / 2.0, min(bot_limit - th / 2.0, cy))
                rect = QRectF(cx - tw / 2.0, cy - th / 2.0, tw, th)
            placed_rects.append(rect)
        p.setPen(QPen(border, 1) if border is not None else Qt.PenStyle.NoPen)
        p.setBrush(QBrush(bg))
        p.drawRoundedRect(rect, 3.0, 3.0)
        p.setPen(fg)
        p.drawText(rect, Qt.AlignmentFlag.AlignCenter, text)

    def paintEvent(self, event) -> None:  # noqa: N802
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        w, h = self.width(), self.height()
        p.fillRect(0, 0, w, h, QColor("#0b1017"))

        all_prices = self._payload.get("prices") or []
        total_n = len(all_prices)
        if total_n < 2:
            p.setPen(QColor("#64748b"))
            p.drawText(self.rect(), Qt.AlignmentFlag.AlignCenter, "选择持仓/观察股后展示多日 VWAP (VW/3V/5V/20V) 与 OBV(30) 买卖点结构图")
            return

        # 解析当前缩放视口 [vs, ve)
        vs = max(0, min(self._view_start, total_n - 2))
        ve = max(vs + 2, min(self._view_end if self._view_end > 0 else total_n, total_n))
        prices = all_prices[vs:ve]
        n = len(prices)

        def _slice(seq: List[Any]) -> List[Any]:
            return seq[vs:ve] if len(seq) == total_n else []

        vwaps = _slice(self._payload.get("vwaps") or [])
        v3_curve = _slice(self._payload.get("v3_curve") or [])
        v5_curve = _slice(self._payload.get("v5_curve") or [])
        v20_curve = _slice(self._payload.get("v20_curve") or [])
        volumes = _slice(self._payload.get("volumes") or [])
        obvs = _slice(self._payload.get("obvs") or [])
        maobvs = _slice(self._payload.get("maobvs") or [])
        dates = _slice(self._payload.get("dates") or [])
        hhmms = _slice(self._payload.get("hhmms") or [])
        day_boxes = self._payload.get("day_boxes") or []
        chart_signals = self._payload.get("chart_signals") or []
        trend_arrows = self._payload.get("trend_arrows") or []

        left_pad, right_pad, top_pad, bot_pad = 10, 96, 26, 14
        plot_w = max(60, w - left_pad - right_pad)
        split_y = int(h * 0.71)
        top_h = max(60, split_y - top_pad - 6)
        bot_top = split_y + 18
        bot_h = max(28, h - bot_top - bot_pad)
        self._geom_cache = (float(left_pad), float(plot_w), vs, ve, total_n)
        self._plot_metrics = {
            "left_pad": float(left_pad),
            "right_pad": float(right_pad),
            "plot_w": float(plot_w),
            "top_pad": float(top_pad),
            "top_h": float(top_h),
            "split_y": float(split_y),
            "bot_top": float(bot_top),
            "bot_h": float(bot_h),
            "y_min": 0.0,
            "y_max": 0.0,
            "o_min": 0.0,
            "o_max": 0.0,
        }

        # Y 轴严格按当前可视区间自适应拉伸（放大后局部波形极具张力）
        y_vals = list(prices)
        for seq in (vwaps, v3_curve, v5_curve, v20_curve):
            y_vals.extend(v for v in seq if v > 0)
        is_zoomed = (n < total_n)
        if not is_zoomed:
            for k in ("v3", "v5", "v20", "support_today", "resist_today"):
                fv = float(self._payload.get(k, 0.0) or 0.0)
                if fv > 0:
                    y_vals.append(fv)
            if self._cost_price > 0:
                y_vals.append(self._cost_price)
            if self._inval_price > 0:
                y_vals.append(self._inval_price)
        y_min = min(y_vals)
        y_max = max(y_vals)
        if y_max <= y_min:
            y_max = y_min * 1.02 + 0.01
        pad = (y_max - y_min) * 0.08
        y_min -= pad
        y_max += pad

        def _x(i: int) -> float:
            return left_pad + (i / max(1, n - 1)) * plot_w

        def _yt(v: float) -> float:
            return top_pad + (1.0 - (v - y_min) / (y_max - y_min)) * top_h

        # ── 日线 K 线专属渲染分支（chart_mode == "day"）──────────────────────────
        if self._payload.get("chart_mode") == "day":
            self._paint_daily_kline(p, w, h, vs, ve, total_n)
            return

        # 1. 每日振幅黄框 & X 轴日期标签（裁剪到当前视口）
        p.setFont(QFont("Microsoft YaHei", 8))
        for s_i, e_i, d_s, d_hi, d_lo in day_boxes:
            cs, ce = max(vs, s_i), min(ve - 1, e_i)
            if cs > ce:
                continue
            x0, x1 = _x(cs - vs), _x(ce - vs)
            y0 = max(top_pad, min(split_y - 4, _yt(d_hi)))
            y1 = max(top_pad, min(split_y - 4, _yt(d_lo)))
            p.setPen(QPen(QColor(234, 179, 8, 95), 1, Qt.PenStyle.SolidLine))
            p.setBrush(QBrush(QColor(234, 179, 8, 12)))
            p.drawRect(QRectF(x0, y0, max(2.0, x1 - x0), max(2.0, y1 - y0)))
            p.setPen(QColor("#94a3b8"))
            label_d = d_s[5:] if len(d_s) >= 10 else d_s
            p.drawText(QRectF(x0, split_y + 1, max(36.0, x1 - x0), 15), Qt.AlignmentFlag.AlignCenter, label_d)

        p.setPen(QPen(QColor("#1e293b"), 1))
        p.drawLine(QPointF(left_pad, split_y), QPointF(left_pad + plot_w, split_y))

        # 2. 多空底色填充（价格 vs VWAP）
        if len(vwaps) == n:
            for i in range(1, n):
                if len(dates) == n and dates[i] != dates[i - 1]:
                    continue
                if vwaps[i - 1] <= 0 or vwaps[i] <= 0:
                    continue
                poly = QPolygonF([
                    QPointF(_x(i - 1), _yt(prices[i - 1])),
                    QPointF(_x(i), _yt(prices[i])),
                    QPointF(_x(i), _yt(vwaps[i])),
                    QPointF(_x(i - 1), _yt(vwaps[i - 1])),
                ])
                p.setBrush(QBrush(QColor(16, 185, 129, 34) if prices[i] >= vwaps[i] else QColor(239, 68, 68, 38)))
                p.setPen(Qt.PenStyle.NoPen)
                p.drawPolygon(poly)

        # 3. 成本线 / 防守红线 / 日线支撑阻力虚线
        def _hline(val: float, color: str, style=Qt.PenStyle.DashLine, width: float = 1.0):
            if val <= 0 or not (y_min <= val <= y_max):
                return
            yy = _yt(val)
            p.setPen(QPen(QColor(color), width, style))
            p.drawLine(QPointF(left_pad, yy), QPointF(left_pad + plot_w, yy))

        _hline(float(self._payload.get("support_today", 0.0) or 0.0), "#38bdf8", Qt.PenStyle.DotLine, 1.0)
        _hline(float(self._payload.get("resist_today", 0.0) or 0.0), "#f97316", Qt.PenStyle.DotLine, 1.0)
        _hline(self._cost_price, "#facc15", Qt.PenStyle.DashLine, 1.2)
        _hline(self._inval_price, "#ef4444", Qt.PenStyle.DashDotLine, 1.3)

        # 4. 滚动多日 VWAP 曲线
        def _draw_curve(seq: List[float], color: str, width: float, style=Qt.PenStyle.SolidLine, break_days: bool = False):
            if len(seq) != n:
                return
            p.setPen(QPen(QColor(color), width, style))
            for i in range(1, n):
                if break_days and len(dates) == n and dates[i] != dates[i - 1]:
                    continue
                if seq[i - 1] > 0 and seq[i] > 0:
                    p.drawLine(QPointF(_x(i - 1), _yt(seq[i - 1])), QPointF(_x(i), _yt(seq[i])))

        _draw_curve(v20_curve, "#22c55e", 1.2, Qt.PenStyle.SolidLine)
        _draw_curve(v5_curve, "#cbd5e1", 1.1, Qt.PenStyle.DashLine)
        _draw_curve(v3_curve, "#c084fc", 1.5, Qt.PenStyle.SolidLine)
        _draw_curve(vwaps, "#f59e0b", 1.4, Qt.PenStyle.SolidLine, break_days=True)
        _draw_curve(prices, "#f8fafc", 1.6, Qt.PenStyle.SolidLine)

        # 5. 破位下压斜箭头（视口内裁剪）
        for fi, fpx, ti, tpx in trend_arrows:
            if vs <= fi < ve and vs <= ti < ve:
                p0 = QPointF(_x(fi - vs), _yt(fpx))
                p1 = QPointF(_x(ti - vs), _yt(tpx))
                p.setPen(QPen(QColor("#f59e0b"), 2.0, Qt.PenStyle.SolidLine))
                p.drawLine(p0, p1)
                dx, dy = p1.x() - p0.x(), p1.y() - p0.y()
                dist = (dx * dx + dy * dy) ** 0.5
                if dist > 6:
                    ux, uy = dx / dist, dy / dist
                    left_pt = QPointF(p1.x() - ux * 8 - uy * 4, p1.y() - uy * 8 + ux * 4)
                    right_pt = QPointF(p1.x() - ux * 8 + uy * 4, p1.y() - uy * 8 - ux * 4)
                    p.setBrush(QBrush(QColor("#f59e0b")))
                    p.drawPolygon(QPolygonF([p1, left_pt, right_pt]))

        # 6. 醒目买卖点标记与防重叠文字胶囊
        p.setFont(QFont("Microsoft YaHei", 8, QFont.Weight.Bold))
        placed_rects: List[QRectF] = []
        for sig in chart_signals:
            g_idx = int(sig.get("idx", -1))
            if not (vs <= g_idx < ve):
                continue
            px = float(sig.get("price", 0.0) or 0.0)
            if px <= 0 or not (y_min <= px <= y_max):
                continue
            kind = str(sig.get("kind", ""))
            lbl = str(sig.get("label", ""))
            sx, sy = _x(g_idx - vs), _yt(px)
            if kind == "BUY_REAL":
                p.setPen(QPen(QColor("#ef4444"), 1.5))
                p.setBrush(QBrush(QColor(239, 68, 68, 220)))
                p.drawEllipse(QPointF(sx, sy), 4.0, 4.0)
                self._draw_capsule(p, sx, sy - 16, lbl, QColor("#7f1d1d"), QColor("#fecaca"), QColor("#ef4444"), placed_rects, top_pad, split_y - 6)
            elif kind == "BUY_SIG":
                tri = QPolygonF([QPointF(sx, sy + 2), QPointF(sx - 5, sy + 11), QPointF(sx + 5, sy + 11)])
                p.setPen(Qt.PenStyle.NoPen)
                p.setBrush(QBrush(QColor("#10b981")))
                p.drawPolygon(tri)
                self._draw_capsule(p, sx, sy + 22, lbl, QColor("#064e3b"), QColor("#a7f3d0"), QColor("#10b981"), placed_rects, top_pad, split_y - 6, prefer_down=True)
            elif kind == "REJECT":
                p.setPen(QPen(QColor("#facc15"), 2.0))
                p.setBrush(Qt.BrushStyle.NoBrush)
                p.drawEllipse(QPointF(sx, sy), 5.5, 5.5)
                self._draw_capsule(p, sx, sy - 16, lbl, QColor("#422006"), QColor("#fde047"), QColor("#facc15"), placed_rects, top_pad, split_y - 6)
            elif kind == "SELL_S1":
                p.setPen(QPen(QColor("#facc15"), 2.0))
                p.setBrush(QBrush(QColor(250, 204, 21, 90)))
                p.drawEllipse(QPointF(sx, sy), 6.0, 6.0)
                self._draw_capsule(p, sx, sy - 18, lbl, QColor("#713f12"), QColor("#fef08a"), QColor("#facc15"), placed_rects, top_pad, split_y - 6)
            elif kind == "SELL_S2":
                tri = QPolygonF([QPointF(sx, sy - 2), QPointF(sx - 6, sy - 12), QPointF(sx + 6, sy - 12)])
                p.setPen(Qt.PenStyle.NoPen)
                p.setBrush(QBrush(QColor("#ef4444")))
                p.drawPolygon(tri)
                self._draw_capsule(p, sx, sy - 22, lbl, QColor("#7f1d1d"), QColor("#ffffff"), QColor("#ef4444"), placed_rects, top_pad, split_y - 6)

        # 7. 右侧防重叠标签（最小纵间距 13px 错位排布）
        right_items: List[Tuple[float, str, str]] = []
        last_px = prices[-1]
        pct_vs_cost = ((last_px / self._cost_price - 1.0) * 100.0) if self._cost_price > 0 else 0.0
        right_items.append((_yt(last_px), f"现:{last_px:.2f}({pct_vs_cost:+.1f}%)" if self._cost_price > 0 else f"现:{last_px:.2f}", "#f8fafc"))
        if v3_curve and v3_curve[-1] > 0 and y_min <= v3_curve[-1] <= y_max:
            right_items.append((_yt(v3_curve[-1]), f"3V:{v3_curve[-1]:.2f}", "#c084fc"))
        if v5_curve and v5_curve[-1] > 0 and y_min <= v5_curve[-1] <= y_max:
            right_items.append((_yt(v5_curve[-1]), f"5V:{v5_curve[-1]:.2f}", "#cbd5e1"))
        if v20_curve and v20_curve[-1] > 0 and y_min <= v20_curve[-1] <= y_max:
            right_items.append((_yt(v20_curve[-1]), f"20V:{v20_curve[-1]:.2f}", "#22c55e"))
        if self._cost_price > 0 and y_min <= self._cost_price <= y_max:
            right_items.append((_yt(self._cost_price), f"成:{self._cost_price:.2f}", "#facc15"))
        if self._inval_price > 0 and y_min <= self._inval_price <= y_max:
            right_items.append((_yt(self._inval_price), f"红:{self._inval_price:.2f}", "#ef4444"))

        right_items.sort(key=lambda t: t[0])
        placed_ys: List[float] = []
        p.setFont(QFont("Consolas", 8))
        for raw_y, txt, col in right_items:
            py = max(top_pad + 8, min(split_y - 4, raw_y))
            if placed_ys and py - placed_ys[-1] < 13:
                py = min(split_y - 4, placed_ys[-1] + 13)
            placed_ys.append(py)
            p.setPen(QColor(col))
            p.drawText(int(left_pad + plot_w + 4), int(py + 4), txt)

        # 8. 副图：量能柱 + OBV(30)/MAOBV(30) 红绿强弱填充
        if volumes:
            vmax = max(volumes) if max(volumes) > 0 else 1.0
            bw = max(1.0, plot_w / max(1, n) * 0.72)
            for i, v in enumerate(volumes):
                up = (i == 0) or (prices[i] >= prices[i - 1])
                bar_h = (v / vmax) * (bot_h * 0.50)
                p.fillRect(
                    int(_x(i) - bw / 2),
                    int(bot_top + bot_h - bar_h),
                    max(1, int(bw)),
                    max(1, int(bar_h)),
                    QColor("#7f1d1d" if up else "#14532d"),
                )

        omin = 0.0
        omax = 0.0
        if len(obvs) == n:
            ob_all = list(obvs) + list(maobvs[:n])
            omin, omax = min(ob_all), max(ob_all)
            if omax <= omin:
                omax = omin + 1.0

            def _yb(val: float) -> float:
                return bot_top + (1.0 - (val - omin) / (omax - omin)) * bot_h

            if len(maobvs) == n:
                for i in range(1, n):
                    poly = QPolygonF([
                        QPointF(_x(i - 1), _yb(obvs[i - 1])),
                        QPointF(_x(i), _yb(obvs[i])),
                        QPointF(_x(i), _yb(maobvs[i])),
                        QPointF(_x(i - 1), _yb(maobvs[i - 1])),
                    ])
                    p.setBrush(QBrush(QColor(16, 185, 129, 34) if obvs[i] >= maobvs[i] else QColor(239, 68, 68, 34)))
                    p.setPen(Qt.PenStyle.NoPen)
                    p.drawPolygon(poly)
                p.setPen(QPen(QColor("#facc15"), 1.1))
                for i in range(1, n):
                    p.drawLine(QPointF(_x(i - 1), _yb(maobvs[i - 1])), QPointF(_x(i), _yb(maobvs[i])))
            p.setPen(QPen(QColor("#e2e8f0"), 1.25))
            for i in range(1, n):
                p.drawLine(QPointF(_x(i - 1), _yb(obvs[i - 1])), QPointF(_x(i), _yb(obvs[i])))
            p.setPen(QColor("#94a3b8"))
            p.setFont(QFont("Microsoft YaHei", 7))
            p.drawText(int(left_pad + plot_w + 4), int(bot_top + 12), "OBV(30)白")
            p.setPen(QColor("#facc15"))
            p.drawText(int(left_pad + plot_w + 4), int(bot_top + 26), "MAOBV黄")

        self._plot_metrics.update({
            "y_min": float(y_min),
            "y_max": float(y_max),
            "o_min": float(omin),
            "o_max": float(omax),
        })

        # 9. SBC 同款悬停/锁定十字准线、双轴胶囊与浮动详情 HUD
        p.setFont(QFont("Microsoft YaHei", 8))
        code = self._payload.get("code", "")
        name = resolve_cn_stock_name(code, self._payload.get("name", ""))
        active_idx = self._crosshair_idx if (self._crosshair_locked and vs <= self._crosshair_idx < ve) else self._hover_idx
        if vs <= active_idx < ve:
            hi = active_idx - vs
            hx = _x(hi)
            c_v = prices[hi]
            if self._crosshair_locked and (self._hover_pos is None or active_idx == self._crosshair_idx):
                hy = _yt(c_v)
            elif self._hover_pos is not None and top_pad <= self._hover_pos.y() <= bot_top + bot_h:
                hy = float(self._hover_pos.y())
            else:
                hy = _yt(c_v)
            if top_pad <= hy <= split_y - 2:
                cursor_px = y_max - ((hy - top_pad) / max(1.0, float(top_h))) * (y_max - y_min)
            else:
                cursor_px = c_v
            d_s = dates[hi][5:] if len(dates) == n and len(dates[hi]) >= 10 else ""
            hm_s = hhmms[hi] if len(hhmms) == n else ""
            axis_dt = f"{d_s} {hm_s}".strip()
            vw_v = vwaps[hi] if len(vwaps) == n else 0.0
            v3_v = v3_curve[hi] if len(v3_curve) == n else 0.0
            v5_v = v5_curve[hi] if len(v5_curve) == n else 0.0
            v20_v = v20_curve[hi] if len(v20_curve) == n else 0.0
            vol_v = volumes[hi] if len(volumes) == n else 0.0
            ob_ok = (len(obvs) == n and len(maobvs) == n and obvs[hi] >= maobvs[hi])
            ob_s = "OBV强" if ob_ok else "OBV弱"
            ref_base = self._cost_price if self._cost_price > 0 else (prices[0] if prices else c_v)
            d_chg = c_v - ref_base
            p_chg = ((c_v / ref_base - 1.0) * 100.0) if ref_base > 0 else 0.0
            disp_vw = ((c_v - vw_v) / max(1e-6, vw_v) * 100.0) if vw_v > 0 else 0.0
            pct_s = f" ({p_chg:+.2f}%)" if self._cost_price > 0 else ""
            cur_diff = ((cursor_px - c_v) / max(1e-6, c_v) * 100.0) if c_v > 0 else 0.0
            near_sig = next((s["reason"] for s in chart_signals if abs(int(s["idx"]) - active_idx) <= 2), "")
            period_tag = f" [{self._period_label}]" if self._period_label else ""
            banner = f"{code} {name}{period_tag} | {axis_dt} 价:{c_v:.2f}{pct_s} 光标:{cursor_px:.2f}({cur_diff:+.2f}%) VW:{vw_v:.2f} 3V:{v3_v:.2f} 5V:{v5_v:.2f} {ob_s}"
            if near_sig:
                banner += f"  ★{near_sig}"
            p.setPen(QColor("#fde047"))
            p.drawText(left_pad + 4, 17, banner)
            hud_rows: List[Tuple[str, str, str, str]] = [
                (f"现价:{c_v:.2f}", "#ff5252" if d_chg > 0 else ("#00e676" if d_chg < 0 else "#cbd5e1"),
                 f"均价:{vw_v:.2f}" if vw_v > 0 else "均价:--", "#f59e0b"),
                (f"涨跌:{p_chg:+.2f}%", "#ff5252" if d_chg > 0 else ("#00e676" if d_chg < 0 else "#cbd5e1"),
                 f"偏VW:{disp_vw:+.2f}%", "#ff5252" if disp_vw > 0 else "#00e676"),
                (f"光标:{cursor_px:.2f}", "#e2e8f0", f"量:{vol_v:,.0f}", "#cbd5e1"),
                (f"3V:{v3_v:.2f}" if v3_v > 0 else "3V:--", "#c084fc",
                 f"5V:{v5_v:.2f}" if v5_v > 0 else "5V:--", "#cbd5e1"),
                (f"20V:{v20_v:.2f}" if v20_v > 0 else "20V:--", "#22c55e",
                 f"OBV:{'强' if ob_ok else '弱'}", "#ff5252" if ob_ok else "#00e676"),
            ]
            if near_sig:
                hud_rows.append((f"信号:{str(near_sig)[:12]}", "#fde047", "", "#94a3b8"))
            self._draw_crosshair_overlay(
                p, left_pad, right_pad, plot_w, top_pad, top_h, split_y, bot_top, bot_h,
                hx, hy, axis_dt, cursor_px, omin, omax,
                title=f"{period_tag.strip() or '[分时]'} {code} {name} {'🔒' if self._crosshair_locked else ''}",
                time_val=axis_dt,
                rows=hud_rows,
            )
        else:
            turn = float(self._payload.get("turnover_pct", 0.0) or 0.0)
            vt = float(self._payload.get("virtual_turnover_ratio", 1.0) or 1.0)
            tds = int(self._payload.get("td_sell", 0) or 0)
            tdb = int(self._payload.get("td_buy", 0) or 0)
            rc = int(self._payload.get("vwap_reject_count", 0) or 0)
            lhc = int(self._payload.get("lower_high_count", 0) or 0)
            esc_sum = self._payload.get("escape_summary") or {}
            esc_cnt = int(esc_sum.get("count", 0) or 0)
            esc_txt = f"  逃逸:{esc_cnt}次" if esc_cnt > 0 else ""
            zoom_txt = f"  |  🔍视口:{n}/{total_n}根(拖拽平移·右键复原)" if is_zoomed else "  |  滚轮缩放·双击放大(X)"
            extra = f"  |  {self._summary_banner}" if self._summary_banner else ""
            period_tag = f" [{self._period_label}]" if self._period_label else ""
            badge = (
                f"{code} {name}{period_tag}  |  换手:{turn:.2f}%({vt:.2f}x)  受阻:{rc}  高点下移:{lhc}  TD买:{tdb} 卖:{tds}{esc_txt}"
                f"{extra}{zoom_txt}"
            )
            p.setPen(QColor("#cbd5e1"))
            p.drawText(left_pad + 4, 17, badge)

    def _paint_daily_kline(self, p: QPainter, w: int, h: int, vs: int, ve: int, total_n: int) -> None:
        def _slice(seq: List[Any]) -> List[Any]:
            return seq[vs:ve] if len(seq) == total_n else []

        dates = _slice(self._payload.get("dates") or [])
        opens = _slice(self._payload.get("opens") or [])
        highs = _slice(self._payload.get("highs") or [])
        lows = _slice(self._payload.get("lows") or [])
        closes = _slice(self._payload.get("prices") or [])
        ma5 = _slice(self._payload.get("ma5") or [])
        ma10 = _slice(self._payload.get("ma10") or [])
        ma20 = _slice(self._payload.get("ma20") or [])
        v5_curve = _slice(self._payload.get("v5_curve") or [])
        v20_curve = _slice(self._payload.get("v20_curve") or [])
        ch_up = _slice(self._payload.get("ch_upper") or [])
        ch_lo = _slice(self._payload.get("ch_lower") or [])
        volumes = _slice(self._payload.get("volumes") or [])
        obvs = _slice(self._payload.get("obvs") or [])
        maobvs = _slice(self._payload.get("maobvs") or [])
        td_buys = _slice(self._payload.get("td_buys") or [])
        td_sells = _slice(self._payload.get("td_sells") or [])
        turnovers = _slice(self._payload.get("turnovers") or [])
        chart_signals = self._payload.get("chart_signals") or []
        n = len(closes)
        if n < 2:
            return

        left_pad, right_pad, top_pad, bot_pad = 10, 96, 26, 14
        plot_w = max(60, w - left_pad - right_pad)
        split_y = int(h * 0.71)
        top_h = max(60, split_y - top_pad - 6)
        bot_top = split_y + 18
        bot_h = max(28, h - bot_top - bot_pad)
        self._geom_cache = (float(left_pad), float(plot_w), vs, ve, total_n)
        self._plot_metrics = {
            "left_pad": float(left_pad),
            "right_pad": float(right_pad),
            "plot_w": float(plot_w),
            "top_pad": float(top_pad),
            "top_h": float(top_h),
            "split_y": float(split_y),
            "bot_top": float(bot_top),
            "bot_h": float(bot_h),
            "y_min": 0.0,
            "y_max": 0.0,
            "o_min": 0.0,
            "o_max": 0.0,
        }

        y_vals = [v for v in highs if v > 0] + [v for v in lows if v > 0] + list(closes)
        for seq in (ma5, ma10, ma20, v20_curve):
            y_vals.extend(v for v in seq if v > 0)
        if self._cost_price > 0 and n == total_n:
            y_vals.append(self._cost_price)
        if self._inval_price > 0 and n == total_n:
            y_vals.append(self._inval_price)
        y_min = min(y_vals)
        y_max = max(y_vals)
        if y_max <= y_min:
            y_max = y_min * 1.02 + 0.01
        pad = (y_max - y_min) * 0.09
        y_min -= pad
        y_max += pad

        def _x(i: int) -> float:
            return left_pad + (i / max(1, n - 1)) * plot_w

        def _yt(v: float) -> float:
            return top_pad + (1.0 - (v - y_min) / (y_max - y_min)) * top_h

        # 日期刻度 & 分隔线
        p.setPen(QPen(QColor("#1e293b"), 1))
        p.drawLine(QPointF(left_pad, split_y), QPointF(left_pad + plot_w, split_y))
        step_lbl = max(1, n // 7)
        p.setFont(QFont("Microsoft YaHei", 8))
        p.setPen(QColor("#94a3b8"))
        for i in range(0, n, step_lbl):
            ds = dates[i][5:] if len(dates) == n and len(dates[i]) >= 10 else ""
            if ds:
                p.drawText(QRectF(_x(i) - 22, split_y + 1, 44, 15), Qt.AlignmentFlag.AlignCenter, ds)

        # 成本线 / 防守红线
        for val, col, st in ((self._cost_price, "#facc15", Qt.PenStyle.DashLine), (self._inval_price, "#ef4444", Qt.PenStyle.DashDotLine)):
            if val > 0 and y_min <= val <= y_max:
                p.setPen(QPen(QColor(col), 1.2, st))
                p.drawLine(QPointF(left_pad, _yt(val)), QPointF(left_pad + plot_w, _yt(val)))

        # 通道上下轨虚线
        def _line(seq: List[float], color: str, width: float, style=Qt.PenStyle.SolidLine):
            if len(seq) != n:
                return
            p.setPen(QPen(QColor(color), width, style))
            for i in range(1, n):
                if seq[i - 1] > 0 and seq[i] > 0:
                    p.drawLine(QPointF(_x(i - 1), _yt(seq[i - 1])), QPointF(_x(i), _yt(seq[i])))

        _line(ch_up, "#f97316", 1.0, Qt.PenStyle.DotLine)
        _line(ch_lo, "#38bdf8", 1.0, Qt.PenStyle.DotLine)

        # 阴阳 K 线
        cw = max(2.0, min(14.0, plot_w / max(1, n) * 0.65))
        for i in range(n):
            op = opens[i] if len(opens) == n else closes[i]
            hi = highs[i] if len(highs) == n else max(op, closes[i])
            lo = lows[i] if len(lows) == n else min(op, closes[i])
            cl = closes[i]
            is_up = cl >= op
            col = QColor("#ef4444" if is_up else "#22c55e")
            xc = _x(i)
            p.setPen(QPen(col, 1.0))
            p.drawLine(QPointF(xc, _yt(hi)), QPointF(xc, _yt(lo)))
            yt_top = _yt(max(op, cl))
            yt_bot = _yt(min(op, cl))
            bh = max(1.5, yt_bot - yt_top)
            p.setBrush(QBrush(col) if not is_up else QBrush(QColor("#0b1017")))
            p.drawRect(QRectF(xc - cw / 2.0, yt_top, cw, bh))

        # MA5/MA10/MA20/20V
        _line(ma5, "#f8fafc", 1.2)
        _line(ma10, "#facc15", 1.1)
        _line(ma20, "#c084fc", 1.2)
        _line(v20_curve, "#10b981", 1.3, Qt.PenStyle.DashLine)

        # 九转与持仓 [B 成本] 胶囊
        placed_rects: List[QRectF] = []
        p.setFont(QFont("Microsoft YaHei", 8, QFont.Weight.Bold))
        for sig in chart_signals:
            g_idx = int(sig.get("idx", -1))
            if not (vs <= g_idx < ve):
                continue
            px = float(sig.get("price", 0.0) or 0.0)
            if px <= 0 or not (y_min <= px <= y_max):
                continue
            sx, sy = _x(g_idx - vs), _yt(px)
            kind = str(sig.get("kind", ""))
            lbl = str(sig.get("label", ""))
            if kind == "BUY_REAL":
                self._draw_capsule(p, sx, sy - 16, lbl, QColor("#7f1d1d"), QColor("#fecaca"), QColor("#ef4444"), placed_rects, top_pad, split_y - 6)
            elif kind == "SELL_S1":
                self._draw_capsule(p, sx, sy - 14, lbl, QColor("#713f12"), QColor("#fde047"), QColor("#facc15"), placed_rects, top_pad, split_y - 6)
            elif kind == "BUY_SIG":
                self._draw_capsule(p, sx, sy + 14, lbl, QColor("#064e3b"), QColor("#a7f3d0"), QColor("#10b981"), placed_rects, top_pad, split_y - 6, prefer_down=True)
            elif kind == "SELL_S2":
                self._draw_capsule(p, sx, sy - 16, lbl, QColor("#7f1d1d"), QColor("#ffffff"), QColor("#ef4444"), placed_rects, top_pad, split_y - 6)

        # 右侧防重叠标签
        r_items: List[Tuple[float, str, str]] = []
        lc = closes[-1]
        pct_c = ((lc / self._cost_price - 1.0) * 100.0) if self._cost_price > 0 else 0.0
        r_items.append((_yt(lc), f"收:{lc:.2f}({pct_c:+.1f}%)" if self._cost_price > 0 else f"收:{lc:.2f}", "#f8fafc"))
        if ma5 and y_min <= ma5[-1] <= y_max:
            r_items.append((_yt(ma5[-1]), f"M5:{ma5[-1]:.2f}", "#e2e8f0"))
        if ma20 and y_min <= ma20[-1] <= y_max:
            r_items.append((_yt(ma20[-1]), f"M20:{ma20[-1]:.2f}", "#c084fc"))
        if v20_curve and y_min <= v20_curve[-1] <= y_max:
            r_items.append((_yt(v20_curve[-1]), f"20V:{v20_curve[-1]:.2f}", "#10b981"))
        if self._cost_price > 0 and y_min <= self._cost_price <= y_max:
            r_items.append((_yt(self._cost_price), f"成:{self._cost_price:.2f}", "#facc15"))
        r_items.sort(key=lambda t: t[0])
        placed_ys: List[float] = []
        p.setFont(QFont("Consolas", 8))
        for ry, txt, col in r_items:
            py = max(top_pad + 8, min(split_y - 4, ry))
            if placed_ys and py - placed_ys[-1] < 13:
                py = min(split_y - 4, placed_ys[-1] + 13)
            placed_ys.append(py)
            p.setPen(QColor(col))
            p.drawText(int(left_pad + plot_w + 4), int(py + 4), txt)

        # 副图：日线成交量 + OBV(30)/MAOBV(30)
        if volumes:
            vmax = max(volumes) if max(volumes) > 0 else 1.0
            for i, v in enumerate(volumes):
                op = opens[i] if len(opens) == n else closes[i]
                bh = (v / vmax) * (bot_h * 0.55)
                p.fillRect(int(_x(i) - cw / 2), int(bot_top + bot_h - bh), max(1, int(cw)), max(1, int(bh)), QColor("#7f1d1d" if closes[i] >= op else "#14532d"))
        omin = 0.0
        omax = 0.0
        if len(obvs) == n:
            ob_all = list(obvs) + list(maobvs[:n])
            omin, omax = min(ob_all), max(ob_all)
            if omax <= omin:
                omax = omin + 1.0
            def _yb(val: float) -> float:
                return bot_top + (1.0 - (val - omin) / (omax - omin)) * bot_h
            if len(maobvs) == n:
                for i in range(1, n):
                    poly = QPolygonF([QPointF(_x(i - 1), _yb(obvs[i - 1])), QPointF(_x(i), _yb(obvs[i])), QPointF(_x(i), _yb(maobvs[i])), QPointF(_x(i - 1), _yb(maobvs[i - 1]))])
                    p.setBrush(QBrush(QColor(16, 185, 129, 34) if obvs[i] >= maobvs[i] else QColor(239, 68, 68, 34)))
                    p.setPen(Qt.PenStyle.NoPen)
                    p.drawPolygon(poly)
                p.setPen(QPen(QColor("#facc15"), 1.1))
                for i in range(1, n):
                    p.drawLine(QPointF(_x(i - 1), _yb(maobvs[i - 1])), QPointF(_x(i), _yb(maobvs[i])))
            p.setPen(QPen(QColor("#e2e8f0"), 1.2))
            for i in range(1, n):
                p.drawLine(QPointF(_x(i - 1), _yb(obvs[i - 1])), QPointF(_x(i), _yb(obvs[i])))

        self._plot_metrics = {
            "left_pad": float(left_pad),
            "right_pad": float(right_pad),
            "plot_w": float(plot_w),
            "top_pad": float(top_pad),
            "top_h": float(top_h),
            "split_y": float(split_y),
            "bot_top": float(bot_top),
            "bot_h": float(bot_h),
            "y_min": float(y_min),
            "y_max": float(y_max),
            "o_min": float(omin),
            "o_max": float(omax),
        }

        # 顶栏读数 + SBC 同款十字光标/双轴胶囊/浮动 HUD
        p.setFont(QFont("Microsoft YaHei", 8))
        code = self._payload.get("code", "")
        name = resolve_cn_stock_name(code, self._payload.get("name", ""))
        active_idx = self._crosshair_idx if (self._crosshair_locked and vs <= self._crosshair_idx < ve) else self._hover_idx
        if vs <= active_idx < ve:
            hi = active_idx - vs
            hx = _x(hi)
            if self._crosshair_locked and (self._hover_pos is None or active_idx == self._crosshair_idx):
                hy = _yt(closes[hi])
            elif self._hover_pos is not None and top_pad <= self._hover_pos.y() <= bot_top + bot_h:
                hy = float(self._hover_pos.y())
            else:
                hy = _yt(closes[hi])
            if top_pad <= hy <= split_y - 2:
                cursor_px = y_max - ((hy - top_pad) / max(1.0, float(top_h))) * (y_max - y_min)
            else:
                cursor_px = closes[hi]
            tv = turnovers[hi] if len(turnovers) == n else 0.0
            tb = td_buys[hi] if len(td_buys) == n else 0
            ts = td_sells[hi] if len(td_sells) == n else 0
            op_v = opens[hi] if len(opens) == n else closes[hi]
            hi_v = highs[hi] if len(highs) == n else closes[hi]
            lo_v = lows[hi] if len(lows) == n else closes[hi]
            cl_v = closes[hi]
            prev_c = closes[hi - 1] if hi > 0 else op_v
            d_chg = cl_v - prev_c
            p_chg = (d_chg / max(1e-6, prev_c)) * 100.0 if prev_c > 0 else 0.0
            amp = ((hi_v - lo_v) / max(1e-6, prev_c)) * 100.0 if prev_c > 0 else 0.0
            vol_v = volumes[hi] if len(volumes) == n else 0.0
            cur_diff = ((cursor_px - cl_v) / max(1e-6, cl_v)) * 100.0 if cl_v > 0 else 0.0
            ob_ok = (len(obvs) == n and len(maobvs) == n and obvs[hi] >= maobvs[hi])
            pct_col = "#ff5252" if d_chg > 0 else ("#00e676" if d_chg < 0 else "#cbd5e1")
            dt_s = str(dates[hi]) if len(dates) == n else ""
            p.setPen(QColor("#fde047"))
            p.drawText(
                left_pad + 4, 17,
                f"{code} {name} [日线] | {dt_s} 开:{op_v:.2f} 高:{hi_v:.2f} 低:{lo_v:.2f} 收:{cl_v:.2f}({p_chg:+.2f}%) "
                f"光标:{cursor_px:.2f}({cur_diff:+.2f}%) 换手:{tv:.2f}% TD买:{tb}/卖:{ts}"
            )
            self._draw_crosshair_overlay(
                p, left_pad, right_pad, plot_w, top_pad, top_h, split_y, bot_top, bot_h,
                hx, hy, dt_s, cursor_px, omin, omax,
                title=f"[日线] {code} {name} {'🔒' if self._crosshair_locked else ''}",
                time_val=dt_s,
                rows=[
                    (f"开:{op_v:.2f}", "#cbd5e1", f"高:{hi_v:.2f}", "#cbd5e1"),
                    (f"低:{lo_v:.2f}", "#cbd5e1", f"收:{cl_v:.2f}", pct_col),
                    (f"涨跌:{p_chg:+.2f}%", pct_col, f"振幅:{amp:.2f}%", "#cbd5e1"),
                    (f"光标:{cursor_px:.2f}", "#e2e8f0", f"量:{vol_v:,.0f}", "#cbd5e1"),
                    (f"M5:{ma5[hi]:.2f}" if len(ma5) == n else "M5:--", "#e2e8f0",
                     f"M20:{ma20[hi]:.2f}" if len(ma20) == n else "M20:--", "#c084fc"),
                    (f"20V:{v20_curve[hi]:.2f}" if len(v20_curve) == n else "20V:--", "#10b981",
                     f"换手:{tv:.2f}%", "#facc15"),
                    (f"TD买:{tb}/卖:{ts}", "#94a3b8",
                     f"OBV:{'强' if ob_ok else '弱'}", "#ff5252" if ob_ok else "#00e676"),
                ],
            )
        else:
            ztxt = f"  |  🔍视口:{n}/{total_n}根(拖拽平移·右键复原)" if n < total_n else "  |  滚轮缩放·双击放大(X)·1~6切周期"
            extra = f"  |  {self._summary_banner}" if self._summary_banner else ""
            p.setPen(QColor("#cbd5e1"))
            p.drawText(left_pad + 4, 17, f"{code} {name} [日线K线]  |  白:M5 黄:M10 紫:M20 虚绿:20V{extra}{ztxt}")


# ── 2b. V3 信号叠加与独立多周期 VWAP/OBV 快速查看视图 ───────────────────────
def inject_v3_signals_into_chart_payload(
    payload: Dict[str, Any],
    v3_context: Optional[Dict[str, Any]],
) -> Dict[str, Any]:
    """
    在不原地修改原 payload 缓存的前提下，将 V3 回测买卖点叠加进 chart_signals。
    支持分时模式（dates + hhmms）与日线模式（dates）。
    """
    if not payload or not isinstance(payload, dict):
        return {}
    out = dict(payload)
    orig_sigs = list(payload.get("chart_signals") or ())
    out["chart_signals"] = orig_sigs
    if not v3_context or not isinstance(v3_context, dict):
        return out
    trade = v3_context.get("trade")
    if not isinstance(trade, dict):
        return out

    dates = [str(d or "")[:10] for d in (out.get("dates") or ())]
    hhmms = [str(h or "")[:5] for h in (out.get("hhmms") or ())]
    prices = out.get("prices") or ()
    n = len(dates)
    if n == 0 or len(prices) != n:
        return out

    is_day = (out.get("chart_mode") == "day")

    def _find_idx(target_day: str, target_hhmm: str = "") -> int:
        td = str(target_day or "").strip()[:10]
        if not td:
            return -1
        day_idxs = [i for i, d in enumerate(dates) if d == td]
        if not day_idxs:
            return -1
        if is_day or not target_hhmm or len(hhmms) != n:
            return day_idxs[-1]
        th = str(target_hhmm).strip()[:5]
        for i in day_idxs:
            if hhmms[i] >= th:
                return i
        return day_idxs[-1]

    try:
        from ats.fusion.tide_pendulum_backtest import format_exit_rule_cn
    except Exception:
        def format_exit_rule_cn(x: str) -> str:
            return str(x or "")

    sig_d = str(trade.get("signal_date", "") or "")
    ent_hm = str(trade.get("entry_hhmm", "") or "")
    ent_px = float(trade.get("entry_price", 0.0) or 0.0)
    ent_idx = _find_idx(sig_d, ent_hm)
    if ent_idx >= 0:
        px_plot = ent_px if ent_px > 0 else float(prices[ent_idx] or 0.0)
        if px_plot > 0:
            orig_sigs.append({
                "idx": ent_idx,
                "price": px_plot,
                "kind": "BUY_REAL",
                "label": f"V3买 {px_plot:.2f}",
            })

    ex_d = str(trade.get("exit_date", "") or "")
    ex_hm = str(trade.get("exit_hhmm", "") or "")
    ex_rule = str(trade.get("exit_rule", "") or "")
    pnl = float(trade.get("net_wave_pnl_pct", 0.0) or 0.0)
    if ex_d:
        ex_idx = _find_idx(ex_d, ex_hm)
        if ex_idx >= 0:
            px_ex = float(prices[ex_idx] or 0.0)
            if px_ex <= 0 and ent_px > 0:
                px_ex = ent_px * (1.0 + pnl / 100.0)
            if px_ex > 0:
                ex_cn = format_exit_rule_cn(ex_rule) if ex_rule else "退出"
                orig_sigs.append({
                    "idx": ex_idx,
                    "price": px_ex,
                    "kind": "SELL_S1" if pnl >= 0.0 else "SELL_S2",
                    "label": f"V3退 {ex_cn} {pnl:+.1f}%",
                })
    return out


def _preview_layout_config_path() -> Path:
    if _is_pytest():
        return Path(tempfile.gettempdir()) / "ats_test_follow_multiperiod_preview_layout.json"
    try:
        from sys_utils import get_app_root, get_conf_path
        return Path(get_conf_path("follow_multiperiod_preview_layout.json", get_app_root()))
    except Exception:
        return Path(tempfile.gettempdir()) / "follow_multiperiod_preview_layout.json"


_SHARED_FOLLOW_PREVIEW_DIALOG: Optional["FollowMultiPeriodPreviewDialog"] = None


def get_shared_follow_multiperiod_preview(
    *,
    host: Any = None,
    feed: Optional[RamdiskTdxDataFeed] = None,
    on_locate_tide: Optional[Callable[[str, int, str], None]] = None,
    layout_config_path: Optional[str | Path] = None,
) -> "FollowMultiPeriodPreviewDialog":
    """获取或复用全局唯一的多周期 VWAP+OBV 快速查看窗（跨潮汐捕手与 V3 回测共用）。"""
    global _SHARED_FOLLOW_PREVIEW_DIALOG
    dlg = _SHARED_FOLLOW_PREVIEW_DIALOG
    if dlg is not None:
        try:
            _ = dlg.isVisible()
        except RuntimeError:
            dlg = None
            _SHARED_FOLLOW_PREVIEW_DIALOG = None
    if dlg is None:
        dlg = FollowMultiPeriodPreviewDialog(
            parent=None,
            host=host,
            feed=feed,
            on_locate_tide=on_locate_tide,
            layout_config_path=layout_config_path,
        )
        _SHARED_FOLLOW_PREVIEW_DIALOG = dlg
    else:
        if host is not None:
            dlg._host = host
            if dlg._feed is None:
                follow_dlg = getattr(host, "_follow_strategy_dlg", None)
                dlg._feed = getattr(follow_dlg, "_feed", None)
        if feed is not None:
            dlg._custom_feed = feed
            dlg._feed = feed
        if on_locate_tide is not None:
            dlg._on_locate_tide = on_locate_tide
        dlg.btn_locate_tide.setEnabled(callable(dlg._on_locate_tide))
    return dlg


class FollowMultiPeriodPreviewDialog(QDialog):
    """
    轻量只读多周期 VWAP(VW/3V/5V/20V) + OBV(30) 快速查看窗：
    - 复刻 FollowStrategyManagerDialog 同款原生 QPainter 双副图与快捷键；
    - 叠加 V3 回测买卖点或 V3 潮汐捕手预埋位/动能/赛马/紧凑题材信息；
    - 自动持久化并恢复窗口位置/尺寸/最大化/周期/置顶，全局复用且自动置前显示；
    - 绝不污染实盘跟单持仓表（仅用户主动点击【转入跟单观察】时写入）。
    """

    _sig_payload_ready = pyqtSignal(int, str, str, dict)

    def __init__(
        self,
        parent=None,
        *,
        host: Any = None,
        feed: Optional[RamdiskTdxDataFeed] = None,
        on_locate_tide: Optional[Callable[[str, int, str], None]] = None,
        layout_config_path: Optional[str | Path] = None,
    ):
        super().__init__(None)
        self._owner_parent = parent
        self._host = host
        self._custom_feed = feed
        self._feed = feed
        if self._feed is None and host is not None:
            follow_dlg = getattr(host, "_follow_strategy_dlg", None)
            self._feed = getattr(follow_dlg, "_feed", None)
        self._on_locate_tide = on_locate_tide
        self._engine = IncrementalVWAPFeatureEngine()
        self._active_trade_day: str = ""
        self._daily_kline_mem: Dict[Tuple[str, str], Dict[str, Any]] = {}
        self._req_seq: int = 0
        self._code: str = ""
        self._name: str = ""
        self._chart_mode: str = "10d"
        self._v3_context: Optional[Dict[str, Any]] = None
        self._sibling_items: List[Dict[str, Any]] = []
        self._current_idx: int = -1
        self._cost_price: float = 0.0
        self._inval_price: float = 0.0
        self._stays_on_top: bool = False
        self._saved_maximized: bool = False
        self._restoring_layout: bool = False
        self._closed: bool = False
        self._layout_path = Path(layout_config_path) if layout_config_path else _preview_layout_config_path()
        self._layout_save_timer = QTimer(self)
        self._layout_save_timer.setSingleShot(True)
        self._layout_save_timer.setInterval(300)
        self._layout_save_timer.timeout.connect(lambda: self._save_layout(sync=True))

        self.setObjectName("FollowMultiPeriodPreviewDialog")
        self.setAttribute(Qt.WidgetAttribute.WA_QuitOnClose, False)
        self.setWindowFlags(
            Qt.WindowType.Window
            | Qt.WindowType.WindowMinimizeButtonHint
            | Qt.WindowType.WindowMaximizeButtonHint
            | Qt.WindowType.WindowCloseButtonHint
        )
        self.setWindowTitle("📈 多周期 VWAP + OBV 快速查看 (V3信号)")
        self.resize(1080, 680)
        self.setMinimumSize(680, 440)
        self.setStyleSheet("""
            QDialog { background-color: #0b1017; color: #e2e8f0; }
            QPushButton {
                background-color: #1e293b; color: #cbd5e1; border: 1px solid #334155;
                border-radius: 3px; padding: 3px 9px; font-size: 8.5pt;
            }
            QPushButton:hover { background-color: #334155; color: #f8fafc; }
            QPushButton:checked {
                background-color: #0369a1; color: #ffffff; border-color: #38bdf8; font-weight: bold;
            }
            QPushButton:disabled { color: #64748b; background-color: #0f172a; }
        """)

        lay = QVBoxLayout(self)
        lay.setContentsMargins(6, 6, 6, 6)
        lay.setSpacing(4)

        self.lbl_v3_info = QLabel("选择 V3 潮汐捕手或回测成交流水记录以查看多周期 VWAP 与 V3 交易信号")
        self.lbl_v3_info.setWordWrap(True)
        self.lbl_v3_info.setStyleSheet(
            "background-color: #111827; color: #fde68a; border: 1px solid #334155; "
            "border-radius: 4px; padding: 5px 8px; font-size: 9pt;"
        )
        lay.addWidget(self.lbl_v3_info)

        bar = QHBoxLayout()
        bar.setSpacing(4)
        lbl_p = QLabel("周期:")
        lbl_p.setStyleSheet("color: #cbd5e1; font-weight: bold; font-size: 8.5pt;")
        bar.addWidget(lbl_p)
        self._mode_btns: Dict[str, QPushButton] = {}
        for mode_key, lbl in (("1d", "当日"), ("3d", "3日"), ("5d", "5日"), ("10d", "10日"), ("20d", "20日"), ("day", "日线")):
            b = QPushButton(lbl)
            b.setCheckable(True)
            b.setChecked(mode_key == self._chart_mode)
            b.clicked.connect(lambda _c=False, m=mode_key: self._set_chart_mode(m))
            self._mode_btns[mode_key] = b
            bar.addWidget(b)

        self.btn_zoom_reset = QPushButton("↺ 复原缩放")
        self.btn_zoom_reset.clicked.connect(lambda: self.mini_chart.reset_zoom())
        self.btn_pin = QPushButton("📌 置顶(T)")
        self.btn_pin.setCheckable(True)
        self.btn_pin.clicked.connect(self._toggle_stay_on_top)
        self.btn_transfer = QPushButton("⚡ 转入跟单观察(0股)")
        self.btn_transfer.clicked.connect(self._on_transfer_to_follow)
        self.btn_locate_tide = QPushButton("🎯 定位潮汐3D")
        self.btn_locate_tide.setEnabled(callable(self._on_locate_tide))
        self.btn_locate_tide.clicked.connect(self._on_locate_tide_clicked)
        bar.addWidget(self.btn_zoom_reset)
        bar.addWidget(self.btn_pin)
        bar.addWidget(self.btn_transfer)
        bar.addWidget(self.btn_locate_tide)
        bar.addStretch(1)
        hint = QLabel("A/D切周期  1~6直达  ↑↓翻股  滚轮缩放  左键拖拽  右键复原  T置顶")
        hint.setStyleSheet("color: #94a3b8; font-size: 8pt;")
        bar.addWidget(hint)
        lay.addLayout(bar)

        self.mini_chart = MiniMultiDayVWAPWidget(self)
        lay.addWidget(self.mini_chart, 1)

        self._sig_payload_ready.connect(self._on_payload_ready)
        self._restore_layout()

    def _schedule_save_layout(self) -> None:
        if self._restoring_layout:
            return
        self._layout_save_timer.start()

    def _save_layout(self, sync: bool = False) -> None:
        _ = sync
        try:
            is_max = bool(self.isMaximized())
            g = self.normalGeometry() if is_max else self.geometry()
            gx, gy, gw, gh = int(g.x()), int(g.y()), max(680, int(g.width())), max(440, int(g.height()))
            data = {
                "x": gx,
                "y": gy,
                "w": gw,
                "h": gh,
                "geometry": [gx, gy, gw, gh],
                "is_maximized": is_max,
                "chart_mode": self._chart_mode,
                "stays_on_top": bool(self._stays_on_top),
            }
            self._layout_path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self._layout_path.with_suffix(".json.tmp")
            tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
            os.replace(str(tmp), str(self._layout_path))
        except Exception:
            pass

    def _restore_layout(self) -> None:
        if not self._layout_path.is_file():
            return
        self._restoring_layout = True
        try:
            d = json.loads(self._layout_path.read_text(encoding="utf-8"))
            if not isinstance(d, dict):
                return
            geo = d.get("geometry")
            if isinstance(geo, list) and len(geo) == 4:
                gx, gy, gw, gh = int(geo[0]), int(geo[1]), max(680, int(geo[2])), max(440, int(geo[3]))
                target_rect = QRect(gx, gy, gw, gh)
                app = QApplication.instance()
                screens = list(app.screens()) if app is not None else []
                if screens and any(s.availableGeometry().intersects(target_rect) for s in screens):
                    self.setGeometry(target_rect)
                else:
                    self.resize(gw, gh)
            self._saved_maximized = bool(d.get("is_maximized", False))
            cm = str(d.get("chart_mode", "") or "")
            if cm in self._mode_btns:
                self._chart_mode = cm
                for k, b in self._mode_btns.items():
                    b.setChecked(k == self._chart_mode)
            saved_top = bool(d.get("stays_on_top", False))
            if saved_top != self._stays_on_top:
                self._stays_on_top = saved_top
                self.btn_pin.setChecked(saved_top)
                flags = self.windowFlags()
                if saved_top:
                    flags |= Qt.WindowType.WindowStaysOnTopHint
                else:
                    flags &= ~Qt.WindowType.WindowStaysOnTopHint
                self.setWindowFlags(flags)
        except Exception:
            pass
        finally:
            self._restoring_layout = False

    def bring_to_front(self) -> None:
        """恢复最小化并自动将窗口置前激活显示。"""
        if self.isMinimized():
            self.setWindowState((self.windowState() & ~Qt.WindowState.WindowMinimized) | Qt.WindowState.WindowActive)
        if not self.isVisible():
            if self._saved_maximized:
                self.showMaximized()
            else:
                self.show()
        self.raise_()
        self.activateWindow()

    def moveEvent(self, event) -> None:  # noqa: N802
        super().moveEvent(event)
        if not self._restoring_layout and self.isVisible() and not self.isMinimized() and not self.isMaximized():
            self._schedule_save_layout()

    def resizeEvent(self, event) -> None:  # noqa: N802
        super().resizeEvent(event)
        if not self._restoring_layout and self.isVisible() and not self.isMinimized() and not self.isMaximized():
            self._schedule_save_layout()

    def _ensure_feed(self) -> RamdiskTdxDataFeed:
        if self._feed is None:
            self._feed = RamdiskTdxDataFeed()
        return self._feed

    def _toggle_stay_on_top(self) -> None:
        self._stays_on_top = not self._stays_on_top
        self.btn_pin.setChecked(self._stays_on_top)
        flags = self.windowFlags()
        if self._stays_on_top:
            flags |= Qt.WindowType.WindowStaysOnTopHint
        else:
            flags &= ~Qt.WindowType.WindowStaysOnTopHint
        was_vis = self.isVisible()
        self.setWindowFlags(flags)
        if was_vis:
            self.show()
            self.raise_()
            self.activateWindow()
        self._schedule_save_layout()

    def _set_chart_mode(self, mode_key: str) -> None:
        if mode_key not in ("1d", "3d", "5d", "10d", "20d", "day"):
            mode_key = "10d"
        changed = (mode_key != self._chart_mode)
        self._chart_mode = mode_key
        for k, b in self._mode_btns.items():
            b.setChecked(k == self._chart_mode)
        if changed:
            self.mini_chart.reset_zoom()
            self._schedule_save_layout()
        if self._code:
            self._start_load(self._code, self._chart_mode)

    def _rotate_period(self, delta: int) -> str:
        try:
            idx = _CHART_MODES.index(self._chart_mode)
        except ValueError:
            idx = _CHART_MODES.index("10d")
        nxt = _CHART_MODES[(idx + int(delta)) % len(_CHART_MODES)]
        self._set_chart_mode(nxt)
        return nxt

    def _step_sibling(self, delta: int) -> None:
        if not self._sibling_items:
            return
        cur = self._current_idx if 0 <= self._current_idx < len(self._sibling_items) else 0
        nxt = max(0, min(len(self._sibling_items) - 1, cur + int(delta)))
        if nxt == cur:
            return
        item = self._sibling_items[nxt]
        self.inspect_stock(
            str(item.get("code", "") or ""),
            str(item.get("name", "") or ""),
            v3_context=item.get("v3_context"),
            sibling_items=self._sibling_items,
            current_idx=nxt,
            period_mode=self._chart_mode,
        )

    def keyPressEvent(self, event) -> None:  # noqa: N802
        key = event.key()
        mods = event.modifiers()
        no_ctrl_alt = not (mods & (Qt.KeyboardModifier.ControlModifier | Qt.KeyboardModifier.AltModifier))
        if key == Qt.Key.Key_A and no_ctrl_alt:
            self._rotate_period(-1)
            event.accept()
            return
        if key == Qt.Key.Key_D and no_ctrl_alt:
            self._rotate_period(1)
            event.accept()
            return
        if key == Qt.Key.Key_T and mods == Qt.KeyboardModifier.NoModifier:
            self._toggle_stay_on_top()
            event.accept()
            return
        if key == Qt.Key.Key_0:
            self.mini_chart.reset_zoom()
            event.accept()
            return
        _mode_shortcuts = {
            Qt.Key.Key_1: "1d", Qt.Key.Key_2: "3d", Qt.Key.Key_3: "5d",
            Qt.Key.Key_4: "10d", Qt.Key.Key_5: "20d", Qt.Key.Key_6: "day",
        }
        if key in _mode_shortcuts:
            self._set_chart_mode(_mode_shortcuts[key])
            event.accept()
            return
        if key == Qt.Key.Key_Left and no_ctrl_alt:
            self.mini_chart.move_crosshair(-1)
            event.accept()
            return
        if key == Qt.Key.Key_Right and no_ctrl_alt:
            self.mini_chart.move_crosshair(1)
            event.accept()
            return
        if key in (Qt.Key.Key_Up, Qt.Key.Key_PageUp):
            self._step_sibling(-1)
            event.accept()
            return
        if key in (Qt.Key.Key_Down, Qt.Key.Key_PageDown):
            self._step_sibling(1)
            event.accept()
            return
        if key == Qt.Key.Key_Escape:
            if self.mini_chart._crosshair_locked:
                self.mini_chart.clear_crosshair_lock()
            else:
                self.close()
            event.accept()
            return
        super().keyPressEvent(event)

    def _format_v3_banner(self, code: str, name: str, v3_context: Optional[Dict[str, Any]]) -> Tuple[str, float, float]:
        ctx = dict(v3_context) if isinstance(v3_context, dict) else {}
        trade = ctx.get("trade") if isinstance(ctx.get("trade"), dict) else None
        if trade is not None:
            try:
                from ats.fusion.tide_pendulum_backtest import (
                    format_escape_type_cn,
                    format_exit_rule_cn,
                    format_strategy_variant_cn,
                )
            except Exception:
                format_escape_type_cn = lambda x: str(x or "")
                format_exit_rule_cn = lambda x: str(x or "")
                format_strategy_variant_cn = lambda x: str(x or "")
            var_cn = str(ctx.get("variant_cn") or format_strategy_variant_cn(ctx.get("variant_key", "")) or "V3回测")
            sig_d = str(trade.get("signal_date", "") or "")
            ent_hm = str(trade.get("entry_hhmm", "") or "")
            esc_cn = format_escape_type_cn(str(trade.get("escape_type", "") or ""))
            sc_v = float(trade.get("score", 0.0) or 0.0)
            sec_nm = str(trade.get("sector_name", "") or "")
            sec_fs = float(trade.get("sector_fs", 0.0) or 0.0)
            ent_px = float(trade.get("entry_price", 0.0) or 0.0)
            ex_d = str(trade.get("exit_date", "") or "")
            ex_hm = str(trade.get("exit_hhmm", "") or "")
            ex_cn = format_exit_rule_cn(str(trade.get("exit_rule", "") or ""))
            pnl = float(trade.get("net_wave_pnl_pct", 0.0) or 0.0)
            t1_op = float(trade.get("t1_open_pct", 0.0) or 0.0)
            t1_hi = float(trade.get("t1_high_pct", 0.0) or 0.0)
            t1_cl = float(trade.get("t1_close_pct", 0.0) or 0.0)
            text = (
                f"📊 V3回测 [{var_cn}] | {code} {name} | 信号: {sig_d} {ent_hm} {esc_cn} ({sc_v:.0f}分) | "
                f"板块: {sec_nm}(fs={sec_fs:.0f}) | 进场: {ent_px:.2f} → 退出: {ex_d} {ex_hm} {ex_cn} | "
                f"扣费盈亏: {pnl:+.2f}% | T+1开/高/收: {t1_op:+.2f}%/{t1_hi:+.2f}%/{t1_cl:+.2f}%"
            )
            return text, ent_px, 0.0

        rec = ctx.get("row_rec") if isinstance(ctx.get("row_rec"), dict) else {}
        info = ctx.get("v3_info") if isinstance(ctx.get("v3_info"), dict) else {}
        if not info and not rec:
            try:
                from ats.fusion.catcher_alignment import CatcherAlignmentEngine
                info = CatcherAlignmentEngine.get_instance().get_stock_v3_info(code) or {}
            except Exception:
                info = {}

        def _pick(k: str, default: Any = "") -> Any:
            v = info.get(k)
            if v not in (None, "", 0, 0.0):
                return v
            v2 = rec.get(k)
            if v2 not in (None, "", 0, 0.0):
                return v2
            return default

        c_sec = str(_pick("compact_sector", "") or _pick("sector", "") or "-")
        base_stage = str(_pick("base_stage", "") or "-")
        kin = str(_pick("kinetic_label", "") or _pick("kinetic_state", "") or "-")
        r_rank = _pick("race_rank", 0)
        fm = _pick("first_mover_order", 0) or _pick("first_mover", 0)
        w_wave = str(_pick("water_wave", "") or _pick("wave_short", "") or "-")
        trig_px = float(_pick("trigger_break_px", 0.0) or 0.0)
        stop_px = float(_pick("stop_px", 0.0) or 0.0)
        tp1_px = float(_pick("tp1_px", 0.0) or 0.0)
        text = (
            f"🐎 潮汐V3 | {code} {name} | 紧凑题材: {c_sec} | 底座: {base_stage} | 动能: {kin} | "
            f"赛马: R{r_rank} 先手#{fm} | 水量: {w_wave} | "
            f"预埋位: 触发 {trig_px:.2f} / 止损红线 {stop_px:.2f} / 目标 {tp1_px:.2f}"
        )
        return text, trig_px, stop_px

    def inspect_stock(
        self,
        code: str,
        name: str = "",
        *,
        v3_context: Optional[Dict[str, Any]] = None,
        sibling_items: Optional[List[Dict[str, Any]]] = None,
        current_idx: int = 0,
        period_mode: Optional[str] = None,
    ) -> None:
        c6 = norm_code6(code)
        if not c6:
            return
        if self._closed and not self.isVisible():
            self._restore_layout()
        self._closed = False
        self._code = c6
        self._name = resolve_cn_stock_name(c6, name)
        self._v3_context = dict(v3_context) if isinstance(v3_context, dict) else {}
        self._sibling_items = list(sibling_items) if sibling_items else []
        self._current_idx = int(current_idx) if self._sibling_items else -1
        if period_mode in ("1d", "3d", "5d", "10d", "20d", "day"):
            self._chart_mode = period_mode
            for k, b in self._mode_btns.items():
                b.setChecked(k == self._chart_mode)

        banner_txt, cost_px, inval_px = self._format_v3_banner(c6, self._name, self._v3_context)
        self._cost_price = float(cost_px or 0.0)
        self._inval_price = float(inval_px or 0.0)
        self.lbl_v3_info.setText(banner_txt)
        pos_txt = f" [{self._current_idx + 1}/{len(self._sibling_items)}]" if self._sibling_items and self._current_idx >= 0 else ""
        self.setWindowTitle(f"📈 多周期 VWAP + OBV 快速查看 · {c6} {self._name}{pos_txt}")
        self.btn_locate_tide.setEnabled(callable(self._on_locate_tide))
        self.bring_to_front()
        self._start_load(c6, self._chart_mode)

    def _ensure_trade_day_fresh(self) -> str:
        from ats.execution_follow.ramdisk_tdx_feed import _resolve_active_trade_date
        cur_td = _resolve_active_trade_date()
        if self._active_trade_day and self._active_trade_day != cur_td:
            self._daily_kline_mem.clear()
            self._engine = IncrementalVWAPFeatureEngine()
        self._active_trade_day = cur_td
        return cur_td

    def _start_load(self, c6: str, mode_key: str) -> None:
        cur_td = self._ensure_trade_day_fresh()
        self._req_seq += 1
        seq = self._req_seq
        if mode_key == "day":
            cached = self._daily_kline_mem.get((c6, cur_td))
            if cached:
                self._apply_payload(cached)
        if _is_pytest() and self._custom_feed is None:
            return

        def _worker() -> None:
            try:
                feed = self._ensure_feed()
                if mode_key == "day":
                    pl = feed.load_daily_kline_payload(c6, dl=120, pos=None) or {}
                    self._sig_payload_ready.emit(seq, c6, mode_key, pl)
                    return

                req_days = int(mode_key[:-1]) if mode_key.endswith("d") else 10
                try:
                    d_ctx = feed.load_daily_context(c6, full=False)
                    if d_ctx is not None:
                        self._engine.set_daily_context(c6, d_ctx)
                except Exception:
                    pass
                bars = list(feed.load_multiday_bars(c6, max_days=max(req_days, 10)) or ())
                distinct_days = {getattr(b, "date", "") for b in bars if getattr(b, "date", "")}
                if req_days >= 10 and len(distinct_days) < req_days:
                    try:
                        tdx_bars = list(feed.fetch_multiday_intraday_from_tdx(c6, days=req_days) or ())
                        if tdx_bars:
                            merged_map: Dict[Tuple[str, str], Any] = {}
                            for b in bars:
                                merged_map[(str(getattr(b, "date", "")), str(getattr(b, "hhmm", "")))] = b
                            for b in tdx_bars:
                                merged_map[(str(getattr(b, "date", "")), str(getattr(b, "hhmm", "")))] = b
                            bars = [merged_map[k] for k in sorted(merged_map.keys())]
                    except Exception:
                        pass
                if mode_key == "1d" and len(bars) < 10:
                    try:
                        td_bars = list(feed.fetch_today_minute_bars(c6) or ())
                        if td_bars:
                            bars = td_bars
                    except Exception:
                        pass
                if bars:
                    self._engine.seed_multiday_bars(c6, bars)
                pl = self._engine.get_mini_chart_payload(c6, max_days=req_days, pos=None) or {}
                self._sig_payload_ready.emit(seq, c6, mode_key, pl)
            except Exception as exc:
                logger.debug("[FollowMultiPeriodPreviewDialog] 加载 %s (%s) 失败: %s", c6, mode_key, exc)
                self._sig_payload_ready.emit(seq, c6, mode_key, {})

        threading.Thread(target=_worker, name=f"FollowPreview-{c6}-{mode_key}", daemon=True).start()

    def _on_payload_ready(self, seq: int, c6: str, mode_key: str, payload: Dict[str, Any]) -> None:
        if self._closed or seq != self._req_seq or c6 != self._code or mode_key != self._chart_mode:
            return
        if mode_key == "day" and payload:
            cur_td = self._ensure_trade_day_fresh()
            self._daily_kline_mem[(c6, cur_td)] = payload
        self._apply_payload(payload)

    def _apply_payload(self, payload: Dict[str, Any]) -> None:
        injected = inject_v3_signals_into_chart_payload(payload, self._v3_context)
        self.mini_chart.set_payload(
            injected,
            cost_price=self._cost_price,
            inval_price=self._inval_price,
            period_key=self._chart_mode,
        )

    def _on_transfer_to_follow(self) -> None:
        if not self._code:
            return
        try:
            from ats.ui.market_tide_stock_catch import transfer_stock_to_follow_manager
            ctx = self._v3_context or {}
            transfer_stock_to_follow_manager(
                self._code,
                self._name,
                shares=0,
                row_rec=ctx.get("row_rec"),
                v3_info=ctx.get("v3_info"),
                host=self._host,
            )
            self.lbl_v3_info.setText(f"✅ 已转入跟单策略观察(0股): {self._code} {self._name} | " + self.lbl_v3_info.text())
        except Exception as exc:
            self.lbl_v3_info.setText(f"⚠️ 转入跟单观察失败: {exc}")

    def _on_locate_tide_clicked(self) -> None:
        if not callable(self._on_locate_tide) or not self._code:
            return
        ctx = self._v3_context or {}
        trade = ctx.get("trade") if isinstance(ctx.get("trade"), dict) else {}
        day = str(ctx.get("day") or trade.get("signal_date") or "")
        slot = int(ctx.get("slot", -1))
        self._on_locate_tide(day, slot, self._code)

    def closeEvent(self, event) -> None:  # noqa: N802
        self._closed = True
        self._req_seq += 1
        self._layout_save_timer.stop()
        self._saved_maximized = bool(self.isMaximized())
        self._save_layout(sync=True)
        super().closeEvent(event)


# ── 3. 策略参数热调对话框 ─────────────────────────────────────────────────────
class FollowStrategyParamDialog(QDialog):
    """根据 StrategyRegistry.param_metadata() 自动生成可视化热调表单。"""

    def __init__(self, registry: StrategyRegistry, strategy_id: str, parent=None):
        super().__init__(parent)
        self._registry = registry
        self._strategy = registry.get(strategy_id)
        self._widgets: Dict[str, Any] = {}
        self.setWindowTitle(f"⚙️ 策略参数热调 - {self._strategy.display_name} (v{self._strategy.version})")
        self.resize(480, 460)
        lay = QVBoxLayout(self)
        form = QFormLayout()
        for meta in self._strategy.param_metadata():
            key = meta["key"]
            val = self._strategy.params.get(key)
            ptype = meta.get("type", "float")
            if ptype == "choice":
                w = QComboBox()
                w.addItems(list(meta.get("choices", [])))
                w.setCurrentText(str(val))
            elif ptype == "int":
                w = QSpinBox()
                w.setRange(int(meta.get("min", 0)), int(meta.get("max", 9999)))
                w.setValue(int(val or 0))
            elif ptype == "bool":
                w = QCheckBox()
                w.setChecked(bool(val))
            else:
                w = QDoubleSpinBox()
                w.setDecimals(2)
                w.setRange(float(meta.get("min", -999.0)), float(meta.get("max", 999.0)))
                w.setSingleStep(float(meta.get("step", 0.1)))
                w.setValue(float(val or 0.0))
            w.setToolTip(str(meta.get("help", "")))
            self._widgets[key] = (ptype, w)
            form.addRow(meta.get("label", key), w)
        lay.addLayout(form)

        self.ed_note = QLineEdit()
        self.ed_note.setPlaceholderText("调参备注（写入 changelog 便于回溯对比）")
        lay.addWidget(self.ed_note)

        btns = QHBoxLayout()
        btns.addStretch()
        b_ok = QPushButton("💾 保存并热生效")
        b_cancel = QPushButton("取消")
        b_ok.clicked.connect(self._save)
        b_cancel.clicked.connect(self.reject)
        btns.addWidget(b_ok)
        btns.addWidget(b_cancel)
        lay.addLayout(btns)

    def _save(self) -> None:
        new_p: Dict[str, Any] = {}
        for k, (ptype, w) in self._widgets.items():
            if ptype == "choice":
                new_p[k] = w.currentText()
            elif ptype == "int":
                new_p[k] = w.value()
            elif ptype == "bool":
                new_p[k] = w.isChecked()
            else:
                new_p[k] = w.value()
        self._registry.update_strategy_params(
            self._strategy.strategy_id,
            new_p,
            note=self.ed_note.text().strip() or "UI热调参数",
            persist=True,
        )
        self.accept()


class AddFollowPositionDialog(QDialog):
    """单步极简「登记持仓/观察」弹窗：默认 0 股(观察)，支持一键 0/100 及简写 '002645 100 12.31'。"""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setWindowTitle("➕ 登记持仓/观察")
        self.resize(390, 210)
        lay = QVBoxLayout(self)
        form = QFormLayout()

        self.ed_code = QLineEdit()
        self.ed_code.setPlaceholderText("如 002645 或 002645 100 12.31")
        self.ed_code.returnPressed.connect(self.accept)

        share_row = QHBoxLayout()
        self.spin_shares = QSpinBox()
        self.spin_shares.setRange(0, 10_000_000)
        self.spin_shares.setSingleStep(100)
        self.spin_shares.setValue(0)
        self.btn_preset_0 = QPushButton("0股(观察)")
        self.btn_preset_100 = QPushButton("100股(试仓)")
        self.btn_preset_0.clicked.connect(lambda: self.spin_shares.setValue(0))
        self.btn_preset_100.clicked.connect(lambda: self.spin_shares.setValue(100))
        share_row.addWidget(self.spin_shares, 1)
        share_row.addWidget(self.btn_preset_0)
        share_row.addWidget(self.btn_preset_100)
        share_w = QWidget()
        share_w.setLayout(share_row)

        self.spin_cost = QDoubleSpinBox()
        self.spin_cost.setDecimals(3)
        self.spin_cost.setRange(0.0, 100000.0)
        self.spin_cost.setValue(0.0)
        self.spin_cost.setSpecialValueText("自动/无")

        self.ed_date = QLineEdit(datetime.datetime.now().strftime("%Y-%m-%d"))

        self.spin_shares.valueChanged.connect(self._sync_enabled)
        self._sync_enabled(0)

        form.addRow("股票代码:", self.ed_code)
        form.addRow("持仓股数:", share_w)
        form.addRow("成本价:", self.spin_cost)
        form.addRow("买入日期:", self.ed_date)
        lay.addLayout(form)

        tip = QLabel("提示：只输代码直接回车即按 0 股加入观察池；点【100股】快速试仓登记。")
        tip.setStyleSheet("color: #94a3b8; font-size: 8pt;")
        lay.addWidget(tip)

        btns = QHBoxLayout()
        btns.addStretch()
        b_ok = QPushButton("✅ 确定")
        b_ok.setDefault(True)
        b_cancel = QPushButton("取消")
        b_ok.clicked.connect(self.accept)
        b_cancel.clicked.connect(self.reject)
        btns.addWidget(b_ok)
        btns.addWidget(b_cancel)
        lay.addLayout(btns)
        self.ed_code.setFocus()

    def _sync_enabled(self, shares: int) -> None:
        has_pos = int(shares or 0) > 0
        self.spin_cost.setEnabled(has_pos)
        self.ed_date.setEnabled(has_pos)

    def get_values(self) -> Tuple[str, int, float, str]:
        raw = self.ed_code.text().strip()
        parts = [p for p in raw.replace(",", " ").split() if p]
        c6 = norm_code6(parts[0]) if parts else ""
        shares = int(self.spin_shares.value())
        cost = float(self.spin_cost.value())
        bdate = self.ed_date.text().strip()
        if len(parts) >= 2:
            try:
                shares = max(0, int(float(parts[1])))
            except ValueError:
                pass
        if len(parts) >= 3:
            try:
                cost = max(0.0, float(parts[2]))
            except ValueError:
                pass
        if shares <= 0:
            return c6, 0, 0.0, ""
        return c6, shares, cost, bdate or datetime.datetime.now().strftime("%Y-%m-%d")


# ── 4. 主管理器窗口 ───────────────────────────────────────────────────────────
class FollowStrategyManagerDialog(QWidget):
    """独立轻量顶层实盘跟单策略管理器（支持磁吸、置顶、隐藏停表、零主线程 IO）。"""

    code_selected = pyqtSignal(str, str)
    open_sbc_requested = pyqtSignal(str, str)
    _sig_cycle_ready = pyqtSignal(dict)
    _sig_replay_ready = pyqtSignal(dict)
    _sig_chart_ready = pyqtSignal(str, str, dict)

    def __init__(
        self,
        parent=None,
        *,
        feed: Optional[RamdiskTdxDataFeed] = None,
        pos_manager: Optional[FollowPositionManager] = None,
        registry: Optional[StrategyRegistry] = None,
        feature_engine: Optional[IncrementalVWAPFeatureEngine] = None,
        auto_start_timer: bool = True,
        layout_config_path: Optional[str | Path] = None,
    ):
        super().__init__(None)
        self._py_parent = parent
        self.setObjectName("FollowStrategyManagerDialog")
        self.setAttribute(Qt.WidgetAttribute.WA_QuitOnClose, False)
        self.setWindowTitle("⚡ 实盘跟单策略管理器 (RAMDisk+TDD+TDX直连 · 只读机械执行)")
        self.resize(1360, 760)
        self.setMinimumSize(640, 380)

        self._feed = feed or RamdiskTdxDataFeed()
        self._pos_mgr = pos_manager or FollowPositionManager()
        self._registry = registry or get_strategy_registry()
        self._engine = feature_engine or IncrementalVWAPFeatureEngine()
        self._escalator = DisciplineEscalator(90)
        self._layout_path = Path(layout_config_path) if layout_config_path else _layout_config_path()

        self._closed = False
        self._cycle_running = False
        self._replay_running = False
        self._seeded_codes: set[str] = set()
        self._seeded_trade_day: str = ""
        self._selected_code: str = ""
        self._last_rows: List[Dict[str, Any]] = []
        self._last_signals: Dict[str, StrategySignal] = {}
        self._poll_sec: int = 2
        self._chart_days: int = 5
        self._chart_mode: str = "5d"     # 1d | 3d | 5d | 10d | 20d | day
        self._daily_kline_mem: Dict[Tuple[str, str], Dict[str, Any]] = {}
        self._chart_loading_keys: set[Tuple[str, str]] = set()
        self._default_col_widths: Tuple[int, ...] = (98, 62, 74, 88, 92, 62, 86, 175, 165, 86, 130, 68, 128)
        self._chart_maximized: bool = False
        self._saved_normal_split_sizes: List[int] = [270, 460]
        self._restoring_layout: bool = False
        self._syncing_selection: bool = False
        self._closing_with_ats: bool = False
        self._is_open_state: bool = True
        self._last_status_text: str = "⚡ 就绪 | 仅跟踪持仓与自选池，零主线程IO"
        self._last_window_title: str = ""
        self._layout_save_timer = QTimer(self)
        self._layout_save_timer.setSingleShot(True)
        self._layout_save_timer.setInterval(300)
        self._layout_save_timer.timeout.connect(lambda: self._save_layout(sync=False))

        # 磁吸标准属性（与 CommandCenterDialog / QtMagneticDockAdapter 契约对齐）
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
        self._status_revert_timer.timeout.connect(self._restore_status_text)

        self._sig_cycle_ready.connect(self._apply_cycle_payload)
        self._sig_replay_ready.connect(self._apply_replay_summary)
        self._sig_chart_ready.connect(self._apply_async_chart_payload)

        try:
            from tk_gui_modules.magnetic_dock import bind_qt_magnetic_dock
            self._magnetic_dock = bind_qt_magnetic_dock(
                self,
                title="跟单策略",
                accent_color="#00e676",
                margin=35,
                allow_bottom=True,
                min_width=640,
                min_height=380,
                on_state_saved=lambda: self._save_layout(sync=False),
                on_status_message=self._on_magnetic_status,
                on_after_show=self._on_after_dock_show,
            )
        except Exception:
            self._magnetic_dock = None

        self._build_ui()
        self._restore_layout()

        self._timer = QTimer(self)
        self._timer.setInterval(self._poll_sec * 1000)
        self._timer.timeout.connect(self.refresh_async)
        if auto_start_timer:
            self._timer.start()
            QTimer.singleShot(80, self.refresh_async)

    def _build_ui(self) -> None:
        self.setStyleSheet("""
            QWidget#FollowStrategyManagerDialog { background-color: #0d121a; color: #e2e8f0; }
            QTableView, QTableWidget { background-color: #111827; color: #e2e8f0; gridline-color: #1f2937; selection-background-color: #1e3a5f; font-size: 9pt; }
            QHeaderView::section { background-color: #1a2332; color: #94a3b8; border: 1px solid #263242; padding: 3px; font-size: 8.5pt; }
            QPushButton { background-color: #1e293b; color: #e2e8f0; border: 1px solid #334155; border-radius: 4px; padding: 4px 8px; font-size: 8.5pt; }
            QPushButton:hover { background-color: #334155; }
            QPushButton:checked { background-color: #1d4ed8; color: #ffffff; border: 1px solid #60a5fa; font-weight: bold; }
            QPushButton[periodBtn="true"] { background-color: #162030; color: #94a3b8; border: 1px solid #334155; padding: 3px 10px; border-radius: 4px; }
            QPushButton[periodBtn="true"]:hover { background-color: #243447; color: #f8fafc; border: 1px solid #475569; }
            QPushButton[periodBtn="true"]:checked { background-color: #0f766e; color: #fef08a; border: 1px solid #2dd4bf; font-weight: bold; }
            QComboBox, QSpinBox { background-color: #131a24; color: #e2e8f0; border: 1px solid #334155; border-radius: 3px; padding: 2px 4px; }
            QCheckBox { color: #e2e8f0; font-size: 8.5pt; spacing: 4px; }
            QTabWidget::pane { border: 1px solid #263242; background-color: #0d121a; }
            QTabBar::tab { background-color: #161f2c; color: #94a3b8; padding: 5px 14px; border: 1px solid #263242; }
            QTabBar::tab:selected { background-color: #1e3a5f; color: #34d399; font-weight: bold; }
        """)
        root = QVBoxLayout(self)
        root.setContentsMargins(8, 8, 8, 8)
        root.setSpacing(6)

        # 顶栏状态与工具按钮
        top = QHBoxLayout()
        self.lbl_status = QLabel("⚡ 就绪 | 仅跟踪持仓与自选池，零主线程IO")
        self.lbl_status.setStyleSheet("color: #ffd54f; font-weight: bold; font-size: 9.5pt;")
        top.addWidget(self.lbl_status, 1)

        self.btn_import = QPushButton("📂 导入TDX成交")
        self.btn_paste = QPushButton("📋 粘贴TDX")
        self.btn_add = QPushButton("➕ 登记持仓/观察")
        self.btn_mode = QPushButton("🌅 尾盘模式")
        self.btn_params = QPushButton("⚙️ 参数热调")
        self.btn_replay = QPushButton("📊 历史回放")
        self.btn_escape_replay = QPushButton("🎯 逃逸回放")
        self.btn_escape_replay.setToolTip("批量回放当前池近20日「钟摆逃逸」异动信号，统计 T+1 冲高与波段胜率")
        self.chk_show_obs = QCheckBox("小仓观察(<=100)")
        self.chk_show_obs.setChecked(True)
        self.chk_on_top = QCheckBox("📌置顶")
        self.chk_on_top.setChecked(self.stays_on_top)
        self.chk_on_top.setToolTip("切换窗口置顶 (T 键)；开启置顶自动退出贴边磁吸，取消置顶恢复原贴边")
        self.spin_interval = QSpinBox()
        self.spin_interval.setRange(1, 10)
        self.spin_interval.setValue(self._poll_sec)
        self.spin_interval.setSuffix("s")
        self.spin_interval.setToolTip("TDX 直连轮询间隔 (秒)")

        self.btn_import.clicked.connect(self._on_import_tdx_file)
        self.btn_paste.clicked.connect(self._on_paste_tdx)
        self.btn_add.clicked.connect(self._on_add_position)
        self.btn_mode.clicked.connect(self._on_toggle_entry_mode)
        self.btn_params.clicked.connect(self._on_open_params)
        self.btn_replay.clicked.connect(self._on_run_replay)
        self.btn_escape_replay.clicked.connect(self._on_run_escape_replay)
        self.chk_show_obs.toggled.connect(lambda _v: self.refresh_async())
        self.chk_on_top.toggled.connect(self._on_stays_on_top_toggled)
        self.spin_interval.valueChanged.connect(self._on_interval_changed)

        for w in (
            self.btn_import, self.btn_paste, self.btn_add, self.btn_mode,
            self.btn_params, self.btn_replay, self.btn_escape_replay, self.spin_interval,
            self.chk_show_obs, self.chk_on_top,
        ):
            top.addWidget(w)
        root.addLayout(top)

        # 主分割器
        self.v_split = QSplitter(Qt.Orientation.Vertical)

        # 上区：差量 QTableView + 快捷执行栏
        up_w = QWidget()
        ul = QVBoxLayout(up_w)
        ul.setContentsMargins(0, 0, 0, 0)
        self.model = FollowPositionsTableModel(self)
        self.table = QTableView()
        self.table.setModel(self.model)
        self.table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.table.setWordWrap(False)
        self.table.setTextElideMode(Qt.TextElideMode.ElideRight)
        self.table.verticalHeader().setVisible(False)
        self.table.verticalHeader().setDefaultSectionSize(24)
        hdr = self.table.horizontalHeader()
        hdr.setStretchLastSection(True)
        hdr.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        hdr.customContextMenuRequested.connect(self._on_header_context_menu)
        for ci, cw in enumerate(self._default_col_widths):
            self.table.setColumnWidth(ci, cw)
        hdr.sectionResized.connect(self._on_layout_dirty)
        self.table.selectionModel().currentRowChanged.connect(self._on_current_row_changed)
        self.table.clicked.connect(self._on_row_clicked)
        self.table.doubleClicked.connect(self._on_row_double_clicked)
        self.table.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.table.customContextMenuRequested.connect(self._on_context_menu)
        ul.addWidget(self.table, 1)

        act_bar = QHBoxLayout()
        self.btn_ack = QPushButton("✅ 按建议确认执行")
        self.btn_ack_custom = QPushButton("✏️ 自定义部分成交")
        self.btn_snooze = QPushButton("🔕 暂缓复鸣5分钟")
        self.btn_refresh = QPushButton("🔄 立即刷新")
        self.btn_ack.clicked.connect(self._on_confirm_suggested)
        self.btn_ack_custom.clicked.connect(self._on_confirm_custom)
        self.btn_snooze.clicked.connect(self._on_snooze_selected)
        self.btn_refresh.clicked.connect(self.refresh_async)
        for b in (self.btn_ack, self.btn_ack_custom, self.btn_snooze, self.btn_refresh):
            act_bar.addWidget(b)
        act_bar.addStretch()
        self.lbl_perf = QLabel("单帧耗时: - ms")
        self.lbl_perf.setStyleSheet("color: #64748b; font-size: 8.5pt;")
        act_bar.addWidget(self.lbl_perf)
        ul.addLayout(act_bar)
        self.v_split.addWidget(up_w)

        # 下区：双 Tab（微缩双副图 + 回放诊断）
        self.tabs = QTabWidget()
        chart_wrap = QWidget()
        cwl = QVBoxLayout(chart_wrap)
        cwl.setContentsMargins(2, 2, 2, 2)
        cwl.setSpacing(2)
        chart_bar = QHBoxLayout()
        lbl_period = QLabel("周期:")
        lbl_period.setStyleSheet("color: #cbd5e1; font-weight: bold; font-size: 8.5pt;")
        chart_bar.addWidget(lbl_period)
        self._mode_btns: Dict[str, QPushButton] = {}
        for mode_key, lbl in (("1d", "当日"), ("3d", "3日"), ("5d", "5日"), ("10d", "10日"), ("20d", "20日"), ("day", "日线")):
            b = QPushButton(lbl)
            b.setProperty("periodBtn", True)
            b.setCheckable(True)
            b.setChecked(mode_key == self._chart_mode)
            b.clicked.connect(lambda _c, m=mode_key: self._set_chart_mode(m))
            self._mode_btns[mode_key] = b
            chart_bar.addWidget(b)
        self.btn_zoom_reset = QPushButton("↺ 复原缩放")
        self.btn_zoom_reset.setToolTip("重置分时缩放至全视口（也可右键单击图表或按 0 键）")
        self.btn_zoom_max = QPushButton("🔍 放大(X)")
        self.btn_zoom_max.setCheckable(True)
        self.btn_zoom_max.setToolTip("一键全窗放大/还原多日 VWAP 买卖点图（快捷键 X，Esc 还原）")
        chart_bar.addWidget(self.btn_zoom_reset)
        chart_bar.addWidget(self.btn_zoom_max)
        chart_bar.addStretch()
        hint = QLabel("A/D切周期  ↑↓翻股联动  滚轮缩放  左键拖拽  右键复原  X放大  T置顶")
        hint.setStyleSheet("color: #94a3b8; font-size: 8pt;")
        chart_bar.addWidget(hint)
        cwl.addLayout(chart_bar)
        self.mini_chart = MiniMultiDayVWAPWidget()
        self.btn_zoom_reset.clicked.connect(self.mini_chart.reset_zoom)
        self.btn_zoom_max.clicked.connect(self.toggle_chart_maximize)
        self.mini_chart.double_clicked.connect(self.toggle_chart_maximize)
        cwl.addWidget(self.mini_chart, 1)
        self.tabs.addTab(chart_wrap, "📈 多日 VWAP (VW/3V/5V/20V) + OBV(30) 买卖点结构图")

        rep_w = QWidget()
        rl = QVBoxLayout(rep_w)
        self.lbl_replay_summary = QLabel("点击右上角【📊 历史回放】对最近 TDX 历史成交执行严格因果回放评分卡")
        self.lbl_replay_summary.setStyleSheet("color: #cbd5e1; font-size: 9pt;")
        rl.addWidget(self.lbl_replay_summary)
        self.tbl_replay = QTableWidget(0, 8)
        self.tbl_replay.setHorizontalHeaderLabels(["代码", "名称", "买入日", "实盘盈亏", "策略首报", "首报规则", "策略盈亏", "净改善"])
        self.tbl_replay.horizontalHeader().setStretchLastSection(True)
        self.tbl_replay.cellClicked.connect(self._on_replay_row_clicked)
        rl.addWidget(self.tbl_replay, 1)
        self.tabs.addTab(rep_w, "📊 历史成交回放诊断与迭代评分卡")

        self.v_split.addWidget(self.tabs)
        self.v_split.setSizes([270, 460])
        self.v_split.splitterMoved.connect(self._on_layout_dirty)
        root.addWidget(self.v_split, 1)

    # ── 后台轮询周期 ──────────────────────────────────────────────────────────
    def refresh_async(self) -> None:
        if self._closed or self._cycle_running:
            return
        self._cycle_running = True
        threading.Thread(target=self._run_cycle_worker, name="FollowStrategyPoll", daemon=True).start()

    def _run_cycle_worker(self) -> None:
        try:
            positions = self._pos_mgr.list_positions(
                include_closed=False,
                include_observers=self.chk_show_obs.isChecked(),
            )
            codes = [p.code for p in positions]
            if not codes:
                self._sig_cycle_ready.emit({"rows": [], "perf": self._engine.get_latency_stats(), "alerts": []})
                return

            # 跨日早盘自动重置 _seeded_codes 与日线缓存，确保次日重新加载当日/多日分时
            from ats.execution_follow.ramdisk_tdx_feed import _resolve_active_trade_date
            cur_td = _resolve_active_trade_date()
            if self._seeded_trade_day != cur_td:
                self._seeded_trade_day = cur_td
                self._seeded_codes.clear()
                self._daily_kline_mem.clear()

            # Stage 1 & 多日分时缓存懒加载
            for c in codes:
                d_ctx = self._feed.load_daily_context(c, full=False)
                self._engine.set_daily_context(c, d_ctx)
                self._feed.schedule_full_daily_enrich(c, on_done=lambda ctx, _c=c: self._engine.set_daily_context(_c, ctx))
                if c not in self._seeded_codes:
                    bars = self._feed.load_multiday_bars(c, max_days=5)
                    today_bars = self._feed.fetch_today_minute_bars(c)
                    if today_bars:
                        today_d = today_bars[-1].date
                        bars = [b for b in bars if b.date != today_d] + today_bars
                    if bars:
                        self._engine.seed_multiday_bars(
                            c, bars, trade_date=cur_td, preserve_today_if_missing=False
                        )
                    self._seeded_codes.add(c)

            # L3: TDX 批量直连 Quotes
            quotes = self._feed.fetch_batch_quotes(codes)
            now_ts = time.time()
            rows: List[Dict[str, Any]] = []
            alerts: List[Tuple[FollowPositionState, StrategySignal]] = []
            total_delay_cost = 0.0
            p0_cnt = 0
            p1_cnt = 0
            buy_cnt = 0

            for pos in positions:
                q = quotes.get(pos.code) or {"code": pos.code, "name": pos.name, "price": 0.0}
                feat = self._engine.update_quote(q, now_ts=now_ts)
                strat = self._registry.get_for_code(pos.code)
                if pos.current_shares > 0:
                    sig = strat.evaluate_position(pos, feat, now_ts)
                    pos = self._pos_mgr.update_signal_state(pos.code, sig, current_price=feat.price, now_ts=now_ts)
                else:
                    sig = strat.evaluate_entry(feat, now_ts)

                delay_sec, delay_yuan, delay_pct = self._pos_mgr.compute_delay_cost(pos, feat.price, now_ts=now_ts)
                if delay_yuan < 0:
                    total_delay_cost += delay_yuan
                if sig.urgency == URG_P0 and sig.is_sell_action:
                    p0_cnt += 1
                elif sig.urgency == URG_P1 and sig.is_sell_action:
                    p1_cnt += 1
                elif sig.action == ACT_BUY_TRIGGER:
                    buy_cnt += 1

                if self._escalator.should_alert(pos, sig, now_ts=now_ts):
                    self._pos_mgr.mark_alerted(pos.code, now_ts=now_ts)
                    alerts.append((pos, sig))

                pnl_pct = ((feat.price / pos.cost_price - 1.0) * 100.0) if (pos.cost_price > 0 and feat.price > 0) else 0.0
                daily = feat.daily
                z_lbl = _ZONE_LABEL.get(daily.daily_zone if daily else "UNKNOWN", "-")
                td_txt = f" 卖{daily.td_sell}" if (daily and daily.td_sell >= 5) else (f" 买{daily.td_buy}" if (daily and daily.td_buy >= 5) else "")
                vwap_txt = (
                    f"{feat.vw_today:.2f}/{feat.v3:.2f}/{feat.v5:.2f}/{feat.v20:.2f}"
                    if feat.is_valid
                    else "-"
                )
                obv_tag = "OBV弱" if feat.obv_below_maobv else "OBV强"
                if feat.obv_top_divergence:
                    obv_tag = "OBV顶背离"
                vol_obv_txt = f"{feat.turnover_pct:.1f}%({feat.virtual_turnover_ratio:.1f}x) {obv_tag}"
                if feat.vwap_reject_count > 0:
                    vol_obv_txt += f" 阻×{feat.vwap_reject_count}"

                act_txt = f"{sig.rule_tag}"
                if sig.suggested_shares > 0:
                    act_txt += f" {sig.suggested_shares}股"
                delay_txt = (
                    f"{int(delay_sec//60):02d}:{int(delay_sec%60):02d} {delay_yuan:+,.0f}({delay_pct:+.2f}%)"
                    if pos.pending_action and delay_sec > 0
                    else "-"
                )

                rows.append({
                    "code": pos.code,
                    "name": resolve_cn_stock_name(pos.code, pos.name, feat.name),
                    "strategy_id": strat.strategy_id,
                    "strategy_name": strat.display_name[:8],
                    "shares_text": f"{pos.current_shares}/{pos.sellable_shares}",
                    "price_text": f"{pos.cost_price:.2f}/{feat.price:.2f}" if feat.price > 0 else f"{pos.cost_price:.2f}/-",
                    "pnl_pct": round(pnl_pct, 2),
                    "pnl_text": f"{pnl_pct:+.2f}%" if (pos.cost_price > 0 and feat.price > 0) else "-",
                    "daily_text": z_lbl + td_txt,
                    "vwap_text": vwap_txt,
                    "vol_obv_text": vol_obv_txt,
                    "obv_below_maobv": feat.obv_below_maobv,
                    "phase": pos.phase,
                    "phase_text": _PHASE_LABEL.get(pos.phase, pos.phase),
                    "action": sig.action,
                    "urgency": sig.urgency,
                    "action_text": act_txt,
                    "inval_text": f"{sig.invalidation_price:.2f}" if sig.invalidation_price > 0 else "-",
                    "delay_text": delay_txt,
                    "reason_cn": sig.reason_cn,
                    "cost_price": pos.cost_price,
                    "inval_price": sig.invalidation_price,
                    "current_price": feat.price,
                    "suggested_shares": sig.suggested_shares,
                    "rule_id": sig.rule_id,
                })

            self._sig_cycle_ready.emit({
                "rows": rows,
                "perf": self._engine.get_latency_stats(),
                "p0": p0_cnt, "p1": p1_cnt, "buy": buy_cnt,
                "total_delay_cost": round(total_delay_cost, 1),
                "alerts": alerts,
                "tdx_err": self._feed.last_tdx_error,
            })
        except Exception as exc:
            logger.debug("[FollowStrategyManagerDialog] 轮询异常: %s", exc)
        finally:
            self._cycle_running = False

    def _apply_cycle_payload(self, payload: Dict[str, Any]) -> None:
        if self._closed:
            return
        rows = payload.get("rows") or []
        vbar = self.table.verticalScrollBar()
        saved_vscroll = vbar.value() if vbar is not None else 0
        self._last_rows = rows
        self.model.update_rows(rows)
        if vbar is not None and vbar.value() != saved_vscroll:
            vbar.setValue(saved_vscroll)

        perf = payload.get("perf") or {}
        err = payload.get("tdx_err") or ""
        p0 = int(payload.get("p0", 0) or 0)
        p1 = int(payload.get("p1", 0) or 0)
        buy = int(payload.get("buy", 0) or 0)
        dcost = float(payload.get("total_delay_cost", 0.0) or 0.0)
        status_text = (
            f"⚡ 监控 {len(rows)} 只 | 🔴清仓:{p0}  🟡减仓:{p1}  🟢出手:{buy}  "
            f"| 拖延代价:{dcost:+,.0f}元" + (f"  | ⚠TDX:{err[:24]}" if err else "")
        )
        self._last_status_text = status_text
        self.lbl_status.setText(status_text)
        dock_title = _format_follow_dock_window_title(len(rows), p0, p1, buy)
        if dock_title != self._last_window_title:
            self._last_window_title = dock_title
            self.setWindowTitle(dock_title)
        self.lbl_perf.setText(
            f"单帧耗时: p50={perf.get('p50_ms', 0):.2f}ms p95={perf.get('p95_ms', 0):.2f}ms max={perf.get('max_ms', 0):.2f}ms"
        )

        # 刷新并锁定当前选中行（不触发重复联动信号）
        if not self._selected_code and rows:
            self._selected_code = rows[0]["code"]
        if self._selected_code:
            target_r = self.model.find_row_by_code(self._selected_code)
            if target_r < 0 and rows:
                target_r = 0
                self._selected_code = rows[0]["code"]
            if target_r >= 0 and self.table.currentIndex().row() != target_r:
                self._syncing_selection = True
                try:
                    self.table.selectRow(target_r)
                finally:
                    self._syncing_selection = False
            self._update_mini_chart(self._selected_code)

        # 语音/弹窗复鸣（测试环境自动静音）
        alerts = payload.get("alerts") or []
        if alerts and not _is_pytest():
            self._dispatch_alerts(alerts)

    def _dispatch_alerts(self, alerts: List[Tuple[FollowPositionState, StrategySignal]]) -> None:
        try:
            from ats.alert_notifier import AlertNotifier
            notifier = AlertNotifier.get_instance()
            for pos, sig in alerts[:2]:
                src = "跟单清仓预警" if sig.urgency == URG_P0 else "跟单策略执行"
                msg = f"{sig.rule_tag} {sig.suggested_shares}股 | {sig.reason_cn}"
                notifier.notify_trading_signal(
                    code=pos.code, name=pos.name, action=sig.rule_tag,
                    price=sig.trigger_price, reason=msg, source=src, parent=self,
                )
        except Exception as exc:
            logger.debug("[FollowStrategyManagerDialog] 播报通知异常: %s", exc)

    def _on_layout_dirty(self, *_args) -> None:
        if self._restoring_layout or self._chart_maximized:
            return
        self._layout_save_timer.start()

    def _on_header_context_menu(self, pos) -> None:
        menu = QMenu(self)
        a_reset = menu.addAction("🔄 恢复默认列宽")
        a_fit = menu.addAction("↔️ 按内容自适应列宽")
        chosen = menu.exec(self.table.horizontalHeader().mapToGlobal(pos))
        if chosen == a_reset:
            for ci, cw in enumerate(self._default_col_widths):
                self.table.setColumnWidth(ci, cw)
            self._save_layout()
        elif chosen == a_fit:
            self.table.resizeColumnsToContents()
            self._save_layout()

    def _set_chart_days(self, days: int) -> None:
        m = {1: "1d", 3: "3d", 5: "5d", 10: "10d", 20: "20d"}.get(int(days), "5d")
        self._set_chart_mode(m)

    def _set_chart_mode(self, mode_key: str) -> None:
        if mode_key not in ("1d", "3d", "5d", "10d", "20d", "day"):
            mode_key = "5d"
        changed = (mode_key != self._chart_mode)
        self._chart_mode = mode_key
        if mode_key.endswith("d"):
            self._chart_days = int(mode_key[:-1])
        for k, b in self._mode_btns.items():
            b.setChecked(k == self._chart_mode)
        if changed:
            self.mini_chart.reset_zoom()
        if self._selected_code:
            self._update_mini_chart(self._selected_code)
        self._on_layout_dirty()

    def _apply_async_chart_payload(self, code: str, mode_key: str, pl: Dict[str, Any]) -> None:
        self._chart_loading_keys.discard((code, mode_key))
        if self._closed or not pl:
            return
        if mode_key == "day":
            from ats.execution_follow.ramdisk_tdx_feed import _resolve_active_trade_date
            self._daily_kline_mem[(code, _resolve_active_trade_date())] = pl
        if self._selected_code == code and self._chart_mode == mode_key:
            row = next((r for r in self._last_rows if r["code"] == code), None)
            pos = self._pos_mgr.get_position(code)
            cost = float(row.get("cost_price", 0.0) or 0.0) if row else (pos.cost_price if pos else 0.0)
            inval = float(row.get("inval_price", 0.0) or 0.0) if row else 0.0
            self.mini_chart.set_payload(pl, cost_price=cost, inval_price=inval, period_key=mode_key)

    def toggle_chart_maximize(self) -> None:
        """X 键/按钮/双击图表快速全窗放大或还原多日 VWAP 买卖点大图。"""
        if not self._chart_maximized:
            cur_sizes = self.v_split.sizes()
            if sum(cur_sizes) > 50 and cur_sizes[0] > 40:
                self._saved_normal_split_sizes = list(cur_sizes)
            self.tabs.setCurrentIndex(0)
            self._chart_maximized = True
            self.btn_zoom_max.blockSignals(True)
            self.btn_zoom_max.setChecked(True)
            self.btn_zoom_max.setText("🗗 还原(X)")
            self.btn_zoom_max.blockSignals(False)
            self.v_split.setSizes([0, max(480, self.height() - 60)])
        else:
            self._chart_maximized = False
            self.btn_zoom_max.blockSignals(True)
            self.btn_zoom_max.setChecked(False)
            self.btn_zoom_max.setText("🔍 放大(X)")
            self.btn_zoom_max.blockSignals(False)
            sizes = self._saved_normal_split_sizes if (len(self._saved_normal_split_sizes) == 2 and self._saved_normal_split_sizes[0] > 40) else [270, 460]
            self.v_split.setSizes(list(sizes))
        if self._selected_code:
            self._update_mini_chart(self._selected_code)

    def _step_selected_row(self, delta: int) -> None:
        rc = self.model.rowCount()
        if rc <= 0:
            return
        cur = self.table.currentIndex().row()
        if cur < 0:
            cur = self.model.find_row_by_code(self._selected_code) if self._selected_code else 0
        nxt = max(0, min(rc - 1, cur + delta))
        if nxt != cur or not self._selected_code:
            self.table.selectRow(nxt)

    def _on_current_row_changed(self, current: QModelIndex, _previous: QModelIndex) -> None:
        if self._syncing_selection or not current.isValid():
            return
        row = self.model.get_row(current.row())
        if not row:
            return
        code = row["code"]
        if code != self._selected_code:
            self._selected_code = code
            self._update_mini_chart(code)
            self.code_selected.emit(code, row["name"])

    def rotate_period(self, delta: int) -> str:
        """对齐 SBC 的 A/D 周期轮转：-1 切换上一周期，+1 切换下一周期。"""
        try:
            idx = _CHART_MODES.index(self._chart_mode)
        except ValueError:
            idx = _CHART_MODES.index("5d")
        nxt = _CHART_MODES[(idx + int(delta)) % len(_CHART_MODES)]
        self._set_chart_mode(nxt)
        return nxt

    def keyPressEvent(self, event) -> None:  # noqa: N802
        focus_w = QApplication.focusWidget()
        in_text_input = isinstance(focus_w, (QLineEdit, QSpinBox, QDoubleSpinBox))
        key = event.key()
        mods = event.modifiers()
        if not in_text_input:
            no_ctrl_alt = not (mods & (Qt.KeyboardModifier.ControlModifier | Qt.KeyboardModifier.AltModifier))
            if key == Qt.Key.Key_A and no_ctrl_alt:
                self.rotate_period(-1)
                event.accept()
                return
            if key == Qt.Key.Key_D and no_ctrl_alt:
                self.rotate_period(1)
                event.accept()
                return
            if key == Qt.Key.Key_T and mods == Qt.KeyboardModifier.NoModifier:
                self._toggle_stay_on_top()
                event.accept()
                return
            if key == Qt.Key.Key_X:
                self.toggle_chart_maximize()
                event.accept()
                return
            if key == Qt.Key.Key_0:
                self.mini_chart.reset_zoom()
                event.accept()
                return
            _mode_shortcuts = {
                Qt.Key.Key_1: "1d", Qt.Key.Key_2: "3d", Qt.Key.Key_3: "5d",
                Qt.Key.Key_4: "10d", Qt.Key.Key_5: "20d", Qt.Key.Key_6: "day",
            }
            if key in _mode_shortcuts:
                self._set_chart_mode(_mode_shortcuts[key])
                event.accept()
                return
            if key in (Qt.Key.Key_Up, Qt.Key.Key_Down, Qt.Key.Key_PageUp, Qt.Key.Key_PageDown):
                # 放大态或焦点不在表格上时，同样支持键盘上下翻股联动！
                if self._chart_maximized or focus_w is not self.table:
                    step = -1 if key == Qt.Key.Key_Up else (1 if key == Qt.Key.Key_Down else (-3 if key == Qt.Key.Key_PageUp else 3))
                    self._step_selected_row(step)
                    event.accept()
                    return
            if getattr(self, "_magnetic_dock", None) and self._magnetic_dock.handle_key_press(event):
                return
            if key == Qt.Key.Key_Escape:
                if self._chart_maximized:
                    self.toggle_chart_maximize()
                elif self.anchor_edge and not self.is_hidden_state and not self.stays_on_top:
                    self.hide_to_edge()
                event.accept()
                return
        super().keyPressEvent(event)

    def _update_mini_chart(self, code: str) -> None:
        c6 = norm_code6(code)
        pos = self._pos_mgr.get_position(c6)
        strat = self._registry.get_for_code(c6)
        row = next((r for r in self._last_rows if r["code"] == c6), None)
        cost = float(row.get("cost_price", 0.0) or 0.0) if row else (pos.cost_price if pos else 0.0)
        inval = float(row.get("inval_price", 0.0) or 0.0) if row else 0.0
        if self._chart_maximized and row:
            self.mini_chart.set_summary_banner(f"{row.get('pnl_text', '')} | {row.get('action_text', '')} | 红:{row.get('inval_text', '-')} (↑↓翻股·X还原)")
        else:
            self.mini_chart.set_summary_banner("")

        if self._chart_mode == "day":
            from ats.execution_follow.ramdisk_tdx_feed import _resolve_active_trade_date
            cached = self._daily_kline_mem.get((c6, _resolve_active_trade_date()))
            if cached:
                self.mini_chart.set_payload(cached, cost_price=cost, inval_price=inval, period_key="day")
            key = (c6, "day")
            if key not in self._chart_loading_keys:
                self._chart_loading_keys.add(key)

                def _load_day() -> None:
                    pl_d = self._feed.load_daily_kline_payload(c6, dl=120, pos=pos)
                    self._sig_chart_ready.emit(c6, "day", pl_d)

                threading.Thread(target=_load_day, name=f"FollowDayKline-{c6}", daemon=True).start()
            return

        pl = self._engine.get_mini_chart_payload(c6, max_days=self._chart_days, pos=pos, strategy=strat)
        self.mini_chart.set_payload(pl, cost_price=cost, inval_price=inval, period_key=self._chart_mode)

        # 当日分时若点数过少（例如刚被外部稀疏包覆盖或尚未补齐），后台一次性自愈拉取 1m 分时
        if self._chart_mode == "1d" and len(pl.get("prices") or []) < 10:
            key = (c6, "heal_1d")
            if key not in self._chart_loading_keys:
                self._chart_loading_keys.add(key)

                def _load_1d() -> None:
                    try:
                        td_bars = self._feed.fetch_today_minute_bars(c6)
                        if td_bars:
                            self._engine.seed_multiday_bars(c6, td_bars)
                            pl_1d = self._engine.get_mini_chart_payload(c6, max_days=1, pos=pos, strategy=strat)
                            self._sig_chart_ready.emit(c6, "1d", pl_1d)
                    finally:
                        self._chart_loading_keys.discard(key)

                threading.Thread(target=_load_1d, name=f"FollowHeal1D-{c6}", daemon=True).start()

        # 若切换至 10日/20日 且内存历史天数不足，后台异步经 TDX 补齐
        if self._chart_days >= 10 and int(pl.get("days_count", 0) or 0) < self._chart_days:
            key = (c6, self._chart_mode)
            if key not in self._chart_loading_keys:
                self._chart_loading_keys.add(key)
                req_days = self._chart_days

                def _load_md() -> None:
                    bars = self._feed.fetch_multiday_intraday_from_tdx(c6, days=req_days)
                    if bars:
                        self._engine.seed_multiday_bars(c6, bars)
                        pl_md = self._engine.get_mini_chart_payload(c6, max_days=req_days, pos=pos, strategy=strat)
                        self._sig_chart_ready.emit(c6, f"{req_days}d", pl_md)
                    else:
                        self._chart_loading_keys.discard(key)

                threading.Thread(target=_load_md, name=f"FollowMD-{c6}-{req_days}", daemon=True).start()

    def focus_code(self, code: str) -> None:
        c6 = norm_code6(code)
        r = self.model.find_row_by_code(c6)
        if r >= 0:
            self.table.selectRow(r)
            self._selected_code = c6
            self._update_mini_chart(c6)

    # ── 交互动作 ──────────────────────────────────────────────────────────────
    def _selected_row_dict(self) -> Optional[Dict[str, Any]]:
        idxs = self.table.selectionModel().selectedRows()
        if not idxs:
            return None
        return self.model.get_row(idxs[0].row())

    def _on_row_clicked(self, idx: QModelIndex) -> None:
        row = self.model.get_row(idx.row())
        if not row:
            return
        changed = (row["code"] != self._selected_code)
        self._selected_code = row["code"]
        self._update_mini_chart(row["code"])
        if changed:
            self.code_selected.emit(row["code"], row["name"])

    def _on_row_double_clicked(self, idx: QModelIndex) -> None:
        row = self.model.get_row(idx.row())
        if row:
            self.open_sbc_requested.emit(row["code"], row["name"])

    def _on_context_menu(self, pos) -> None:
        row = self._selected_row_dict()
        if not row:
            return
        menu = QMenu(self)
        a_ack = menu.addAction("✅ 按建议确认执行")
        a_custom = menu.addAction("✏️ 自定义部分成交")
        a_snooze = menu.addAction("🔕 暂缓复鸣 5 分钟")
        a_sbc = menu.addAction("📈 打开 SBC 分时图")
        a_del = menu.addAction("🗑 移除跟踪")
        chosen = menu.exec(self.table.viewport().mapToGlobal(pos))
        if chosen == a_ack:
            self._on_confirm_suggested()
        elif chosen == a_custom:
            self._on_confirm_custom()
        elif chosen == a_snooze:
            self._on_snooze_selected()
        elif chosen == a_sbc:
            self.open_sbc_requested.emit(row["code"], row["name"])
        elif chosen == a_del:
            self._pos_mgr.remove_position(row["code"])
            self.refresh_async()

    def _on_confirm_suggested(self) -> None:
        row = self._selected_row_dict()
        if not row:
            return
        qty = int(row.get("suggested_shares", 0) or 0)
        if qty <= 0:
            QMessageBox.information(self, "提示", "当前标的暂无待执行卖出指令。")
            return
        self._pos_mgr.confirm_execution(
            row["code"],
            sold_shares=qty,
            exec_price=float(row.get("current_price", 0.0) or row.get("cost_price", 0.0)),
            action=str(row.get("action", "")),
            rule_id=str(row.get("rule_id", "")),
        )
        self.refresh_async()

    def _on_confirm_custom(self) -> None:
        row = self._selected_row_dict()
        if not row:
            return
        qty, ok = QInputDialog.getInt(self, "自定义部分成交", f"{row['code']} {row['name']} 实际卖出股数:", int(row.get("suggested_shares", 100) or 100), 1, 10_000_000, 100)
        if not ok:
            return
        px, ok2 = QInputDialog.getDouble(self, "成交价格", "实际成交价:", float(row.get("current_price", 0.0) or row.get("cost_price", 10.0)), 0.01, 100000.0, 3)
        if not ok2:
            return
        self._pos_mgr.confirm_execution(
            row["code"], sold_shares=qty, exec_price=px,
            action=str(row.get("action", "")), rule_id=str(row.get("rule_id", "")),
        )
        self.refresh_async()

    def _on_snooze_selected(self) -> None:
        row = self._selected_row_dict()
        if row:
            self._pos_mgr.snooze(row["code"], 300)
            self.lbl_status.setText(f"🔕 已暂缓 {row['code']} {row['name']} 复鸣 5 分钟")

    def _on_import_tdx_file(self) -> None:
        fp, _ = QFileDialog.getOpenFileName(self, "选择 TDX 历史成交/持仓文件", "", "Text/CSV (*.txt *.csv *.tsv);;All (*.*)")
        if not fp:
            return
        cnt = self._pos_mgr.import_from_tdx_file(fp)
        self._seeded_codes.clear()
        QMessageBox.information(self, "导入完成", f"已导入/更新 {cnt} 只标的（仅只读解析，绝不自动下单）。")
        self.refresh_async()

    def _on_paste_tdx(self) -> None:
        txt = QApplication.clipboard().text()
        if not txt:
            return
        cnt = self._pos_mgr.import_from_tdx_text(txt)
        self._seeded_codes.clear()
        self.lbl_status.setText(f"📋 已从剪贴板导入 {cnt} 只标的")
        self.refresh_async()

    def _on_add_position(self) -> None:
        dlg = AddFollowPositionDialog(self)
        if dlg.exec() != QDialog.DialogCode.Accepted:
            return
        c6, shares, cost, bdate = dlg.get_values()
        if not c6:
            return
        self._pos_mgr.upsert_position(
            code=c6,
            shares=shares,
            cost_price=cost,
            buy_date=bdate if shares > 0 else "",
        )
        self._seeded_codes.discard(c6)
        self._selected_code = c6
        self.refresh_async()

    def _on_toggle_entry_mode(self) -> None:
        strat = self._registry.get("vwap_multiday_structure")
        cur = str(strat.params.get("entry_mode", "tail_priority"))
        nxt = "all_day" if cur == "tail_priority" else "tail_priority"
        self._registry.update_strategy_params(strat.strategy_id, {"entry_mode": nxt}, note="切换买入时段模式")
        self.btn_mode.setText("🌅 尾盘模式" if nxt == "tail_priority" else "⏱ 全天模式")
        self.refresh_async()

    def _on_open_params(self) -> None:
        dlg = FollowStrategyParamDialog(self._registry, "vwap_multiday_structure", self)
        if dlg.exec() == QDialog.DialogCode.Accepted:
            self.refresh_async()

    def _on_interval_changed(self, sec: int) -> None:
        self._poll_sec = int(sec)
        self._timer.setInterval(self._poll_sec * 1000)
        self._on_layout_dirty()

    def _load_stays_on_top(self) -> bool:
        try:
            if self._layout_path.is_file():
                d = json.loads(self._layout_path.read_text(encoding="utf-8"))
                if isinstance(d, dict):
                    return bool(d.get("stays_on_top", False))
        except Exception:
            pass
        return False

    def _docked_refresh_interval_ms(self) -> int:
        return max(6000, int(self._poll_sec) * 3000)

    def _on_magnetic_status(self, message: str) -> None:
        if hasattr(self, "lbl_status") and message:
            self.lbl_status.setText(f"🧲 {message}")
            self._status_revert_timer.start()

    def _restore_status_text(self) -> None:
        if hasattr(self, "lbl_status"):
            self.lbl_status.setText(self._last_status_text)

    def _on_after_dock_show(self, was_hidden: bool) -> None:
        if hasattr(self, "_timer") and not self._closed and not _is_pytest():
            self._timer.setInterval(self._poll_sec * 1000)
            if not self._timer.isActive():
                self._timer.start()
        if was_hidden and self._selected_code:
            self._update_mini_chart(self._selected_code)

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

    def is_open_for_restore(self) -> bool:
        return not self._closed and (self.isVisible() or bool(getattr(self, "is_hidden_state", False)))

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
            dock = getattr(self, "_magnetic_dock", None)
            edge = dock.get_anchor_edge() if dock else self.anchor_edge
            rect = QRect(self.normal_geometry or self.geometry())
            self._top_restore_dock = (edge, rect, bool(self.is_hidden_state)) if edge else None
            self.snap_timer.stop()
            self.hover_timer.stop()
            if dock is not None:
                dock.on_stays_on_top_changed(True)
            self.anchor_edge = None
            self.normal_geometry = None
            self.is_hidden_state = False
            set_window_opacity_safe(self, 1.0)
        self.stays_on_top = enable
        try:
            from ats.ui.styles import set_seamless_stay_on_top
            set_seamless_stay_on_top(self, enable)
        except Exception:
            self.setWindowFlag(Qt.WindowType.WindowStaysOnTopHint, self.stays_on_top)
            if self.isVisible():
                self.show()
        if not enable and self._top_restore_dock:
            edge, rect, was_hidden = self._top_restore_dock
            self._top_restore_dock = None
            dock = getattr(self, "_magnetic_dock", None)
            if dock is not None:
                dock.apply_arranged_geometry(edge, (rect.x(), rect.y(), rect.width(), rect.height()))
                if was_hidden:
                    dock.hide_to_edge()
        self._on_layout_dirty()

    # ── 回放诊断 ──────────────────────────────────────────────────────────────
    def _on_run_replay(self) -> None:
        if self._replay_running:
            return
        fp, _ = QFileDialog.getOpenFileName(
            self, "选择历史成交查询文本执行回放",
            str(Path(os.path.expanduser("~")) / "Documents"),
            "Text/CSV (*.txt *.csv *.tsv);;All (*.*)",
        )
        if not fp:
            return
        self._replay_running = True
        self.lbl_replay_summary.setText("⏳ 正在基于 RAMDisk + tdd 执行严格因果回放...")
        self.tabs.setCurrentIndex(1)

        def _work() -> None:
            try:
                strat = self._registry.get("vwap_multiday_structure")
                res = run_replay_scorecard(fp, feed=self._feed, strategy=strat)
                self._sig_replay_ready.emit(res)
            except Exception as exc:
                self._sig_replay_ready.emit({"error": str(exc)})
            finally:
                self._replay_running = False

        threading.Thread(target=_work, name="FollowReplayWorker", daemon=True).start()

    def _on_replay_row_clicked(self, row: int, _col: int) -> None:
        it = self.tbl_replay.item(row, 0)
        if it is None:
            return
        code = norm_code6(it.text())
        if code:
            self.focus_code(code)
            self.tabs.setCurrentIndex(0)

    def _on_run_escape_replay(self) -> None:
        if self._replay_running:
            return
        codes = [r["code"] for r in self._last_rows if r.get("code")]
        if not codes:
            codes = [p.code for p in self._pos_mgr.list_positions(include_closed=False, include_observers=True)]
        if not codes:
            QMessageBox.information(self, "提示", "当前监控池为空，请先导入/登记观察股。")
            return
        self._replay_running = True
        self.lbl_replay_summary.setText(f"⏳ 正在对 {len(codes)} 只标的执行近 20 日「钟摆逃逸」异动统计回放...")
        self.tabs.setCurrentIndex(1)

        def _work() -> None:
            try:
                res = run_pendulum_escape_watchlist_replay(codes, feed=self._feed, days=20)
                self._sig_replay_ready.emit(res)
            except Exception as exc:
                self._sig_replay_ready.emit({"error": str(exc)})
            finally:
                self._replay_running = False

        threading.Thread(target=_work, name="FollowEscapeReplay", daemon=True).start()

    def _apply_replay_summary(self, res: Dict[str, Any]) -> None:
        if res.get("error"):
            self.lbl_replay_summary.setText(f"❌ 回放失败: {res['error']}")
            return
        if res.get("mode") == "pendulum_escape":
            self.tbl_replay.setHorizontalHeaderLabels(["代码", "名称", "触发日/时", "形态(评分)", "触发价", "T+1最高%", "波段盈亏%", "退出/原因"])
            self.lbl_replay_summary.setText(
                f"🎯 钟摆逃逸统计 ({res.get('codes_count', 0)}股 × {res.get('days', 20)}日) | "
                f"捕获 {res.get('total_signals', 0)} 次 | 胜率 {res.get('win_rate_pct', 0.0):.1f}% | "
                f"T+1冲高均 {res.get('avg_t1_high_pct', 0.0):+.2f}% | 波段均盈 {res.get('avg_wave_pnl_pct', 0.0):+.2f}% "
                f"(点击任意行跳回结构图)"
            )
            evs = res.get("events") or []
            self.tbl_replay.setRowCount(len(evs))
            for i, e in enumerate(evs):
                vals = [
                    e.get("code", ""), e.get("name", ""),
                    f"{e.get('entry_date', '')} {e.get('entry_hhmm', '')}",
                    f"{e.get('title', '')}({e.get('score', 0)})",
                    f"{float(e.get('entry_price', 0.0)):.2f}",
                    f"{float(e.get('t1_high_pct', 0.0)):+.2f}%",
                    f"{float(e.get('wave_pnl_pct', 0.0)):+.2f}%",
                    str(e.get("exit_reason", "")),
                ]
                for j, v in enumerate(vals):
                    self.tbl_replay.setItem(i, j, QTableWidgetItem(str(v)))
            return
        self.tbl_replay.setHorizontalHeaderLabels(["代码", "名称", "买入日", "实盘盈亏", "策略首报", "首报规则", "策略盈亏", "净改善"])
        self.lbl_replay_summary.setText(
            f"覆盖 {res.get('covered_trips', 0)}/{res.get('total_trips', 0)} 笔 | "
            f"实盘:{res.get('actual_pnl_total', 0):+,.0f}元 | "
            f"策略:{res.get('strat_pnl_total', 0):+,.0f}元 | "
            f"净改善:{res.get('delta_pnl_total', 0):+,.0f}元 | 报告: {os.path.basename(res.get('md_path', ''))}"
        )
        rows = [r for r in (res.get("results") or []) if not str(r.get("note", "")).startswith("无买后分钟缓存")]
        self.tbl_replay.setRowCount(len(rows))
        for i, r in enumerate(rows):
            vals = [
                r["code"], r["name"], r["buy_date"],
                f"{r['actual_pnl']:+,.0f} ({r['actual_pnl_pct']:+.1f}%)",
                r["strat_first_signal_dt"] or "-",
                r["strat_first_signal_rule"] or "-",
                f"{r['strat_pnl']:+,.0f} ({r['strat_pnl_pct']:+.1f}%)",
                f"{r['delta_pnl']:+,.0f}",
            ]
            for j, v in enumerate(vals):
                self.tbl_replay.setItem(i, j, QTableWidgetItem(str(v)))

    # ── 布局持久化与生命周期 ──────────────────────────────────────────────────
    def _save_layout(self, sync: bool = False) -> None:
        _ = sync  # atomic os.replace 始终同步落盘
        try:
            if self.anchor_edge and hasattr(self, "_magnetic_dock") and self._magnetic_dock:
                gx, gy, gw, gh = self._magnetic_dock.get_normal_rect()
            else:
                g = (
                    self.normal_geometry
                    if (self.is_hidden_state and self.normal_geometry is not None)
                    else (self.normalGeometry() if self.isMaximized() else self.geometry())
                )
                gx, gy, gw, gh = int(g.x()), int(g.y()), int(g.width()), int(g.height())
            gw = max(640, int(gw))
            gh = max(380, int(gh))
            is_max = bool(self.isMaximized())
            col_widths = [int(self.table.columnWidth(ci)) for ci in range(self.model.columnCount())]
            split_sizes = (
                list(self._saved_normal_split_sizes)
                if self._chart_maximized
                else [int(x) for x in self.v_split.sizes()]
            )
            data = {
                "x": int(gx), "y": int(gy), "w": gw, "h": gh,
                "geometry": [int(gx), int(gy), gw, gh],
                "poll_sec": self._poll_sec,
                "col_widths": col_widths,
                "splitter_sizes": split_sizes,
                "chart_days": self._chart_days,
                "chart_mode": self._chart_mode,
                "show_obs": bool(self.chk_show_obs.isChecked()),
                "stays_on_top": bool(self.stays_on_top),
                "anchor_edge": None if (self.stays_on_top or is_max) else self.anchor_edge,
                "is_hidden_state": False if (self.stays_on_top or is_max) else bool(self.is_hidden_state),
                "is_maximized": is_max,
                "is_open": bool(self._is_open_state),
            }
            self._layout_path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self._layout_path.with_suffix(".json.tmp")
            tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
            os.replace(str(tmp), str(self._layout_path))
        except Exception:
            pass

    def _restore_layout(self) -> None:
        if not self._layout_path.is_file():
            return
        self._restoring_layout = True
        try:
            d = json.loads(self._layout_path.read_text(encoding="utf-8"))
            if not isinstance(d, dict):
                return
            geo = d.get("geometry")
            if isinstance(geo, list) and len(geo) == 4:
                gx, gy, gw, gh = int(geo[0]), int(geo[1]), max(640, int(geo[2])), max(380, int(geo[3]))
                target_rect = QRect(gx, gy, gw, gh)
                app = QApplication.instance()
                screens = list(app.screens()) if app is not None else []
                if screens and any(s.availableGeometry().intersects(target_rect) for s in screens):
                    self.setGeometry(target_rect)
                else:
                    self.resize(gw, gh)
            elif d.get("w", 0) >= 500 and d.get("h", 0) >= 320:
                self.resize(int(d["w"]), int(d["h"]))
                self.move(int(d.get("x", 100)), int(d.get("y", 100)))
            ps = int(d.get("poll_sec", self._poll_sec) or self._poll_sec)
            if 1 <= ps <= 10:
                self._poll_sec = ps
                self.spin_interval.setValue(ps)
            cws = d.get("col_widths")
            if isinstance(cws, list) and len(cws) == self.model.columnCount():
                for ci, w_val in enumerate(cws):
                    if int(w_val) >= 32:
                        self.table.setColumnWidth(ci, int(w_val))
            ss = d.get("splitter_sizes")
            if isinstance(ss, list) and len(ss) == 2 and sum(int(x) for x in ss) > 100 and int(ss[0]) > 40:
                self._saved_normal_split_sizes = [int(ss[0]), int(ss[1])]
                self.v_split.setSizes([int(ss[0]), int(ss[1])])
            cm = str(d.get("chart_mode", "") or "")
            if cm in self._mode_btns:
                self._chart_mode = cm
                if cm.endswith("d"):
                    self._chart_days = int(cm[:-1])
            else:
                cd = int(d.get("chart_days", self._chart_days) or self._chart_days)
                self._chart_days = cd
                self._chart_mode = {1: "1d", 3: "3d", 5: "5d", 10: "10d", 20: "20d"}.get(cd, "5d")
            for k, btn in self._mode_btns.items():
                btn.setChecked(k == self._chart_mode)
            if "show_obs" in d:
                self.chk_show_obs.setChecked(bool(d["show_obs"]))

            saved_top = bool(d.get("stays_on_top", self.stays_on_top))
            if saved_top != self.stays_on_top:
                self._on_stays_on_top_toggled(saved_top)
            elif hasattr(self, "chk_on_top"):
                self.chk_on_top.blockSignals(True)
                self.chk_on_top.setChecked(self.stays_on_top)
                self.chk_on_top.blockSignals(False)

            saved_edge = d.get("anchor_edge", None)
            saved_hidden = bool(d.get("is_hidden_state", False))
            saved_max = bool(d.get("is_maximized", False))
            if not self.stays_on_top and not saved_max and saved_edge in ("left", "right", "top", "bottom"):
                self.anchor_edge = saved_edge
                self.normal_geometry = QRect(self.geometry())
                if saved_hidden and hasattr(self, "_magnetic_dock") and self._magnetic_dock:
                    self._magnetic_dock.prepare_restored_dock(True)
        except Exception:
            pass
        finally:
            self._restoring_layout = False

    def moveEvent(self, event) -> None:  # noqa: N802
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

    def resizeEvent(self, event) -> None:  # noqa: N802
        super().resizeEvent(event)
        if (
            getattr(self, "anchor_edge", None)
            and not (self.is_hidden_state or self.isMaximized() or self.isFullScreen() or self._in_snap_action)
        ):
            self.normal_geometry = self.geometry()
        if hasattr(self, "_layout_save_timer") and self.isVisible() and not self._chart_maximized:
            self._layout_save_timer.start()

    def changeEvent(self, event) -> None:  # noqa: N802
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

    def hideEvent(self, event) -> None:  # noqa: N802
        docked = bool(getattr(self, "is_hidden_state", False)) and not self._closed
        if hasattr(self, "_timer"):
            if docked and not _is_pytest():
                self._timer.setInterval(self._docked_refresh_interval_ms())
                if not self._timer.isActive():
                    self._timer.start()
            else:
                self._timer.stop()
        if hasattr(self, "snap_timer"):
            self.snap_timer.stop()
        if hasattr(self, "hover_timer"):
            self.hover_timer.stop()
        if hasattr(self, "_layout_save_timer"):
            self._layout_save_timer.stop()
        self._save_layout(sync=False)
        super().hideEvent(event)

    def showEvent(self, event) -> None:  # noqa: N802
        was_closed = self._closed
        self._closed = False
        self._closing_with_ats = False
        self._is_open_state = True
        if was_closed and hasattr(self, "_magnetic_dock") and self._magnetic_dock:
            self._magnetic_dock.on_window_reopened()
        super().showEvent(event)
        docked = bool(getattr(self, "is_hidden_state", False))
        if hasattr(self, "_timer") and not _is_pytest():
            self._timer.setInterval(self._docked_refresh_interval_ms() if docked else self._poll_sec * 1000)
            if not self._timer.isActive():
                self._timer.start()
        if not docked and self.anchor_edge and not self.stays_on_top and hasattr(self, "hover_timer") and not self.hover_timer.isActive():
            self.hover_timer.start()
        self._save_layout(sync=False)

    def closeEvent(self, event) -> None:  # noqa: N802
        closing_with_ats = bool(
            getattr(self, "_closing_with_ats", False)
            or getattr(self._py_parent, "_is_closing", False)
            or getattr(self._py_parent, "_is_exiting", False)
            or os.environ.get("ATS_IS_CLOSING") == "1"
        )
        self._is_open_state = bool(self.is_open_for_restore() and closing_with_ats)
        self._closed = True
        for tname in ("_timer", "snap_timer", "hover_timer", "_layout_save_timer", "_status_revert_timer"):
            t = getattr(self, tname, None)
            if t is not None:
                t.stop()
        self._save_layout(sync=True)
        if getattr(self, "_magnetic_dock", None):
            self._magnetic_dock.on_window_closed()
        if closing_with_ats and getattr(self, "_feed", None) is not None:
            self._feed.close()
        super().closeEvent(event)
