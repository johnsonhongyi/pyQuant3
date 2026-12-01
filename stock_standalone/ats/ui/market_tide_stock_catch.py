# -*- coding: utf-8 -*-
"""独立个股观察窗口，使用潮汐主视图同一份日期、分钟和因果证据。"""
from __future__ import annotations

import logging

import numpy as np
from PyQt6.QtCore import QAbstractTableModel, QByteArray, QModelIndex, QObject, QPoint, QRect, QRunnable, Qt, QThreadPool, QTimer, pyqtSignal
from PyQt6.QtGui import QGuiApplication
from PyQt6.QtWidgets import QDialog, QHBoxLayout, QLabel, QLineEdit, QMenu, QPushButton, QTableView, QVBoxLayout

from ats.fusion.market_tide import minute_label
from ats.fusion.tide_discovery import TIDE_CONFIRMED_LABEL, stock_catch_timeline, tide_voice_played_at
from ats.ui.styles import load_config_node, save_config_node, setup_header_persistence

_CONFIG_NODE = 'market_tide_stock_catch_v1'
_HEADER_NODE = 'market_tide_stock_catch_header_v1'
log = logging.getLogger(__name__)


class StockCatchModel(QAbstractTableModel):
    HEADERS = ('代码', '名称', '首见', '入池', '进前十', '结构/时序', '当日%', '市场超额', '5m动能', '异动强度', '采样量比', '状态')

    def __init__(self, state_label, parent=None):
        super().__init__(parent)
        self.state_label = state_label
        self.data_frame = None
        self.slot = 0
        self.ids = np.empty(0, dtype=int)
        self.first = self.entered = np.empty(0, dtype=int)
        self.favorites = set()

    def set_frame(self, frame, slot, ids, first, entered):
        self.beginResetModel()
        self.data_frame, self.slot, self.ids = frame, slot, ids
        self.first, self.entered = first, entered
        self.endResetModel()

    def set_favorites(self, codes):
        updated = set(codes)
        if updated != self.favorites:
            self.favorites = updated
            if len(self.ids):
                self.dataChanged.emit(self.index(0, 1), self.index(len(self.ids) - 1, 1), [Qt.ItemDataRole.DisplayRole])

    def rowCount(self, parent=QModelIndex()):
        return 0 if parent.isValid() else len(self.ids)

    def columnCount(self, parent=QModelIndex()):
        return len(self.HEADERS)

    def headerData(self, section, orientation, role=Qt.ItemDataRole.DisplayRole):
        if orientation == Qt.Orientation.Horizontal and role == Qt.ItemDataRole.DisplayRole:
            return self.HEADERS[section]
        return None

    def data(self, index, role=Qt.ItemDataRole.DisplayRole):
        if not index.isValid() or self.data_frame is None:
            return None
        col = index.column()
        if role == Qt.ItemDataRole.TextAlignmentRole:
            return int(Qt.AlignmentFlag.AlignVCenter | (Qt.AlignmentFlag.AlignLeft if col <= 1 else Qt.AlignmentFlag.AlignCenter))
        if role not in (Qt.ItemDataRole.DisplayRole, Qt.ItemDataRole.ToolTipRole):
            return None
        d, t, sid = self.data_frame, self.slot, int(self.ids[index.row()])
        code = d['codes'][sid]
        voice_played = tide_voice_played_at(d, t, code) is not None

        def clock(slot):
            return minute_label(int(slot)) if 0 <= slot <= t else '—'

        def metric(key, fmt):
            matrix = d.get(key)
            value = float(matrix[t, sid]) if matrix is not None else float('nan')
            return format(value, fmt) if np.isfinite(value) else '—'

        if role == Qt.ItemDataRole.ToolTipRole:
            return (f"{d['day']} {minute_label(t)} · {code} {d['names'][sid]}\n"
                    f"入池 {clock(self.first[sid])} · 首次 Top 10 {clock(self.entered[sid])}\n"
                    f"状态 {self.state_label(d, t, sid)} · 入池、进榜均为观察记录"
                    + ('\n语音已播报' if voice_played else ''))
        if col == 0:
            return code
        if col == 1:
            return ('🔊 ' if voice_played else '') + ('★ ' if code in self.favorites else '') + d['names'][sid]
        if col == 2:
            return clock(d['stock_first'][t, sid])
        if col == 3:
            return clock(self.first[sid])
        if col == 4:
            return clock(self.entered[sid])
        if col == 5:
            return f"{metric('stock_structure', '.0f')}/{metric('stock_timing', '.0f')}"
        if col == 10:
            ratio = metric('stock_vol_ratio', '.2f')
            if ratio == '—':
                return ratio
            return f"缩量 {ratio}×" if 0 < float(ratio) < 0.8 else f'{ratio}×'
        if col == 11:
            return self.state_label(d, t, sid)
        key, fmt = (('day_pct_stock', '+.2f'), ('cum_strength', '+.2f'), ('strength', '+.2f'),
                    ('stock_anomaly', '.0f'))[col - 6]
        return metric(key, fmt)


class _CatchResult(QObject):
    ready = pyqtSignal(object)


class _CatchJob(QRunnable):
    def __init__(self, frame, result, prev_timeline=None, start_slot=0):
        super().__init__()
        self.frame, self.result = frame, result
        self.prev_timeline = prev_timeline
        self.start_slot = int(start_slot)

    def run(self):
        checkpoint = {}
        try:
            payload = (
                self.frame,
                stock_catch_timeline(
                    self.frame,
                    prev_timeline=self.prev_timeline,
                    start_slot=self.start_slot,
                    checkpoint_out=checkpoint,
                ),
                '',
                checkpoint if checkpoint else None,
            )
        except (KeyError, ValueError, TypeError, IndexError) as exc:
            log.warning('潮汐个股候选计算失败: %s', exc)
            payload = (self.frame, None, str(exc), None)
        try:
            self.result.ready.emit(payload)
        except RuntimeError:  # 被关闭的窗口不接收后台结果
            pass


class StockCatchDialog(QDialog):
    favorite_toggled = pyqtSignal(str)
    current_row_changed = pyqtSignal(QModelIndex)
    _COL_DEFAULT_WIDTHS = (64, 96, 50, 50, 54, 68, 64, 70, 62, 62, 68, 86)
    _COL_MIN_WIDTHS = (50, 64, 42, 42, 44, 54, 50, 54, 48, 46, 52, 60)
    _COL_WEIGHTS = (0.075, 0.125, 0.065, 0.065, 0.070, 0.085, 0.080, 0.085, 0.075, 0.075, 0.090, 0.115)

    def __init__(self, state_label, config_path, parent):
        super().__init__(parent, Qt.WindowType.Tool)
        self.setWindowTitle('潮汐个股捕手 · 全市场')
        self.resize(920, 380)
        self.config_path = config_path
        self._requested = (None, 0, '')
        self._completed = (None, None, '', None)
        self._completed_checkpoint = None
        self._job = None
        self._stamp = None
        self._updating_model = False
        self._fitting_columns = False
        self._auto_fit_enabled = True
        self._result = _CatchResult(self)
        self._result.ready.connect(self._worker_ready)
        self._save_timer = QTimer(self)
        self._save_timer.setSingleShot(True)
        self._save_timer.setInterval(200)
        self._save_timer.timeout.connect(self.save)
        self._fit_timer = QTimer(self)
        self._fit_timer.setSingleShot(True)
        self._fit_timer.setInterval(60)
        self._fit_timer.timeout.connect(self._auto_fit_columns)
        self._last_valid_rect = None
        self.pool_button = QPushButton('信号池')
        self.pool_button.setCheckable(True)
        self.pool_button.setToolTip('查看截至游标的全部独立个股捕获记录；关闭后显示当前 Top 10。')
        self.pool_button.toggled.connect(self._refresh_mode)
        self.favorite_button = QPushButton('★ 重点')
        self.favorite_button.setCheckable(True)
        self.favorite_button.setEnabled(False)
        self.favorite_button.setToolTip('将当前选中的个股设为或取消潮汐重点关注（跨会话持久化）。')
        self.favorite_button.clicked.connect(self._toggle_selected_favorite)
        self.auto_col_button = QPushButton('自动列')
        self.auto_col_button.setToolTip('按当前窗口宽度自动缩放各列宽；右键表头也可自动适配或恢复默认。')
        self.auto_col_button.clicked.connect(lambda: self._auto_fit_columns(enable_auto=True, save=True))
        self.search = QLineEdit()
        self.search.setPlaceholderText('搜代码 / 名称')
        self.search.textChanged.connect(self._render)
        self.status = QLabel()
        self.view = QTableView()
        self.model = StockCatchModel(state_label, self)
        self.view.setModel(self.model)
        self.view.setSelectionBehavior(QTableView.SelectionBehavior.SelectRows)
        self.view.setSelectionMode(QTableView.SelectionMode.SingleSelection)
        self.view.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.view.verticalHeader().hide()
        header = self.view.horizontalHeader()
        header.setStretchLastSection(False)
        header.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        header.customContextMenuRequested.connect(self._show_header_menu)
        self.view.setAlternatingRowColors(True)
        default_widths = {i: width for i, width in enumerate(self._COL_DEFAULT_WIDTHS)}
        for i, width in default_widths.items():
            self.view.setColumnWidth(i, width)
        setup_header_persistence(
            self.view,
            _HEADER_NODE,
            default_widths=default_widths,
            storage_path=self.config_path,
            save_on_change=True,
        )
        header.sectionResized.connect(self._on_header_section_resized)
        self.view.selectionModel().currentRowChanged.connect(self._on_current_row_changed)
        controls = QHBoxLayout()
        controls.addWidget(self.pool_button)
        controls.addWidget(self.favorite_button)
        controls.addWidget(self.search, 1)
        controls.addWidget(self.auto_col_button)
        layout = QVBoxLayout(self)
        layout.addLayout(controls)
        layout.addWidget(self.status)
        layout.addWidget(self.view)
        config = load_config_node(_CONFIG_NODE, {}, config_path=self.config_path)
        if isinstance(config, dict):
            self._restore_window_geometry(config)
            if 'auto_fit' in config:
                self._auto_fit_enabled = bool(config.get('auto_fit'))
            self.pool_button.blockSignals(True)
            self.pool_button.setChecked(bool(config.get('pool')))
            self.pool_button.blockSignals(False)

    def _on_header_section_resized(self, *_args):
        if self._fitting_columns or getattr(self.view, '_is_restoring_header', False):
            return
        if self.isVisible():
            self._auto_fit_enabled = False
            self._save_timer.start()

    def _auto_fit_columns(self, enable_auto: bool = False, save: bool = False):
        if enable_auto:
            self._auto_fit_enabled = True
        if not self._auto_fit_enabled and not enable_auto:
            return
        vw = max(1, self.view.viewport().width() - 4)
        if vw <= 10:
            return
        cols = [col for col in range(len(self._COL_WEIGHTS)) if not self.view.isColumnHidden(col)]
        if not cols:
            return
        min_sum = sum(self._COL_MIN_WIDTHS[col] for col in cols)
        self._fitting_columns = True
        try:
            if vw >= min_sum:
                total_w = sum(self._COL_WEIGHTS[col] for col in cols)
                remaining = vw - min_sum
                for col in cols:
                    w_px = self._COL_MIN_WIDTHS[col] + int(remaining * self._COL_WEIGHTS[col] / total_w)
                    self.view.setColumnWidth(col, w_px)
            else:
                # 极窄窗口下按最小宽度等比压缩，确保全部列在视口内可见
                scale = vw / max(1, min_sum)
                for col in cols:
                    self.view.setColumnWidth(col, max(32, int(self._COL_MIN_WIDTHS[col] * scale)))
        finally:
            self._fitting_columns = False
        if save:
            self.save()

    def _reset_default_widths(self):
        self._auto_fit_enabled = False
        self._fitting_columns = True
        try:
            for col, width in enumerate(self._COL_DEFAULT_WIDTHS):
                self.view.setColumnWidth(col, width)
        finally:
            self._fitting_columns = False
        self.save()

    def _show_header_menu(self, pos):
        menu = QMenu(self.view)
        act_auto = menu.addAction('自动适配列宽（随窗口缩放）')
        act_reset = menu.addAction('恢复默认列宽')
        chosen = menu.exec(self.view.horizontalHeader().mapToGlobal(pos))
        if chosen == act_auto:
            self._auto_fit_columns(enable_auto=True, save=True)
        elif chosen == act_reset:
            self._reset_default_widths()

    def _clamp_to_screens(self, x: int, y: int, w: int, h: int) -> QRect:
        screens = QGuiApplication.screens()
        if not screens:
            return QRect(x, y, w, h)
        target = QRect(x, y, w, h)
        center = target.center()
        avail = None
        for scr in screens:
            geo = scr.availableGeometry()
            if geo.contains(center) or geo.intersects(target):
                avail = geo
                break
        if avail is None:
            avail = QGuiApplication.primaryScreen().availableGeometry()
        cw = max(480, min(w, avail.width()))
        ch = max(240, min(h, avail.height()))
        cx = max(avail.left(), min(x, avail.right() - cw + 1))
        cy = max(avail.top(), min(y, avail.bottom() - ch + 1))
        return QRect(cx, cy, cw, ch)

    def _restore_window_geometry(self, config: dict):
        rect_data = config.get('window_rect')
        if isinstance(rect_data, (list, tuple)) and len(rect_data) == 4:
            try:
                x, y, w, h = (int(v) for v in rect_data)
                if w >= 360 and h >= 200:
                    clamped = self._clamp_to_screens(x, y, w, h)
                    self.resize(clamped.size())
                    self.move(clamped.topLeft())
                    self._last_valid_rect = QRect(clamped)
                    return
            except (TypeError, ValueError):
                pass
        encoded = config.get('geometry')
        if isinstance(encoded, str) and encoded:
            if self.restoreGeometry(QByteArray.fromHex(encoded.encode('ascii', errors='ignore'))):
                g = self.geometry()
                if g.width() >= 360 and g.height() >= 200:
                    clamped = self._clamp_to_screens(g.x(), g.y(), g.width(), g.height())
                    self.resize(clamped.size())
                    self.move(clamped.topLeft())
                    self._last_valid_rect = QRect(clamped)

    @staticmethod
    def restore_visible(config_path):
        config = load_config_node(_CONFIG_NODE, {}, config_path=config_path)
        return isinstance(config, dict) and bool(config.get('visible'))

    def _capture_valid_rect(self) -> QRect:
        if self.isVisible() and not self.isMinimized():
            sz = self.size()
            if sz.width() >= 360 and sz.height() >= 200:
                self._last_valid_rect = QRect(self.pos(), sz)
        if self._last_valid_rect is not None:
            return self._last_valid_rect
        sz = self.size()
        return QRect(self.pos(), sz) if sz.width() >= 360 and sz.height() >= 200 else QRect(self.pos(), self.size())

    def save(self, visible=None):
        self._save_timer.stop()
        rect = self._capture_valid_rect()
        save_config_node(_CONFIG_NODE, dict(
            geometry=self.saveGeometry().toHex().data().decode('ascii'),
            window_rect=[int(rect.x()), int(rect.y()), int(rect.width()), int(rect.height())],
            pool=self.pool_button.isChecked(),
            auto_fit=bool(self._auto_fit_enabled),
            visible=self.isVisible() if visible is None else visible,
        ), config_path=self.config_path)
        fn = getattr(self.view, 'save_header_state', None)
        if callable(fn):
            try:
                fn(sync=True)
            except Exception:
                pass

    def showEvent(self, event):
        super().showEvent(event)
        if self._last_valid_rect is not None and not self.isMinimized():
            if self.pos() != self._last_valid_rect.topLeft() or self.size() != self._last_valid_rect.size():
                self.resize(self._last_valid_rect.size())
                self.move(self._last_valid_rect.topLeft())
        if self._auto_fit_enabled:
            self._fit_timer.start()

    def moveEvent(self, event):
        super().moveEvent(event)
        if self.isVisible() and not self.isMinimized():
            self._capture_valid_rect()
            self._save_timer.start()

    def resizeEvent(self, event):
        super().resizeEvent(event)
        if self.isVisible() and not self.isMinimized():
            self._capture_valid_rect()
            if self._auto_fit_enabled:
                self._fit_timer.start()
            self._save_timer.start()

    def closeEvent(self, event):
        self._fit_timer.stop()
        self._capture_valid_rect()
        self.save(visible=False)
        self.update_frame(None, 0, '')
        super().closeEvent(event)

    def _refresh_mode(self):
        self._save_timer.start()
        self._render()

    @staticmethod
    def _frame_key(frame):
        if frame is None:
            return None
        return (id(frame), int(frame.get('version', 0)), int(frame.get('latest', -1)), frame.get('day', ''))

    def _selected_code(self):
        index = self.view.currentIndex()
        if not index.isValid() or not (0 <= index.row() < len(self.model.ids)):
            return ''
        code = self.model.data(self.model.index(index.row(), 0))
        return str(code or '')

    def update_favorite_button(self):
        code = self._selected_code()
        self.favorite_button.setEnabled(bool(code))
        self.favorite_button.setChecked(bool(code and code in self.model.favorites))

    def _toggle_selected_favorite(self):
        code = self._selected_code()
        if code:
            self.favorite_toggled.emit(code)
        self.update_favorite_button()

    def _on_current_row_changed(self, current: QModelIndex, _prev: QModelIndex):
        self.update_favorite_button()
        if not self._updating_model and current.isValid():
            self.current_row_changed.emit(current)

    def update_frame(self, frame, slot, mode):
        self._requested = (frame, slot, mode)
        self._render()

    def _worker_ready(self, payload):
        self._job = None
        self._stamp = None
        if len(payload) == 4:
            frame, timeline, error, checkpoint = payload
        else:
            frame, timeline, error = payload
            checkpoint = None
        if self.isVisible() and self._frame_key(self._requested[0]) == self._frame_key(frame):
            self._completed = (frame, timeline, error, self._frame_key(frame))
            self._completed_checkpoint = checkpoint
        if self.isVisible():
            self._render()

    @staticmethod
    def _min_dirty_slot_since(prev_frame, frame) -> int:
        """计算自 prev_frame 以来跨版本的最小脏槽，防止跳帧时漏算历史回填。"""
        if (
            prev_frame is None
            or frame is None
            or prev_frame.get('day') != frame.get('day')
            or len(prev_frame.get('codes') or ()) != len(frame.get('codes') or ())
        ):
            return 0
        prev_ver = prev_frame.get('version')
        cur_ver = frame.get('version')
        if prev_ver is None or cur_ver is None:
            return 0
        prev_ver = int(prev_ver)
        cur_ver = int(cur_ver)
        if cur_ver < prev_ver:
            return 0
        if cur_ver == prev_ver:
            return int(frame.get('latest', -1)) + 1
        history = frame.get('dirty_history')
        if history:
            min_slot = None
            expected_v = prev_ver + 1
            for ver, slot in history:
                v = int(ver)
                if v <= prev_ver:
                    continue
                if v != expected_v:
                    return 0
                s = int(slot)
                min_slot = s if min_slot is None else min(min_slot, s)
                expected_v += 1
                if expected_v > cur_ver:
                    break
            if expected_v == cur_ver + 1 and min_slot is not None:
                return min_slot
            return 0
        if cur_ver == prev_ver + 1 and 'last_calc_min_slot' in frame:
            return int(frame.get('last_calc_min_slot', 0))
        return 0

    def _render(self):
        frame, slot, mode = self._requested
        if frame is None:
            self._stamp = None
            self._completed = (None, None, '', None)
            self._completed_checkpoint = None
            if self.model.data_frame is not None:
                self._updating_model = True
                try:
                    self.model.set_frame(None, 0, np.empty(0, dtype=int), (), ())
                finally:
                    self._updating_model = False
            self.view.setEnabled(False)
            self.update_favorite_button()
            self.status.setText(f'等待潮汐行情 · {mode}' if mode else '等待潮汐行情')
            return
        query = self.search.text().strip().casefold()
        req_key = self._frame_key(frame)
        ready = (self._completed[0] is frame and self._completed[3] == req_key)
        min_dirty = 0
        if not ready:
            prev_frame, prev_timeline, _prev_err, _prev_key = self._completed
            if prev_frame is not None and prev_timeline is not None:
                prev_len = len(prev_timeline[0])
                min_dirty = self._min_dirty_slot_since(prev_frame, frame)
                cur_latest = int(frame.get('latest', -1))
                if prev_len > 0 and min_dirty >= prev_len and cur_latest == prev_len - 1:
                    self._completed = (frame, prev_timeline, '', req_key)
                    ready = True
        stamp = (req_key, slot, mode, self.pool_button.isChecked(), query, ready)
        if self._stamp == stamp:
            return
        self._stamp = stamp
        label = f"{frame['day']} {minute_label(slot)} · {mode}"
        if not ready:
            previous = self.model.data_frame
            same_day_advance = (previous is not None and previous['day'] == frame['day'] and self.model.slot <= slot)
            if same_day_advance:
                self.status.setText(f'{label} · 同步中 · 上次 {minute_label(self.model.slot)}')
            else:
                self.status.setText(f'{label} · 计算中')
            if previous is not None and not same_day_advance:
                self._updating_model = True
                try:
                    self.model.set_frame(None, 0, np.empty(0, dtype=int), (), ())
                finally:
                    self._updating_model = False
                self.view.setEnabled(False)
                self.update_favorite_button()
            if self._job is None and self.isVisible():
                prev_frame, prev_timeline, _prev_err, _prev_key = self._completed
                start_slot = 0
                resume_tl = None
                if prev_frame is not None and prev_timeline is not None:
                    prev_len = len(prev_timeline[0])
                    cur_latest = int(frame.get('latest', -1))
                    if prev_len > 0 and min_dirty >= prev_len and cur_latest >= prev_len:
                        resume_tl = prev_timeline
                        start_slot = prev_len
                    elif (
                        prev_len > 0
                        and min_dirty == prev_len - 1
                        and cur_latest >= prev_len - 1
                        and isinstance(self._completed_checkpoint, dict)
                        and self._completed_checkpoint.get('slot') == prev_len - 1
                    ):
                        resume_tl = (
                            prev_timeline[0][:-1],
                            self._completed_checkpoint['first'],
                            self._completed_checkpoint['entered'],
                        )
                        start_slot = prev_len - 1
                self._job = _CatchJob(frame, self._result, prev_timeline=resume_tl, start_slot=start_slot)
                QThreadPool.globalInstance().start(self._job)
            return
        _, timeline, error, _ = self._completed
        if timeline is None:
            self.status.setText(f'{label} · {error}')
            return
        rankings, first, entered = timeline
        if self.pool_button.isChecked():
            ids = np.flatnonzero((first >= 0) & (first <= slot))
            ids = ids[np.argsort(-first[ids], kind='stable')]
            signals = frame.get('signals', {})
            confirmed = np.array([
                sid for sid, code in enumerate(frame['codes'])
                if code in signals and self.model.state_label(frame, slot, sid) == TIDE_CONFIRMED_LABEL
            ], dtype=int) if signals else np.empty(0, dtype=int)
            if len(confirmed):
                ids = np.r_[confirmed, ids[~np.isin(ids, confirmed)]]
            summary = f'信号池 {len(ids)} 只 · 近5分钟确认 {len(confirmed)} 只'
        else:
            ids = rankings[slot] if 0 <= slot < len(rankings) else np.empty(0, dtype=int)
            summary = f'Top 10 · {len(ids)} 只'
        if query:
            ids = np.array([sid for sid in ids if query in frame['codes'][sid].casefold()
                            or query in frame['names'][sid].casefold()], dtype=int)
            summary += f' · 匹配 {len(ids)} 只'
        current = self.view.currentIndex()
        selected = self.model.data(self.model.index(current.row(), 0)) if current.isValid() else ''
        self._updating_model = True
        try:
            self.model.set_frame(frame, slot, ids, first, entered)
            self.view.setEnabled(True)
            if selected:
                codes = frame['codes']
                match = next((row for row, sid in enumerate(ids) if codes[sid] == selected), None)
                if match is not None:
                    self.view.setCurrentIndex(self.model.index(match, 0))
        finally:
            self._updating_model = False
        self.update_favorite_button()
        self.status.setText(f'{label} · {summary}')
