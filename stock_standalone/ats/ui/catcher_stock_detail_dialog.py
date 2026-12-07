# -*- coding: utf-8 -*-
"""ats/ui/catcher_stock_detail_dialog.py — 单股多日跟踪轨迹明细、盈利曲线弹窗与自选重点池联动。"""
from __future__ import annotations

import logging
from typing import Any, Callable, Dict, List, Optional

from PyQt6.QtCore import QPointF, QRectF, Qt
from PyQt6.QtGui import QColor, QFont, QLinearGradient, QPainter, QPainterPath, QPen
from PyQt6.QtWidgets import (
    QDialog,
    QFrame,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QPushButton,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from ats.fusion.catcher_alignment import CatcherAlignmentEngine, GRADIENT_LABELS, compute_ebb_attribution

log = logging.getLogger(__name__)


def _gradient_color(grade: int) -> QColor:
    if grade >= 4:
        return QColor("#ffd700")
    if grade == 3:
        return QColor("#38bdf8")
    if grade == 2:
        return QColor("#4ade80")
    if grade == 0:
        return QColor("#64748b")
    return QColor("#cbd5e1")


class _ProfitCurveWidget(QWidget):
    """纯 QPainter 绘制跨日累计浮盈%轨迹曲线（含 0% 基准线与逐日梯度圆点）。"""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setMinimumHeight(180)
        self.setMouseTracking(True)
        self._points: List[Dict[str, Any]] = []
        self._pixel_pts: List[QPointF] = []
        self._hover_idx: int = -1

    def set_points(self, points: List[Dict[str, Any]]) -> None:
        self._points = list(points or ())
        self._hover_idx = -1
        self.update()

    def mouseMoveEvent(self, event) -> None:
        if not self._pixel_pts:
            return
        pos = event.position()
        best = -1
        best_dist = 18.0
        for idx, pt in enumerate(self._pixel_pts):
            dist = abs(pt.x() - pos.x())
            if dist <= best_dist:
                best_dist = dist
                best = idx
        if best != self._hover_idx:
            self._hover_idx = best
            if best >= 0 and best < len(self._points):
                p = self._points[best]
                ebb_lvl = int(p.get("ebb_level") or 0)
                ebb_tip = ""
                if ebb_lvl >= 1:
                    fep = float(p.get("first_ebb_price") or 0.0)
                    av = float(p.get("ebb_avoided_dd_pct") or 0.0)
                    ebb_lbl = str(p.get("ebb_label") or ("🔴退潮破位" if ebb_lvl >= 2 else "🟡退潮预警"))
                    ebb_rsn = str(p.get("ebb_reason") or "")
                    ebb_tip = f"\n{ebb_lbl}"
                    if ebb_rsn:
                        ebb_tip += f": {ebb_rsn}"
                    if fep > 0:
                        ebb_tip += f" | 首报退潮价:{fep:.2f} (规避后续:{av:+.2f}%)"
                self.setToolTip(
                    f"{p['day']} | 价:{p['close']:.2f} ({p['pct']:+.2f}%)\n"
                    f"累计浮盈:{p['cum_return_pct']:+.2f}% | {GRADIENT_LABELS.get(p['gradient'], '')}\n"
                    f"板块:{p.get('sector', '—')} (强度 {p.get('fs', 0):.0f}){ebb_tip}"
                )
            else:
                self.setToolTip("")
            self.update()

    def paintEvent(self, event) -> None:
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        w, h = self.width(), self.height()
        p.fillRect(0, 0, w, h, QColor("#0d1117"))
        p.setPen(QPen(QColor("#30363d"), 1))
        p.drawRoundedRect(1, 1, w - 2, h - 2, 6, 6)

        if not self._points:
            p.setPen(QColor("#8b949e"))
            p.drawText(self.rect(), Qt.AlignmentFlag.AlignCenter, "暂无跨日分日轨迹数据")
            return

        pad_l, pad_r, pad_t, pad_b = 48, 22, 22, 26
        plot_w = max(40, w - pad_l - pad_r)
        plot_h = max(40, h - pad_t - pad_b)

        vals = [float(it.get("cum_return_pct", 0.0)) for it in self._points]
        y_min = min(0.0, min(vals) - 1.5)
        y_max = max(2.0, max(vals) + 1.5)
        span = max(1.0, y_max - y_min)

        def to_y(v: float) -> float:
            return pad_t + (y_max - v) / span * plot_h

        def to_x(i: int) -> float:
            if len(self._points) == 1:
                return pad_l + plot_w * 0.5
            return pad_l + i / (len(self._points) - 1) * plot_w

        # 0.0% 水平基准线
        y0 = to_y(0.0)
        p.setPen(QPen(QColor("#475569"), 1, Qt.PenStyle.DashLine))
        p.drawLine(QPointF(pad_l, y0), QPointF(w - pad_r, y0))
        p.setPen(QColor("#94a3b8"))
        f_small = QFont("Microsoft YaHei", 8)
        p.setFont(f_small)
        p.drawText(QRectF(4, y0 - 9, pad_l - 8, 18), Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter, "0.0%")
        p.drawText(QRectF(4, pad_t - 8, pad_l - 8, 16), Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter, f"{y_max:+.1f}%")
        p.drawText(QRectF(4, h - pad_b - 8, pad_l - 8, 16), Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter, f"{y_min:+.1f}%")

        pts = [QPointF(to_x(i), to_y(vals[i])) for i in range(len(self._points))]
        self._pixel_pts = pts

        if len(pts) >= 2:
            area = QPainterPath()
            area.moveTo(pts[0].x(), y0)
            for pt in pts:
                area.lineTo(pt)
            area.lineTo(pts[-1].x(), y0)
            area.closeSubpath()
            grad = QLinearGradient(0, pad_t, 0, h - pad_b)
            last_v = vals[-1]
            c_top = QColor(239, 68, 68, 70) if last_v >= 0 else QColor(34, 197, 94, 70)
            c_bot = QColor(239, 68, 68, 5) if last_v >= 0 else QColor(34, 197, 94, 5)
            grad.setColorAt(0.0, c_top)
            grad.setColorAt(1.0, c_bot)
            p.fillPath(area, grad)

            line_path = QPainterPath(pts[0])
            for pt in pts[1:]:
                line_path.lineTo(pt)
            p.setPen(QPen(QColor("#f97316") if last_v >= 0 else QColor("#22c55e"), 2.2))
            p.drawPath(line_path)

        # 绘制节点、退潮倒三角标记与日期标签
        step_lbl = max(1, len(pts) // 6)
        for i, pt in enumerate(pts):
            item = self._points[i]
            g_col = _gradient_color(int(item.get("gradient", 1)))
            r = 6.0 if i == self._hover_idx else 4.2
            p.setBrush(g_col)
            p.setPen(QPen(QColor("#0d1117"), 1.2))
            p.drawEllipse(pt, r, r)

            ebb_lvl = int(item.get("ebb_level") or 0)
            if ebb_lvl >= 1:
                tri_col = QColor("#ef4444") if ebb_lvl >= 2 else QColor("#f59e0b")
                tri = QPainterPath()
                cy = max(pad_t - 4.0, pt.y() - 9.0)
                tri.moveTo(pt.x(), cy + 5.0)
                tri.lineTo(pt.x() - 4.5, cy - 3.0)
                tri.lineTo(pt.x() + 4.5, cy - 3.0)
                tri.closeSubpath()
                p.setBrush(tri_col)
                p.setPen(QPen(QColor("#0d1117"), 0.8))
                p.drawPath(tri)

            if i == 0 or i == len(pts) - 1 or i % step_lbl == 0:
                p.setPen(QColor("#94a3b8"))
                lbl = str(item.get("day", ""))[-5:]
                p.drawText(QRectF(pt.x() - 24, h - pad_b + 3, 48, 18), Qt.AlignmentFlag.AlignCenter, lbl)

            if i == len(pts) - 1 or vals[i] == max(vals):
                p.setPen(QColor("#ffd700") if vals[i] >= 0 else QColor("#22c55e"))
                lbl_y = max(2.0, pt.y() - (28.0 if ebb_lvl >= 1 else 20.0))
                p.drawText(QRectF(pt.x() - 30, lbl_y, 60, 16), Qt.AlignmentFlag.AlignCenter, f"{vals[i]:+.1f}%")


class CatcherTrackDetailDialog(QDialog):
    """单股跨日轨迹明细、盈利曲线与自选联动弹窗。"""

    def __init__(
        self,
        code: str,
        parent=None,
        *,
        engine: Optional[CatcherAlignmentEngine] = None,
        on_link_stock: Optional[Callable[[str, str], None]] = None,
        on_favorite_changed: Optional[Callable[[str, bool], None]] = None,
        favorite_manager: Any = None,
    ):
        super().__init__(parent, Qt.WindowType.Window)
        self.code = str(code or "").strip().zfill(6)
        self.engine = engine or CatcherAlignmentEngine.get_instance()
        self.on_link_stock = on_link_stock
        self.on_favorite_changed = on_favorite_changed
        self._favorite_manager = favorite_manager
        self.resize(780, 560)
        self.setStyleSheet(
            "QDialog { background-color: #0d1117; color: #e2e8f0; font-family: 'Microsoft YaHei', sans-serif; }"
            "QTableWidget { background-color: #161b22; color: #e2e8f0; gridline-color: #30363d; border: 1px solid #30363d; }"
            "QHeaderView::section { background-color: #1f242c; color: #94a3b8; border: 1px solid #30363d; padding: 4px; }"
            "QPushButton { background-color: #21262d; color: #e2e8f0; border: 1px solid #30363d; border-radius: 4px; padding: 5px 10px; }"
            "QPushButton:hover { border-color: #58a6ff; background-color: #1f2937; }"
        )

        root = QVBoxLayout(self)
        root.setContentsMargins(12, 12, 12, 12)
        root.setSpacing(10)

        header = QHBoxLayout()
        self.lbl_title = QLabel(f"📈 多日跟踪明细 · {self.code}")
        self.lbl_title.setStyleSheet("font-size: 14px; font-weight: bold; color: #ffd700;")
        header.addWidget(self.lbl_title, 1)

        self.btn_fav = QPushButton("⭐ 加入全系统重点关注")
        self.btn_fav.clicked.connect(self._toggle_global_favorite)
        header.addWidget(self.btn_fav)

        self.btn_link = QPushButton("🎯 联动看盘")
        self.btn_link.clicked.connect(self._trigger_link)
        header.addWidget(self.btn_link)

        self.btn_refresh = QPushButton("🔄 刷新")
        self.btn_refresh.clicked.connect(self.reload)
        header.addWidget(self.btn_refresh)
        root.addLayout(header)

        self.kpi_card = QFrame()
        self.kpi_card.setStyleSheet("QFrame { background-color: #161b22; border: 1px solid #30363d; border-radius: 6px; padding: 6px; }")
        kpi_lay = QVBoxLayout(self.kpi_card)
        self.lbl_kpi_line1 = QLabel("加载中...")
        self.lbl_kpi_line1.setStyleSheet("font-size: 12px; color: #e2e8f0;")
        self.lbl_kpi_line2 = QLabel("")
        self.lbl_kpi_line2.setStyleSheet("font-size: 12px; color: #94a3b8;")
        self.lbl_kpi_ebb = QLabel("")
        self.lbl_kpi_ebb.setStyleSheet("font-size: 12px; color: #f59e0b;")
        kpi_lay.addWidget(self.lbl_kpi_line1)
        kpi_lay.addWidget(self.lbl_kpi_line2)
        kpi_lay.addWidget(self.lbl_kpi_ebb)
        root.addWidget(self.kpi_card)

        self.curve = _ProfitCurveWidget(self)
        root.addWidget(self.curve)

        self.table = QTableWidget(0, 8)
        self.table.setHorizontalHeaderLabels(["交易日", "收盘/现价", "当日%", "累计浮盈%", "信号梯度", "所属板块", "板块强度", "强弱状态"])
        self.table.verticalHeader().setVisible(False)
        self.table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        self.table.setSelectionBehavior(QTableWidget.SelectionBehavior.SelectRows)
        self.table.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.Stretch)
        root.addWidget(self.table, 1)

        self.reload()

    def _get_fav_mgr(self):
        if self._favorite_manager is not None:
            return self._favorite_manager
        try:
            from global_favorites import GlobalFavoriteManager
            return GlobalFavoriteManager()
        except Exception:
            return None

    def _sync_fav_btn(self) -> None:
        mgr = self._get_fav_mgr()
        is_fav = False
        if mgr is not None and hasattr(mgr, "is_favorite_stock"):
            try:
                is_fav = bool(mgr.is_favorite_stock(self.code))
            except Exception:
                is_fav = False
        self.btn_fav.setText("❌ 取消全系统重点关注" if is_fav else "⭐ 加入全系统重点关注")

    def _toggle_global_favorite(self) -> None:
        mgr = self._get_fav_mgr()
        if mgr is None:
            return
        try:
            if hasattr(mgr, "toggle_favorite_stock"):
                mgr.toggle_favorite_stock(self.code)
            is_fav = bool(mgr.is_favorite_stock(self.code)) if hasattr(mgr, "is_favorite_stock") else True
            self._sync_fav_btn()
            if callable(self.on_favorite_changed):
                self.on_favorite_changed(self.code, is_fav)
        except Exception as exc:
            log.debug("切换全系统重点关注失败: %s", exc)

    def _trigger_link(self) -> None:
        if callable(self.on_link_stock):
            item = self.engine.ledger.get(self.code)
            name = item.name if item else self.code
            self.on_link_stock(self.code, name)

    def reload(self) -> None:
        self._sync_fav_btn()
        item = self.engine.ledger.get(self.code)
        align = self.engine.get_stock_alignment(self.code)
        if item is None and align is None:
            self.setWindowTitle(f"多日捕手轨迹 · {self.code}")
            self.lbl_title.setText(f"📈 多日跟踪明细 · {self.code}（尚未进入多日跟踪账本）")
            self.lbl_kpi_line1.setText("当前尚无该股的捕手多日跟踪记录。")
            self.lbl_kpi_line2.setText("可先运行历史回补或在盘中达到 G2+ 留强条件后自动记入。")
            self.lbl_kpi_ebb.setText("退潮归因: 尚无记录")
            self.lbl_kpi_ebb.setStyleSheet("font-size: 12px; color: #94a3b8;")
            self.curve.set_points([])
            self.table.setRowCount(0)
            return

        name = item.name if item else str((align or {}).get("name") or self.code)
        self.setWindowTitle(f"多日捕手轨迹 · {name}({self.code})")
        self.lbl_title.setText(f"📈 {name} ({self.code}) · {item.gradient_label if item else (align or {}).get('gradient_label', '')} · {item.profit_state if item else ''}")

        if item is not None:
            self.lbl_kpi_line1.setText(
                f"首挖日期: {item.first_catch_date} | 基准价: {item.first_catch_price:.2f} | "
                f"最新价: {item.last_seen_price:.2f} ({item.last_seen_pct:+.2f}%) | "
                f"累计浮盈: {item.cum_return_pct:+.2f}% | 最高MFE: {item.mfe_pct:+.2f}% | 回撤: {item.drawdown_from_peak_pct:.2f}%"
            )
            self.lbl_kpi_line2.setText(
                f"跟踪天数: {item.days_tracked}日(强{item.strong_days}日 · 连强{item.consecutive_strong_days}日) | "
                f"板块: {item.current_sector or '—'}(强度 {item.sector_follow_strength:.0f}) | "
                f"多维共振: {item.resonance_badge} | 状态: {'留强池' if item.strong_keep else item.evict_reason or '观察'}"
            )
            attr = compute_ebb_attribution(item)
            cur_lvl = int(attr["cur_ebb_level"] or 0)
            max_lvl = int(attr["max_ebb_level"] or 0)
            if cur_lvl >= 1 or max_lvl >= 1:
                show_lbl = attr["cur_ebb_label"] or attr["max_ebb_label"] or ("🔴退潮破位" if max_lvl >= 2 else "🟡退潮预警")
                rsn_part = f"({attr['cur_ebb_reason']})" if attr["cur_ebb_reason"] else ""
                if attr["first_ebb_price"] > 0:
                    t_part = f"{attr['first_ebb_date']} {attr['first_ebb_time']}".strip()
                    ebb_txt = (
                        f"退潮归因: {show_lbl}{rsn_part} | 首报: {t_part} @ {attr['first_ebb_price']:.2f} | "
                        f"规避后续跌幅: {attr['avoided_dd_pct']:+.2f}% | 峰值已回吐: {attr['giveback_pct']:.2f}%"
                    )
                else:
                    ebb_txt = (
                        f"退潮归因: {show_lbl}{rsn_part} | 退潮天数: {attr['ebb_days']}日 | "
                        f"峰值已回吐: {attr['giveback_pct']:.2f}%"
                    )
                ebb_col = "#ef4444" if max(cur_lvl, max_lvl) >= 2 else "#f59e0b"
            else:
                ebb_txt = f"退潮归因: 正常趋势中（未触发退潮警报） | 峰值回吐: {attr['giveback_pct']:.2f}%"
                ebb_col = "#4ade80"
            self.lbl_kpi_ebb.setText(ebb_txt)
            self.lbl_kpi_ebb.setStyleSheet(f"font-size: 12px; color: {ebb_col};")

            days = sorted(item.daily_history.keys())
            pts: List[Dict[str, Any]] = []
            base = item.first_catch_price
            for d in days:
                rec = item.daily_history[d]
                close_px = float(rec.get("close") or 0.0)
                cum_pct = rec.get("cum_return_pct")
                if cum_pct is None and base > 0 and close_px > 0:
                    cum_pct = round((close_px / base - 1.0) * 100.0, 2)
                pts.append({
                    "day": d,
                    "close": close_px,
                    "pct": float(rec.get("pct") or 0.0),
                    "cum_return_pct": float(cum_pct or 0.0),
                    "gradient": int(rec["gradient"]) if rec.get("gradient") is not None else 1,
                    "sector": str(rec.get("sector") or item.current_sector or "—"),
                    "fs": float(rec.get("fs") or 0.0),
                    "strong": bool(rec.get("strong")),
                    "ebb_level": int(rec.get("ebb_level") or 0),
                    "ebb_label": str(rec.get("ebb_label") or ""),
                    "ebb_reason": str(rec.get("ebb_reason") or ""),
                    "first_ebb_price": float(rec.get("first_ebb_price") or 0.0),
                    "first_ebb_time": str(rec.get("first_ebb_time") or ""),
                    "ebb_avoided_dd_pct": float(rec.get("ebb_avoided_dd_pct") or 0.0),
                })
            self.curve.set_points(pts)
            self.table.setRowCount(len(pts))
            for r_idx, pt in enumerate(reversed(pts)):
                ebb_lvl_pt = int(pt.get("ebb_level") or 0)
                if ebb_lvl_pt >= 1:
                    status_str = str(pt.get("ebb_label") or ("🔴退潮破位" if ebb_lvl_pt >= 2 else "🟡退潮预警"))
                else:
                    status_str = "🔥 强势" if pt["strong"] else "观察/走弱"
                vals = (
                    pt["day"],
                    f"{pt['close']:.2f}",
                    f"{pt['pct']:+.2f}%",
                    f"{pt['cum_return_pct']:+.2f}%",
                    GRADIENT_LABELS.get(pt["gradient"], f"G{pt['gradient']}"),
                    pt["sector"],
                    f"{pt['fs']:.0f}",
                    status_str,
                )
                for c_idx, txt in enumerate(vals):
                    cell = QTableWidgetItem(txt)
                    cell.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
                    if c_idx in (2, 3):
                        num = pt["pct"] if c_idx == 2 else pt["cum_return_pct"]
                        if num > 0:
                            cell.setForeground(QColor("#ff5c5c"))
                        elif num < 0:
                            cell.setForeground(QColor("#22c55e"))
                    elif c_idx == 4:
                        cell.setForeground(_gradient_color(pt["gradient"]))
                    elif c_idx == 7 and ebb_lvl_pt >= 1:
                        cell.setForeground(QColor("#ef4444") if ebb_lvl_pt >= 2 else QColor("#f59e0b"))
                        tip_parts = [status_str]
                        if pt.get("ebb_reason"):
                            tip_parts.append(str(pt["ebb_reason"]))
                        if pt.get("first_ebb_price", 0.0) > 0:
                            tip_parts.append(
                                f"首报@{pt['first_ebb_price']:.2f}({pt.get('first_ebb_time') or ''}) "
                                f"规避:{pt.get('ebb_avoided_dd_pct', 0.0):+.2f}%"
                            )
                        cell.setToolTip(" | ".join(tip_parts))
                    self.table.setItem(r_idx, c_idx, cell)
        else:
            self.lbl_kpi_line1.setText(f"当日对齐: {(align or {}).get('gradient_label', '')} | 板块:{(align or {}).get('sector', '—')}")
            self.lbl_kpi_line2.setText("尚未进入跨日持续账本。")
            al_ebb_lvl = int((align or {}).get("ebb_level") or 0)
            if al_ebb_lvl >= 1:
                self.lbl_kpi_ebb.setText(f"退潮状态: {(align or {}).get('ebb_label', '')} ({(align or {}).get('ebb_reason', '')})")
                self.lbl_kpi_ebb.setStyleSheet(f"font-size: 12px; color: {'#ef4444' if al_ebb_lvl >= 2 else '#f59e0b'};")
            else:
                self.lbl_kpi_ebb.setText("退潮归因: 尚无跨日退潮记录")
                self.lbl_kpi_ebb.setStyleSheet("font-size: 12px; color: #94a3b8;")
            self.curve.set_points([])
            self.table.setRowCount(0)


def open_catcher_track_detail(
    code: str,
    parent=None,
    *,
    engine: Optional[CatcherAlignmentEngine] = None,
    on_link_stock: Optional[Callable[[str, str], None]] = None,
    on_favorite_changed: Optional[Callable[[str, bool], None]] = None,
) -> CatcherTrackDetailDialog:
    dlg = CatcherTrackDetailDialog(
        code,
        parent=parent,
        engine=engine,
        on_link_stock=on_link_stock,
        on_favorite_changed=on_favorite_changed,
    )
    dlg.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose, True)
    dlg.show()
    dlg.raise_()
    return dlg
