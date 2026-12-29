# -*- coding: utf-8 -*-
"""
crypto_tide_v3/ui/follow_strategy_view.py
-----------------------------------------
双击打开的「潮汐钟摆 V3 交易跟单策略视图」（独立于 ATS，零污染现有 UI）。

功能：
1. 原生暗黑 Pro QPainter 双副图 `CryptoVWAPFollowChartWidget`：
   - 滚轮以光标为中心缩放、左键拖拽平移、右键复原全视口、双击放大/还原(X)、悬停十字准线；
   - 多日分时结构模式（`1d / 3d / 5d / 10d / 20d`）：每日 UTC 振幅黄框、多空底色带、
     滚动 `VW/3V/5V/20V`、预埋突破/止损/TP1/成本线、模拟买卖点与量能/`OBV(30)`；
   - 多周期 K 线模式（`15m / 1h / 4h / day(D) / week(W) / month(M)`）：
     蜡烛图 + `MA5/MA10/MA20/MA60` + 预埋结构线 + 量能/`OBV(30)` + 智能抽稀 X 轴刻度；
   - 顶栏悬停条全宽覆盖防图例重叠；20日分时日期刻度自动防挤压。
2. 完整快捷键体系（`eventFilter` 防子控件吞键）：
   - `A / D`：循环切换全部 11 个周期；
   - `1~9`：`1=1d, 2=3d, 3=5d, 4=10d, 5=20d, 6=日(D), 7=周(W), 8=月(M), 9=1h`；
   - `↑ / ↓`：上一只/下一只币；`PageUp / PageDown`：快翻 3 只；
   - `X` / 双击图表：全窗放大/还原主图；
   - `0 / R` / 右键图表：复原全视口缩放；
   - `← / →`：左/右平移视口；`+ / = / -`：放大/缩小；
   - `T`：切换窗口置顶；
   - `Esc`：放大态先还原，否则关闭窗口。
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from PyQt6.QtCore import QByteArray, QEvent, QPointF, QRectF, Qt, QTimer, pyqtSignal
from PyQt6.QtGui import QBrush, QColor, QFont, QPainter, QPen, QPolygonF
from PyQt6.QtWidgets import (
    QApplication,
    QComboBox,
    QDialog,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QPushButton,
    QSpinBox,
    QDoubleSpinBox,
    QSplitter,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from crypto_tide_v3.config import format_crypto_price, get_crypto_name
from crypto_tide_v3.service import CryptoAutoEngineService

_PERIOD_MODES: Tuple[Tuple[str, str], ...] = (
    ("1d", "当日"),
    ("3d", "3日"),
    ("5d", "5日"),
    ("10d", "10日"),
    ("20d", "20日"),
    ("15m", "15m"),
    ("1h", "1h"),
    ("4h", "4h"),
    ("day", "日D"),
    ("week", "周W"),
    ("month", "月M"),
)
_PERIOD_KEYS: Tuple[str, ...] = tuple(m for m, _ in _PERIOD_MODES)
_PERIOD_LABELS: Dict[str, str] = dict(_PERIOD_MODES)

_COLOR_UP = "#ff5252"     # A股/ATS标准：上涨 / 盈利红
_COLOR_DOWN = "#00e676"   # A股/ATS标准：下跌 / 亏损绿
_COLOR_FLAT = "#cbd5e1"   # 平盘 / 0 灰白
_KLINE_UP = "#ef4444"     # 阳线 / 上涨量柱红
_KLINE_DOWN = "#10b981"   # 阴线 / 下跌量柱绿


def _pnl_qcolor(val: float) -> QColor:
    if val > 0:
        return QColor(_COLOR_UP)
    if val < 0:
        return QColor(_COLOR_DOWN)
    return QColor(_COLOR_FLAT)

_MODE_SHORTCUTS: Dict[int, str] = {
    Qt.Key.Key_1: "1d",
    Qt.Key.Key_2: "3d",
    Qt.Key.Key_3: "5d",
    Qt.Key.Key_4: "10d",
    Qt.Key.Key_5: "20d",
    Qt.Key.Key_6: "day",
    Qt.Key.Key_7: "week",
    Qt.Key.Key_8: "month",
    Qt.Key.Key_9: "1h",
}


def _is_pytest() -> bool:
    return bool(os.environ.get("PYTEST_CURRENT_TEST") or "pytest" in sys.modules)


def _layout_path() -> Path:
    if _is_pytest():
        return Path(tempfile.gettempdir()) / "pytest_crypto_v3_follow_layout.json"
    try:
        from sys_utils import get_app_root, get_conf_path
        return Path(get_conf_path("crypto_v3_follow_layout.json", get_app_root()))
    except Exception:
        return Path(tempfile.gettempdir()) / "crypto_v3_follow_layout.json"


class CryptoVWAPFollowChartWidget(QWidget):
    """原生极速 QPainter 多日分时 VWAP + 多周期 K 线 (15m~M) + 量能/OBV(30) 双副图。"""

    double_clicked = pyqtSignal()

    def __init__(self, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self.setMinimumHeight(340)
        self.setMouseTracking(True)
        self.setFocusPolicy(Qt.FocusPolicy.WheelFocus)
        self._payload: Dict[str, Any] = {}
        self._view_start: int = 0
        self._view_end: int = 0
        self._hover_idx: int = -1
        self._hover_pos: Optional[QPointF] = None
        self._crosshair_locked: bool = False
        self._crosshair_idx: int = -1
        self._press_pos: Optional[QPointF] = None
        self._press_dragged: bool = False
        self._last_hover_ts: float = 0.0
        self._last_hover_pt: Optional[QPointF] = None
        self._is_panning: bool = False
        self._pan_start_x: float = 0.0
        self._pan_orig_start: int = 0
        self._pan_orig_end: int = 0
        self._last_symbol: str = ""
        self._last_mode: str = ""
        self._geom_cache: Tuple[Any, ...] = (10.0, 100.0, 0, 0, 0)
        self._plot_metrics: Dict[str, float] = {}
        self._period_toast_text: str = ""
        self._period_toast_timer = QTimer(self)
        self._period_toast_timer.setSingleShot(True)
        self._period_toast_timer.setInterval(1100)
        self._period_toast_timer.timeout.connect(self._clear_period_toast)

    def show_period_toast(self, text: str) -> None:
        self._period_toast_text = str(text or "")
        if self._period_toast_text:
            self._period_toast_timer.start()
        else:
            self._period_toast_timer.stop()
        self.update()

    def _clear_period_toast(self) -> None:
        self._period_toast_text = ""
        self.update()

    def set_payload(self, payload: Dict[str, Any]) -> None:
        pl = payload or {}
        sym = str(pl.get("symbol", "") or "")
        mode = str(pl.get("period_mode") or pl.get("chart_mode") or "")
        prices = pl.get("prices") or []
        n = len(prices)
        old_n = len(self._payload.get("prices") or [])
        was_full = old_n > 0 and self._view_start <= 0 and self._view_end >= old_n
        self._payload = pl

        if sym != self._last_symbol or mode != self._last_mode or old_n == 0 or was_full or self._view_end <= self._view_start:
            self._last_symbol = sym
            self._last_mode = mode
            self._view_start = 0
            self._view_end = n
            self._hover_idx = -1
            self._crosshair_locked = False
            self._crosshair_idx = -1
        else:
            vis = max(1, min(n, self._view_end - self._view_start))
            if self._view_end >= old_n - 2 or self._view_end > n:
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

    def is_zoomed(self) -> bool:
        n = len(self._payload.get("prices") or [])
        return n > 0 and (self._view_start > 0 or (self._view_end > 0 and self._view_end < n))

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
        n = len(self._payload.get("prices") or [])
        min_vis = 12 if self._payload.get("chart_mode") == "kline" else 24
        if n <= min_vis:
            self._view_start = 0
            self._view_end = n
            self.update()
            return
        vs = max(0, min(self._view_start, n - 2))
        ve = max(vs + 2, min(self._view_end or n, n))
        cur_vis = ve - vs
        new_vis = int(round(cur_vis * (0.78 if delta_y > 0 else 1.28)))
        new_vis = max(min_vis, min(n, new_vis))
        if new_vis == cur_vis:
            return
        ratio = max(0.0, min(1.0, float(anchor_ratio)))
        anchor = vs + cur_vis * ratio
        new_s = max(0, min(n - new_vis, int(round(anchor - new_vis * ratio))))
        self._view_start = new_s
        self._view_end = new_s + new_vis
        self.update()

    def pan_by_ratio(self, delta_ratio: float) -> None:
        n = len(self._payload.get("prices") or [])
        if n <= 0:
            return
        vs = max(0, min(self._view_start, n - 1))
        ve = max(vs + 1, min(self._view_end or n, n))
        vis = ve - vs
        if vis >= n:
            return
        shift = int(round(vis * float(delta_ratio)))
        if shift == 0:
            shift = 1 if delta_ratio > 0 else -1
        ns = max(0, min(n - vis, vs + shift))
        self._view_start = ns
        self._view_end = ns + vis
        self.update()

    def wheelEvent(self, event) -> None:  # noqa: N802
        dy = event.angleDelta().y() or event.pixelDelta().y()
        if dy != 0:
            left_pad, plot_w, _vs, _ve, _n = self._geom_cache
            ratio = (event.position().x() - left_pad) / max(plot_w, 10.0)
            self.zoom_by(dy, anchor_ratio=ratio)
            event.accept()
            return
        super().wheelEvent(event)

    def mouseDoubleClickEvent(self, event) -> None:  # noqa: N802
        if event.button() == Qt.MouseButton.LeftButton:
            self.double_clicked.emit()
            event.accept()
            return
        super().mouseDoubleClickEvent(event)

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
            left_pad, plot_w, vs, ve, n = self._geom_cache[:5]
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
            if not dragged and len(self._geom_cache) >= 5:
                left_pad, plot_w, vs, ve, n = self._geom_cache[:5]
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

    def mouseMoveEvent(self, event) -> None:  # noqa: N802
        left_pad, plot_w, vs, ve, n = self._geom_cache[:5]
        if n <= 0 or plot_w <= 10:
            return
        pos = event.position()
        x = pos.x()
        if self._press_pos is not None:
            dxp = pos.x() - self._press_pos.x()
            dyp = pos.y() - self._press_pos.y()
            if (dxp * dxp + dyp * dyp) > 16.0:
                self._press_dragged = True
        if self._is_panning:
            vis = self._pan_orig_end - self._pan_orig_start
            dx_bars = int(round((self._pan_start_x - x) / plot_w * vis))
            ns = max(0, min(n - vis, self._pan_orig_start + dx_bars))
            self._view_start = ns
            self._view_end = ns + vis
            self.update()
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
        if left_pad <= x <= left_pad + plot_w:
            vis = max(1, ve - vs)
            rel_idx = int(round((x - left_pad) / plot_w * max(0, vis - 1)))
            self._hover_idx = max(vs, min(ve - 1, vs + rel_idx))
            self.update()
        elif not self._crosshair_locked and self._hover_idx != -1:
            self._hover_idx = -1
            self.update()

    def leaveEvent(self, event) -> None:  # noqa: N802
        self._hover_pos = None
        self._last_hover_pt = None
        if not self._crosshair_locked:
            self._hover_idx = -1
        self.setCursor(Qt.CursorShape.ArrowCursor)
        self.update()
        super().leaveEvent(event)

    def paintEvent(self, event) -> None:  # noqa: N802
        del event
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        w, h = self.width(), self.height()
        p.fillRect(0, 0, w, h, QColor("#0d121a"))

        pl = self._payload
        prices_all = pl.get("prices") or []
        total_n = len(prices_all)
        if total_n == 0:
            p.setPen(QColor("#94a3b8"))
            p.setFont(QFont("Microsoft YaHei", 10))
            p.drawText(self.rect(), Qt.AlignmentFlag.AlignCenter, "暂无 K 线数据（等待后台异步拉取对齐…）")
            return

        vs = max(0, min(self._view_start, total_n - 1))
        ve = max(vs + 1, min(self._view_end or total_n, total_n))
        n = ve - vs
        left_pad, right_pad, top_pad, bot_pad = 10, 106, 26, 16
        plot_w = max(60, w - left_pad - right_pad)
        split_y = int(h * 0.72)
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

        if pl.get("chart_mode") in ("kline", "day"):
            self._paint_kline(p, w, h, left_pad, right_pad, plot_w, top_pad, top_h, split_y, bot_top, bot_h, vs, ve, total_n)
            self._paint_period_toast(p, left_pad, plot_w, top_pad)
            return

        prices = prices_all[vs:ve]
        vwaps = (pl.get("vwaps") or [])[vs:ve]
        v3_c = (pl.get("v3_curve") or [])[vs:ve]
        v5_c = (pl.get("v5_curve") or [])[vs:ve]
        v20_c = (pl.get("v20_curve") or [])[vs:ve]
        vols = (pl.get("volumes") or [])[vs:ve]
        obvs = (pl.get("obvs") or [])[vs:ve]
        maobvs = (pl.get("maobvs") or [])[vs:ve]
        dates = (pl.get("dates") or [])[vs:ve]
        hhmms = (pl.get("hhmms") or [])[vs:ve]
        day_boxes = pl.get("day_boxes") or []
        signals = pl.get("chart_signals") or []

        y_vals = list(prices)
        for seq in (vwaps, v3_c, v5_c, v20_c):
            y_vals.extend(v for v in seq if v > 0)
        if n == total_n:
            for k in ("trigger_break_px", "stop_px", "tp1_px", "cost_price"):
                fv = float(pl.get(k, 0.0) or 0.0)
                if fv > 0:
                    y_vals.append(fv)
        y_min, y_max = min(y_vals), max(y_vals)
        if y_max <= y_min:
            y_max = y_min * 1.01 + 1e-6
        pad = (y_max - y_min) * 0.08
        y_min -= pad
        y_max += pad

        def _x(i: int) -> float:
            return left_pad + (i / max(1, n - 1)) * plot_w

        def _yt(v: float) -> float:
            return top_pad + (1.0 - (v - y_min) / (y_max - y_min)) * top_h

        # 1. 交替日底纹 + 贯穿主副图的每日垂直区格线 + 振幅黄框 + 双层日序/日期标注
        p.setFont(QFont("Microsoft YaHei", 8))
        last_lbl_right = -999.0
        for d_idx, (s_i, e_i, d_s, d_hi, d_lo) in enumerate(day_boxes):
            cs, ce = max(vs, s_i), min(ve - 1, e_i)
            if cs > ce:
                continue
            x0, x1 = _x(cs - vs), _x(ce - vs)
            bw = max(2.0, x1 - x0)
            short_d = d_s[5:] if len(d_s) >= 10 else d_s

            # 1a. 奇数日交替微弱底纹（贯穿主图与副图）
            if d_idx % 2 == 1:
                p.fillRect(QRectF(x0, top_pad, bw, (split_y - top_pad)), QColor(255, 255, 255, 8))
                p.fillRect(QRectF(x0, bot_top, bw, bot_h), QColor(255, 255, 255, 8))

            # 1b. 贯穿主图与副图的新交易日垂直区格虚线
            if d_idx > 0 and s_i >= vs:
                p.setPen(QPen(QColor(148, 163, 184, 130), 1.0, Qt.PenStyle.DashLine))
                p.drawLine(QPointF(x0, top_pad), QPointF(x0, bot_top + bot_h))

            # 1c. 每日振幅黄框（柔和描边）
            y0 = max(top_pad, min(split_y - 4, _yt(d_hi)))
            y1 = max(top_pad, min(split_y - 4, _yt(d_lo)))
            p.setPen(QPen(QColor(234, 179, 8, 70), 1))
            p.setBrush(QBrush(QColor(234, 179, 8, 10)))
            p.drawRect(QRectF(x0, y0, bw, max(2.0, y1 - y0)))

            # 1d. 日区块顶部 D1/D2 日序小胶囊
            day_tag = f"D{d_idx + 1}"
            if bw >= 52.0:
                cap_txt = f"{day_tag} {short_d}"
                cap_w = min(bw - 2.0, 68.0)
                cap_rect = QRectF(x0 + 2.0, top_pad + 2.0, cap_w, 14.0)
                p.fillRect(cap_rect, QColor(30, 41, 59, 175))
                p.setFont(QFont("Consolas", 7))
                p.setPen(QColor("#e2e8f0"))
                p.drawText(cap_rect, Qt.AlignmentFlag.AlignCenter, cap_txt)
            elif bw >= 22.0:
                cap_rect = QRectF(x0 + 1.0, top_pad + 2.0, min(bw - 1.0, 24.0), 13.0)
                p.fillRect(cap_rect, QColor(30, 41, 59, 165))
                p.setFont(QFont("Consolas", 7))
                p.setPen(QColor("#e2e8f0"))
                p.drawText(cap_rect, Qt.AlignmentFlag.AlignCenter, day_tag)

            # 1e. 主副图分隔线处 MM-DD 标签（按像素间距防重叠）
            cx = (x0 + x1) * 0.5
            if cx - 22.0 >= last_lbl_right:
                p.setFont(QFont("Microsoft YaHei", 8))
                p.setPen(QColor("#cbd5e1"))
                p.drawText(QRectF(cx - 24.0, split_y + 1, 48.0, 15), Qt.AlignmentFlag.AlignCenter, short_d)
                last_lbl_right = cx + 26.0

        p.setPen(QPen(QColor("#1e293b"), 1))
        p.drawLine(QPointF(left_pad, split_y), QPointF(left_pad + plot_w, split_y))

        # 2. 多空底色填充（价格 vs VWAP）
        if len(vwaps) == n:
            for i in range(1, n):
                if len(dates) == n and dates[i] != dates[i - 1]:
                    continue
                poly = QPolygonF([
                    QPointF(_x(i - 1), _yt(prices[i - 1])),
                    QPointF(_x(i), _yt(prices[i])),
                    QPointF(_x(i), _yt(vwaps[i])),
                    QPointF(_x(i - 1), _yt(vwaps[i - 1])),
                ])
                p.setBrush(QBrush(QColor(239, 68, 68, 36) if prices[i] >= vwaps[i] else QColor(16, 185, 129, 32)))
                p.setPen(Qt.PenStyle.NoPen)
                p.drawPolygon(poly)

        # 3. 预埋结构线与持仓成本线
        self._draw_ref_lines(p, pl, left_pad, plot_w, y_min, y_max, _yt)

        # 4. 滚动均价线与价格线
        def _curve(seq: List[float], color: str, width: float, style=Qt.PenStyle.SolidLine, break_days: bool = False):
            if len(seq) != n:
                return
            p.setPen(QPen(QColor(color), width, style))
            for i in range(1, n):
                if break_days and len(dates) == n and dates[i] != dates[i - 1]:
                    continue
                if seq[i - 1] > 0 and seq[i] > 0:
                    p.drawLine(QPointF(_x(i - 1), _yt(seq[i - 1])), QPointF(_x(i), _yt(seq[i])))

        _curve(v20_c, "#a855f7", 1.1, Qt.PenStyle.DotLine)
        _curve(v5_c, "#38bdf8", 1.2)
        _curve(v3_c, "#fb923c", 1.2)
        _curve(vwaps, "#facc15", 1.4, break_days=True)
        _curve(prices, "#f8fafc", 1.7)

        # 5. 趋势回调箭头与买卖点胶囊标记
        self._draw_trend_arrows(p, pl.get("trend_arrows") or [], vs, ve, _x, _yt)
        self._draw_signals(p, signals, vs, ve, left_pad, prices, _x, _yt)

        # 6. 右轴价格刻度
        self._draw_right_axis(p, left_pad, right_pad, plot_w, y_min, y_max, _yt)

        # 7. 副图：成交量 + OBV(30)/MAOBV(30)
        o_min, o_max = self._paint_vol_obv(p, left_pad, plot_w, bot_top, bot_h, prices, vols, obvs, maobvs, _x)
        self._plot_metrics.update({
            "y_min": float(y_min),
            "y_max": float(y_max),
            "o_min": float(o_min),
            "o_max": float(o_max),
        })

        # 8. 顶部图例（悬停/锁定时全宽覆盖）+ SBC 同款十字查价线/双轴胶囊/浮动 HUD
        res_tag = f"·{pl.get('bar_resolution', '1m')}" if pl.get("bar_resolution") else ""
        p_lbl = _PERIOD_LABELS.get(str(pl.get("period_mode") or pl.get("chart_mode") or ""), "")
        act_days = int(pl.get("actual_days") or len(day_boxes))
        zoom_tag = f"  [{n}/{total_n}]" if n < total_n else ""
        esc_sum = pl.get("escape_summary") or {}
        esc_cnt = int(esc_sum.get("count", 0) or 0)
        esc_tag = (
            f"  | 逃逸:{esc_cnt}次(胜率{float(esc_sum.get('win_rate_pct', 0.0)):.0f}% 均{float(esc_sum.get('avg_pnl_pct', 0.0)):+.2f}%)"
            if esc_cnt > 0
            else ""
        )
        legend = f"{pl.get('symbol', '')} ({pl.get('name', '')}) [{p_lbl}·实{act_days}天{res_tag}]{zoom_tag}  白:现价 黄:VW 橙:3V 青:5V 紫:20V{esc_tag}"
        active_idx = self._crosshair_idx if (self._crosshair_locked and vs <= self._crosshair_idx < ve) else self._hover_idx
        if vs <= active_idx < ve:
            hi = active_idx - vs
            hx = _x(hi)
            hp = prices[hi]
            if self._crosshair_locked and (self._hover_pos is None or active_idx == self._crosshair_idx):
                hy = _yt(hp)
            elif self._hover_pos is not None and top_pad <= self._hover_pos.y() <= bot_top + bot_h:
                hy = float(self._hover_pos.y())
            else:
                hy = _yt(hp)
            if top_pad <= hy <= split_y - 2:
                cursor_px = y_max - ((hy - top_pad) / max(1.0, float(top_h))) * (y_max - y_min)
            else:
                cursor_px = hp
            local_dates = (pl.get("local_dates") or [])[vs:ve]
            local_hhmms = (pl.get("local_hhmms") or [])[vs:ve]
            tz_lbl = str(pl.get("tz_label") or "本地")
            if hi < len(local_dates) and hi < len(local_hhmms):
                dt_s = f"{local_dates[hi]} {local_hhmms[hi]}"
                axis_dt = f"{local_dates[hi][5:] if len(local_dates[hi]) >= 10 else local_dates[hi]} {local_hhmms[hi]}"
            elif hi < len(dates) and hi < len(hhmms):
                dt_s = f"{dates[hi]} {hhmms[hi]}"
                axis_dt = f"{dates[hi][5:] if len(dates[hi]) >= 10 else dates[hi]} {hhmms[hi]}"
            else:
                dt_s = ""
                axis_dt = ""
            vw_v = vwaps[hi] if hi < len(vwaps) else 0.0
            v3_v = v3_c[hi] if hi < len(v3_c) else 0.0
            v5_v = v5_c[hi] if hi < len(v5_c) else 0.0
            v20_v = v20_c[hi] if hi < len(v20_c) else 0.0
            vol_v = vols[hi] if hi < len(vols) else 0.0
            obv_ok = (hi < len(obvs) and hi < len(maobvs) and obvs[hi] >= maobvs[hi])
            base_px = prices[0] if prices else hp
            d_chg = hp - base_px
            p_chg = (d_chg / max(1e-9, base_px)) * 100.0 if base_px > 0 else 0.0
            disp_vw = ((hp - vw_v) / max(1e-9, vw_v)) * 100.0 if vw_v > 0 else 0.0
            cur_diff = ((cursor_px - hp) / max(1e-9, hp)) * 100.0 if hp > 0 else 0.0
            hover_txt = (
                f"{pl.get('symbol', '')} [{p_lbl}·实{act_days}天{res_tag}]  {dt_s} ({tz_lbl})  |  "
                f"价 {format_crypto_price(hp)}  光标 {format_crypto_price(cursor_px)}({cur_diff:+.2f}%)  "
                f"VW {format_crypto_price(vw_v) if vw_v > 0 else '--'}  3V {format_crypto_price(v3_v) if v3_v > 0 else '--'}"
            )
            p.fillRect(QRectF(0, 0, w, 22), QColor(13, 18, 26, 240))
            p.setFont(QFont("Microsoft YaHei", 8, QFont.Weight.Bold))
            p.setPen(QColor("#38bdf8"))
            p.drawText(QRectF(left_pad, 2, w - left_pad - 8, 18), Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter, hover_txt)
            self._draw_crosshair_overlay(
                p, left_pad, right_pad, plot_w, top_pad, top_h, split_y, bot_top, bot_h,
                hx, hy, axis_dt, cursor_px, o_min, o_max,
                title=f"[{p_lbl}] {pl.get('symbol', '')} {'🔒' if self._crosshair_locked else ''}",
                time_val=f"{dt_s} ({tz_lbl})",
                rows=[
                    (f"现价:{format_crypto_price(hp)}", _COLOR_UP if d_chg > 0 else (_COLOR_DOWN if d_chg < 0 else _COLOR_FLAT),
                     f"均价:{format_crypto_price(vw_v) if vw_v > 0 else '--'}", "#facc15"),
                    (f"涨跌:{p_chg:+.2f}%", _COLOR_UP if d_chg > 0 else (_COLOR_DOWN if d_chg < 0 else _COLOR_FLAT),
                     f"偏VW:{disp_vw:+.2f}%", _COLOR_UP if disp_vw > 0 else _COLOR_DOWN),
                    (f"光标:{format_crypto_price(cursor_px)}", "#e2e8f0",
                     f"量:{vol_v:,.1f}", "#cbd5e1"),
                    (f"3V:{format_crypto_price(v3_v) if v3_v > 0 else '--'}", "#fb923c",
                     f"5V:{format_crypto_price(v5_v) if v5_v > 0 else '--'}", "#38bdf8"),
                    (f"20V:{format_crypto_price(v20_v) if v20_v > 0 else '--'}", "#a855f7",
                     f"OBV:{'强' if obv_ok else '弱'}", _COLOR_UP if obv_ok else _COLOR_DOWN),
                ],
            )
        else:
            p.setFont(QFont("Microsoft YaHei", 8))
            p.setPen(QColor("#cbd5e1"))
            p.drawText(QRectF(left_pad, 2, w - left_pad - 8, 18), Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter, legend)

        self._paint_period_toast(p, left_pad, plot_w, top_pad)

    def _paint_period_toast(self, p: QPainter, left_pad: float, plot_w: float, top_pad: float) -> None:
        if not self._period_toast_text:
            return
        tw = min(plot_w - 20.0, 300.0)
        th = 28.0
        tx = left_pad + (plot_w - tw) * 0.5
        ty = top_pad + 24.0
        rect = QRectF(tx, ty, tw, th)
        p.setBrush(QBrush(QColor(15, 23, 42, 230)))
        p.setPen(QPen(QColor("#facc15"), 1.5))
        p.drawRoundedRect(rect, 6, 6)
        p.setFont(QFont("Microsoft YaHei", 9, QFont.Weight.Bold))
        p.setPen(QColor("#fef08a"))
        p.drawText(rect, Qt.AlignmentFlag.AlignCenter, self._period_toast_text)

    def _draw_ref_lines(self, p: QPainter, pl: Dict[str, Any], left_pad: float, plot_w: float, y_min: float, y_max: float, _yt) -> None:
        defs = [
            ("trigger_break_px", "#00e5ff", Qt.PenStyle.DashLine, "突破"),
            ("tp1_px", "#00e676", Qt.PenStyle.DashLine, "TP1"),
            ("cost_price", "#facc15", Qt.PenStyle.DashLine, "成本"),
            ("stop_px", "#ef4444", Qt.PenStyle.DashDotLine, "止损"),
        ]
        p.setFont(QFont("Microsoft YaHei", 7))
        for key, color, style, tag in defs:
            val = float(pl.get(key, 0.0) or 0.0)
            if val <= 0.0 or not (y_min <= val <= y_max):
                continue
            yy = _yt(val)
            p.setPen(QPen(QColor(color), 1.1, style))
            p.drawLine(QPointF(left_pad, yy), QPointF(left_pad + plot_w, yy))
            p.setPen(QColor(color))
            p.drawText(QPointF(left_pad + 4, yy - 3), f"{tag} {format_crypto_price(val)}")

    def _draw_trend_arrows(self, p: QPainter, arrows: List[Dict[str, Any]], vs: int, ve: int, _x, _yt) -> None:
        if not arrows:
            return
        import math as _math
        pen = QPen(QColor(239, 68, 68, 195), 1.3, Qt.PenStyle.DashLine)
        for ar in arrows:
            i0 = int(ar.get("idx0", -1))
            i1 = int(ar.get("idx1", -1))
            if i1 < vs or i0 >= ve or i1 <= i0:
                continue
            ci0 = max(vs, min(ve - 1, i0))
            ci1 = max(vs, min(ve - 1, i1))
            x0, y0 = _x(ci0 - vs), _yt(float(ar.get("px0", 0.0)))
            x1, y1 = _x(ci1 - vs), _yt(float(ar.get("px1", 0.0)))
            p.setPen(pen)
            p.drawLine(QPointF(x0, y0), QPointF(x1, y1))
            ang = _math.atan2(y1 - y0, x1 - x0)
            sz = 6.0
            p1 = QPointF(x1 - sz * _math.cos(ang - 0.5), y1 - sz * _math.sin(ang - 0.5))
            p2 = QPointF(x1 - sz * _math.cos(ang + 0.5), y1 - sz * _math.sin(ang + 0.5))
            p.setPen(Qt.PenStyle.NoPen)
            p.setBrush(QBrush(QColor(239, 68, 68, 210)))
            p.drawPolygon(QPolygonF([QPointF(x1, y1), p1, p2]))

    def _draw_signals(self, p: QPainter, signals: List[Dict[str, Any]], vs: int, ve: int, left_pad: float, prices: List[float], _x, _yt) -> None:
        p.setFont(QFont("Microsoft YaHei", 7, QFont.Weight.Bold))
        placed_x: List[Tuple[float, bool]] = []
        for sig in signals:
            idx = int(sig.get("idx", -1))
            if idx < vs or idx >= ve:
                continue
            sx = _x(idx - vs)
            sy = _yt(float(sig.get("price", prices[idx - vs])))
            kind = str(sig.get("kind", ""))
            lbl = str(sig.get("label", ""))
            is_buy = "BUY" in kind
            color = QColor(_KLINE_UP) if is_buy else (QColor("#f59e0b") if kind == "SELL_S1" else QColor(_KLINE_DOWN))
            p.setBrush(QBrush(color))
            p.setPen(QPen(QColor("#0f172a"), 1))
            p.drawEllipse(QPointF(sx, sy), 4.0, 4.0)
            # 同一水平 35px 内出现多枚胶囊时自动微错开避免重叠
            overlap_cnt = sum(1 for px_prev, b_prev in placed_x if b_prev == is_buy and abs(sx - px_prev) < 35.0)
            placed_x.append((sx, is_buy))
            y_off = -20 - overlap_cnt * 15 if is_buy else 6 + overlap_cnt * 15
            rect = QRectF(max(left_pad, sx - 28), sy + y_off, 56, 14)
            p.setBrush(QBrush(QColor(color.red(), color.green(), color.blue(), 210)))
            p.setPen(Qt.PenStyle.NoPen)
            p.drawRoundedRect(rect, 3, 3)
            p.setPen(QColor("#0b0f14"))
            p.drawText(rect, Qt.AlignmentFlag.AlignCenter, lbl[:8])

    def _draw_right_axis(self, p: QPainter, left_pad: float, right_pad: float, plot_w: float, y_min: float, y_max: float, _yt) -> None:
        p.setFont(QFont("Consolas", 8))
        for k in range(5):
            val = y_min + (y_max - y_min) * (k / 4.0)
            yy = _yt(val)
            p.setPen(QPen(QColor("#1e293b"), 1, Qt.PenStyle.DotLine))
            p.drawLine(QPointF(left_pad, yy), QPointF(left_pad + plot_w, yy))
            p.setPen(QColor("#94a3b8"))
            p.drawText(QRectF(left_pad + plot_w + 4, yy - 8, right_pad - 6, 16), Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter, format_crypto_price(val))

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

        # 2. 右侧 Y 轴价格/OBV 高亮胶囊（对齐 SBC / TDX 灰白底黑色粗体）
        if top_pad <= hy <= split_y - 2:
            tag_h = 17.0
            tag_y = max(top_pad, min(split_y - tag_h, hy - tag_h * 0.5))
            tag_rect = QRectF(left_pad + plot_w + 2.0, tag_y, max(64.0, right_pad - 6.0), tag_h)
            p.setPen(QPen(QColor("#00E5FF"), 1.2))
            p.setBrush(QBrush(QColor("#E2E8F0")))
            p.drawRoundedRect(tag_rect, 2.0, 2.0)
            p.setFont(QFont("Consolas", 8, QFont.Weight.Bold))
            p.setPen(QColor("#0F172A"))
            p.drawText(tag_rect, Qt.AlignmentFlag.AlignCenter, format_crypto_price(cursor_px))
        elif bot_top <= hy <= bot_top + bot_h and o_max > o_min:
            obv_val = o_max - ((hy - bot_top) / max(1.0, bot_h)) * (o_max - o_min)
            tag_h = 16.0
            tag_y = max(bot_top, min(bot_top + bot_h - tag_h, hy - tag_h * 0.5))
            tag_rect = QRectF(left_pad + plot_w + 2.0, tag_y, max(64.0, right_pad - 6.0), tag_h)
            p.setPen(QPen(QColor("#38bdf8"), 1.0))
            p.setBrush(QBrush(QColor("#0f2942")))
            p.drawRoundedRect(tag_rect, 2.0, 2.0)
            p.setFont(QFont("Consolas", 7, QFont.Weight.Bold))
            p.setPen(QColor("#bae6fd"))
            p.drawText(tag_rect, Qt.AlignmentFlag.AlignCenter, f"OBV {obv_val:,.0f}")

        # 3. X 轴时间/日期对齐胶囊
        if axis_dt:
            p.setFont(QFont("Consolas", 7, QFont.Weight.Bold))
            tw = max(62.0, p.fontMetrics().horizontalAdvance(axis_dt) + 12.0)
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

    def _paint_vol_obv(
        self, p: QPainter, left_pad: float, plot_w: float, bot_top: float, bot_h: float,
        prices: List[float], vols: List[float], obvs: List[float], maobvs: List[float], _x,
    ) -> Tuple[float, float]:
        n = len(prices)
        max_v = max(vols) if vols else 1.0
        if max_v <= 0:
            max_v = 1.0
        bw = max(1.0, plot_w / max(1, n) * 0.7)
        for i in range(n):
            v = vols[i] if i < len(vols) else 0.0
            bh = (v / max_v) * (bot_h * 0.85)
            up = (i == 0) or (prices[i] >= prices[i - 1])
            p.fillRect(QRectF(_x(i) - bw / 2, bot_top + bot_h - bh, bw, bh), QColor(239, 68, 68, 130) if up else QColor(16, 185, 129, 130))

        o_min = 0.0
        o_max = 0.0
        if len(obvs) == n and len(maobvs) == n and n > 1:
            o_min = min(min(obvs), min(maobvs))
            o_max = max(max(obvs), max(maobvs))
            if o_max > o_min:
                def _yo(val: float) -> float:
                    return bot_top + (1.0 - (val - o_min) / (o_max - o_min)) * bot_h
                p.setPen(QPen(QColor("#f59e0b"), 1.0))
                for i in range(1, n):
                    p.drawLine(QPointF(_x(i - 1), _yo(maobvs[i - 1])), QPointF(_x(i), _yo(maobvs[i])))
                p.setPen(QPen(QColor("#38bdf8"), 1.2))
                for i in range(1, n):
                    p.drawLine(QPointF(_x(i - 1), _yo(obvs[i - 1])), QPointF(_x(i), _yo(obvs[i])))
        return float(o_min), float(o_max)

    def _paint_kline(
        self, p: QPainter, w: int, h: int, left_pad: float, right_pad: float, plot_w: float,
        top_pad: float, top_h: float, split_y: float, bot_top: float, bot_h: float,
        vs: int, ve: int, total_n: int,
    ) -> None:
        del h
        pl = self._payload
        bars = (pl.get("bars") or [])[vs:ve]
        ma5 = (pl.get("ma5") or [])[vs:ve]
        ma10 = (pl.get("ma10") or [])[vs:ve]
        ma20 = (pl.get("ma20") or [])[vs:ve]
        ma60 = (pl.get("ma60") or [])[vs:ve]
        obvs = (pl.get("obvs") or [])[vs:ve]
        maobvs = (pl.get("maobvs") or [])[vs:ve]
        signals = pl.get("chart_signals") or []
        n = len(bars)
        if n == 0:
            return

        y_vals = [b["high"] for b in bars] + [b["low"] for b in bars]
        for seq in (ma5, ma10, ma20, ma60):
            y_vals.extend(v for v in seq if v > 0)
        if n == total_n:
            for k in ("trigger_break_px", "stop_px", "tp1_px", "cost_price"):
                fv = float(pl.get(k, 0.0) or 0.0)
                if fv > 0:
                    y_vals.append(fv)
        y_min, y_max = min(y_vals), max(y_vals)
        if y_max <= y_min:
            y_max = y_min * 1.02 + 1e-6
        pad = (y_max - y_min) * 0.08
        y_min -= pad
        y_max += pad

        def _x(i: int) -> float:
            return left_pad + (i / max(1, n - 1)) * plot_w

        def _yt(v: float) -> float:
            return top_pad + (1.0 - (v - y_min) / (y_max - y_min)) * top_h

        self._draw_ref_lines(p, pl, left_pad, plot_w, y_min, y_max, _yt)
        cw = max(2.0, min(14.0, plot_w / max(1, n) * 0.65))
        for i, b in enumerate(bars):
            cx = _x(i)
            up = b["close"] >= b["open"]
            col = QColor(_KLINE_UP) if up else QColor(_KLINE_DOWN)
            p.setPen(QPen(col, 1.0))
            p.drawLine(QPointF(cx, _yt(b["high"])), QPointF(cx, _yt(b["low"])))
            y_o, y_c = _yt(b["open"]), _yt(b["close"])
            p.fillRect(QRectF(cx - cw / 2, min(y_o, y_c), cw, max(1.5, abs(y_c - y_o))), col)

        for seq, col in ((ma60, "#94a3b8"), (ma20, "#a855f7"), (ma10, "#38bdf8"), (ma5, "#facc15")):
            if len(seq) == n:
                p.setPen(QPen(QColor(col), 1.15))
                for i in range(1, n):
                    p.drawLine(QPointF(_x(i - 1), _yt(seq[i - 1])), QPointF(_x(i), _yt(seq[i])))

        prices_k = [b["close"] for b in bars]
        self._draw_signals(p, signals, vs, ve, left_pad, prices_k, _x, _yt)
        self._draw_right_axis(p, left_pad, right_pad, plot_w, y_min, y_max, _yt)

        # 智能抽稀 X 轴时间刻度（严格像素右边界防重叠，含首尾刻度）
        p.setPen(QPen(QColor("#1e293b"), 1))
        p.drawLine(QPointF(left_pad, split_y), QPointF(left_pad + plot_w, split_y))
        p.setFont(QFont("Consolas", 7))
        p.setPen(QColor("#94a3b8"))
        last_lbl_right = -999.0
        for i, b in enumerate(bars):
            cx = _x(i)
            is_last = (i == n - 1)
            lbl_left = max(float(left_pad), cx - 48.0)
            if (i == 0 or lbl_left >= last_lbl_right) or is_last:
                if is_last and lbl_left < last_lbl_right:
                    continue
                lbl = str(b.get("date", ""))
                p.drawText(QRectF(lbl_left, split_y + 1, 96.0, 15), Qt.AlignmentFlag.AlignCenter, lbl)
                last_lbl_right = lbl_left + 96.0

        vols = [b["volume"] for b in bars]
        o_min, o_max = self._paint_vol_obv(p, left_pad, plot_w, bot_top, bot_h, prices_k, vols, obvs, maobvs, _x)
        self._plot_metrics.update({
            "y_min": float(y_min),
            "y_max": float(y_max),
            "o_min": float(o_min),
            "o_max": float(o_max),
        })

        p_mode = str(pl.get("period_mode") or pl.get("interval") or "")
        p_lbl = _PERIOD_LABELS.get(p_mode, p_mode)
        zoom_tag = f"  [{n}/{total_n}]" if n < total_n else ""
        active_idx = self._crosshair_idx if (self._crosshair_locked and vs <= self._crosshair_idx < ve) else self._hover_idx
        if vs <= active_idx < ve:
            hi = active_idx - vs
            hb = bars[hi]
            hx = _x(hi)
            if self._crosshair_locked and (self._hover_pos is None or active_idx == self._crosshair_idx):
                hy = _yt(hb["close"])
            elif self._hover_pos is not None and top_pad <= self._hover_pos.y() <= bot_top + bot_h:
                hy = float(self._hover_pos.y())
            else:
                hy = _yt(hb["close"])
            if top_pad <= hy <= split_y - 2:
                cursor_px = y_max - ((hy - top_pad) / max(1.0, float(top_h))) * (y_max - y_min)
            else:
                cursor_px = hb["close"]
            prev_c = bars[hi - 1]["close"] if hi > 0 else hb["open"]
            d_chg = hb["close"] - prev_c
            p_chg = (d_chg / max(1e-9, prev_c)) * 100.0 if prev_c > 0 else 0.0
            amp = ((hb["high"] - hb["low"]) / max(1e-9, prev_c)) * 100.0 if prev_c > 0 else 0.0
            cur_diff = ((cursor_px - hb["close"]) / max(1e-9, hb["close"])) * 100.0 if hb["close"] > 0 else 0.0
            obv_ok = (hi < len(obvs) and hi < len(maobvs) and obvs[hi] >= maobvs[hi])
            pct_col = _COLOR_UP if d_chg > 0 else (_COLOR_DOWN if d_chg < 0 else _COLOR_FLAT)
            hover_txt = (
                f"{pl.get('symbol', '')} [{p_lbl}]  {hb['date']}  |  "
                f"开 {format_crypto_price(hb['open'])} 高 {format_crypto_price(hb['high'])} "
                f"低 {format_crypto_price(hb['low'])} 收 {format_crypto_price(hb['close'])} ({p_chg:+.2f}%)  "
                f"光标 {format_crypto_price(cursor_px)}({cur_diff:+.2f}%)"
            )
            p.fillRect(QRectF(0, 0, w, 22), QColor(13, 18, 26, 240))
            p.setFont(QFont("Microsoft YaHei", 8, QFont.Weight.Bold))
            p.setPen(QColor("#38bdf8"))
            p.drawText(QRectF(left_pad, 2, w - left_pad - 8, 18), Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter, hover_txt)
            self._draw_crosshair_overlay(
                p, left_pad, right_pad, plot_w, top_pad, top_h, split_y, bot_top, bot_h,
                hx, hy, str(hb.get("date", "")), cursor_px, o_min, o_max,
                title=f"[{p_lbl}] {pl.get('symbol', '')} {'🔒' if self._crosshair_locked else ''}",
                time_val=str(hb.get("date", "")),
                rows=[
                    (f"开:{format_crypto_price(hb['open'])}", "#cbd5e1", f"高:{format_crypto_price(hb['high'])}", "#cbd5e1"),
                    (f"低:{format_crypto_price(hb['low'])}", "#cbd5e1", f"收:{format_crypto_price(hb['close'])}", pct_col),
                    (f"涨跌:{p_chg:+.2f}%", pct_col, f"振幅:{amp:.2f}%", "#cbd5e1"),
                    (f"光标:{format_crypto_price(cursor_px)}", "#e2e8f0", f"量:{hb['volume']:,.1f}", "#cbd5e1"),
                    (f"M5:{format_crypto_price(ma5[hi]) if hi < len(ma5) else '--'}", "#facc15",
                     f"M10:{format_crypto_price(ma10[hi]) if hi < len(ma10) else '--'}", "#38bdf8"),
                    (f"M20:{format_crypto_price(ma20[hi]) if hi < len(ma20) else '--'}", "#a855f7",
                     f"OBV:{'强' if obv_ok else '弱'}", _COLOR_UP if obv_ok else _COLOR_DOWN),
                ],
            )
        else:
            p.setFont(QFont("Microsoft YaHei", 8))
            p.setPen(QColor("#cbd5e1"))
            p.drawText(
                QRectF(left_pad, 2, w - left_pad - 8, 18),
                Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
                f"{pl.get('symbol', '')} ({pl.get('name', '')}) [{p_lbl}]{zoom_tag}  黄:MA5  青:MA10  紫:MA20  灰:MA60",
            )


class CryptoV3FollowStrategyDialog(QDialog):
    """独立非模态：潮汐钟摆 V3 交易跟单策略视图（双击主看板任意行调起，支持完整快捷键与 M 周期）。"""

    action_executed = pyqtSignal(str)
    _sig_period_ready = pyqtSignal(str, str)

    def __init__(
        self,
        service: CryptoAutoEngineService,
        symbol: str = "BTCUSDT",
        parent: Optional[QWidget] = None,
        sibling_symbols: Optional[List[str]] = None,
    ) -> None:
        super().__init__(None)
        self.service = service
        self._symbol = str(symbol or "BTCUSDT").strip().upper()
        self._siblings: List[str] = [str(s).strip().upper() for s in (sibling_symbols or service.cfg.symbols) if str(s).strip()]
        if self._symbol not in self._siblings:
            self._siblings.insert(0, self._symbol)
        self._period_mode = "3d"
        self._chart_maximized = False
        self._stays_on_top = False

        self.setWindowTitle(f"🎯 潮汐钟摆 V3 跟单策略视图 · {self._symbol}")
        self.setWindowFlags(
            Qt.WindowType.Window | Qt.WindowType.WindowMinMaxButtonsHint | Qt.WindowType.WindowCloseButtonHint
        )
        self.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose, False)
        self.resize(1240, 740)
        try:
            from ats.ui.styles import apply_dark_theme
            apply_dark_theme(self)
        except Exception:
            pass

        self._sig_period_ready.connect(self._on_async_period_ready)
        self._build_ui()
        self._restore_layout()
        self._install_shortcut_filter()

        self._refresh_timer = QTimer(self)
        self._refresh_timer.setTimerType(Qt.TimerType.CoarseTimer)
        self._refresh_timer.setInterval(3000)
        self._refresh_timer.timeout.connect(self.refresh_view)
        self._set_period_mode(self._period_mode, save=False)

    def _build_ui(self) -> None:
        root = QVBoxLayout(self)
        root.setContentsMargins(6, 6, 6, 6)
        root.setSpacing(4)

        # 第一行：币种切换 + 摘要 + 功能按钮
        bar1 = QHBoxLayout()
        bar1.setSpacing(6)
        bar1.addWidget(QLabel("币种:"))
        self.cmb_symbol = QComboBox()
        self.cmb_symbol.setMinimumWidth(145)
        for s in self._siblings:
            self.cmb_symbol.addItem(f"{s} · {get_crypto_name(s)}", s)
        self.cmb_symbol.currentIndexChanged.connect(self._on_symbol_combo_changed)
        bar1.addWidget(self.cmb_symbol)

        self.lbl_summary = QLabel("--")
        self.lbl_summary.setStyleSheet("color: #facc15; font-weight: bold;")
        bar1.addWidget(self.lbl_summary, 1)

        self.btn_zoom_reset = QPushButton("↺ 复原(0)")
        self.btn_zoom_reset.setToolTip("重置缩放至全视口（快捷键 0 / R 或右键图表）")
        self.btn_zoom_reset.clicked.connect(lambda: self.chart.reset_zoom())
        bar1.addWidget(self.btn_zoom_reset)

        self.btn_zoom_max = QPushButton("🔍 放大(X)")
        self.btn_zoom_max.setCheckable(True)
        self.btn_zoom_max.setToolTip("全窗放大/还原走势图（快捷键 X 或双击图表，Esc 还原）")
        self.btn_zoom_max.clicked.connect(self.toggle_chart_maximize)
        bar1.addWidget(self.btn_zoom_max)

        self.btn_pin = QPushButton("📌 置顶(T)")
        self.btn_pin.setCheckable(True)
        self.btn_pin.setToolTip("切换窗口置顶（快捷键 T）")
        self.btn_pin.clicked.connect(self._toggle_stay_on_top)
        bar1.addWidget(self.btn_pin)

        btn_ref = QPushButton("🔄 刷新")
        btn_ref.clicked.connect(self.refresh_view)
        bar1.addWidget(btn_ref)
        root.addLayout(bar1)

        # 第二行：多日分时结构 + 多周期 K 线 (至月线 M) + 醒目当前周期徽章
        bar2 = QHBoxLayout()
        bar2.setSpacing(4)
        bar2.addWidget(QLabel("分时结构:"))
        self._period_btns: Dict[str, QPushButton] = {}
        intraday_qss = (
            "QPushButton { background:#162030; color:#94a3b8; border:1px solid #334155; border-radius:4px; padding:3px 6px; }"
            "QPushButton:hover { background:#243447; color:#f8fafc; }"
            "QPushButton:checked { background:#0d9488; color:#fef08a; border:2px solid #2dd4bf; font-weight:bold; }"
        )
        kline_qss = (
            "QPushButton { background:#162030; color:#94a3b8; border:1px solid #334155; border-radius:4px; padding:3px 6px; }"
            "QPushButton:hover { background:#243447; color:#f8fafc; }"
            "QPushButton:checked { background:#2563eb; color:#fef08a; border:2px solid #60a5fa; font-weight:bold; }"
        )
        for mode, lbl in _PERIOD_MODES[:5]:
            btn = QPushButton(lbl)
            btn.setCheckable(True)
            btn.setMinimumWidth(46)
            btn.setStyleSheet(intraday_qss)
            btn.clicked.connect(lambda _c, m=mode: self._set_period_mode(m))
            self._period_btns[mode] = btn
            bar2.addWidget(btn)

        sep = QLabel(" | 多周期:")
        sep.setStyleSheet("color:#64748b;")
        bar2.addWidget(sep)
        for mode, lbl in _PERIOD_MODES[5:]:
            btn = QPushButton(lbl)
            btn.setCheckable(True)
            btn.setMinimumWidth(42)
            btn.setStyleSheet(kline_qss)
            btn.clicked.connect(lambda _c, m=mode: self._set_period_mode(m))
            self._period_btns[mode] = btn
            bar2.addWidget(btn)
        bar2.addStretch(1)

        self.lbl_active_period = QLabel("⏱ 当前: --")
        self.lbl_active_period.setStyleSheet(
            "background:#1e293b; color:#fef08a; border:1px solid #facc15; border-radius:4px; "
            "padding:2px 8px; font-weight:bold; font-size:8.5pt;"
        )
        bar2.addWidget(self.lbl_active_period)
        root.addLayout(bar2)

        # 主分割区：左图 + 右V3面板
        self.splitter = QSplitter(Qt.Orientation.Horizontal)
        self.chart = CryptoVWAPFollowChartWidget(self)
        self.chart.double_clicked.connect(self.toggle_chart_maximize)
        self.splitter.addWidget(self.chart)

        self.right_panel = QWidget()
        rl = QVBoxLayout(self.right_panel)
        rl.setContentsMargins(4, 0, 0, 0)
        rl.setSpacing(6)

        self.lbl_base = QLabel("三段蓄势底座: --")
        self.lbl_base.setWordWrap(True)
        self.lbl_base.setStyleSheet("background:#151d2a; border:1px solid #263242; border-radius:4px; padding:6px; color:#e2e8f0;")
        rl.addWidget(self.lbl_base)

        self.lbl_race = QLabel("赛马与生态: --")
        self.lbl_race.setWordWrap(True)
        self.lbl_race.setStyleSheet("background:#151d2a; border:1px solid #263242; border-radius:4px; padding:6px; color:#38bdf8;")
        rl.addWidget(self.lbl_race)

        rl.addWidget(QLabel("🔬 V3 逐项门控「差一点」审计表:"))
        self.tbl_gates = QTableWidget(0, 3)
        self.tbl_gates.setHorizontalHeaderLabels(["门控条件", "状态", "实测值"])
        self.tbl_gates.horizontalHeader().setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        self.tbl_gates.horizontalHeader().setSectionResizeMode(1, QHeaderView.ResizeMode.ResizeToContents)
        self.tbl_gates.horizontalHeader().setSectionResizeMode(2, QHeaderView.ResizeMode.ResizeToContents)
        self.tbl_gates.verticalHeader().setVisible(False)
        rl.addWidget(self.tbl_gates, 1)

        ops = QHBoxLayout()
        self.lbl_pos = QLabel("当前仓位: 空仓")
        self.lbl_pos.setStyleSheet("color:#cbd5e1; font-weight:bold;")
        ops.addWidget(self.lbl_pos, 1)
        btn_buy = QPushButton("模拟买入")
        btn_buy.setStyleSheet("background:#7f1d1d; color:#fecaca;")
        btn_buy.clicked.connect(self._on_manual_buy)
        btn_half = QPushButton("减半")
        btn_half.clicked.connect(self._on_manual_half)
        btn_close = QPushButton("平仓")
        btn_close.setStyleSheet("background:#14532d; color:#86efac;")
        btn_close.clicked.connect(self._on_manual_close)
        ops.addWidget(btn_buy)
        ops.addWidget(btn_half)
        ops.addWidget(btn_close)
        rl.addLayout(ops)

        rl.addWidget(QLabel("该币种模拟成交记录:"))
        self.tbl_trades = QTableWidget(0, 5)
        self.tbl_trades.setHorizontalHeaderLabels(["时间", "方向", "规则", "成交价", "盈亏%"])
        self.tbl_trades.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.Stretch)
        self.tbl_trades.verticalHeader().setVisible(False)
        rl.addWidget(self.tbl_trades, 1)

        self.splitter.addWidget(self.right_panel)
        self.splitter.setSizes([780, 420])
        root.addWidget(self.splitter, 1)

        hint = QLabel("⌨ 快捷键:  A/D循环切周期  |  1当日 2=3日 3=5日 4=10日 5=20日 6=日D 7=周W 8=月M 9=1h  |  ↑↓翻币  PageUp/Dn快翻  |  X/双击放大  0/R/右键复原  ←→平移  +/-缩放  T置顶  Esc还原/关闭")
        hint.setStyleSheet("color:#64748b; font-size:8pt; padding:1px 2px;")
        root.addWidget(hint)

    def _install_shortcut_filter(self) -> None:
        # 拦截子控件键盘事件，确保下拉框/表格获焦时快捷键依旧灵敏
        for w in (self.cmb_symbol, self.tbl_gates, self.tbl_trades, self.chart):
            w.installEventFilter(self)

    def eventFilter(self, obj, event) -> bool:  # noqa: N802
        if event.type() == QEvent.Type.KeyPress:
            if self._handle_shortcut_key(event):
                return True
        return super().eventFilter(obj, event)

    def _handle_shortcut_key(self, event) -> bool:
        focus_w = QApplication.focusWidget()
        if isinstance(focus_w, (QLineEdit, QSpinBox, QDoubleSpinBox)):
            return False
        key = event.key()
        mods = event.modifiers()
        no_ctrl_alt = not (mods & (Qt.KeyboardModifier.ControlModifier | Qt.KeyboardModifier.AltModifier))

        if key == Qt.Key.Key_A and no_ctrl_alt:
            self._rotate_period(-1)
            event.accept()
            return True
        if key == Qt.Key.Key_D and no_ctrl_alt:
            self._rotate_period(1)
            event.accept()
            return True
        if key == Qt.Key.Key_T and no_ctrl_alt:
            self._toggle_stay_on_top()
            event.accept()
            return True
        if key == Qt.Key.Key_X and no_ctrl_alt:
            self.toggle_chart_maximize()
            event.accept()
            return True
        if key in (Qt.Key.Key_0, Qt.Key.Key_R) and no_ctrl_alt:
            self.chart.reset_zoom()
            event.accept()
            return True
        if key in _MODE_SHORTCUTS and no_ctrl_alt:
            self._set_period_mode(_MODE_SHORTCUTS[key])
            event.accept()
            return True
        if key in (Qt.Key.Key_Plus, Qt.Key.Key_Equal):
            self.chart.zoom_by(120, anchor_ratio=0.8)
            event.accept()
            return True
        if key == Qt.Key.Key_Minus:
            self.chart.zoom_by(-120, anchor_ratio=0.8)
            event.accept()
            return True
        if key == Qt.Key.Key_Left:
            if self.chart._crosshair_locked or not self.chart.is_zoomed():
                self.chart.move_crosshair(-1)
            else:
                self.chart.pan_by_ratio(-0.18)
            event.accept()
            return True
        if key == Qt.Key.Key_Right:
            if self.chart._crosshair_locked or not self.chart.is_zoomed():
                self.chart.move_crosshair(1)
            else:
                self.chart.pan_by_ratio(0.18)
            event.accept()
            return True
        if key == Qt.Key.Key_Up and no_ctrl_alt:
            self._step_sibling(-1)
            event.accept()
            return True
        if key == Qt.Key.Key_Down and no_ctrl_alt:
            self._step_sibling(1)
            event.accept()
            return True
        if key == Qt.Key.Key_PageUp:
            self._step_sibling(-3)
            event.accept()
            return True
        if key == Qt.Key.Key_PageDown:
            self._step_sibling(3)
            event.accept()
            return True
        if key == Qt.Key.Key_Escape:
            if self.chart._crosshair_locked:
                self.chart.clear_crosshair_lock()
            elif self._chart_maximized:
                self.toggle_chart_maximize()
            else:
                self.close()
            event.accept()
            return True
        return False

    def keyPressEvent(self, event) -> None:  # noqa: N802
        if self._handle_shortcut_key(event):
            return
        super().keyPressEvent(event)

    def _rotate_period(self, delta: int) -> str:
        try:
            idx = _PERIOD_KEYS.index(self._period_mode)
        except ValueError:
            idx = 1
        nxt = _PERIOD_KEYS[(idx + int(delta)) % len(_PERIOD_KEYS)]
        self._set_period_mode(nxt)
        return nxt

    def _step_sibling(self, delta: int) -> str:
        if not self._siblings:
            return self._symbol
        try:
            cur = self._siblings.index(self._symbol)
        except ValueError:
            cur = 0
        nxt_idx = max(0, min(len(self._siblings) - 1, cur + int(delta)))
        if nxt_idx == cur:
            return self._symbol
        nxt_sym = self._siblings[nxt_idx]
        self.set_symbol(nxt_sym)
        return nxt_sym

    def toggle_chart_maximize(self) -> None:
        self._chart_maximized = not self._chart_maximized
        self.right_panel.setVisible(not self._chart_maximized)
        self.btn_zoom_max.blockSignals(True)
        self.btn_zoom_max.setChecked(self._chart_maximized)
        self.btn_zoom_max.setText("🗗 还原(X)" if self._chart_maximized else "🔍 放大(X)")
        self.btn_zoom_max.blockSignals(False)

    def _toggle_stay_on_top(self) -> None:
        self._stays_on_top = not self._stays_on_top
        self.btn_pin.blockSignals(True)
        self.btn_pin.setChecked(self._stays_on_top)
        self.btn_pin.blockSignals(False)
        try:
            was_vis = self.isVisible()
            self.setWindowFlag(Qt.WindowType.WindowStaysOnTopHint, self._stays_on_top)
            if was_vis:
                self.show()
        except Exception:
            pass
        self._save_layout()

    def set_siblings(self, sibling_symbols: List[str]) -> None:
        syms = [str(s).strip().upper() for s in sibling_symbols if str(s).strip()]
        if not syms or syms == self._siblings:
            return
        self._siblings = syms
        self.cmb_symbol.blockSignals(True)
        self.cmb_symbol.clear()
        for s in self._siblings:
            self.cmb_symbol.addItem(f"{s} · {get_crypto_name(s)}", s)
        self.cmb_symbol.blockSignals(False)
        self._sync_combo_to_symbol()

    def _sync_combo_to_symbol(self) -> None:
        idx = self.cmb_symbol.findData(self._symbol)
        if idx >= 0:
            self.cmb_symbol.blockSignals(True)
            self.cmb_symbol.setCurrentIndex(idx)
            self.cmb_symbol.blockSignals(False)

    def set_symbol(self, symbol: str, sibling_symbols: Optional[List[str]] = None) -> None:
        if sibling_symbols:
            self.set_siblings(sibling_symbols)
        self._symbol = str(symbol or "BTCUSDT").strip().upper()
        self.setWindowTitle(f"🎯 潮汐钟摆 V3 跟单策略视图 · {self._symbol} [{_PERIOD_LABELS.get(self._period_mode, self._period_mode)}]")
        self._sync_combo_to_symbol()
        self.service.ensure_symbol_period_async(
            self._symbol,
            self._period_mode,
            on_ready=lambda s, m: self._sig_period_ready.emit(s, m),
        )
        self.refresh_view()

    def _on_symbol_combo_changed(self, _idx: int) -> None:
        sym = self.cmb_symbol.currentData()
        if sym:
            self.set_symbol(str(sym))

    def _format_period_badge(self, payload: Dict[str, Any]) -> str:
        mode = self._period_mode
        p_lbl = _PERIOD_LABELS.get(mode, mode)
        if mode in ("1d", "3d", "5d", "10d", "20d"):
            target_d = {"1d": 1, "3d": 3, "5d": 5, "10d": 10, "20d": 20}[mode]
            act_d = int(payload.get("actual_days") or len(payload.get("day_boxes") or []))
            res = str(payload.get("bar_resolution") or "1m")
            if act_d > 0 and act_d < target_d:
                return f"⏱ 当前: {p_lbl}分时 (实{act_d}/{target_d}天·{res})"
            return f"⏱ 当前: {p_lbl}分时 (实{act_d}天·{res})"
        bars_cnt = len(payload.get("bars") or [])
        return f"⏱ 当前: {p_lbl} ({bars_cnt}根)"

    def _set_period_mode(self, mode: str, *, save: bool = True, toast: bool = True) -> None:
        if mode not in _PERIOD_KEYS:
            return
        self._period_mode = mode
        for m, btn in self._period_btns.items():
            btn.setChecked(m == mode)
        self.service.ensure_symbol_period_async(
            self._symbol,
            mode,
            on_ready=lambda s, m: self._sig_period_ready.emit(s, m),
        )
        self.refresh_view()
        if toast and hasattr(self, "lbl_active_period"):
            self.chart.show_period_toast(self.lbl_active_period.text())
        if save:
            self._save_layout()

    def _on_async_period_ready(self, sym: str, mode: str) -> None:
        if sym == self._symbol and mode == self._period_mode:
            self.refresh_view()

    def _current_price(self) -> float:
        frame = self.service.engine.last_frame
        if frame and self._symbol in frame.symbol_states:
            return float(frame.symbol_states[self._symbol].price)
        return 0.0

    def _on_manual_buy(self) -> None:
        px = self._current_price()
        if px <= 0:
            return
        res = self.service.trader.manual_buy(self._symbol, px, reason="跟单视图手动测试买入")
        if res:
            self.action_executed.emit(f"手动模拟买入 {self._symbol} @ {format_crypto_price(res['price'])}")
            self.refresh_view()

    def _on_manual_half(self) -> None:
        px = self._current_price()
        if px <= 0:
            return
        res = self.service.trader.manual_reduce(self._symbol, 0.5, px, reason="跟单视图手动减半")
        if res:
            self.action_executed.emit(f"手动模拟减半 {self._symbol} @ {format_crypto_price(res['price'])}")
            self.refresh_view()

    def _on_manual_close(self) -> None:
        px = self._current_price()
        if px <= 0:
            return
        res = self.service.trader.manual_close(self._symbol, px, reason="跟单视图手动平仓")
        if res:
            self.action_executed.emit(f"手动模拟平仓 {self._symbol} @ {format_crypto_price(res['price'])}")
            self.refresh_view()

    def refresh_view(self) -> None:
        try:
            if bool(getattr(self.service.cfg, "follow_power_plan", True)):
                from power_mode_bridge import is_deep_low_power as _pmb_is_low
                desired = 120000 if _pmb_is_low() else 3000
                if self._refresh_timer.interval() != desired:
                    self._refresh_timer.setInterval(desired)
        except Exception:
            pass
        payload = self.service.get_chart_payload(self._symbol, self._period_mode)
        self.chart.set_payload(payload)
        badge = self._format_period_badge(payload)
        if hasattr(self, "lbl_active_period"):
            self.lbl_active_period.setText(badge)
        self.setWindowTitle(f"🎯 潮汐钟摆 V3 跟单策略视图 · {self._symbol} [{badge.replace('⏱ 当前: ', '')}]")

        frame = self.service.engine.last_frame
        st = frame.symbol_states.get(self._symbol) if frame else None
        if st:
            self.lbl_summary.setText(
                f"{st.symbol} {format_crypto_price(st.price)} ({st.day_pct:+.2f}%) | "
                f"{st.kinetic_label} | {st.compact_sector} {st.compact_fs:.1f}分 | "
                f"触发:{','.join(st.triggered_variants) or '无'}"
            )
            self.lbl_base.setText(
                f"<b>三段式蓄势底座:</b> 异动 {st.imp_amp_pct:.1f}% · 平台振幅 {st.plat_amp_pct:.1f}% · "
                f"缩量比 {st.vol_shrink_ratio:.2f}x · 红圈:{'✓' if st.red_circle_ok else '✗'} · "
                f"黄圈:{'✓' if st.yellow_wake_flag else '✗'}<br>"
                f"<b>预埋价位:</b> 突破 {format_crypto_price(st.trigger_break_px)} | "
                f"止损 {format_crypto_price(st.stop_px)} | TP1 {format_crypto_price(st.tp1_px)}"
            )
            self.lbl_race.setText(
                f"<b>潮汐波次:</b> {frame.wave_label} (水量 {frame.mkt_water_vr:.2f}x)<br>"
                f"<b>横向赛马:</b> 赛马分 {st.horse_race_score:.1f} | RankDP {st.rank_dp_pct:.1f}% | "
                f"RankVB {st.rank_vb_pct:.1f}% (Δ30m {st.delta_rank_vb_30m:+.1f}%) | "
                f"吸水 {st.water_conc:.2f}x ({st.water_share_bps:.0f}bps)"
            )
            gates = st.audit_gates
            self.tbl_gates.setRowCount(len(gates))
            for r, g in enumerate(gates):
                ok = bool(g.get("ok"))
                self.tbl_gates.setItem(r, 0, QTableWidgetItem(str(g.get("gate", ""))))
                it_ok = QTableWidgetItem("✓ 通过" if ok else "✗ 未过")
                it_ok.setForeground(QColor("#00e676") if ok else QColor("#f87171"))
                self.tbl_gates.setItem(r, 1, it_ok)
                self.tbl_gates.setItem(r, 2, QTableWidgetItem(str(g.get("value", ""))))
        else:
            self.lbl_summary.setText(f"{self._symbol} · 等待 V3 实时数据帧...")

        pos = self.service.trader.positions.get(self._symbol)
        if pos:
            shield_s = " 🛡️护盾中" if pos.shield_active else ""
            pnl_v = float(pos.unrealized_pnl_pct or 0.0)
            pos_col = _COLOR_UP if pnl_v > 0 else (_COLOR_DOWN if pnl_v < 0 else _COLOR_FLAT)
            self.lbl_pos.setStyleSheet(f"color:{pos_col}; font-weight:bold;")
            self.lbl_pos.setText(
                f"持仓: {pos.qty:.4f} 成本 {format_crypto_price(pos.entry_price)} "
                f"浮盈 {pnl_v:+.2f}%{shield_s}"
            )
        else:
            self.lbl_pos.setStyleSheet(f"color:{_COLOR_FLAT}; font-weight:bold;")
            self.lbl_pos.setText("当前仓位: 空仓")

        sym_trades = [t.to_dict() for t in reversed(self.service.trader.trades) if t.symbol == self._symbol][:40]
        self.tbl_trades.setRowCount(len(sym_trades))
        for r, t in enumerate(sym_trades):
            self.tbl_trades.setItem(r, 0, QTableWidgetItem(str(t.get("time_str", ""))[5:]))
            it_side = QTableWidgetItem(str(t.get("side", "")))
            it_side.setForeground(QColor(_COLOR_UP) if t.get("side") == "BUY" else QColor(_COLOR_DOWN))
            self.tbl_trades.setItem(r, 1, it_side)
            self.tbl_trades.setItem(r, 2, QTableWidgetItem(str(t.get("rule_id", ""))))
            self.tbl_trades.setItem(r, 3, QTableWidgetItem(format_crypto_price(float(t.get("price", 0.0)))))
            pnl_txt = f"{float(t.get('pnl_pct', 0.0)):+.2f}%" if t.get("side") == "SELL" else "--"
            it_pnl = QTableWidgetItem(pnl_txt)
            if t.get("side") == "SELL":
                it_pnl.setForeground(_pnl_qcolor(float(t.get("pnl_pct", 0.0))))
            else:
                it_pnl.setForeground(QColor(_COLOR_FLAT))
            self.tbl_trades.setItem(r, 4, it_pnl)

    def _save_layout(self) -> None:
        if _is_pytest():
            return
        try:
            data = {
                "geometry": self.saveGeometry().toHex().data().decode("utf-8"),
                "period_mode": self._period_mode,
                "stays_on_top": self._stays_on_top,
            }
            _layout_path().write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
        except Exception:
            pass

    def _restore_layout(self) -> None:
        if _is_pytest():
            return
        try:
            p = _layout_path()
            if not p.is_file():
                return
            data = json.loads(p.read_text(encoding="utf-8"))
            if isinstance(data.get("geometry"), str) and data["geometry"]:
                self.restoreGeometry(QByteArray.fromHex(data["geometry"].encode("utf-8")))
            if data.get("period_mode") in _PERIOD_KEYS:
                self._period_mode = str(data["period_mode"])
            if data.get("stays_on_top"):
                self._stays_on_top = True
                self.btn_pin.setChecked(True)
                self.setWindowFlag(Qt.WindowType.WindowStaysOnTopHint, True)
        except Exception:
            pass

    def showEvent(self, event) -> None:  # noqa: N802
        super().showEvent(event)
        if not self._refresh_timer.isActive():
            self._refresh_timer.start()

    def hideEvent(self, event) -> None:  # noqa: N802
        self._refresh_timer.stop()
        self._save_layout()
        super().hideEvent(event)

    def closeEvent(self, event) -> None:  # noqa: N802
        self._save_layout()
        super().closeEvent(event)
