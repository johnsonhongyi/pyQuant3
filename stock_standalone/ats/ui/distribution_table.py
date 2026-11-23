"""Prepared distribution rows and their Qt table model."""
from functools import cmp_to_key, lru_cache
import math

import pandas as pd
from PyQt6.QtCore import QAbstractTableModel, Qt
from PyQt6.QtGui import QBrush, QColor

from ats.frame_rows import iter_frame_rows
from tk_gui_modules.qt_table_utils import NumericTableWidgetItem


_PATTERNS = {
    "低开高走": ("🚀", "#00ffff"),
    "高开蓄势": ("💎", "#ffd700"),
    "步步高升": ("⚡", "#ff55ff"),
    "高开低走": ("⚠️", None),
}


def _number(value):
    try:
        return float(value) if pd.notna(value) else 0.0
    except (ValueError, TypeError):
        return 0.0


def _signed(value, suffix=""):
    color = "#ff4444" if value > 0 else "#44ff44" if value < 0 else None
    return f"{value:+.2f}{suffix}", color


def prepare_distribution_rows(frame, extra_cols, favorites):
    from JohnsonUtil import commonTips as cct
    from ats.opening_bubble_engine import get_opening_bubble_engine

    engine = get_opening_bubble_engine()
    result = {}
    occurrences = {}
    source = frame
    if not frame.index.is_unique:
        source = frame.copy(deep=False)
        source.index = pd.RangeIndex(len(source))
    for index, (_, row) in zip(frame.index, iter_frame_rows(source)):
        code = str(row.get("code", index)).strip()
        occurrence = occurrences.get(code, 0)
        occurrences[code] = occurrence + 1
        name = str(row.get("name", "--"))
        favorite = code in favorites
        if favorite and not name.startswith("⭐"):
            name = f"⭐ {name}"
        tag, description = engine.get_stock_pattern(code)
        name_color = None
        for pattern, (icon, color) in _PATTERNS.items():
            if pattern in tag:
                name = f"{icon} {name}"
                name_color = color
                break

        code_color = "#00ff00" if code.startswith(("60", "00")) else "#00bfff"
        if favorite:
            code_color = name_color = "#00FF88"
        price = _number(row.get("close", row.get("trade", 0.0)))
        ratio = _number(row.get("volume_ratio", row.get("ratio", 1.0)))
        cells = (
            (code, code_color), (name, name_color),
            _signed(_number(row.get("percent", 0.0)), "%"),
            (f"{price:.2f}", "#ffffff"), (f"{ratio:.2f}", "#ffff00"),
            *(_signed(_number(row.get(col, 0.0))) for col in ("dff", "dff2", "dff3")),
            *((str(cct.format_col_value(col, next(
                (row[k] for k in (col, col.lower(), col.upper()) if k in row), None
            ))), "#E0E0E0") for col in extra_cols),
            (str(row.get("category", row.get("sector", "--"))), None),
        )
        result[code, occurrence] = cells, favorite, tag.lower(), description.lower()
    return result


@lru_cache(maxsize=16)
def _brush(color):
    return QBrush(QColor(color))


class DistributionTableModel(QAbstractTableModel):
    def __init__(self, headers, tooltip, parent=None):
        super().__init__(parent)
        self.headers = headers
        self.tooltip = tooltip
        self.rows = {}
        self.order = []
        self.positions = {}
        self.sort_column = 0
        self.sort_order = Qt.SortOrder.AscendingOrder
        self.keyword = ""
        self.hit_codes = None

    def rowCount(self, parent=None):
        return 0 if parent is not None and parent.isValid() else len(self.order)

    def columnCount(self, parent=None):
        return 0 if parent is not None and parent.isValid() else len(self.headers)

    def headerData(self, section, orientation, role=Qt.ItemDataRole.DisplayRole):
        if role == Qt.ItemDataRole.DisplayRole and orientation == Qt.Orientation.Horizontal:
            return self.headers[section]
        return None

    def data(self, index, role=Qt.ItemDataRole.DisplayRole):
        if not index.isValid():
            return None
        key = self.order[index.row()]
        cells, favorite, _, _ = self.rows[key]
        col = index.column()
        value, color = cells[col]
        if role == Qt.ItemDataRole.DisplayRole:
            return value
        if role == Qt.ItemDataRole.ForegroundRole and color:
            return _brush(color)
        if role == Qt.ItemDataRole.BackgroundRole and favorite:
            return _brush("#1A2A1A")
        if role == Qt.ItemDataRole.TextAlignmentRole:
            return Qt.AlignmentFlag.AlignCenter
        if role == Qt.ItemDataRole.ToolTipRole and col < 5:
            return self.tooltip(key[0], cells[1][0], cells[3][0], cells[4][0])
        return None

    def sort(self, column, order=Qt.SortOrder.AscendingOrder):
        self.sort_column, self.sort_order = column, order
        self.replace(self.rows, self.keyword, self.hit_codes, force_sort=True)

    def set_headers(self, headers):
        if headers == self.headers:
            return
        self.beginResetModel()
        self.headers = headers
        self.rows, self.order, self.positions = {}, [], {}
        self.endResetModel()

    def _sorted(self, keys, rows):
        col = self.sort_column
        if not 0 <= col < len(self.headers):
            return keys
        descending = self.sort_order == Qt.SortOrder.DescendingOrder
        texts = {key: rows[key][0][col][0] for key in keys}
        if col in (0, 1, len(self.headers) - 1):
            return sorted(keys, key=texts.__getitem__, reverse=descending)

        parse = NumericTableWidgetItem._extract_clean_value
        values = {key: parse(text) for key, text in texts.items()}
        valid = [key for key in keys if values[key] is not None]
        empty = [key for key in keys if values[key] is None]
        if len({type(values[key]) for key in valid}) > 1:
            def compare(left, right):
                a, b = values[left], values[right]
                if type(a) is not type(b):
                    a, b = str(a), str(b)
                return (a > b) - (a < b) or (texts[left] > texts[right]) - (texts[left] < texts[right])
            valid.sort(key=cmp_to_key(compare), reverse=descending)
        else:
            valid.sort(key=lambda key: (values[key], texts[key]), reverse=descending)
        return valid + sorted(empty, key=texts.__getitem__, reverse=descending)

    def replace(self, rows, keyword, hit_codes, *, force_sort=False):
        old = self.rows
        changes = [key for key, row in rows.items() if old.get(key) != row]
        col = self.sort_column
        membership_changed = old.keys() != rows.keys()
        filter_changed = keyword != self.keyword or hit_codes != self.hit_codes
        self.keyword, self.hit_codes = keyword, hit_codes
        if membership_changed or filter_changed or (keyword and changes):
            keys = []
            for key, (cells, _, tag, description) in rows.items():
                code = key[0]
                if hit_codes is not None:
                    clean = "".join(ch for ch in code if ch.isdigit()).zfill(6)
                    if clean not in hit_codes:
                        continue
                if not keyword or any(keyword in value for value in
                                      (code.lower(), cells[1][0].lower(), cells[-1][0].lower(), tag, description)):
                    keys.append(key)
            order = self._sorted(keys, rows)
        elif force_sort or (0 <= col < len(self.headers) and any(
            old[key][0][col][0] != rows[key][0][col][0] for key in changes
        )):
            order = self._sorted(self.order, rows)
        else:
            order = self.order

        writes = 0
        if order != self.order and (len(order) != len(self.order) or set(order) != self.positions.keys()):
            self.beginResetModel()
            self.rows, self.order = rows, order
            self.positions = {key: i for i, key in enumerate(order)}
            self.endResetModel()
        else:
            if order != self.order:
                self.layoutAboutToBeChanged.emit()
                indexes = self.persistentIndexList()
                keys = [(self.order[index.row()], index.column()) for index in indexes]
                self.order = order
                self.positions = {key: i for i, key in enumerate(order)}
                self.changePersistentIndexList(indexes, [
                    self.index(self.positions[key], column) for key, column in keys
                ])
                self.rows = rows
                self.layoutChanged.emit()
            self.rows = rows
            for key in changes:
                position = self.positions.get(key)
                if position is None:
                    continue
                cells, favorite, _, _ = rows[key]
                previous, was_favorite, _, _ = old[key]
                if favorite != was_favorite:
                    self.dataChanged.emit(self.index(position, 0), self.index(position, len(cells) - 1))
                    writes += len(cells)
                else:
                    for col, (before, after) in enumerate(zip(previous, cells)):
                        if before != after:
                            index = self.index(position, col)
                            self.dataChanged.emit(index, index)
                            writes += 1
        return len(changes), writes
