# -*- coding: utf-8 -*-
"""独立个股观察窗口，使用潮汐主视图同一份日期、分钟和因果证据。"""
from __future__ import annotations

import logging
import os
import time
from typing import Any, Dict, List, Optional

import numpy as np
from PyQt6.QtCore import (
    QAbstractTableModel, QByteArray, QEvent, QItemSelectionModel, QModelIndex, QObject,
    QPoint, QRect, QRunnable, Qt, QThreadPool, QTimer, pyqtSignal,
)
from PyQt6.QtGui import QColor, QGuiApplication
from PyQt6.QtWidgets import (
    QAbstractItemView, QApplication, QDialog, QHBoxLayout, QHeaderView, QLabel, QLineEdit, QMenu,
    QPushButton, QSizePolicy, QTableView, QTableWidget, QTableWidgetItem, QVBoxLayout,
)

from ats.fusion.market_tide import minute_label
from ats.fusion.tide_discovery import TIDE_CONFIRMED_LABEL, stock_catch_timeline, tide_voice_played_at
from ats.ui.styles import bind_top_shortcut, load_config_node, save_config_node, set_seamless_stay_on_top, setup_header_persistence
from tk_gui_modules.magnetic_dock import bind_qt_magnetic_dock

_CONFIG_NODE = 'market_tide_stock_catch_v1'
_HEADER_NODE = 'market_tide_stock_catch_header_v1'
log = logging.getLogger(__name__)


def _gradient_fg_color(grade: int) -> Optional[QColor]:
    if grade >= 4:
        return QColor('#ffd700')
    if grade == 3:
        return QColor('#38bdf8')
    if grade == 2:
        return QColor('#4ade80')
    if grade == 0:
        return QColor('#64748b')
    return None


def _pct_fg_color(val: float) -> Optional[QColor]:
    if not np.isfinite(val) or val == 0:
        return None
    return QColor('#ff5c5c' if val > 0 else '#22c55e')


class StockCatchModel(QAbstractTableModel):
    HEADERS = (
        '代码', '名称', '首见', '入池', '进前十', '结构/时序', '当日%', '市场超额', '5m动能', '异动强度', '采样量比', '状态',
        '信号梯度', '板块跟随', '多维验证', '跟踪天数', '累计浮盈%', '最高/回撤%', '盈利状态',
    )

    def __init__(self, state_label, parent=None):
        super().__init__(parent)
        self.state_label = state_label
        self.data_frame = None
        self.slot = 0
        self.ids = np.empty(0, dtype=int)
        self.first = self.entered = np.empty(0, dtype=int)
        self.favorites = set()
        self.global_favorites = set()
        self.multiday_rows: Optional[List[dict]] = None
        self.opportunity_rows: Optional[List[dict]] = None
        self._align_cache: Dict[str, dict] = {}
        self._v3_cache: Dict[str, dict] = {}
        self._sort_column: int = -1
        self._sort_order: Qt.SortOrder = Qt.SortOrder.DescendingOrder
        self._default_ids = np.empty(0, dtype=int)
        self._default_multiday_rows: Optional[List[dict]] = None
        self._default_opportunity_rows: Optional[List[dict]] = None

    @staticmethod
    def _parse_hhmm_minutes(val: Any) -> Optional[int]:
        s = str(val or '').strip()
        if not s or s == '—' or ':' not in s:
            return None
        try:
            hh, mm = s.split(':', 1)
            return int(hh) * 60 + int(mm)
        except Exception:
            return None

    @staticmethod
    def _num_key(val: Any) -> Tuple[bool, float]:
        if val is None:
            return (True, 0.0)
        try:
            fv = float(val)
            if not np.isfinite(fv):
                return (True, 0.0)
            return (False, fv)
        except Exception:
            return (True, 0.0)

    @staticmethod
    def _str_key(val: Any) -> Tuple[bool, str]:
        s = str(val or '').strip()
        if not s or s == '—':
            return (True, '')
        return (False, s.casefold())

    def _extract_sort_key_for_item(self, mode: str, item: Any, col: int) -> Tuple[bool, Any]:
        if mode == 'opp':
            r = item or {}
            if col == 0:
                return self._str_key(str(r.get('code') or '').zfill(6))
            if col == 1:
                return self._str_key(r.get('name'))
            if col == 2:
                mm = self._parse_hhmm_minutes(r.get('catch_time'))
                return (True, 0) if mm is None else (False, mm)
            if col == 3:
                return self._num_key(r.get('price'))
            if col == 4:
                return self._num_key(0.0 if not bool(r.get('buyable', True)) else r.get('headroom_pct'))
            if col == 5:
                return self._num_key(r.get('vwap_bias'))
            if col == 6:
                return self._num_key(r.get('day_pct'))
            if col == 7:
                sup = float(r.get('support_price') or 0.0)
                return (True, 0.0) if sup <= 0 else (False, sup)
            if col == 8:
                return self._num_key(r.get('momentum_5m'))
            if col == 9:
                return self._num_key(r.get('anomaly'))
            if col == 10:
                return self._num_key(r.get('vol_ratio'))
            if col == 11:
                return self._str_key(r.get('action_tag'))
            if col == 12:
                return self._num_key(r.get('gradient'))
            if col == 13:
                c_sec = str(r.get('compact_sector') or '')
                cfs = float(r.get('compact_fs') or 0.0)
                return self._num_key(cfs if (c_sec and cfs > 0) else r.get('sector_follow_strength'))
            if col == 14:
                return self._str_key(r.get('resonance_badge'))
            if col == 15:
                return self._num_key(r.get('days_tracked'))
            if col == 16:
                return self._num_key(r.get('cum_return_pct'))
            if col == 17:
                return self._num_key(r.get('mfe_pct'))
            if col == 18:
                return self._str_key(r.get('kinetic_label') or r.get('action_hint'))
            return (True, '')

        if mode == 'md':
            r = item or {}
            if col == 0:
                return self._str_key(str(r.get('code') or '').zfill(6))
            if col == 1:
                return self._str_key(r.get('name'))
            if col == 2:
                return self._str_key(r.get('first_catch_date'))
            if col == 3:
                return self._str_key(r.get('last_seen_date'))
            if col == 4:
                return self._num_key(r.get('first_catch_price'))
            if col == 5:
                return self._num_key(r.get('last_seen_price'))
            if col == 6:
                return self._num_key(r.get('last_seen_pct'))
            if col == 7:
                return self._num_key(r.get('sector_follow_strength'))
            if col == 8:
                return (True, 0.0)
            if col == 9:
                return self._num_key(r.get('resonance_count'))
            if col == 10:
                return (True, 0.0)
            if col == 11:
                return (False, 1 if r.get('strong_keep') else 0)
            if col == 12:
                return self._num_key(r.get('gradient'))
            if col == 13:
                return self._num_key(r.get('sector_follow_strength'))
            if col == 14:
                return self._str_key(r.get('resonance_badge'))
            if col == 15:
                return self._num_key(r.get('days_tracked'))
            if col == 16:
                return self._num_key(r.get('cum_return_pct'))
            if col == 17:
                return self._num_key(r.get('mfe_pct'))
            if col == 18:
                return self._str_key(r.get('ebb_label') or r.get('profit_state'))
            return (True, '')

        # frame mode: item is sid (int)
        d = self.data_frame
        if d is None:
            return (True, '')
        sid = int(item)
        t = self.slot
        code = str(d['codes'][sid]).zfill(6)
        align = self._align_cache.get(code) or {}
        v3_info = self._v3_cache.get(code) or {}

        def _mat_val(key: str):
            mat = d.get(key)
            if mat is None or t < 0 or t >= len(mat) or sid < 0 or sid >= mat.shape[1]:
                return None
            return mat[t, sid]

        if col == 0:
            return self._str_key(code)
        if col == 1:
            return self._str_key(d['names'][sid] if sid < len(d['names']) else code)
        if col == 2:
            v = _mat_val('stock_first')
            if v is None or int(v) < 0:
                return (True, -1)
            return (False, int(v))
        if col == 3:
            if sid >= len(self.first) or int(self.first[sid]) < 0:
                return (True, -1)
            return (False, int(self.first[sid]))
        if col == 4:
            if sid >= len(self.entered) or int(self.entered[sid]) < 0:
                return (True, -1)
            return (False, int(self.entered[sid]))
        if col == 5:
            return self._num_key(_mat_val('stock_structure'))
        if col == 6:
            return self._num_key(_mat_val('day_pct_stock'))
        if col == 7:
            return self._num_key(_mat_val('cum_strength'))
        if col == 8:
            return self._num_key(_mat_val('strength'))
        if col == 9:
            return self._num_key(_mat_val('stock_anomaly'))
        if col == 10:
            return self._num_key(_mat_val('stock_vol_ratio'))
        if col == 11:
            return self._str_key(self.state_label(d, t, sid))
        if col == 12:
            return self._num_key(align.get('gradient')) if align else (True, 0.0)
        if col == 13:
            c_sec = str(v3_info.get('compact_sector') or '')
            cfs = float(v3_info.get('compact_fs') or 0.0)
            if c_sec and cfs > 0:
                return (False, cfs)
            return self._num_key(align.get('sector_follow_strength')) if align else (True, 0.0)
        if col == 14:
            return self._str_key(align.get('resonance_badge')) if align else (True, '')
        if col == 15:
            return self._num_key(align.get('days_tracked')) if align else (True, 0.0)
        if col == 16:
            return self._num_key(align.get('cum_return_pct')) if align else (True, 0.0)
        if col == 17:
            return self._num_key(align.get('mfe_pct')) if align else (True, 0.0)
        if col == 18:
            return self._str_key(align.get('ebb_label') or v3_info.get('kinetic_label') or align.get('profit_state'))
        return (True, '')

    def _displayed_codes(self) -> List[str]:
        if self.opportunity_rows is not None:
            return [str(r.get('code', '')).strip().zfill(6) for r in self.opportunity_rows]
        if self.multiday_rows is not None:
            return [str(r.get('code', '')).strip().zfill(6) for r in self.multiday_rows]
        if self.data_frame is not None and len(self.ids) > 0:
            codes = self.data_frame.get('codes') or ()
            n_codes = len(codes)
            return [str(codes[int(sid)]).strip().zfill(6) if 0 <= int(sid) < n_codes else '' for sid in self.ids]
        return []

    def find_row_by_code(self, code: str) -> Optional[int]:
        target = str(code or '').strip()
        if not target:
            return None
        target6 = target.zfill(6)
        for row_i, c in enumerate(self._displayed_codes()):
            if c == target6:
                return row_i
        return None

    def is_same_default_rows(self, mode: str, rows: List[dict]) -> bool:
        if mode == 'opp':
            return self._default_opportunity_rows is not None and self._default_opportunity_rows == rows
        if mode == 'md':
            return self._default_multiday_rows is not None and self._default_multiday_rows == rows
        return False

    def _current_mode_tag(self) -> str:
        if self.opportunity_rows is not None:
            return 'opp'
        if self.multiday_rows is not None:
            return 'md'
        if self.data_frame is not None:
            return 'frame'
        return ''

    def _sorted_copy(self, mode: str, seq, *, frame=None, slot=None, first=None, entered=None, align_cache=None, v3_cache=None):
        col = int(self._sort_column)
        desc = (self._sort_order == Qt.SortOrder.DescendingOrder)
        if col < 0:
            return list(seq)
        prev_df, prev_slot, prev_first, prev_entered = self.data_frame, self.slot, self.first, self.entered
        prev_align, prev_v3 = self._align_cache, self._v3_cache
        try:
            if mode == 'frame' and frame is not None:
                self.data_frame = frame
                if slot is not None:
                    self.slot = slot
                if first is not None:
                    self.first = first
                if entered is not None:
                    self.entered = entered
                if align_cache is not None:
                    self._align_cache = dict(align_cache)
                if v3_cache is not None:
                    self._v3_cache = dict(v3_cache)
            valid = []
            missing = []
            for item in seq:
                is_miss, key = self._extract_sort_key_for_item(mode, item, col)
                if is_miss:
                    missing.append(item)
                else:
                    valid.append((key, item))
            valid.sort(key=lambda pair: pair[0], reverse=desc)
            return [item for _k, item in valid] + missing
        finally:
            self.data_frame, self.slot, self.first, self.entered = prev_df, prev_slot, prev_first, prev_entered
            self._align_cache, self._v3_cache = prev_align, prev_v3

    def _apply_sort_inplace(self) -> None:
        col = int(self._sort_column)
        desc = (self._sort_order == Qt.SortOrder.DescendingOrder)

        def _sort_seq(mode: str, seq):
            valid = []
            missing = []
            for item in seq:
                is_miss, key = self._extract_sort_key_for_item(mode, item, col)
                if is_miss:
                    missing.append(item)
                else:
                    valid.append((key, item))
            valid.sort(key=lambda pair: pair[0], reverse=desc)
            return [item for _k, item in valid] + missing

        if self._default_opportunity_rows is not None:
            if col < 0:
                self.opportunity_rows = list(self._default_opportunity_rows)
            else:
                self.opportunity_rows = _sort_seq('opp', self._default_opportunity_rows)
        elif self._default_multiday_rows is not None:
            if col < 0:
                self.multiday_rows = list(self._default_multiday_rows)
            else:
                self.multiday_rows = _sort_seq('md', self._default_multiday_rows)
        else:
            if col < 0 or self.data_frame is None or len(self._default_ids) == 0:
                self.ids = self._default_ids.copy()
            else:
                sorted_list = _sort_seq('frame', self._default_ids.tolist())
                self.ids = np.asarray(sorted_list, dtype=int)

    def sort(self, column: int, order: Qt.SortOrder = Qt.SortOrder.AscendingOrder):
        self.beginResetModel()
        self._sort_column = int(column)
        self._sort_order = order
        self._apply_sort_inplace()
        self.endResetModel()

    def clear_sort(self):
        self.beginResetModel()
        self._sort_column = -1
        self._sort_order = Qt.SortOrder.DescendingOrder
        self._apply_sort_inplace()
        self.endResetModel()

    def set_frame(
        self,
        frame,
        slot,
        ids,
        first,
        entered,
        *,
        align_cache: Optional[Dict[str, dict]] = None,
        v3_cache: Optional[Dict[str, dict]] = None,
        defer_if_reorder: bool = False,
    ) -> Optional[bool]:
        new_default_ids = np.asarray(ids, dtype=int).copy()
        new_align = dict(align_cache or {})
        new_v3 = dict(v3_cache or {})
        old_mode = self._current_mode_tag()
        old_codes = self._displayed_codes()
        if frame is not None and len(new_default_ids) > 0:
            sorted_list = self._sorted_copy(
                'frame', new_default_ids.tolist(),
                frame=frame, slot=slot, first=first, entered=entered,
                align_cache=new_align, v3_cache=new_v3,
            )
            new_ids_arr = np.asarray(sorted_list, dtype=int)
            codes_seq = frame.get('codes') or ()
            n_codes = len(codes_seq)
            new_codes = [str(codes_seq[int(sid)]).strip().zfill(6) if 0 <= int(sid) < n_codes else '' for sid in new_ids_arr]
        else:
            new_ids_arr = new_default_ids
            new_codes = []

        if old_mode == 'frame' and len(old_codes) > 0 and old_codes == new_codes:
            self.data_frame, self.slot = frame, slot
            self._default_ids = new_default_ids
            self.ids = new_ids_arr
            self.first, self.entered = first, entered
            self._align_cache = new_align
            self._v3_cache = new_v3
            self.dataChanged.emit(self.index(0, 0), self.index(len(new_ids_arr) - 1, self.columnCount() - 1))
            return False

        if defer_if_reorder and old_mode == 'frame' and len(old_codes) > 0 and old_codes != new_codes:
            return None

        self.beginResetModel()
        self.data_frame, self.slot = frame, slot
        self._default_ids = new_default_ids
        self._default_multiday_rows = None
        self._default_opportunity_rows = None
        self.first, self.entered = first, entered
        self.multiday_rows = None
        self.opportunity_rows = None
        self._align_cache = new_align
        self._v3_cache = new_v3
        self.ids = new_ids_arr
        self.endResetModel()
        return True

    def set_multiday_rows(self, rows: List[dict], *, defer_if_reorder: bool = False) -> Optional[bool]:
        raw_rows = list(rows or ())
        old_mode = self._current_mode_tag()
        old_codes = self._displayed_codes()
        sorted_rows = self._sorted_copy('md', raw_rows)
        new_codes = [str(r.get('code', '')).strip().zfill(6) for r in sorted_rows]

        if old_mode == 'md' and len(old_codes) > 0 and old_codes == new_codes:
            self._default_multiday_rows = raw_rows
            self.multiday_rows = sorted_rows
            self.dataChanged.emit(self.index(0, 0), self.index(len(sorted_rows) - 1, self.columnCount() - 1))
            return False

        if defer_if_reorder and old_mode == 'md' and len(old_codes) > 0 and old_codes != new_codes:
            return None

        self.beginResetModel()
        self._default_multiday_rows = raw_rows
        self._default_opportunity_rows = None
        self._default_ids = np.empty(0, dtype=int)
        self.multiday_rows = sorted_rows
        self.opportunity_rows = None
        self.ids = np.empty(0, dtype=int)
        self.endResetModel()
        return True

    def set_opportunity_rows(self, rows: List[dict], *, defer_if_reorder: bool = False) -> Optional[bool]:
        raw_rows = list(rows or ())
        old_mode = self._current_mode_tag()
        old_codes = self._displayed_codes()
        sorted_rows = self._sorted_copy('opp', raw_rows)
        new_codes = [str(r.get('code', '')).strip().zfill(6) for r in sorted_rows]

        if old_mode == 'opp' and len(old_codes) > 0 and old_codes == new_codes:
            self._default_opportunity_rows = raw_rows
            self.opportunity_rows = sorted_rows
            self.dataChanged.emit(self.index(0, 0), self.index(len(sorted_rows) - 1, self.columnCount() - 1))
            return False

        if defer_if_reorder and old_mode == 'opp' and len(old_codes) > 0 and old_codes != new_codes:
            return None

        self.beginResetModel()
        self._default_opportunity_rows = raw_rows
        self._default_multiday_rows = None
        self._default_ids = np.empty(0, dtype=int)
        self.opportunity_rows = sorted_rows
        self.multiday_rows = None
        self.ids = np.empty(0, dtype=int)
        self.endResetModel()
        return True

    def set_favorites(self, codes):
        updated = set(codes)
        if updated != self.favorites:
            self.favorites = updated
            rc = self.rowCount()
            if rc > 0:
                self.dataChanged.emit(self.index(0, 1), self.index(rc - 1, 1), [Qt.ItemDataRole.DisplayRole])

    def set_global_favorites(self, codes):
        updated = {str(c).strip().zfill(6) for c in (codes or ()) if c}
        if updated != self.global_favorites:
            self.global_favorites = updated
            rc = self.rowCount()
            if rc > 0:
                self.dataChanged.emit(self.index(0, 1), self.index(rc - 1, 1), [Qt.ItemDataRole.DisplayRole])

    def rowCount(self, parent=QModelIndex()):
        if parent.isValid():
            return 0
        if self.opportunity_rows is not None:
            return len(self.opportunity_rows)
        if self.multiday_rows is not None:
            return len(self.multiday_rows)
        return len(self.ids)

    def columnCount(self, parent=QModelIndex()):
        return len(self.HEADERS)

    def headerData(self, section, orientation, role=Qt.ItemDataRole.DisplayRole):
        if orientation == Qt.Orientation.Horizontal and role == Qt.ItemDataRole.DisplayRole:
            return self.HEADERS[section]
        return None

    def _multiday_data(self, row_idx: int, col: int, role: int):
        r = self.multiday_rows[row_idx]
        code = str(r.get('code') or '').zfill(6)
        if role == Qt.ItemDataRole.ForegroundRole:
            if col == 6:
                return _pct_fg_color(float(r.get('last_seen_pct', 0.0)))
            if col == 12:
                return _gradient_fg_color(int(r.get('gradient', 1)))
            if col == 16:
                return _pct_fg_color(float(r.get('cum_return_pct', 0.0)))
            if col == 18:
                ebb_lvl = int(r.get('ebb_level', 0) or 0)
                if ebb_lvl >= 2:
                    return QColor('#ef4444')
                if ebb_lvl == 1:
                    return QColor('#f59e0b')
                ps = str(r.get('profit_state', ''))
                if '主升' in ps:
                    return QColor('#ffd700')
                if '浮盈' in ps:
                    return QColor('#ff6b6b')
                if '破位' in ps:
                    return QColor('#22c55e')
            return None
        if role == Qt.ItemDataRole.ToolTipRole:
            ebb_tip = ''
            if r.get('ebb_label'):
                ebb_tip = f"\n退潮监控:{r.get('ebb_label')} ({r.get('ebb_reason', '')})"
            return (
                f"{code} {r.get('name', code)} | 首挖:{r.get('first_catch_date', '')} @{float(r.get('first_catch_price', 0)):.2f}\n"
                f"最新:{r.get('last_seen_date', '')} @{float(r.get('last_seen_price', 0)):.2f} ({float(r.get('last_seen_pct', 0)):+.2f}%)\n"
                f"板块:{r.get('current_sector', '—')} (跟随强度 {float(r.get('sector_follow_strength', 0)):.0f})\n"
                f"梯度:{r.get('gradient_label', '—')} | 共振:{r.get('resonance_badge', '—')}\n"
                f"累计浮盈:{float(r.get('cum_return_pct', 0)):+.2f}% | 最高:{float(r.get('mfe_pct', 0)):+.2f}% | 回撤:{float(r.get('drawdown_from_peak_pct', 0)):.2f}% | {r.get('profit_state', '')}"
                + ebb_tip
            )
        if role != Qt.ItemDataRole.DisplayRole:
            return None
        if col == 0:
            return code
        if col == 1:
            g_mark = '⭐ ' if code in self.global_favorites else ''
            t_mark = '★ ' if code in self.favorites else ''
            return g_mark + t_mark + str(r.get('name') or code)
        if col == 2:
            return str(r.get('first_catch_date', ''))[-5:] or '—'
        if col == 3:
            return f"{float(r.get('first_catch_price', 0.0)):.2f}"
        if col == 4:
            return f"{float(r.get('last_seen_price', 0.0)):.2f}"
        if col == 5:
            return '留强' if r.get('strong_keep') else '观察/淘汰'
        if col == 6:
            return f"{float(r.get('last_seen_pct', 0.0)):+.2f}"
        if col in (7, 8, 9, 10):
            return '—'
        if col == 11:
            return str(r.get('evict_reason') or ('跟踪中' if r.get('strong_keep') else '观察'))
        if col == 12:
            return str(r.get('gradient_label') or '—')
        if col == 13:
            sec = str(r.get('current_sector') or '')
            fs = float(r.get('sector_follow_strength', 0.0))
            return f"{sec[:6]}({fs:.0f})" if sec else f"{fs:.0f}"
        if col == 14:
            return str(r.get('resonance_badge') or '—')
        if col == 15:
            return f"{int(r.get('days_tracked', 1))}日(强{int(r.get('strong_days', 0))})"
        if col == 16:
            return f"{float(r.get('cum_return_pct', 0.0)):+.2f}%"
        if col == 17:
            return f"+{float(r.get('mfe_pct', 0.0)):.1f}/-{float(r.get('drawdown_from_peak_pct', 0.0)):.1f}%"
        if col == 18:
            ebb_lbl = str(r.get('ebb_label') or '')
            if ebb_lbl:
                return ebb_lbl
            return str(r.get('profit_state') or '—')
        return '—'

    def _opportunity_data(self, row_idx: int, col: int, role: int):
        r = self.opportunity_rows[row_idx]
        code = str(r.get('code') or '').zfill(6)
        tag = str(r.get('action_tag') or '')
        if role == Qt.ItemDataRole.ForegroundRole:
            if col == 6:
                return _pct_fg_color(float(r.get('day_pct', 0.0)))
            if col == 11:
                if '黄金起爆' in tag or '底转主升' in tag:
                    return QColor('#f59e0b')
                if '承接低吸' in tag or '主升回踩' in tag:
                    return QColor('#22c55e')
                if '冲板窗口' in tag or '高位乖离' in tag:
                    return QColor('#ff5c5c') if '冲板窗口' in tag else QColor('#ef4444')
                if '分歧博弈' in tag or '通道主升' in tag:
                    return QColor('#38bdf8')
                return QColor('#94a3b8')
            if col == 12:
                return _gradient_fg_color(int(r.get('gradient', 1)))
            if col == 16:
                return _pct_fg_color(float(r.get('cum_return_pct', 0.0)))
            if col == 18:
                if bool(r.get('buyable')):
                    return QColor('#fbbf24') if '起爆' in tag or '冲板' in tag else QColor('#4ade80')
                return QColor('#94a3b8')
            return None
        if role == Qt.ItemDataRole.ToolTipRole:
            sup = float(r.get('support_price', 0.0))
            sup_txt = f" | 参考守位:{sup:.2f}" if sup > 0 else ""
            hr = float(r.get('headroom_pct', 0.0))
            hr_txt = '已封涨停' if not bool(r.get('buyable')) else f"距板空间:+{hr:.2f}%"
            tip_lines = [
                f"{code} {r.get('name', code)} | {tag} ({r.get('action_hint', '')})",
                f"现价:{float(r.get('price', 0)):.2f} ({float(r.get('day_pct', 0)):+.2f}%) | 距均线:{float(r.get('vwap_bias', 0)):+.2f}% | {hr_txt}{sup_txt}",
                f"触发依据:{r.get('action_reason', '—')}",
                f"板块:{r.get('sector', '—')} (跟随强度 {float(r.get('sector_follow_strength', 0)):.0f})",
                f"梯度:{r.get('gradient_label', '—')} | 多维:{r.get('resonance_badge', '—')} | 跟踪:{int(r.get('days_tracked', 1))}日 | 累计:{float(r.get('cum_return_pct', 0)):+.2f}%",
            ]
            c_sec = str(r.get('compact_sector') or '')
            if c_sec:
                top3 = r.get('top3_compact_themes') or ()
                top3_txt = f" (Top3: {' / '.join(str(x) for x in top3)})" if top3 else ""
                tip_lines.append(f"紧凑题材:{c_sec}({float(r.get('compact_fs', 0.0)):.0f}){top3_txt}")
            if float(r.get('rank_dp_pct', 0.0)) > 0 or float(r.get('rank_vb_pct', 0.0)) > 0 or r.get('kinetic_label'):
                tip_lines.append(
                    f"赛马/水量: 涨排{float(r.get('rank_dp_pct', 0.0)):.0f}% | 均排{float(r.get('rank_vb_pct', 0.0)):.0f}%"
                    f"({float(r.get('delta_rank_vb_30m', 0.0)):+.0f}) | 聚水{float(r.get('water_conc', 0.0)):.2f}x"
                    f" | 动能:{str(r.get('kinetic_label') or '—')}"
                )
            trig_px = float(r.get('trigger_break_px', 0.0))
            stop_px = float(r.get('stop_px', 0.0))
            tp1_px = float(r.get('tp1_px', 0.0))
            if trig_px > 0 or stop_px > 0 or r.get('base_stage'):
                tip_lines.append(
                    f"三段式/预埋位: {str(r.get('base_stage') or '—')} · 触发{trig_px:.2f} / 止损{stop_px:.2f} / 目标{tp1_px:.2f}"
                )
            nm_hint = str(r.get('near_miss_hint') or '')
            if nm_hint:
                tip_lines.append(f"差一点提示: {nm_hint}")
            tip_lines.append("说明: 仅供人工观察决策，不触发自动下单")
            return "\n".join(tip_lines)
        if role != Qt.ItemDataRole.DisplayRole:
            return None
        if col == 0:
            return code
        if col == 1:
            g_mark = '⭐ ' if code in self.global_favorites else ''
            t_mark = '★ ' if code in self.favorites else ''
            return g_mark + t_mark + str(r.get('name') or code)
        if col == 2:
            return str(r.get('catch_time') or '—')
        if col == 3:
            return f"{float(r.get('price', 0.0)):.2f}"
        if col == 4:
            if not bool(r.get('buyable')):
                return '已封板'
            return f"距板+{float(r.get('headroom_pct', 0.0)):.1f}%"
        if col == 5:
            return f"均{float(r.get('vwap_bias', 0.0)):+.1f}%"
        if col == 6:
            return f"{float(r.get('day_pct', 0.0)):+.2f}"
        if col == 7:
            sup = float(r.get('support_price', 0.0))
            return f"守{sup:.2f}" if sup > 0 else '—'
        if col == 8:
            m5 = float(r.get('momentum_5m', 0.0))
            return f"{m5:+.2f}" if m5 != 0 else '—'
        if col == 9:
            anom = float(r.get('anomaly', 0.0))
            return f"{anom:.0f}" if anom > 0 else '—'
        if col == 10:
            vr = float(r.get('vol_ratio', 0.0))
            if vr <= 0:
                return '—'
            return f"缩量 {vr:.2f}×" if vr < 0.8 else f"{vr:.2f}×"
        if col == 11:
            return tag or '—'
        if col == 12:
            return str(r.get('gradient_label') or '—')
        if col == 13:
            c_sec = str(r.get('compact_sector') or '')
            sec = c_sec or str(r.get('sector') or '')
            fs = float(r.get('compact_fs', 0.0)) if c_sec and float(r.get('compact_fs', 0.0)) > 0 else float(r.get('sector_follow_strength', 0.0))
            return f"{sec[:6]}({fs:.0f})" if sec else f"{fs:.0f}"
        if col == 14:
            return str(r.get('resonance_badge') or '—')
        if col == 15:
            return f"{int(r.get('days_tracked', 1))}日(强{int(r.get('strong_days', 0))})"
        if col == 16:
            return f"{float(r.get('cum_return_pct', 0.0)):+.2f}%"
        if col == 17:
            return f"+{float(r.get('mfe_pct', 0.0)):.1f}/-{float(r.get('drawdown_from_peak_pct', 0.0)):.1f}%"
        if col == 18:
            kin = str(r.get('kinetic_label') or '')
            trig_px = float(r.get('trigger_break_px', 0.0))
            stop_px = float(r.get('stop_px', 0.0))
            if trig_px > 0 and stop_px > 0:
                prefix = f"{kin} · " if kin else ""
                return f"{prefix}突{trig_px:.2f}/止{stop_px:.2f}"
            if kin:
                return f"{kin} · {str(r.get('action_hint') or '')}".rstrip(" ·")
            return str(r.get('action_hint') or '—')
        return '—'

    def data(self, index, role=Qt.ItemDataRole.DisplayRole):
        if not index.isValid():
            return None
        col = index.column()
        if role == Qt.ItemDataRole.TextAlignmentRole:
            return int(Qt.AlignmentFlag.AlignVCenter | (Qt.AlignmentFlag.AlignLeft if col <= 1 else Qt.AlignmentFlag.AlignCenter))
        if self.opportunity_rows is not None:
            if not (0 <= index.row() < len(self.opportunity_rows)):
                return None
            return self._opportunity_data(index.row(), col, role)
        if self.multiday_rows is not None:
            if not (0 <= index.row() < len(self.multiday_rows)):
                return None
            return self._multiday_data(index.row(), col, role)
        if self.data_frame is None:
            return None
        d, t, sid = self.data_frame, self.slot, int(self.ids[index.row()])
        code = str(d['codes'][sid]).zfill(6)
        align = self._align_cache.get(code)
        v3_info = self._v3_cache.get(code) or {}
        if role == Qt.ItemDataRole.ForegroundRole:
            if col == 6:
                mat = d.get('day_pct_stock')
                val = float(mat[t, sid]) if mat is not None else float('nan')
                return _pct_fg_color(val)
            if col == 12 and align:
                return _gradient_fg_color(int(align.get('gradient', 1)))
            if col == 16 and align:
                return _pct_fg_color(float(align.get('cum_return_pct', 0.0)))
            if col == 18 and align:
                ebb_lvl = int(align.get('ebb_level', 0) or 0)
                if ebb_lvl >= 2:
                    return QColor('#ef4444')
                if ebb_lvl == 1:
                    return QColor('#f59e0b')
                ps = str(align.get('profit_state', ''))
                if '主升' in ps:
                    return QColor('#ffd700')
                if '浮盈' in ps:
                    return QColor('#ff6b6b')
                if '破位' in ps:
                    return QColor('#22c55e')
            return None
        if role not in (Qt.ItemDataRole.DisplayRole, Qt.ItemDataRole.ToolTipRole):
            return None
        voice_played = tide_voice_played_at(d, t, code) is not None

        def clock(slot):
            return minute_label(int(slot)) if 0 <= slot <= t else '—'

        def metric(key, fmt):
            matrix = d.get(key)
            value = float(matrix[t, sid]) if matrix is not None else float('nan')
            return format(value, fmt) if np.isfinite(value) else '—'

        if role == Qt.ItemDataRole.ToolTipRole:
            base_tip = (f"{d['day']} {minute_label(t)} · {code} {d['names'][sid]}\n"
                        f"入池 {clock(self.first[sid])} · 首次 Top 10 {clock(self.entered[sid])}\n"
                        f"状态 {self.state_label(d, t, sid)} · 入池、进榜均为观察记录"
                        + ('\n语音已播报' if voice_played else ''))
            if align:
                base_tip += (
                    f"\n梯度:{align.get('gradient_label', '—')} | 板块:{align.get('sector', '—')}({align.get('sector_follow_strength', 0):.0f})"
                    f"\n多维:{align.get('resonance_badge', '—')} | 跟踪:{align.get('days_tracked', 1)}日 | 累计浮盈:{align.get('cum_return_pct', 0):+.2f}% ({align.get('profit_state', '')})"
                )
                if align.get('ebb_label'):
                    base_tip += f"\n退潮监控:{align.get('ebb_label')} ({align.get('ebb_reason', '')})"
            if v3_info:
                c_sec_t = str(v3_info.get('compact_sector') or '')
                if c_sec_t:
                    base_tip += f"\nV3紧凑题材:{c_sec_t}({float(v3_info.get('compact_fs', 0.0)):.0f})"
                if float(v3_info.get('rank_dp_pct', 0.0)) > 0 or float(v3_info.get('rank_vb_pct', 0.0)) > 0 or v3_info.get('kinetic_label'):
                    base_tip += (
                        f"\nV3赛马/水量: 涨排{float(v3_info.get('rank_dp_pct', 0.0)):.0f}% | "
                        f"均排{float(v3_info.get('rank_vb_pct', 0.0)):.0f}% | "
                        f"聚水{float(v3_info.get('water_conc', 0.0)):.2f}x | "
                        f"动能:{str(v3_info.get('kinetic_label') or '—')}"
                    )
                if float(v3_info.get('trigger_break_px', 0.0)) > 0 or float(v3_info.get('stop_px', 0.0)) > 0:
                    base_tip += (
                        f"\nV3预埋位: {str(v3_info.get('base_stage') or '—')} · "
                        f"突{float(v3_info.get('trigger_break_px', 0.0)):.2f} / "
                        f"止{float(v3_info.get('stop_px', 0.0)):.2f} / "
                        f"盈{float(v3_info.get('tp1_px', 0.0)):.2f}"
                    )
            return base_tip
        if col == 0:
            return code
        if col == 1:
            g_mark = '⭐ ' if code in self.global_favorites else ''
            t_mark = '★ ' if code in self.favorites else ''
            return ('🔊 ' if voice_played else '') + g_mark + t_mark + d['names'][sid]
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
        if col == 12:
            return str(align.get('gradient_label', '—')) if align else '—'
        if col == 13:
            c_sec_v = str(v3_info.get('compact_sector') or '')
            if c_sec_v:
                return f"{c_sec_v[:6]}({float(v3_info.get('compact_fs', 0.0)):.0f})"
            if not align:
                return '—'
            sec = str(align.get('sector') or '')
            fs = float(align.get('sector_follow_strength', 0.0))
            return f"{sec[:6]}({fs:.0f})" if sec else f"{fs:.0f}"
        if col == 14:
            return str(align.get('resonance_badge', '—')) if align else '—'
        if col == 15:
            return f"{int(align.get('days_tracked', 1))}日" if align else '—'
        if col == 16:
            return f"{float(align.get('cum_return_pct', 0.0)):+.2f}%" if align else '—'
        if col == 17:
            return f"+{float(align.get('mfe_pct', 0.0)):.1f}/-{float(align.get('drawdown_from_peak_pct', 0.0)):.1f}%" if align else '—'
        if col == 18:
            ebb_lbl = str(align.get('ebb_label') or '') if align else ''
            if ebb_lbl:
                return ebb_lbl
            kin_lbl = str(v3_info.get('kinetic_label') or '')
            trig_v = float(v3_info.get('trigger_break_px', 0.0) or 0.0)
            stop_v = float(v3_info.get('stop_px', 0.0) or 0.0)
            if trig_v > 0 and stop_v > 0:
                prefix = f"{kin_lbl} · " if kin_lbl else ""
                return f"{prefix}突{trig_v:.2f}/止{stop_v:.2f}"
            if kin_lbl:
                return kin_lbl
            if not align:
                return '—'
            return str(align.get('profit_state') or '—')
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


class _BackfillResult(QObject):
    ready = pyqtSignal(object)


class _BackfillJob(QRunnable):
    def __init__(self, result: _BackfillResult, days: int = 5):
        super().__init__()
        self.result = result
        self.days = int(days)

    def run(self):
        try:
            from ats.fusion.catcher_backfill import backfill_multiday_ledger
            payload = backfill_multiday_ledger(days=self.days)
        except Exception as exc:
            log.warning('多日捕手历史回补异常: %s', exc)
            payload = {'status': 'error', 'error': str(exc)}
        try:
            self.result.ready.emit(payload)
        except RuntimeError:
            pass


class StockCatchDialog(QDialog):
    favorite_toggled = pyqtSignal(str)
    current_row_changed = pyqtSignal(QModelIndex)
    _COL_DEFAULT_WIDTHS = (62, 92, 48, 52, 54, 64, 60, 64, 58, 58, 64, 78, 86, 86, 78, 64, 68, 82, 82)
    _COL_MIN_WIDTHS = (48, 60, 40, 42, 44, 50, 46, 48, 46, 44, 48, 56, 62, 62, 56, 48, 52, 60, 60)
    _COL_WEIGHTS = (
        0.050, 0.080, 0.040, 0.042, 0.045, 0.052, 0.050, 0.052, 0.048, 0.048, 0.055, 0.068,
        0.070, 0.068, 0.062, 0.048, 0.054, 0.064, 0.064,
    )

    def __init__(self, state_label, config_path, parent):
        super().__init__(parent, Qt.WindowType.Tool)
        self.setWindowTitle('潮汐个股捕手 · 全市场多维对齐与多日跟踪')
        self.resize(1240, 420)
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
        self._backfill_result = _BackfillResult(self)
        self._backfill_result.ready.connect(self._on_backfill_ready)
        self._backfill_running = False
        self._save_timer = QTimer(self)
        self._save_timer.setSingleShot(True)
        self._save_timer.setInterval(200)
        self._save_timer.timeout.connect(self.save)
        self._fit_timer = QTimer(self)
        self._fit_timer.setSingleShot(True)
        self._fit_timer.setInterval(60)
        self._fit_timer.timeout.connect(self._auto_fit_columns)
        self._opp_live_timer = QTimer(self)
        self._opp_live_timer.setInterval(1000)
        self._opp_rev_seen = -1
        self._opp_live_timer.timeout.connect(self._on_opp_timer_tick)
        self._last_user_nav_mono = 0.0
        self._active_view_mode = ''
        self._active_slot = None
        self._active_day = ''
        self._deferred_render_timer = QTimer(self)
        self._deferred_render_timer.setSingleShot(True)
        self._deferred_render_timer.setInterval(1800)
        self._deferred_render_timer.timeout.connect(lambda: self._render(force=False))
        self._last_valid_rect = None
        self.anchor_edge = None
        self.normal_geometry = None
        self.is_hidden_state = False
        self.stays_on_top = False
        self._in_snap_action = False
        self._is_programmatic_move = False
        self._closing = False
        self._closing_with_ats = False
        self._top_restore_dock = None
        self.leave_ticks = 0
        self.pool_button = QPushButton('信号池')
        self.pool_button.setCheckable(True)
        self.pool_button.setToolTip('查看截至游标的全部独立个股捕获记录；关闭后显示当前 Top 10。')
        self.pool_button.toggled.connect(self._refresh_mode)
        self.opportunity_button = QPushButton('🎯 今日机会')
        self.opportunity_button.setCheckable(True)
        self.opportunity_button.setToolTip('实时筛选当日可操作的捕获机会（黄金起爆/承接低吸/冲板窗口/分歧博弈，自动过滤已退潮破位）。')
        self.opportunity_button.toggled.connect(self._on_opportunity_toggled)
        self.v3_pendulum_button = QPushButton('🐎V3钟摆')
        self.v3_pendulum_button.setCheckable(True)
        self.v3_pendulum_button.setToolTip('严格因果按 V3 水量/紧凑题材/双层横向赛马/三段式底座排序（兼容实盘/盘后/历史回放）。')
        self.v3_pendulum_button.toggled.connect(self._on_v3_pendulum_toggled)
        self.exhaustion_sprint_button = QPushButton('⚡超跌反攻')
        self.exhaustion_sprint_button.setCheckable(True)
        self.exhaustion_sprint_button.setToolTip('下跌动能衰竭 + 开盘赛马五重穿透（开高/昨收/日V/昨高/3V）+ 3V/5V/10V 压力门禁与止损位量化，与V3钟摆独立区分。')
        self.exhaustion_sprint_button.toggled.connect(self._on_exhaustion_sprint_toggled)
        self.main_uptrend_button = QPushButton('📈主升结构')
        self.main_uptrend_button.setCheckable(True)
        self.main_uptrend_button.setToolTip('日线长周期多头主升结构（🚀底转主升 / 🎯主升回踩 / 📈通道主升），过滤短线杂毛与高位乖离，给出清晰日线结构守位。')
        self.main_uptrend_button.toggled.connect(self._on_main_uptrend_toggled)
        self.buyable_only_button = QPushButton('仅可买')
        self.buyable_only_button.setCheckable(True)
        self.buyable_only_button.setChecked(True)
        self.buyable_only_button.setToolTip('仅显示当前仍有涨停/买点空间的未封板机会；取消勾选可同时查看已封涨停观察股。')
        self.buyable_only_button.toggled.connect(self._refresh_mode)
        self.multiday_button = QPushButton('📅 多日跟踪')
        self.multiday_button.setCheckable(True)
        self.multiday_button.setToolTip('查看跨日持续跟踪账本（包含主升浪累计浮盈、跟踪天数与盈利状态）。')
        self.multiday_button.toggled.connect(self._on_multiday_toggled)
        self.strong_only_button = QPushButton('去弱留强 G2+')
        self.strong_only_button.setCheckable(True)
        self.strong_only_button.setToolTip('仅保留板块跟随强劲且处于 G2/G3/G4 留强梯队的标的。')
        self.strong_only_button.toggled.connect(self._refresh_mode)
        self.ebb_only_button = QPushButton('🌊 仅看退潮')
        self.ebb_only_button.setCheckable(True)
        self.ebb_only_button.setToolTip('仅显示当前已触发退潮预警或退潮破位警报的标的。')
        self.ebb_only_button.toggled.connect(self._on_ebb_only_toggled)
        self.voice_button = QPushButton('🔊 持续播报')
        self.voice_button.setCheckable(True)
        try:
            from ats.ui.market_tide_dialog import is_tide_voice_alert_enabled
            self.voice_button.setChecked(is_tide_voice_alert_enabled())
        except Exception:
            self.voice_button.setChecked(True)
        self.voice_button.setToolTip('开启或关闭潮汐捕手、板块轮转与多日主升持续语音播报。')
        self.voice_button.toggled.connect(self._on_voice_toggled)
        self.favorite_button = QPushButton('★ 重点')
        self.favorite_button.setCheckable(True)
        self.favorite_button.setEnabled(False)
        self.favorite_button.setToolTip('将当前选中的个股设为或取消潮汐重点关注（跨会话持久化）。')
        self.favorite_button.clicked.connect(self._toggle_selected_favorite)
        self.detail_button = QPushButton('📈 轨迹明细')
        self.detail_button.setEnabled(False)
        self.detail_button.setToolTip('查看当前选中个股的跨日分日轨迹明细、累计浮盈曲线并联动自选。')
        self.detail_button.clicked.connect(self._open_selected_track_detail)
        self.backfill_button = QPushButton('📥 回补5日')
        self.backfill_button.setToolTip('从近5日分钟缓存与历史热榜自动回补多日跟踪账本（后台运行不阻塞界面）。')
        self.backfill_button.clicked.connect(self._start_backfill)
        self.sync_fav_button = QPushButton('⭐ 同步留强')
        self.sync_fav_button.setToolTip('将当前 G3/G4 多日留强标的同步至全系统重点关注池。')
        self.sync_fav_button.clicked.connect(lambda: self.sync_strong_to_global_favorites())
        self.export_review_button = QPushButton('📊 导出复盘')
        self.export_review_button.setToolTip('导出多日跟踪与退潮避险复盘统计报表（CSV 与 Markdown）。')
        self.export_review_button.clicked.connect(lambda: self.export_review_report())
        self.v3_backtest_button = QPushButton('📊V3回测')
        self.v3_backtest_button.setToolTip('后台非阻塞运行近多日 V3/V8/V10 消融回测验证，双击成交行可一键跳转潮汐对应交易日与分钟槽位。')
        self.v3_backtest_button.clicked.connect(self._open_v3_backtest_dialog)
        self.auto_col_button = QPushButton('自动列')
        self.auto_col_button.setToolTip('按当前窗口宽度自动缩放各列宽；右键表头也可自动适配或恢复默认。')
        self.auto_col_button.clicked.connect(lambda: self._auto_fit_columns(enable_auto=True, save=True))
        self.search = QLineEdit()
        self.search.setPlaceholderText('搜代码 / 名称')
        self.search.textChanged.connect(lambda *_args: self._render(force=True))
        self.stats_bar = QLabel('📊 跟踪 0 只 | 等待信号对齐统计')
        self.stats_bar.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        self.stats_bar.setStyleSheet(
            'QLabel { background: #161b22; color: #cbd5e1; border: 1px solid #30363d; '
            'border-radius: 4px; padding: 3px 8px; font-size: 11px; }'
        )
        self.status = QLabel()
        self.status.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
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
        self.view.setSortingEnabled(True)
        header.setSortIndicatorShown(False)
        header.setSortIndicator(-1, Qt.SortOrder.DescendingOrder)
        self.model.clear_sort()
        header.sortIndicatorChanged.connect(self._on_sort_indicator_changed)
        header.sectionResized.connect(self._on_header_section_resized)
        self.view.selectionModel().currentRowChanged.connect(self._on_current_row_changed)
        self.view.installEventFilter(self)
        self.view.viewport().installEventFilter(self)
        self.search.setMinimumWidth(40)
        for _btn in (
            self.pool_button,
            self.opportunity_button,
            self.v3_pendulum_button,
            self.exhaustion_sprint_button,
            self.main_uptrend_button,
            self.buyable_only_button,
            self.multiday_button,
            self.strong_only_button,
            self.ebb_only_button,
            self.voice_button,
            self.favorite_button,
            self.detail_button,
            self.backfill_button,
            self.sync_fav_button,
            self.export_review_button,
            self.v3_backtest_button,
            self.auto_col_button,
        ):
            _btn.setStyleSheet('QPushButton { padding: 2px 3px; font-size: 11px; }')
        controls = QHBoxLayout()
        controls.setSpacing(3)
        controls.addWidget(self.pool_button)
        controls.addWidget(self.opportunity_button)
        controls.addWidget(self.v3_pendulum_button)
        controls.addWidget(self.exhaustion_sprint_button)
        controls.addWidget(self.main_uptrend_button)
        controls.addWidget(self.buyable_only_button)
        controls.addWidget(self.multiday_button)
        controls.addWidget(self.strong_only_button)
        controls.addWidget(self.search, 1)
        actions = QHBoxLayout()
        actions.setSpacing(3)
        actions.addWidget(self.ebb_only_button)
        actions.addWidget(self.voice_button)
        actions.addWidget(self.favorite_button)
        actions.addWidget(self.detail_button)
        actions.addWidget(self.backfill_button)
        actions.addWidget(self.v3_backtest_button)
        actions.addWidget(self.sync_fav_button)
        actions.addWidget(self.export_review_button)
        actions.addStretch(1)
        actions.addWidget(self.auto_col_button)
        layout = QVBoxLayout(self)
        layout.addLayout(controls)
        layout.addLayout(actions)
        layout.addWidget(self.stats_bar)
        layout.addWidget(self.status)
        layout.addWidget(self.view)
        self._magnetic_dock = bind_qt_magnetic_dock(
            self,
            title='个股捕手',
            accent_color='#22c55e',
            margin=35,
            allow_bottom=True,
            min_width=480,
            min_height=240,
            on_state_saved=self._on_magnetic_state_saved,
            on_status_message=self._on_magnetic_status,
            on_after_show=self._on_after_dock_show,
        )
        self.snap_timer = QTimer(self)
        self.snap_timer.setSingleShot(True)
        self.snap_timer.timeout.connect(self._on_snap_timer_timeout)
        self.hover_timer = QTimer(self)
        self.hover_timer.setInterval(100)
        self.hover_timer.timeout.connect(self._on_hover_timer_timeout)
        bind_top_shortcut(self, self._toggle_stay_on_top)
        config = load_config_node(_CONFIG_NODE, {}, config_path=self.config_path)
        if isinstance(config, dict):
            self._restore_window_geometry(config)
            if 'auto_fit' in config:
                self._auto_fit_enabled = bool(config.get('auto_fit'))
            for btn, key in (
                (self.pool_button, 'pool'),
                (self.opportunity_button, 'opportunity_only'),
                (self.v3_pendulum_button, 'v3_pendulum'),
                (self.exhaustion_sprint_button, 'exhaustion_sprint'),
                (self.main_uptrend_button, 'main_uptrend'),
                (self.multiday_button, 'multiday'),
                (self.strong_only_button, 'strong_only'),
                (self.ebb_only_button, 'ebb_only'),
            ):
                btn.blockSignals(True)
                btn.setChecked(bool(config.get(key)))
                btn.blockSignals(False)
            sort_col = int(config.get('sort_column', -1))
            sort_ord_raw = str(config.get('sort_order') or 'desc').lower()
            sort_ord = Qt.SortOrder.AscendingOrder if sort_ord_raw == 'asc' else Qt.SortOrder.DescendingOrder
            if 0 <= sort_col < len(StockCatchModel.HEADERS):
                header = self.view.horizontalHeader()
                header.setSortIndicatorShown(True)
                self.view.sortByColumn(sort_col, sort_ord)
            if 'buyable_only' in config:
                self.buyable_only_button.blockSignals(True)
                self.buyable_only_button.setChecked(bool(config.get('buyable_only')))
                self.buyable_only_button.blockSignals(False)
            if self.opportunity_button.isChecked() and self.multiday_button.isChecked():
                self.multiday_button.blockSignals(True)
                self.multiday_button.setChecked(False)
                self.multiday_button.blockSignals(False)
            if self.opportunity_button.isChecked() and self.ebb_only_button.isChecked():
                self.ebb_only_button.blockSignals(True)
                self.ebb_only_button.setChecked(False)
                self.ebb_only_button.blockSignals(False)
        self._sync_opportunity_controls()
        if self.is_hidden_state and (self._is_live_refresh_mode() or self.multiday_button.isChecked()):
            self._render(force=True)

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
                widths = [max(20, int(self._COL_MIN_WIDTHS[col] * scale)) for col in cols]
                excess = sum(widths) - vw
                if excess > 0:
                    for idx_o in sorted(range(len(cols)), key=lambda i: widths[i], reverse=True):
                        if excess <= 0:
                            break
                        take = min(excess, max(0, widths[idx_o] - 20))
                        widths[idx_o] -= take
                        excess -= take
                for col, w_px in zip(cols, widths):
                    self.view.setColumnWidth(col, w_px)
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

    def _on_sort_indicator_changed(self, col: int, _order: Qt.SortOrder):
        header = self.view.horizontalHeader()
        header.setSortIndicatorShown(int(col) >= 0)
        self._save_timer.start()

    def _reset_default_sort(self):
        header = self.view.horizontalHeader()
        header.blockSignals(True)
        try:
            header.setSortIndicator(-1, Qt.SortOrder.DescendingOrder)
            header.setSortIndicatorShown(False)
        finally:
            header.blockSignals(False)
        self.model.clear_sort()
        self.save()

    def _show_header_menu(self, pos):
        menu = QMenu(self.view)
        act_clear_sort = menu.addAction('恢复默认排序')
        menu.addSeparator()
        act_auto = menu.addAction('自动适配列宽（随窗口缩放）')
        act_reset = menu.addAction('恢复默认列宽')
        chosen = menu.exec(self.view.horizontalHeader().mapToGlobal(pos))
        if chosen == act_clear_sort:
            self._reset_default_sort()
        elif chosen == act_auto:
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
        restored_rect = None
        rect_data = config.get('window_rect')
        if isinstance(rect_data, (list, tuple)) and len(rect_data) == 4:
            try:
                x, y, w, h = (int(v) for v in rect_data)
                if w >= 360 and h >= 200:
                    clamped = self._clamp_to_screens(x, y, w, h)
                    self.resize(clamped.size())
                    self.move(clamped.topLeft())
                    self._last_valid_rect = QRect(clamped)
                    restored_rect = clamped
            except (TypeError, ValueError):
                pass
        if restored_rect is None:
            encoded = config.get('geometry')
            if isinstance(encoded, str) and encoded:
                if self.restoreGeometry(QByteArray.fromHex(encoded.encode('ascii', errors='ignore'))):
                    g = self.geometry()
                    if g.width() >= 360 and g.height() >= 200:
                        clamped = self._clamp_to_screens(g.x(), g.y(), g.width(), g.height())
                        self.resize(clamped.size())
                        self.move(clamped.topLeft())
                        self._last_valid_rect = QRect(clamped)
                        restored_rect = clamped
        if bool(config.get('stays_on_top', False)):
            self._magnetic_dock.on_stays_on_top_changed(True)
            set_seamless_stay_on_top(self, True)
            return
        if restored_rect is not None and (config.get('anchor_edge') or config.get('is_hidden_state')):
            self._magnetic_dock.restore_snapshot_geometry(
                (restored_rect.x(), restored_rect.y(), restored_rect.width(), restored_rect.height()),
                edge=config.get('anchor_edge'),
                hidden=bool(config.get('is_hidden_state', False)),
                infer_edge='anchor_edge' not in config,
            )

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
        if visible is None and getattr(self, '_closing', False):
            return
        if self.anchor_edge and self.normal_geometry is not None:
            rect = QRect(self.normal_geometry)
        else:
            rect = self._capture_valid_rect()
        save_config_node(_CONFIG_NODE, dict(
            geometry=self.saveGeometry().toHex().data().decode('ascii'),
            window_rect=[int(rect.x()), int(rect.y()), int(rect.width()), int(rect.height())],
            anchor_edge=self._magnetic_dock.get_anchor_edge(),
            is_hidden_state=bool(getattr(self, 'is_hidden_state', False)),
            stays_on_top=bool(getattr(self, 'stays_on_top', False)),
            pool=self.pool_button.isChecked(),
            opportunity_only=self.opportunity_button.isChecked(),
            v3_pendulum=self.v3_pendulum_button.isChecked(),
            exhaustion_sprint=self.exhaustion_sprint_button.isChecked(),
            main_uptrend=self.main_uptrend_button.isChecked(),
            buyable_only=self.buyable_only_button.isChecked(),
            multiday=self.multiday_button.isChecked(),
            strong_only=self.strong_only_button.isChecked(),
            ebb_only=self.ebb_only_button.isChecked(),
            sort_column=int(self.model._sort_column),
            sort_order=('asc' if self.model._sort_order == Qt.SortOrder.AscendingOrder else 'desc'),
            auto_fit=bool(self._auto_fit_enabled),
            visible=(self.isVisible() or bool(getattr(self, 'is_hidden_state', False))) if visible is None else visible,
        ), config_path=self.config_path)
        fn = getattr(self.view, 'save_header_state', None)
        if callable(fn):
            try:
                fn(sync=True)
            except Exception:
                pass

    def is_open_for_restore(self) -> bool:
        return not getattr(self, '_closing', False) and (
            self.isVisible() or bool(getattr(self, 'is_hidden_state', False))
        )

    def _is_closing_with_ats(self) -> bool:
        if getattr(self, '_closing_with_ats', False) or os.environ.get('ATS_IS_CLOSING') == '1':
            return True
        app = QApplication.instance()
        if app is not None and bool(app.property('is_app_exiting')):
            return True
        parent = self.parent()
        for _ in range(6):
            if parent is None:
                break
            if (
                getattr(parent, '_closing_with_ats', False)
                or getattr(parent, '_is_closing', False)
                or getattr(parent, '_is_exiting', False)
            ):
                return True
            parent = parent.parent() if hasattr(parent, 'parent') else None
        return False

    def _is_live_refresh_mode(self) -> bool:
        return bool(
            self.opportunity_button.isChecked()
            or self.exhaustion_sprint_button.isChecked()
            or self.main_uptrend_button.isChecked()
        )

    def _is_active_or_docked(self) -> bool:
        return self.is_open_for_restore()

    def _update_dock_window_title(self, mode_label: str = '', shown: Optional[int] = None, total: Optional[int] = None):
        if not mode_label or shown is None:
            title = '潮汐个股捕手'
        elif total is not None and int(total) > 0 and int(total) != int(shown):
            title = f'潮汐个股捕手 | {mode_label} (过滤后 {int(shown)} 只 / 共 {int(total)} 只)'
        else:
            title = f'潮汐个股捕手 | {mode_label} (共 {int(shown)} 只)'
        if self.windowTitle() != title:
            self.setWindowTitle(title)

    def _on_snap_timer_timeout(self):
        self._magnetic_dock.detect_and_snap()

    def _on_hover_timer_timeout(self):
        self._magnetic_dock.check_hover()

    def _on_magnetic_state_saved(self):
        if self.anchor_edge and self.normal_geometry is not None:
            self._last_valid_rect = QRect(self.normal_geometry)
        self._save_timer.start()

    def _on_magnetic_status(self, message: str):
        if hasattr(self, 'status'):
            self.status.setText(str(message))

    def _on_after_dock_show(self, was_hidden: bool):
        if self.anchor_edge and self.normal_geometry is not None:
            self._last_valid_rect = QRect(self.normal_geometry)
        if not was_hidden:
            return
        parent = self.parent()
        if parent is not None and hasattr(parent, '_update_stock_catch'):
            try:
                parent._update_stock_catch()
            except Exception:
                pass
        else:
            self._render(force=True)

    def show_normal_position(self):
        self._magnetic_dock.show_normal_position(from_group_toggle=False)

    def hide_to_edge(self):
        return self._magnetic_dock.hide_to_edge()

    def _toggle_stay_on_top(self):
        enable = not self.stays_on_top
        if enable:
            edge = self._magnetic_dock.get_anchor_edge()
            rect = QRect(self.normal_geometry or self.geometry())
            self._top_restore_dock = (edge, rect, bool(self.is_hidden_state)) if edge else None
            self.snap_timer.stop()
            self.hover_timer.stop()
            self._magnetic_dock.on_stays_on_top_changed(True)
        set_seamless_stay_on_top(self, enable)
        if not enable and self._top_restore_dock:
            edge, rect, was_hidden = self._top_restore_dock
            self._top_restore_dock = None
            self._magnetic_dock.apply_arranged_geometry(edge, (rect.x(), rect.y(), rect.width(), rect.height()))
            if was_hidden:
                self._magnetic_dock.hide_to_edge()
        self._save_timer.start()

    def keyPressEvent(self, event):
        if self._magnetic_dock.handle_key_press(event):
            return
        super().keyPressEvent(event)

    def showEvent(self, event):
        was_closed = getattr(self, '_closing', False)
        self._closing = False
        self._closing_with_ats = False
        if was_closed:
            self._magnetic_dock.on_window_reopened()
        super().showEvent(event)
        if (
            self._last_valid_rect is not None
            and not self.anchor_edge
            and not self.isMinimized()
            and not getattr(self, '_dock_restoring_from_handle', False)
            and not getattr(self, '_in_snap_action', False)
            and not getattr(self, 'is_hidden_state', False)
        ):
            if self.pos() != self._last_valid_rect.topLeft() or self.size() != self._last_valid_rect.size():
                self.resize(self._last_valid_rect.size())
                self.move(self._last_valid_rect.topLeft())
        if (
            self.anchor_edge
            and not self.is_hidden_state
            and not self.stays_on_top
            and not self.isMaximized()
            and not self.isFullScreen()
            and not self.hover_timer.isActive()
        ):
            self.leave_ticks = 0
            self.hover_timer.start()
        if self._auto_fit_enabled:
            self._fit_timer.start()
        if self._is_live_refresh_mode():
            self._opp_live_timer.setInterval(3000)
            self._opp_live_timer.start()
            self._render(force=True)

    def hideEvent(self, event):
        docked = bool(getattr(self, 'is_hidden_state', False)) and not getattr(self, '_closing', False)
        if docked and self._is_live_refresh_mode():
            self._opp_live_timer.setInterval(10000)
            if not self._opp_live_timer.isActive():
                self._opp_live_timer.start()
        else:
            self._opp_live_timer.stop()
        self.snap_timer.stop()
        self.hover_timer.stop()
        super().hideEvent(event)

    def moveEvent(self, event):
        super().moveEvent(event)
        if not hasattr(self, 'snap_timer'):
            return
        if (
            self.is_hidden_state
            or self.isMaximized()
            or self.isFullScreen()
            or self._in_snap_action
            or self.stays_on_top
        ):
            self.snap_timer.stop()
        elif self.isVisible():
            self.snap_timer.start(300)
        if (
            self.isVisible()
            and not self.isMinimized()
            and not self._in_snap_action
            and not self.is_hidden_state
        ):
            self._capture_valid_rect()
            self._save_timer.start()

    def resizeEvent(self, event):
        super().resizeEvent(event)
        if self.isVisible() and not self.isMinimized() and not self.is_hidden_state:
            self._capture_valid_rect()
            if (
                self.anchor_edge
                and not (self.isMaximized() or self.isFullScreen() or self._in_snap_action)
            ):
                self.normal_geometry = self.geometry()
            if self._auto_fit_enabled:
                self._fit_timer.start()
            self._save_timer.start()

    def closeEvent(self, event):
        if getattr(self, '_closing', False):
            super().closeEvent(event)
            return
        closing_with_ats = self._is_closing_with_ats()
        restore_visible = bool(self.is_open_for_restore() and closing_with_ats)
        self._closing = True
        self._opp_live_timer.stop()
        self._fit_timer.stop()
        self.snap_timer.stop()
        self.hover_timer.stop()
        self._capture_valid_rect()
        self.save(visible=restore_visible)
        self._magnetic_dock.on_window_closed()
        self.update_frame(None, 0, '')
        super().closeEvent(event)

    def _sync_opportunity_controls(self):
        is_opp = self.opportunity_button.isChecked()
        is_ex = self.exhaustion_sprint_button.isChecked()
        is_mu = self.main_uptrend_button.isChecked()
        live_mode = self._is_live_refresh_mode()
        self.buyable_only_button.setVisible(is_opp or is_ex or is_mu)
        self.buyable_only_button.setEnabled(is_opp or is_ex or is_mu)
        if self._is_active_or_docked() and live_mode:
            self._opp_live_timer.setInterval(3000 if self.isVisible() else 10000)
            if not self._opp_live_timer.isActive():
                self._opp_live_timer.start()
        else:
            self._opp_live_timer.stop()

    def _on_opportunity_toggled(self, checked: bool):
        if checked:
            for btn in (self.v3_pendulum_button, self.exhaustion_sprint_button, self.main_uptrend_button, self.multiday_button, self.ebb_only_button):
                if btn.isChecked():
                    btn.blockSignals(True)
                    btn.setChecked(False)
                    btn.blockSignals(False)
        self._sync_opportunity_controls()
        self._refresh_mode()

    def _on_v3_pendulum_toggled(self, checked: bool):
        if checked:
            for btn in (self.opportunity_button, self.exhaustion_sprint_button, self.main_uptrend_button, self.multiday_button, self.ebb_only_button):
                if btn.isChecked():
                    btn.blockSignals(True)
                    btn.setChecked(False)
                    btn.blockSignals(False)
        self._sync_opportunity_controls()
        self._refresh_mode()

    def _on_exhaustion_sprint_toggled(self, checked: bool):
        if checked:
            for btn in (self.opportunity_button, self.v3_pendulum_button, self.main_uptrend_button, self.multiday_button, self.ebb_only_button):
                if btn.isChecked():
                    btn.blockSignals(True)
                    btn.setChecked(False)
                    btn.blockSignals(False)
        self._sync_opportunity_controls()
        self._refresh_mode()

    def _on_main_uptrend_toggled(self, checked: bool):
        if checked:
            for btn in (self.opportunity_button, self.v3_pendulum_button, self.exhaustion_sprint_button, self.multiday_button, self.ebb_only_button):
                if btn.isChecked():
                    btn.blockSignals(True)
                    btn.setChecked(False)
                    btn.blockSignals(False)
        self._sync_opportunity_controls()
        self._refresh_mode()

    def _on_multiday_toggled(self, checked: bool):
        if checked:
            for btn in (self.opportunity_button, self.v3_pendulum_button, self.exhaustion_sprint_button, self.main_uptrend_button):
                if btn.isChecked():
                    btn.blockSignals(True)
                    btn.setChecked(False)
                    btn.blockSignals(False)
        self._sync_opportunity_controls()
        self._refresh_mode()

    def _on_ebb_only_toggled(self, checked: bool):
        if checked:
            for btn in (self.opportunity_button, self.v3_pendulum_button, self.exhaustion_sprint_button, self.main_uptrend_button):
                if btn.isChecked():
                    btn.blockSignals(True)
                    btn.setChecked(False)
                    btn.blockSignals(False)
        self._sync_opportunity_controls()
        self._refresh_mode()

    def _open_v3_backtest_dialog(self):
        dlg = getattr(self, '_v3_bt_dialog', None)
        if dlg is None:
            parent = self.parent()
            dlg = V3BacktestVerifyDialog(
                parent=self,
                host=getattr(parent, '_host_ref', None) if parent is not None else None,
                on_locate_tide=getattr(parent, '_jump_to_v3_replay', None) if parent is not None else None,
            )
            if parent is not None and hasattr(parent, '_jump_to_v3_replay'):
                dlg.jump_requested.connect(parent._jump_to_v3_replay)
            self._v3_bt_dialog = dlg
        dlg.show()
        dlg.raise_()
        dlg.activateWindow()

    def _on_opp_timer_tick(self):
        # 仅做轻量版本号比对：引擎数据未推进（与底层刷新周期对齐）时零计算、零重建
        try:
            from power_mode_bridge import get_power_mode as _pmb_mode
            pmode = _pmb_mode()
            if pmode == "deep_low_power":
                desired = 120000
            elif self.isVisible():
                desired = 3000
            else:
                desired = 10000
            if self._opp_live_timer.interval() != desired:
                self._opp_live_timer.setInterval(desired)
        except Exception:
            pass
        if not (self._is_active_or_docked() and self.opportunity_button.isChecked()):
            return
        from ats.fusion.catcher_alignment import CatcherAlignmentEngine
        if CatcherAlignmentEngine.get_instance().data_revision != self._opp_rev_seen:
            self._render()

    def _refresh_mode(self):
        self._sync_opportunity_controls()
        self._save_timer.start()
        self._render(force=True)

    def _on_voice_toggled(self, checked: bool):
        try:
            from ats.ui.market_tide_dialog import set_tide_voice_alert_enabled
            set_tide_voice_alert_enabled(bool(checked))
        except Exception:
            pass

    @staticmethod
    def _frame_key(frame):
        if frame is None:
            return None
        return (id(frame), int(frame.get('version', 0)), int(frame.get('latest', -1)), frame.get('day', ''))

    def _selected_code(self):
        index = self.view.currentIndex()
        if not index.isValid() or not (0 <= index.row() < self.model.rowCount()):
            return ''
        code = self.model.data(self.model.index(index.row(), 0))
        return str(code or '')

    def update_favorite_button(self):
        code = self._selected_code()
        self.favorite_button.setEnabled(bool(code))
        self.favorite_button.setChecked(bool(code and code in self.model.favorites))
        if hasattr(self, 'detail_button'):
            self.detail_button.setEnabled(bool(code))

    def _refresh_global_favorites(self):
        try:
            from global_favorites import GlobalFavoriteManager
            self.model.set_global_favorites(GlobalFavoriteManager().get_favorite_stocks())
        except Exception:
            pass

    def _open_selected_track_detail(self):
        code = self._selected_code()
        if not code:
            return
        from ats.ui.catcher_stock_detail_dialog import open_catcher_track_detail
        par = self.parentWidget()
        link_cb = getattr(par, '_emit_link_stock', None) if par is not None else None
        open_catcher_track_detail(
            code,
            parent=self,
            on_link_stock=link_cb,
            on_favorite_changed=lambda _c, _f: self._refresh_global_favorites(),
        )

    def _start_backfill(self):
        if getattr(self, '_backfill_running', False):
            return
        self._backfill_running = True
        self.backfill_button.setEnabled(False)
        self.backfill_button.setText('回补中...')
        self.status.setText('正在后台回补近5日分钟缓存与热榜多日跟踪记录...')
        QThreadPool.globalInstance().start(_BackfillJob(self._backfill_result, days=5))

    def _on_backfill_ready(self, payload: dict):
        self._backfill_running = False
        self.backfill_button.setEnabled(True)
        self.backfill_button.setText('📥 回补5日')
        if not isinstance(payload, dict) or payload.get('status') != 'ok':
            err = (payload or {}).get('error', '无可用缓存') if isinstance(payload, dict) else '失败'
            self.status.setText(f'多日回补未完成：{err}')
            return
        self.multiday_button.setChecked(True)
        self._render(force=True)
        self.status.setText(
            f"回补完成({len(payload.get('days', ()))}日) · 跟踪 {payload.get('tracked_total', 0)} 只 · "
            f"留强 {payload.get('active_strong', 0)} 只 · 胜率 {payload.get('win_rate', 0):.1f}%"
        )

    def sync_strong_to_global_favorites(self, *, favorite_manager=None, min_gradient: int = 3) -> int:
        """将当前 G3/G4 留强标的同步至全系统重点关注池（支持注入 favorite_manager 隔离测试）。"""
        from ats.fusion.catcher_alignment import CatcherAlignmentEngine
        eng = CatcherAlignmentEngine.get_instance()
        rows = [
            r for r in eng.get_tracked_rows(only_strong=True)
            if int(r.get('gradient', 0)) >= min_gradient
        ]
        if not rows:
            self.status.setText('暂无 G3/G4 留强标的需要同步至自选重点池')
            return 0
        mgr = favorite_manager
        if mgr is None:
            from global_favorites import GlobalFavoriteManager
            mgr = GlobalFavoriteManager()
        codes = [str(r['code']).zfill(6) for r in rows]
        added = 0
        try:
            if hasattr(mgr, 'add_favorites_batch'):
                mgr.add_favorites_batch(codes)
                added = len(codes)
            elif hasattr(mgr, 'add_favorite_stock'):
                for c in codes:
                    mgr.add_favorite_stock(c)
                    added += 1
        except Exception as exc:
            log.warning('同步留强股至全系统重点池失败: %s', exc)
        if hasattr(mgr, 'get_favorite_stocks'):
            try:
                self.model.set_global_favorites(mgr.get_favorite_stocks())
            except Exception:
                pass
        self.status.setText(f'⭐ 已将 {added} 只 G{min_gradient}+ 留强标的同步至全系统重点关注池')
        return added

    def export_review_report(self, *, output_dir: Optional[str] = None) -> Dict[str, Any]:
        """导出多日捕手与退潮避险复盘报表（CSV + Markdown）。"""
        from ats.fusion.catcher_alignment import CatcherAlignmentEngine
        eng = CatcherAlignmentEngine.get_instance()
        try:
            res = eng.export_review(output_dir=output_dir)
            csv_p = str(res.get('csv_path') or '')
            ea = (res.get('report') or {}).get('ebb_attribution') or {}
            self.status.setText(
                f"📊 复盘报告已导出 · 退潮{ea.get('ebb_triggered_count', 0)}只 · "
                f"均避险{ea.get('avg_avoided_dd_pct', 0.0):+.2f}% -> {csv_p}"
            )
            return res
        except Exception as exc:
            log.warning('导出多日捕手复盘报告失败: %s', exc)
            self.status.setText(f'导出复盘失败：{exc}')
            return {'error': str(exc)}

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
        if self._is_active_or_docked() and self._frame_key(self._requested[0]) == self._frame_key(frame):
            self._completed = (frame, timeline, error, self._frame_key(frame))
            self._completed_checkpoint = checkpoint
        if self._is_active_or_docked():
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

    def _refresh_stats_bar(self):
        try:
            from ats.fusion.catcher_alignment import CatcherAlignmentEngine
            eng = CatcherAlignmentEngine.get_instance()
            st = eng.get_stats()
            rot = eng.get_latest_rotation_text()
            txt = st.get('summary_text', '📊 跟踪 0 只')
            if rot:
                txt += f' | {rot}'
            req_frame, req_slot, _req_mode = self._requested
            v3_sum = eng.get_v3_market_summary(
                frame=req_frame,
                slot=req_slot if req_frame is not None else None,
            )
            nvr = v3_sum.get('mkt_water_norm_vr')
            if nvr is not None:
                txt += f" | 💧{float(nvr):.2f}x {v3_sum.get('wave_short', '')}".rstrip()
            if v3_sum.get('handoff_text'):
                txt += f" | {v3_sum['handoff_text']}"
            if self.stats_bar.text() != txt:
                self.stats_bar.setText(txt)
        except Exception:
            pass

    def eventFilter(self, watched, event):
        view = getattr(self, 'view', None)
        if view is not None:
            etype = event.type()
            if watched is view and etype == QEvent.Type.KeyPress and event.key() in (
                Qt.Key.Key_Up, Qt.Key.Key_Down, Qt.Key.Key_PageUp, Qt.Key.Key_PageDown,
                Qt.Key.Key_Home, Qt.Key.Key_End, Qt.Key.Key_Left, Qt.Key.Key_Right,
            ):
                self._last_user_nav_mono = time.monotonic()
            elif watched is view.viewport() and etype in (QEvent.Type.MouseButtonPress, QEvent.Type.Wheel):
                self._last_user_nav_mono = time.monotonic()
        return super().eventFilter(watched, event)

    def _is_user_navigating(self, grace_sec: float = 1.8) -> bool:
        if (time.monotonic() - float(getattr(self, '_last_user_nav_mono', 0.0) or 0.0)) < grace_sec:
            return True
        return QApplication.mouseButtons() != Qt.MouseButton.NoButton

    def _apply_model_update_preserving_view(self, apply_fn) -> Optional[bool]:
        cur_idx = self.view.currentIndex()
        selected_code = self._selected_code()
        cur_row = cur_idx.row() if cur_idx.isValid() else -1
        cur_col = cur_idx.column() if cur_idx.isValid() else 0
        v_scroll = self.view.verticalScrollBar().value()
        h_scroll = self.view.horizontalScrollBar().value()
        had_focus = self.view.hasFocus()

        self._updating_model = True
        try:
            res = apply_fn()
            if res is None:
                if hasattr(self, '_deferred_render_timer'):
                    self._deferred_render_timer.start(1800)
                return None
            self.view.setEnabled(True)
            if res is True:
                match = self.model.find_row_by_code(selected_code)
                if match is None and cur_row >= 0 and self.model.rowCount() > 0:
                    match = min(cur_row, self.model.rowCount() - 1)
                if match is not None and self.model.columnCount() > 0:
                    target_col = max(0, min(cur_col, self.model.columnCount() - 1))
                    self.view.selectionModel().setCurrentIndex(
                        self.model.index(match, target_col),
                        QItemSelectionModel.SelectionFlag.ClearAndSelect | QItemSelectionModel.SelectionFlag.Rows,
                    )
                self.view.verticalScrollBar().setValue(v_scroll)
                self.view.horizontalScrollBar().setValue(h_scroll)
                if had_focus and not self.view.hasFocus():
                    self.view.setFocus(Qt.FocusReason.OtherFocusReason)
            return bool(res)
        finally:
            self._updating_model = False

    def _render(self, *, force: bool = False):
        self._refresh_stats_bar()
        query = self.search.text().strip().casefold()
        if self.main_uptrend_button.isChecked():
            from ats.fusion.catcher_alignment import CatcherAlignmentEngine
            eng = CatcherAlignmentEngine.get_instance()
            req_frame, req_slot, _req_mode = self._requested
            req_key = self._frame_key(req_frame)
            only_buy = self.buyable_only_button.isChecked()
            mu_stamp = ('main_uptrend', req_key, req_slot, only_buy, query, eng.data_revision)
            if not force and self._stamp == mu_stamp:
                return
            res = eng.build_main_uptrend_view(
                frame=req_frame,
                slot=req_slot if req_frame is not None else None,
                limit=60,
                only_actionable=only_buy,
            )
            rows = list(res.get('rows') or ())
            if query:
                rows = [
                    r for r in rows
                    if query in str(r.get('code', '')).casefold()
                    or query in str(r.get('name', '')).casefold()
                    or query in str(r.get('sector', '')).casefold()
                ]
            same_mode = (self._active_view_mode == 'main_uptrend')
            cur_day = str((req_frame or {}).get('day', '') or '')
            same_slot = (self._active_slot == req_slot and self._active_day == cur_day)
            if not same_mode or not self.model.is_same_default_rows('opp', rows):
                defer_reorder = (not force and same_mode and same_slot and self._is_user_navigating())
                applied = self._apply_model_update_preserving_view(
                    lambda: self.model.set_opportunity_rows(rows, defer_if_reorder=defer_reorder)
                )
                if applied is None:
                    return
            self._active_view_mode = 'main_uptrend'
            self._active_slot = req_slot
            self._active_day = cur_day
            self._stamp = mu_stamp
            self.update_favorite_button()
            sm = res.get('summary') or {}
            if sm.get('loading'):
                self._update_dock_window_title('主升结构', 0, 0)
                self.status.setText(f"📈 主升结构 · {res.get('day', '')} · 正在后台构建日线主升档案...")
                return
            top_s = ' / '.join(sm.get('top_sectors') or ())
            s_tag = f" · 聚焦:{top_s}" if top_s else ''
            self._update_dock_window_title('主升结构', len(rows), len(rows))
            self.status.setText(
                f"📈 主升结构 · {res.get('day', '')} {res.get('clock', '')} · 展示 {len(rows)} 只"
                f" · 底转{int(sm.get('base_cnt', 0))} / 回踩{int(sm.get('pullback_cnt', 0))}"
                f" / 通道{int(sm.get('channel_cnt', 0))} / 乖离{int(sm.get('overext_cnt', 0))}{s_tag}"
            )
            return
        if self.exhaustion_sprint_button.isChecked():
            from ats.fusion.catcher_alignment import CatcherAlignmentEngine
            eng = CatcherAlignmentEngine.get_instance()
            req_frame, req_slot, _req_mode = self._requested
            req_key = self._frame_key(req_frame)
            only_buy = self.buyable_only_button.isChecked()
            ex_stamp = ('exhaustion_sprint', req_key, req_slot, only_buy, query, eng.data_revision)
            if not force and self._stamp == ex_stamp:
                return
            res = eng.build_exhaustion_sprint_view(
                frame=req_frame,
                slot=req_slot if req_frame is not None else None,
                limit=60,
                only_actionable=only_buy,
            )
            rows = list(res.get('rows') or ())
            if query:
                rows = [
                    r for r in rows
                    if query in str(r.get('code', '')).casefold()
                    or query in str(r.get('name', '')).casefold()
                    or query in str(r.get('sector', '')).casefold()
                ]
            same_mode = (self._active_view_mode == 'exhaustion_sprint')
            cur_day = str((req_frame or {}).get('day', '') or '')
            same_slot = (self._active_slot == req_slot and self._active_day == cur_day)
            if not same_mode or not self.model.is_same_default_rows('opp', rows):
                defer_reorder = (not force and same_mode and same_slot and self._is_user_navigating())
                applied = self._apply_model_update_preserving_view(
                    lambda: self.model.set_opportunity_rows(rows, defer_if_reorder=defer_reorder)
                )
                if applied is None:
                    return
            self._active_view_mode = 'exhaustion_sprint'
            self._active_slot = req_slot
            self._active_day = cur_day
            self._stamp = ex_stamp
            self.update_favorite_button()
            sm = res.get('summary') or {}
            top_s = ' / '.join(sm.get('top_sectors') or ())
            s_tag = f" · 聚焦:{top_s}" if top_s else ''
            self._update_dock_window_title('超跌反攻', len(rows), len(rows))
            self.status.setText(
                f"⚡ 超跌反攻 · {res.get('day', '')} {res.get('clock', '')} · 展示 {len(rows)} 只"
                f" · 起跑{int(sm.get('launch_cnt', 0))} / 破3V{int(sm.get('break3v_cnt', 0))}"
                f" / 3V遇阻{int(sm.get('resist3v_cnt', 0))} / 遇阻{int(sm.get('resist_p_cnt', 0))}{s_tag}"
            )
            return
        if self.v3_pendulum_button.isChecked():
            from ats.fusion.catcher_alignment import CatcherAlignmentEngine
            eng = CatcherAlignmentEngine.get_instance()
            req_frame, req_slot, _req_mode = self._requested
            req_key = self._frame_key(req_frame)
            v3_stamp = ('v3_pendulum', req_key, req_slot, query, eng.data_revision)
            if not force and self._stamp == v3_stamp:
                return
            res = eng.build_v3_pendulum_view(
                frame=req_frame,
                slot=req_slot if req_frame is not None else None,
                limit=60,
            )
            rows = list(res.get('rows') or ())
            if query:
                rows = [
                    r for r in rows
                    if query in str(r.get('code', '')).casefold()
                    or query in str(r.get('name', '')).casefold()
                    or query in str(r.get('compact_sector', '')).casefold()
                    or query in str(r.get('sector', '')).casefold()
                ]
            same_mode = (self._active_view_mode == 'v3_pendulum')
            cur_day = str((req_frame or {}).get('day', '') or '')
            same_slot = (self._active_slot == req_slot and self._active_day == cur_day)
            if not same_mode or not self.model.is_same_default_rows('opp', rows):
                defer_reorder = (not force and same_mode and same_slot and self._is_user_navigating())
                applied = self._apply_model_update_preserving_view(
                    lambda: self.model.set_opportunity_rows(rows, defer_if_reorder=defer_reorder)
                )
                if applied is None:
                    return
            self._active_view_mode = 'v3_pendulum'
            self._active_slot = req_slot
            self._active_day = cur_day
            self._stamp = v3_stamp
            self.update_favorite_button()
            v3_s = res.get('v3_summary') or {}
            nvr_v = v3_s.get('mkt_water_norm_vr')
            w_tag = f" · 💧{float(nvr_v):.2f}x({v3_s.get('wave_short', '')})" if nvr_v is not None else ''
            self._update_dock_window_title('V3钟摆', len(rows), len(rows))
            self.status.setText(f"🐎 V3钟摆 · {res.get('day', '')} {res.get('clock', '')} · 展示 {len(rows)} 只{w_tag}")
            return
        if self.opportunity_button.isChecked():
            from ats.fusion.catcher_alignment import CatcherAlignmentEngine
            eng = CatcherAlignmentEngine.get_instance()
            req_frame, req_slot, _req_mode = self._requested
            req_key = self._frame_key(req_frame)
            only_buy = self.buyable_only_button.isChecked()
            strong_only = self.strong_only_button.isChecked()
            eng_rev = eng.data_revision
            opp_stamp = ('opportunity', req_key, req_slot, only_buy, strong_only, query, eng_rev)
            if not force and self._stamp == opp_stamp:
                return
            self._opp_rev_seen = eng_rev
            res = eng.build_today_actionable_opportunities(
                frame=req_frame,
                slot=req_slot if req_frame is not None else None,
                only_buyable=only_buy,
                only_strong=strong_only,
            )
            rows = list(res.get('rows') or ())
            if query:
                rows = [
                    r for r in rows
                    if query in str(r.get('code', '')).casefold()
                    or query in str(r.get('name', '')).casefold()
                    or query in str(r.get('sector', '')).casefold()
                    or query in str(r.get('action_tag', '')).casefold()
                ]
            same_mode = (self._active_view_mode == 'opportunity')
            cur_day = str((req_frame or {}).get('day', '') or '')
            same_slot = (self._active_slot == req_slot and self._active_day == cur_day)
            if not same_mode or not self.model.is_same_default_rows('opp', rows):
                defer_reorder = (not force and same_mode and same_slot and self._is_user_navigating())
                applied = self._apply_model_update_preserving_view(
                    lambda: self.model.set_opportunity_rows(rows, defer_if_reorder=defer_reorder)
                )
                if applied is None:
                    return
            self._active_view_mode = 'opportunity'
            self._active_slot = req_slot
            self._active_day = cur_day
            self._stamp = opp_stamp
            self.update_favorite_button()
            cnts = res.get('counts') or {}
            sealed_n = int(cnts.get('sealed', 0))
            buyable_n = int(cnts.get('buyable', 0))
            total_opp = buyable_n + sealed_n
            self._update_dock_window_title('今日机会', len(rows), total_opp if total_opp > 0 else None)
            sealed_tip = f' · 已封板 {sealed_n} 只(已隐藏)' if (only_buy and sealed_n > 0) else (f' · 含封板 {sealed_n} 只' if sealed_n > 0 else '')
            self.status.setText(
                f"🎯 今日可操作机会 · {res.get('day', '')} {res.get('clock', '')} · "
                f"展示 {len(rows)} 只 (可买 {buyable_n}: "
                f"起爆{int(cnts.get('ignite', 0))}/低吸{int(cnts.get('dip', 0))}/"
                f"冲板{int(cnts.get('pre_board', 0))}/分歧{int(cnts.get('game', 0))}{sealed_tip})"
            )
            return
        if self.multiday_button.isChecked():
            from ats.fusion.catcher_alignment import CatcherAlignmentEngine
            eng = CatcherAlignmentEngine.get_instance()
            req_frame, req_slot, _req_mode = self._requested
            req_key = self._frame_key(req_frame)
            strong_only = self.strong_only_button.isChecked()
            ebb_only = self.ebb_only_button.isChecked()
            md_stamp = ('multiday', req_key, req_slot, strong_only, ebb_only, query)
            if not force and self._stamp == md_stamp:
                return
            all_rows = eng.get_tracked_rows(only_strong=False)
            rows = [r for r in all_rows if r.get('strong_keep', False)] if strong_only else list(all_rows)
            if query:
                rows = [
                    r for r in rows
                    if query in str(r.get('code', '')).casefold() or query in str(r.get('name', '')).casefold()
                    or query in str(r.get('current_sector', '')).casefold()
                ]
            if ebb_only:
                rows = [r for r in rows if int(r.get('ebb_level') or 0) >= 1]
            same_mode = (self._active_view_mode == 'multiday')
            cur_day = str((req_frame or {}).get('day', '') or '')
            same_slot = (self._active_slot == req_slot and self._active_day == cur_day)
            if not same_mode or not self.model.is_same_default_rows('md', rows):
                defer_reorder = (not force and same_mode and same_slot and self._is_user_navigating())
                applied = self._apply_model_update_preserving_view(
                    lambda: self.model.set_multiday_rows(rows, defer_if_reorder=defer_reorder)
                )
                if applied is None:
                    return
            self._active_view_mode = 'multiday'
            self._active_slot = req_slot
            self._active_day = cur_day
            self._stamp = md_stamp
            self.update_favorite_button()
            md_label = '多日退潮' if ebb_only else ('多日留强' if strong_only else '多日跟踪')
            self._update_dock_window_title(md_label, len(rows), len(all_rows) if len(all_rows) > 0 else None)
            status_suffix = f' · 退潮 {len(rows)} 只' if ebb_only else ''
            self.status.setText(f'多日持续跟踪账本 · 共 {len(rows)} 只{status_suffix}')
            return

        frame, slot, mode = self._requested
        if frame is None:
            self._stamp = None
            self._completed = (None, None, '', None)
            self._completed_checkpoint = None
            if (
                self.model.data_frame is not None
                or self.model.opportunity_rows is not None
                or self.model.multiday_rows is not None
            ):
                self._updating_model = True
                try:
                    self.model.set_frame(None, 0, np.empty(0, dtype=int), (), ())
                finally:
                    self._updating_model = False
            self.view.setEnabled(False)
            self.update_favorite_button()
            self._update_dock_window_title()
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
        view_mode = 'pool' if self.pool_button.isChecked() else 'top10'
        stamp = (view_mode, req_key, slot, mode, self.strong_only_button.isChecked(), self.ebb_only_button.isChecked(), query, ready)
        if not force and self._stamp == stamp:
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
            if (
                (previous is not None and not same_day_advance)
                or self.model.opportunity_rows is not None
                or self.model.multiday_rows is not None
            ):
                self._updating_model = True
                try:
                    self.model.set_frame(None, 0, np.empty(0, dtype=int), (), ())
                finally:
                    self._updating_model = False
                self.view.setEnabled(False)
                self.update_favorite_button()
            if self._job is None and self._is_active_or_docked():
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
            base_total = len(ids)
            dock_label = '信号池'
            summary = f'信号池 {len(ids)} 只 · 近5分钟确认 {len(confirmed)} 只'
        else:
            ids = rankings[slot] if 0 <= slot < len(rankings) else np.empty(0, dtype=int)
            base_total = len(ids)
            dock_label = '捕手Top10'
            summary = f'Top 10 · {len(ids)} 只'
        if query:
            ids = np.array([sid for sid in ids if query in frame['codes'][sid].casefold()
                            or query in frame['names'][sid].casefold()], dtype=int)
            summary += f' · 匹配 {len(ids)} 只'
        align_cache: Dict[str, dict] = {}
        v3_cache: Dict[str, dict] = {}
        try:
            from ats.fusion.catcher_alignment import CatcherAlignmentEngine
            eng = CatcherAlignmentEngine.get_instance()
            for sid in ids:
                c = str(frame['codes'][sid]).zfill(6)
                al = eng.get_stock_alignment(c)
                if al:
                    align_cache[c] = al
                v3_i = eng.get_stock_v3_info(c, frame=frame, slot=slot)
                if v3_i:
                    v3_cache[c] = v3_i
        except Exception:
            pass
        if self.strong_only_button.isChecked():
            ids = np.array([
                sid for sid in ids
                if (align_cache.get(str(frame['codes'][sid]).zfill(6)) or {}).get('strong_keep', False)
            ], dtype=int)
            summary += f' · 留强 {len(ids)} 只'
        if self.ebb_only_button.isChecked():
            ids = np.array([
                sid for sid in ids
                if int((align_cache.get(str(frame['codes'][sid]).zfill(6)) or {}).get('ebb_level') or 0) >= 1
            ], dtype=int)
            summary += f' · 退潮 {len(ids)} 只'
        same_mode = (self._active_view_mode == view_mode)
        cur_day = str((frame or {}).get('day', '') or '')
        same_slot = (self._active_slot == slot and self._active_day == cur_day)
        defer_reorder = (not force and same_mode and same_slot and self._is_user_navigating())
        applied = self._apply_model_update_preserving_view(
            lambda: self.model.set_frame(
                frame, slot, ids, first, entered,
                align_cache=align_cache, v3_cache=v3_cache,
                defer_if_reorder=defer_reorder,
            )
        )
        if applied is None:
            return
        self._active_view_mode = view_mode
        self._active_slot = slot
        self._active_day = cur_day
        self._stamp = stamp
        self.update_favorite_button()
        self._update_dock_window_title(dock_label, len(ids), base_total if base_total > 0 else None)
        self.status.setText(f'{label} · {summary}')


def build_follow_transfer_payload(
    code: str,
    name: str = '',
    *,
    row_rec: Optional[dict] = None,
    v3_info: Optional[dict] = None,
    shares: int = 0,
    today_str: str = '',
) -> Dict[str, Any]:
    """构造从潮汐捕手一键转入跟单策略管理器的 payload（带预埋突破/止损/目标价位）。"""
    c6 = str(code or '').strip().zfill(6)
    rec = dict(row_rec or {})
    v3 = dict(v3_info or {})
    sh = max(0, int(shares))
    today_s = str(today_str or time.strftime('%Y-%m-%d'))[:10]

    def _fval(key: str) -> float:
        for src in (v3, rec):
            val = src.get(key)
            if val is not None:
                try:
                    fv = float(val)
                    if np.isfinite(fv) and fv > 0.0:
                        return fv
                except Exception:
                    pass
        return 0.0

    trig_px = _fval('trigger_break_px')
    stop_px = _fval('stop_px')
    tp1_px = _fval('tp1_px')
    cur_px = _fval('price')
    if cur_px <= 0.0:
        cur_px = _fval('last_seen_price')

    c_sec = str(v3.get('compact_sector') or rec.get('compact_sector') or rec.get('sector') or '').strip()
    kin = str(v3.get('kinetic_label') or rec.get('kinetic_label') or '').strip()
    base_stage = str(v3.get('base_stage') or rec.get('base_stage') or '').strip()

    note_parts: List[str] = ['来源:潮汐V3']
    if c_sec:
        note_parts.append(f'题材:{c_sec}')
    if base_stage:
        note_parts.append(f'底座:{base_stage}')
    if kin:
        note_parts.append(f'动能:{kin}')
    if trig_px > 0.0 or stop_px > 0.0 or tp1_px > 0.0:
        note_parts.append(f'预埋: 触发{trig_px:.2f} / 止损{stop_px:.2f} / 目标{tp1_px:.2f}')

    cost_px = 0.0 if sh <= 0 else (cur_px if cur_px > 0.0 else trig_px)
    buy_date = '' if sh <= 0 else today_s
    return {
        'code': c6,
        'name': str(name or rec.get('name') or c6),
        'shares': sh,
        'cost_price': round(cost_px, 4),
        'buy_date': buy_date,
        'strategy_id': 'vwap_multiday_structure',
        'notes': ' | '.join(note_parts),
    }


def transfer_stock_to_follow_manager(
    code: str,
    name: str = '',
    *,
    shares: int = 0,
    row_rec: Optional[dict] = None,
    v3_info: Optional[dict] = None,
    pos_manager: Optional[Any] = None,
    host: Optional[Any] = None,
    today_str: str = '',
) -> Any:
    """将潮汐机会标的连同预埋价位写入跟单管理器（严格遵守 T+1，绝不触发实盘下单）。"""
    payload = build_follow_transfer_payload(
        code, name,
        row_rec=row_rec,
        v3_info=v3_info,
        shares=shares,
        today_str=today_str,
    )
    mgr = pos_manager
    dlg = getattr(host, '_follow_strategy_dlg', None) if host is not None else None
    if mgr is None and dlg is not None:
        mgr = getattr(dlg, '_pos_mgr', None)
    if mgr is None:
        from ats.execution_follow.position_manager import FollowPositionManager
        mgr = FollowPositionManager()

    pos = mgr.upsert_position(
        code=payload['code'],
        name=payload['name'],
        cost_price=payload['cost_price'],
        shares=payload['shares'],
        buy_date=payload['buy_date'],
        strategy_id=payload['strategy_id'],
        notes=payload['notes'],
        today_str=payload['buy_date'] or today_str or None,
    )
    if host is not None and dlg is None:
        opener = getattr(host, 'open_follow_strategy_manager', None)
        if callable(opener):
            try:
                opener()
                dlg = getattr(host, '_follow_strategy_dlg', None)
            except Exception:
                pass
    if dlg is not None:
        try:
            dlg._selected_code = payload['code']
            if hasattr(dlg, 'refresh_async'):
                dlg.refresh_async()
        except Exception:
            pass
    return pos


def _hhmm_to_tide_slot(hhmm: str) -> int:
    s = str(hhmm or '').strip()
    if ':' not in s:
        return 0
    try:
        hh, mm = s.split(':', 1)
        m_val = int(hh) * 60 + int(mm)
        from ats.fusion.market_tide import MINUTES
        hits = np.flatnonzero(np.asarray(MINUTES) >= m_val)
        return int(hits[0]) if len(hits) else max(0, len(MINUTES) - 1)
    except Exception:
        return 0


class _V3BtSignals(QObject):
    progress = pyqtSignal(str)
    done = pyqtSignal(object)
    failed = pyqtSignal(str)


class _V3BtJob(QRunnable):
    def __init__(self, days_n: int, signals: _V3BtSignals):
        super().__init__()
        self._days_n = int(days_n)
        self._signals = signals

    def run(self):
        try:
            from pathlib import Path
            from ats.fusion.daily_position_matrix import DailyHistoryCube
            from ats.fusion.replay import load_minute_cache
            from ats.fusion.tide_pendulum_backtest import RollingMultiDayBacktester, discover_cache_days
            from JohnsonUtil import commonTips as cct
            from sys_utils import safe_resolve_path

            raw_pkl = str(cct.get_ramdisk_path("minute_kline_cache.pkl") or "")
            pkl_p = Path(safe_resolve_path(raw_pkl)) if raw_pkl else Path(r"G:\minute_kline_cache.pkl")
            if not pkl_p.is_file() and Path(r"G:\minute_kline_cache.pkl").is_file():
                pkl_p = Path(r"G:\minute_kline_cache.pkl")
            if not pkl_p.is_file():
                raise FileNotFoundError(f"未找到分钟缓存: {pkl_p}")

            self._signals.progress.emit(f"⏳ [1/3] 加载分钟缓存: {pkl_p.name} ...")
            cache = load_minute_cache(str(pkl_p))
            all_days = discover_cache_days(cache)
            if len(all_days) < 2:
                raise ValueError(f"可用完整交易日不足 2 日: {all_days}")
            days = all_days[-max(2, self._days_n):]

            self._signals.progress.emit(f"⏳ [2/3] 加载日线立方体 ({len(days)}日: {days[0]}..{days[-1]}) ...")
            daily_cube = DailyHistoryCube.from_hdf5(None, max_days=80)
            daily_cube.append_or_synthesize_from_minute_cache(cache, target_days=None)

            self._signals.progress.emit(f"⏳ [3/3] 执行零未来消融回测 ({len(days)}日) ...")
            res = RollingMultiDayBacktester().run_ablation_suite(
                cache,
                daily_cube,
                days=days,
                progress_cb=lambda m: self._signals.progress.emit(f"⏳ {m}"),
            )
            self._signals.done.emit(res)
        except Exception as exc:
            self._signals.failed.emit(str(exc))


class _SortableTableWidgetItem(QTableWidgetItem):
    """支持数值/元组键比较的表格项，避免百分比、价格与样本数按字典序错排。"""

    def __init__(self, text: str, sort_key: Any = None):
        super().__init__(text)
        self._sort_key = text if sort_key is None else sort_key

    def __lt__(self, other: QTableWidgetItem) -> bool:
        if isinstance(other, _SortableTableWidgetItem):
            try:
                return self._sort_key < other._sort_key
            except TypeError:
                return str(self._sort_key) < str(other._sort_key)
        return super().__lt__(other)


class V3BacktestVerifyDialog(QDialog):
    """非阻塞后台 V3 回测验证面板：同屏对比 8 组消融方案并支持表头排序及双击成交行跳转潮汐对应交易日/槽位。"""

    jump_requested = pyqtSignal(str, int, str)

    _MAX_TRADES_DISPLAY = 500
    _VAR_HEADERS = ('策略方案', '样本(日均)', '胜率%', '盈亏比PF', '扣费均盈%', '相对超额%', 'T+1最高均%', '涨停%')
    _TRD_HEADERS = ('信号日', '时间', '代码', '名称', '原型', '板块', '进场价', '扣费盈亏%')

    def __init__(
        self,
        parent=None,
        *,
        host: Any = None,
        on_locate_tide=None,
        preview_feed: Any = None,
    ):
        super().__init__(parent)
        self.setWindowTitle('📊 潮汐钟摆 V3 回测验证')
        self.resize(860, 520)
        self._host = host
        self._on_locate_tide = on_locate_tide
        self._preview_feed = preview_feed
        self._preview_dialog = None
        self._running = False
        self._signals = _V3BtSignals(self)
        self._signals.done.connect(self._on_done)
        self._signals.failed.connect(self._on_failed)
        self._variants_data: Dict[str, dict] = {}
        self._variant_keys: List[str] = []
        self._active_variant_key: str = ''
        self._all_trades: List[Any] = []
        self._trades: List[Any] = []
        self._populating_trades = False

        lay = QVBoxLayout(self)
        bar = QHBoxLayout()
        self.btn_run = QPushButton('▶ 运行近 5 日回测')
        self.btn_run.clicked.connect(lambda: self.run_backtest(5))
        self.btn_run8 = QPushButton('▶ 运行近 8 日回测')
        self.btn_run8.clicked.connect(lambda: self.run_backtest(8))
        self.lbl_state = QLabel('点击运行在后台线程执行严格零未来回测验证（Zstd 自动解压）')
        self._signals.progress.connect(self.lbl_state.setText)
        bar.addWidget(self.btn_run)
        bar.addWidget(self.btn_run8)
        bar.addWidget(self.lbl_state, 1)
        lay.addLayout(bar)

        self.tbl_variants = QTableWidget(0, len(self._VAR_HEADERS))
        self.tbl_variants.setHorizontalHeaderLabels(list(self._VAR_HEADERS))
        self.tbl_variants.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.tbl_variants.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.tbl_variants.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.tbl_variants.verticalHeader().hide()
        self.tbl_variants.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.ResizeToContents)
        self.tbl_variants.horizontalHeader().setStretchLastSection(True)
        self.tbl_variants.horizontalHeader().setSortIndicator(0, Qt.SortOrder.AscendingOrder)
        self.tbl_variants.setSortingEnabled(True)
        self.tbl_variants.currentCellChanged.connect(lambda r, _c, _pr, _pc: self._show_trades_for_row(r))
        self.tbl_variants.horizontalHeader().sortIndicatorChanged.connect(self._on_variants_sort_changed)
        lay.addWidget(self.tbl_variants, 4)

        self.lbl_trades_hint = QLabel('成交流水（点击表头排序 · 双击任意行直接跳转潮汐 3D 对应交易日与分钟槽位）')
        lay.addWidget(self.lbl_trades_hint)

        self.tbl_trades = QTableWidget(0, len(self._TRD_HEADERS))
        self.tbl_trades.setHorizontalHeaderLabels(list(self._TRD_HEADERS))
        self.tbl_trades.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.tbl_trades.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.tbl_trades.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.tbl_trades.verticalHeader().hide()
        self.tbl_trades.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.ResizeToContents)
        self.tbl_trades.horizontalHeader().setStretchLastSection(True)
        self.tbl_trades.horizontalHeader().setSortIndicator(0, Qt.SortOrder.AscendingOrder)
        self.tbl_trades.setSortingEnabled(True)
        self.tbl_trades.horizontalHeader().sortIndicatorChanged.connect(self._on_trades_sort_changed)
        self.tbl_trades.cellDoubleClicked.connect(self._on_trade_double_clicked)
        lay.addWidget(self.tbl_trades, 5)

    def _on_variants_sort_changed(self, _col: int, _order: Qt.SortOrder):
        row_i = self.tbl_variants.currentRow()
        if row_i >= 0:
            self._show_trades_for_row(row_i)

    def _on_trades_sort_changed(self, col: int, order: Qt.SortOrder):
        if self._populating_trades or len(self._all_trades) <= self._MAX_TRADES_DISPLAY:
            return
        self._render_trades_rows(self._all_trades, sort_col=col, sort_order=order)

    @staticmethod
    def _trade_sort_key(tr: Any, col: int, esc_cn_fn=None) -> Any:
        getf = (tr.get if isinstance(tr, dict) else (lambda k, d='': getattr(tr, k, d)))
        d = str(getf('signal_date', '') or '')
        hm = str(getf('entry_hhmm', '') or '')
        c = str(getf('code', '') or '').zfill(6)
        if col == 0:
            return (d, hm, c)
        if col == 1:
            return (hm, d, c)
        if col == 2:
            return c
        if col == 3:
            return str(getf('name', '') or '')
        if col == 4:
            esc = str(getf('escape_type', '') or '')
            return esc_cn_fn(esc) if esc_cn_fn is not None else esc
        if col == 5:
            return str(getf('sector_name', '') or '')
        if col == 6:
            return float(getf('entry_price', 0.0) or 0.0)
        if col == 7:
            return float(getf('net_wave_pnl_pct', 0.0) or 0.0)
        return (d, hm, c)

    def run_backtest(self, days_n: int = 5):
        if self._running:
            return
        self._running = True
        self.btn_run.setEnabled(False)
        self.btn_run8.setEnabled(False)
        self.lbl_state.setText(f'⏳ 后台运行近 {days_n} 日 V3 消融回测中...')
        QThreadPool.globalInstance().start(_V3BtJob(days_n, self._signals))

    def _on_done(self, res: dict):
        from ats.fusion.tide_pendulum_backtest import (
            STRATEGY_VARIANT_DESC_CN,
            format_strategy_variant_cn,
        )
        self._running = False
        self.btn_run.setEnabled(True)
        self.btn_run8.setEnabled(True)
        elapsed = float((res or {}).get('total_elapsed_sec') or 0.0)
        best = str((res or {}).get('best_label') or '')
        best_cn = format_strategy_variant_cn(best)
        sig_days = (res or {}).get('signal_days') or ()
        d_txt = f"{sig_days[0]}..{sig_days[-1]}" if sig_days else ''
        self.lbl_state.setText(f"✅ 回测完成（{d_txt} · {elapsed:.1f}s · 最优 {best_cn} · 严格零未来因果）")

        tbl = (res or {}).get('summary_table') or {}
        self._variants_data = dict((res or {}).get('variants') or {})
        self._variant_keys = [str(k) for k in tbl.keys()]
        self._active_variant_key = ''
        was_sorting = self.tbl_variants.isSortingEnabled()
        self.tbl_variants.setSortingEnabled(False)
        try:
            self.tbl_variants.setRowCount(len(self._variant_keys))
            for row_i, k in enumerate(self._variant_keys):
                v = tbl.get(k) or {}
                cnt = int(v.get('count', v.get('total_trades', 0)) or 0)
                apd = float(v.get('avg_per_day', 0.0) or 0.0)
                wr = float(v.get('win_rate_pct', 0.0) or 0.0)
                pf = float(v.get('profit_factor', 0.0) or 0.0)
                avg_pnl = float(v.get('avg_net_pnl_pct', 0.0) or 0.0)
                alpha = float(v.get('alpha_vs_mkt_pct', 0.0) or 0.0)
                t1_hi = float(v.get('avg_t1_high_pct', 0.0) or 0.0)
                lu_r = float(v.get('t1_limit_up_rate', 0.0) or 0.0)
                cn_name = format_strategy_variant_cn(k)
                label_disp = f"★ {cn_name}" if k == best else cn_name
                desc = STRATEGY_VARIANT_DESC_CN.get(k, '')
                cells = (
                    (label_disp, row_i),
                    (f"{cnt} ({apd:.1f}/d)", cnt),
                    (f"{wr:.1f}%", wr),
                    (f"{pf:.2f}", pf),
                    (f"{avg_pnl:+.3f}%", avg_pnl),
                    (f"{alpha:+.3f}%", alpha),
                    (f"{t1_hi:+.2f}%", t1_hi),
                    (f"{lu_r:.1f}%", lu_r),
                )
                for col_i, (txt, skey) in enumerate(cells):
                    it = _SortableTableWidgetItem(txt, sort_key=skey)
                    if col_i == 0:
                        it.setData(Qt.ItemDataRole.UserRole, k)
                        it.setToolTip(f"{cn_name} ({k})\n{desc}" if desc else k)
                    if col_i > 0:
                        it.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
                    if k == best:
                        it.setForeground(QColor('#fbbf24'))
                    elif col_i in (4, 5):
                        it.setForeground(QColor('#ff5c5c' if (avg_pnl if col_i == 4 else alpha) > 0 else '#22c55e'))
                    self.tbl_variants.setItem(row_i, col_i, it)
        finally:
            self.tbl_variants.setSortingEnabled(was_sorting)

        if self._variant_keys:
            target_row = 0
            for r_idx in range(self.tbl_variants.rowCount()):
                item0 = self.tbl_variants.item(r_idx, 0)
                if item0 is not None and item0.data(Qt.ItemDataRole.UserRole) == best:
                    target_row = r_idx
                    break
            self.tbl_variants.selectRow(target_row)
            self._show_trades_for_row(target_row, force=True)

    def _show_trades_for_row(self, row_i: int, force: bool = False):
        if not (0 <= row_i < self.tbl_variants.rowCount()):
            self._active_variant_key = ''
            self._all_trades = []
            self._trades = []
            self.tbl_trades.setRowCount(0)
            return
        item0 = self.tbl_variants.item(row_i, 0)
        key = str(item0.data(Qt.ItemDataRole.UserRole) or '') if item0 is not None else ''
        if not key and 0 <= row_i < len(self._variant_keys):
            key = self._variant_keys[row_i]
        if not key or (not force and key == self._active_variant_key):
            return
        self._active_variant_key = key
        v_res = self._variants_data.get(key) or {}
        all_trades = v_res.get('trades')
        if all_trades is None:
            dedup: List[Any] = []
            seen = set()
            for bucket in ('notable_cases', 'top_winners', 'top_losers'):
                for tr in (v_res.get(bucket) or ()):
                    getf = (tr.get if isinstance(tr, dict) else (lambda k, d='': getattr(tr, k, d)))
                    sig = (str(getf('signal_date', '')), str(getf('entry_hhmm', '')), str(getf('code', '')))
                    if sig in seen:
                        continue
                    seen.add(sig)
                    dedup.append(tr)
            all_trades = dedup
        else:
            all_trades = list(all_trades)
        self._all_trades = all_trades
        hdr = self.tbl_trades.horizontalHeader()
        self._render_trades_rows(all_trades, sort_col=hdr.sortIndicatorSection(), sort_order=hdr.sortIndicatorOrder())

    def _render_trades_rows(self, all_trades: List[Any], sort_col: int = 0, sort_order: Qt.SortOrder = Qt.SortOrder.AscendingOrder):
        from ats.fusion.tide_pendulum_backtest import (
            format_escape_type_cn,
            format_exit_rule_cn,
            format_strategy_variant_cn,
        )
        key_cn = format_strategy_variant_cn(self._active_variant_key)
        if len(all_trades) > self._MAX_TRADES_DISPLAY:
            reverse = (sort_order == Qt.SortOrder.DescendingOrder)
            sorted_all = sorted(all_trades, key=lambda tr: self._trade_sort_key(tr, sort_col, format_escape_type_cn), reverse=reverse)
            raw_trades = sorted_all[:self._MAX_TRADES_DISPLAY]
        else:
            raw_trades = list(all_trades[:self._MAX_TRADES_DISPLAY])
        self._trades = raw_trades
        self.lbl_trades_hint.setText(
            f"成交流水 · {key_cn}（共 {len(all_trades)} 笔，展示前 {len(raw_trades)} 笔 · 点击表头排序 · 双击打开多周期VWAP+V3信号并定位潮汐）"
        )
        self._populating_trades = True
        was_sorting = self.tbl_trades.isSortingEnabled()
        self.tbl_trades.setSortingEnabled(False)
        try:
            self.tbl_trades.setRowCount(len(raw_trades))
            for ri, tr in enumerate(raw_trades):
                getf = (tr.get if isinstance(tr, dict) else (lambda k, d='': getattr(tr, k, d)))
                d_str = str(getf('signal_date', '') or '')
                hm_str = str(getf('entry_hhmm', '') or '')
                c_str = str(getf('code', '') or '')
                nm_str = str(getf('name', '') or '')
                esc_raw = str(getf('escape_type', '') or '')
                esc_cn = format_escape_type_cn(esc_raw)
                sec_str = str(getf('sector_name', '') or '')
                price_v = float(getf('entry_price', 0.0) or 0.0)
                pnl = float(getf('net_wave_pnl_pct', 0.0) or 0.0)
                exit_raw = str(getf('exit_rule', '') or '')
                exit_cn = format_exit_rule_cn(exit_raw) if exit_raw else ''
                cells = (
                    (d_str, (d_str, hm_str, c_str.zfill(6))),
                    (hm_str, (hm_str, d_str, c_str.zfill(6))),
                    (c_str, c_str.zfill(6)),
                    (nm_str, nm_str),
                    (esc_cn, esc_cn),
                    (sec_str, sec_str),
                    (f"{price_v:.2f}", price_v),
                    (f"{pnl:+.2f}%", pnl),
                )
                for ci, (txt, skey) in enumerate(cells):
                    it = _SortableTableWidgetItem(txt, sort_key=skey)
                    if ci == 0:
                        it.setData(Qt.ItemDataRole.UserRole, tr)
                    if ci == 4 and esc_raw and esc_raw != esc_cn:
                        it.setToolTip(esc_raw)
                    elif ci == 7 and exit_raw:
                        it.setToolTip(f"退出: {exit_cn} ({exit_raw})" if exit_cn != exit_raw else f"退出: {exit_raw}")
                    if ci != 3:
                        it.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
                    if ci == 7:
                        it.setForeground(QColor('#ff5c5c' if pnl > 0 else '#22c55e'))
                    self.tbl_trades.setItem(ri, ci, it)
        finally:
            self.tbl_trades.setSortingEnabled(was_sorting)
            self._populating_trades = False

    @staticmethod
    def _trade_to_dict(tr: Any) -> Dict[str, Any]:
        if isinstance(tr, dict):
            return dict(tr)
        if hasattr(tr, '__dict__'):
            return dict(vars(tr))
        keys = (
            'signal_date', 'entry_hhmm', 'code', 'name', 'escape_type', 'score',
            'entry_price', 'sector_name', 'sector_fs', 't1_open_pct', 't1_high_pct',
            't1_close_pct', 'exit_date', 'exit_hhmm', 'exit_rule', 'net_wave_pnl_pct',
        )
        return {k: getattr(tr, k, '') for k in keys}

    def _open_trade_multiperiod_preview(self, code: str, name: str, v3_context: dict, sibling_items: list, current_idx: int):
        from ats.ui.follow_strategy_manager_dialog import (
            FollowMultiPeriodPreviewDialog,
            get_shared_follow_multiperiod_preview,
        )
        locate_cb = self._on_locate_tide if callable(self._on_locate_tide) else (lambda d, s, c: self.jump_requested.emit(d, s, c))
        if self._preview_feed is not None:
            dlg = self._preview_dialog
            if dlg is None:
                dlg = FollowMultiPeriodPreviewDialog(
                    parent=None,
                    host=self._host,
                    feed=self._preview_feed,
                    on_locate_tide=locate_cb,
                )
                self._preview_dialog = dlg
        else:
            dlg = get_shared_follow_multiperiod_preview(
                host=self._host,
                on_locate_tide=locate_cb,
            )
            self._preview_dialog = dlg
        dlg.inspect_stock(
            code,
            name,
            v3_context=v3_context,
            sibling_items=sibling_items,
            current_idx=current_idx,
            period_mode=None,
        )
        return dlg

    def _on_trade_double_clicked(self, row_i: int, _col_i: int):
        item0 = self.tbl_trades.item(row_i, 0)
        tr = item0.data(Qt.ItemDataRole.UserRole) if item0 is not None else None
        if tr is None and 0 <= row_i < len(self._trades):
            tr = self._trades[row_i]
        if tr is None:
            return
        from ats.fusion.tide_pendulum_backtest import format_strategy_variant_cn
        tr_dict = self._trade_to_dict(tr)
        day = str(tr_dict.get('signal_date', '') or '')
        hhmm = str(tr_dict.get('entry_hhmm', '') or '')
        code = str(tr_dict.get('code', '') or '').zfill(6)
        name = str(tr_dict.get('name', '') or '')
        slot = _hhmm_to_tide_slot(hhmm)
        if day and code:
            self.jump_requested.emit(day, slot, code)

        var_key = self._active_variant_key
        var_cn = format_strategy_variant_cn(var_key)
        siblings: List[Dict[str, Any]] = []
        for r_idx in range(self.tbl_trades.rowCount()):
            it0 = self.tbl_trades.item(r_idx, 0)
            tr_r = it0.data(Qt.ItemDataRole.UserRole) if it0 is not None else (self._trades[r_idx] if r_idx < len(self._trades) else None)
            if tr_r is None:
                continue
            rd = self._trade_to_dict(tr_r)
            rd_day = str(rd.get('signal_date', '') or '')
            rd_hm = str(rd.get('entry_hhmm', '') or '')
            rd_code = str(rd.get('code', '') or '').zfill(6)
            siblings.append({
                'code': rd_code,
                'name': str(rd.get('name', '') or ''),
                'v3_context': {
                    'source': 'backtest',
                    'variant_key': var_key,
                    'variant_cn': var_cn,
                    'trade': rd,
                    'day': rd_day,
                    'slot': _hhmm_to_tide_slot(rd_hm),
                },
            })
        cur_ctx = siblings[row_i]['v3_context'] if 0 <= row_i < len(siblings) else {
            'source': 'backtest',
            'variant_key': var_key,
            'variant_cn': var_cn,
            'trade': tr_dict,
            'day': day,
            'slot': slot,
        }
        if code:
            self._open_trade_multiperiod_preview(code, name, cur_ctx, siblings, row_i)

    def closeEvent(self, event):
        if self._preview_dialog is not None and (self._preview_feed is not None or self.parent() is None):
            try:
                self._preview_dialog.close()
            except Exception:
                pass
        super().closeEvent(event)

    def _on_failed(self, err: str):
        self._running = False
        self.btn_run.setEnabled(True)
        self.btn_run8.setEnabled(True)
        self.lbl_state.setText(f'⚠️ 回测失败: {err}')
