# -*- coding: utf-8 -*-
"""全局潮汐：4 级加速矢量投影、行业/概念分榜与按分钟联动的板块/个股视图。"""
from __future__ import annotations

import logging
import math
import time
from typing import Any, Callable, Optional

import numpy as np
from PyQt6.QtCore import (QAbstractTableModel, QModelIndex, QObject, QPointF, QRunnable,
                          Qt, QThreadPool, QTimer, pyqtSignal)
from PyQt6.QtGui import QColor, QPainter, QPen, QPixmap
from PyQt6.QtWidgets import (QComboBox, QDialog, QHBoxLayout, QLabel, QPushButton,
                             QSlider, QSplitter, QTableView, QVBoxLayout, QWidget)
from pyqtgraph.functions import arrayToQPath

from ats.fusion.market_tide import MINUTES, SPLIT, TideSource, minute_label

log = logging.getLogger(__name__)
COLORS = ('#ffae52', '#49d6db', '#b49aff', '#74c783', '#f383ab')


def ranked(heat: np.ndarray, mask: Optional[np.ndarray] = None) -> np.ndarray:
    if mask is not None and len(mask) == len(heat):
        good = np.flatnonzero(np.isfinite(heat) & mask)
    else:
        good = np.flatnonzero(np.isfinite(heat))
    if not len(good):
        return good
    return good[np.argsort(-heat[good], kind='stable')[:5]]


def _kind_mask(data: Optional[dict], filter_mode: str) -> Optional[np.ndarray]:
    if not data or filter_mode == 'all':
        return None
    kinds = data.get('sector_kinds')
    if not kinds:
        return None
    return np.array([k == filter_mode for k in kinds], dtype=bool)


class TidePlot(QWidget):
    picked = pyqtSignal(int)

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setMinimumSize(280, 210)
        self.data: Optional[dict] = None
        self.angle, self.tilt = -.50, .47
        self.slot, self.selected = 0, -1
        self.filter_mode = 'all'
        self.origin = None
        self.dragged = False
        self._interacting = False

        # L1/L2/L3 多级缓存
        self._prefix_key = None
        self._invalid_prefix: Optional[np.ndarray] = None
        self._slice_key = None
        self._slice_cache = None
        self._proj_key = None
        self._proj_cache = None
        self._bg_pixmap_key = None
        self._bg_pixmap: Optional[QPixmap] = None

        self._lod_timer = QTimer(self)
        self._lod_timer.setSingleShot(True)
        self._lod_timer.setInterval(80)
        self._lod_timer.timeout.connect(self._finish_lod_interaction)

        self.setToolTip('拖动旋转(LOD加速) · 点击曲线查看板块 · 双击恢复视角')

    def show_frame(self, data, slot: int, selected: int, filter_mode: str = 'all'):
        data_changed = data is not self.data or (
            data is not None and self.data is not None and data.get('version') != self.data.get('version')
        )
        frame_key_changed = data_changed or self.slot != int(slot) or self.filter_mode != (filter_mode or 'all')
        self.data = data
        self.slot = int(slot)
        self.selected = int(selected)
        self.filter_mode = filter_mode or 'all'
        if data_changed:
            self._prefix_key = None
            self._invalid_prefix = None
            self._slice_key = None
            self._slice_cache = None
        if frame_key_changed:
            self._proj_cache = None
        self.update()

    def begin_lod_interaction(self):
        self._interacting = True
        self._lod_timer.start()

    def resizeEvent(self, event):
        self._proj_cache = None
        self._bg_pixmap = None
        self._bg_pixmap_key = None
        super().resizeEvent(event)

    def _finish_lod_interaction(self):
        if self._interacting:
            self._interacting = False
            self._proj_cache = None
            self._bg_pixmap = None
            self.update()

    def _ensure_invalid_prefix(self, data: dict) -> np.ndarray:
        key = (id(data), data.get('version', 0))
        if self._prefix_key == key and self._invalid_prefix is not None:
            return self._invalid_prefix
        heat = data['heat']
        n_t, n_s = heat.shape
        prefix = np.zeros((n_t + 1, n_s), dtype=np.int32)
        np.cumsum(~np.isfinite(heat), axis=0, out=prefix[1:])
        self._prefix_key = key
        self._invalid_prefix = prefix
        return prefix

    def _get_slice(self):
        d = self.data
        end = max(0, int(self.slot))
        lod = bool(self._interacting)
        key = (id(d), d.get('version', 0), end, self.filter_mode, lod)
        if self._slice_key == key and self._slice_cache is not None:
            return self._slice_cache

        max_pts = 40 if lod else 80
        step = max(1, (end + max_pts - 1) // max_pts)
        ticks = np.unique(
            np.r_[
                np.arange(0, end + 1, step),
                [x for x in (SPLIT - 1, SPLIT, end) if x <= end],
            ]
        ).astype(int)

        heat = d['heat']
        z = heat[ticks].T
        prefix = self._ensure_invalid_prefix(d)

        valid = np.isfinite(z)
        conn = np.zeros(z.shape, dtype=np.int32)
        if len(ticks) > 1:
            same_half = (ticks[:-1] // SPLIT) == (ticks[1:] // SPLIT)
            span_ok = ((prefix[ticks[1:] + 1] - prefix[ticks[:-1]]) == 0).T
            conn[:, :-1] = valid[:, :-1] & valid[:, 1:] & same_half[None, :] & span_ok

        kmask = _kind_mask(d, self.filter_mode)
        if kmask is not None:
            vis_indices = np.flatnonzero(kmask)
        else:
            vis_indices = np.arange(len(d['sectors']), dtype=np.int32)

        bg_cap = 96 if lod else 180
        if len(vis_indices) > bg_cap:
            bg_stride = max(1, len(vis_indices) // bg_cap)
            bg_indices = vis_indices[::bg_stride]
        else:
            bg_indices = vis_indices

        day_peak = float(d.get('day_peak') or 0.0)
        if day_peak <= 0.0:
            finite_z = z[np.isfinite(z)]
            peak = max(0.8, float(np.max(np.abs(finite_z))) if finite_z.size else 0.8)
        else:
            peak = max(0.8, day_peak)

        top = ranked(heat[end], kmask).tolist()
        self._slice_key = key
        self._slice_cache = (ticks, z, conn, vis_indices, bg_indices, peak, top)
        return self._slice_cache

    def _geometry(self):
        d = self.data
        w, h = max(1, self.width()), max(1, self.height())
        ticks, z, conn, vis_indices, bg_indices, peak, top = self._get_slice()
        n_sec = max(1, len(d['sectors']) - 1)
        a, b = math.cos(self.angle), math.sin(self.angle)
        denom = abs(a) + abs(b) * 0.65

        proj_key = (self._slice_key, w, h, round(self.angle, 4), round(self.tilt, 4))
        if self._proj_key == proj_key and self._proj_cache is not None:
            return self._proj_cache

        def project(t, lane, value):
            x = t / (len(MINUTES) - 1) - 0.5
            y = lane / n_sec - 0.5
            px = w * (0.5 + 0.82 * (a * x - b * y * 0.65) / denom)
            py = h * (0.51 + 0.54 * self.tilt * (b * x + a * y * 0.65) - 0.34 * value / peak)
            return px, py

        lanes = np.arange(len(z), dtype=np.float32)[:, None]
        xx, yy = project(ticks[None, :].astype(np.float32), lanes, z)
        xx = np.broadcast_to(xx, z.shape)
        ysafe = np.nan_to_num(yy)

        top_lines = [
            (k, COLORS[i], arrayToQPath(xx[k], ysafe[k], connect=conn[k], finiteCheck=False))
            for i, k in enumerate(top)
        ]

        self._proj_key = proj_key
        self._proj_cache = (xx, yy, ysafe, conn, project, peak, vis_indices, bg_indices, top, top_lines)
        return self._proj_cache

    def _active_lines(self, xx, ysafe, conn, top, top_lines):
        lines = list(top_lines)
        if 0 <= self.selected < len(xx) and self.selected not in top:
            lines.append(
                (self.selected, '#f5f5f5', arrayToQPath(xx[self.selected], ysafe[self.selected], connect=conn[self.selected], finiteCheck=False))
            )
        return lines

    def _ensure_bg_pixmap(self, w: int, h: int, xx, ysafe, conn, project, peak, bg_indices) -> QPixmap:
        bg_key = (w, h, round(self.angle, 4), round(self.tilt, 4), self._slice_key)
        if self._bg_pixmap is not None and self._bg_pixmap_key == bg_key:
            return self._bg_pixmap

        pm = QPixmap(w, h)
        pm.fill(QColor('#101b24'))
        bp = QPainter(pm)
        n = max(1, len(self.data['sectors']) - 1)

        def pt(t, k, zval):
            return QPointF(*project(t, k, zval))

        bp.setPen(QPen(QColor('#354852'), 1))
        for t in (0, 60, 120, 121, 181, 241):
            bp.drawLine(pt(t, 0, 0), pt(t, n, 0))
        for k in np.linspace(0, n, 5):
            bp.drawLine(pt(0, k, 0), pt(241, k, 0))
        bp.drawLine(pt(0, 0, -peak), pt(0, 0, peak))

        if len(bg_indices):
            bg_path = arrayToQPath(
                xx[bg_indices].ravel(),
                ysafe[bg_indices].ravel(),
                connect=conn[bg_indices].ravel(),
                finiteCheck=False,
            )
            bp.setPen(QPen(QColor(90, 152, 169, 55), 1))
            bp.drawPath(bg_path)

        bp.setPen(QColor('#c8d7de'))
        for t, label in ((0, '09:30'), (120, '午休'), (241, '15:00')):
            q = pt(t, n, 0)
            bp.drawText(q + QPointF(-14, 16), label)
        bp.end()

        self._bg_pixmap_key = bg_key
        self._bg_pixmap = pm
        return pm

    def paintEvent(self, event):
        p = QPainter(self)
        if self.data is None:
            p.fillRect(self.rect(), QColor('#101b24'))
            p.setPen(QColor('#b7cad2'))
            p.drawText(self.rect(), Qt.AlignmentFlag.AlignCenter, '等待分钟截面')
            return

        w, h = max(1, self.width()), max(1, self.height())
        xx, yy, ysafe, conn, project, peak, vis_indices, bg_indices, top, top_lines = self._geometry()
        bg_pm = self._ensure_bg_pixmap(w, h, xx, ysafe, conn, project, peak, bg_indices)
        p.drawPixmap(0, 0, bg_pm)

        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        for k, color, path in self._active_lines(xx, ysafe, conn, top, top_lines):
            p.setPen(QPen(QColor(color), 2.8 if k == self.selected else 1.8))
            p.drawPath(path)
            if np.isfinite(yy[k, -1]):
                end = QPointF(float(xx[k, -1]), float(yy[k, -1]))
                p.drawEllipse(end, 3, 3)
                if xx.shape[1] > 1 and conn[k, -2]:
                    dx, dy = float(xx[k, -1] - xx[k, -2]), float(yy[k, -1] - yy[k, -2])
                    length = math.hypot(dx, dy)
                    if length > 2:
                        dx, dy = dx / length, dy / length
                        for sign in (-1, 1):
                            p.drawLine(end, QPointF(end.x() - 7 * dx + sign * 3 * dy, end.y() - 7 * dy - sign * 3 * dx))

        p.setPen(QColor('#c8d7de'))
        n_vis = len(vis_indices)
        p.drawText(9, 18, f'5 分钟超额涨幅（百分点）   ±{peak:.2f}   ·   {n_vis} 个板块   ·   {minute_label(self.slot)}')
        if 0 <= self.selected < len(self.data['sectors']):
            sec_name = self.data['sectors'][self.selected]
            sec_heat = self.data['heat'][self.slot, self.selected]
            sec_br = self.data['breadth'][self.slot, self.selected]
            info_txt = f'当前: {sec_name}'
            if np.isfinite(sec_heat):
                info_txt += f'  {sec_heat:+.2f}pp · 上涨 {sec_br:.0f}%'
            p.drawText(9, 36, info_txt)
        p.drawText(9, self.height() - 9, '时间 × 板块 × 相对强度')

    def mousePressEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton:
            self.origin = event.position()
            self.dragged = False

    def mouseMoveEvent(self, event):
        if self.origin is None:
            return
        delta = event.position() - self.origin
        if not self.dragged and delta.manhattanLength() < 4:
            return
        self.dragged = True
        self._interacting = True
        self._lod_timer.start()
        self.angle += delta.x() * 0.008
        self.tilt = max(0.2, min(0.95, self.tilt + delta.y() * 0.005))
        self.origin = event.position()
        self._proj_cache = None
        self.update()

    def _hit_test_indices(self, x, y, conn, indices: np.ndarray, px: float, py: float, max_dist2: float) -> int:
        if not len(indices):
            return -1
        sub_x = x[indices]
        sub_y = y[indices]
        sub_c = conn[indices]
        dist = (sub_x - px) ** 2 + (sub_y - py) ** 2
        if sub_x.shape[1] > 1:
            dx, dy = np.diff(sub_x), np.diff(sub_y)
            f = np.clip(((px - sub_x[:, :-1]) * dx + (py - sub_y[:, :-1]) * dy) / np.maximum(dx * dx + dy * dy, 1e-9), 0, 1)
            seg = (sub_x[:, :-1] + f * dx - px) ** 2 + (sub_y[:, :-1] + f * dy - py) ** 2
            dist[:, :-1] = np.fmin(dist[:, :-1], np.where(sub_c[:, :-1], seg, np.nan))
        if np.isfinite(dist).any() and np.nanmin(dist) <= max_dist2:
            row_idx = int(np.unravel_index(np.nanargmin(dist), dist.shape)[0])
            return int(indices[row_idx])
        return -1

    def mouseReleaseEvent(self, event):
        if self.origin is not None:
            if self.dragged:
                self._lod_timer.start()
            elif self._proj_cache is not None:
                xx, yy, _ys, conn, _proj, _pk, vis_indices, _bg, top, top_lines = self._proj_cache
                px, py = float(event.position().x()), float(event.position().y())
                # 两阶段命中：优先命中当前前景高亮线 (Top 5 + selected)，再退回全部可见线
                fg_indices = np.array([k for k, _c, _p in self._active_lines(xx, yy, conn, top, top_lines)], dtype=np.int32)
                hit = self._hit_test_indices(xx, yy, conn, fg_indices, px, py, 100.0)
                if hit < 0:
                    hit = self._hit_test_indices(xx, yy, conn, vis_indices, px, py, 81.0)
                if hit >= 0:
                    self.picked.emit(hit)
        self.origin = None

    def mouseDoubleClickEvent(self, event):
        self.angle, self.tilt = -0.50, 0.47
        self._interacting = False
        self._proj_cache = None
        self._bg_pixmap = None
        self.update()


class TideTable(QAbstractTableModel):
    def __init__(self, sectors: bool, parent=None):
        super().__init__(parent)
        self.sector_table = sectors
        self.headers = ('板块 Top 5', '超额 pp', '上涨占比', '覆盖') if sectors else ('代码', '名称', '末价', '超额 pp')
        self.data_frame: Optional[dict] = None
        self.slot = 0
        self.ids = ()

    def set_frame(self, frame, slot: int, ids):
        self.beginResetModel()
        self.data_frame, self.slot, self.ids = frame, int(slot), ids
        self.endResetModel()

    def rowCount(self, parent=QModelIndex()):
        return 0 if parent.isValid() else len(self.ids)

    def columnCount(self, parent=QModelIndex()):
        return len(self.headers)

    def headerData(self, section, orientation, role=Qt.ItemDataRole.DisplayRole):
        if role == Qt.ItemDataRole.DisplayRole and orientation == Qt.Orientation.Horizontal:
            return self.headers[section]
        return super().headerData(section, orientation, role)

    def data(self, index, role=Qt.ItemDataRole.DisplayRole):
        if not index.isValid() or self.data_frame is None:
            return None
        k = int(self.ids[index.row()])
        col = index.column()
        d, t = self.data_frame, self.slot
        if role == Qt.ItemDataRole.ForegroundRole:
            if self.sector_table and col == 0:
                return QColor(COLORS[index.row() % len(COLORS)])
            if not self.sector_table and col == 3:
                v = float(d['strength'][t, k])
                if np.isfinite(v):
                    return QColor('#ff6b6b' if v > 0 else ('#4cd964' if v < 0 else '#c8d7de'))
        if role != Qt.ItemDataRole.DisplayRole:
            return None
        if self.sector_table:
            return (
                d['sectors'][k],
                f"{d['heat'][t, k]:+.2f}",
                f"{d['breadth'][t, k]:.0f}%",
                f"{d['count'][t, k]}/{d['sizes'][k]}",
            )[col]
        if col < 2:
            return (d['codes'][k], d['names'][k])[col]
        mat = d.get('prices' if col == 2 else 'strength')
        if mat is None:
            return '—'
        v = float(mat[t, k])
        return (f'{v:.2f}' if col == 2 else f'{v:+.2f}') if np.isfinite(v) else '—'


class _Result(QObject):
    ready = pyqtSignal(object)


class _Read(QRunnable):
    def __init__(self, source, day, frame, result, force_snapshot: bool = False):
        super().__init__()
        self.source, self.day, self.frame, self.result = source, day, frame, result
        self.force_snapshot = bool(force_snapshot)

    def run(self):
        try:
            days, data = self.source.refresh(self.day, self.frame, force_snapshot=self.force_snapshot)
            payload = (self.day, days, data, '')
        except Exception as exc:
            log.warning('全局潮汐读取失败: %s', exc)
            payload = (self.day, (), None, str(exc))
        try:
            self.result.ready.emit(payload)
        except RuntimeError:
            pass  # 窗口可能已经销毁。


class MarketTideDialog(QDialog):
    def __init__(
        self,
        parent=None,
        source: Optional[TideSource] = None,
        df_provider: Optional[Callable[[], Any]] = None,
        link_stock_cb: Optional[Callable[[str, str], Any]] = None,
    ):
        # 独立顶层窗：绝不把 ATSMainWindow 设为 Qt parent，防止切换/点击拉起主窗口
        super().__init__(None)
        self._host_ref = parent
        self._df_provider = df_provider
        self._link_stock_cb = link_stock_cb
        self._closing = False

        self.setWindowTitle('全局潮汐 · 3D 分钟回放')
        self.resize(1100, 660)
        self.source = source or TideSource()
        self.result = _Result()
        self.result.ready.connect(self._received)
        self.busy = False
        self.frame: Optional[dict] = None
        self.epoch = 0
        self.active_request = 0

        self.day = QComboBox()
        self.day.addItem('最新交易日', '')
        self.kind_filter = QComboBox()
        self.kind_filter.addItem('全部板块', 'all')
        self.kind_filter.addItem('仅行业', 'industry')
        self.kind_filter.addItem('仅概念', 'concept')

        self.follow = QPushButton('跟随最新')
        self.follow.setCheckable(True)
        self.follow.setChecked(True)
        self.play = QPushButton('播放')
        self.play.setCheckable(True)
        self.clock = QLabel('—')
        self.slider = QSlider(Qt.Orientation.Horizontal)
        self.slider.setRange(0, 0)
        self.plot = TidePlot()
        self.sector = QComboBox()
        self.status = QLabel()
        self.status.setWordWrap(True)
        self.top = TideTable(True, self)
        self.stocks = TideTable(False, self)

        side = QWidget()
        right = QVBoxLayout(side)
        views = []
        for model in (self.top, self.stocks):
            if model is self.stocks:
                right.addWidget(self.sector)
            table = QTableView()
            table.setModel(model)
            table.verticalHeader().hide()
            table.setSelectionBehavior(QTableView.SelectionBehavior.SelectRows)
            table.horizontalHeader().setStretchLastSection(True)
            table.setColumnWidth(0, 140 if model is self.top else 75)
            table.setColumnWidth(1, 72)
            table.setColumnWidth(2, 72)
            right.addWidget(table, 1 if model is self.top else 3)
            views.append(table)

        self.top_view, self.stocks_view = views[0], views[1]
        self.top_view.clicked.connect(lambda idx: self._select_sector_by_id(int(self.top.ids[idx.row()])))
        self.stocks_view.doubleClicked.connect(self._on_stock_double_clicked)
        self.plot.picked.connect(self._select_sector_by_id)

        split = QSplitter()
        split.addWidget(self.plot)
        split.addWidget(side)
        split.setSizes([700, 400])
        bar = QHBoxLayout()
        for widget in (self.day, self.kind_filter, self.follow, self.play, self.slider, self.clock):
            bar.addWidget(widget)
        layout = QVBoxLayout(self)
        layout.addLayout(bar)
        layout.addWidget(split)
        layout.addWidget(self.status)

        self.timer = QTimer(self)
        self.timer.setInterval(3000)
        self.timer.timeout.connect(self.refresh)
        self.animation = QTimer(self)
        self.animation.setInterval(250)
        self.animation.timeout.connect(self._step)

        self.day.currentIndexChanged.connect(self._day_changed)
        self.kind_filter.currentIndexChanged.connect(self._kind_filter_changed)
        self.follow.toggled.connect(self._follow)
        self.play.toggled.connect(self._play)
        self.slider.sliderPressed.connect(self.plot.begin_lod_interaction)
        self.slider.valueChanged.connect(self._draw)
        self.slider.actionTriggered.connect(self._on_slider_action)
        self.sector.currentIndexChanged.connect(self._draw)

    def _on_slider_action(self, _action):
        self.follow.setChecked(False)
        self.plot.begin_lod_interaction()

    def _select_sector_by_id(self, sector_idx: int):
        idx = self.sector.findData(int(sector_idx))
        if idx >= 0:
            self.sector.setCurrentIndex(idx)

    def _on_stock_double_clicked(self, index: QModelIndex):
        if not index.isValid() or self.frame is None:
            return
        k = int(self.stocks.ids[index.row()])
        code = str(self.frame['codes'][k])
        name = str(self.frame['names'][k])
        cb = self._link_stock_cb
        if cb is None and self._host_ref is not None and hasattr(self._host_ref, 'link_stock'):
            cb = self._host_ref.link_stock
        if cb is not None:
            try:
                cb(code, name)
            except Exception as exc:
                log.debug('联动切股失败: %s', exc)

    def showEvent(self, event):
        self._closing = False
        super().showEvent(event)
        self.timer.start()
        self.refresh()

    def hideEvent(self, event):
        self.timer.stop()
        self.play.setChecked(False)
        super().hideEvent(event)

    def closeEvent(self, event):
        self._closing = True
        self.timer.stop()
        self.animation.stop()
        self.plot._lod_timer.stop()
        self.play.setChecked(False)
        self.frame = None
        try:
            self.source.release_memory()
        except Exception:
            pass
        super().closeEvent(event)

    def _day_changed(self):
        self.epoch += 1
        self.frame = None
        self.plot.show_frame(None, 0, -1, self.kind_filter.currentData() or 'all')
        self.top.set_frame(None, 0, ())
        self.stocks.set_frame(None, 0, ())
        self.clock.setText('—')
        self.status.setText('读取所选交易日…')
        self.play.setChecked(False)
        self.follow.setChecked(True)
        self.refresh()

    def _kind_filter_changed(self):
        self._rebuild_sector_combo()
        self._draw()

    def _rebuild_sector_combo(self):
        if self.frame is None:
            return
        d = self.frame
        mode = self.kind_filter.currentData() or 'all'
        kmask = _kind_mask(d, mode)
        selected_id = self.sector.currentData()
        self.sector.blockSignals(True)
        self.sector.clear()
        for sid, sec_name in enumerate(d['sectors']):
            if kmask is not None and not kmask[sid]:
                continue
            self.sector.addItem(sec_name, sid)
        idx = self.sector.findData(selected_id) if selected_id is not None else -1
        if idx < 0:
            last = ranked(d['heat'][max(0, d['latest'])], kmask)
            if len(last):
                idx = self.sector.findData(int(last[0]))
        self.sector.setCurrentIndex(idx if idx >= 0 else 0)
        self.sector.blockSignals(False)

    def _read_host_df(self):
        raw_df = None
        if self._df_provider is not None:
            try:
                raw_df = self._df_provider()
            except Exception:
                raw_df = None
        elif self._host_ref is not None:
            raw_df = getattr(self._host_ref, 'current_df', None)
        if raw_df is not None and not getattr(raw_df, 'empty', True) and 'ticktime' in raw_df.columns:
            cols = [c for c in ('ticktime', 'trade', 'close', 'price', 'volume', 'vol', 'amount', 'trade_date') if c in raw_df.columns]
            safe_df = raw_df[cols].copy()
            safe_df.attrs = dict(getattr(raw_df, 'attrs', {}) or {})
            return safe_df
        return None

    def refresh(self):
        if self._closing or self.busy or not self.isVisible():
            return
        self.busy = True
        self.active_request = self.epoch
        safe_df = self._read_host_df()
        self._job = _Read(
            self.source,
            self.day.currentData() or '',
            safe_df,
            self.result,
            force_snapshot=(self.frame is None),
        )
        QThreadPool.globalInstance().start(self._job)

    def _received(self, payload):
        self.busy = False
        self._job = None
        if self._closing or not self.isVisible():
            return
        requested, dates, frame, error = payload
        if self.active_request != self.epoch:
            self.refresh()
            return
        if error:
            self.status.setText('行情读取失败 · ' + error)
            return
        if tuple(self.day.itemData(i) for i in range(1, self.day.count())) != dates:
            self.day.blockSignals(True)
            self.day.clear()
            self.day.addItem('最新交易日', '')
            for day in dates:
                self.day.addItem(day, day)
            self.day.setCurrentIndex(max(0, self.day.findData(requested)))
            self.day.blockSignals(False)
        if frame is not None:
            prior = self.frame
            self.frame = frame
            if prior is None or prior['sectors'] != frame['sectors']:
                self._rebuild_sector_combo()
            self.slider.blockSignals(True)
            self.slider.setMaximum(max(0, frame['latest']))
            if self.follow.isChecked():
                self.slider.setValue(self.slider.maximum())
            self.slider.blockSignals(False)
            self._draw()
        self._status()

    def _status(self):
        if self.frame is None:
            return
        d = self.frame
        if d['latest'] < 0:
            self.status.setText(d['day'] + ' · 缺少可见分钟行情')
            return
        quote = d['start'] + d['last_quote']
        lag = int(time.time() - quote)
        mode = (
            '盘后回放'
            if d['day'] != time.strftime('%Y-%m-%d') or time.strftime('%H:%M') >= '15:00'
            else ('行情滞后' if lag > 300 else '盘中行情')
        )
        self.status.setText(
            f"{d['day']} · {mode} · 分钟缓存{' + ATS 行情' if d['live'] else ''} · "
            f"最近报价 {time.strftime('%H:%M:%S', time.localtime(quote))} · "
            f"成员名册 {d['roster']} · 排名要求至少 8 股且覆盖 ≥70%"
        )

    def _follow(self, checked):
        if checked:
            self.play.setChecked(False)
            self.slider.setValue(self.slider.maximum())

    def _play(self, checked):
        self.play.setText('暂停' if checked else '播放')
        if checked:
            self.follow.setChecked(False)
            if self.slider.value() == self.slider.maximum():
                self.slider.setValue(0)
            self.animation.start()
        else:
            self.animation.stop()

    def _step(self):
        if self.slider.value() >= self.slider.maximum():
            self.play.setChecked(False)
        else:
            self.slider.setValue(self.slider.value() + 1)

    def _draw(self, *args):
        if self.frame is None:
            return
        d = self.frame
        t = self.slider.value()
        k_val = self.sector.currentData()
        k = int(k_val) if k_val is not None else -1
        mode = self.kind_filter.currentData() or 'all'
        kmask = _kind_mask(d, mode)

        self.clock.setText(minute_label(t))
        self.plot.show_frame(d, t, k, mode)
        self.top.set_frame(d, t, ranked(d['heat'][t], kmask))
        ids = d['groups'][k] if 0 <= k < len(d['groups']) else np.array([], dtype=int)
        if len(ids):
            self.stocks.set_frame(d, t, ids[np.argsort(-d['strength'][t, ids], kind='stable')])
        else:
            self.stocks.set_frame(d, t, ids)
