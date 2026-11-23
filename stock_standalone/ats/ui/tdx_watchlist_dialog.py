"""ATS 通达信自选股监控窗口。"""
import logging
import os
import threading
import time
from dataclasses import dataclass
from datetime import date, datetime
from math import isfinite
from numbers import Real

from PyQt6.QtCore import (QAbstractTableModel, QItemSelectionModel, QModelIndex,
                          QObject, QRect, QSignalBlocker, QTimer, Qt, pyqtSignal)
from PyQt6.QtGui import QColor, QGuiApplication
from PyQt6.QtWidgets import (QAbstractItemView, QComboBox, QFileDialog, QFrame, QHBoxLayout,
                             QLabel, QMenu, QPushButton, QSizePolicy, QStatusBar,
                             QTableView, QToolButton, QVBoxLayout, QWidget)

from JohnsonUtil import commonTips as cct
from ats.tdx_watchlist_monitor import (filter_watchlist, merge_reference_quotes,
                                       read_watchlist, reference_watchlist)
from ats.ui.styles import (COLOR_DOWN, COLOR_STABLE, COLOR_UP, DARK_THEME_QSS,
                           ColorPreservingItemDelegate, apply_dark_tooltip_palette,
                           load_config_snapshot, save_config_nodes_async, setup_header_persistence)
from tk_gui_modules.gui_config import WINDOW_CONFIG_FILE
from tk_gui_modules.magnetic_dock import bind_qt_magnetic_dock
from tk_gui_modules.window_mixin import WindowMixin


logger = logging.getLogger(__name__)
_WINDOW_KEY = 'tdx_watchlist_dialog'
_DEFAULT_WIDTH, _DEFAULT_HEIGHT = 840, 480
_SELECT_FILE_MESSAGE = '请添加或勾选自选板块（.blk）'
_LOCAL_STRATEGIES = 'watchlist'
_WATCHLIST_STYLE = """
QFrame#watchlistToolbar {
    background: #1a1a1f;
    border: 1px solid #2e2e36;
}
QFrame#watchlistToolbar QLabel {
    background: transparent;
    color: #aad4ff;
    font-weight: bold;
}
QFrame#watchlistToolbar QPushButton, QFrame#watchlistToolbar QComboBox,
QFrame#watchlistToolbar QToolButton {
    background: #2e2e36;
    color: #e2e2e5;
    border: 1px solid #44444f;
    border-radius: 3px;
    padding: 2px 6px;
    min-width: 0;
}
QFrame#watchlistToolbar QComboBox { padding-right: 20px; }
QFrame#watchlistToolbar QToolButton { padding-right: 20px; text-align: left; }
QFrame#watchlistToolbar QComboBox QLineEdit { background: #2e2e36; border: none; }
QFrame#watchlistToolbar QPushButton:hover, QFrame#watchlistToolbar QComboBox:hover,
QFrame#watchlistToolbar QComboBox:focus, QFrame#watchlistToolbar QToolButton:hover {
    border-color: #aad4ff;
}
QFrame#watchlistToolbar QPushButton#watchlistRefresh:enabled {
    background: #1a3333;
    color: #00ffcc;
    border-color: #00ffcc;
}
QFrame#watchlistToolbar QPushButton:disabled { color: #8e8e93; }
QTableView#watchlistQuotes QScrollBar:horizontal {
    background: #121214;
    height: 10px;
}
QTableView#watchlistQuotes QScrollBar::handle:horizontal {
    background: #2e2e36;
    min-width: 20px;
    border-radius: 5px;
}
QTableView#watchlistQuotes QScrollBar::handle:horizontal:hover { background: #3e3e4a; }
QTableView#watchlistQuotes QScrollBar::add-line:horizontal,
QTableView#watchlistQuotes QScrollBar::sub-line:horizontal { width: 0; }
"""


class _WatchlistModel(QAbstractTableModel):
    def __init__(self, parent):
        super().__init__(parent)
        self.rows = []
        self.columns = []
        self._aliases = []
        self._sort_key = 'pct'
        self._sort_order = Qt.SortOrder.DescendingOrder

    def rowCount(self, parent=QModelIndex()):
        return 0 if parent.isValid() else len(self.rows)

    def columnCount(self, parent=QModelIndex()):
        return 0 if parent.isValid() else len(self.columns)

    def headerData(self, section, orientation, role=Qt.ItemDataRole.DisplayRole):
        if (role == Qt.ItemDataRole.DisplayRole and orientation == Qt.Orientation.Horizontal
                and 0 <= section < len(self.columns)):
            return self.columns[section][0]
        return None

    def _value(self, row, column):
        return next((row[key] for key in self._aliases[column] if key in row), None)

    def data(self, index, role=Qt.ItemDataRole.DisplayRole):
        if not index.isValid() or role not in (Qt.ItemDataRole.DisplayRole,
                                                Qt.ItemDataRole.ToolTipRole,
                                                Qt.ItemDataRole.TextAlignmentRole,
                                                Qt.ItemDataRole.ForegroundRole):
            return None
        column = index.column()
        if role == Qt.ItemDataRole.ForegroundRole:
            if self.columns[column][1].lower() not in ('pct', 'dff', 'dff2', 'dff3'):
                return None
            value = self._value(self.rows[index.row()], column)
            if isinstance(value, Real) and isfinite(value):
                return QColor(COLOR_UP if value > 0 else COLOR_DOWN if value < 0 else COLOR_STABLE)
            return None
        value = self._value(self.rows[index.row()], column)
        if role == Qt.ItemDataRole.TextAlignmentRole:
            return Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter if isinstance(value, Real) else None
        if value is None:
            return ''
        if isinstance(value, Real):
            return str(round(value, 2)) if isfinite(value) else ''
        return str(value)

    def _sorted_rows(self, rows):
        column = next((i for i, (_, key) in enumerate(self.columns) if key == self._sort_key), 2)
        available, missing = [], []
        for row in rows:
            value = self._value(row, column)
            if value is None or (isinstance(value, Real) and not isfinite(value)):
                missing.append(row)
                continue
            label = str(value).strip()
            if not label:
                missing.append(row)
                continue
            try:
                number = float(value)
            except (TypeError, ValueError, OverflowError):
                available.append(((1, label.casefold()), row))
            else:
                if isfinite(number):
                    available.append(((0, number), row))
                else:
                    missing.append(row)
        available.sort(key=lambda entry: entry[0], reverse=self._sort_order == Qt.SortOrder.DescendingOrder)
        return [row for _, row in available] + missing

    def sort(self, column, order=Qt.SortOrder.AscendingOrder):
        if not 0 <= column < len(self.columns):
            return
        self._sort_key, self._sort_order = self.columns[column][1], order
        if not self.rows:
            return
        rows = self._sorted_rows(self.rows)
        positions = {row['code']: i for i, row in enumerate(rows)}
        self.layoutAboutToBeChanged.emit()
        previous = self.persistentIndexList()
        current = [self.index(positions[self.rows[index.row()]['code']], index.column()) for index in previous]
        self.rows = rows
        self.changePersistentIndexList(previous, current)
        self.layoutChanged.emit()

    def replace_rows(self, rows, columns, column_map):
        columns_changed = columns != self.columns
        if columns_changed:
            self.beginResetModel()
            self.columns = columns
            if not any(key == self._sort_key for _, key in columns):
                self._sort_key, self._sort_order = 'pct', Qt.SortOrder.DescendingOrder
        self._aliases = [(key, key.lower(), key.upper(), column_map.get(key, column_map.get(key.lower(), key)))
                         for _, key in columns]
        rows = self._sorted_rows(rows)
        if columns_changed:
            self.rows = rows
            self.endResetModel()
        elif len(rows) == len(self.rows) and all(a['code'] == b['code'] for a, b in zip(rows, self.rows)):
            self.rows = rows
            if rows:
                self.dataChanged.emit(self.index(0, 0), self.index(len(rows) - 1, len(columns) - 1))
        else:
            self.beginResetModel()
            self.rows = rows
            self.endResetModel()

    def clear(self):
        if self.rows:
            self.beginResetModel()
            self.rows = []
            self.endResetModel()


class _BlockMenu(QMenu):
    def mouseReleaseEvent(self, event):
        action = self.actionAt(event.position().toPoint())
        if event.button() == Qt.MouseButton.LeftButton and action and action.isCheckable():
            action.trigger()
            event.accept()
            return
        super().mouseReleaseEvent(event)

    def keyPressEvent(self, event):
        action = self.activeAction()
        if event.key() in (Qt.Key.Key_Space, Qt.Key.Key_Return, Qt.Key.Key_Enter) and action and action.isCheckable():
            action.trigger()
            event.accept()
            return
        super().keyPressEvent(event)


class _Result(QObject):
    preview = pyqtSignal(object)
    finished = pyqtSignal(object)


@dataclass
class _RefreshResult:
    generation: int
    day: date
    active: bool
    rows: list
    missing: int
    total: int
    error: str
    reference: bool = False


class TdxWatchlistDialog(QWidget, WindowMixin):
    def __init__(self, main_window):
        super().__init__(None)
        self.main_window = main_window
        self.setWindowTitle('TDX自选股监控')
        self.anchor_edge = None
        self.is_hidden_state = False
        self.normal_geometry = None
        self.stays_on_top = False
        self._day = datetime.now().date()
        self._generation = 0
        self._busy = False
        self._pending_refresh = False
        self._closed = False
        self._live_generation = None
        self._preview_generation = None
        self._complete_reference_day = None
        self._native_moving = False
        self._activate_message = 0
        if os.name == 'nt':
            import ctypes
            self._activate_message = ctypes.windll.user32.RegisterWindowMessageW('PyQuant.TdxWatchlist.Activate.v1')
        self._geometry_config = self._get_config_file_path(WINDOW_CONFIG_FILE, self._get_dpi_scale_factor())
        self._persisted_window_name = _WINDOW_KEY
        config = load_config_snapshot()
        geometry_config = config
        if self._geometry_config != WINDOW_CONFIG_FILE:
            geometry_config = load_config_snapshot(self._geometry_config)
        self._result = _Result(self)
        self._result.preview.connect(self._on_preview)
        self._result.finished.connect(self._on_result)
        self._magnetic_dock = bind_qt_magnetic_dock(self, title='TDX自选监控')
        self.snap_timer = QTimer(self)
        self.snap_timer.setSingleShot(True)
        self.snap_timer.timeout.connect(self._magnetic_dock.detect_and_snap)
        self.hover_timer = QTimer(self)
        self.hover_timer.setInterval(100)
        self.hover_timer.timeout.connect(self._magnetic_dock.check_hover)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(6, 6, 6, 3)
        layout.setSpacing(4)
        toolbar = QFrame()
        toolbar.setObjectName('watchlistToolbar')
        controls = QVBoxLayout(toolbar)
        controls.setContentsMargins(6, 4, 6, 4)
        controls.setSpacing(3)
        layout.addWidget(toolbar)
        bar = QHBoxLayout()
        bar.setSpacing(4)
        bar.addWidget(QLabel('自选板块'))
        self.blocks_button = QToolButton()
        self.blocks_button.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self.blocks_button.setPopupMode(QToolButton.ToolButtonPopupMode.InstantPopup)
        self.blocks_button.setToolTip('点击勾选或取消多个板块')
        self.blocks_menu = _BlockMenu(self.blocks_button)
        self.blocks_menu.setToolTipsVisible(True)
        self.blocks_button.setMenu(self.blocks_menu)
        self._block_actions = {}
        paths = config.get('tdx_watchlist_paths')
        selected_paths = config.get('tdx_watchlist_selected_paths')
        if not isinstance(selected_paths, list):
            legacy = config.get('tdx_watchlist_selected_path')
            selected_paths = paths if legacy == '' and isinstance(paths, list) else [legacy]
        if isinstance(paths, list):
            for path in paths:
                if isinstance(path, str) and path:
                    self._append_path(path, checked=path in selected_paths)
        add = QPushButton('添加…')
        self.remove_path_button = QPushButton('移除已选')
        add.clicked.connect(self._add_path)
        self.remove_path_button.clicked.connect(self._remove_path)
        bar.addWidget(self.blocks_button, 1)
        bar.addWidget(add)
        bar.addWidget(self.remove_path_button)
        bar.addSpacing(8)
        bar.addWidget(QLabel('周期'))
        self.interval = QComboBox()
        self.interval.addItem('自动', 0)
        self.interval.setToolTip('自动使用 IPC 默认刷新周期')
        for sec in (5, 10, 15, 30, 45, 60, 120, 180, 300):
            self.interval.addItem(f'{sec}秒', sec)
        selected = config.get('tdx_watchlist_interval', 0)
        try:
            selected = int(selected or 0)
        except (TypeError, ValueError, OverflowError):
            selected = 0
        self.interval.setCurrentIndex(max(0, self.interval.findData(selected)))
        bar.addWidget(self.interval)
        controls.addLayout(bar)

        filters = QHBoxLayout()
        filters.setSpacing(4)
        filters.addWidget(QLabel('策略'))
        self.strategy_group = QComboBox()
        self.strategy_group.setToolTip('切换 ATS History 分组或自选监控专用策略')
        filters.addWidget(self.strategy_group)
        self.strategy = QComboBox()
        self.strategy.setEditable(True)
        self.strategy.setInsertPolicy(QComboBox.InsertPolicy.NoInsert)
        self.strategy.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
        self.strategy.setMinimumContentsLength(8)
        self.strategy.lineEdit().setPlaceholderText('输入或选择策略')
        self.strategy.lineEdit().setClearButtonEnabled(True)
        self.strategy.setToolTip('使用 IPC 行情计算策略，手输的新策略保存到自选监控')
        filters.addWidget(self.strategy, 1)
        save = QPushButton('保存')
        self.delete_strategy_button = QPushButton('删除')
        self.delete_strategy_button.setToolTip('删除自选监控专用策略')
        self.refresh_button = QPushButton('刷新')
        self.refresh_button.setObjectName('watchlistRefresh')
        save.clicked.connect(self._save_strategy)
        self.delete_strategy_button.clicked.connect(self._delete_strategy)
        self.refresh_button.clicked.connect(self._save_strategy)
        for button in (save, self.delete_strategy_button, self.refresh_button):
            filters.addWidget(button)
        self._load_strategies(config)
        controls.addLayout(filters)
        self.table = QTableView()
        self.table.setObjectName('watchlistQuotes')
        self.table.setItemDelegate(ColorPreservingItemDelegate(self.table))
        self.table.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)
        self.table.setAlternatingRowColors(True)
        self.table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.table.setHorizontalScrollMode(QAbstractItemView.ScrollMode.ScrollPerPixel)
        self.table.setVerticalScrollMode(QAbstractItemView.ScrollMode.ScrollPerPixel)
        self.table.setWordWrap(False)
        self.table.verticalHeader().hide()
        header = self.table.horizontalHeader()
        header.setDefaultAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)
        header.setDefaultSectionSize(76)
        self._model = _WatchlistModel(self)
        self._model.replace_rows([], self._get_columns(), {})
        self.table.setModel(self._model)
        self.table.sortByColumn(2, Qt.SortOrder.DescendingOrder)
        self.table.setSortingEnabled(True)
        self.table.doubleClicked.connect(self._link)
        layout.addWidget(self.table, 1)
        setup_header_persistence(
            self.table, 'tdx_watchlist_table',
            default_widths=[68, 96, 66, 65, 65, 65, 65, 65, 76, 116, 92, 76],
        )
        self.status = QStatusBar()
        layout.addWidget(self.status)
        self._set_status(_SELECT_FILE_MESSAGE)
        self.timer = QTimer(self)
        self.timer.timeout.connect(self._poll)
        self.edit_timer = QTimer(self)
        self.edit_timer.setSingleShot(True)
        self.edit_timer.setInterval(400)
        self.edit_timer.timeout.connect(self._apply_strategy_draft)
        self.day_timer = QTimer(self)
        self.day_timer.setInterval(1000)
        self.day_timer.timeout.connect(self._check_day)
        self.strategy_group.currentIndexChanged.connect(self._strategy_group_changed)
        self.strategy.currentTextChanged.connect(self._strategy_changed)
        self.strategy.activated.connect(self._save_strategy)
        self.strategy.lineEdit().editingFinished.connect(self._finish_strategy_edit)
        self.interval.currentIndexChanged.connect(self._interval_changed)
        self.sync_ats_style()
        self._update_interval()
        self._update_polling()
        self._restore_window_geometry(geometry_config.get(_WINDOW_KEY))

    def sync_ats_style(self):
        qss = self.main_window.styleSheet() if isinstance(self.main_window, QWidget) else ''
        qss = (qss or DARK_THEME_QSS) + _WATCHLIST_STYLE
        if self.styleSheet() != qss:
            self.setStyleSheet(qss)
            apply_dark_tooltip_palette(self)
        self.table.ensurePolished()
        self.table.verticalHeader().setDefaultSectionSize(self.table.fontMetrics().height() + 6)

    def fit_restore_geometry(self, rect, *, legacy=False):
        screen = QGuiApplication.screenAt(rect.topLeft()) if rect.isValid() else None
        screen = screen or getattr(self.main_window, 'screen', self.screen)() or self.screen()
        if screen is None:
            return rect if rect.isValid() else QRect(100, 100, _DEFAULT_WIDTH, _DEFAULT_HEIGHT)
        area = screen.availableGeometry().adjusted(8, 32, -8, -8)
        minimum = self.minimumSizeHint()
        oversized = legacy and (rect.width() > 2 * _DEFAULT_WIDTH or rect.height() > 2 * _DEFAULT_HEIGHT
                                or rect.width() > area.width() or rect.height() > area.height())
        if not rect.isValid() or oversized:
            rect = QRect(0, 0, _DEFAULT_WIDTH, _DEFAULT_HEIGHT)
            rect.moveCenter(area.center())
        width = max(minimum.width(), min(rect.width(), area.width()))
        height = max(minimum.height(), min(rect.height(), area.height()))
        x = max(area.left(), min(rect.x(), area.right() - width + 1))
        y = max(area.top(), min(rect.y(), area.bottom() - height + 1))
        return QRect(x, y, width, height)

    def _restore_window_geometry(self, saved):
        rect = QRect()
        if isinstance(saved, dict):
            try:
                rect = QRect(*(int(saved[key]) for key in ('x', 'y', 'width', 'height')))
            except (KeyError, TypeError, ValueError, OverflowError):
                pass
        legacy = isinstance(saved, dict) and not saved.get('compact_geometry')
        self.setGeometry(self.fit_restore_geometry(rect, legacy=legacy))

    def _save_config(self, updates, *, config_path=None):
        accepted = save_config_nodes_async(updates, config_path=config_path)
        if not accepted:
            logger.warning('自选监控配置保存繁忙: %s', ', '.join(updates))
            self._set_status('配置保存繁忙，请重试')
        return accepted

    def _set_status(self, message):
        if message != self.status.currentMessage():
            self.status.showMessage(message)
            self.status.setToolTip(message)

    def _update_interval(self):
        try:
            seconds = float(self.interval.currentData() or getattr(cct, 'duration_sleep_time', 45))
            milliseconds = int(seconds * 1000)
        except (ValueError, TypeError, OverflowError):
            milliseconds = 45000
        self.timer.setInterval(max(1000, min(milliseconds, 2_147_483_647)))

    def _interval_changed(self):
        self._update_interval()
        self._save_config({'tdx_watchlist_interval': self.interval.currentData() or 0})
        if self._busy:
            self._generation += 1
            self._pending_refresh = True

    def _invalidate_filter(self):
        self._generation += 1
        self._complete_reference_day = None
        self._model.clear()
        self._set_status('配置已改变，等待刷新' if self._has_selection() else _SELECT_FILE_MESSAGE)

    def _path_changed(self):
        self._invalidate_filter()
        self._save_paths()
        self._update_polling()
        self.refresh()

    def _strategy_changed(self):
        self._invalidate_filter()
        self._update_strategy_delete()
        self.edit_timer.start()

    def _append_path(self, path, *, checked=False):
        if path in self._block_actions:
            return
        name = self.fontMetrics().elidedText(os.path.basename(path), Qt.TextElideMode.ElideMiddle, 320)
        action = self.blocks_menu.addAction(name)
        action.setToolTip(path)
        action.setCheckable(True)
        action.setChecked(checked)
        action.toggled.connect(self._path_changed)
        self._block_actions[path] = action

    def _add_path(self):
        paths, _ = QFileDialog.getOpenFileNames(self, '选择通达信自选股', '', '通达信自选 (*.blk)')
        if not paths:
            return
        for path in paths:
            self._append_path(path, checked=True)
            with QSignalBlocker(self._block_actions[path]):
                self._block_actions[path].setChecked(True)
        self._path_changed()

    def _remove_path(self):
        for path in self._selected_paths():
            action = self._block_actions.pop(path)
            self.blocks_menu.removeAction(action)
            action.deleteLater()
        self._path_changed()

    def _save_paths(self):
        self._save_config({
            'tdx_watchlist_paths': self._configured_paths(),
            'tdx_watchlist_selected_paths': self._selected_paths(),
        })

    def _configured_paths(self):
        return list(self._block_actions)

    def _selected_paths(self):
        return [path for path, action in self._block_actions.items() if action.isChecked()]

    def _has_selection(self):
        return any(action.isChecked() for action in self._block_actions.values())

    def _update_polling(self):
        count = len(self._selected_paths())
        self.blocks_button.setText(f'已选 {count} / {len(self._block_actions)}' if self._block_actions else '尚未添加')
        self.blocks_button.setEnabled(bool(self._block_actions))
        self.remove_path_button.setEnabled(bool(count))
        self.refresh_button.setEnabled(bool(count))
        if count and self.isVisible() and not self.isMinimized():
            self.timer.start()
            self.day_timer.start()
        else:
            self.timer.stop()
            self.day_timer.stop()
            self._pending_refresh = False

    def _history_strategies(self, group):
        histories = getattr(self.main_window, 'search_histories', {}) or {}
        options = {}
        for entry in histories.get(group, ()):
            expr = entry.get('query', '') if isinstance(entry, dict) else entry
            if isinstance(expr, str) and expr.strip():
                note = entry.get('note', '') if isinstance(entry, dict) else ''
                options.setdefault(expr.strip(), str(note or '').strip())
        return options

    def _load_strategies(self, config):
        histories = getattr(self.main_window, 'search_histories', {}) or {}
        self.strategy_group.addItem('自选', _LOCAL_STRATEGIES)
        for group in histories:
            self.strategy_group.addItem(group, group)
        group = config.get('tdx_watchlist_strategy_group')
        saved = config.get('tdx_watchlist_strategies')
        self._local_strategies = dict.fromkeys(
            expr.strip() for expr in saved if isinstance(expr, str) and expr.strip()
        ) if isinstance(saved, list) else {}
        remembered = config.get('tdx_watchlist_strategy_selections')
        self._strategy_selections = dict(remembered) if isinstance(remembered, dict) else {}
        self._saved_strategy_settings = None
        if group is None:
            default = getattr(self.main_window, 'last_group', '')
            shared = {key: self._history_strategies(key) for key in histories}
            inherited = {expr for options in shared.values() for expr in options}
            self._local_strategies = {expr: None for expr in self._local_strategies if expr not in inherited}
            expr = str(config.get('tdx_watchlist_current_strategy') or '').strip()
            group = default if default in histories else _LOCAL_STRATEGIES
            if expr:
                group = next((key for key in dict.fromkeys([default, *histories])
                              if expr in shared.get(key, {})), _LOCAL_STRATEGIES)
                if group == _LOCAL_STRATEGIES:
                    self._local_strategies.setdefault(expr, None)
            self._strategy_selections[group] = expr
        if self.strategy_group.findData(group) < 0:
            group = _LOCAL_STRATEGIES
        self._show_strategy_group(group)

    def _show_strategy_group(self, group):
        self._strategy_source = group
        options = self._local_strategies if group == _LOCAL_STRATEGIES else self._history_strategies(group)
        expression = self._strategy_selections.get(group, next(iter(options), ''))
        self._displayed_strategy = expression if isinstance(expression, str) else ''
        with QSignalBlocker(self.strategy_group), QSignalBlocker(self.strategy):
            self.strategy_group.setCurrentIndex(self.strategy_group.findData(group))
            self.strategy.clear()
            self.strategy.addItem('')
            self.strategy.setItemData(0, '不使用策略', Qt.ItemDataRole.ToolTipRole)
            for expr, note in options.items():
                self.strategy.addItem(expr)
                self.strategy.setItemData(self.strategy.count() - 1, f'{note}\n{expr}' if note else expr,
                                          Qt.ItemDataRole.ToolTipRole)
            index = self.strategy.findText(self._displayed_strategy)
            if index >= 0:
                self.strategy.setCurrentIndex(index)
            else:
                self.strategy.setEditText(self._displayed_strategy)
            self.strategy.lineEdit().setCursorPosition(0)
        self._update_strategy_delete()

    def _update_strategy_delete(self):
        self.delete_strategy_button.setEnabled(
            self._strategy_source == _LOCAL_STRATEGIES and self.strategy.currentText().strip() in self._local_strategies
        )

    def _capture_strategy(self, *, remember_manual=False):
        group = self._strategy_source
        expr = self.strategy.currentText().strip()
        if expr and expr != self._displayed_strategy and self.strategy.findText(expr) < 0:
            group = _LOCAL_STRATEGIES
        if remember_manual and group == _LOCAL_STRATEGIES and expr:
            self._local_strategies.setdefault(expr, None)
        self._strategy_selections[group] = expr
        return group

    def _persist_strategies(self, group):
        settings = {
            'tdx_watchlist_strategy_group': group,
            'tdx_watchlist_strategy_selections': dict(self._strategy_selections),
            'tdx_watchlist_strategies': list(self._local_strategies),
            'tdx_watchlist_current_strategy': self._strategy_selections[group],
        }
        if settings != self._saved_strategy_settings and self._save_config(settings):
            self._saved_strategy_settings = settings

    def _strategy_group_changed(self):
        group = self.strategy_group.currentData()
        self.edit_timer.stop()
        self._capture_strategy(remember_manual=True)
        self._show_strategy_group(group)
        self._persist_strategies(self._capture_strategy())
        self._invalidate_filter()
        self.refresh()

    def _apply_strategy_draft(self):
        self._persist_strategies(self._capture_strategy())
        if self.timer.isActive():
            self.refresh()

    def _finish_strategy_edit(self):
        group = self._capture_strategy(remember_manual=True)
        if (group != self._strategy_source or
                (group == _LOCAL_STRATEGIES and self.strategy.findText(self._strategy_selections[group]) < 0)):
            self._show_strategy_group(group)
        self._persist_strategies(group)

    def _save_strategy(self):
        self.edit_timer.stop()
        self._finish_strategy_edit()
        self.refresh()

    def _delete_strategy(self):
        expr = self.strategy.currentText().strip()
        if self._strategy_source == _LOCAL_STRATEGIES and expr in self._local_strategies:
            self.edit_timer.stop()
            del self._local_strategies[expr]
            self._strategy_selections[_LOCAL_STRATEGIES] = ''
            self._show_strategy_group(_LOCAL_STRATEGIES)
            self._persist_strategies(_LOCAL_STRATEGIES)
            self._invalidate_filter()
            self.refresh()

    def _check_day(self):
        today = datetime.now().date()
        if today != self._day:
            self._day = today
            self._generation += 1
            self._model.clear()
            self._set_status('新交易日：等待当日行情')

    def _session_active(self, now):
        clock = now.hour * 10000 + now.minute * 100 + now.second
        return ((93000 <= clock <= 113030 or 125930 <= clock <= 150000)
                and self.main_window._is_market_session_active()
                and cct.get_day_istrade_date(now.date()))

    def _poll(self):
        if not self._busy and not self.edit_timer.isActive():
            now = datetime.now()
            if self._complete_reference_day != now.date() or self._session_active(now):
                self.refresh()

    def refresh(self):
        if self.edit_timer.isActive():
            self.edit_timer.stop()
            self._persist_strategies(self._capture_strategy())
        if self._closed or not self.isVisible() or self.isMinimized():
            return
        if not self._has_selection():
            self._set_status(_SELECT_FILE_MESSAGE)
            return
        self._check_day()
        if self._busy:
            self._pending_refresh = True
            return
        paths = self._selected_paths()
        now = datetime.now()
        day = now.date()
        active = self._session_active(now)
        if active:
            self._complete_reference_day = None
        generation = self._generation
        initializing = self._live_generation != generation
        show_preview = self._preview_generation != generation
        frame = getattr(self.main_window, 'current_df', None)
        frame_received_at = getattr(self.main_window, '_last_linkage_market_frame_at', 0.0)
        expression = self.strategy.currentText().strip()
        interval_seconds = max(1.0, self.timer.interval() / 1000.0)
        max_age = max(120.0, interval_seconds * 2)
        self._busy = True
        self._set_status('正在初始化行情…' if initializing or not active else '正在刷新实时行情…')
        signal = self._result

        def work():
            groups = {}

            def attach_blocks(rows):
                return [dict(row, watchlist=', '.join(groups[row['code']])) for row in rows]

            try:
                errors = []
                for selected_path in paths:
                    try:
                        for code in read_watchlist(selected_path):
                            groups.setdefault(code, []).append(os.path.basename(selected_path))
                    except (OSError, UnicodeError) as exc:
                        errors.append(f'{os.path.basename(selected_path)}: {exc}')
                codes = list(groups)
                reference = None
                if codes and (not active or initializing):
                    if show_preview:
                        signal.preview.emit(_RefreshResult(
                            generation, day, active, attach_blocks([dict(code=code, freshness='待行情') for code in codes]),
                            len(codes), len(codes), '', True,
                        ))
                    reference = reference_watchlist(codes, frame, now)
                    if show_preview:
                        signal.preview.emit(_RefreshResult(
                            generation, day, active, attach_blocks(reference),
                            sum('price' not in row for row in reference), len(codes), '', True,
                        ))
                quotes = []
                needs_network = active or any(row.get('trade_date') != day.isoformat() for row in reference or [])
                if codes and needs_network and generation == self._generation:
                    try:
                        from ats.tdx_realtime_fetcher import TDXRealtimeFetcher
                        quotes = TDXRealtimeFetcher.get_instance().get_security_quotes_safe(codes)
                    except Exception:
                        logger.exception('TDX行情获取失败，尝试IPC兜底')
                current = datetime.now()
                frame_age = time.monotonic() - frame_received_at
                rows, missing = [], 0
                use_reference = not active
                if active and codes and current.date() == day:
                    try:
                        rows, missing = filter_watchlist(codes, quotes, frame, frame_age, current, active, expression, max_age)
                        use_reference = reference is not None and missing == len(codes)
                    except ValueError as exc:
                        if reference is None:
                            raise
                        errors.append(str(exc))
                        use_reference = True
                if use_reference and reference is not None:
                    rows = merge_reference_quotes(reference, quotes, now)
                    missing = sum('price' not in row for row in rows)
                result = _RefreshResult(generation, day, active, attach_blocks(rows), missing,
                                        len(codes), ' · '.join(errors), use_reference)
            except Exception as exc:
                result = _RefreshResult(generation, day, active, [], 0, 0, str(exc))
            try:
                signal.finished.emit(result)
            except RuntimeError:
                pass
        try:
            threading.Thread(target=work, name='TdxWatchlistRefresh', daemon=True).start()
        except RuntimeError:
            self._busy = False
            logger.exception('启动自选监控刷新线程失败')
            self._set_status('刷新线程启动失败，等待重试')

    def _accept_result(self, result):
        return (not self._closed and self.isVisible() and not self.isMinimized()
                and self._has_selection() and result.generation == self._generation
                and result.day == datetime.now().date())

    def _on_preview(self, result):
        if self._accept_result(result):
            self._preview_generation = result.generation
            self._replace_rows(result.rows)
            self._set_status(f'正在初始化 · 自选 {result.total} 只 · 参考 {result.total - result.missing} 只')

    def _on_result(self, result):
        self._busy = False
        pending = self._pending_refresh
        self._pending_refresh = False
        if self._closed or not self.isVisible() or self.isMinimized() or not self._has_selection():
            return
        self._check_day()
        if not self._accept_result(result) or result.active != self._session_active(datetime.now()):
            if not self.edit_timer.isActive():
                self.refresh()
            return
        if result.error and not result.total:
            self._model.clear()
            self._set_status('刷新失败：' + result.error)
        else:
            self._replace_rows(result.rows)
            if result.reference:
                if not result.active and result.total and not result.missing:
                    self._complete_reference_day = result.day
                dates = sorted({row['trade_date'] for row in result.rows if row.get('freshness') == '参考'})
                date_text = f' · {dates[0]}' if dates else ''
                if len(dates) > 1:
                    date_text += f' 至 {dates[-1]}'
                mode = '等待实时行情' if result.active else '非连续交易时段'
                message = (f'{mode} · 参考 {result.total - result.missing}/{result.total} 只{date_text}'
                           f' · 缺失 {result.missing} 只')
                unknown = sum(row.get('freshness') == '日期未知' for row in result.rows)
                if unknown:
                    message += f' · 日期未知 {unknown} 只'
                if self.strategy.currentText().strip():
                    message += ' · 策略待实时行情'
            else:
                self._live_generation = result.generation
                message = (f'{result.day}  自选 {result.total} 只 · 符合 {len(result.rows)} 只'
                           f' · 缺失或过期 {result.missing} 只')
            self._set_status(f'{message} · {result.error}' if result.error else message)
        if pending and not self.edit_timer.isActive():
            self.refresh()

    def _replace_rows(self, rows):
        selection = self.table.currentIndex()
        code = self._model.rows[selection.row()]['code'] if selection.isValid() else None
        horizontal, vertical = self.table.horizontalScrollBar(), self.table.verticalScrollBar()
        x, y = horizontal.value(), vertical.value()
        columns = self._get_columns()
        self._model.replace_rows(rows, columns, getattr(cct, 'vis_column_map', {}) or {})
        header = self.table.horizontalHeader()
        sort_column = next(i for i, (_, key) in enumerate(columns) if key == self._model._sort_key)
        if (header.sortIndicatorSection(), header.sortIndicatorOrder()) != (sort_column, self._model._sort_order):
            header.setSortIndicator(sort_column, self._model._sort_order)
        if code is not None and not self.table.currentIndex().isValid():
            row = next((i for i, item in enumerate(self._model.rows) if item['code'] == code), None)
            if row is not None:
                index = self._model.index(row, min(selection.column(), len(columns) - 1))
                self.table.selectionModel().setCurrentIndex(
                    index, QItemSelectionModel.SelectionFlag.ClearAndSelect | QItemSelectionModel.SelectionFlag.Rows,
                )
        horizontal.setValue(x)
        vertical.setValue(y)

    @staticmethod
    def _get_columns():
        columns = [('代码', 'code'), ('名称', 'name'), ('涨幅%', 'pct'), ('现价', 'price'),
                   ('开盘', 'open'), ('最低', 'low'), ('最高', 'high'), ('昨收', 'last_close'),
                   ('来源', 'source'), ('自选板块', 'watchlist'), ('交易日', 'trade_date'), ('行情状态', 'freshness')]
        configured = getattr(cct, 'ats_col', []) or getattr(cct.CFG, 'ats_col', []) or []
        column_map = getattr(cct, 'vis_column_map', {}) or {}
        used = {key for _, key in columns}
        for key in configured:
            key = str(key).strip()
            if key and key not in used:
                columns.append((column_map.get(key, key), key))
                used.add(key)
        return columns

    def _link(self, index):
        if index.isValid():
            from ats.ui.base_table import send_to_linkage
            send_to_linkage(self._model.rows[index.row()]['code'], parent_widget=self)

    def moveEvent(self, event):
        super().moveEvent(event)
        if os.name != 'nt' and self.isVisible() and not self.is_hidden_state:
            self.snap_timer.start(300)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        if self.anchor_edge and not (self.is_hidden_state or self.isMaximized() or self.isFullScreen()
                                    or getattr(self, '_in_snap_action', False)):
            self.normal_geometry = self.geometry()

    def show_normal_position(self):
        self._magnetic_dock.show_normal_position(from_group_toggle=False)

    def nativeEvent(self, event_type, message):
        if os.name == 'nt':
            try:
                import ctypes
                from ctypes import wintypes
                msg = wintypes.MSG.from_address(int(message))
                if self._activate_message and msg.message == self._activate_message and self.is_hidden_state:
                    QTimer.singleShot(0, self.show_normal_position)
                    return True, 0
                if msg.message == 0x0231:  # WM_ENTERSIZEMOVE
                    self._native_moving = False
                    self.snap_timer.stop()
                elif msg.message == 0x0216:  # WM_MOVING
                    self._native_moving = True
                elif msg.message == 0x0232 and self._native_moving:  # WM_EXITSIZEMOVE
                    self._native_moving = False
                    self.snap_timer.start(300)
            except (AttributeError, TypeError, ValueError, OSError):
                logger.exception('处理自选监控窗口消息失败')
        return False, 0

    def keyPressEvent(self, event):
        if event.key() == Qt.Key.Key_R and event.modifiers() & Qt.KeyboardModifier.AltModifier:
            event.ignore()
            return
        if self._magnetic_dock.handle_key_press(event):
            return
        super().keyPressEvent(event)

    def showEvent(self, event):
        super().showEvent(event)
        self._closed = False
        self._show_strategy_group(self._strategy_source)
        if self.anchor_edge or self.is_hidden_state:
            self.hover_timer.start()
        self._update_polling()
        self.refresh()

    def hideEvent(self, event):
        super().hideEvent(event)
        self.timer.stop()
        self.day_timer.stop()
        self.edit_timer.stop()
        self._finish_strategy_edit()
        self.snap_timer.stop()
        self._generation += 1
        self._pending_refresh = False

    def closeEvent(self, event):
        self._closed = True
        self._generation += 1
        self.timer.stop()
        self.day_timer.stop()
        self.edit_timer.stop()
        self._finish_strategy_edit()
        self.snap_timer.stop()
        self.hover_timer.stop()
        rect = self.normalGeometry() if self.isMaximized() or self.isMinimized() else self.geometry()
        if self.anchor_edge and self.normal_geometry is not None and self.is_hidden_state:
            rect = self.normal_geometry
        self._save_config({_WINDOW_KEY: {
            'x': rect.x(), 'y': rect.y(), 'width': rect.width(), 'height': rect.height(),
            'compact_geometry': True,
        }}, config_path=self._geometry_config)
        self._magnetic_dock.on_window_closed()
        super().closeEvent(event)
