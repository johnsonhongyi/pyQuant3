# -*- coding: utf-8 -*-
"""
ATS Favorite Panel ("⭐ 重点关注" 专属 Tab 页面)
一键直达重点关注股票、最近强势标的及底层全量监控特征。

核心功能:
1. 阶段一 (冷启动/无 IPC 推送): 读取 GlobalFavoriteManager + 本地缓存，秒级展示基础关注清单。
2. 阶段二 (收到 IPC 实盘推送): 实时高密更新价格、涨幅、波段状态、MA20 偏离度、DFF、Rank 等底层监控列。
3. 阶段三 (超短特异赛马与温度周期去弱留强): 融合 SBC 多日分时缓存与全底层异动，高亮标识
   【👑 特异加速·留强】、【🏇 赛马突然冒头】、【🌱 阶段特异蓄势】与【⚠️ 过热未加速·出局】。
4. 提供双击图表联动、右键发送异动联动与关注管理。
"""

from PyQt6.QtWidgets import QWidget, QVBoxLayout, QHBoxLayout, QLabel, QLineEdit, QPushButton
from PyQt6.QtCore import Qt, pyqtSignal, QSize, QTimer
from PyQt6.QtGui import QColor, QFont
from functools import cmp_to_key
import os
import json
import datetime
import time
import logging

from ats.ui.base_table import BaseATSTableWidget
from ats.ui.styles import (
    COLOR_UP, COLOR_DOWN, COLOR_INFO, setup_header_persistence,
    NumericTableWidgetItem, load_config_node, save_config_node, parse_bool_config
)

logger = logging.getLogger("FavoritePanel")

PERSIST_KEY_FAV_FILTER = "ats_fav_tab_filter_enabled"
PERSIST_KEY_FAV_HORSE_FILTER = "ats_fav_horse_race_filter_enabled"

FONT_BOLD = QFont("Microsoft YaHei", -1, QFont.Weight.Bold)
COLOR_GREEN = QColor("#00FF88")
COLOR_GOLD = QColor("#FFD700")
COLOR_CYAN = QColor("#00E5FF")
COLOR_RED = QColor("#FF4444")
COLOR_ORANGE = QColor("#FF9800")
COLOR_GRAY = QColor("#E2E2E5")
COLOR_FAV_BG = QColor("#1F2D1F")
COLOR_DEFAULT_BG = QColor("#121214")
COLOR_UP_Q = QColor(COLOR_UP)
COLOR_DOWN_Q = QColor(COLOR_DOWN)


class FavoriteTableItem(NumericTableWidgetItem):
    """Cache the comparison fields for the favorite table's full-result sort."""

    def __init__(self, value):
        super().__init__(value)
        self._sort_text = value
        self._sort_value = self._raw_value
        self._sort_empty = self._is_empty()

    def setText(self, value):
        if value != self._sort_text:
            self._sort_text = value
            self._sort_value = self._extract_clean_value(value)
            self._sort_empty = self._sort_value is None
        super().setText(value)

    def __lt__(self, other):
        if not isinstance(other, FavoriteTableItem):
            return super().__lt__(other)
        if self._sort_empty != other._sort_empty:
            descending = self.tableWidget().horizontalHeader().sortIndicatorOrder() == Qt.SortOrder.DescendingOrder
            return self._sort_empty if descending else other._sort_empty
        a, b = self._sort_value, other._sort_value
        if not self._sort_empty and a != b:
            return a < b if type(a) is type(b) else str(a) < str(b)
        return self._sort_text < other._sort_text


def get_ats_extra_cols():
    """获取 ats_col 排除已有固定列后的自定义追加列"""
    try:
        from JohnsonUtil import commonTips as cct
        cfg_cols = getattr(cct, 'ats_col', []) or getattr(cct.CFG, 'ats_col', []) or []
    except Exception:
        cfg_cols = ['ch_bc2']

    BASE_EXCLUDE = {
        'code', 'name', 'price', 'close', 'trade', 'state', 'deviation',
        'limit_ups', 'position', 'first_seen', 'priority', 'dff', 'rank',
        'dff2', 'dff3', 'rs', 'resonance', 'reason'
    }
    extra = []
    seen = set(BASE_EXCLUDE)
    for c in cfg_cols:
        c_str = str(c).strip()
        if c_str and c_str.lower() not in seen:
            extra.append(c_str)
            seen.add(c_str.lower())
    return extra


def get_ats_table_headers(extra_cols=None, base_day: int = 1):
    """获取与 SwingStateTable 100% 严格对齐的标准表头 (支持动态多日基准 DFF 标签)"""
    if extra_cols is None:
        extra_cols = get_ats_extra_cols()
    dff_label = f"DFF({base_day}D)" if base_day > 1 else "DFF"
    base_pre = [
        "股票代码", "股票名称", "当前价", "波段状态", "MA20 偏离", "连板数", "推荐仓位",
        "首次发现", "优先级", dff_label, "Rank", "DFF2", "DFF3", "大盘偏离", "大盘共振"
    ]
    extra_headers = [c.upper() for c in extra_cols]
    return base_pre + extra_headers + ["推荐理由"]


class FavoritePanel(QWidget):
    """⭐ 重点关注(基础重点) 专属看板页"""

    stock_selected = pyqtSignal(str, str, dict)  # code, name, context_info
    stock_double_clicked = pyqtSignal(str, str)  # code, name (双击直通 SBC)
    dragon_monitor_requested = pyqtSignal()

    def minimumSizeHint(self) -> QSize:
        # 允许中间面板极致弹性缩放，绝不撑大主窗口或挤压左右侧分割条
        return QSize(150, 100)

    def __init__(self, parent=None):
        super().__init__(parent)
        self.extra_cols = get_ats_extra_cols()
        self._favorite_items = {}
        self._favorite_fill = None
        self._favorite_pending_rows = None
        self._favorite_fill_timer = QTimer(self)
        self._favorite_fill_timer.setSingleShot(True)
        self._favorite_fill_timer.timeout.connect(self._continue_favorite_fill)

        # 🎯 策略过滤持久化开关 (专属独立持久化，默认关闭)
        saved_filter = load_config_node(PERSIST_KEY_FAV_FILTER, load_config_node("ats_tab_filter_enabled", False))
        self.filter_enabled = parse_bool_config(saved_filter, default=False)

        # 🏇 特异赛马去弱留强快筛开关 (默认关闭，展示全量重点关注)
        saved_horse = load_config_node(PERSIST_KEY_FAV_HORSE_FILTER, False)
        self.horse_filter_enabled = parse_bool_config(saved_horse, default=False)

        self.pct_base_day: int = int(load_config_node("ats_pct_base_day", 1))

        self._init_ui()

    def _init_ui(self):
        layout = QVBoxLayout(self)
        layout.setContentsMargins(5, 5, 5, 5)
        layout.setSpacing(6)

        # Header bar
        header = QHBoxLayout()
        title = QLabel("⭐ 重点关注 (基础重点与底层监控)")
        title.setStyleSheet("font-weight: bold; color: #ffd700; font-size: 11pt;")
        header.addWidget(title)

        self.count_label = QLabel("共 0 只标的")
        self.count_label.setStyleSheet("color: #888888; font-size: 9pt;")
        header.addWidget(self.count_label)

        self.linkage_context_label = QLabel("共享证据：等待快照")
        self.linkage_context_label.setStyleSheet("color: #9aa7b5; font-size: 8pt;")
        self.linkage_context_label.setToolTip("只读题材、人气与天梯上下文；不参与交易准入或执行。")
        header.addWidget(self.linkage_context_label)
        header.addStretch()

        # 🏇 特异赛马(去弱留强)快筛开关按钮
        self.btn_horse_filter = QPushButton()
        self._update_horse_button_ui()
        self.btn_horse_filter.clicked.connect(self.toggle_horse_filter_state)
        header.addWidget(self.btn_horse_filter)

        # 🎯 策略过滤持久化开关按钮
        self.btn_toggle_filter = QPushButton()
        self._update_filter_button_ui()
        self.btn_toggle_filter.clicked.connect(self.toggle_filter_state)
        header.addWidget(self.btn_toggle_filter)

        self.search_input = QLineEdit()
        self.search_input.setPlaceholderText("过滤重点代码/名称...")
        self.search_input.setMaximumWidth(160)
        self.search_input.setStyleSheet("background-color: #1a1a22; border: 1px solid #333; border-radius: 4px; padding: 2px 5px;")
        self.search_input.textChanged.connect(self._on_search_changed)
        header.addWidget(self.search_input)

        layout.addLayout(header)

        # BaseATSTableWidget
        self.table = BaseATSTableWidget(self)
        # 视口深暗黑底色设置，确保局部重绘与列宽调整时干净擦除旧图元，杜绝重影与白闪
        self.table.viewport().setStyleSheet("background-color: #121218; border: none;")
        self.table.setStyleSheet("QTableWidget { background-color: #121218; border: none; }")

        headers = get_ats_table_headers(self.extra_cols, base_day=self.pct_base_day)
        self.table.setColumnCount(len(headers))
        self.table.setHorizontalHeaderLabels(headers)

        default_widths = [90, 100, 90, 110, 110, 90, 100, 110, 75, 60, 50, 60, 60, 75, 75] + [70] * len(self.extra_cols) + [250]
        self.table.setup_persistence(
            config_key="ats_swing_table_state_v2",
            default_widths=default_widths,
            max_widths={len(headers) - 1: 350}
        )

        self.table.horizontalHeader().sortIndicatorChanged.connect(
            lambda *_: self._apply_row_visibility()
        )
        self.table.itemDoubleClicked.connect(self._on_double_clicked)
        layout.addWidget(self.table)

        # 启动时若无推送，立即加载基础重点关注股票清单
        self.load_initial_favorites()

    def set_pct_base_day(self, base_day: int):
        """动态切换涨跌幅基准日并即时更新表头"""
        self.pct_base_day = max(1, int(base_day))
        headers = get_ats_table_headers(self.extra_cols, base_day=self.pct_base_day)
        if self.table.columnCount() == len(headers):
            self.table.setHorizontalHeaderLabels(headers)

    def set_linkage_context(self, text):
        if hasattr(self, "linkage_context_label"):
            self.linkage_context_label.setText(str(text or "共享证据：等待快照"))

    def load_initial_favorites(self):
        """冷启动/无 IPC 推送时：从 GlobalFavoriteManager 加载重点关注基础列表"""
        try:
            from global_favorites import GlobalFavoriteManager
            from sys_utils import resolve_stock_name
            fav_mgr = GlobalFavoriteManager()
            fav_stocks = fav_mgr.get_favorite_stocks()
            if not fav_stocks:
                return

            rows = []
            extra_cols = getattr(self, 'extra_cols', [])
            extra_fallback = ['--'] * len(extra_cols)

            for code in sorted(fav_stocks):
                code_clean = str(code).strip().zfill(6)
                name = resolve_stock_name(code_clean, cached_only=True) or "重点标的"
                fav_date = fav_mgr.get_favorite_stock_date(code_clean) or "--"

                row = (
                    code_clean, name, "--", "重点关注", "--", "--", "观察",
                    fav_date, "--", "--", "--", "--", "--", "--", "普通",
                    *extra_fallback,
                    "行情待获取"
                )
                rows.append(row)

            if rows:
                self._favorite_initial_rows = rows
        except Exception:
            pass

    def toggle_horse_filter_state(self):
        """切换特异赛马(去弱留强)快筛状态"""
        self.horse_filter_enabled = not getattr(self, 'horse_filter_enabled', False)
        save_config_node(PERSIST_KEY_FAV_HORSE_FILTER, bool(self.horse_filter_enabled))
        self._update_horse_button_ui()
        self._apply_row_visibility()

    def _update_horse_button_ui(self):
        if not hasattr(self, 'btn_horse_filter'):
            return
        if getattr(self, 'horse_filter_enabled', False):
            self.btn_horse_filter.setText("🏇 特异赛马 (开)")
            self.btn_horse_filter.setStyleSheet("""
                QPushButton {
                    background-color: #38240c;
                    color: #ffd700;
                    font-weight: bold;
                    border: 1.5px solid #ffd700;
                    border-radius: 3px;
                    padding: 2px 8px;
                    font-size: 8.5pt;
                }
                QPushButton:hover {
                    background-color: #ffd700;
                    color: #000000;
                }
            """)
            self.btn_horse_filter.setToolTip(
                "当前状态：【已开启】仅显示具备连续杀跌小级别企稳异动、盘中赛马冒头或过热未加速出局警示的重点标的"
            )
        else:
            self.btn_horse_filter.setText("🏇 特异赛马 (关)")
            self.btn_horse_filter.setStyleSheet("""
                QPushButton {
                    background-color: #222228;
                    color: #9aa7b5;
                    font-weight: bold;
                    border: 1px solid #44444f;
                    border-radius: 3px;
                    padding: 2px 8px;
                    font-size: 8.5pt;
                }
                QPushButton:hover {
                    background-color: #33333d;
                    color: #ffd700;
                    border-color: #ffd700;
                }
            """)
            self.btn_horse_filter.setToolTip(
                "点击开启【🏇 特异赛马(去弱留强)】快筛：聚焦连杀小企稳高开加速、赛马冒头及过热未加速出局标的"
            )

    def toggle_filter_state(self):
        """切换策略公式过滤状态并专属独立持久化"""
        self.filter_enabled = not self.filter_enabled
        save_config_node(PERSIST_KEY_FAV_FILTER, bool(self.filter_enabled))
        self._update_filter_button_ui()
        self._apply_row_visibility()

    def _update_filter_button_ui(self):
        """更新策略过滤按钮的高亮与状态文案"""
        if getattr(self, 'filter_enabled', False):
            self.btn_toggle_filter.setText("🎯 策略过滤 (开)")
            self.btn_toggle_filter.setStyleSheet("""
                QPushButton {
                    background-color: #1a3322;
                    color: #00ff88;
                    font-weight: bold;
                    border: 1.5px solid #00ff88;
                    border-radius: 3px;
                    padding: 2px 8px;
                    font-size: 8.5pt;
                }
                QPushButton:hover {
                    background-color: #00ff88;
                    color: #000000;
                }
            """)
            self.btn_toggle_filter.setToolTip("当前状态：【已开启】根据主窗口策略公式过滤当前列表 (点击可关闭)")
        else:
            self.btn_toggle_filter.setText("🎯 策略过滤 (关)")
            self.btn_toggle_filter.setStyleSheet("""
                QPushButton {
                    background-color: #222228;
                    color: #888888;
                    font-weight: bold;
                    border: 1px solid #44444f;
                    border-radius: 3px;
                    padding: 2px 8px;
                    font-size: 8.5pt;
                }
                QPushButton:hover {
                    background-color: #33333d;
                    color: #ffffff;
                    border-color: #777788;
                }
            """)
            self.btn_toggle_filter.setToolTip("当前状态：【已关闭】展示全部标的 (点击开启根据策略公式过滤)")

    def _get_parent_mw(self):
        """稳健获取持有 filtered_codes_set 的主窗口实例"""
        mw = getattr(self, 'main_window', None)
        if mw and hasattr(mw, 'filtered_codes_set'):
            return mw
        p = getattr(self, 'parent', lambda: None)()
        if p and hasattr(p, 'filtered_codes_set'):
            return p
        if hasattr(self, 'window'):
            w = self.window()
            if w and w is not self and hasattr(w, 'filtered_codes_set'):
                return w
        from PyQt6.QtWidgets import QApplication
        for tw in QApplication.topLevelWidgets():
            if hasattr(tw, 'filtered_codes_set'):
                return tw
        return None

    def _build_temp_horse_badge(self) -> str:
        """从 UltraShortAnomalyEngine 读取当前市场温度周期与赛马统计"""
        try:
            from ats.ultra_short_anomaly_engine import UltraShortAnomalyEngine
            eng = UltraShortAnomalyEngine.get_instance()
            t = eng.temp_tracker
            if t.total_count > 0:
                rep = eng.get_cached_report()
                em = int(rep.get("horse_emerge_count", 0)) + int(rep.get("keep_strong_count", 0))
                cull = int(rep.get("overheat_cull_count", 0))
                return f" | {t.get_trend_arrow_text()} 🏇冒头:{em} ⚠️出局:{cull}"
        except Exception:
            pass
        return ""

    def _apply_row_visibility(self):
        """根据搜索框文本、主窗口策略过滤条件与特异赛马快筛联合控制行显示"""
        text = self.search_input.text().strip().lower()
        parent_mw = self._get_parent_mw()
        horse_only = getattr(self, 'horse_filter_enabled', False)
        badge_str = self._build_temp_horse_badge()

        fset = None
        if (getattr(self, 'filter_enabled', False) and parent_mw is not None
                and getattr(parent_mw, 'query_expr', '')):
            fset = getattr(parent_mw, 'filtered_codes_set', None)
            if fset is None:
                fset = set()

        items = getattr(self, '_favorite_items', {})
        hidden = set()
        if text or fset is not None or horse_only:
            for code, (values, _) in items.items():
                if text and text not in code.lower() and text not in values[1].lower():
                    hidden.add(code)
                elif fset is not None and code.strip().zfill(6) not in fset:
                    hidden.add(code)
                elif horse_only and not any(
                    kw in values[3] or kw in values[14]
                    for kw in ("👑", "🏇", "🌱", "⚠️", "📈", "🎯", "⚡", "赛马", "特异", "过热")
                ):
                    hidden.add(code)
        previous = getattr(self, '_favorite_hidden', set())
        table = self.table
        affected = items.keys() if previous or hidden else ()
        for code in affected:
            row = items[code][1].row()
            should_hide = code in hidden
            if table.isRowHidden(row) != should_hide:
                table.setRowHidden(row, should_hide)
        self._favorite_hidden = hidden
        total = len(items)
        suffix = f" (过滤后 {total - len(hidden)} 只)" if fset is not None or horse_only else ""
        label = f"共 {total} 只标的{suffix}{badge_str}"
        if label != self.count_label.text():
            self.count_label.setText(label)

    def open_sbc_chart(self, code: str, name: str = ""):
        """【📈 打开 SBC 通道走势图】重点关注标的双击直通 SBC 通道走势图"""
        if not code:
            return
        c_clean = "".join(filter(str.isdigit, str(code))).zfill(6) if any(x.isdigit() for x in str(code)) else str(code).strip()
        try:
            from ats.ui.intraday_strategy_dialog import open_sbc_chart_dialog
            open_sbc_chart_dialog(parent_win=self.window(), code=c_clean, period_mode="10d")
        except Exception as e:
            logger.error(f"[FavoritePanel] 打开 SBC 走势图异常: {e}")

    def _on_double_clicked(self, item):
        if not item:
            return
        row = item.row()
        code_item = self.table.item(row, 0)
        name_item = self.table.item(row, 1)
        if code_item:
            code = code_item.text().strip()
            name = name_item.text().strip().replace("⭐ ", "") if name_item else ""
            self.open_sbc_chart(code, name)
            self.stock_double_clicked.emit(code, name)
            self.stock_selected.emit(code, name, {})

    def _on_search_changed(self, text):
        self._apply_row_visibility()

    def update_favorite_rows(self, rows, *, frame=None):
        """Reuse stock rows and write only changed cells."""
        if rows is None:
            return
        self._favorite_initial_rows = None

        if self._favorite_fill is not None:
            if rows:
                self._favorite_pending_rows = rows, frame
                return
            self._favorite_fill = self._favorite_pending_rows = None
            self._favorite_fill_timer.stop()
            try:
                self._commit_favorite_rows(rows, frame)
            finally:
                self.table.setSortingEnabled(self._favorite_fill_sorting)
            return
        self._favorite_pending_rows = None
        if self.isVisible() and not self.table.rowCount() and len(rows) > 128:
            self._sync_favorite_columns()
            ordered = self._order_initial_rows(self._favorite_values(rows).values())
            self._favorite_fill = (ordered, 0, frame)
            self._favorite_fill_sorting = self.table.isSortingEnabled()
            self.table.setSortingEnabled(False)
            self._favorite_fill_timer.start(0)
            return
        self._commit_favorite_rows(rows, frame)

    def _order_initial_rows(self, rows):
        header = self.table.horizontalHeader()
        col, descending = header.sortIndicatorSection(), header.sortIndicatorOrder() == Qt.SortOrder.DescendingOrder
        if col < 0:
            return list(rows)
        values = {row[0]: (FavoriteTableItem._extract_clean_value(row[col]), row[col]) for row in rows}

        def compare(left, right):
            (a, text_a), (b, text_b) = values[left[0]], values[right[0]]
            if (a is None) != (b is None):
                return 1 if a is None else -1
            if a is not None and b is not None and a != b:
                if type(a) is not type(b):
                    a, b = str(a), str(b)
                result = (a > b) - (a < b)
            else:
                result = (text_a > text_b) - (text_a < text_b)
            return -result if descending else result

        return sorted(rows, key=cmp_to_key(compare))

    def _continue_favorite_fill(self):
        if not self.isVisible():
            return
        if self._favorite_fill is None:
            if self._favorite_pending_rows is not None:
                rows, frame = self._favorite_pending_rows
                self.update_favorite_rows(rows, frame=frame)
            return

        ordered, cursor, frame = self._favorite_fill
        if cursor == len(ordered):
            self._finish_favorite_fill()
            return

        from ats.performance import record
        started = time.perf_counter()
        deadline = started + .005
        first = cursor
        table = self.table
        table._is_updating = True
        try:
            # Append prepared rows in result order. Let the viewport paint between slices.
            while cursor < len(ordered):
                end = min(cursor + 4, len(ordered))
                table.setRowCount(end)
                for row_idx in range(cursor, end):
                    values = ordered[row_idx]
                    code_item, _ = self._write_favorite_row(row_idx, values)
                    self._favorite_items[values[0]] = values, code_item
                cursor = end
                if time.perf_counter() >= deadline:
                    break
        finally:
            table._is_updating = False
        self._apply_row_visibility()
        self._favorite_fill = ordered, cursor, frame
        self._favorite_fill_timer.start(0)
        from ats.ui.display_timing import mark_view_commit
        mark_view_commit(table, "favorite", frame)
        record('gui.favorite.commit', (time.perf_counter() - started) * 1000, frame,
               rows=cursor, changed_rows=cursor - first, cells=(cursor - first) * table.columnCount())

    def _finish_favorite_fill(self):
        from ats.performance import measure
        table = self.table
        pending = table.item(table._pending_linkage_row, 0) if table._linkage_timer.isActive() else None
        table._is_updating = True
        try:
            with measure('gui.favorite.initial_sort', self._favorite_fill[2], rows=table.rowCount()):
                table.setSortingEnabled(self._favorite_fill_sorting)
            if pending is not None:
                table._pending_linkage_row = pending.row()
        finally:
            table._is_updating = False
        self._apply_row_visibility()
        self._favorite_fill = None
        if self._favorite_pending_rows is not None:
            self._favorite_fill_timer.start(0)

    def showEvent(self, event):
        super().showEvent(event)
        initial = getattr(self, '_favorite_initial_rows', None)
        if initial is not None:
            self.update_favorite_rows(initial)
        if self._favorite_fill is not None or self._favorite_pending_rows is not None:
            self._favorite_fill_timer.start(0)

    def _sync_favorite_columns(self):
        extra_cols = get_ats_extra_cols()
        schema_changed = self.extra_cols != extra_cols
        self.extra_cols = extra_cols
        if schema_changed:
            headers = get_ats_table_headers(extra_cols, base_day=self.pct_base_day)
            self.table.setColumnCount(len(headers))
            self.table.setHorizontalHeaderLabels(headers)
        return schema_changed

    def _favorite_values(self, rows):
        num_extra = len(self.extra_cols)
        # Ledger and linkage projections contain one row per code.
        incoming = {}
        for row in rows:
            values = tuple(map(str, row[:15]))
            extras = tuple(map(str, row[15:-1][:num_extra]))
            incoming[values[0]] = (
                values[0], f"⭐ {values[1]}", *values[2:], *extras,
                *("--",) * (num_extra - len(extras)),
                str(row[-1]) if len(row) > 15 else "重点关注追踪",
            )
        return incoming

    def _commit_favorite_rows(self, rows, frame=None):
        from ats.performance import record
        started = time.perf_counter()
        schema_changed = self._sync_favorite_columns()
        table = self.table
        old = self._favorite_items
        incoming = self._favorite_values(rows)
        removed = old.keys() - incoming.keys()
        added = incoming.keys() - old.keys()
        structure_changed = bool(added or removed or schema_changed)
        changed = {code: values for code, values in incoming.items()
                   if schema_changed or code in added or old[code][0] != values}
        sort_col = table.horizontalHeader().sortIndicatorSection()
        sort_off = structure_changed or sum(
            1 for code, values in changed.items()
            if 0 <= sort_col < len(values) and values[sort_col] != old[code][0][sort_col]
        ) > 8
        sorting = table.isSortingEnabled()
        scrollbar = table.verticalScrollBar()
        scroll_pos = scrollbar.value()
        anchor = table.item(table.rowAt(0), 0)
        anchor_code = anchor.text() if anchor is not None else None
        pending = table.item(table._pending_linkage_row, 0) if table._linkage_timer.isActive() else None
        pending_code = pending.text() if pending else None
        writes = 0
        if sort_off and sorting:
            table.setSortingEnabled(False)
        table._is_updating = True
        try:
            for row_idx in sorted((old[code][1].row() for code in removed), reverse=True):
                table.removeRow(row_idx)
            for code in removed:
                del old[code]

            next_row = table.rowCount()
            if added:
                table.setRowCount(next_row + len(added))
            for code, values in changed.items():
                previous, code_item = old.get(code, ((), None))
                if code_item is None:
                    row_idx = next_row
                    next_row += 1
                else:
                    row_idx = code_item.row()
                code_item, touched = self._write_favorite_row(
                    row_idx, values, () if schema_changed else previous, code_item,
                )
                writes += touched
                old[code] = (values, code_item)
        finally:
            if sort_off and sorting:
                table.setSortingEnabled(True)
            table._is_updating = False
        if pending_code is not None:
            if pending_code in old:
                table._pending_linkage_row = old[pending_code][1].row()
            else:
                table._linkage_timer.stop()
                table._pending_linkage_row = -1
        if structure_changed and anchor_code in old and scrollbar.value() != old[anchor_code][1].row():
            scrollbar.setValue(old[anchor_code][1].row())
        elif changed and scrollbar.value() != scroll_pos:
            scrollbar.setValue(scroll_pos)
        self._apply_row_visibility()
        if writes or removed:
            from ats.ui.display_timing import mark_view_commit
            mark_view_commit(table, "favorite", frame)
        record('gui.favorite.commit', (time.perf_counter() - started) * 1000, frame,
               rows=len(rows), changed_rows=len(changed), cells=writes)

    def _write_favorite_row(self, row_idx, values, previous=(), code_item=None):
        table = self.table
        new_row = code_item is None
        may_move = not new_row and table.isSortingEnabled()
        writes = 0
        for col, value in enumerate(values):
            if col < len(previous) and previous[col] == value:
                continue
            if may_move:
                row_idx = code_item.row()
            item = None if new_row else table.item(row_idx, col)
            if item is None:
                item = FavoriteTableItem(value)
                item.setTextAlignment(
                    Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter
                    if col in (1, len(values) - 1) else Qt.AlignmentFlag.AlignCenter
                )
                item.setBackground(COLOR_FAV_BG)
                self._style_favorite_cell(item, col, value)
                table.setItem(row_idx, col, item)
                if col == 0:
                    code_item = item
            else:
                item.setText(value)
                self._style_favorite_cell(item, col, value)
            writes += 1
        return code_item, writes

    def _style_favorite_cell(self, item, col_idx, val):
        num_extra = len(self.extra_cols)
        if col_idx in (3, 4, 6, 14):
            item.setData(Qt.ItemDataRole.FontRole, None)
            item.setData(Qt.ItemDataRole.ForegroundRole, None)
        # Standard color coding + 特异赛马与过热未加速去弱留强着色
        if col_idx == 0:
            item.setForeground(COLOR_GREEN)
            item.setFont(FONT_BOLD)
        elif col_idx == 1:
            item.setForeground(COLOR_GOLD)
            item.setFont(FONT_BOLD)
        elif col_idx == 3:  # 波段状态
            if "过热未加速" in val or "破位" in val or "弱" in val:
                item.setForeground(COLOR_RED)
                item.setFont(FONT_BOLD)
            elif "企稳" in val or "买入" in val or "加速" in val or "冒头" in val:
                item.setForeground(COLOR_GREEN)
                item.setFont(FONT_BOLD)
            elif "持股" in val:
                item.setForeground(COLOR_CYAN)
            else:
                item.setForeground(COLOR_GRAY)
        elif col_idx == 4:  # MA20 偏离
            if val.startswith("+"):
                item.setForeground(COLOR_UP_Q)
            elif val.startswith("-"):
                item.setForeground(COLOR_DOWN_Q)
        elif col_idx == 6:  # 推荐仓位/去弱留强动作
            if "出局" in val or "去弱" in val:
                item.setForeground(COLOR_RED)
                item.setFont(FONT_BOLD)
            elif "留强" in val or "赛马" in val or "加仓" in val:
                item.setForeground(COLOR_GOLD)
                item.setFont(FONT_BOLD)
        elif col_idx == 8:  # 优先级
            item.setForeground(COLOR_GREEN)
            item.setFont(FONT_BOLD)
        elif col_idx == 14:  # 大盘共振 / 特异赛马标签
            if "过热未加速" in val or "淘汰" in val:
                item.setForeground(COLOR_RED)
                item.setFont(FONT_BOLD)
            elif "👑" in val or "🏇" in val or "赛马" in val or "特异加速" in val:
                item.setForeground(COLOR_GOLD)
                item.setFont(FONT_BOLD)
            elif "🌱" in val or "逆市" in val or "共振" in val or "企稳" in val:
                item.setForeground(COLOR_GREEN)
                item.setFont(FONT_BOLD)
            else:
                item.setForeground(COLOR_GRAY)
        elif 15 <= col_idx < 15 + num_extra:  # 动态自定义列
            if val.startswith("+"):
                item.setForeground(COLOR_UP_Q)
            elif str(val).startswith("-"):
                item.setForeground(COLOR_DOWN_Q)
            else:
                item.setForeground(COLOR_GRAY)
