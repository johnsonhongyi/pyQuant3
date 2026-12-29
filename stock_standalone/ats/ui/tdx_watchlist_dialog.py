"""ATS 通达信自选股监控窗口。"""
import logging
import os
import re
import tempfile
import threading
import time
from dataclasses import dataclass, field, replace
from datetime import date, datetime
from math import isfinite
from numbers import Real

from pandas import isna
from pandas.api.types import is_scalar
from PyQt6.QtCore import (QAbstractTableModel, QEvent, QItemSelectionModel, QModelIndex,
                          QObject, QRect, QSignalBlocker, QSize, QTimer, Qt, pyqtSignal)
from PyQt6.QtGui import QColor, QGuiApplication, QKeySequence, QShortcut
from PyQt6.QtWidgets import (QAbstractItemView, QApplication, QCheckBox, QComboBox, QDialog,
                             QDialogButtonBox, QFileDialog, QFrame, QHBoxLayout, QLabel, QLayout, QLineEdit, QMessageBox,
                             QMenu, QPlainTextEdit, QPushButton, QSizePolicy, QStackedWidget, QStatusBar, QTabBar, QTabWidget,
                             QTableView, QToolButton, QVBoxLayout, QWidget)

from JohnsonUtil import commonTips as cct
from ats.tdx_delisted_source import request_delisted_refresh
from ats.tdx_watchlist_repair import repair_block_file, verified_delisted_candidates
from ats.tdx_watchlist_monitor import (DEFAULT_EXPRESSION, FUND_INDEX_EXPRESSION, FUND_INDEX_TIMELINE_SOURCE, VELOCITY_MODES,
                                       StrategyEvaluation, WatchlistAnalytics,
                                       diagnose_watchlist_row, evaluate_watchlist,
                                       fill_fund_index_daily, fill_fund_index_timelines, fill_reference_daily,
                                       fund_index_names, fund_index_tdx_roots,
                                       live_watchlist, merge_reference_quotes, merge_tdx_quote_snapshots, read_watchlist,
                                       quote_session, reference_is_current, reference_watchlist, watchlist_quote_is_fresh)
from ats.ui.styles import (COLOR_DOWN, COLOR_STABLE, COLOR_UP, DARK_THEME_QSS,
                           ColorPreservingItemDelegate, apply_dark_tooltip_palette,
                           bind_top_shortcut, dispatch_ats_external_linkage, load_config_snapshot, save_config_nodes_async,
                           set_seamless_stay_on_top, setup_header_persistence)
from tk_gui_modules.gui_config import WINDOW_CONFIG_FILE
from tk_gui_modules.magnetic_dock import bind_qt_magnetic_dock
from tk_gui_modules.window_mixin import WindowMixin
from system_linkage_quotes import (LINKAGE_QUOTE_MAX_AGE_SECONDS, frame_quote_row,
                                   normalize_trade_date, quote_row_status, quote_row_time)


logger = logging.getLogger(__name__)
_WINDOW_KEY = 'tdx_watchlist_dialog'
_DEFAULT_WIDTH, _DEFAULT_HEIGHT = 840, 480
_IPC_SYNC_TIMEOUT = 15
_IPC_RECOVERY_INTERVAL = 60
_SELECT_FILE_MESSAGE = '请添加或勾选自选板块（.blk）'
_LOCAL_STRATEGIES = 'watchlist'
_SECTOR_FIELDS = ('sector', 'industry', 'category', 'concept')
_SECTOR_SEPARATOR = re.compile(r'[;；,，、+|]')
_MISSING_CELL = object()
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
QTabBar#watchlistInstruments::tab {
    background: #222228;
    border: 1px solid #3b3b46;
    border-radius: 3px;
    padding: 3px 7px;
    margin: 0px 2px 0px 0px;
    color: #adb3c1;
}
QTabBar#watchlistInstruments::tab:selected {
    color: #00e6a6;
    border-color: #00ae7d;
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
QMenu#watchlistStockMenu {
    background: #1a1a1f;
    color: #e2e2e5;
    border: 1px solid #30363d;
    padding: 4px;
}
QMenu#watchlistStockMenu::item { padding: 5px 20px; border-radius: 4px; }
QMenu#watchlistStockMenu::item:selected { background: #1f6feb; color: #ffffff; }
QMenu#watchlistStockMenu::separator { height: 1px; background: #30363d; margin: 4px 6px; }
"""


class _WatchlistModel(QAbstractTableModel):
    def __init__(self, parent):
        super().__init__(parent)
        self.rows = []
        self.columns = []
        self._aliases = []
        self._rendered = {}
        self.pinned_codes = set()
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
        col_key = self.columns[column][1]
        if col_key == 'code' and row.get('display_code'):
            return row['display_code']
        return next((row[key] for key in self._aliases[column] if key in row), None)

    def _row_rendered(self, row):
        result = []
        for column, (_, key) in enumerate(self.columns):
            if key == 'code' and row.get('display_code'):
                value = row['display_code']
            else:
                value = row.get(key, _MISSING_CELL)
                if value is _MISSING_CELL:
                    value = None
                    for alias in self._aliases[column][1:]:
                        if alias in row:
                            value = row[alias]
                            break
            if key == 'source':
                value = row.get('source_display', value or '')
            elif key == 'tdx_velocity_pct' and value is None:
                value = ('待基准' if row.get('source') == 'TDX' and self.parent().velocity_mode.currentData() else '')
            if value is None:
                value = ''
            elif type(value) in (int, float):
                value = value if isfinite(value) else ''
            elif isinstance(value, Real):
                value = value if isfinite(value) else ''
            elif isinstance(value, str):
                pass
            elif is_scalar(value):
                try:
                    value = '' if bool(isna(value)) else str(value)
                except (TypeError, ValueError):
                    value = str(value)
            else:
                value = str(value)
            if key == 'name':
                value = value, row['code'] in self.pinned_codes
            elif key == 'amount':
                value = value, bool(row.get('display_code'))
            result.append(value)
        return tuple(result)

    def data(self, index, role=Qt.ItemDataRole.DisplayRole):
        if not index.isValid() or role not in (Qt.ItemDataRole.DisplayRole,
                                                Qt.ItemDataRole.ToolTipRole,
                                                Qt.ItemDataRole.TextAlignmentRole,
                                                Qt.ItemDataRole.ForegroundRole):
            return None
        column = index.column()
        if role == Qt.ItemDataRole.ForegroundRole:
            if self.columns[column][1].lower() not in ('pct', 'tdx_velocity_pct', 'dff', 'dff2', 'dff3'):
                return None
            value = self._value(self.rows[index.row()], column)
            if isinstance(value, Real) and isfinite(value):
                return QColor(COLOR_UP if value > 0 else COLOR_DOWN if value < 0 else COLOR_STABLE)
            return None
        value = self._value(self.rows[index.row()], column)
        if self.columns[column][1] == 'tdx_velocity_pct' and value is None:
            if self.rows[index.row()].get('source') == 'TDX' and self.parent().velocity_mode.currentData():
                return '待基准' if role in (Qt.ItemDataRole.DisplayRole, Qt.ItemDataRole.ToolTipRole) else None
        if self.columns[column][1] == 'source':
            source_display = self.rows[index.row()].get('source_display', value or '')
            if role in (Qt.ItemDataRole.DisplayRole, Qt.ItemDataRole.ToolTipRole):
                return source_display
        if role == Qt.ItemDataRole.TextAlignmentRole:
            return Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter if isinstance(value, Real) else None
        if value is None:
            return ''
        if isinstance(value, Real):
            if self.columns[column][1] == 'amount' and self.rows[index.row()].get('display_code'):
                return f'{value / 1e8:,.2f}' if isfinite(value) else ''
            quote_price = self.columns[column][1] in ('price', 'open', 'low', 'high', 'last_close')
            precision = 3 if quote_price and self.rows[index.row()].get('display_code') else 2
            return str(round(value, precision)) if isfinite(value) else ''
        if role == Qt.ItemDataRole.DisplayRole and self.columns[column][1] == 'tdx_sprint_stage':
            text_val = str(value)
            try:
                from ats.alert_notifier import AlertAckManager
                st_ack = AlertAckManager.get_instance().get_status(self.rows[index.row()].get('code', ''))
                lbl_ack = st_ack.get('label', '')
                if lbl_ack:
                    return f'{text_val} [{lbl_ack}]' if text_val else lbl_ack
            except Exception:
                pass
            return text_val
        if (role == Qt.ItemDataRole.DisplayRole and self.columns[column][1] == 'name'
                and self.rows[index.row()]['code'] in self.pinned_codes):
            return f'⭐ {value}'
        return str(value)

    def _sorted_rows(self, rows):
        column = next((i for i, (_, key) in enumerate(self.columns) if key == self._sort_key), 2)
        available, missing = [], []
        for row in rows:
            value = self._value(row, column)
            if isinstance(value, Real):
                if isfinite(value):
                    available.append(((0, value), row))
                else:
                    missing.append(row)
                continue
            if value is None:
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
        ordered = [row for _, row in available] + missing
        if self.pinned_codes:
            ordered.sort(key=lambda row: row['code'] not in self.pinned_codes)
        return ordered

    def sort(self, column, order=Qt.SortOrder.AscendingOrder):
        if not 0 <= column < len(self.columns):
            return
        self._sort_key, self._sort_order = self.columns[column][1], order
        if not self.rows:
            return
        rows = self._sorted_rows(self.rows)
        positions = {row['code']: i for i, row in enumerate(rows)}
        self._reorder_rows(rows, positions)

    def _reorder_rows(self, rows, positions):
        self.layoutAboutToBeChanged.emit()
        previous = self.persistentIndexList()
        current = [self.index(positions[self.rows[index.row()]['code']], index.column()) for index in previous]
        self.rows = rows
        self.changePersistentIndexList(previous, current)
        self.layoutChanged.emit()

    def replace_rows(self, rows, columns, column_map):
        previous_rendered = self._rendered
        labels_changed = columns != self.columns
        columns_changed = [key for _, key in columns] != [key for _, key in self.columns]
        if columns_changed:
            self.beginResetModel()
            self.columns = columns
            if not any(key == self._sort_key for _, key in columns):
                self._sort_key, self._sort_order = 'pct', Qt.SortOrder.DescendingOrder
        elif labels_changed:
            self.columns = columns
            self.headerDataChanged.emit(Qt.Orientation.Horizontal, 0, len(columns) - 1)
        self._aliases = [(key, key.lower(), key.upper(), column_map.get(key, column_map.get(key.lower(), key)))
                         for _, key in columns]
        rows = self._sorted_rows(rows)
        if columns_changed:
            self.rows = rows
            self._rendered = {row['code']: self._row_rendered(row) for row in rows}
            self.endResetModel()
            return
        positions = {row['code']: i for i, row in enumerate(rows)}
        index = len(self.rows) - 1
        while index >= 0:
            if self.rows[index]['code'] in positions:
                index -= 1
                continue
            last = index
            while index >= 0 and self.rows[index]['code'] not in positions:
                index -= 1
            first = index + 1
            self.beginRemoveRows(QModelIndex(), first, last)
            del self.rows[first:last + 1]
            self.endRemoveRows()
        existing = {row['code'] for row in self.rows}
        retained = [row for row in rows if row['code'] in existing]
        retained_positions = {row['code']: i for i, row in enumerate(retained)}
        if any(retained_positions[row['code']] != i for i, row in enumerate(self.rows)):
            self._reorder_rows(retained, retained_positions)
        else:
            self.rows = retained
        index = 0
        while index < len(rows):
            if rows[index]['code'] in existing:
                index += 1
                continue
            first = index
            while index < len(rows) and rows[index]['code'] not in existing:
                index += 1
            self.beginInsertRows(QModelIndex(), first, index - 1)
            self.rows[first:first] = rows[first:index]
            self.endInsertRows()
        changes = [[] for _ in columns]
        self._rendered = {}
        for index, row in enumerate(rows):
            rendered = self._row_rendered(row)
            self._rendered[row['code']] = rendered
            previous = previous_rendered.get(row['code'])
            if previous is not None:
                for column, (before, after) in enumerate(zip(previous, rendered)):
                    if before != after:
                        changes[column].append(index)
        for column, indexes in enumerate(changes):
            if not indexes:
                continue
            first = last = indexes[0]
            for index in indexes[1:]:
                if index != last + 1:
                    self.dataChanged.emit(self.index(first, column), self.index(last, column))
                    first = index
                last = index
            self.dataChanged.emit(self.index(first, column), self.index(last, column))

    def clear(self):
        if self.rows:
            self.beginResetModel()
            self.rows = []
            self._rendered = {}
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


class _WatchlistTable(QTableView):
    row_navigated = pyqtSignal(QModelIndex)

    def keyPressEvent(self, event):
        previous = self.currentIndex()
        super().keyPressEvent(event)
        current = self.currentIndex()
        if event.key() in (Qt.Key.Key_Up, Qt.Key.Key_Down, Qt.Key.Key_PageUp, Qt.Key.Key_PageDown,
                           Qt.Key.Key_Home, Qt.Key.Key_End) and current.row() != previous.row():
            self.row_navigated.emit(current)


class _WatchlistDiagnosticDialog(QDialog):
    def __init__(self, parent, row, header, reports, *, pending=False):
        super().__init__(parent)
        from stock_logic_utils import format_check_result

        self.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        self.code = row['code']
        self.setWindowTitle(f"自选股策略诊断 - {row['code']} {row.get('name') or ''}".rstrip())
        self.resize(680, 460)
        self.report_data = reports
        layout = QVBoxLayout(self)
        tabs = QTabWidget()
        layout.addWidget(tabs, 1)
        summary = header if pending else header + '\n\n' + format_check_result(reports)
        self.summary_text = QPlainTextEdit(summary)
        self.summary_text.setReadOnly(True)
        tabs.addTab(self.summary_text, '诊断结果')

        fields_panel = QWidget()
        fields_layout = QVBoxLayout(fields_panel)
        field_search = QLineEdit()
        field_search.setPlaceholderText('搜索字段或数值')
        self._search_input = field_search
        self._last_filter = ''
        fields_layout.addWidget(field_search)
        self.fields_text = QPlainTextEdit()
        self.fields_text.setReadOnly(True)
        fields_layout.addWidget(self.fields_text, 1)
        self._field_lines = [f'{key} = {value}' for key, value in sorted(row.items())]
        self._filter_fields('')
        field_search.textChanged.connect(self._filter_fields)
        tabs.addTab(fields_panel, '行情字段')

        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Close)
        buttons.rejected.connect(self.close)
        layout.addWidget(buttons)

    def update_content(self, row, header, reports, *, pending=False):
        """🛡️ 数据刷新时就地更新诊断内容，保留用户查看位置，绝不重新关窗或夺取焦点"""
        from stock_logic_utils import format_check_result

        self.code = row['code']
        self.report_data = reports
        self.setWindowTitle(f"自选股策略诊断 - {row['code']} {row.get('name') or ''}".rstrip())
        summary = header if pending else header + '\n\n' + format_check_result(reports)
        if self.summary_text.toPlainText() != summary:
            sb = self.summary_text.verticalScrollBar()
            val = sb.value()
            self.summary_text.setPlainText(summary)
            sb.setValue(val)
        self._field_lines = [f'{key} = {value}' for key, value in sorted(row.items())]
        self._filter_fields(self._last_filter)

    def _filter_fields(self, text):
        self._last_filter = text
        query = text.strip().casefold()
        self.fields_text.setPlainText('\n'.join(line for line in self._field_lines if query in line.casefold()))


class _Result(QObject):
    preview = pyqtSignal(object)
    finished = pyqtSignal(object)
    linkage_finished = pyqtSignal(str, bool)
    block_saved = pyqtSignal(str, int, str)
    block_updated = pyqtSignal(object)
    delisted_updated = pyqtSignal(int, object)
    diagnostic_ready = pyqtSignal(object)
    ack_state_changed = pyqtSignal(str, object)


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
    block_members: dict = field(default_factory=dict)
    expression: str = ''
    evaluation: StrategyEvaluation = field(default_factory=StrategyEvaluation)
    use_tdx: bool = True
    job: object = None
    frame: object = None
    frame_received_at: float = 0.0
    blocks: dict = field(default_factory=dict)
    session: int = 0
    full_refresh: bool = False
    nonstocks: bool = False
    block_labels: dict = field(default_factory=dict)
    tdx_quotes: tuple = ()
    tdx_unconfirmed: frozenset = frozenset()
    repair_notes: tuple = ()


class TdxWatchlistDialog(QWidget, WindowMixin):
    window_state_changed = pyqtSignal()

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
        self._refresh_jobs = {}
        self._pending_refresh = False
        self._pending_ipc_only = False
        self._full_refresh_pending = False
        self._monitor_session = None
        self._ipc_full_deadline = 0.0
        self._ipc_full_requested_at = 0.0
        self._next_ipc_recovery_at = 0.0
        self._latest_ipc_full = None
        self._latest_ipc_frame = None
        self._ipc_stock_cache = {}
        self._ipc_cached_frame = None
        self._ipc_cached_codes = set()
        self._ipc_sync_status = ''
        self._closed = False
        self._restoring_from_dock = False
        self._preview_generation = None
        self._last_result = None
        self._diagnostic_request = 0
        self._analytics = WatchlistAnalytics()
        self._pending_options = {}
        self._block_members = {}
        self._block_labels = {}
        self._unfiltered_rows = []
        self._unfiltered_nonstocks = False
        self._sector_filter = None
        self._pending_linkage = None
        self._pipe_busy = False
        self._saving_block = False
        self._editing_block = False
        self._nonstocks = False
        self._native_moving = False
        self._activate_message = 0
        if os.name == 'nt':
            import ctypes
            self._activate_message = ctypes.windll.user32.RegisterWindowMessageW('PyQuant.TdxWatchlist.Activate.v1')
        self._persisted_window_name = _WINDOW_KEY
        config = load_config_snapshot()
        self._strategy_config = dict(config)
        self.stays_on_top = config.get('tdx_watchlist_stays_on_top') is True
        self._applied_on_top = False
        saved_window = config.get('tdx_watchlist_window_state')
        if not isinstance(saved_window, dict):
            geometry_path = self._get_config_file_path(WINDOW_CONFIG_FILE, self._get_dpi_scale_factor())
            geometry_config = config if geometry_path == WINDOW_CONFIG_FILE else load_config_snapshot(geometry_path)
            saved_window = geometry_config.get(_WINDOW_KEY)
        self._result = _Result(self)
        self._result.preview.connect(self._on_preview)
        self._result.finished.connect(self._on_result)
        self._result.linkage_finished.connect(self._on_pipe_linkage_finished)
        self._result.block_saved.connect(self._on_block_saved)
        self._result.block_updated.connect(self._on_block_updated)
        self._result.delisted_updated.connect(self._on_delisted_updated)
        self._result.diagnostic_ready.connect(self._show_diagnostic)
        self._result.ack_state_changed.connect(self._on_ack_state_changed)
        self._ack_listener = lambda evt, rec: self._emit_ack_state_signal(evt, rec)
        try:
            from ats.alert_notifier import AlertAckManager
            AlertAckManager.get_instance().add_listener(self._ack_listener)
        except Exception:
            pass
        self._magnetic_dock = bind_qt_magnetic_dock(self, title='TDX自选监控')
        self.snap_timer = QTimer(self)
        self.snap_timer.setSingleShot(True)
        self.snap_timer.timeout.connect(self._magnetic_dock.detect_and_snap)
        self.hover_timer = QTimer(self)
        self.hover_timer.setInterval(100)
        self.hover_timer.timeout.connect(self._magnetic_dock.check_hover)

        layout = QVBoxLayout(self)
        layout.setSizeConstraint(QLayout.SizeConstraint.SetNoConstraint)
        layout.setContentsMargins(6, 6, 6, 3)
        layout.setSpacing(4)
        toolbar = QFrame()
        toolbar.setObjectName('watchlistToolbar')
        controls = QVBoxLayout(toolbar)
        controls.setSizeConstraint(QLayout.SizeConstraint.SetNoConstraint)
        controls.setContentsMargins(6, 4, 6, 4)
        controls.setSpacing(3)
        layout.addWidget(toolbar)
        bar = QHBoxLayout()
        bar.setSpacing(4)
        self.instrument_tabs = QTabBar()
        self.instrument_tabs.setObjectName('watchlistInstruments')
        self.instrument_tabs.setExpanding(False)
        self.instrument_tabs.setDrawBase(False)
        self.instrument_tabs.addTab('股票')
        self.instrument_tabs.addTab('ETF / 指数')
        bar.addWidget(self.instrument_tabs)
        bar.addSpacing(4)
        bar.addWidget(QLabel('自选板块'))
        self.blocks_button = QToolButton()
        self.blocks_button.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self.blocks_button.setPopupMode(QToolButton.ToolButtonPopupMode.InstantPopup)
        self.blocks_button.setToolTip('点击勾选或取消多个板块')
        self.blocks_menu = _BlockMenu(self.blocks_button)
        self.blocks_menu.setToolTipsVisible(True)
        self.blocks_button.setMenu(self.blocks_menu)
        self._block_actions = {}
        self._last_block_dir = config.get('tdx_watchlist_last_block_dir')
        paths = config.get('tdx_watchlist_paths')
        selected_paths = config.get('tdx_watchlist_selected_paths')
        if not isinstance(selected_paths, list):
            legacy = config.get('tdx_watchlist_selected_path')
            selected_paths = paths if legacy == '' and isinstance(paths, list) else [legacy]
        if isinstance(paths, list):
            selected_set = {p for p in selected_paths if isinstance(p, str)}
            for path in paths:
                if isinstance(path, str) and path:
                    resolved = self._remap_migrated_block_path(path)
                    checked = (path in selected_set) or (resolved in selected_set)
                    self._append_path(resolved, checked=checked)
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
        self.interval.setToolTip('自动使用默认行情周期。实盘 TDX 最长 60 秒刷新一次，60 秒涨速模式最长 30 秒。')
        for sec in (5, 10, 15, 30, 45, 60, 120, 180, 300):
            self.interval.addItem(f'{sec}秒', sec)
        selected = config.get('tdx_watchlist_interval', 0)
        try:
            selected = int(selected or 0)
        except (TypeError, ValueError, OverflowError):
            selected = 0
        self.interval.setCurrentIndex(max(0, self.interval.findData(selected)))
        bar.addWidget(self.interval)
        self.tdx_quotes_enabled = QCheckBox('TDX实时')
        self.tdx_quotes_enabled.setToolTip('启用 ATS 通达信 API 获取行情。关闭后仅跟随 ATS 的 IPC 行情自动更新。')
        self.tdx_quotes_enabled.setChecked(config.get('tdx_watchlist_tdx_quotes_enabled', True) is not False)
        bar.addWidget(self.tdx_quotes_enabled)
        self.velocity_mode = QComboBox()
        for mode, label in VELOCITY_MODES.items():
            self.velocity_mode.addItem(label, mode)
        selected_mode = config.get('tdx_watchlist_velocity_mode', 'day_open')
        self.velocity_mode.setCurrentIndex(max(0, self.velocity_mode.findData(selected_mode)))
        self.velocity_mode.setToolTip('TDX 涨速周期。15/30/60 分钟按交易分段，60 秒使用同一交易时段的实际报价。')
        bar.addWidget(QLabel('涨速'))
        bar.addWidget(self.velocity_mode)
        self.exit_voice_enabled = QCheckBox('🔊播报')
        self.exit_voice_enabled.setToolTip(
            '开启后对已勾选自选板块（如 099/090）实时播报次日不及预期出局、破昨低止损及放量破3V信号（默认开启并持久化）。'
        )
        self.exit_voice_enabled.setChecked(config.get('tdx_watchlist_exit_voice_enabled', True) is not False)
        bar.addWidget(self.exit_voice_enabled)
        self._watchlist_broadcast_fired = set()
        self._watchlist_broadcast_retry_at = {}
        self._watchlist_broadcast_day = ''
        self.chk_on_top = QCheckBox('置顶 (T)')
        self.chk_on_top.setChecked(self.stays_on_top)
        self.chk_on_top.toggled.connect(self._top_changed)
        bar.addWidget(self.chk_on_top)
        bind_top_shortcut(self)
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
        self.strategy.setToolTip('策略使用表格同一份行情。留空使用默认策略。推荐赛马突破: tdx_break_cnt >= 3 and price > tdx_vwap and not tdx_3v_resist（亦可用 tdx_main_wave == True / tdx_velocity_pct > 1）。')
        filters.addWidget(self.strategy, 1)
        self.filter_enabled = QCheckBox('仅符合')
        self.filter_enabled.setChecked(config.get('tdx_watchlist_filter_enabled', True) is not False)
        self.filter_enabled.setToolTip('开启仅显示策略命中股，关闭立即查看选中板块的全部自选股')
        filters.addWidget(self.filter_enabled)
        save = QPushButton('保存')
        self.delete_strategy_button = QPushButton('删除')
        self.delete_strategy_button.setToolTip('删除自选监控专用策略')
        self.refresh_button = QPushButton('全量刷新')
        self.refresh_button.setObjectName('watchlistRefresh')
        self.refresh_button.setToolTip('重读选中板块并请求 IPC 全量；开启 TDX 时同时重取全部自选报价。')
        self.save_block_button = QPushButton('另存为板块…')
        self.save_block_button.setToolTip('按表格当前显示顺序导出股票，手动选择通达信 .blk 文件。')
        self.save_block_button.setEnabled(False)
        self.save_block_button.clicked.connect(self._save_block_as)
        save.clicked.connect(self._save_strategy)
        self.delete_strategy_button.clicked.connect(self._delete_strategy)
        self.refresh_button.clicked.connect(self._refresh_all)
        for button in (save, self.delete_strategy_button, self.save_block_button, self.refresh_button):
            filters.addWidget(button)
        self._load_strategies(config)
        self._applied_expression = self.strategy.currentText().strip() or DEFAULT_EXPRESSION
        controls.addLayout(filters)
        self.table = self._build_table(nonstocks=False)
        self._model = self.table.model()
        pinned = config.get('tdx_watchlist_pinned_codes')
        if isinstance(pinned, list):
            self._model.pinned_codes = {code for code in pinned if isinstance(code, str)}
        self._sbc_shortcut = QShortcut(QKeySequence(Qt.Key.Key_R), self.table)
        self._sbc_shortcut.setContext(Qt.ShortcutContext.WidgetWithChildrenShortcut)
        self._sbc_shortcut.activated.connect(self._open_current_sbc)
        self._quote_pages = QStackedWidget()
        self._quote_pages.addWidget(self.table)
        self._quote_pages.addWidget(self._build_table(nonstocks=True))
        layout.addWidget(self._quote_pages, 1)
        self.status = QStatusBar()
        self.diagnostic_code = QLineEdit()
        self.diagnostic_code.setPlaceholderText('诊断代码')
        self.diagnostic_code.setFixedWidth(78)
        self.diagnostic_code.returnPressed.connect(self._diagnose_from_input)
        self.status.addPermanentWidget(self.diagnostic_code)
        diagnostic_button = QPushButton('诊断')
        diagnostic_button.setToolTip('输入代码或选中一行后诊断当前策略')
        diagnostic_button.clicked.connect(self._diagnose_from_input)
        self.status.addPermanentWidget(diagnostic_button)
        self.clear_sector_button = QPushButton('清除板块筛选')
        self.clear_sector_button.clicked.connect(self._clear_sector_filter)
        self.status.addPermanentWidget(self.clear_sector_button)
        self.clear_sector_button.hide()
        layout.addWidget(self.status)
        self._set_status(_SELECT_FILE_MESSAGE)
        self.timer = QTimer(self)
        self.timer.timeout.connect(self._poll)
        self.ipc_refresh_timer = QTimer(self)
        self.ipc_refresh_timer.setSingleShot(True)
        self.ipc_refresh_timer.setInterval(50)
        self.ipc_refresh_timer.timeout.connect(lambda: self.refresh(ipc_only=True))
        self._open_timer = QTimer(self)
        self._open_timer.setSingleShot(True)
        self._open_timer.timeout.connect(self._finish_open)
        self.linkage_timer = QTimer(self)
        self.linkage_timer.setSingleShot(True)
        self.linkage_timer.setInterval(160)
        self.linkage_timer.timeout.connect(self._dispatch_linkage)
        self.edit_timer = QTimer(self)
        self.edit_timer.setSingleShot(True)
        self.edit_timer.setInterval(6000)
        self.edit_timer.setTimerType(Qt.TimerType.CoarseTimer)
        self.edit_timer.timeout.connect(self._apply_strategy_draft)
        self.day_timer = QTimer(self)
        self.day_timer.setInterval(1000)
        self.day_timer.timeout.connect(self._check_market)
        self.config_retry_timer = QTimer(self)
        self.config_retry_timer.setInterval(1000)
        self.config_retry_timer.timeout.connect(self._save_options)
        self.strategy_group.currentIndexChanged.connect(self._strategy_group_changed)
        self.strategy.currentTextChanged.connect(self._strategy_changed)
        self.strategy.activated.connect(self._save_strategy)
        self.strategy.lineEdit().returnPressed.connect(self._save_strategy)
        self.filter_enabled.toggled.connect(self._filter_toggled)
        self.tdx_quotes_enabled.toggled.connect(self._tdx_quotes_toggled)
        self.velocity_mode.currentIndexChanged.connect(self._velocity_changed)
        self.exit_voice_enabled.toggled.connect(self._exit_voice_toggled)
        self.interval.currentIndexChanged.connect(self._interval_changed)
        self.instrument_tabs.currentChanged.connect(self._instrument_tab_changed)
        self.sync_ats_style()
        self._update_interval()
        self._update_polling()
        self.setGeometry(self._restored_window_rect(saved_window))

    def _build_table(self, *, nonstocks):
        table = _WatchlistTable()
        table.setObjectName('watchlistQuotes')
        table.setItemDelegate(ColorPreservingItemDelegate(table))
        table.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)
        table.setAlternatingRowColors(True)
        table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        table.setHorizontalScrollMode(QAbstractItemView.ScrollMode.ScrollPerPixel)
        table.setVerticalScrollMode(QAbstractItemView.ScrollMode.ScrollPerPixel)
        table.setWordWrap(False)
        table.verticalHeader().hide()
        header = table.horizontalHeader()
        header.setDefaultAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)
        header.setDefaultSectionSize(76)
        model = _WatchlistModel(self)
        model.replace_rows([], self._get_columns(nonstocks=nonstocks), {})
        model.modelReset.connect(self._update_save_block_button)
        model.rowsInserted.connect(lambda *args: self._update_save_block_button())
        model.rowsRemoved.connect(lambda *args: self._update_save_block_button())
        table.setModel(model)
        table.sortByColumn(2, Qt.SortOrder.DescendingOrder)
        table.setSortingEnabled(True)
        table.clicked.connect(self._queue_linkage)
        table.row_navigated.connect(self._queue_linkage)
        table.doubleClicked.connect(self._open_row)
        table.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        table.customContextMenuRequested.connect(self._show_stock_menu)
        config_key = 'tdx_watchlist_fund_index_table' if nonstocks else 'tdx_watchlist_table'
        setup_header_persistence(table, config_key,
                                 default_widths=[68, 96, 66, 65, 65, 65, 65, 65, 76, 116, 92, 76],
                                 save_on_change=False)
        return table

    def minimumSizeHint(self):
        hint = super().minimumSizeHint()
        return QSize(min(hint.width(), 500), min(hint.height(), 288))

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

    def _restored_window_rect(self, saved, rect=None):
        if rect is None:
            rect = QRect()
            try:
                if isinstance(saved, dict):
                    rect = QRect(*(int(saved[key]) for key in ('x', 'y', 'width', 'height')))
            except (KeyError, TypeError, ValueError, OverflowError):
                pass
        legacy = isinstance(saved, dict) and not saved.get('compact_geometry')
        return self.fit_restore_geometry(rect, legacy=legacy)

    def is_open_for_restore(self):
        return not self._closed and (self.isVisible() or self.is_hidden_state)

    def _is_docked_background(self) -> bool:
        return not self._closed and not self.isVisible() and bool(self.is_hidden_state)

    def _is_active_or_docked(self) -> bool:
        return not self._closed and not self.isMinimized() and (
            self.isVisible() or bool(self.is_hidden_state)
        )

    @staticmethod
    def _docked_poll_interval_ms() -> int:
        try:
            sec = float(getattr(cct, 'duration_sleep_time', getattr(getattr(cct, 'CFG', None), 'duration_sleep_time', 45)))
        except Exception:
            sec = 45.0
        return max(15000, int(round(max(15.0, sec) * 1000.0)))

    def _finish_docked_startup(self):
        if not self._is_docked_background() or not self._has_selection():
            return
        self._update_polling()
        self._request_tdx_ipc_baseline()
        if not self._busy:
            self.refresh()

    def window_restore_geometry(self):
        if self.anchor_edge and self.normal_geometry is not None:
            return self.normal_geometry
        return self.normalGeometry() if self.isMaximized() or self.isMinimized() else self.geometry()

    def restore_window_state(self, saved, rect=None):
        rect = self._restored_window_rect(saved, rect)
        on_top = bool(saved.get('stays_on_top', self.stays_on_top))
        if self.isVisible() and self._applied_on_top and not on_top:
            self._apply_top(False)
        self.stays_on_top = on_top
        self._closed = False
        self._magnetic_dock.restore_snapshot_geometry(
            rect.getRect(),
            edge=saved.get('anchor_edge', self.anchor_edge),
            hidden=bool(saved.get('is_hidden_state', False)),
            maximized=bool(saved.get('is_maximized', False)),
            infer_edge='anchor_edge' not in saved,
        )
        if self.isVisible():
            self._apply_top(on_top)
        elif self.is_hidden_state:
            self._update_polling()
            QTimer.singleShot(0, self._finish_docked_startup)
        self.window_state_changed.emit()

    def _save_config(self, updates, *, config_path=None):
        accepted = save_config_nodes_async(updates, config_path=config_path)
        if not accepted:
            logger.warning('自选监控配置保存繁忙: %s', ', '.join(updates))
            self._set_status('配置保存繁忙，请重试')
        return accepted

    def _set_status(self, message):
        self._status_text = message
        if self._ipc_sync_status and not self._nonstocks:
            message += ' · ' + self._ipc_sync_status
        if self._pending_options and '设置待保存' not in message:
            message += ' · 设置待保存'
        if message != self.status.currentMessage():
            self.status.showMessage(message)
            self.status.setToolTip(message)

    @property
    def _use_tdx_quotes(self):
        return self._nonstocks or self.tdx_quotes_enabled.isChecked()

    def _instrument_tab_changed(self, index):
        if index < 0:
            return
        if self.edit_timer.isActive():
            self.edit_timer.stop()
            self._finish_strategy_edit()
        self._nonstocks = index == 1
        self._quote_pages.setCurrentIndex(index)
        self.table = self._quote_pages.currentWidget()
        self._model = self.table.model()
        self.sync_ats_style()
        with QSignalBlocker(self.tdx_quotes_enabled):
            if self._nonstocks:
                self._stock_tdx_checked = self.tdx_quotes_enabled.isChecked()
                self.tdx_quotes_enabled.setChecked(True)
            else:
                self.tdx_quotes_enabled.setChecked(self._stock_tdx_checked)
            self.tdx_quotes_enabled.setEnabled(not self._nonstocks)
        self._load_strategies(self._strategy_config)
        self._applied_expression = self.strategy.currentText().strip() or self._default_expression()
        self.strategy.lineEdit().setPlaceholderText(self._default_expression())
        self._full_refresh_pending = False
        self._sector_filter = None
        self.clear_sector_button.hide()
        self._invalidate_filter()
        self._update_save_block_button()
        self._update_interval()
        self._update_polling()
        self._request_tdx_ipc_baseline()
        self.refresh()

    def _update_interval(self):
        try:
            seconds = float(self.interval.currentData() or getattr(cct, 'duration_sleep_time', 45))
            milliseconds = int(seconds * 1000)
        except (ValueError, TypeError, OverflowError):
            milliseconds = 45000
        if self._use_tdx_quotes:
            if not self._nonstocks and self.velocity_mode.currentData() == '60s':
                milliseconds = min(milliseconds, 30000)
            elif self._monitor_session or self._session_active(datetime.now()):
                milliseconds = min(milliseconds, 60000)
        if self._is_docked_background():
            milliseconds = max(milliseconds, self._docked_poll_interval_ms())
        try:
            from power_mode_bridge import is_deep_low_power as _pmb_is_low
            if _pmb_is_low():
                milliseconds = max(milliseconds, 180000)
        except Exception:
            pass
        self.timer.setInterval(max(1000, min(milliseconds, 2_147_483_647)))

    def _interval_changed(self):
        self._update_interval()
        self._save_config({'tdx_watchlist_interval': self.interval.currentData() or 0})
        if self._busy:
            self._generation += 1
            self._pending_refresh = True
            self._pending_ipc_only = False

    def _tdx_quotes_toggled(self, checked):
        self._pending_options['tdx_watchlist_tdx_quotes_enabled'] = checked
        self._save_options()
        self._pending_refresh = False
        self._pending_ipc_only = False
        self._full_refresh_pending = False
        self._ipc_full_deadline = 0.0
        self._next_ipc_recovery_at = 0.0
        self._ipc_sync_status = ''
        self._analytics = WatchlistAnalytics()
        self._invalidate_filter()
        self._update_interval()
        self._update_polling()
        self._request_tdx_ipc_baseline()
        self.refresh()

    def _velocity_changed(self):
        self._pending_options['tdx_watchlist_velocity_mode'] = self.velocity_mode.currentData()
        self._save_options()
        self._update_interval()
        self._invalidate_filter()
        self.refresh()

    def _exit_voice_toggled(self, checked):
        self._pending_options['tdx_watchlist_exit_voice_enabled'] = bool(checked)
        self._save_options()
        try:
            from ats.fusion.tide_exhaustion_sprint import invalidate_position_blk_cache
            invalidate_position_blk_cache()
        except Exception:
            pass
        self._set_status('已开启自选出局/突破语音播报' if checked else '已关闭自选出局/突破语音播报')

    def _emit_ack_state_signal(self, evt, rec):
        if self._closed:
            return
        try:
            self._result.ack_state_changed.emit(str(evt), dict(rec or {}))
        except RuntimeError:
            pass

    def _on_ack_state_changed(self, evt, rec):
        if self._closed:
            return
        c6 = str((rec or {}).get('code') or '').zfill(6)
        nm = str((rec or {}).get('name') or c6)
        if evt == 'muted':
            self._set_status(f'🔕 已确认知晓·今日不再播报: {nm} ({c6})')
        elif evt == 'observing':
            if (rec or {}).get('auto_default'):
                self._set_status(f'👀 未操作默认继续观察(10m或恶化再提醒): {nm} ({c6})')
            else:
                self._set_status(f'👀 已设为继续观察(10m或恶化再提醒): {nm} ({c6})')
        elif evt == 'unmuted':
            self._set_status(f'🔊 已恢复今日语音播报: {nm} ({c6})')
            if self._watchlist_broadcast_day:
                self._watchlist_broadcast_fired = {
                    k for k in self._watchlist_broadcast_fired if k[1] != c6
                }
        elif evt == 'day_rolled':
            self._watchlist_broadcast_fired.clear()
            self._watchlist_broadcast_retry_at.clear()
            self._watchlist_broadcast_day = str((rec or {}).get('day') or '')
            self._set_status(f'🌅 跨日已自动清空昨日静音/观察标记并恢复播报 ({self._watchlist_broadcast_day})')
        rc = self._model.rowCount()
        col_idx = next((i for i, (_, k) in enumerate(self._model.columns) if k == 'tdx_sprint_stage'), -1)
        if rc > 0 and col_idx >= 0:
            self._model.dataChanged.emit(
                self._model.index(0, col_idx), self._model.index(rc - 1, col_idx)
            )

    def _ack_mute_stock(self, code, name=''):
        try:
            from ats.alert_notifier import AlertAckManager
            AlertAckManager.get_instance().ack_mute_today(code, name=name, source='TDX自选监控')
        except Exception:
            logger.debug('设置自选股今日静音失败', exc_info=True)

    def _ack_observe_stock(self, row):
        try:
            from ats.alert_notifier import AlertAckManager
            AlertAckManager.get_instance().set_continue_observe(
                row.get('code', ''),
                name=row.get('name', ''),
                kind=str(row.get('tdx_sprint_stage') or ''),
                source='TDX自选监控',
                price=float(row.get('price') or 0.0),
                day_pct=float(row.get('pct') or 0.0),
            )
        except Exception:
            logger.debug('设置自选股继续观察失败', exc_info=True)

    def _ack_unmute_stock(self, code, name=''):
        try:
            from ats.alert_notifier import AlertAckManager
            AlertAckManager.get_instance().unmute_today(code, name=name)
        except Exception:
            logger.debug('恢复自选股今日播报失败', exc_info=True)

    def _find_known_stock_row(self, c6):
        """按代码查找已知行（先查当前可见表，再查未过滤缓存与最近一次全量结果）。"""
        for pool in (
            getattr(self._model, 'rows', ()),
            getattr(self, '_unfiltered_rows', ()),
            getattr(getattr(self, '_last_result', None), 'rows', ()),
        ):
            if not pool:
                continue
            for item in pool:
                if not isinstance(item, dict):
                    continue
                item_code = ''.join(ch for ch in str(item.get('code') or '') if ch.isdigit())
                if item_code and item_code.zfill(6) == c6:
                    return item
        return None

    def _trigger_ats_linkage(self, code, name, *, force=True):
        """按 ATS 联动设置（cb_tdx/cb_ths/cb_vis）触发联动；无 link_stock 时回退外部联动。"""
        link = getattr(self.main_window, 'link_stock', None)
        if callable(link):
            try:
                link(code, name, force=force)
            except TypeError:
                link(code, name)
            return True
        targets = dispatch_ats_external_linkage(code, widget=self.main_window, tdx_block_code=False)
        return bool(targets)

    @staticmethod
    def _build_alert_detail_context(code, row, reason, *, hidden_by_filter=False):
        rsn_clean = str(reason or '').strip()
        if '【逻辑】:' in rsn_clean:
            rsn_clean = rsn_clean.split('【逻辑】:', 1)[1].strip()
        elif '【逻辑】：' in rsn_clean:
            rsn_clean = rsn_clean.split('【逻辑】：', 1)[1].strip()
        if not rsn_clean:
            rsn_clean = str((row or {}).get('tdx_sprint_stage') or '').strip() or '自选股实时监控预警'
        parts = []
        if isinstance(row, dict):
            wl_txt = str(row.get('watchlist') or '').strip()
            stage_txt = str(row.get('tdx_sprint_stage') or '').strip()
            if wl_txt:
                parts.append(f'板块: {wl_txt}')
            if stage_txt:
                parts.append(f'阶段: {stage_txt}')
            try:
                px = float(row.get('price') or 0.0)
            except (TypeError, ValueError):
                px = 0.0
            try:
                pct = float(row.get('pct') or 0.0)
            except (TypeError, ValueError):
                pct = 0.0
            if px > 0:
                parts.append(f'现价: {px:.2f} ({pct:+.2f}%)')
        status_txt = ' | '.join(parts) if parts else f'代码: {code} | 已按ATS联动设置同步'
        return {
            'position': 'TDX自选监控 (当前筛选隐藏)' if hidden_by_filter else 'TDX自选监控',
            'reason': rsn_clean,
            'status': status_txt,
        }

    def locate_stock_in_table(self, code, auto_popup=False, reason=''):
        raw = str(code or '').strip()
        digits = ''.join(ch for ch in raw if ch.isdigit())
        if not digits:
            return False
        c6 = digits.zfill(6)

        # 取消待发的防抖联动，避免 160ms 后被旧点击覆盖
        if hasattr(self, 'linkage_timer') and self.linkage_timer is not None:
            self.linkage_timer.stop()
        self._pending_linkage = None

        # 1. 先在当前可见表格中查找（严禁破坏用户 filter_enabled / _sector_filter）
        found_in_table = False
        matched_row = None
        for r_i, row in enumerate(self._model.rows):
            r_digits = ''.join(ch for ch in str(row.get('code') or '') if ch.isdigit())
            if r_digits and r_digits.zfill(6) == c6:
                idx = self._model.index(r_i, 0)
                self.table.selectionModel().setCurrentIndex(
                    idx, QItemSelectionModel.SelectionFlag.ClearAndSelect | QItemSelectionModel.SelectionFlag.Rows,
                )
                self.table.scrollTo(idx, QAbstractItemView.ScrollHint.PositionAtCenter)
                found_in_table = True
                matched_row = row
                break

        if matched_row is None:
            matched_row = self._find_known_stock_row(c6)

        name = str((matched_row or {}).get('name') or '').strip()
        if not name:
            get_nm = getattr(self.main_window, 'get_stock_name', None)
            if callable(get_nm):
                try:
                    nm_cand = get_nm(c6)
                    if nm_cand:
                        name = str(nm_cand).strip()
                except Exception:
                    pass
        if not name:
            name = c6

        # 2. 无论表格是否命中，始终按 ATS 联动设置强制触发联动
        self._trigger_ats_linkage(c6, name, force=True)

        # 3. 筛选未命中（或默认详情页已打开可见）时，使用默认 StockDetailDialog 展示并联动
        opened_detail = False
        if auto_popup:
            should_open_detail = not found_in_table
            if not should_open_detail:
                detail_dlg = getattr(self.main_window, '_detail_dialog', None)
                if detail_dlg is not None:
                    try:
                        from PyQt6.sip import isdeleted
                        if not isdeleted(detail_dlg) and detail_dlg.isVisible():
                            should_open_detail = True
                    except Exception:
                        pass
            if should_open_detail:
                click_fn = getattr(self.main_window, 'on_stock_clicked', None)
                if callable(click_fn):
                    ctx = self._build_alert_detail_context(
                        c6, matched_row, reason, hidden_by_filter=not found_in_table
                    )
                    try:
                        click_fn(c6, name, context_info=ctx)
                    except TypeError:
                        click_fn(c6, name)
                    opened_detail = True

        if found_in_table:
            self._set_status(f'🎯 已定位自选股 {name} ({c6}) · 已按ATS设置联动')
        elif opened_detail:
            self._set_status(f'🎯 自选股 {name} ({c6}) 被当前筛选隐藏，已按ATS设置联动并打开详情页')
        else:
            self._set_status(f'🎯 自选股 {name} ({c6}) 被当前筛选隐藏，已按ATS设置联动')
        return True

    def _emit_watchlist_voice_alerts(self, result):
        if (not self.exit_voice_enabled.isChecked()
                or result.nonstocks or not result.active or not result.rows):
            return
        broadcaster = getattr(self, '_watchlist_broadcaster', None)
        if broadcaster is None:
            if 'PYTEST_CURRENT_TEST' in os.environ:
                return
            try:
                from ats.fusion.catcher_broadcaster import CatcherBroadcaster
                broadcaster = CatcherBroadcaster.get_instance()
            except Exception:
                return
        day = str(result.day)
        now_ts = time.time()
        ack_mgr = None
        try:
            from ats.alert_notifier import AlertAckManager
            ack_mgr = AlertAckManager.get_instance()
        except Exception:
            ack_mgr = None
        if day != self._watchlist_broadcast_day:
            self._watchlist_broadcast_day = day
            self._watchlist_broadcast_fired.clear()
            self._watchlist_broadcast_retry_at.clear()
            if ack_mgr is not None:
                ack_mgr.roll_day(now_ts)
        events = []
        for row in result.rows:
            if row.get('freshness') != '实时':
                continue
            row_td = str(row.get('trade_date') or '')[:10]
            if row_td and row_td != day:
                continue
            code = str(row.get('code') or '').strip().zfill(6)
            if not code:
                continue
            stage = str(row.get('tdx_sprint_stage') or '')
            px = float(row.get('price') or 0.0)
            dp = float(row.get('pct') or 0.0)
            op = float(row.get('open') or px)
            pc = float(row.get('last_close') or 0.0)
            vw = float(row.get('tdx_vwap') or px)
            v3 = float(row.get('tdx_vwap3') or 0.0)
            v5 = float(row.get('tdx_vwap5') or 0.0)
            gap = float(row.get('tdx_pressure_gap') or 0.0)
            bc = int(row.get('tdx_break_cnt') or 0)
            sc = float(row.get('tdx_sprint_score') or 0.0)
            wl_txt = str(row.get('watchlist') or '')
            name = str(row.get('name') or code)
            is_holding = ('持仓' in wl_txt) or ('099' in wl_txt)
            kind = ''
            p_lbl, p_px, exit_rsn = '3V', v3, ''
            if stage == '🚨破昨低·止损':
                kind = 'NEXT_DAY_BREAK_EXIT'
                exit_rsn = f'破位失守均价{vw:.2f}元'
            elif stage == '⚠️不及预期·出局':
                kind = 'NEXT_DAY_WEAK_OPEN'
                exit_rsn = f'低开{op:.2f}元未收复昨收{pc:.2f}元'
            elif stage.startswith('🔥破3V') or stage == '🔥站稳3V':
                kind = 'EXHAUSTION_3V_BREAK'
                p_lbl, p_px = ('5V', v5) if v5 > px else ('3V', v3)
            elif stage in ('⚠️3V遇阻·禁追', '⚠️5V遇阻'):
                kind = 'EXHAUSTION_PRESSURE_WARN'
                p_lbl, p_px = ('5V', v5) if stage == '⚠️5V遇阻' else ('3V', v3)
            elif stage.startswith('⚡起跑') and bc >= 4 and sc >= 65.0:
                kind = 'EXHAUSTION_LAUNCH'
                p_lbl, p_px = ('3V', v3) if v3 > px else ('5V', v5)
            if not kind:
                continue
            is_risk = kind in ('NEXT_DAY_BREAK_EXIT', 'NEXT_DAY_WEAK_OPEN', 'EXHAUSTION_PRESSURE_WARN')
            em_key = (day, code, kind)
            escalation_prefix = ''
            ack_code = ''
            if ack_mgr is not None:
                ack_sup, ack_code, escalation_prefix = ack_mgr.should_suppress(
                    code, kind=kind, price=px, day_pct=dp, is_risk=is_risk, now_ts=now_ts
                )
                if ack_sup:
                    continue
                if ack_code in ('OBSERVE_ESCALATED', 'OBSERVE_EXPIRED'):
                    self._watchlist_broadcast_fired.discard(em_key)
                    self._watchlist_broadcast_retry_at.pop(em_key, None)
            if em_key in self._watchlist_broadcast_fired:
                continue
            retry_at = float(self._watchlist_broadcast_retry_at.get(em_key, 0.0) or 0.0)
            if retry_at > now_ts:
                continue
            events.append({
                'kind': kind,
                'source': 'TDX自选监控',
                'code': code,
                'name': name,
                'sector': wl_txt or '自选股',
                'price': px,
                'day_pct': dp,
                'day_open': op,
                'prev_close': pc,
                'vwap': vw,
                'vwap_3d': v3,
                'vwap_bias': round((px / vw - 1.0) * 100.0, 2) if vw > 0 else 0.0,
                'vol_ratio': 2.2 if kind == 'EXHAUSTION_3V_BREAK' else 1.0,
                'pressure_label': p_lbl,
                'pressure_px': p_px,
                'pressure_gap_pct': gap,
                'stop_px': round(vw * 0.992, 2) if vw > 0 else 0.0,
                'exit_reason': exit_rsn,
                'is_holding': is_holding,
                'is_watched': True,
                'observe_followup': ack_code if ack_code in ('OBSERVE_ESCALATED', 'OBSERVE_EXPIRED') else '',
                'observe_prefix': escalation_prefix,
            })
        if events:
            try:
                sent = broadcaster.process_updates(
                    [], [], exhaustion_sprint_events=events, parent=self
                )
                if isinstance(sent, list):
                    sent_keys = {(day, str(r.get('code') or '').zfill(6), str(r.get('kind') or '')) for r in sent if isinstance(r, dict)}
                    for evt in events:
                        ek = (day, evt['code'], evt['kind'])
                        if ek in sent_keys:
                            self._watchlist_broadcast_fired.add(ek)
                            self._watchlist_broadcast_retry_at.pop(ek, None)
                        else:
                            self._watchlist_broadcast_retry_at[ek] = now_ts + 20.0
                    if sent_keys:
                        ack_tip = ''
                        if ack_mgr is not None:
                            cnts = ack_mgr.get_summary_counts(now_ts=now_ts)
                            if cnts['muted'] or cnts['observing']:
                                ack_tip = f' | 静音{cnts["muted"]} 观察{cnts["observing"]}'
                        self._set_status(f'{self._status_text} · 播报已发{len(sent_keys)}{ack_tip}')
                else:
                    for evt in events:
                        self._watchlist_broadcast_fired.add((day, evt['code'], evt['kind']))
            except Exception:
                logger.debug('自选股实时出局/突破语音播报失败', exc_info=True)

    def _save_options(self):
        if not self._pending_options:
            return
        if save_config_nodes_async(dict(self._pending_options)):
            self._pending_options.clear()
            self.config_retry_timer.stop()
            self._set_status(self._status_text)
        elif not self.config_retry_timer.isActive():
            logger.warning('自选监控设置入队失败，等待重试')
            self.config_retry_timer.start()
            self._set_status(self._status_text)

    def _displayed_rows(self):
        return list(self._unfiltered_rows if self._unfiltered_nonstocks == self._nonstocks else self._model.rows)

    @staticmethod
    def _has_valid_price(row):
        if not row:
            return False
        price = row.get('price')
        return isinstance(price, Real) and isfinite(price) and price > 0

    @classmethod
    def _fund_off_hours_reference(cls, row, day):
        trade_date = normalize_trade_date(row.get('trade_date'))
        if not cls._has_valid_price(row) or not trade_date or trade_date > day or not row.get('source'):
            return None
        reference = {key: value for key, value in row.items() if key not in ('_quote_ts', '_expires_at')}
        reference.update(trade_date=trade_date, freshness='参考')
        if row['source'] == 'TDX':
            reference.update(source='TDX参考', source_display='TDX参考')
        return reference

    @classmethod
    def _merge_row_fields(cls, base, incoming, *, strict_newer=False):
        if base is None:
            return dict(incoming)
        old_day, old_tick = quote_row_time(base)
        new_day, new_tick = quote_row_time(incoming)
        if old_day and new_day and new_day > old_day:
            merged = {key: base[key] for key in ('name', 'sector', 'category', 'industry', 'concept')
                      if not cls._missing_display_value(base.get(key))}
            for key, value in incoming.items():
                if not cls._missing_display_value(value) or key not in merged:
                    merged[key] = value
            return merged
        if old_day and new_day and new_day < old_day:
            return dict(base)
        if new_day == old_day and (
            (old_tick is not None and new_tick is not None and (new_tick <= old_tick if strict_newer else new_tick < old_tick))
            or (strict_newer and new_tick is None)
        ):
            merged = dict(base)
            for key, value in incoming.items():
                if cls._missing_display_value(merged.get(key)) and not cls._missing_display_value(value):
                    merged[key] = value
            return merged
        merged = dict(base)
        for key, value in incoming.items():
            if not cls._missing_display_value(value) or key not in merged:
                merged[key] = value
        return merged

    @classmethod
    def _fill_missing_indicators(cls, row, fallback_row):
        if not fallback_row:
            return row
        row_day = normalize_trade_date(row.get('trade_date'))
        fb_day = normalize_trade_date(fallback_row.get('trade_date'))
        if row_day and fb_day and fb_day != row_day:
            return row
        if fallback_row.get('source') == '本地日线':
            return row
        same_source = bool(fallback_row.get('source') and fallback_row.get('source') == row.get('source'))
        core = {'code', 'name', 'pct', 'price', 'open', 'low', 'high', 'last_close', 'lastp1d', 'close', 'now', 'trade',
                'source', 'source_display', 'watchlist', 'trade_date', 'freshness', 'ticktime', 'market_name',
                '_quote_ts', '_expires_at', '_indicator_stale',
                '_display_pending', '_display_unsafe_filter', '_display_source', '_display_missing_fields'}
        if not same_source:
            core.update({'vol', 'volume', 'amount'})
        updated = None
        added_indicator = False
        for key, value in fallback_row.items():
            if key in core or key.startswith('_'):
                continue
            if cls._missing_display_value(row.get(key)) and not cls._missing_display_value(value):
                if updated is None:
                    updated = dict(row)
                updated[key] = value
                if key not in (
                    'tdx_main_wave', 'tdx_structure', 'tdx_velocity_pct',
                    'tdx_vwap', 'tdx_vwap3', 'tdx_vwap5', 'tdx_vwap10',
                    'tdx_last_high', 'tdx_open_high', 'tdx_break_cnt',
                    'tdx_sprint_score', 'tdx_pressure_gap', 'tdx_3v_resist',
                    'tdx_exit_warn', 'tdx_sprint_stage', 'vol', 'volume', 'amount',
                ):
                    added_indicator = True
        if updated is None:
            return row
        if added_indicator:
            if not updated.get('indicator_time') and fallback_row.get('indicator_time'):
                updated['indicator_time'] = fallback_row['indicator_time']
            if updated.get('source') == 'TDX' and updated.get('source_display') == 'TDX':
                updated['source_display'] = 'TDX+IPC'
            updated['_indicator_stale'] = False
        return updated

    def _latest_available_frame(self, fallback=None):
        if self._nonstocks:
            return fallback
        candidates = [
            (getattr(self.main_window, 'current_df', None),
             getattr(self.main_window, '_last_linkage_market_frame_at', 0.0)),
            self._latest_ipc_frame,
            self._latest_ipc_full,
        ]
        valid = [pair for pair in candidates if pair is not None and pair[0] is not None]
        if valid:
            return max(valid, key=lambda pair: pair[1])[0]
        return fallback

    def _reevaluate_current_result(self):
        result = self._last_result
        if result is None or result.nonstocks != self._nonstocks or self._closed:
            return None
        if not result.rows:
            return None
        expression = self._expression()
        frame = self._latest_available_frame(result.frame)
        rows = []
        for row in result.rows:
            code = row.get('code')
            updated = dict(row)
            if not self._nonstocks and code:
                cached = self._ipc_stock_cache.get(code)
                if cached is not None:
                    updated = self._fill_missing_indicators(updated, cached)
                if frame is not None and not getattr(frame, 'empty', True):
                    ipc_row = frame_quote_row(frame, code)
                    if ipc_row is not None:
                        updated = self._fill_missing_indicators(updated, dict(ipc_row))
            rows.append(updated)
        basis = frame if frame is not None and not getattr(frame, 'empty', True) else None
        evaluation = evaluate_watchlist(rows, basis, expression, live_only=result.active,
                                        now=datetime.now(), max_quote_age=self._max_quote_age())
        updated_result = replace(
            result,
            generation=self._generation,
            expression=expression,
            evaluation=evaluation,
            rows=rows,
            frame=frame if frame is not None else result.frame,
        )
        self._last_result = updated_result
        self._present_result(updated_result, update_rows=True)
        return updated_result

    def _waiting_row(self, row, *, strategy=False):
        return dict(row)

    def _waiting_strategy_row(self, old, current):
        return dict(current if self._has_valid_price(current) else old)

    @staticmethod
    def _missing_display_value(value):
        if value is None or (isinstance(value, str) and not value.strip()):
            return True
        if isinstance(value, Real):
            return not isfinite(value)
        if is_scalar(value):
            try:
                return bool(isna(value))
            except (TypeError, ValueError):
                return False
        return False

    def _retain_missing_display_fields(self, old, current):
        day = normalize_trade_date(current.get('trade_date'))
        if not day or day != normalize_trade_date(old.get('trade_date')):
            return current
        core = {'code', 'name', 'pct', 'price', 'open', 'low', 'high', 'last_close',
                'source', 'watchlist', 'trade_date', 'freshness', 'market_name'}
        retained, missing = None, []
        for index, (_, key) in enumerate(self._model.columns):
            if (key in core or key.startswith('tdx_')
                    or (key in ('vol', 'volume', 'amount') and old.get('source') != current.get('source'))):
                continue
            old_value = self._model._value(old, index)
            new_value = self._model._value(current, index)
            if not self._missing_display_value(old_value) and self._missing_display_value(new_value):
                if retained is None:
                    retained = dict(current)
                retained[key] = old_value
                missing.append(key)
        if retained is None:
            return current
        retained['_display_pending'] = True
        retained['_display_unsafe_filter'] = False
        retained['_display_missing_fields'] = tuple(missing)
        retained['indicator_time'] = old.get('indicator_time')
        retained['source_display'] = retained.get('source_display', retained.get('source', '')) + '（部分字段待更新）'
        return retained

    @staticmethod
    def _usable_display_quote(row, result):
        price = row.get('price')
        if not isinstance(price, Real) or not isfinite(price) or price <= 0:
            return False
        if result.active:
            return (row.get('freshness') == '实时'
                    and (not result.use_tdx or result.nonstocks or row.get('source') == 'TDX'))
        if result.use_tdx and not result.nonstocks:
            return (row.get('source') in ('TDX', 'TDX参考')
                    and row.get('trade_date') not in (None, '', '未知')
                    and row.get('freshness') in ('实时', '参考'))
        return row.get('freshness') in ('实时', '参考', '日期未知')

    def _invalidate_filter(self, *, clear_quotes=True):
        self._generation += 1
        filtered_path = self._sector_filter and self._sector_filter[1]
        if filtered_path and filtered_path not in self._selected_paths():
            self._sector_filter = None
            self.clear_sector_button.hide()
        self.linkage_timer.stop()
        self._pending_linkage = None
        self._diagnostic_request += 1
        if not self._has_selection():
            self._last_result = None
            self._block_members = {}
            self._replace_rows([])
            self._set_status(_SELECT_FILE_MESSAGE)
        elif clear_quotes:
            rows = self._displayed_rows()
            if rows:
                updated = []
                for row in rows:
                    item = dict(row)
                    if item.get('_velocity_mode') != self.velocity_mode.currentData():
                        item.pop('tdx_velocity_pct', None)
                    updated.append(item)
                self._replace_rows(updated)
            self._set_status('配置已改变，正在刷新…')

    def _invalidate_diagnosis(self):
        self._diagnostic_request += 1
        diagnostic = getattr(self, '_diagnostic_dialog', None)
        if diagnostic is not None:
            from PyQt6.sip import isdeleted
            if not isdeleted(diagnostic):
                diagnostic.close()

    def _path_changed(self):
        self._invalidate_filter()
        self._save_paths()
        self._update_polling()
        self._request_tdx_ipc_baseline()
        self.refresh()

    def _strategy_changed(self):
        self._update_strategy_delete()
        self.edit_timer.start()

    def _expression(self):
        return self._applied_expression

    def _default_expression(self):
        return FUND_INDEX_EXPRESSION if self._nonstocks else DEFAULT_EXPRESSION

    def _apply_strategy_text(self):
        expression = self.strategy.currentText().strip() or self._default_expression()
        if expression != self._applied_expression:
            self._applied_expression = expression
            self._generation += 1
            if not self._reevaluate_current_result():
                self._set_status('策略已更新，等待刷新' if self._has_selection() else _SELECT_FILE_MESSAGE)
            return True
        return False

    def _filter_toggled(self, checked):
        self._save_config({'tdx_watchlist_filter_enabled': checked})
        result = self._last_result
        if result is not None and result.nonstocks == self._nonstocks and not self._closed:
            if result.expression != self._expression():
                self._reevaluate_current_result()
            else:
                self._present_result(result)

    @staticmethod
    def _remap_migrated_block_path(path: str) -> str:
        """迁移后若旧机器绝对 .blk 路径失效，自动按文件名重映射到当前 global.ini 自适应的 blocknew 目录。"""
        if not path or os.path.isfile(path):
            return path
        fname = os.path.basename(path)
        if not fname:
            return path
        candidates = []
        try:
            d = cct.get_tdx_dir_blocknew()
            if d:
                candidates.append(d)
        except Exception:
            pass
        try:
            for root in cct.get_all_valid_tdx_dirs():
                candidates.append(os.path.join(root, 'T0002', 'blocknew'))
        except Exception:
            pass
        for bdir in candidates:
            cand = os.path.normpath(os.path.join(bdir, fname))
            if os.path.isfile(cand):
                return cand
        return path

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

    def _block_picker_directory(self):
        if isinstance(self._last_block_dir, str) and os.path.isdir(self._last_block_dir):
            return self._last_block_dir
        for path in reversed(self._block_actions):
            directory = os.path.dirname(path)
            if os.path.isdir(directory):
                return directory
        directory = cct.get_tdx_dir_blocknew()
        if directory and os.path.isdir(directory):
            return os.path.normpath(directory)
        for root in cct.get_all_valid_tdx_dirs():
            directory = os.path.join(root, 'T0002', 'blocknew')
            if os.path.isdir(directory):
                return directory
        return ''

    def _add_path(self):
        paths, _ = QFileDialog.getOpenFileNames(
            self, '选择通达信自选股', self._block_picker_directory(), '通达信自选 (*.blk)',
        )
        if not paths:
            return
        self._last_block_dir = os.path.dirname(os.path.normpath(paths[-1]))
        for path in paths:
            self._append_path(path, checked=True)
            with QSignalBlocker(self._block_actions[path]):
                self._block_actions[path].setChecked(True)
        self._path_changed()

    def _update_save_block_button(self):
        self.save_block_button.setEnabled(bool(self._model.rows) and not self._saving_block)

    def _save_block_as(self):
        if self._saving_block or not self._model.rows:
            return
        if any(row.get('_display_unsafe_filter') for row in self._model.rows):
            self._set_status('存在待更新或待评估的行情，请等数据就绪后另存板块')
            return
        codes = list(dict.fromkeys(row['code'] for row in self._model.rows))
        instrument = '个标的' if self._nonstocks else '只股票'
        options = {'include_benchmarks': False} if self._nonstocks else {}
        path, _ = QFileDialog.getSaveFileName(
            self, f'另存 {len(codes)} {instrument}为通达信板块', self._block_picker_directory(),
            '通达信板块 (*.blk)', options=QFileDialog.Option.DontConfirmOverwrite,
        )
        if not path:
            return
        _, suffix = os.path.splitext(path)
        if not suffix:
            path += '.blk'
        elif suffix.lower() != '.blk':
            QMessageBox.warning(self, '无法保存板块', '请选择扩展名为 .blk 的文件。')
            return
        path = os.path.abspath(path)
        overwrite = os.path.lexists(path)
        if overwrite and QMessageBox.question(
            self, '覆盖通达信板块', f'将用 {len(codes)} {instrument}覆盖这个板块。\n{path}',
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        ) != QMessageBox.StandardButton.Yes:
            return

        self._saving_block = True
        self._update_save_block_button()
        signal = self._result

        def save():
            temporary = None
            error = ''
            try:
                with tempfile.NamedTemporaryFile(dir=os.path.dirname(path), suffix='.tmp', delete=False) as stream:
                    temporary = stream.name
                cct.write_to_blocknew(temporary, codes, append=False, keep_last=0, mirror=False, **options)
                if overwrite:
                    os.replace(temporary, path)
                elif os.name == 'nt':
                    os.rename(temporary, path)
                else:
                    os.link(temporary, path)
            except Exception as exc:
                logger.exception('另存通达信板块失败: %s', path)
                error = str(exc) or type(exc).__name__
            finally:
                if temporary is not None:
                    try:
                        os.unlink(temporary)
                    except FileNotFoundError:
                        pass
                    except OSError:
                        logger.warning('无法清理板块导出临时文件: %s', temporary, exc_info=True)
            try:
                signal.block_saved.emit(path, len(codes), error)
            except RuntimeError:
                pass

        try:
            threading.Thread(target=save, name='TdxWatchlistExport', daemon=True).start()
        except RuntimeError as exc:
            self._on_block_saved(path, len(codes), str(exc))

    def _on_block_saved(self, path, count, error):
        self._saving_block = False
        self._update_save_block_button()
        if not self.isVisible():
            return
        name = os.path.basename(path)
        if error:
            self._set_status(f'保存板块失败 · {name}')
            QMessageBox.warning(self, '保存板块失败', f'{path}\n{error}')
        else:
            self._set_status(f'已保存 {count} 个标的至 {name}')

    def _remove_stock_from_block(self, path, code, *, raw=False):
        block = self._last_result.blocks.get(path) if raw and self._last_result is not None else None
        allowed = bool(block and code in (*block[2], *block[3])) if raw else code in self._block_members.get(path, ())
        if self._editing_block or path not in self._selected_paths() or not allowed:
            self._set_status('板块或证券已改变，请刷新后重试')
            return
        self._editing_block = True
        signal = self._result
        self._set_status(f'正在从 {os.path.basename(path)} 移除 {code if raw else code[-6:]}…')

        def work():
            outcome = {'path': path, 'code': code, 'manual': True, 'raw': raw}
            try:
                options = {'remove_raw': code} if raw else {'remove_code': code}
                plan, backup = repair_block_file(path, **options)
                outcome.update(changes=plan.changes, backup=backup)
            except Exception as exc:
                logger.exception('移除板块证券失败 %s %s', path, code)
                outcome['error'] = str(exc)
            try:
                signal.block_updated.emit(outcome)
            except RuntimeError:
                pass

        try:
            threading.Thread(target=work, name='TdxWatchlistRemove', daemon=True).start()
        except RuntimeError as exc:
            self._on_block_updated({'path': path, 'code': code, 'manual': True, 'error': str(exc)})

    def _on_block_updated(self, outcome):
        if outcome.get('manual'):
            self._editing_block = False
        if self._closed:
            return
        error = outcome.get('error')
        path, code = outcome.get('path', ''), outcome.get('code', '')
        if error:
            self._set_status(f'修改板块失败 · {os.path.basename(path)} · {error}')
            if outcome.get('manual') and self.isVisible():
                QMessageBox.warning(self, '修改板块失败', f'{path}\n{error}')
            return
        if outcome.get('backup'):
            logger.info('板块已修改 %s，原始备份 %s，变更 %s', path, outcome['backup'], outcome.get('changes'))
        label = code if outcome.get('raw') else code[-6:]
        message = (f'已从 {os.path.basename(path)} 移除 {label}' if outcome.get('changes') else
                   f'{os.path.basename(path)} 中未找到 {label}')
        self._set_status(message if outcome.get('manual') else '已清理确认摘牌的自选股')
        # 拒绝修改前的在途结果，保留现有行直到新结果就绪。
        self._generation += 1
        self._diagnostic_request += 1
        self.refresh()

    def _on_delisted_updated(self, changed, errors):
        if changed and not self._closed and self.isVisible() and self._has_selection():
            self.refresh()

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
            'tdx_watchlist_last_block_dir': self._last_block_dir,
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
        use_tdx = self._use_tdx_quotes
        self.interval.setEnabled(use_tdx)
        self.velocity_mode.setEnabled(use_tdx and not self._nonstocks)
        self.refresh_button.setToolTip('重读选中板块并通过 TDX API 重取全部 ETF 和指数报价。' if self._nonstocks else
                                        '重读选中板块并请求 IPC 全量；开启 TDX 时同时重取全部自选报价。')
        if not count or self._nonstocks:
            self.ipc_refresh_timer.stop()
        if count and self._is_active_or_docked():
            self._update_interval()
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
        prefix = 'tdx_watchlist_fund_index_' if self._nonstocks else 'tdx_watchlist_'
        histories = getattr(self.main_window, 'search_histories', {}) or {}
        with QSignalBlocker(self.strategy_group):
            self.strategy_group.clear()
            self.strategy_group.addItem('自选', _LOCAL_STRATEGIES)
            if not self._nonstocks:
                for group in histories:
                    self.strategy_group.addItem(group, group)
        group = config.get(prefix + 'strategy_group')
        saved = config.get(prefix + 'strategies')
        self._local_strategies = dict.fromkeys(
            expr.strip() for expr in saved if isinstance(expr, str) and expr.strip()
        ) if isinstance(saved, list) else {}
        remembered = config.get(prefix + 'strategy_selections')
        self._strategy_selections = dict(remembered) if isinstance(remembered, dict) else {}
        self._saved_strategy_settings = None
        if group is None and not self._nonstocks:
            default = getattr(self.main_window, 'last_group', '')
            shared = {key: self._history_strategies(key) for key in histories}
            inherited = {expr for options in shared.values() for expr in options}
            self._local_strategies = {expr: None for expr in self._local_strategies if expr not in inherited}
            expr = str(config.get(prefix + 'current_strategy') or '').strip()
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

    def _show_strategy_group(self, group, options=None):
        self._strategy_source = group
        if options is None:
            options = self._local_strategies if group == _LOCAL_STRATEGIES else self._history_strategies(group)
        self._shown_strategy_options = dict(options)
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
        prefix = 'tdx_watchlist_fund_index_' if self._nonstocks else 'tdx_watchlist_'
        settings = {
            prefix + 'strategy_group': group,
            prefix + 'strategy_selections': dict(self._strategy_selections),
            prefix + 'strategies': list(self._local_strategies),
            prefix + 'current_strategy': self._strategy_selections[group],
        }
        self._strategy_config.update(settings)
        if settings != self._saved_strategy_settings and self._save_config(settings):
            self._saved_strategy_settings = settings

    def _strategy_group_changed(self):
        group = self.strategy_group.currentData()
        self.edit_timer.stop()
        self._capture_strategy(remember_manual=True)
        self._show_strategy_group(group)
        self._persist_strategies(self._capture_strategy())
        if self._apply_strategy_text():
            self.refresh()

    def _apply_strategy_draft(self):
        self._persist_strategies(self._capture_strategy())
        if self._apply_strategy_text():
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
        if self._apply_strategy_text():
            self.refresh()

    def _delete_strategy(self):
        expr = self.strategy.currentText().strip()
        if self._strategy_source == _LOCAL_STRATEGIES and expr in self._local_strategies:
            self.edit_timer.stop()
            del self._local_strategies[expr]
            self._strategy_selections[_LOCAL_STRATEGIES] = ''
            self._show_strategy_group(_LOCAL_STRATEGIES)
            self._persist_strategies(_LOCAL_STRATEGIES)
            if self._apply_strategy_text():
                self.refresh()

    def _check_day(self):
        today = datetime.now().date()
        if today != self._day:
            self._day = today
            self._generation += 1
            self._watchlist_broadcast_fired.clear()
            self._watchlist_broadcast_retry_at.clear()
            self._watchlist_broadcast_day = ''
            try:
                from ats.alert_notifier import AlertAckManager
                AlertAckManager.get_instance().roll_day()
            except Exception:
                pass
            rc = self._model.rowCount()
            col_idx = next((i for i, (_, k) in enumerate(self._model.columns) if k == 'tdx_sprint_stage'), -1)
            if rc > 0 and col_idx >= 0:
                self._model.dataChanged.emit(
                    self._model.index(0, col_idx), self._model.index(rc - 1, col_idx)
                )
            if not self._has_selection():
                self._last_result = None
                self._replace_rows([])
            self._request_tdx_ipc_baseline()
            return True
        return False

    def _session_active(self, now):
        is_active = getattr(self.main_window, '_is_market_session_active', None)
        active_check = is_active() if callable(is_active) else True
        return bool(quote_session(now) and active_check
                    and cct.get_day_istrade_date(now.date()))

    @property
    def _busy(self):
        key = 'nonstocks' if self._nonstocks else self._use_tdx_quotes
        return key in self._refresh_jobs

    def _expire_quotes(self, result, now):
        # 监控运行期间，同交易日数据持续有效，未更新时沿用旧数据，不将实时/IPC指标标记为过期或清除过滤命中。
        return False

    def _check_market(self):
        try:
            from power_mode_bridge import adaptive_interval_ms as _pmb_ms
            desired_day_ms = int(_pmb_ms(1000, 15000, 60000))
            if self.day_timer.interval() != desired_day_ms:
                self.day_timer.setInterval(desired_day_ms)
        except Exception:
            pass
        rolled_over = self._check_day()
        if not self._nonstocks and self._has_selection():
            signal = self._result
            request_delisted_refresh(lambda changed, errors: signal.delisted_updated.emit(changed, errors))
        now = datetime.now()
        session = quote_session(now) if self._session_active(now) else 0
        transitioned = self._monitor_session is not None and self._monitor_session != session
        self._monitor_session = session
        if rolled_over or transitioned:
            if not rolled_over:
                self._generation += 1
                self._request_tdx_ipc_baseline()
            self._update_interval()
            self.refresh()
        result = self._last_result
        tick = time.monotonic()
        if self._ipc_full_deadline and tick >= self._ipc_full_deadline:
            self._ipc_full_deadline = 0.0
            if self._ipc_sync_status == '等待 IPC 全量':
                self._ipc_sync_status = 'IPC 全量等待超时'
                self._set_status(self._status_text)
        if (session and not self._use_tdx_quotes and self._has_selection()
                and not self._ipc_full_deadline and (transitioned or tick >= self._next_ipc_recovery_at)
                and (transitioned or result is None or result.reference)):
            self._request_ipc_full(manual=False)
        elif ((session or not self._has_initialized_off_hours_data())
              and self._use_tdx_quotes and not self._nonstocks and self._has_selection()
              and not self._ipc_full_deadline and tick >= self._next_ipc_recovery_at
              and self._ipc_sync_status in ('IPC 全量等待超时', 'IPC 全量请求暂不可用')):
            self._request_tdx_ipc_baseline()

    def _has_initialized_off_hours_data(self):
        """非交易时段且本时段有效行情已初始化完成时，无需再后台轮询或重复初始化。"""
        now = datetime.now()
        if self._session_active(now):
            return False
        result = self._last_result
        if (result is None or result.nonstocks != self._nonstocks
                or result.use_tdx != self._use_tdx_quotes
                or result.day != now.date()
                or result.active
                or result.error
                or not result.rows):
            return False
        selected = set(self._selected_paths())
        if not selected or set(result.block_members) != selected:
            return False
        if self._nonstocks:
            if result.missing:
                return False
            if now.hour >= 15 and cct.get_day_istrade_date(now.date()):
                return all(reference_is_current(row, now.date().isoformat(), after_close=True)
                           for row in result.rows)
        latest_frame = self._latest_available_frame(result.frame)
        if not self._nonstocks and latest_frame is not None and latest_frame is not result.frame:
            return False
        return True

    def _poll(self):
        self._check_market()
        if self._busy or self.edit_timer.isActive():
            return
        if not self._session_active(datetime.now()) and self._has_initialized_off_hours_data():
            if self._last_result.expression != self._expression():
                self._reevaluate_current_result()
            return
        self.refresh(poll=True)

    def _max_quote_age(self):
        return LINKAGE_QUOTE_MAX_AGE_SECONDS

    def _accumulate_ipc_cache(self, frame, *, fallback=False):
        if frame is None or getattr(frame, 'empty', True):
            return
        try:
            selected_paths = set(self._selected_paths())
            targets = {code for path, members in self._block_members.items()
                       if path in selected_paths for code in members if len(code) == 6}
            if not targets:
                return
            cached_same_frame = not fallback and frame is self._ipc_cached_frame
            if cached_same_frame:
                targets.difference_update(self._ipc_cached_codes)
                if not targets:
                    return
            now = datetime.now() if fallback else None
            codes = frame['code'].astype(str).tolist() if 'code' in frame.columns else [str(c) for c in frame.index]
            selected = [(idx, code) for idx, value in enumerate(codes)
                        if (code := str(value).strip().zfill(6)) in targets]
            columns = list(frame.columns)
            records = frame.iloc[[idx for idx, _ in selected]].itertuples(index=False, name=None)
            for (_, code), values in zip(selected, records):
                if code.isdigit():
                    row_dict = dict(zip(columns, values))
                    row_dict['code'] = code
                    if fallback:
                        day, tick = quote_row_time(row_dict)
                        if (not day or day > now.date().isoformat()
                                or (tick is not None and tick.date().isoformat() != day)
                                or (tick is not None and (tick - now).total_seconds() > 30)):
                            continue
                    self._ipc_stock_cache[code] = self._merge_row_fields(
                        self._ipc_stock_cache.get(code), row_dict, strict_newer=fallback)
            if not fallback:
                self._ipc_cached_codes = self._ipc_cached_codes | targets if cached_same_frame else targets
                self._ipc_cached_frame = frame
        except Exception:
            logger.debug('缓存自选监控 IPC 行情失败', exc_info=True)

    def on_ipc_frame_updated(self):
        if not self._is_active_or_docked() or not self._has_selection():
            return
        current_frame = getattr(self.main_window, 'current_df', None)
        current_at = getattr(self.main_window, '_last_linkage_market_frame_at', 0.0)
        if self._latest_ipc_full is None or current_at >= self._latest_ipc_full[1]:
            self._accumulate_ipc_cache(current_frame)
        linkage_frame = getattr(self.main_window, '_linkage_quote_frame', None)
        if linkage_frame is not None:
            self._accumulate_ipc_cache(linkage_frame, fallback=True)
        self._latest_ipc_frame = (current_frame,
                                  current_at)
        if not self._nonstocks and not self.ipc_refresh_timer.isActive():
            self.ipc_refresh_timer.start()

    def _request_ipc_full(self, *, manual):
        request = getattr(self.main_window, '_request_watchlist_full_sync', None)
        now = time.monotonic()
        if manual and self._ipc_full_deadline > now and (
                self._ipc_sync_status == '等待 IPC 全量' or self._session_active(datetime.now())):
            self._ipc_sync_status = '等待 IPC 全量'
            self._set_status(self._status_text)
            return
        self._next_ipc_recovery_at = now + _IPC_RECOVERY_INTERVAL
        deadline = now + _IPC_SYNC_TIMEOUT
        self._ipc_full_deadline = deadline
        self._ipc_full_requested_at = now
        try:
            sent = request is not None and request(deadline, manual=manual)
        except Exception:
            logger.exception('自选监控 IPC 全量请求失败')
            sent = False
        if not sent:
            self._ipc_full_deadline = 0.0
        if manual:
            self._ipc_sync_status = '等待 IPC 全量' if sent else 'IPC 全量请求暂不可用'
            self._set_status(self._status_text)

    def _request_tdx_ipc_baseline(self):
        if (self._use_tdx_quotes and not self._nonstocks and self._is_active_or_docked()
                and self._has_selection()
                and callable(getattr(self.main_window, '_request_watchlist_full_sync', None))):
            self._request_ipc_full(manual=True)

    def on_ipc_full_snapshot(self, frame, received_at):
        if not self._is_active_or_docked() or not self._has_selection():
            return
        if self._latest_ipc_full is not None and received_at < self._latest_ipc_full[1]:
            return
        self._latest_ipc_full = frame, received_at
        if not self._ipc_full_deadline or received_at >= self._ipc_full_requested_at:
            self._ipc_full_deadline = 0.0
            if self._ipc_sync_status:
                self._ipc_sync_status = 'IPC 全量已接收'
                self._set_status(self._status_text)
        current_at = getattr(self.main_window, '_last_linkage_market_frame_at', 0.0)
        self.on_ipc_frame_updated()
        if received_at >= current_at:
            self._accumulate_ipc_cache(frame)

    def _refresh_all(self):
        if not self._has_selection():
            return
        if self._use_tdx_quotes:
            self._full_refresh_pending = True
            self._generation += 1
            self._request_tdx_ipc_baseline()
        else:
            self._request_ipc_full(manual=True)
        self.refresh()

    def refresh(self, *, poll=False, ipc_only=False):
        self.ipc_refresh_timer.stop()
        if not self._is_active_or_docked():
            return
        if not self._has_selection():
            self._set_status(_SELECT_FILE_MESSAGE)
            return
        if self._check_day():
            ipc_only = False
        if self._busy:
            self._pending_ipc_only = (self._pending_ipc_only and ipc_only
                                      if self._pending_refresh else ipc_only)
            self._pending_refresh = True
            return
        paths = self._selected_paths()
        now = datetime.now()
        day = now.date()
        day_text = day.isoformat()
        active = self._session_active(now)
        session = quote_session(now) if active else 0
        if self._monitor_session is None:
            self._monitor_session = session
        full_refresh = self._full_refresh_pending
        self._full_refresh_pending = False
        generation = self._generation
        nonstocks = self._nonstocks
        show_preview = self._preview_generation != generation
        initial_frame = None if nonstocks else getattr(self.main_window, 'current_df', None)
        initial_receipt = 0.0 if nonstocks else getattr(self.main_window, '_last_linkage_market_frame_at', 0.0)
        if not nonstocks and self._latest_ipc_frame is not None and self._latest_ipc_frame[1] > initial_receipt:
            initial_frame, initial_receipt = self._latest_ipc_frame
        if not nonstocks and self._latest_ipc_full is not None and self._latest_ipc_full[1] > initial_receipt:
            initial_frame, initial_receipt = self._latest_ipc_full
        if initial_frame is not None and initial_receipt <= 0.0:
            initial_receipt = time.monotonic()
        initial_ipc_cache = self._ipc_stock_cache.copy()
        use_tdx = self._use_tdx_quotes
        velocity_mode = self.velocity_mode.currentData()
        analytics = self._analytics
        expression = self._expression()
        max_age = self._max_quote_age()
        previous = self._last_result
        previous_quotes = (previous.tdx_quotes if previous and previous.use_tdx and not previous.nonstocks
                           and previous.day == day and use_tdx and not nonstocks else ())
        previous_unconfirmed = (previous.tdx_unconfirmed if previous_quotes else frozenset())
        cached_blocks = previous.blocks if previous else {}
        job = object()
        job_key = 'nonstocks' if nonstocks else use_tdx
        self._refresh_jobs[job_key] = job
        if full_refresh:
            self._set_status('正在全量刷新 TDX 行情…')
        elif not poll:
            self._set_status('正在初始化行情…' if show_preview or not active else '正在刷新实时行情…')
        signal = self._result

        def work():
            frame, frame_received_at = initial_frame, initial_receipt
            ipc_cache = initial_ipc_cache
            groups = {}
            block_members = {}
            blocks = {}
            instrument_names = {}
            block_labels = {}
            directory_labels = {}
            repair_notes = []
            unconfirmed = set(previous_unconfirmed) if ipc_only and not full_refresh else set()

            def seed_linkage_cache(codes):
                if nonstocks:
                    return
                linkage = getattr(self.main_window, '_linkage_quote_frame', None)
                for code in codes:
                    if code not in ipc_cache:
                        row = frame_quote_row(linkage, code)
                        if row is not None:
                            ipc_cache[code] = dict(row)

            def _safe_live_watchlist(c_codes, c_quotes, c_frame, c_frame_age, c_now, c_active, c_max_age):
                try:
                    live_cache = ipc_cache if use_tdx or (c_frame is not None and not c_frame.empty) else None
                    rows, unavailable = live_watchlist(c_codes, c_quotes, c_frame, c_frame_age, c_now, c_active, c_max_age, ipc_cache=live_cache)
                except TypeError:
                    rows, unavailable = live_watchlist(c_codes, c_quotes, c_frame, c_frame_age, c_now, c_active, c_max_age)
                return rows, unavailable

            previous_rows_by_code = ({row['code']: row for row in previous.rows}
                                     if previous is not None and previous.nonstocks == nonstocks else {})

            def _enrich_rows(rows_to_enrich):
                enriched = []
                for item in rows_to_enrich:
                    code = item['code']
                    row = dict(item)
                    if (active or not nonstocks) and not self._has_valid_price(row):
                        prev_row = previous_rows_by_code.get(code)
                        if self._has_valid_price(prev_row):
                            row = dict(prev_row,
                                       watchlist=row.get('watchlist', prev_row.get('watchlist', '')),
                                       block_paths=row.get('block_paths', prev_row.get('block_paths', ())))
                    if not nonstocks:
                        cached = ipc_cache.get(code)
                        if cached is not None:
                            row = self._fill_missing_indicators(row, cached)
                        prev_row = previous_rows_by_code.get(code)
                        if prev_row is not None:
                            row = self._fill_missing_indicators(row, prev_row)
                    enriched.append(row)
                return enriched

            def snapshot(rows, errors, *, reference, basis):
                display = [dict(row, watchlist=', '.join(block_labels[path] for path in groups[row['code']]),
                                block_paths=tuple(groups[row['code']]), _velocity_mode=velocity_mode) for row in rows]
                if nonstocks:
                    for row in display:
                        target = row['code']
                        row.update(display_code=target[1:], market_name={'0': '深市', '1': '沪市', '2': '北市'}[target[0]],
                                   name=instrument_names.get(target) or row.get('name', ''))
                display = _enrich_rows(display)
                live_only = active
                evaluation = evaluate_watchlist(display, basis, expression, live_only=live_only,
                                                now=datetime.now(), max_quote_age=max_age)
                reference = not any(row.get('freshness') == '实时' for row in display)
                return _RefreshResult(generation, day, active, display,
                                      sum('price' not in row for row in display), len(groups),
                                      ' · '.join(errors), reference=reference, block_members=block_members,
                                      expression=expression, evaluation=evaluation, use_tdx=use_tdx, job=job,
                                      frame=frame, frame_received_at=frame_received_at, blocks=blocks,
                                      session=session, full_refresh=full_refresh, nonstocks=nonstocks,
                                      block_labels=block_labels, tdx_quotes=tuple(quotes) if use_tdx else (),
                                      tdx_unconfirmed=frozenset(unconfirmed), repair_notes=tuple(repair_notes))

            try:
                errors = []
                for selected_path in paths:
                    directory, filename = os.path.split(selected_path)
                    if directory not in directory_labels:
                        directory_labels[directory] = {code.casefold(): name for code, name in
                                                        cct.read_tdx_block_names(directory).items()}
                    block_labels[selected_path] = directory_labels[directory].get(os.path.splitext(filename)[0].casefold(),
                                                                                  filename)
                    try:
                        stat = os.stat(selected_path)
                        signature = stat.st_mtime_ns, stat.st_size, stat.st_ino
                        cached = cached_blocks.get(selected_path) if poll else None
                        if cached and cached[0] == signature:
                            _, members, rejected, legacy = cached
                        else:
                            if not nonstocks:
                                try:
                                    plan, backup = repair_block_file(selected_path)
                                    if backup:
                                        logger.info('自选板块旧码修复 %s，备份 %s，变更 %s',
                                                    selected_path, backup, plan.changes)
                                        repair_notes.append(f'{filename} 修复旧码 {len(plan.changes)} 条')
                                        stat = os.stat(selected_path)
                                        signature = stat.st_mtime_ns, stat.st_size, stat.st_ino
                                except Exception as exc:
                                    logger.warning('自选板块旧码修复失败 %s: %s', selected_path, exc)
                                    errors.append(f'{filename} 修复失败：{exc}（全量刷新可重试）')
                            rejected, legacy = [], []
                            members = read_watchlist(selected_path, rejected=rejected, nonstocks=nonstocks,
                                                     legacy=legacy)
                        blocks[selected_path] = (signature, members, rejected, legacy)
                        block_members[selected_path] = members
                        if rejected:
                            errors.append(f'{os.path.basename(selected_path)} 跳过 {len(rejected)} 行：'
                                          + '、'.join(rejected[:3]))
                        for code in members:
                            groups.setdefault(code, []).append(selected_path)
                    except (OSError, UnicodeError) as exc:
                        errors.append(f'{os.path.basename(selected_path)}: {exc}')
                codes = list(groups)
                seed_linkage_cache(codes)
                target_day = day_text
                after_close = use_tdx and not active and now.hour >= 15
                if use_tdx and not active and (now.hour * 60 + now.minute < 570 or not cct.get_day_istrade_date(day)):
                    target_day = normalize_trade_date(cct.get_last_trade_date(day_text))
                    after_close = False

                def reference_ready(row):
                    return reference_is_current(row, target_day, after_close=after_close)

                unchanged = (poll and previous is not None and previous.generation == generation
                             and previous.use_tdx == use_tdx
                             and previous.expression == expression
                             and previous.frame is frame and previous.frame_received_at == frame_received_at
                             and previous.blocks == blocks and previous.block_labels == block_labels
                             and previous.session == session and not previous.error and not errors
                             and (not nonstocks or all(row.get('name') for row in previous.rows))
                             and (not use_tdx or (not active and bool(codes)
                                  and all(reference_ready(row) for row in previous.rows))))
                if unchanged:
                    signal.finished.emit(replace(previous, job=job))
                    return
                roots = fund_index_tdx_roots(paths) if nonstocks and codes else ()
                if nonstocks and codes:
                    from ats.sector_etf_engine import SECTOR_TO_BENCHMARK_ETF
                    from ats.tdx_realtime_fetcher import INDEX_LOGICAL_TO_TDX_MAP, TDXRealtimeFetcher

                    names = {item['code']: item['name'] for item in SECTOR_TO_BENCHMARK_ETF.values()}
                    indices = {f'{market}{code}': name for market, code, name in INDEX_LOGICAL_TO_TDX_MAP.values()}
                    instrument_names.update((code, indices.get(code) or names.get(code[1:], '')) for code in codes)
                    if previous is not None:
                        instrument_names.update((row['code'], row['name']) for row in previous.rows if row.get('name'))
                    instrument_names.update(fund_index_names(codes, roots))
                references = (reference_watchlist(codes, frame, now, load_daily=False, ipc_cache=ipc_cache)
                              if nonstocks or not active or show_preview else [])
                if nonstocks and previous_rows_by_code:
                    if active:
                        known = {row['code']: dict(row, source='TDX参考', freshness='参考')
                                 for row in previous_rows_by_code.values() if row.get('source') in ('TDX', 'TDX参考')
                                 and row.get('trade_date') not in (None, '', '未知')}
                        known.update((row['code'], row) for row in previous_rows_by_code.values()
                                     if row.get('source') == FUND_INDEX_TIMELINE_SOURCE)
                    else:
                        known = {code: reference for code, row in previous_rows_by_code.items()
                                 if (reference := self._fund_off_hours_reference(row, target_day or day_text)) is not None}
                    references = [known.get(row['code'], row) for row in references]
                if nonstocks and not active:
                    references = fill_fund_index_daily(references, roots, target_day, after_close=after_close,
                                                       allow_older=True)
                loaded_daily = use_tdx and not nonstocks and (
                    not active or (show_preview and not any('price' in row for row in references)))
                if loaded_daily:
                    references = fill_reference_daily(references, now, target_day=target_day, after_close=after_close)
                preview_rows = references
                preview = None
                quotes = list(previous_quotes)
                incoming = []
                fetcher = None
                if ipc_only and unconfirmed:
                    errors.append(f'TDX 上次请求未更新 {len(unconfirmed)} 只')
                needs_reference_tdx = (show_preview and after_close and not nonstocks
                                       and any(row.get('source') != 'TDX参考' for row in references))
                needs_network = use_tdx and (not ipc_only or full_refresh) and (
                    not nonstocks or full_refresh or active or show_preview or needs_reference_tdx
                    or any(not reference_ready(row) for row in references))
                if show_preview and preview_rows and needs_network:
                    preview_live = []
                    if active:
                        preview_age = time.monotonic() - frame_received_at
                        preview_live, _ = _safe_live_watchlist(codes, [], frame, preview_age, now, active, max_age)
                    preview_codes = {row['code'] for row in preview_live}
                    for row in preview_live:
                        if row.get('freshness') == '实时' and row.get('_quote_ts') is not None:
                            row['_expires_at'] = min(frame_received_at + max_age,
                                                     time.monotonic() + max_age - max(0, now.timestamp() - row['_quote_ts']))
                    preview = snapshot(preview_live + [row for row in preview_rows if row['code'] not in preview_codes],
                                       errors, reference=not preview_live, basis=frame)
                    signal.preview.emit(preview)
                if codes and needs_network and generation == self._generation:
                    try:
                        from ats.tdx_realtime_fetcher import TDXRealtimeFetcher
                        fetcher = TDXRealtimeFetcher.get_instance()
                        options = {'market_codes': True} if nonstocks else {}
                        if full_refresh or show_preview or not nonstocks:
                            options['refresh'] = True
                        incoming = fetcher.get_security_quotes_safe(codes, **options)
                        returned = {str(quote.get('code', '')).strip().zfill(6) for quote in incoming}
                        if not returned:
                            errors.append('TDX 未返回盘口')
                        elif not all(code in returned for code in codes):
                            errors.append(f'TDX 本次返回 {sum(code in returned for code in codes)}/{len(codes)} 只')
                        quotes = (incoming if nonstocks else
                                  merge_tdx_quote_snapshots(codes, previous_quotes, incoming, datetime.now()))
                        if incoming and not nonstocks and previous_quotes:
                            previous_ids = {id(quote) for quote in previous_quotes}
                            incoming_ids = {id(quote) for quote in incoming}
                            unconfirmed = {str(quote.get('code', '')).strip().zfill(6)
                                           for quote in quotes
                                           if id(quote) in previous_ids and id(quote) not in incoming_ids}
                            if unconfirmed:
                                errors.append(f'TDX {len(unconfirmed)} 只沿用上次有效快照')
                        elif not incoming and not nonstocks:
                            unconfirmed = {str(quote.get('code', '')).strip().zfill(6) for quote in quotes}
                    except Exception:
                        logger.exception('自选监控 TDX 行情获取失败')
                        errors.append('TDX请求失败')
                        if not nonstocks:
                            unconfirmed = {str(quote.get('code', '')).strip().zfill(6) for quote in quotes}
                candidates = (self._latest_ipc_frame, self._latest_ipc_full) if use_tdx and not nonstocks else ()
                latest_ipc = max((candidate for candidate in candidates if candidate is not None),
                                 key=lambda candidate: candidate[1], default=None)
                if latest_ipc is not None and latest_ipc[1] > frame_received_at:
                    frame, frame_received_at = latest_ipc
                    ipc_cache = self._ipc_stock_cache.copy()
                    seed_linkage_cache(codes)
                    if references:
                        references = reference_watchlist(codes, frame, now, load_daily=False, ipc_cache=ipc_cache)
                    loaded_daily = False
                    preview = None
                if use_tdx and not nonstocks and self._latest_ipc_full:
                    from ats.bse_2025_legacy_codes import BSE_2025_SWITCHED
                    from ats.tdx_delisted_snapshot import DELISTED_SNAPSHOT

                    full_frame, full_received_at = self._latest_ipc_full
                    extra = {BSE_2025_SWITCHED.get(code[-6:]) for block in blocks.values() for code in block[3]}
                    extra = {code for code in extra if code in DELISTED_SNAPSHOT and code not in codes}
                    if fetcher is None and extra and needs_network and generation == self._generation:
                        try:
                            from ats.tdx_realtime_fetcher import TDXRealtimeFetcher
                            fetcher = TDXRealtimeFetcher.get_instance()
                        except Exception:
                            logger.info('北交所旧码摘牌核验连接暂不可用', exc_info=True)
                    checked, check_quotes = list(codes), list(incoming)
                    if extra and fetcher is not None:
                        try:
                            # 同批请求正常股票作为连接校验，不能把整批请求失败当成摘牌。
                            extra_quotes = fetcher.get_security_quotes_safe(sorted(extra) + ['600000'], refresh=True)
                            if any(q.get('code') == '600000' and float(q.get('price') or 0) > 0 for q in extra_quotes):
                                checked.extend(extra)
                                check_quotes.extend(extra_quotes)
                        except Exception:
                            logger.info('北交所旧码摘牌核验暂不可用', exc_info=True)
                    check_day = (day_text if cct.get_day_istrade_date(day) else
                                 normalize_trade_date(cct.get_last_trade_date(day_text)))
                    safe_delisted = verified_delisted_candidates(checked, full_frame, full_received_at, check_quotes,
                                                                expected_day=check_day)
                    if safe_delisted:
                        cleaned = []
                        for selected_path in paths:
                            block = blocks.get(selected_path, ())
                            old_targets = {BSE_2025_SWITCHED.get(code[-6:]) for code in block[3]} if block else set()
                            if not safe_delisted.intersection(set(block_members.get(selected_path, ())) | old_targets):
                                continue
                            try:
                                plan, backup = repair_block_file(selected_path, safe_delisted=safe_delisted)
                                if backup:
                                    cleaned.extend(plan.changes)
                                    logger.info('自选板块摘牌清理 %s，备份 %s，变更 %s',
                                                selected_path, backup, plan.changes)
                            except Exception as exc:
                                logger.warning('自选板块摘牌清理失败 %s: %s', selected_path, exc)
                                errors.append(f'{os.path.basename(selected_path)} 清理失败：{exc}')
                        if cleaned:
                            signal.block_updated.emit({'changes': tuple(cleaned), 'manual': False})
                current = datetime.now()
                frame_age = time.monotonic() - frame_received_at
                live_rows = []
                if active and codes and current.date() == day:
                    live_rows, _ = _safe_live_watchlist(codes, quotes, frame, frame_age, current, active, max_age)
                monotonic_now = time.monotonic()
                for row in live_rows:
                    if row.get('freshness') == '实时' and row.get('_quote_ts') is not None:
                        expires_at = monotonic_now + max_age - max(0, current.timestamp() - row['_quote_ts'])
                        row['_expires_at'] = (min(expires_at, frame_received_at + max_age)
                                              if row['source'] == 'IPC' else expires_at)
                    if '_indicator_ts' in row:
                        indicator_age = max(0, current.timestamp() - row['_indicator_ts'])
                        row['_indicator_expires_at'] = min(frame_received_at + max_age,
                                                           monotonic_now + max_age - indicator_age)
                if not nonstocks and any(row.get('freshness') == '实时' for row in live_rows):
                    try:
                        if full_refresh:
                            analytics.history.clear()
                            analytics.segment_opens.clear()
                            analytics.retries.clear()
                            analytics.last_request.clear()
                        analytics.update(live_rows, fetcher, velocity_mode, current,
                                         cancelled=lambda: generation != self._generation)
                    except Exception:
                        logger.exception('自选股 TDX 结构与涨速补充失败')
                        errors.append('TDX指标暂不可用')
                elif ipc_only and previous is not None and previous.nonstocks == nonstocks:
                    old_rows = {row['code']: row for row in previous.rows}
                    for row in live_rows:
                        old = old_rows.get(row['code'], {})
                        if row.get('source') == 'TDX' and row.get('_quote_ts') == old.get('_quote_ts'):
                            for key in (
                                'tdx_main_wave', 'tdx_structure', 'tdx_velocity_pct',
                                'tdx_vwap', 'tdx_vwap3', 'tdx_vwap5', 'tdx_vwap10',
                                'tdx_last_high', 'tdx_open_high', 'tdx_break_cnt',
                                'tdx_sprint_score', 'tdx_pressure_gap', 'tdx_3v_resist',
                                'tdx_exit_warn', 'tdx_sprint_stage',
                            ):
                                if key in old:
                                    row[key] = old[key]
                live_codes = {row['code'] for row in live_rows}
                if use_tdx and not nonstocks and active and len(live_codes) < len(codes):
                    errors.append(f'TDX 有效实时报价 {len(live_codes)}/{len(codes)} 只，其余为参考')
                if active:
                    if references:
                        references = [row for row in references if row['code'] not in live_codes]
                    else:
                        missing_codes = [code for code in codes if code not in live_codes]
                        references = reference_watchlist(missing_codes, frame, now, load_daily=False, ipc_cache=ipc_cache)
                    if use_tdx and not loaded_daily and not nonstocks:
                        references = fill_reference_daily(references, now)
                if quotes and references:
                    references = merge_reference_quotes(references.copy(), quotes, current,
                                                        frame=frame if not nonstocks else None,
                                                        ipc_cache=ipc_cache if not nonstocks else None,
                                                        require_date=nonstocks and not active)
                if nonstocks:
                    if (active or after_close) and references and current.date() == day:
                        fetch_timeline = getattr(fetcher, 'fetch_market_timeline', None)
                        if fetch_timeline is not None:
                            previous_day = normalize_trade_date(cct.get_last_trade_date(day_text))
                            references = fill_fund_index_timelines(
                                references, roots, current, previous_day, fetch_timeline,
                                cancelled=lambda: generation != self._generation, after_close=after_close,
                                refresh=full_refresh,
                            )
                    if codes and generation == self._generation:
                        instrument_names.update((quote['code'], quote['name']) for quote in quotes
                                                if quote.get('code') and quote.get('name'))
                        missing_names = [code for code in codes if not instrument_names.get(code)]
                        lookup = getattr(fetcher or TDXRealtimeFetcher._instance, 'get_market_security_names', None)
                        if missing_names and lookup:
                            try:
                                instrument_names.update(lookup(missing_names))
                            except Exception:
                                logger.debug('ETF/指数名称补充失败', exc_info=True)
                basis = frame if frame is not None and not getattr(frame, 'empty', True) else None
                if (preview is not None and preview.reference and not errors and not live_rows
                        and len(preview_rows) == len(references)
                        and all(old is new for old, new in zip(preview_rows, references))):
                    result = preview
                else:
                    result = snapshot(live_rows + references, errors, reference=not live_rows, basis=basis)
            except Exception as exc:
                logger.exception('自选股刷新失败')
                result = _RefreshResult(generation, day, active, [], 0, 0, str(exc),
                                        use_tdx=use_tdx, job=job, session=session, nonstocks=nonstocks,
                                        tdx_quotes=tuple(previous_quotes), tdx_unconfirmed=frozenset(previous_unconfirmed))
            try:
                signal.finished.emit(result)
            except RuntimeError:
                pass
        try:
            threading.Thread(target=work, name='TdxWatchlistRefresh', daemon=True).start()
        except RuntimeError:
            self._refresh_jobs.pop(job_key, None)
            self._full_refresh_pending |= full_refresh
            logger.exception('启动自选监控刷新线程失败')
            self._set_status('刷新线程启动失败，等待重试')

    def _accept_result(self, result):
        now = datetime.now()
        session = quote_session(now) if self._session_active(now) else 0
        return (self._is_active_or_docked()
                and self._has_selection() and result.generation == self._generation
                and result.day == now.date() and result.session == session
                and result.active == bool(session)
                and result.nonstocks == self._nonstocks and result.use_tdx == self._use_tdx_quotes)

    def _on_preview(self, result):
        if self._accept_result(result):
            self._preview_generation = result.generation
            shown = self._displayed_rows()
            if not shown or (result.nonstocks and not result.active
                             and any(row.get('freshness') == '实时' for row in shown)):
                self._expire_quotes(result, datetime.now())
                self._present_result(result, loading=True)

    def _on_result(self, result):
        if result.job is not None:
            job_key = 'nonstocks' if result.nonstocks else result.use_tdx
            if self._refresh_jobs.get(job_key) is not result.job:
                return
            self._refresh_jobs.pop(job_key)
        if result.nonstocks != self._nonstocks or result.use_tdx != self._use_tdx_quotes:
            return
        pending = self._pending_refresh
        pending_ipc_only = self._pending_ipc_only
        self._pending_refresh = False
        self._pending_ipc_only = False
        if not self._is_active_or_docked() or not self._has_selection():
            return
        self._check_day()
        if not self._accept_result(result):
            self.refresh()
            return
        expired = self._expire_quotes(result, datetime.now())
        self._present_result(result, update_rows=(expired or self._last_result is None
                                                 or result.rows is not self._last_result.rows))
        if pending:
            self.refresh(ipc_only=pending_ipc_only)

    def _present_result(self, result, *, loading=False, update_rows=True):
        previous_rows = self._displayed_rows()
        self._last_result = result
        self._block_members = result.block_members
        latest_at = max(getattr(self.main_window, '_last_linkage_market_frame_at', 0.0),
                        self._latest_ipc_frame[1] if self._latest_ipc_frame else 0.0,
                        self._latest_ipc_full[1] if self._latest_ipc_full else 0.0)
        if result.frame_received_at >= latest_at:
            self._accumulate_ipc_cache(result.frame)
        if self._block_labels != result.block_labels:
            self._block_labels = result.block_labels
            for path, label in self._block_labels.items():
                action = self._block_actions.get(path)
                if action is not None:
                    filename = os.path.basename(path)
                    text = label if label == filename else f'{label} ({filename})'
                    action.setText(self.fontMetrics().elidedText(text, Qt.TextElideMode.ElideMiddle, 320))
        current = result.expression == self._expression()
        retained_count = 0
        if update_rows:
            rows = result.rows
            filtered = self.filter_enabled.isChecked()
            if filtered:
                matched_codes = set(result.evaluation.matches) | set(getattr(result.evaluation, 'reference_matches', ()))
                rows = [row for row in rows if current and row['code'] in matched_codes]
            shown = {row['code']: row for row in rows}
            incoming = {row['code']: row for row in result.rows}
            unread_paths = set(self._selected_paths()).difference(result.block_members)
            for old in previous_rows:
                if result.nonstocks and not result.active:
                    old = self._fund_off_hours_reference(old, result.day.isoformat())
                    if old is None:
                        continue
                code = old['code']
                row = incoming.get(code)
                if row is None:
                    incomplete = bool(result.error and (not result.total
                                      or unread_paths.intersection(old.get('block_paths', ()))))
                    if incomplete:
                        shown[code] = old
                    continue
                if not filtered and not self._has_valid_price(row) and self._has_valid_price(old):
                    shown[code] = old
            rows = list(shown.values())
            retained_count = 0
            self._replace_rows(rows)
        if loading:
            mode = '正在全量刷新 TDX 行情' if result.full_refresh else '正在初始化参考行情'
        elif result.error and not result.total:
            mode = '刷新失败，保留上次数据'
        elif result.reference:
            mode = '等待实时行情' if result.active else '非连续交易时段 · 参考行情'
        else:
            mode = '实时行情'
        if result.use_tdx and not result.nonstocks and not loading:
            usable_tdx = sum(row.get('source') in ('TDX', 'TDX参考')
                             and row.get('freshness') in ('实时', '参考')
                             and row.get('code') not in result.tdx_unconfirmed
                             for row in result.rows)
            mode = f'TDX报价 {usable_tdx}/{result.total} · ' + mode
            if 'TDX 未返回盘口' in result.error:
                mode = 'TDX 未返回盘口 · ' + mode
            elif 'TDX请求失败' in result.error:
                mode = 'TDX请求失败 · ' + mode
        elif result.full_refresh and not loading:
            mode = ('TDX 全量刷新 · ' if result.missing or result.error else 'TDX 全量刷新完成 · ') + mode
        tab_name = 'ETF/指数' if result.nonstocks else '股票'
        if result.nonstocks and not result.total and not result.error:
            self.setWindowTitle(f'TDX自选股监控 | 自选·{tab_name} (共 0 只)')
            self._set_status('选中板块中没有 ETF、场内基金或指数')
            return
        if result.nonstocks and not mode.startswith('TDX'):
            mode = 'TDX · ' + mode
        legacy_count = sum(len(block[3]) for block in result.blocks.values())
        legacy_status = f' · 已忽略 {legacy_count} 条北交所换码旧记录' if legacy_count else ''
        shown_cnt = self._model.rowCount()
        total_cnt = int(result.total or 0)
        if self.filter_enabled.isChecked() and shown_cnt != total_cnt:
            self.setWindowTitle(f'TDX自选股监控 | 自选·{tab_name} (过滤后 {shown_cnt} 只 / 共 {total_cnt} 只)')
        else:
            self.setWindowTitle(f'TDX自选股监控 | 自选·{tab_name} (共 {shown_cnt} 只)' if self.filter_enabled.isChecked() else f'TDX自选股监控 | 自选·{tab_name} (共 {total_cnt} 只)')
        status = f'{mode}{legacy_status} · 显示 {shown_cnt}/{total_cnt} 只'
        source_counts = {}
        for row in result.rows:
            source = row.get('source')
            if source:
                source_counts[source] = source_counts.get(source, 0) + 1
        if source_counts:
            status += ' · ' + ' / '.join(f'{source} {count}' for source, count in sorted(source_counts.items()))
        if not self.filter_enabled.isChecked():
            status += ' · 过滤关闭'
        if current:
            pending = len(result.evaluation.issues)
            reference_matches = len(getattr(result.evaluation, 'reference_matches', ()))
            if pending and pending == result.total:
                status += f' · {pending} 只待评估'
                if reference_matches:
                    status += f' · 参考行情条件命中 {reference_matches} 只'
            else:
                status += f' · 策略命中 {len(result.evaluation.matches)} 只'
                if pending:
                    status += f' · {pending} 只待策略数据'
                if reference_matches:
                    status += f' · 参考行情条件命中 {reference_matches} 只'
        else:
            status += ' · 策略更新中'
        if result.missing:
            status += f' · 缺行情 {result.missing} 只'
        if retained_count:
            status += f' · {retained_count} 只等待更新'
        if result.nonstocks and any(row.get('freshness') == '日期未知' for row in result.rows):
            status += ' · 部分报价缺交易日，策略结果按参考行情判定'
        if result.nonstocks:
            unnamed = sum(not row.get('name') for row in result.rows)
            if unnamed:
                status += f' · {unnamed} 个标的缺名称'
        if result.error:
            status += ' · ' + result.error
        if result.repair_notes:
            status += ' · ' + ' / '.join(result.repair_notes)
        if legacy_count:
            details = []
            for path, block in result.blocks.items():
                if block[3]:
                    codes = '、'.join(code[-6:] for code in block[3][:8])
                    details.append(f'{os.path.basename(path)}: {codes}' + ('等' if len(block[3]) > 8 else ''))
            status += ' · 旧码明细 ' + ' / '.join(details)
        self._set_status(status)
        if not loading:
            self._emit_watchlist_voice_alerts(result)

        # 🛡️ 数据刷新时就地平滑更新当前已打开的诊断窗口，不关窗、不抢焦点
        diagnostic = getattr(self, '_diagnostic_dialog', None)
        if diagnostic is not None:
            from PyQt6.sip import isdeleted
            if not isdeleted(diagnostic) and diagnostic.isVisible():
                active_code = getattr(diagnostic, 'code', None)
                if active_code:
                    active_row = next((r for r in result.rows if active_code in (r.get('code'), r.get('display_code'))), None)
                    if active_row is not None:
                        try:
                            from ats.tdx_watchlist_monitor import diagnose_watchlist_row
                            reports, issue = diagnose_watchlist_row(active_row, result.expression, result.evaluation)
                            if issue:
                                outcome = '待评估'
                                pending_flag = True
                            elif active_code in result.evaluation.matches or (reports and reports[0].get('ok') and not reports[0].get('pending')):
                                outcome = '符合 (参考行情)' if active_row.get('freshness') != '实时' else '符合'
                                pending_flag = False
                            else:
                                outcome = '符合' if reports[0]['ok'] else '不符合'
                                pending_flag = False
                            source_label = active_row.get("source_display", active_row.get("source", "缺失"))
                            header = (f'策略判定 {outcome}\n行情来源 {source_label}'
                                      f' · 交易日 {active_row.get("trade_date", "未知")} · {active_row.get("freshness", "待行情")}'
                                      f'\n行情时间 {active_row.get("ticktime") or "未提供"}')
                            if active_row.get('indicator_time'):
                                header += f'\nIPC 指标时间 {active_row["indicator_time"]}'
                            if issue:
                                header += '\n' + issue
                            diagnostic.update_content(active_row, header, reports, pending=pending_flag)
                        except Exception:
                            logger.debug('自动更新诊断窗口失败', exc_info=True)

    def _replace_rows(self, rows):
        self._unfiltered_rows = rows
        self._unfiltered_nonstocks = self._nonstocks
        if self._sector_filter:
            sector, path = self._sector_filter
            rows = [row for row in rows if (path in row.get('block_paths', ()) if path
                                            else self._belongs_to_sector(row, sector))]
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

    def _get_columns(self, *, nonstocks=None):
        if nonstocks is None:
            nonstocks = self._nonstocks
        columns = [('代码', 'code'), ('名称', 'name'), ('涨幅%', 'pct'), ('现价', 'price'),
                   ('开盘', 'open'), ('最低', 'low'), ('最高', 'high'), ('昨收', 'last_close'),
                   ('来源', 'source'), ('自选板块', 'watchlist'), ('交易日', 'trade_date'), ('行情状态', 'freshness')]
        if nonstocks:
            return columns + [('市场', 'market_name'), ('成交量(手)', 'volume'), ('成交额(亿)', 'amount')]
        configured = getattr(cct, 'ats_col', []) or getattr(cct.CFG, 'ats_col', []) or []
        column_map = getattr(cct, 'vis_column_map', {}) or {}
        used = {key for _, key in columns}
        for key in configured:
            key = str(key).strip()
            if key and key not in used:
                columns.append((column_map.get(key, key), key))
                used.add(key)
        if 'tdx_structure' not in used:
            columns.append(('主升浪结构', 'tdx_structure'))
        label = VELOCITY_MODES.get(self.velocity_mode.currentData(), '')
        if 'tdx_velocity_pct' not in used:
            columns.append((f'{label}涨速%' if label and self.velocity_mode.currentData() else 'TDX涨速%',
                            'tdx_velocity_pct'))
        for lbl_c, key_c in (
            ('赛马阶段', 'tdx_sprint_stage'),
            ('赛马分', 'tdx_sprint_score'),
            ('距压力%', 'tdx_pressure_gap'),
        ):
            if key_c not in used:
                columns.append((lbl_c, key_c))
        return columns

    def _row_at(self, index):
        return self._model.rows[index.row()] if index.isValid() else None

    def _diagnose_from_input(self):
        row = self._row_at(self.table.currentIndex()) or {}
        code = self.diagnostic_code.text().strip() or row.get('code', '')
        self._diagnose_stock(code)

    def _diagnose_stock(self, code):
        if not (re.fullmatch(r'[0-9]{1,6}', code) or (self._nonstocks and re.fullmatch(r'[012][0-9]{6}', code))):
            self._set_status('请输入代码，或选择一行后点击诊断')
            return
        code = code.zfill(6)
        self._check_market()
        result = self._last_result
        if result is not None and result.nonstocks == self._nonstocks and result.expression != self._expression():
            result = self._reevaluate_current_result() or result
        if result is None or result.nonstocks != self._nonstocks:
            self._set_status('当前暂无可用行情数据，等待刷新后可诊断')
            return
        row = next((row for row in result.rows if code in (row['code'], row.get('display_code'))), None)
        if row is None:
            self._set_status(f'{code} 不在当前选中板块的行情快照内')
            return
        self._diagnostic_request += 1
        request = self._diagnostic_request
        signal = self._result
        self._set_status(f'正在诊断 {code}')

        def work():
            try:
                reports, issue = diagnose_watchlist_row(row, result.expression, result.evaluation)
                signal.diagnostic_ready.emit((request, row, reports, issue))
            except RuntimeError:
                pass
            except Exception:
                logger.exception('诊断 %s 的自选策略失败', code)

        try:
            threading.Thread(target=work, name='TdxWatchlistDiagnosis', daemon=True).start()
        except RuntimeError:
            self._set_status(f'{code} 诊断线程启动失败，请重试')

    def _show_diagnostic(self, payload):
        request, row, reports, issue = payload
        if request != self._diagnostic_request or self._closed or not self.isVisible():
            return
        result = self._last_result
        if result is None or result.nonstocks != self._nonstocks:
            return
        from PyQt6.sip import isdeleted

        if issue:
            outcome = '待评估'
            pending_flag = True
        elif reports and reports[0].get('ok') and not reports[0].get('pending'):
            outcome = '符合 (参考行情)' if row.get('freshness') != '实时' else '符合'
            pending_flag = False
        else:
            outcome = '符合' if reports[0]['ok'] else '不符合'
            pending_flag = False
        source_label = row.get("source_display", row.get("source", "缺失"))
        header = (f'策略判定 {outcome}\n行情来源 {source_label}'
                  f' · 交易日 {row.get("trade_date", "未知")} · {row.get("freshness", "待行情")}'
                  f'\n行情时间 {row.get("ticktime") or "未提供"}')
        if row.get('indicator_time'):
            header += f'\nIPC 指标时间 {row["indicator_time"]}'
        if issue:
            header += '\n' + issue

        previous = getattr(self, '_diagnostic_dialog', None)
        if previous is not None and not isdeleted(previous):
            previous.close()

        self._diagnostic_dialog = _WatchlistDiagnosticDialog(self, row, header, reports, pending=pending_flag)
        self._diagnostic_dialog.show()
        self._diagnostic_dialog.raise_()
        if self.isActiveWindow():
            self._diagnostic_dialog.activateWindow()

    @staticmethod
    def _market_sector(row):
        from stock_logic_utils import extract_meaningful_sectors, get_most_valuable_sector

        fields = {key: row.get(key) for key in _SECTOR_FIELDS if isinstance(row.get(key), str)}
        primary = extract_meaningful_sectors(fields.get('sector'))
        if len(primary) == 1:
            return primary[0]
        industries = extract_meaningful_sectors(fields.get('industry'))
        if industries:
            return industries[0]
        concepts = ';'.join(fields.get(key, '') for key in ('sector', 'category', 'concept'))
        return get_most_valuable_sector(concepts, default='')

    @staticmethod
    def _belongs_to_sector(row, sector):
        return any(label.strip() == sector
                   for key in _SECTOR_FIELDS if isinstance(row.get(key), str)
                   for label in _SECTOR_SEPARATOR.split(row[key]))

    def _sector_at(self, row, index):
        sector = self._market_sector(row)
        block_paths = row.get('block_paths', ())
        if block_paths and (not sector or self._model.columns[index.column()][1] == 'watchlist'):
            path = block_paths[0]
            return self._block_labels.get(path, os.path.basename(path)), path
        return sector, None

    def _apply_sector_filter(self, selection):
        self._sector_filter = selection
        self.clear_sector_button.setVisible(selection is not None)
        if selection:
            self.clear_sector_button.setToolTip('当前仅显示 ' + selection[0])
        self._replace_rows(self._unfiltered_rows)

    def _clear_sector_filter(self):
        self._apply_sector_filter(None)

    def _open_sector(self, sector, path):
        members = self._block_members.get(path) if path else None
        open_sector = getattr(self.main_window, 'on_sector_clicked', None)
        if open_sector and (not path or members):
            open_sector(sector, member_codes=members)

    def _show_stock_menu(self, pos):
        index = self.table.indexAt(pos)
        row = self._row_at(index) or {}
        sector, path = self._sector_at(row, index) if row else ('', None)
        menu = self._build_stock_menu(row, sector, path)
        popup_pos = self.table.viewport().mapToGlobal(pos)
        screen = QGuiApplication.screenAt(popup_pos) or self.screen()
        width = min(440, screen.availableGeometry().width() - 16) if screen is not None else 440
        menu.setMaximumWidth(max(1, width))
        menu.setToolTipsVisible(True)
        menu.ensurePolished()
        metrics = menu.fontMetrics()
        for action in menu.actions():
            text = action.text()
            label = metrics.elidedText(text, Qt.TextElideMode.ElideMiddle, max(1, width - 64))
            if label != text:
                action.setToolTip(text)
                action.setText(label)
        try:
            menu.exec(popup_pos)
        finally:
            menu.deleteLater()

    def _build_stock_menu(self, row, sector, path):
        menu = QMenu(self)
        menu.setObjectName('watchlistStockMenu')
        code = row.get('code')
        if self._nonstocks:
            if code:
                menu.addAction('复制代码', lambda: self._copy_stock_code(row['display_code']))
                menu.addAction('诊断所选标的', lambda: self._diagnose_stock(code))
                self._add_remove_stock_actions(menu, row)
            if path:
                menu.addAction(f'在列表中仅筛选【{sector}】', lambda: self._apply_sector_filter((sector, path)))
            if self._sector_filter:
                menu.addAction('清除板块筛选', self._clear_sector_filter)
            self._add_skipped_record_actions(menu)
            menu.addAction('全量刷新', self._refresh_all)
            return menu
        name = row.get('name') or ''
        target = f'{name} ({code})' if name else str(code)
        if code:
            menu.addAction(f'📋 复制股票代码 {target}', lambda: self._copy_stock_code(code))
            menu.addAction('🔍 诊断所选个股', lambda: self._diagnose_stock(code))
            self._add_remove_stock_actions(menu, row)
            menu.addSeparator()
            pipe_action = menu.addAction(f'⚡ 发送到异动联动 {code}', lambda: self._send_pipe_linkage(row))
            pipe_action.setEnabled(not self._pipe_busy)
            menu.addAction(f'📈 打开 {target} SBC 通道走势图 (R)',
                           lambda: self.main_window.open_sbc_for_stock(code, name))
            menu.addAction(f'🔍 查看 {target} 个股详情',
                           lambda: self.main_window.on_stock_clicked(code, name, {}))
            menu.addAction(f'🎯 发送到新股次新超短检测工具 ({code})', lambda: self._send_to_ipo(code, name))
            menu.addAction(f'🧬 调出 {name or code} DNA 特征审计报告',
                           lambda: self.main_window._run_dna_audit_batch({code: name}))
            menu.addSeparator()
            try:
                from global_favorites import GlobalFavoriteManager
                is_favorite = GlobalFavoriteManager().is_favorite_stock(code)
                favorite_text = '❌ 取消全系统重点关注' if is_favorite else '⭐ 设为全系统重点关注'
                menu.addAction(f'{favorite_text} {target}', lambda: self._toggle_global_favorite(code, name))
            except Exception:
                logger.exception('读取 %s 全系统关注状态失败', code)
                menu.addAction('全系统重点关注暂不可用').setEnabled(False)
            pin_text = '⭐ 取消自选监控专属置顶' if code in self._model.pinned_codes else '⭐ 设为自选监控专属置顶'
            menu.addAction(f'{pin_text} {target}', lambda: self._toggle_pin(code))
            try:
                from ats.alert_notifier import AlertAckManager
                ack_st = AlertAckManager.get_instance().get_status(code)
                if ack_st.get('mode') == 'muted':
                    menu.addAction(f'🔊 恢复今日语音播报 {target}', lambda: self._ack_unmute_stock(code, name))
                else:
                    menu.addAction(f'✅ 确认知晓·今日不再播报 {target}', lambda: self._ack_mute_stock(code, name))
                menu.addAction(f'👀 继续观察（10分钟后或恶化再提醒） {target}', lambda r=dict(row): self._ack_observe_stock(r))
            except Exception:
                pass
            menu.addSeparator()
        if sector:
            menu.addAction(f'📊 查看【{sector}】板块成分股明细', lambda: self._open_sector(sector, path))
            menu.addAction(f'🔍 在列表中仅筛选【{sector}】', lambda: self._apply_sector_filter((sector, path)))
            menu.addSeparator()
        if self._sector_filter:
            menu.addAction('清除板块筛选', lambda: self._apply_sector_filter(None))
        self._add_skipped_record_actions(menu)
        menu.addAction('🔥 打开每日涨停天梯看板', lambda: self.main_window.open_daily_limit_up_analyzer())
        menu.addAction('📊 打开板块雷达', lambda: self.main_window.open_hot_sector_leaderboard())
        menu.addAction('🔄 打开主线回踩深挖', lambda: self.main_window.open_sector_rotation_miner())
        if not code:
            menu.addSeparator()
            menu.addAction('🔄 手动刷新自选监控数据', self.refresh)
        return menu

    def _add_remove_stock_actions(self, menu, row):
        paths = tuple(dict.fromkeys(row.get('block_paths', ())))
        if not paths:
            return
        submenu = menu.addMenu('从自选板块移除此证券')
        submenu.setEnabled(not self._editing_block)
        for block_path in paths:
            label = self._block_labels.get(block_path, os.path.basename(block_path))
            filename = os.path.basename(block_path)
            text = label if label == filename else f'{label} ({filename})'
            action = submenu.addAction(text, lambda checked=False, p=block_path, c=row['code']:
                                       self._remove_stock_from_block(p, c))
            action.setToolTip(block_path)

    def _add_skipped_record_actions(self, menu):
        if self._last_result is None:
            return
        groups = []
        for path in self._selected_paths():
            block = self._last_result.blocks.get(path)
            records = tuple(dict.fromkeys((*block[2], *block[3]))) if block else ()
            if records:
                groups.append((path, records))
        if not groups:
            return
        submenu = menu.addMenu('从板块移除已跳过的原始记录')
        submenu.setEnabled(not self._editing_block)
        for path, records in groups:
            name = self._block_labels.get(path, os.path.basename(path))
            board = submenu.addMenu(f'{name} ({os.path.basename(path)})' if name != os.path.basename(path) else name)
            board.setToolTip(path)
            for record in records:
                label = self.fontMetrics().elidedText(record, Qt.TextElideMode.ElideMiddle, 240)
                action = board.addAction(label, lambda checked=False, p=path, value=record:
                                         self._remove_stock_from_block(p, value, raw=True))
                action.setToolTip(record)

    def _copy_stock_code(self, code):
        QApplication.clipboard().setText(code)
        self._set_status(f'已复制代码 {code}')

    def _toggle_global_favorite(self, code, name):
        from ats.ui.favorite_actions import submit_favorite_action
        submit_favorite_action(self, 'toggle_favorite_stock_result', code,
                               success_message=f'【{name or code}】关注状态已保存')

    def _toggle_pin(self, code):
        pins = self._model.pinned_codes ^ {code}
        if self._save_config({'tdx_watchlist_pinned_codes': sorted(pins)}):
            self._model.pinned_codes = pins
            self._replace_rows(self._unfiltered_rows)

    def _send_to_ipo(self, code, name):
        from ats.ui.ipo_detector_ipc import send_stock_to_ipo_detector
        try:
            accepted = send_stock_to_ipo_detector(code, name)
        except Exception:
            logger.exception('发送 %s 到次新超短检测工具失败', code)
            accepted = False
        self._set_status(f'已发送 {code} 到次新超短检测工具' if accepted else f'次新超短检测工具发送失败 · {code}')

    def _queue_linkage(self, index):
        row = self._row_at(index)
        if row and row.get('code') and self.isVisible():
            self._pending_linkage = (row['code'], row.get('name', ''))
            self.linkage_timer.start()

    def _dispatch_linkage(self):
        selection, self._pending_linkage = self._pending_linkage, None
        if not selection or not self.isVisible() or self.isMinimized():
            return
        if self._nonstocks:
            targets = dispatch_ats_external_linkage(selection[0], widget=self.main_window, tdx_block_code=True)
            if not targets.get('tdx'):
                self._set_status('通达信联动未开启')
            return
        link = getattr(self.main_window, 'link_stock', None)
        if link:
            link(*selection)

    def _open_sbc(self, index):
        if self._nonstocks:
            return
        row = self._row_at(index)
        open_chart = getattr(self.main_window, 'open_sbc_for_stock', None)
        if row and open_chart:
            open_chart(row['code'], row.get('name', ''))

    def _open_current_sbc(self):
        self._open_sbc(self.table.currentIndex())

    def _open_row(self, index):
        row = self._row_at(index)
        if self._nonstocks:
            if row:
                self._diagnose_stock(row['code'])
            return
        if row and self._model.columns[index.column()][1] == 'watchlist' and row.get('block_paths'):
            self._open_sector(*self._sector_at(row, index))
        else:
            self._open_sbc(index)

    def _send_pipe_linkage(self, row):
        if self._pipe_busy or not row.get('code'):
            return
        self._pipe_busy = True
        code, name = row['code'], row.get('name', '')
        now = datetime.now()
        result = self._last_result
        current = None
        if result is not None and result.nonstocks == self._nonstocks:
            current = next((item for item in result.rows if item is row or item.get('code') == code), None)
        quote = dict(current) if current is not None and self._has_valid_price(current) else None
        signal = self._result

        def send():
            accepted = False
            try:
                from data_utils import send_code_via_pipe

                payload = dict(code=code, name=name, high='0.0', lastp1d='0.0', percent=0.0, price=0.0, volume=0)
                if quote is not None:
                    payload.update(high=str(quote['high']), lastp1d=str(quote['last_close']),
                                   percent=float(quote['pct']), price=float(quote['price']))
                    try:
                        payload['volume'] = int(quote.get('vol', quote.get('volume', 0)))
                    except (TypeError, ValueError, OverflowError):
                        payload['volume'] = 0
                accepted = send_code_via_pipe(payload, logger=logger)
            except Exception:
                logger.exception('发送 %s 到异动联动失败', code)
            try:
                signal.linkage_finished.emit(code, accepted)
            except RuntimeError:
                pass

        try:
            threading.Thread(target=send, name='TdxWatchlistLinkage', daemon=True).start()
        except RuntimeError:
            self._on_pipe_linkage_finished(code, False)

    def _on_pipe_linkage_finished(self, code, accepted):
        self._pipe_busy = False
        if self.isVisible():
            self._set_status(f'已发送 {code} 到异动联动' if accepted else f'异动联动发送失败 · {code}')

    def _apply_top(self, checked):
        with QSignalBlocker(self.chk_on_top):
            self.chk_on_top.setChecked(checked)
        if self._applied_on_top == checked:
            return
        self._applied_on_top = checked
        set_seamless_stay_on_top(self, checked)
        self._magnetic_dock.on_stays_on_top_changed(checked)
        if checked:
            self.snap_timer.stop()
            self.hover_timer.stop()

    def _top_changed(self, checked):
        self._apply_top(checked)
        self._save_config({'tdx_watchlist_stays_on_top': checked})

    def moveEvent(self, event):
        super().moveEvent(event)
        if os.name != 'nt' and self.isVisible() and not (self.is_hidden_state or self.stays_on_top):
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
                    if not self.stays_on_top:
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
        self._restoring_from_dock = bool(getattr(self, '_dock_restoring_from_handle', False))
        rows = self._displayed_rows()
        if rows and not self._has_initialized_off_hours_data():
            if self._session_active(datetime.now()):
                self._set_status('正在后台同步最新行情，沿用上次有效数据')
        if not self.stays_on_top and (self.anchor_edge or self.is_hidden_state):
            self.hover_timer.start()
        self._update_polling()
        self._open_timer.start(0)
        self.window_state_changed.emit()

    def changeEvent(self, event):
        super().changeEvent(event)
        if event.type() == QEvent.Type.WindowStateChange:
            self.window_state_changed.emit()

    def _finish_open(self):
        from_dock = bool(getattr(self, '_restoring_from_dock', False))
        self._restoring_from_dock = False
        self._apply_top(self.stays_on_top)
        if self._strategy_source != _LOCAL_STRATEGIES and not self.edit_timer.isActive():
            options = self._history_strategies(self._strategy_source)
            if options != self._shown_strategy_options:
                self._show_strategy_group(self._strategy_source, options)
                self._apply_strategy_text()
        if self._has_initialized_off_hours_data():
            if self._last_result.expression != self._expression():
                self._reevaluate_current_result()
            else:
                self._present_result(self._last_result, update_rows=False)
            return
        now = datetime.now()
        result = self._last_result
        same_session_ready = (
            result is not None and bool(result.rows) and result.day == now.date()
            and result.nonstocks == self._nonstocks and result.use_tdx == self._use_tdx_quotes
            and set(result.block_members) == set(self._selected_paths())
        )
        if from_dock and same_session_ready:
            if self._session_active(now) and not self._busy:
                self.refresh(poll=True)
            return
        self._request_tdx_ipc_baseline()
        if not self._busy:
            self.refresh()

    def hideEvent(self, event):
        super().hideEvent(event)
        self._open_timer.stop()
        self.linkage_timer.stop()
        self._pending_linkage = None
        if self.edit_timer.isActive():
            self.edit_timer.stop()
            self._finish_strategy_edit()
            self._apply_strategy_text()
        self.snap_timer.stop()
        dock_hiding = bool(getattr(self, '_dock_hiding_to_handle', False) or self.is_hidden_state)
        if dock_hiding and not self._closed:
            self._update_polling()
        else:
            self.ipc_refresh_timer.stop()
            self.timer.stop()
            self.day_timer.stop()
            self._generation += 1
            self._pending_refresh = False
            self._full_refresh_pending = False
            self._ipc_full_deadline = 0.0
            self._ipc_sync_status = ''
            self._monitor_session = None
        self.window_state_changed.emit()

    def closeEvent(self, event):
        if self._closed:
            super().closeEvent(event)
            return
        for index in range(self._quote_pages.count()):
            table = self._quote_pages.widget(index)
            if hasattr(table, 'save_header_state'):
                table.save_header_state(sync=False)
        restore_on_startup = self.is_open_for_restore() and getattr(self.main_window, '_is_closing', False)
        self._closed = True
        try:
            from ats.alert_notifier import AlertAckManager
            if hasattr(self, '_ack_listener'):
                AlertAckManager.get_instance().remove_listener(self._ack_listener)
        except Exception:
            pass
        self._generation += 1
        self._invalidate_diagnosis()
        self._save_options()
        self.timer.stop()
        self.day_timer.stop()
        self._open_timer.stop()
        self.ipc_refresh_timer.stop()
        self.edit_timer.stop()
        self._finish_strategy_edit()
        self._apply_strategy_text()
        self.snap_timer.stop()
        self.hover_timer.stop()
        rect = self.window_restore_geometry()
        self._save_config({'tdx_watchlist_window_state': {
            'x': rect.x(), 'y': rect.y(), 'width': rect.width(), 'height': rect.height(),
            'compact_geometry': True,
            'is_open': restore_on_startup,
            'is_hidden_state': self.is_hidden_state,
            'is_maximized': self.isMaximized(),
            'anchor_edge': self._magnetic_dock.get_anchor_edge(),
            'stays_on_top': self.stays_on_top,
        }, 'tdx_watchlist_stays_on_top': self.stays_on_top})
        self._magnetic_dock.on_window_closed()
        self.is_hidden_state = False
        self.window_state_changed.emit()
        super().closeEvent(event)
